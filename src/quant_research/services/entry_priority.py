from __future__ import annotations

import asyncio
import math
import statistics
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    EarningsCalendarSnapshot,
    FundamentalSnapshot,
    PaperEntryQueuePublication,
    PaperExecutionRecord,
    ResearchApproval,
    Security,
    TradeIntentInvalidation,
)
from quant_research.domain.falsifiers import intrinsic_value_monitoring
from quant_research.payload_hash import hash_payload
from quant_research.processing.scoring import execution_quality_score
from quant_research.services.daily_bars import completed_price_bars_by_security
from quant_research.services.earnings_calendar import (
    current_earnings_calendar,
    earnings_entry_blocker,
)
from quant_research.services.market_calendar import latest_completed_us_equity_session
from quant_research.services.paper_case_checks import price_break_trigger
from quant_research.services.paper_market_price import (
    PARSE_ERRORS,
    StaleMarketPrice,
    latest_trade,
    quote_market_price,
    trade_market_price,
    trade_needs_quote_fallback,
)
from quant_research.services.price_basis import cash_action_currency, current_frozen_price_basis
from quant_research.services.research_intents import authenticated_exit_policy

REALIZATION_VELOCITY_VERSION = "realization_velocity.v3"


class QuoteClient(Protocol):
    async def get_latest_trade(self, symbol: str) -> dict[str, Any]: ...
    async def get_latest_quote(self, symbol: str) -> dict[str, Any]: ...


def _number(value: float | None) -> float | None:
    return round(value, 12) if value is not None and math.isfinite(value) else None


def sample_log_return_volatility(closes: list[Decimal], lookback: int) -> float | None:
    """Sample standard deviation of the latest completed daily log returns."""

    if len(closes) != lookback + 1 or any(value <= 0 for value in closes):
        return None
    returns = [
        math.log(float(current / previous))
        for previous, current in zip(closes, closes[1:], strict=False)
    ]
    if len(returns) < 2:
        return None
    return statistics.stdev(returns)


def adjust_closes_for_corporate_actions(
    closes: list[Decimal],
    dates: list[date],
    coverage: dict[str, Any] | None,
    *,
    as_of: datetime,
) -> list[Decimal]:
    """Apply sourced, already-effective split/dividend factors to raw closes.

    Unknown or incomplete coverage deliberately returns an empty history so the
    caller's FIFO fallback cannot calculate across an unadjusted split.
    """

    raw = [Decimal(str(close)) for close in closes]
    if not raw:
        return raw
    if (
        len(raw) != len(dates)
        or dates != sorted(set(dates))
        or any(not value.is_finite() or value <= 0 for value in raw)
    ):
        return []
    if not isinstance(coverage, dict) or coverage.get("contract") != "share-actions.v1":
        return []
    if coverage.get("complete") is not True or not isinstance(coverage.get("actions"), list):
        return []
    if any(not isinstance(action, dict) for action in coverage["actions"]):
        return []
    try:
        if coverage.get("source") != "alpaca_corporate_actions":
            return []
        if coverage.get("availability_basis") not in {"observed", "historical_public_source"}:
            return []
        observed = datetime.fromisoformat(str(coverage["observed_at"]).replace("Z", "+00:00"))
        observed = observed if observed.tzinfo else observed.replace(tzinfo=UTC)
        if coverage.get("availability_basis") == "observed" and observed > as_of:
            return []
        completed = latest_completed_us_equity_session(as_of)
        if (
            date.fromisoformat(str(coverage["start"])) > dates[0]
            or date.fromisoformat(str(coverage["end"])) < completed
        ):
            return []
        adjusted = raw[:]
        for action in sorted(
            coverage["actions"],
            key=lambda item: (
                str(item.get("effective_date")),
                "split" not in str(item.get("type")),
            ),
        ):
            if (
                not isinstance(action, dict)
                or not action.get("id")
                or not action.get("source_reference")
            ):
                return []
            effective = date.fromisoformat(str(action["effective_date"]))
            process = date.fromisoformat(str(action["process_date"]))
            if effective <= dates[0] or effective > completed:
                continue
            kind = str(action["type"]).casefold()
            cash_dividend = "dividend" in kind and "stock" not in kind
            if not cash_dividend and process > as_of.date():
                continue
            factor = Decimal(1)
            if "split" in kind:
                new_rate = Decimal(str(action.get("new_rate")))
                old_rate = Decimal(str(action.get("old_rate")))
                if (
                    not new_rate.is_finite()
                    or not old_rate.is_finite()
                    or min(new_rate, old_rate) <= 0
                ):
                    return []
                factor = Decimal(1) / (new_rate / old_rate)
            elif cash_dividend:
                if cash_action_currency(action, cutoff=as_of) is None:
                    return []
                retrieved = aware_datetime(
                    datetime.fromisoformat(str(action["retrieved_at"]).replace("Z", "+00:00"))
                )
                if coverage.get("availability_basis") == "observed" and retrieved > as_of:
                    return []
                cash = action.get("cash", action.get("rate"))
                if cash is None:
                    return []
                cash_amount = Decimal(str(cash))
                if not cash_amount.is_finite() or cash_amount < 0:
                    return []
                prior = [
                    price for price, day in zip(adjusted, dates, strict=True) if day < effective
                ]
                if not prior:
                    continue
                previous = prior[-1]
                factor = (previous - cash_amount) / previous
                if factor <= 0:
                    return []
            else:
                return []
            for index, day in enumerate(dates):
                if day < effective:
                    adjusted[index] *= factor
        return adjusted
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return []


