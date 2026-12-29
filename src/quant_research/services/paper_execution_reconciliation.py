from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    PaperExecutionChallenge,
    PaperExecutionControlEvent,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
)
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.payload_hash import hash_payload
from quant_research.services.paper_execution_ledger import (
    PaperExecutionLedger,
    is_transient_broker_read_error,
    lock_control_writes,
)
from quant_research.services.paper_execution_preflight import PaperExecutionPreflight
from quant_research.services.paper_execution_read_model import PaperExecutionReadModel
from quant_research.services.price_basis import current_frozen_price_basis
from quant_research.services.research_workflow import ResearchWorkflow


class ReconciliationClient(Protocol):
    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None: ...
    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]: ...
    async def cancel_order(self, broker_order_id: str) -> bool: ...
    async def list_contextual_orders(self, after: datetime) -> list[dict[str, Any]]: ...


class ReconciliationPortfolioSource(Protocol):
    async def get_snapshot(self) -> PortfolioSnapshotInput: ...


class PaperExecutionReconciler:
    """Canonical broker reconciliation, recovery, cancel, and fill-sync boundary."""

    def __init__(
        self,
        session: Session,
        client: ReconciliationClient,
        portfolio_source: ReconciliationPortfolioSource,
        preflight: PaperExecutionPreflight,
        ledger: PaperExecutionLedger,
        read_model: PaperExecutionReadModel,
        *,
        error_type: type[RuntimeError],
        terminal_statuses: set[str],
    ) -> None:
        self.session = session
        self.client = client
        self.portfolio_source = portfolio_source
        self.preflight = preflight
        self.ledger = ledger
        self.read_model = read_model
        self.error_type = error_type
        self.terminal_statuses = terminal_statuses

    async def reconcile(self, *, allow_recovery_submission: bool = True) -> dict[str, Any]:
        """Synchronize paper state; optionally prohibit every broker mutation."""

        state_failures: list[str] = []
        connectivity_failures: list[str] = []
        recovery_deferred: list[str] = []
        changed = 0
        executions = list(
            self.session.scalars(
                select(PaperExecutionRecord).where(
                    PaperExecutionRecord.status.not_in(self.terminal_statuses)
                )
            )
        )
        for execution in executions:
            try:
                order = await self.client.get_order_by_client_id(execution.client_order_id)
                if order is None and execution.status == "submission_pending":
                    if not allow_recovery_submission:
                        recovery_deferred.append(str(execution.id))
                        continue
                    try:
                        if execution.side == "buy":
                            intent, _, risk, security = self.preflight.load_valid_intent(
                                execution.trade_intent_id
                            )
                            await self.preflight.live_preflight(intent, risk, security)
                        else:
                            system_failures = self.preflight.system_failures(require_enabled=True)
                            if system_failures:
                                raise self.error_type(str(system_failures))
                        request = self.ledger.request_from_execution(execution)
                        order = await self.client.submit_order(request)
                    except (self.error_type, httpx.HTTPError, TimeoutError) as error:
                        try:
                            order = await self.client.get_order_by_client_id(
                                execution.client_order_id
                            )
                        except Exception as verification_error:
                            self.ledger.mark_reconciliation_required(
                                execution,
                                "outbox_recovery_ambiguous:"
                                f"{type(error).__name__}:{type(verification_error).__name__}",
                            )
                            state_failures.append(
                                f"{execution.id}:outbox_recovery_ambiguous:"
                                f"{type(verification_error).__name__}"
                            )
                            changed += 1
                            continue
                        if order is None:
                            self.ledger.mark_reconciliation_required(
                                execution,
                                f"outbox_recovery_blocked:{type(error).__name__}:{str(error)[:300]}",
                            )
                            state_failures.append(
                                f"{execution.id}:outbox_recovery_blocked:{type(error).__name__}"
                            )
                            changed += 1
                            continue
                if order is None:
                    self.ledger.mark_reconciliation_required(execution, "broker_order_missing")
                    state_failures.append(f"{execution.id}:broker_order_missing")
                    changed += 1
                    continue
                if self.ledger.apply_broker_order(execution, order, "reconciled"):
                    changed += 1
                if execution.status == "replaced":
                    self.ledger.mark_reconciliation_required(
                        execution, "broker_replacement_unreconciled"
                    )
                    changed += 1
                if execution.reconciliation_error:
                    state_failures.append(f"{execution.id}:{execution.reconciliation_error[:200]}")
            except Exception as error:
                failure = f"{execution.id}:{type(error).__name__}"
                if is_transient_broker_read_error(error):
                    connectivity_failures.append(failure)
                else:
                    self.ledger.mark_reconciliation_required(execution, type(error).__name__)
                    state_failures.append(failure)
                    changed += 1

        executions_with_fills = [item for item in executions if item.filled_quantity > 0]
        # Account evidence must stay current even while research or entries are blocked.
        try:
            changed += await self.sync_filled_portfolio(executions_with_fills)
        except Exception as error:
            failure = f"portfolio_sync:{type(error).__name__}"
            if is_transient_broker_read_error(error):
                connectivity_failures.append(failure)
            else:
                state_failures.append(failure)

        try:
            remote = await self.client.list_contextual_orders(utc_now() - timedelta(days=30))
            local_ids = {
                value
                for value in self.session.scalars(select(PaperExecutionRecord.client_order_id))
            }
            for order in remote:
                client_id = str(order.get("client_order_id") or "")
                if client_id and client_id not in local_ids:
                    state_failures.append(f"orphan_broker_order:{client_id}")
        except Exception as error:
            failure = f"broker_order_listing:{type(error).__name__}"
            if is_transient_broker_read_error(error):
                connectivity_failures.append(failure)
            else:
                state_failures.append(failure)

        if state_failures:
            # Control events are append-only; a reconciliation failure locks sends immediately.
            lock_control_writes(self.session)
            latest = self.session.scalar(
                select(PaperExecutionControlEvent).order_by(
                    PaperExecutionControlEvent.created_at.desc()
                )
            )
            if latest is None or latest.action != "disable":
                self.session.add(
                    PaperExecutionControlEvent(
                        action="disable",
                        reason="automatic lock after reconciliation failure: "
                        + ", ".join(state_failures)[:400],
                        reviewer="system",
                        confirmation_hash=hash_payload("automatic-reconciliation-lock"),
                    )
                )
                self.session.commit()
        return {
            "environment": "paper",
            "checked": len(executions),
            "changed": changed,
            "status": (
                "blocked_state"
                if state_failures
                else "deferred_connectivity"
                if connectivity_failures
                else "ok"
            ),
            "failures": state_failures,
            "connectivity_failures": connectivity_failures,
            "recovery_submissions_allowed": allow_recovery_submission,
            "recovery_deferred": recovery_deferred,
        }

    async def cancel(
        self, execution_id: UUID, *, reviewer: str, typed_confirmation: str
    ) -> dict[str, Any]:
        execution = self.session.get(PaperExecutionRecord, execution_id)
        if execution is None:
            raise LookupError(str(execution_id))
        required = f"CANCEL {execution.symbol} PAPER"
        if typed_confirmation != required:
            raise self.error_type(f'type exactly "{required}"')
        await self.cancel_and_reconcile(
            execution,
            event_prefix="cancel",
            audit={"reviewer": reviewer, "environment": "paper"},
        )
        return self.read_model.execution_payload(execution)

    async def cancel_and_reconcile(
        self,
        execution: PaperExecutionRecord,
        *,
        event_prefix: str,
        audit: dict[str, Any],
    ) -> None:
        """Wait for pending cancels; only broker evidence can release the order quantity."""

        unsettled_statuses = {"done_for_day", "replaced"}
        if execution.status in self.terminal_statuses:
            return
        if not execution.broker_order_id:
            raise self.error_type("broker order ID is unavailable; reconcile first")
        rejection: httpx.HTTPStatusError | None = None
        if execution.status not in unsettled_statuses | {"pending_cancel"}:
            self.ledger.append_event(
                execution, f"{event_prefix}_requested", execution.status, audit
            )
            self.session.commit()
            try:
                await self.client.cancel_order(execution.broker_order_id)
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 422:
                    raise
                rejection = error
                try:
                    payload = error.response.json()
                    reason = str(payload.get("message") or payload.get("code"))
                except (ValueError, AttributeError):
                    reason = error.response.text or "broker_request_rejected"
                self.ledger.append_event(
                    execution,
                    f"{event_prefix}_rejected",
                    execution.status,
                    {"status_code": 422, "reason": reason[:300], "environment": "paper"},
                )
                self.session.commit()
        order = await self.client.get_order_by_client_id(execution.client_order_id)
        if order is None:
            self.ledger.mark_reconciliation_required(execution, "cancel_order_missing")
            raise self.error_type(
                "paper cancel outcome is ambiguous; execution has been locked for reconciliation"
            )
        try:
            matches = (
                all(
                    str(order.get(key)) == expected
                    for key, expected in {
                        "id": execution.broker_order_id,
                        "client_order_id": execution.client_order_id,
                        "symbol": execution.symbol,
                        "side": execution.side,
                    }.items()
                )
                and Decimal(str(order.get("qty"))) == execution.quantity
            )
        except InvalidOperation:
            matches = False
        if not matches:
            self.ledger.mark_reconciliation_required(execution, "cancel_broker_order_mismatch")
            raise self.error_type("paper cancel broker identity mismatch; reconcile first")
        self.ledger.apply_broker_order(execution, order, f"{event_prefix}_reconciled")
        if execution.reconciliation_error:
            raise self.error_type("paper cancel broker state is invalid; reconcile first")
        if execution.status in unsettled_statuses:
            self.ledger.mark_reconciliation_required(
                execution, "cancel_order_quantity_not_released"
            )
            raise self.error_type(
                "paper order may still execute or have a replacement; reconcile first"
            )
        if execution.filled_quantity > 0:
            await self.sync_filled_portfolio([execution])
        if rejection and execution.status not in self.terminal_statuses | {"pending_cancel"}:
            self.ledger.mark_reconciliation_required(
                execution, "cancel_rejected_order_still_active"
            )
            raise self.error_type(
                "paper cancel rejected while order remains active; reconcile first"
            )

    async def sync_filled_portfolio(self, executions: list[PaperExecutionRecord]) -> int:
        snapshot_input = await self.portfolio_source.get_snapshot()
        current_quantities = {
            item.ticker.upper(): item.quantity for item in snapshot_input.positions
        }
        challenge_ids = {
            execution.challenge_id for execution in executions if execution.challenge_id is not None
        }
        challenges = {
            challenge.id: challenge
            for challenge in self.session.scalars(
                select(PaperExecutionChallenge).where(PaperExecutionChallenge.id.in_(challenge_ids))
            )
        }
        intent_ids = {execution.trade_intent_id for execution in executions}
        intents = {
            intent.id: intent
            for intent in self.session.scalars(
                select(ApprovedTradeIntentRecord).where(
                    ApprovedTradeIntentRecord.id.in_(intent_ids)
                )
            )
        }
        snapshot_ids = {challenge.portfolio_snapshot_id for challenge in challenges.values()}
        baseline_times = {
            snapshot_id: as_of
            for snapshot_id, as_of in self.session.execute(
                select(PortfolioSnapshot.id, PortfolioSnapshot.as_of).where(
                    PortfolioSnapshot.id.in_(snapshot_ids)
                )
            )
        }
        security_ids = {intent.security_id for intent in intents.values()}
        baseline_quantities = {
            (snapshot_id, security_id): quantity
            for snapshot_id, security_id, quantity in self.session.execute(
                select(
                    PortfolioPosition.portfolio_snapshot_id,
                    PortfolioPosition.security_id,
                    PortfolioPosition.quantity,
                ).where(
                    PortfolioPosition.portfolio_snapshot_id.in_(snapshot_ids),
                    PortfolioPosition.security_id.in_(security_ids),
                )
            )
        }
        for execution in executions:
            challenge = (
                challenges.get(execution.challenge_id)
                if execution.challenge_id is not None
                else None
            )
            intent = intents.get(execution.trade_intent_id)
            baseline_quantity = execution.baseline_quantity
            baseline_at = execution.submitted_at
            if challenge and intent:
                baseline_quantity = baseline_quantities.get(
                    (challenge.portfolio_snapshot_id, intent.security_id), Decimal("0")
                )
                baseline_at = baseline_times.get(challenge.portfolio_snapshot_id)
            if (
                intent is None
                or execution.first_filled_at is None
                or (baseline_quantity != 0 and baseline_at is None)
            ):
                raise self.error_type("paper fill share basis is unavailable")
            fill_basis = current_frozen_price_basis(
                self.session,
                intent,
                price_as_of=snapshot_input.as_of,
                source_cutoff=utc_now(),
                frozen_price_timestamp=execution.first_filled_at,
            )
            filled_quantity = fill_basis.quantity(execution.filled_quantity)
            if baseline_quantity != 0 and baseline_at is not None:
                baseline_basis = current_frozen_price_basis(
                    self.session,
                    intent,
                    price_as_of=snapshot_input.as_of,
                    source_cutoff=utc_now(),
                    frozen_price_timestamp=baseline_at,
                )
                current_baseline = baseline_basis.quantity(baseline_quantity)
            else:
                current_baseline = Decimal("0")
            if filled_quantity is None or current_baseline is None:
                self.ledger.mark_reconciliation_required(
                    execution, "paper_fill_share_basis_unavailable"
                )
                raise self.error_type("paper fill share basis is unavailable")
            current = current_quantities.get(execution.symbol, Decimal("0"))
            expected = (
                current_baseline + filled_quantity
                if execution.side == "buy"
                else current_baseline - filled_quantity
            )
            mismatched = current < expected if execution.side == "buy" else current > expected
            if mismatched:
                self.ledger.mark_reconciliation_required(
                    execution, "paper_portfolio_fill_quantity_mismatch"
                )
                raise self.error_type(
                    f"paper portfolio does not reflect the recorded {execution.symbol} fill"
                )
        snapshot = ResearchWorkflow(self.session).ingest_portfolio(snapshot_input)
        changed = 0
        for execution in executions:
            if self.ledger.append_event(
                execution,
                "portfolio_synced",
                execution.status,
                {
                    "portfolio_snapshot_id": str(snapshot.id),
                    "environment": "paper",
                },
            ):
                changed += 1
        self.session.commit()
        return changed
