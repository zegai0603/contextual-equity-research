from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.http import is_retryable_http_error
from quant_research.clock import aware_datetime, utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    PaperExecutionEvent,
    PaperExecutionRecord,
    TradeIntentInvalidation,
)
from quant_research.domain.falsifiers import intrinsic_value_monitoring
from quant_research.services.candidate_timing_contract import holding_period_reached
from quant_research.services.paper_case_check_context import (
    build_execution_case_check,
    load_paper_case_check_context,
)
from quant_research.services.paper_case_checks import (
    CASE_CHECK_EVENT_TYPE,
    POSITION_REVIEW_EVENT_TYPE,
    append_case_monitoring_observation,
    evaluate_falsifiers,
    is_pre_lineage_legacy_intent,
    is_terminally_settled,
)
from quant_research.services.paper_execution import (
    RESTING_TARGET_REASON,
    TERMINAL_STATUSES,
    ExecutionClient,
    PaperExecutionError,
    PaperExecutionService,
)
from quant_research.services.paper_execution_ledger import alpaca_target_price
from quant_research.services.paper_market_price import (
    STALE_OR_FUTURE_QUOTE,
    StaleMarketPrice,
    current_market_price,
    stale_message,
)
from quant_research.services.paper_monitoring_controls import effective_monitoring_controls
from quant_research.services.price_basis import (
    current_frozen_price_basis,
    current_open_position_quantity,
)
from quant_research.services.research_intents import authenticated_exit_policy

EXIT_INVALIDATION_REASONS = {"research_snapshot_changed", "risk_proposal_changed"}
MATERIAL_REUNDERWRITING_REASONS = {"new_material_filing_or_event"}


class ExitQuotes(Protocol):
    async def get_latest_trade(self, symbol: str) -> dict[str, Any]: ...
    async def get_latest_quote(self, symbol: str) -> dict[str, Any]: ...


