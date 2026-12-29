from __future__ import annotations

import random
import statistics
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import accumulate
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    PaperEntryQueuePublication,
    PaperExecutionEvent,
    PaperExecutionRecord,
    PaperPathKillEvent,
    PriceBar,
    ResearchApproval,
    Security,
)
from quant_research.domain.enums import DetectorType
from quant_research.domain.falsifiers import intrinsic_value_monitoring
from quant_research.payload_hash import hash_payload
from quant_research.services.daily_bars import (
    available_price_bar_predicate,
    canonical_daily_bars,
)
from quant_research.services.entry_priority import (
    REALIZATION_VELOCITY_VERSION,
    PaperEntryQueueService,
)
from quant_research.services.market_calendar import (
    NEW_YORK,
    daily_observation_available_at,
    latest_completed_us_equity_session,
)
from quant_research.services.market_features import (
    active_benchmarks_by_ticker,
    benchmark_ticker,
)
from quant_research.services.paper_case_checks import is_terminally_settled
from quant_research.services.price_basis import current_frozen_price_basis
from quant_research.services.research_intents import invalidate_trade_intents

UNATTRIBUTED_PATH = "unattributed"
# A benchmark close older than this is not a fair proxy for the fill session.
BENCHMARK_LOOKBACK_DAYS = 5
BOOTSTRAP_RESAMPLES = 2_000
BOOTSTRAP_CONFIDENCE = 0.90


def candidate_path(detector_type: DetectorType | None) -> str:
    """The entry path a paper position is attributed to: its candidate's detector."""

    # A candidate built in this session may still carry the raw string value.
    return DetectorType(detector_type).value if detector_type is not None else UNATTRIBUTED_PATH


def paths_by_intent(session: Session, intent_ids: Iterable[UUID]) -> dict[UUID, str]:
    rows = session.execute(
        select(ApprovedTradeIntentRecord.id, Candidate.detector_type)
        .join(ResearchApproval, ResearchApproval.id == ApprovedTradeIntentRecord.approval_id)
        .join(Candidate, Candidate.id == ResearchApproval.candidate_id)
        .where(ApprovedTradeIntentRecord.id.in_(set(intent_ids)))
    )
    return {intent_id: candidate_path(detector_type) for intent_id, detector_type in rows}


def tripped_paths(session: Session) -> set[str]:
    """Paths with a recorded kill-rule trip. A trip never releases itself."""

    return set(session.scalars(select(PaperPathKillEvent.path)))


@dataclass(frozen=True)
class RealizedLot:
    path: str
    security_id: UUID
    entered_at: datetime
    exited_at: datetime
    invested: Decimal
    gross: Decimal
    net: Decimal
    downside_exit: bool
    # The sale that closed this lot.
    exit_execution_id: UUID | None = None

    @property
    def holding_days(self) -> float:
        return max((self.exited_at - self.entered_at).total_seconds() / 86_400, 0)


@dataclass
class _LotAccounting:
    entries: list[PaperExecutionRecord]
    events_by_execution: dict[UUID, list[PaperExecutionEvent]]
    lots: list[RealizedLot] = field(default_factory=list)
    # Signed changes in invested notional per path: + at entry, - at each sale.
    exposure: dict[str, list[tuple[datetime, Decimal]]] = field(default_factory=dict)
    entry_ages: list[float] = field(default_factory=list)
    open_entry_lots: int = 0
    price_basis_exclusions: list[dict[str, str]] = field(default_factory=list)
    excluded_exit_lots: int = 0

    def exclude(self, entry: PaperExecutionRecord, reason: str, exit_lots: int) -> None:
        self.price_basis_exclusions.append({"entry_execution_id": str(entry.id), "reason": reason})
        self.excluded_exit_lots += exit_lots


def _running_drawdowns(nets: Iterable[Decimal]) -> Iterator[tuple[Decimal, Decimal]]:
    """Cumulative net P&L and its drawdown from the running peak, after each lot."""

    peak = cumulative = Decimal("0")
    for net in nets:
        cumulative += net
        peak = max(peak, cumulative)
        yield cumulative, peak - cumulative


