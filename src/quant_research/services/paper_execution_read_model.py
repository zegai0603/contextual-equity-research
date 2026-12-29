from __future__ import annotations

from datetime import UTC
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    PaperExecutionControlEvent,
    PaperExecutionEvent,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
)
from quant_research.services.paper_case_check_context import (
    build_execution_case_check,
    load_paper_case_check_context,
)
from quant_research.services.paper_case_checks import TERMINAL_SETTLEMENT_EVENT_TYPE
from quant_research.services.price_basis import current_open_position_quantity


class PaperExecutionReadModel:
    """Canonical query and response-composition boundary for paper executions."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def list_executions(
        self, *, limit: int = 50, offset: int = 0, include_active: bool = False
    ) -> list[dict[str, Any]]:
        """Page history, optionally adding active exposure and displayed exits' entry records."""
        rows = list(
            self.session.scalars(
                select(PaperExecutionRecord)
                .order_by(PaperExecutionRecord.created_at.desc(), PaperExecutionRecord.id.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        if include_active:
            filled_exit_intents = {
                row.trade_intent_id
                for row in rows
                if row.side == "sell" and row.filled_quantity > 0
            }
            original_entries = (
                list(
                    self.session.scalars(
                        select(PaperExecutionRecord)
                        .where(
                            PaperExecutionRecord.trade_intent_id.in_(filled_exit_intents),
                            PaperExecutionRecord.side == "buy",
                            PaperExecutionRecord.filled_quantity > 0,
                        )
                        .order_by(
                            PaperExecutionRecord.created_at.desc(), PaperExecutionRecord.id.desc()
                        )
                        .limit(limit)
                    )
                )
                if filled_exit_intents
                else []
            )
            rows = list(
                {
                    row.id: row for row in [*rows, *original_entries, *self._active_executions()]
                }.values()
            )
            rows.sort(key=lambda row: (row.created_at.replace(tzinfo=UTC), row.id), reverse=True)
        if not rows:
            return []

        execution_ids = {row.id for row in rows}
        event_counts: dict[UUID, int] = {
            execution_id: int(count)
            for execution_id, count in self.session.execute(
                select(PaperExecutionEvent.execution_id, func.count())
                .where(PaperExecutionEvent.execution_id.in_(execution_ids))
                .group_by(PaperExecutionEvent.execution_id)
            ).tuples()
        }
        context = load_paper_case_check_context(self.session, rows)

        return [
            _execution_payload(
                row,
                candidate_id=(
                    context.approvals[context.intents[row.trade_intent_id].approval_id].candidate_id
                    if row.trade_intent_id in context.intents
                    and context.intents[row.trade_intent_id].approval_id in context.approvals
                    else None
                ),
                event_count=int(event_counts.get(row.id, 0)),
                events=[],
                position=context.diagnostics.get(row.symbol.upper()),
                case_check=build_execution_case_check(row, context),
            )
            for row in rows
        ]

    def _active_executions(self) -> list[PaperExecutionRecord]:
        from quant_research.services.paper_execution import TERMINAL_STATUSES

        orders = list(
            self.session.scalars(
                select(PaperExecutionRecord).where(
                    PaperExecutionRecord.status.not_in(TERMINAL_STATUSES)
                )
            )
        )
        portfolio_id = (
            select(PortfolioSnapshot.id)
            .where(
                PortfolioSnapshot.source_metadata["source"].as_string() == "alpaca_paper",
                PortfolioSnapshot.source_metadata["environment"].as_string() == "paper",
                PortfolioSnapshot.source_metadata["authoritative"].as_boolean().is_(True),
            )
            .order_by(PortfolioSnapshot.as_of.desc(), PortfolioSnapshot.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        settled = (
            select(PaperExecutionEvent.id)
            .where(
                PaperExecutionEvent.execution_id == PaperExecutionRecord.id,
                PaperExecutionEvent.event_type == TERMINAL_SETTLEMENT_EVENT_TYPE,
                PaperExecutionEvent.payload["source_state"]
                .as_string()
                .in_({"closed_settled", "closed_converted"}),
            )
            .exists()
        )
        entries = list(
            self.session.execute(
                select(PaperExecutionRecord, ApprovedTradeIntentRecord)
                .join(
                    ApprovedTradeIntentRecord,
                    PaperExecutionRecord.trade_intent_id == ApprovedTradeIntentRecord.id,
                )
                .join(
                    PortfolioPosition,
                    PortfolioPosition.security_id == ApprovedTradeIntentRecord.security_id,
                )
                .where(
                    PortfolioPosition.portfolio_snapshot_id == portfolio_id,
                    PortfolioPosition.quantity != 0,
                    PaperExecutionRecord.side == "buy",
                    PaperExecutionRecord.filled_quantity > 0,
                    ~settled,
                )
            ).tuples()
        )
        intent_ids = {intent.id for _, intent in entries}
        sells: dict[UUID, list[PaperExecutionRecord]] = {}
        if intent_ids:
            for sell in self.session.scalars(
                select(PaperExecutionRecord).where(
                    PaperExecutionRecord.trade_intent_id.in_(intent_ids),
                    PaperExecutionRecord.side == "sell",
                )
            ):
                sells.setdefault(sell.trade_intent_id, []).append(sell)
        cutoff = utc_now()
        for entry, intent in entries:
            remaining = current_open_position_quantity(
                self.session, intent, entry, sells.get(intent.id, []), basis_cutoff=cutoff
            )
            # Unknown share basis is monitoring ambiguity, never evidence of a closed position.
            if remaining is None or remaining > 0:
                orders.append(entry)
        return orders

    def execution_payload(
        self,
        execution: PaperExecutionRecord,
        *,
        event_limit: int = 100,
        event_offset: int = 0,
    ) -> dict[str, Any]:
        event_count = (
            self.session.scalar(
                select(func.count())
                .select_from(PaperExecutionEvent)
                .where(PaperExecutionEvent.execution_id == execution.id)
            )
            or 0
        )
        events = (
            list(
                self.session.scalars(
                    select(PaperExecutionEvent)
                    .where(PaperExecutionEvent.execution_id == execution.id)
                    .order_by(PaperExecutionEvent.event_at.desc())
                    .offset(event_offset)
                    .limit(event_limit)
                )
            )
            if event_limit
            else []
        )
        context = load_paper_case_check_context(self.session, [execution])
        intent = context.intents.get(execution.trade_intent_id)
        approval = context.approvals.get(intent.approval_id) if intent else None
        return _execution_payload(
            execution,
            candidate_id=approval.candidate_id if approval else None,
            event_count=event_count,
            events=events,
            position=context.diagnostics.get(execution.symbol.upper()),
            case_check=build_execution_case_check(execution, context),
        )


def _execution_payload(
    execution: PaperExecutionRecord,
    *,
    candidate_id: UUID | None,
    event_count: int,
    events: list[PaperExecutionEvent],
    position: dict[str, Any] | None,
    case_check: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "id": execution.id,
        "environment": "paper",
        "trade_intent_id": execution.trade_intent_id,
        "candidate_id": candidate_id,
        "client_order_id": execution.client_order_id,
        "broker_order_id": execution.broker_order_id,
        "symbol": execution.symbol,
        "side": execution.side,
        "submission_mode": execution.submission_mode,
        "policy_reason": execution.policy_reason,
        "attempt_number": execution.attempt_number,
        "quantity": str(execution.quantity),
        "limit_price": str(execution.limit_price),
        "worst_case_notional": str(execution.worst_case_notional),
        "filled_quantity": str(execution.filled_quantity),
        "filled_avg_price": (
            str(execution.filled_avg_price) if execution.filled_avg_price is not None else None
        ),
        "status": execution.status,
        "submitted_at": execution.submitted_at,
        "first_filled_at": execution.first_filled_at,
        "last_reconciled_at": execution.last_reconciled_at,
        "reconciliation_error": execution.reconciliation_error,
        "position_diagnostics": position,
        "case_check": case_check,
        "created_at": execution.created_at,
        "event_count": event_count,
        "events": [
            {
                "id": event.id,
                "event_type": event.event_type,
                "broker_status": event.broker_status,
                "event_at": event.event_at,
                "payload": event.payload,
            }
            for event in events
        ],
    }


def control_event_payload(event: PaperExecutionControlEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "action": event.action,
        "reason": event.reason,
        "reviewer": event.reviewer,
        "created_at": event.created_at,
    }