class PositionExitPolicy:
    """Shared position decisions; accepts quotes and state, never an execution client."""

    def __init__(self, session: Session, settings: Settings, client: ExitQuotes) -> None:
        self.session = session
        self.settings = settings
        self.client = client

    async def exit_reason(
        self, entry: PaperExecutionRecord, *, now: datetime | None = None
    ) -> str | None:
        self._record_overdue_evidence_observation(entry, now=now)
        reason = await self._exit_reason(entry, now=now)
        check = build_execution_case_check(
            entry, load_paper_case_check_context(self.session, [entry])
        )
        if check is not None and check.get("recommended_monitoring_decision") == "break":
            return reason or "case_monitoring_break:" + ",".join(
                check.get("reasons") or ["case_check"]
            )
        if (
            self._material_reunderwriting_required(entry)
            and reason == "thesis_or_valuation_invalidated:research_snapshot_changed"
        ):
            return None
        return reason

    def _record_overdue_evidence_observation(
        self, entry: PaperExecutionRecord, *, now: datetime | None = None
    ) -> PaperExecutionEvent | None:
        intent = self.session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
        latest_review = self._latest_position_review(entry)
        review_payload = latest_review.payload if latest_review is not None else {}
        reviewed_deadline = review_payload.get("next_evidence_deadline_at")
        constraints = intent.risk_constraints if intent is not None else {}
        lineage = constraints.get("approval_lineage", {}) if isinstance(constraints, dict) else {}
        strategy = constraints.get("strategy", {}) if isinstance(constraints, dict) else {}
        exit_policy = strategy.get("exit", {}) if isinstance(strategy, dict) else {}
        raw_deadline = reviewed_deadline or exit_policy.get("evidence_deadline_at")
        missing = []
        if latest_review is None and (
            not isinstance(lineage, dict)
            or lineage.get("status") != "frozen"
            or not lineage.get("case_hash")
        ):
            missing.append("frozen_approval_lineage")
        if not raw_deadline:
            missing.append("evidence_deadline_at")
        if missing:
            event = append_case_monitoring_observation(
                self.session,
                entry,
                trigger="approval_contract_unassessable",
                observed={"missing_fields": missing},
                decision="review",
                event_at=aware_datetime(now or utc_now()),
            )
            self.session.commit()
            return event
        try:
            deadline = aware_datetime(
                datetime.fromisoformat(str(raw_deadline).replace("Z", "+00:00"))
            )
        except ValueError:
            return None
        checked_at = aware_datetime(now or utc_now())
        if checked_at < deadline:
            return None
        event = append_case_monitoring_observation(
            self.session,
            entry,
            trigger="evidence_window_overdue",
            observed={
                "evidence_deadline_at": deadline.isoformat(),
            },
            event_at=checked_at,
        )
        self.session.commit()
        return event

    def _latest_position_review(self, entry: PaperExecutionRecord) -> PaperExecutionEvent | None:
        return self.session.scalar(
            select(PaperExecutionEvent)
            .where(
                PaperExecutionEvent.execution_id == entry.id,
                PaperExecutionEvent.event_type == POSITION_REVIEW_EVENT_TYPE,
            )
            .order_by(PaperExecutionEvent.created_at.desc(), PaperExecutionEvent.id.desc())
        )

    def _case_break_observation(self, entry: PaperExecutionRecord) -> PaperExecutionEvent | None:
        observations = self.session.scalars(
            select(PaperExecutionEvent)
            .where(
                PaperExecutionEvent.execution_id == entry.id,
                PaperExecutionEvent.event_type.in_(
                    {CASE_CHECK_EVENT_TYPE, POSITION_REVIEW_EVENT_TYPE}
                ),
                PaperExecutionEvent.event_at >= entry.created_at,
            )
            .order_by(PaperExecutionEvent.created_at.desc(), PaperExecutionEvent.id.desc())
        )
        return next(
            (
                event
                for event in observations
                if event.payload.get("decision") == "break"
                or event.payload.get("outcome") == "break"
            ),
            None,
        )

    def _material_reunderwriting_required(self, entry: PaperExecutionRecord) -> bool:
        latest_review = self._latest_position_review(entry)
        cutoff = latest_review.created_at if latest_review is not None else entry.created_at
        return (
            self.session.scalar(
                select(TradeIntentInvalidation.id).where(
                    TradeIntentInvalidation.trade_intent_id == entry.trade_intent_id,
                    TradeIntentInvalidation.reason.in_(MATERIAL_REUNDERWRITING_REASONS),
                    TradeIntentInvalidation.created_at > cutoff,
                )
            )
            is not None
        )

    async def _exit_reason(
        self, entry: PaperExecutionRecord, *, now: datetime | None = None
    ) -> str | None:
        intent = self.session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
        if intent is None:
            return "approval_chain_missing"
        if is_terminally_settled(self.session, entry):
            return None
        case_break = self._case_break_observation(entry)
        if case_break is not None:
            trigger = str(case_break.payload.get("trigger") or "case_check")
            return f"case_monitoring_break:{trigger}"
        latest_review = self._latest_position_review(entry)
        invalidations = self.session.scalars(
            select(TradeIntentInvalidation)
            .where(
                TradeIntentInvalidation.trade_intent_id == intent.id,
                TradeIntentInvalidation.reason.in_(
                    EXIT_INVALIDATION_REASONS | {"research_case_revision_changed"}
                ),
                TradeIntentInvalidation.created_at > entry.created_at,
            )
            .order_by(TradeIntentInvalidation.created_at.desc())
        )
        for invalidation in invalidations:
            if invalidation.reason == "research_case_revision_changed":
                if str((invalidation.details or {}).get("status")) == "rejected":
                    return "case_monitoring_break:research_case_revision"
                continue
            if latest_review is None or invalidation.created_at > latest_review.created_at:
                return f"thesis_or_valuation_invalidated:{invalidation.reason}"
        lineage = (intent.risk_constraints or {}).get("approval_lineage", {})
        if (
            not isinstance(lineage, dict)
            or lineage.get("status") != "frozen"
            or not lineage.get("case_hash")
        ) and not is_pre_lineage_legacy_intent(intent):
            raise PaperExecutionError("paper position has no frozen approval lineage")
        try:
            exit_policy = authenticated_exit_policy(intent)
        except ValueError as error:
            raise PaperExecutionError(str(error)) from error
        maximum_holding_days = exit_policy.get("maximum_holding_days")
        if maximum_holding_days is None:
            raise PaperExecutionError("paper position has no approved maximum holding period")
        if entry.first_filled_at is None:
            raise PaperExecutionError("paper position first fill time is unavailable")
        max_days = int(maximum_holding_days)
        if holding_period_reached(
            now=now or utc_now(),
            entered_at=entry.first_filled_at,
            maximum_holding_days=max_days,
        ):
            return "maximum_holding_period_reached"
        # Decide on the same current price the exit order would use: a fresh trade, else a
        # fresh, tight quote's bid. Every check below is price-based, so with neither the
        # decision waits for the next cycle rather than act on a stale print.
        try:
            market = await current_market_price(
                self.client, entry.symbol, side="sell", settings=self.settings
            )
        except StaleMarketPrice:
            return None
        observed = market.price
        decision_at = aware_datetime(now or utc_now())
        quote_at = market.as_of
        price_basis = current_frozen_price_basis(
            self.session,
            intent,
            price_as_of=quote_at,
            source_cutoff=max(decision_at, quote_at),
        )
        base = (
            price_basis.valuation_price(Decimal(str(exit_policy["base_value_review_price"])))
            if (
                price_basis.valuation_available
                and exit_policy.get("base_value_review_price") is not None
            )
            else None
        )
        downside = (
            price_basis.valuation_price(Decimal(str(exit_policy["downside_review_price"])))
            if (
                price_basis.valuation_available
                and exit_policy.get("downside_review_price") is not None
            )
            else None
        )
        if base is not None and observed >= base:
            return "base_value_target_reached"
        if (
            not intrinsic_value_monitoring(exit_policy)
            and downside is not None
            and observed <= downside
        ):
            return "downside_threshold_reached"
        raw_controls, _ = effective_monitoring_controls(
            intent, latest_review.payload if latest_review is not None else None
        )
        evaluated_falsifiers = evaluate_falsifiers(
            raw_controls,
            current_review_price=observed,
            paper_mark=observed,
            evaluated_at=decision_at,
            price_threshold_factors={
                "current_review_price": price_basis.factor
                if price_basis.valuation_available
                else None,
                "paper_mark_price": price_basis.factor if price_basis.valuation_available else None,
            },
            price_threshold_cash_offsets={
                "current_review_price": price_basis.cash_offset,
                "paper_mark_price": price_basis.cash_offset,
            },
        )
        triggered = next(
            (
                item
                for item in evaluated_falsifiers
                if item.get("status") == "triggered" and item.get("action") == "break"
            ),
            None,
        )
        if triggered is not None:
            falsifier_id = triggered.get("id") or triggered.get("statement") or "unknown"
            return f"structured_falsifier_triggered:{falsifier_id}"
        return None