def _bootstrap_lower_bound(values: list[float]) -> float | None:
    """One-sided lower confidence bound of the mean; seeded so the same lots give the same bound."""

    if len(values) < 2:
        return None
    rng = random.Random(0)
    count = len(values)
    means = sorted(sum(rng.choices(values, k=count)) / count for _ in range(BOOTSTRAP_RESAMPLES))
    return means[int((1 - BOOTSTRAP_CONFIDENCE) * BOOTSTRAP_RESAMPLES)]


def kill_rule(
    settings: Settings, reason: str | None = None, tripped_at: datetime | None = None
) -> dict[str, Any]:
    return {
        "status": "tripped" if reason else "clear",
        "minimum_lots": settings.paper_path_kill_min_lots,
        "maximum_drawdown_to_capital": settings.paper_path_kill_max_drawdown,
        "net_excess_floor": settings.paper_path_kill_excess_floor,
        "reason": reason,
        "tripped_at": tripped_at,
    }


def path_scorecard(
    path: str,
    lots: list[tuple[RealizedLot, Decimal | None]],
    exposure: list[tuple[datetime, Decimal]],
    settings: Settings,
) -> dict[str, Any]:
    """Score one entry path against its sector benchmarks and replay its kill rule.

    The kill rule is replayed after every realized lot in exit order and reports the
    first trip, even if later lots recover. The excess floor, when set, needs the minimum number
    of benchmarked lots; the drawdown limit needs the minimum number of realized lots.
    The capital base is the path's peak concurrent invested notional so far.
    """

    changes = sorted(exposure, key=lambda item: item[0])
    change_times = [at for at, _ in changes]
    capital_bases = list(accumulate(accumulate(change for _, change in changes), max))
    kill_min_lots = settings.paper_path_kill_min_lots
    floor = settings.paper_path_kill_excess_floor
    excess_floor = None if floor is None else Decimal(str(floor))
    kill_drawdown = Decimal(str(settings.paper_path_kill_max_drawdown))
    ordered = sorted(lots, key=lambda item: item[0].exited_at)
    cumulative_net = sum((lot.net for lot, _ in ordered), Decimal("0"))
    drawdown = cumulative_excess = Decimal("0")
    excess_returns: list[float] = []
    trip: tuple[str, datetime] | None = None
    running = _running_drawdowns(lot.net for lot, _ in ordered)
    for count, ((lot, benchmark_return), (_, lot_drawdown)) in enumerate(
        zip(ordered, running, strict=True), start=1
    ):
        drawdown = max(drawdown, lot_drawdown)
        if benchmark_return is not None:
            excess = lot.net - lot.invested * benchmark_return
            cumulative_excess += excess
            excess_returns.append(float(excess / lot.invested))
        index = bisect_right(change_times, lot.exited_at) - 1
        capital_base = capital_bases[index] if index >= 0 else Decimal("0")
        if trip is not None or capital_base <= 0:
            continue
        if (
            excess_floor is not None
            and len(excess_returns) >= kill_min_lots
            and cumulative_excess / capital_base < excess_floor
        ):
            trip = ("cumulative_net_excess_below_floor", lot.exited_at)
        elif count >= kill_min_lots and drawdown / capital_base > kill_drawdown:
            trip = ("drawdown_above_limit", lot.exited_at)

    capital_base = capital_bases[-1] if capital_bases else Decimal("0")
    lower_bound = _bootstrap_lower_bound(excess_returns)
    drawdown_to_capital = drawdown / capital_base if capital_base > 0 else None
    if len(ordered) < settings.paper_path_gate_min_lots:
        gate_status = "insufficient_sample"
    elif len(excess_returns) < len(ordered):
        gate_status = "benchmark_incomplete"
    elif (
        lower_bound is None
        or lower_bound <= 0
        or drawdown_to_capital is None
        or drawdown_to_capital > Decimal(str(settings.paper_path_gate_max_drawdown))
    ):
        gate_status = "failing"
    else:
        gate_status = "passing"
    return {
        "path": path,
        "realized_exit_lots": len(ordered),
        "benchmarked_exit_lots": len(excess_returns),
        "modeled_net_realized_pnl": str(cumulative_net),
        "net_excess_pnl": str(cumulative_excess),
        "mean_net_excess_return": (statistics.fmean(excess_returns) if excess_returns else None),
        "net_excess_return_lower_bound": lower_bound,
        "capital_base": str(capital_base),
        "net_excess_to_capital": (
            str(cumulative_excess / capital_base) if capital_base > 0 else None
        ),
        "drawdown_to_capital": (
            str(drawdown_to_capital) if drawdown_to_capital is not None else None
        ),
        "profit_gate": {
            "status": gate_status,
            "minimum_lots": settings.paper_path_gate_min_lots,
            "maximum_drawdown_to_capital": settings.paper_path_gate_max_drawdown,
        },
        "kill_rule": kill_rule(settings, *trip) if trip else kill_rule(settings),
    }