def corporate_action_adjusted_closes(
    session: Session,
    security_id: object,
    bars: list[Any],
    *,
    as_of: datetime,
) -> list[Decimal]:
    """Load the latest point-in-time ledger before applying the shared adjustment."""

    snapshot = session.scalar(
        select(FundamentalSnapshot)
        .where(
            FundamentalSnapshot.security_id == security_id,
            FundamentalSnapshot.as_of <= as_of,
        )
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    return adjust_closes_for_corporate_actions(
        [Decimal(str(bar.close)) for bar in bars],
        [bar.timestamp.date() for bar in bars],
        snapshot.metrics.get("share_actions_coverage") if snapshot else None,
        as_of=as_of,
    )


@dataclass(frozen=True)
class RealizationPriority:
    target_return: float
    net_target_return: float
    target_window: float
    daily_volatility: float | None
    move_sessions: float | None
    quality_weight: float
    realization_velocity_bps: float | None
    accelerated: bool
    fallback_reason: str | None


@dataclass(frozen=True)
class FrozenExitPolicy:
    base_target: Decimal | None
    downside_value: Decimal | None
    maximum_holding_days: int
    exit_policy: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QuoteObservation:
    price: Decimal | None
    timestamp: datetime | None
    blocker: str | None
    market_price: dict[str, Any] | None = None
    quote_fallback_rejection: str | None = None


def calculate_realization_priority(
    *,
    observed_quote: Decimal,
    base_target: Decimal,
    execution_score: float,
    closes: list[Decimal],
    volatility_lookback: int,
    minimum_net_target_return: float,
    round_trip_cost_bps: float,
) -> RealizationPriority:
    """Calculate deterministic priority components without changing trade eligibility."""

    target_return_decimal = base_target / observed_quote - 1
    net_target_return_decimal = target_return_decimal - Decimal(str(round_trip_cost_bps)) / Decimal(
        "10000"
    )
    target_return = float(target_return_decimal)
    net_target_return = float(net_target_return_decimal)
    quality_weight = min(max(execution_score / 100, 0), 1)
    volatility = sample_log_return_volatility(closes, volatility_lookback)
    move_sessions: float | None = None
    velocity: float | None = None
    fallback_reason: str | None = None
    if volatility is None:
        fallback_reason = "insufficient_daily_returns"
    elif volatility <= 0:
        fallback_reason = "zero_daily_volatility"
    else:
        move_sessions = max(
            1.0,
            (math.log(float(base_target / observed_quote)) / volatility) ** 2,
        )
        velocity = 10_000 * quality_weight * net_target_return / move_sessions
        if net_target_return_decimal < Decimal(str(minimum_net_target_return)):
            fallback_reason = "net_target_return_below_floor"
    return RealizationPriority(
        target_return=target_return,
        net_target_return=net_target_return,
        target_window=target_return,
        daily_volatility=volatility,
        move_sessions=move_sessions,
        quality_weight=quality_weight,
        realization_velocity_bps=velocity,
        accelerated=fallback_reason is None,
        fallback_reason=fallback_reason,
    )


def _frozen_exit_policy(intent: ApprovedTradeIntentRecord) -> FrozenExitPolicy:
    try:
        exit_policy = authenticated_exit_policy(intent)
    except ValueError:
        return FrozenExitPolicy(None, None, 252)
    try:
        base = Decimal(str(exit_policy["base_value_review_price"]))
        downside = Decimal(str(exit_policy["downside_review_price"]))
    except (KeyError, TypeError, ValueError):
        base = None
        downside = None
    try:
        maximum_holding_days = max(int(exit_policy.get("maximum_holding_days", 252)), 1)
    except (TypeError, ValueError):
        maximum_holding_days = 252
    return FrozenExitPolicy(base, downside, maximum_holding_days, exit_policy)


def quote_observation(
    raw_quote: dict[str, Any] | BaseException,
    *,
    generated_at: datetime,
    entry_ceiling: Decimal,
    downside_value: Decimal | None,
    maximum_age_seconds: int,
    raw_book: dict[str, Any] | BaseException | None = None,
    maximum_spread_fraction: float | None = None,
) -> QuoteObservation:
    """Price a buy from a fresh trade, else from the ask of a fresh, tight quote."""

    if isinstance(raw_quote, BaseException):
        if not isinstance(raw_quote, Exception):
            raise raw_quote
        return QuoteObservation(None, None, f"quote_unavailable:{type(raw_quote).__name__}")
    try:
        price, timestamp = latest_trade(raw_quote)
    except PARSE_ERRORS as error:
        return QuoteObservation(None, None, f"quote_unavailable:{type(error).__name__}")
    try:
        market = trade_market_price(
            price, timestamp, side="buy", now=generated_at, maximum_age_seconds=maximum_age_seconds
        )
        if market is None:
            if raw_book is None or maximum_spread_fraction is None:
                return QuoteObservation(price, timestamp, "stale_or_future_quote")
            market = quote_market_price(
                raw_book,
                side="buy",
                now=generated_at,
                maximum_age_seconds=maximum_age_seconds,
                maximum_spread_fraction=maximum_spread_fraction,
                trade_price=price,
                trade_as_of=timestamp,
            )
    except StaleMarketPrice as error:
        return QuoteObservation(
            price, timestamp, "stale_or_future_quote", quote_fallback_rejection=str(error)
        )
    price, timestamp = market.price, market.as_of
    blocker: str | None = None
    if price <= 0:
        blocker = "nonpositive_quote"
    elif downside_value is not None and price <= downside_value:
        blocker = "downside_threshold_breached"
    elif price > entry_ceiling:
        blocker = "above_entry_ceiling"
    return QuoteObservation(price, timestamp, blocker, market.metadata())


def order_queue_items(items: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    """Apply the versioned deterministic tie-break chain and assign both ranks."""

    items = [dict(item) for item in items]
    accelerated = sorted(
        (item for item in items if item["state"] == "accelerated"),
        key=lambda item: (
            -float(item["realization_velocity_bps"]),
            float(item["target_window"]),
            -float(item["execution_quality_score"]),
            item["intent_created_at"],
            item["intent_id"],
        ),
    )
    fallbacks = sorted(
        (item for item in items if item["state"] == "fifo_fallback"),
        key=lambda item: (int(item["fifo_rank"]), item["intent_id"]),
    )
    blocked = sorted(
        (item for item in items if item["state"] == "blocked"),
        key=lambda item: (int(item["fifo_rank"]), item["intent_id"]),
    )
    velocity_order = [*accelerated, *fallbacks, *blocked]
    for rank, item in enumerate(velocity_order, start=1):
        item["velocity_rank"] = rank
    selected = (
        sorted(items, key=lambda item: (int(item["fifo_rank"]), item["intent_id"]))
        if mode == "fifo"
        else velocity_order
    )
    for rank, item in enumerate(selected, start=1):
        item["rank"] = rank
    return selected


class PaperEntryQueueService:
    """Build and verify immutable paper-entry queue publications."""

    def __init__(self, session: Session, settings: Settings, client: QuoteClient | None) -> None:
        self.session = session
        self.settings = settings
        self.client = client

    def _pending_rows(
        self,
    ) -> list[tuple[ApprovedTradeIntentRecord, ResearchApproval, Candidate, Security]]:
        now = utc_now()
        rows = list(
            self.session.execute(
                select(ApprovedTradeIntentRecord, ResearchApproval, Candidate, Security)
                .join(
                    ResearchApproval,
                    ResearchApproval.id == ApprovedTradeIntentRecord.approval_id,
                )
                .join(Candidate, Candidate.id == ResearchApproval.candidate_id)
                .join(Security, Security.id == ApprovedTradeIntentRecord.security_id)
                .where(
                    ResearchApproval.reviewer == "contextual-autonomous-policy",
                    ApprovedTradeIntentRecord.expires_at > now,
                    ~select(TradeIntentInvalidation.id)
                    .where(TradeIntentInvalidation.trade_intent_id == ApprovedTradeIntentRecord.id)
                    .exists(),
                    ~select(PaperExecutionRecord.id)
                    .where(
                        PaperExecutionRecord.trade_intent_id == ApprovedTradeIntentRecord.id,
                        PaperExecutionRecord.side == "buy",
                    )
                    .exists(),
                )
                .order_by(ApprovedTradeIntentRecord.created_at, ApprovedTradeIntentRecord.id)
            )
            .tuples()
            .all()
        )
        newest_by_security = {row[0].security_id: row for row in rows}
        return sorted(
            newest_by_security.values(),
            key=lambda row: (row[0].created_at, row[0].id),
        )

    def _priority(
        self,
        *,
        observation: QuoteObservation,
        policy: FrozenExitPolicy,
        candidate: Candidate,
        closes: list[Decimal],
    ) -> RealizationPriority | None:
        if (
            observation.price is None
            or observation.price <= 0
            or policy.base_target is None
            or policy.base_target <= 0
        ):
            return None
        return calculate_realization_priority(
            observed_quote=observation.price,
            base_target=policy.base_target,
            execution_score=execution_quality_score(
                candidate.final_score, candidate.score_components
            ),
            closes=closes,
            volatility_lookback=self.settings.autonomous_paper_priority_volatility_lookback,
            minimum_net_target_return=(self.settings.autonomous_paper_priority_min_net_return),
            round_trip_cost_bps=self.settings.backtest_round_trip_cost_bps,
        )

    def _queue_item(
        self,
        *,
        fifo_rank: int,
        row: tuple[ApprovedTradeIntentRecord, ResearchApproval, Candidate, Security],
        raw_quote: dict[str, Any] | BaseException,
        closes: list[Decimal],
        generated_at: datetime,
        earnings_calendar: EarningsCalendarSnapshot | None,
        raw_book: dict[str, Any] | BaseException | None = None,
    ) -> dict[str, Any]:
        intent, approval, candidate, security = row
        frozen_policy = _frozen_exit_policy(intent)
        raw_observation = quote_observation(
            raw_quote,
            generated_at=generated_at,
            entry_ceiling=Decimal("Infinity"),
            downside_value=None,
            maximum_age_seconds=self.settings.paper_quote_max_age_seconds,
            raw_book=raw_book,
            maximum_spread_fraction=self.settings.paper_quote_max_spread_fraction,
        )
        price_basis = None
        policy = frozen_policy
        entry_ceiling: Decimal | None = None
        if (
            raw_observation.price is not None
            and raw_observation.timestamp is not None
            and not raw_observation.blocker
        ):
            price_basis = current_frozen_price_basis(
                self.session,
                intent,
                price_as_of=raw_observation.timestamp,
                source_cutoff=generated_at,
            )
            if price_basis.valuation_available:
                entry_ceiling = price_basis.valuation_price(intent.entry_ceiling)
                policy = FrozenExitPolicy(
                    price_basis.valuation_price(frozen_policy.base_target),
                    price_basis.valuation_price(frozen_policy.downside_value),
                    frozen_policy.maximum_holding_days,
                    frozen_policy.exit_policy,
                )
                observation = (
                    quote_observation(
                        raw_quote,
                        generated_at=generated_at,
                        entry_ceiling=entry_ceiling,
                        downside_value=(
                            None
                            if intrinsic_value_monitoring(policy.exit_policy)
                            else policy.downside_value
                        ),
                        maximum_age_seconds=self.settings.paper_quote_max_age_seconds,
                        raw_book=raw_book,
                        maximum_spread_fraction=self.settings.paper_quote_max_spread_fraction,
                    )
                    if entry_ceiling is not None
                    else QuoteObservation(
                        raw_observation.price,
                        raw_observation.timestamp,
                        "incomplete_frozen_entry_policy",
                        raw_observation.market_price,
                    )
                )
            else:
                observation = QuoteObservation(
                    raw_observation.price,
                    raw_observation.timestamp,
                    "price_basis_unavailable",
                    raw_observation.market_price,
                )
        else:
            observation = raw_observation
        blocker = observation.blocker
        from quant_research.services.filing_coverage import (
            authenticate_approval_source_observations,
        )

        try:
            authenticate_approval_source_observations(approval, intent, current_as_of=generated_at)
        except ValueError:
            blocker = "approval_source_observation_unreconciled"
        if blocker is None and observation.price is not None and price_basis is not None:
            explicit = price_break_trigger(
                policy.exit_policy,
                price=observation.price,
                evaluated_at=generated_at,
                factor=price_basis.factor,
                cash_offset=price_basis.cash_offset,
            )
            if explicit is not None:
                blocker = "explicit_price_stop_triggered:" + explicit
        if blocker is None and (
            entry_ceiling is None or policy.base_target is None or policy.downside_value is None
        ):
            blocker = "incomplete_frozen_entry_policy"
        if blocker is None:
            blocker = earnings_entry_blocker(
                earnings_calendar,
                security.ticker,
                now=generated_at,
                sessions=self.settings.paper_entry_earnings_block_sessions,
            )
        priority = self._priority(
            observation=observation,
            policy=policy,
            candidate=candidate,
            closes=closes,
        )
        fallback_reason = (
            priority.fallback_reason if priority is not None else "missing_frozen_target_or_quote"
        )
        execution_score = execution_quality_score(candidate.final_score, candidate.score_components)
        return {
            "intent_id": str(intent.id),
            "approval_id": str(approval.id),
            "candidate_id": str(candidate.id),
            "security_id": str(security.id),
            "ticker": security.ticker,
            "fifo_rank": fifo_rank,
            "intent_created_at": aware_datetime(intent.created_at).isoformat(),
            "intent_expires_at": aware_datetime(intent.expires_at).isoformat(),
            "candidate_final_score": _number(candidate.final_score),
            "execution_quality_score": _number(execution_score),
            "base_target": str(policy.base_target) if policy.base_target is not None else None,
            "downside_value": (
                str(policy.downside_value) if policy.downside_value is not None else None
            ),
            "entry_ceiling": str(entry_ceiling) if entry_ceiling is not None else None,
            "maximum_holding_days": policy.maximum_holding_days,
            "exit_policy": policy.exit_policy,
            "price_basis_factor": str(price_basis.factor)
            if price_basis is not None and price_basis.factor is not None
            else None,
            "price_basis_cash_offset": (
                str(price_basis.cash_offset)
                if price_basis is not None and price_basis.cash_offset is not None
                else None
            ),
            "observed_quote": (str(observation.price) if observation.price is not None else None),
            "quote_timestamp": (
                aware_datetime(observation.timestamp).isoformat()
                if observation.timestamp is not None
                else None
            ),
            "market_price": observation.market_price,
            "quote_fallback_rejection": observation.quote_fallback_rejection,
            "usable_return_count": max(len(closes) - 1, 0),
            "target_window": _number(priority.target_window) if priority else None,
            "target_return": _number(priority.target_return) if priority else None,
            "net_target_return": _number(priority.net_target_return) if priority else None,
            "daily_volatility": _number(priority.daily_volatility) if priority else None,
            "move_sessions": _number(priority.move_sessions) if priority else None,
            "quality_weight": _number(priority.quality_weight) if priority else None,
            "realization_velocity_bps": (
                _number(priority.realization_velocity_bps) if priority else None
            ),
            "state": (
                "blocked"
                if blocker
                else "accelerated"
                if priority and priority.accelerated
                else "fifo_fallback"
            ),
            "blocker": blocker,
            "fallback_reason": None if blocker else fallback_reason,
        }

    def _persist_publication(
        self,
        *,
        generated_at: datetime,
        items: list[dict[str, Any]],
        earnings_calendar: EarningsCalendarSnapshot | None,
    ) -> PaperEntryQueuePublication:
        if not items:
            latest = self.session.scalar(
                select(PaperEntryQueuePublication).order_by(
                    PaperEntryQueuePublication.generated_at.desc(),
                    PaperEntryQueuePublication.created_at.desc(),
                )
            )
            if (
                latest is not None
                and latest.generated_at.date() == generated_at.date()
                and latest.strategy_version == REALIZATION_VELOCITY_VERSION
                and latest.priority_mode == self.settings.autonomous_paper_entry_priority_mode
                and not latest.payload.get("items")
            ):
                return latest
        payload = {
            "strategy_version": REALIZATION_VELOCITY_VERSION,
            "priority_mode": self.settings.autonomous_paper_entry_priority_mode,
            "generated_at": generated_at.isoformat(),
            "settings": {
                "volatility_lookback": (
                    self.settings.autonomous_paper_priority_volatility_lookback
                ),
                "minimum_net_target_return": (
                    self.settings.autonomous_paper_priority_min_net_return
                ),
                "round_trip_cost_bps": self.settings.backtest_round_trip_cost_bps,
                "quote_max_age_seconds": self.settings.paper_quote_max_age_seconds,
                "quote_max_spread_fraction": self.settings.paper_quote_max_spread_fraction,
                "earnings_block_sessions": self.settings.paper_entry_earnings_block_sessions,
            },
            "earnings_calendar_snapshot_id": (
                str(earnings_calendar.id) if earnings_calendar is not None else None
            ),
            "items": items,
        }
        publication = PaperEntryQueuePublication(
            strategy_version=REALIZATION_VELOCITY_VERSION,
            priority_mode=self.settings.autonomous_paper_entry_priority_mode,
            generated_at=generated_at,
            payload=payload,
            payload_sha256=hash_payload(payload),
        )
        self.session.add(publication)
        self.session.commit()
        return publication

    async def _market_observation(
        self, ticker: str, generated_at: datetime
    ) -> tuple[dict[str, Any] | BaseException, dict[str, Any] | BaseException | None]:
        """The latest trade and, only when that trade is stale, the latest quote."""

        assert self.client is not None
        try:
            raw_trade = await self.client.get_latest_trade(ticker)
        except Exception as error:
            return error, None
        if not trade_needs_quote_fallback(
            raw_trade,
            now=generated_at,
            maximum_age_seconds=self.settings.paper_quote_max_age_seconds,
        ):
            return raw_trade, None
        try:
            return raw_trade, await self.client.get_latest_quote(ticker)
        except Exception as error:
            return raw_trade, error

    async def publish(self, *, allowed_security_ids: set[UUID] | None = None) -> dict[str, Any]:
        generated_at = utc_now()
        rows = [
            row
            for row in self._pending_rows()
            if allowed_security_ids is None or row[0].security_id in allowed_security_ids
        ]
        if self.client is None:
            raise RuntimeError("a quote client is required to publish the paper entry queue")
        observations = await asyncio.gather(
            *(self._market_observation(security.ticker, generated_at) for *_, security in rows)
        )
        earnings_calendar = current_earnings_calendar(self.session, generated_at) if rows else None
        histories = completed_price_bars_by_security(
            self.session,
            (intent.security_id for intent, *_ in rows),
            as_of=generated_at,
            sessions=self.settings.autonomous_paper_priority_volatility_lookback + 1,
        )
        adjusted_histories = {
            security_id: corporate_action_adjusted_closes(
                self.session,
                security_id,
                bars,
                as_of=generated_at,
            )
            for security_id, bars in histories.items()
        }
        items = [
            self._queue_item(
                fifo_rank=fifo_rank,
                row=row,
                raw_quote=raw_quote,
                raw_book=raw_book,
                closes=adjusted_histories.get(row[0].security_id, []),
                generated_at=generated_at,
                earnings_calendar=earnings_calendar,
            )
            for fifo_rank, (row, (raw_quote, raw_book)) in enumerate(
                zip(rows, observations, strict=True), start=1
            )
        ]
        selected = order_queue_items(items, self.settings.autonomous_paper_entry_priority_mode)
        publication = self._persist_publication(
            generated_at=generated_at,
            items=selected,
            earnings_calendar=earnings_calendar,
        )
        return self.publication_payload(publication)

    def latest(self) -> dict[str, Any] | None:
        publication = self.session.scalar(
            select(PaperEntryQueuePublication).order_by(
                PaperEntryQueuePublication.generated_at.desc(),
                PaperEntryQueuePublication.created_at.desc(),
            )
        )
        return self.publication_payload(publication) if publication else None

    @staticmethod
    def publication_payload(publication: PaperEntryQueuePublication) -> dict[str, Any]:
        if hash_payload(publication.payload) != publication.payload_sha256:
            raise RuntimeError("paper entry queue publication hash verification failed")
        return {
            "publication_id": str(publication.id),
            "payload_sha256": publication.payload_sha256,
            **publication.payload,
        }