class AutonomousPaperTrading(PositionExitPolicy):
    """Process bounded autonomous paper entries and lifecycle-managed exits."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        client: ExecutionClient,
        execution: PaperExecutionService,
    ) -> None:
        self.session = session
        self.settings = settings
        self.client = client
        self.execution = execution

    async def process_entries(self, queue: dict[str, Any]) -> list[dict[str, str]]:
        results: list[dict[str, str]] = []
        items = list(queue["items"])
        for item in items:
            if item["state"] == "blocked":
                blocker = str(item["blocker"])
                explanation = {
                    "above_entry_ceiling": "current quote is above the approved entry ceiling",
                    "downside_threshold_breached": (
                        "current quote is at or below the approved downside threshold"
                    ),
                    "stale_or_future_quote": (
                        stale_message(item["quote_fallback_rejection"])
                        if item.get("quote_fallback_rejection")
                        else STALE_OR_FUTURE_QUOTE
                    ),
                    "price_basis_unavailable": (
                        "approved price terms cannot be mapped to the current sourced share basis"
                    ),
                }.get(blocker, blocker)
                results.append(
                    {
                        "intent_id": item["intent_id"],
                        "blocked": explanation,
                        "queue_rank": str(item["rank"]),
                    }
                )
        if self.settings.autonomous_paper_max_entries_per_cycle == 0:
            return results
        submitted = 0
        for item in items:
            if item["state"] == "blocked":
                continue
            intent = self.session.get(ApprovedTradeIntentRecord, UUID(item["intent_id"]))
            if intent is None:
                continue
            try:
                payload = await self.execution.submit_policy_entry(
                    intent.id,
                    priority_audit={
                        "entry_queue_publication_id": queue["publication_id"],
                        "entry_queue_payload_sha256": queue["payload_sha256"],
                        "entry_queue_strategy_version": queue["strategy_version"],
                        "entry_queue_rank": item["rank"],
                        "entry_queue_fifo_rank": item["fifo_rank"],
                        "entry_queue_velocity_rank": item["velocity_rank"],
                        "entry_queue_state": item["state"],
                        "realization_velocity_bps": item["realization_velocity_bps"],
                    },
                )
                results.append(
                    {
                        "intent_id": str(intent.id),
                        "execution_id": str(payload["id"]),
                        "queue_rank": str(item["rank"]),
                    }
                )
                if payload.get("status") == "reconciliation_required" or payload.get(
                    "reconciliation_error"
                ):
                    break
                submitted += 1
                if submitted >= self.settings.autonomous_paper_max_entries_per_cycle:
                    break
            except PaperExecutionError as error:
                results.append({"intent_id": str(intent.id), "blocked": str(error)[:300]})
            except Exception as error:
                if not is_retryable_http_error(error) and not isinstance(
                    error, (ConnectionError, TimeoutError)
                ):
                    raise
                results.append(
                    {
                        "intent_id": str(intent.id),
                        "status": "deferred_connectivity",
                        "reason": type(error).__name__,
                    }
                )
                break
        return results

    async def process_exits(self) -> list[dict[str, str]]:
        buys = list(
            self.session.scalars(
                select(PaperExecutionRecord).where(
                    PaperExecutionRecord.side == "buy",
                    PaperExecutionRecord.filled_quantity > 0,
                )
            )
        )
        sells_by_intent: dict[UUID, list[PaperExecutionRecord]] = {}
        if buys:
            for sell in self.session.scalars(
                select(PaperExecutionRecord)
                .where(
                    PaperExecutionRecord.trade_intent_id.in_(
                        {entry.trade_intent_id for entry in buys}
                    ),
                    PaperExecutionRecord.side == "sell",
                )
                .order_by(
                    PaperExecutionRecord.trade_intent_id,
                    PaperExecutionRecord.attempt_number,
                )
            ):
                sells_by_intent.setdefault(sell.trade_intent_id, []).append(sell)
        results: list[dict[str, str]] = []
        for entry in buys:
            sells = sells_by_intent.get(entry.trade_intent_id, [])
            # Older terminal ledger rows predate immutable fill timestamps. They
            # cannot be rebased, but a fully recorded historical close needs no
            # new price decision or order.
            if (
                entry.first_filled_at is None
                and sum((sell.filled_quantity for sell in sells), Decimal("0"))
                >= entry.filled_quantity
            ):
                continue
            if await self._is_fully_exited(entry, sells):
                continue
            active = next(
                (sell for sell in reversed(sells) if sell.status not in TERMINAL_STATUSES),
                None,
            )
            if active and active.policy_reason != RESTING_TARGET_REASON:
                continue
            result = await self._process_exit(entry, sells, active)
            if result is not None:
                results.append(result)
                if result.get("status") == "deferred_connectivity":
                    break
        return results

    async def _process_exit(
        self,
        entry: PaperExecutionRecord,
        sells: list[PaperExecutionRecord],
        active: PaperExecutionRecord | None,
    ) -> dict[str, str] | None:
        reason: str | None = None
        try:
            reunderwriting_required = self._material_reunderwriting_required(entry)
            reason = await self.exit_reason(entry)
            if (
                active
                and await self._target_is_synchronized(entry, sells, active)
                and not reunderwriting_required
                and (reason is None or reason == "base_value_target_reached")
            ):
                return None
            if reason and reason != "base_value_target_reached":
                payload = await self.execution.submit_policy_exit(entry.id, reason=reason)
                action_reason = reason
            else:
                payload = await self.execution.ensure_policy_target_exit(entry.id)
                action_reason = (
                    "material_event_reunderwriting_required"
                    if reunderwriting_required
                    else RESTING_TARGET_REASON
                )
            return {
                "entry_execution_id": str(entry.id),
                "execution_id": str(payload["id"]),
                "reason": action_reason,
                **(
                    {"status": "reunderwriting_required"}
                    if reunderwriting_required and reason is None
                    else {}
                ),
            }
        except PaperExecutionError as error:
            return {
                "entry_execution_id": str(entry.id),
                "blocked": str(error)[:300],
                "reason": reason or RESTING_TARGET_REASON,
            }
        except Exception as error:
            if not is_retryable_http_error(error) and not isinstance(
                error, (ConnectionError, TimeoutError)
            ):
                raise
            return {
                "entry_execution_id": str(entry.id),
                "status": "deferred_connectivity",
                "reason": type(error).__name__,
            }

    async def _is_fully_exited(
        self, entry: PaperExecutionRecord, sells: list[PaperExecutionRecord]
    ) -> bool:
        if is_terminally_settled(self.session, entry):
            return True
        intent = self.session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
        if intent is None:
            return False
        cutoff = utc_now()
        remaining = current_open_position_quantity(
            self.session, intent, entry, sells, basis_cutoff=cutoff
        )
        return remaining is not None and remaining <= 0

    async def _target_is_synchronized(
        self,
        entry: PaperExecutionRecord,
        sells: list[PaperExecutionRecord],
        active: PaperExecutionRecord | None,
    ) -> bool:
        if active is None or active.policy_reason != RESTING_TARGET_REASON:
            return False
        intent = self.session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
        if intent is None:
            return False
        cutoff = utc_now()
        desired_remaining = current_open_position_quantity(
            self.session, intent, entry, sells, basis_cutoff=cutoff
        )
        basis = current_frozen_price_basis(
            self.session, intent, price_as_of=cutoff, source_cutoff=cutoff
        )
        strategy = (intent.risk_constraints or {}).get("strategy", {})
        policy = strategy.get("exit", {}) if isinstance(strategy, dict) else {}
        frozen_target = policy.get("base_value_review_price")
        target = (
            basis.valuation_price(Decimal(str(frozen_target)))
            if frozen_target is not None
            else None
        )
        return (
            desired_remaining is not None
            and target is not None
            and active.quantity - active.filled_quantity == desired_remaining
            and active.limit_price == alpaca_target_price(target)
        )