def _fill_time(execution: PaperExecutionRecord, events: list[PaperExecutionEvent]) -> datetime:
    for event in events:
        raw = event.payload.get("filled_at")
        if raw:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return execution.last_broker_event_at or execution.submitted_at or execution.created_at


def simulate_fifo_counterfactual(
    *,
    entry_price: Decimal,
    base_target: Decimal,
    downside_value: Decimal,
    maximum_holding_days: int,
    future_bars: list[PriceBar],
    round_trip_cost_bps: float,
    exit_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Conservative prospective replay: downside wins same-session target ties."""

    if intrinsic_value_monitoring(exit_policy):
        return {
            "status": "unavailable",
            "reason": "source_monitoring_requires_evidence_replay",
        }
    exit_price: Decimal | None = None
    reason: str | None = None
    sessions = 0
    for sessions, bar in enumerate(future_bars[:maximum_holding_days], start=1):
        if bar.low <= downside_value:
            exit_price = downside_value
            reason = "downside_threshold_reached"
            break
        if bar.high >= base_target:
            exit_price = base_target
            reason = "base_value_target_reached"
            break
        if sessions == maximum_holding_days:
            exit_price = bar.close
            reason = "maximum_holding_period_reached"
    if exit_price is None:
        return {"status": "open", "observed_sessions": sessions}
    gross = exit_price - entry_price
    modeled_net = gross - entry_price * Decimal(str(round_trip_cost_bps / 10_000))
    return {
        "status": "realized",
        "reason": reason,
        "holding_sessions": sessions,
        "gross_pnl_per_share": str(gross),
        "modeled_net_pnl_per_share": str(modeled_net),
        "capital_days_per_share": str(entry_price * sessions),
    }


class PaperStrategyScorecardService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    def scorecard(self) -> dict[str, Any]:
        # Counted from the research account's metrics start; the kill rules still see every lot.
        start = self.settings.research_account_metrics_start
        accounting = self._lot_accounting(
            entered_since=None if start is None else datetime.combine(start, time(0), NEW_YORK)
        )
        lots = accounting.lots
        gross_total = sum((lot.gross for lot in lots), Decimal("0"))
        net_total = sum((lot.net for lot in lots), Decimal("0"))
        capital_days = sum(
            (lot.invested * Decimal(str(lot.holding_days)) for lot in lots), Decimal("0")
        )
        holding_days = [lot.holding_days for lot in lots]
        realized_lots = len(lots)
        wins = sum(lot.net > 0 for lot in lots)
        downside_exits = sum(lot.downside_exit for lot in lots)
        maximum_drawdown = max(
            (
                drawdown
                for _, drawdown in _running_drawdowns(
                    lot.net for lot in sorted(lots, key=lambda lot: lot.exited_at)
                )
            ),
            default=Decimal("0"),
        )
        entry_ages = accounting.entry_ages
        price_basis_exclusions = accounting.price_basis_exclusions
        per_1000 = net_total / capital_days * Decimal("1000") if capital_days > 0 else None
        window_counts = [
            {"days": days, "eligible_entry_lots": sum(age >= days for age in entry_ages)}
            for days in (20, 60, 120)
        ]
        outcome_maturity = (
            "mature"
            if realized_lots >= 20 and window_counts[-1]["eligible_entry_lots"] >= 1
            else "developing"
            if realized_lots > 0 or window_counts[0]["eligible_entry_lots"] > 0
            else "not_mature"
        )
        realized_pnl_coverage_status = (
            "unavailable"
            if accounting.excluded_exit_lots > 0 and realized_lots == 0
            else "partial"
            if price_basis_exclusions
            else "complete"
        )
        monetary_totals_available = realized_pnl_coverage_status != "unavailable"
        return {
            "strategy_version": REALIZATION_VELOCITY_VERSION,
            "round_trip_cost_bps": self.settings.backtest_round_trip_cost_bps,
            "realized_exit_lots": realized_lots,
            "gross_realized_pnl": str(gross_total) if monetary_totals_available else None,
            "modeled_net_realized_pnl": str(net_total) if monetary_totals_available else None,
            "capital_days": str(capital_days) if monetary_totals_available else None,
            "net_pnl_per_1000_capital_days": (
                str(per_1000) if monetary_totals_available and per_1000 is not None else None
            ),
            "median_holding_days": statistics.median(holding_days) if holding_days else None,
            "win_rate": wins / realized_lots if realized_lots else None,
            "downside_exit_rate": downside_exits / realized_lots if realized_lots else None,
            "cumulative_realized_pnl_drawdown": (
                str(maximum_drawdown) if monetary_totals_available else None
            ),
            "realized_pnl_coverage_status": realized_pnl_coverage_status,
            "price_basis_excluded_entry_lots": len(price_basis_exclusions),
            "price_basis_excluded_exit_lots": accounting.excluded_exit_lots,
            "price_basis_exclusions": price_basis_exclusions,
            "research_maturity": "experimental",
            "outcome_maturity": outcome_maturity,
            "sample_sufficient": outcome_maturity == "mature" and not price_basis_exclusions,
            "observed_entry_lots": len(accounting.entries),
            "open_entry_lots": accounting.open_entry_lots,
            "oldest_entry_days": max(entry_ages) if entry_ages else None,
            "evidence_windows": window_counts,
            "paths": self._recorded_path_scorecards(accounting),
            "mae_mfe_status": "unavailable",
            "fifo_counterfactual": self._fifo_counterfactual(
                accounting.entries, accounting.events_by_execution
            ),
        }

    def record_path_kill_trips(self) -> list[str]:
        """Record each attributed path whose replay has newly tripped and void its live intents.

        The trip, and the invalidation of the path's approved-but-unfilled intents, commit
        together, so neither the entry queue nor recovery can act on that path again.
        """

        accounting = self._lot_accounting()
        unrecorded = set(accounting.exposure) - tripped_paths(self.session) - {UNATTRIBUTED_PATH}
        tripped = [
            path
            for path in self._path_scorecards(accounting, unrecorded)
            if path["kill_rule"]["status"] == "tripped"
        ]
        for path in tripped:
            kill_rule = path["kill_rule"]
            evidence = {key: value for key, value in path.items() if key != "kill_rule"}
            self.session.add(
                PaperPathKillEvent(
                    path=path["path"],
                    reason=kill_rule["reason"],
                    tripped_at=kill_rule["tripped_at"],
                    evidence=evidence,
                )
            )
            invalidate_trade_intents(
                self.session,
                reason="paper_path_kill_rule",
                observed_hash=hash_payload(evidence),
                detector_type=DetectorType(path["path"]),
                unfilled_only=True,
                details={"path": path["path"], "kill_reason": kill_rule["reason"]},
            )
        if tripped:
            self.session.commit()
        return [path["path"] for path in tripped]

    def realized_lots(self) -> list[RealizedLot]:
        """Closed lots on the corporate-action-adjusted basis the scorecard books."""

        return self._lot_accounting().lots

    def _lot_accounting(self, entered_since: datetime | None = None) -> _LotAccounting:
        executions = list(
            self.session.scalars(
                select(PaperExecutionRecord)
                .where(
                    PaperExecutionRecord.filled_quantity > 0,
                    PaperExecutionRecord.filled_avg_price.is_not(None),
                )
                .order_by(
                    PaperExecutionRecord.created_at,
                    PaperExecutionRecord.attempt_number,
                )
            )
        )
        entries = [
            execution
            for execution in executions
            if execution.side == "buy"
            and (entered_since is None or aware_datetime(execution.created_at) >= entered_since)
        ]
        intents = {
            intent.id: intent
            for intent in self.session.scalars(
                select(ApprovedTradeIntentRecord).where(
                    ApprovedTradeIntentRecord.id.in_({entry.trade_intent_id for entry in entries})
                )
            )
        }
        paths = paths_by_intent(self.session, intents)
        sells_by_intent: dict[UUID, list[PaperExecutionRecord]] = {}
        for execution in executions:
            if execution.side == "sell":
                sells_by_intent.setdefault(execution.trade_intent_id, []).append(execution)
        execution_ids = [execution.id for execution in executions]
        events_by_execution: dict[UUID, list[PaperExecutionEvent]] = {}
        if execution_ids:
            for event in self.session.scalars(
                select(PaperExecutionEvent)
                .where(PaperExecutionEvent.execution_id.in_(execution_ids))
                .order_by(PaperExecutionEvent.event_at)
            ):
                events_by_execution.setdefault(event.execution_id, []).append(event)
        accounting = _LotAccounting(entries=entries, events_by_execution=events_by_execution)
        scorecard_now = utc_now()
        cost_fraction = Decimal(str(self.settings.backtest_round_trip_cost_bps / 10_000))
        for entry in entries:
            sells = sells_by_intent.get(entry.trade_intent_id, [])
            # A source-identified terminal settlement is an accounting closure,
            # not a sale. Its cash and quantity remain audit evidence, so do not
            # synthesize a broker result or claim comprehensive P&L for this lot.
            if is_terminally_settled(self.session, entry):
                accounting.exclude(entry, "terminal_settlement_accounting", len(sells))
                continue
            assert entry.filled_avg_price is not None
            entry_time = _fill_time(entry, events_by_execution.get(entry.id, []))
            accounting.entry_ages.append(
                max(
                    (aware_datetime(scorecard_now) - aware_datetime(entry_time)).total_seconds()
                    / 86_400,
                    0,
                )
            )
            intent = intents.get(entry.trade_intent_id)
            # Realized trade accounting needs a common basis through the fills,
            # not through today. A later date rollover must not erase past P&L.
            basis_as_of = max(
                (
                    aware_datetime(item.first_filled_at)
                    for item in [entry, *sells]
                    if item.first_filled_at is not None
                ),
                default=aware_datetime(entry_time),
            )
            normalized_entry = self._current_execution_terms(
                intent, entry, basis_as_of, scorecard_now
            )
            if normalized_entry is None:
                reason = self._price_basis_reason(intent, entry, basis_as_of, scorecard_now)
                accounting.exclude(entry, reason, len(sells))
                continue
            assert intent is not None
            entry_quantity, entry_price = normalized_entry
            normalized_sells: list[tuple[PaperExecutionRecord, Decimal, Decimal]] = []
            exclusion_reason: str | None = None
            for sell in sells:
                normalized_sell = self._current_execution_terms(
                    intent, sell, basis_as_of, scorecard_now
                )
                if normalized_sell is None:
                    exclusion_reason = self._price_basis_reason(
                        intent, sell, basis_as_of, scorecard_now
                    )
                    break
                sell_quantity, sell_price = normalized_sell
                normalized_sells.append((sell, sell_quantity, sell_price))
            if exclusion_reason is not None:
                accounting.exclude(entry, exclusion_reason, len(sells))
                continue
            path = paths.get(entry.trade_intent_id, UNATTRIBUTED_PATH)
            exposure = accounting.exposure.setdefault(path, [])
            exposure.append((aware_datetime(entry_time), entry_price * entry_quantity))
            remaining = entry_quantity
            for sell, sell_quantity, sell_price in normalized_sells:
                quantity = min(sell_quantity, remaining)
                if quantity <= 0:
                    continue
                remaining -= quantity
                sell_time = aware_datetime(_fill_time(sell, events_by_execution.get(sell.id, [])))
                invested = entry_price * quantity
                gross = (sell_price - entry_price) * quantity
                exposure.append((sell_time, -invested))
                accounting.lots.append(
                    RealizedLot(
                        path=path,
                        security_id=intent.security_id,
                        entered_at=aware_datetime(entry_time),
                        exited_at=sell_time,
                        invested=invested,
                        gross=gross,
                        net=gross - invested * cost_fraction,
                        downside_exit=sell.policy_reason == "downside_threshold_reached",
                        exit_execution_id=sell.id,
                    )
                )
            accounting.open_entry_lots += int(remaining > 0)
        return accounting

    def _benchmark_returns(self, lots: list[RealizedLot]) -> list[Decimal | None]:
        """Sector-benchmark close-to-close return over each lot's entry and exit sessions."""

        if not lots:
            return []
        tickers = {
            security_id: benchmark_ticker(sector)
            for security_id, sector in self.session.execute(
                select(Security.id, Security.sector).where(
                    Security.id.in_({lot.security_id for lot in lots})
                )
            )
        }
        benchmarks = active_benchmarks_by_ticker(self.session, tickers.values())
        now = utc_now()
        completed_through = latest_completed_us_equity_session(now)
        earliest = min(lot.entered_at for lot in lots) - timedelta(days=BENCHMARK_LOOKBACK_DAYS)
        bars = self.session.scalars(
            select(PriceBar).where(
                PriceBar.security_id.in_({benchmark.id for benchmark in benchmarks.values()}),
                PriceBar.timestamp >= earliest,
                available_price_bar_predicate(self.session, now),
            )
        )
        closes: dict[str, list[tuple[date, Decimal]]] = {}
        for (security_id, day), bar in sorted(
            canonical_daily_bars(bars, completed_through=completed_through).items()
        ):
            closes.setdefault(security_id, []).append((day, bar.close))

        def close_on_or_before(series: list[tuple[date, Decimal]], day: date) -> Decimal | None:
            index = bisect_right(series, day, key=lambda item: item[0]) - 1
            if index < 0 or (day - series[index][0]).days > BENCHMARK_LOOKBACK_DAYS:
                return None
            return series[index][1]

        returns: list[Decimal | None] = []
        for lot in lots:
            benchmark = benchmarks.get(tickers.get(lot.security_id, "SPY"))
            series = closes.get(str(benchmark.id), []) if benchmark else []
            exit_day = lot.exited_at.date()
            start = close_on_or_before(series, lot.entered_at.date())
            end = close_on_or_before(series, exit_day) if exit_day <= completed_through else None
            returns.append(end / start - 1 if start and end is not None else None)
        return returns

    def _recorded_path_scorecards(self, accounting: _LotAccounting) -> list[dict[str, Any]]:
        """Path scorecards whose kill status is the recorded trip, the only one that blocks."""

        events = {event.path: event for event in self.session.scalars(select(PaperPathKillEvent))}
        return [
            path
            | {
                "kill_rule": (
                    kill_rule(self.settings, event.reason, aware_datetime(event.tripped_at))
                    if (event := events.get(path["path"])) is not None
                    else kill_rule(self.settings)
                )
            }
            for path in self._path_scorecards(accounting, set(accounting.exposure))
        ]

    def _path_scorecards(self, accounting: _LotAccounting, paths: set[str]) -> list[dict[str, Any]]:
        lots = [lot for lot in accounting.lots if lot.path in paths]
        lots_by_path: dict[str, list[tuple[RealizedLot, Decimal | None]]] = {}
        for lot, benchmark in zip(lots, self._benchmark_returns(lots), strict=True):
            lots_by_path.setdefault(lot.path, []).append((lot, benchmark))
        return [
            path_scorecard(
                path, lots_by_path.get(path, []), accounting.exposure[path], self.settings
            )
            for path in sorted(paths)
        ]

    def _current_execution_terms(
        self,
        intent: ApprovedTradeIntentRecord | None,
        execution: PaperExecutionRecord,
        basis_as_of: datetime,
        source_cutoff: datetime,
    ) -> tuple[Decimal, Decimal] | None:
        if (
            intent is None
            or execution.first_filled_at is None
            or execution.filled_avg_price is None
        ):
            return None
        basis = current_frozen_price_basis(
            self.session,
            intent,
            price_as_of=basis_as_of,
            source_cutoff=source_cutoff,
            frozen_price_timestamp=execution.first_filled_at,
        )
        quantity = basis.quantity(execution.filled_quantity)
        price = basis.price(execution.filled_avg_price)
        if quantity is None or price is None:
            return None
        return quantity, price

    def _price_basis_reason(
        self,
        intent: ApprovedTradeIntentRecord | None,
        execution: PaperExecutionRecord,
        basis_as_of: datetime,
        source_cutoff: datetime,
    ) -> str:
        if intent is None:
            return "missing_approved_trade_intent"
        if execution.first_filled_at is None:
            return "missing_fill_timestamp"
        basis = current_frozen_price_basis(
            self.session,
            intent,
            price_as_of=basis_as_of,
            source_cutoff=source_cutoff,
            frozen_price_timestamp=execution.first_filled_at,
        )
        return basis.reason or "share_action_basis_unproven"

    def _fifo_counterfactual(
        self,
        entries: list[PaperExecutionRecord],
        events_by_execution: dict[UUID, list[PaperExecutionEvent]],
    ) -> dict[str, Any]:
        linked_entries: dict[UUID, PaperExecutionRecord] = {}
        known_by = utc_now()
        completed_through = latest_completed_us_equity_session(known_by)
        for entry in entries:
            events = events_by_execution.get(entry.id, [])
            raw_publication_id = next(
                (
                    str(event.payload["entry_queue_publication_id"])
                    for event in events
                    if event.payload.get("entry_queue_publication_id")
                ),
                None,
            )
            if raw_publication_id is None:
                continue
            try:
                publication_id = UUID(raw_publication_id)
            except (TypeError, ValueError):
                continue
            linked_entries.setdefault(publication_id, entry)
        if not linked_entries:
            return {"comparison_count": 0, "comparisons": []}

        publications = {
            publication.id: publication
            for publication in self.session.scalars(
                select(PaperEntryQueuePublication).where(
                    PaperEntryQueuePublication.id.in_(linked_entries)
                )
            )
        }
        replay_requests: list[tuple[UUID, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        for publication_id, entry in linked_entries.items():
            publication = publications.get(publication_id)
            if publication is None:
                continue
            payload = PaperEntryQueueService.publication_payload(publication)
            tradeable = [item for item in payload["items"] if item["state"] != "blocked"]
            selected = next(
                (item for item in tradeable if item["intent_id"] == str(entry.trade_intent_id)),
                None,
            )
            fifo = min(tradeable, key=lambda item: item["fifo_rank"], default=None)
            if selected is None or fifo is None:
                continue
            replay_requests.append((publication_id, payload, selected, fifo))

        security_ids = {
            UUID(item["security_id"])
            for _, _, selected, fifo in replay_requests
            for item in (selected, fifo)
        }
        earliest_generated = min(
            (datetime.fromisoformat(payload["generated_at"]) for _, payload, *_ in replay_requests),
            default=None,
        )
        observations_by_security: dict[UUID, list[PriceBar]] = {
            security_id: [] for security_id in security_ids
        }
        if security_ids and earliest_generated is not None:
            for bar in self.session.scalars(
                select(PriceBar)
                .where(
                    PriceBar.security_id.in_(security_ids),
                    PriceBar.timestamp > earliest_generated,
                    PriceBar.created_at <= known_by,
                )
                .order_by(PriceBar.security_id, PriceBar.timestamp)
            ):
                if daily_observation_available_at(
                    bar.timestamp, delay_seconds=bar.delay_seconds
                ) <= aware_datetime(bar.created_at):
                    observations_by_security[bar.security_id].append(bar)

        comparisons = [
            {
                "publication_id": str(publication_id),
                "selected": self._replay_item(
                    selected,
                    payload,
                    completed_through,
                    observations_by_security,
                ),
                "fifo_first": self._replay_item(
                    fifo,
                    payload,
                    completed_through,
                    observations_by_security,
                ),
            }
            for publication_id, payload, selected, fifo in replay_requests
        ]
        return {"comparison_count": len(comparisons), "comparisons": comparisons}

    def _replay_item(
        self,
        item: dict[str, Any],
        publication: dict[str, Any],
        completed_through: date,
        observations_by_security: dict[UUID, list[PriceBar]],
    ) -> dict[str, Any]:
        generated = datetime.fromisoformat(publication["generated_at"])
        security_id = UUID(item["security_id"])
        observations = (
            bar
            for bar in observations_by_security.get(security_id, [])
            if aware_datetime(bar.timestamp) > aware_datetime(generated)
        )
        canonical = canonical_daily_bars(observations, completed_through=completed_through)
        bars = [bar for _, bar in sorted(canonical.items(), key=lambda value: value[0][1])]
        required = ("observed_quote", "base_target", "downside_value")
        if any(item.get(key) is None for key in required):
            outcome: dict[str, Any] = {"status": "unavailable"}
        else:
            outcome = simulate_fifo_counterfactual(
                entry_price=Decimal(item["observed_quote"]),
                base_target=Decimal(item["base_target"]),
                downside_value=Decimal(item["downside_value"]),
                maximum_holding_days=int(item["maximum_holding_days"]),
                future_bars=bars,
                round_trip_cost_bps=self.settings.backtest_round_trip_cost_bps,
                exit_policy=item.get("exit_policy"),
            )
        return {
            "intent_id": item["intent_id"],
            "ticker": item["ticker"],
            "fifo_rank": item["fifo_rank"],
            "velocity_rank": item["velocity_rank"],
            **outcome,
        }
