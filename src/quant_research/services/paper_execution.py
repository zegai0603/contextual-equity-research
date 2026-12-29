from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Protocol
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.http import ProviderHostResolutionError
from quant_research.config import Settings
from quant_research.db.models import (
    PaperExecutionControlEvent,
    PaperExecutionRecord,
    WorkflowRun,
)
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.payload_hash import hash_payload
from quant_research.services.paper_execution_ledger import (
    PaperExecutionLedger,
    lock_control_writes,
)
from quant_research.services.paper_execution_lifecycle import PaperExecutionLifecycle
from quant_research.services.paper_execution_preflight import PaperExecutionPreflight
from quant_research.services.paper_execution_read_model import (
    PaperExecutionReadModel,
    control_event_payload,
)

ACTIVE_STATUSES = {
    "new",
    "accepted",
    "pending_new",
    "partially_filled",
    "pending_cancel",
    "pending_replace",
    "submission_pending",
}
TERMINAL_STATUSES = {"filled", "canceled", "expired", "rejected"}
AUTOMATIC_LOCK_PREFIX = "automatic lock after reconciliation failure: "
# Clean reconciliations, including the current one, before a connectivity lock is released.
CONNECTIVITY_RELEASE_CYCLES = 3
_ACCOUNT_SCOPES = frozenset({"portfolio_sync", "broker_order_listing"})


def _subclass_names(*roots: type[BaseException]) -> Iterator[str]:
    for root in roots:
        yield root.__name__
        yield from _subclass_names(*root.__subclasses__())


CONNECTIVITY_ERROR_NAMES = frozenset(
    _subclass_names(
        httpx.TransportError, ConnectionError, TimeoutError, ProviderHostResolutionError
    )
)


def connectivity_only_lock(reason: str) -> bool:
    """True only for an untruncated system lock listing account-wide connectivity failures."""
    listed = reason.removeprefix(AUTOMATIC_LOCK_PREFIX)
    if listed == reason or not listed or len(listed) >= 400:
        return False
    failures = [failure.partition(":") for failure in listed.split(", ")]
    return all(
        scope in _ACCOUNT_SCOPES and name in CONNECTIVITY_ERROR_NAMES for scope, _, name in failures
    )


def _clean_reconciliation(result: object) -> bool:
    return (
        isinstance(result, dict)
        and result.get("status") == "ok"
        and not result.get("failures")
        and not result.get("connectivity_failures")
        and not result.get("recovery_deferred")
    )


RESTING_TARGET_REASON = "base_value_target_resting_limit"
BROKER_STATUSES = (
    (ACTIVE_STATUSES - {"submission_pending"})
    | TERMINAL_STATUSES
    | {
        "accepted_for_bidding",
        "stopped",
        "suspended",
        "calculated",
        "done_for_day",
        "replaced",
    }
)


class PaperExecutionError(RuntimeError):
    pass


class ExecutionClient(Protocol):
    async def get_account(self) -> dict[str, Any]: ...
    async def get_asset(self, symbol: str) -> dict[str, Any]: ...
    async def get_clock(self) -> dict[str, Any]: ...
    async def get_latest_trade(self, symbol: str) -> dict[str, Any]: ...
    async def get_latest_quote(self, symbol: str) -> dict[str, Any]: ...
    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None: ...
    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]: ...
    async def cancel_order(self, broker_order_id: str) -> bool: ...
    async def list_contextual_orders(self, after: datetime) -> list[dict[str, Any]]: ...


class PortfolioSource(Protocol):
    async def get_snapshot(self) -> PortfolioSnapshotInput: ...


class PaperExecutionService:
    """Long-only Alpaca paper lifecycle for policy-authorized entries and exits."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        client: ExecutionClient,
        portfolio_source: PortfolioSource,
    ) -> None:
        self.session = session
        self.settings = settings
        self.client = client
        self.portfolio_source = portfolio_source
        self.ledger = PaperExecutionLedger(
            session,
            settings,
            error_type=PaperExecutionError,
            broker_statuses=BROKER_STATUSES,
            terminal_statuses=TERMINAL_STATUSES,
            resting_target_reason=RESTING_TARGET_REASON,
        )
        self.read_model = PaperExecutionReadModel(session)
        self.preflight = PaperExecutionPreflight(
            session,
            settings,
            client,
            portfolio_source,
            error_type=PaperExecutionError,
            terminal_statuses=TERMINAL_STATUSES,
        )
        self.lifecycle = PaperExecutionLifecycle(
            session,
            settings,
            client,
            portfolio_source,
            self.preflight,
            self.ledger,
            self.read_model,
            error_type=PaperExecutionError,
            terminal_statuses=TERMINAL_STATUSES,
            resting_target_reason=RESTING_TARGET_REASON,
        )

    def control_state(self) -> dict[str, Any]:
        latest = self.session.scalar(
            select(PaperExecutionControlEvent).order_by(
                PaperExecutionControlEvent.created_at.desc()
            )
        )
        failures = self.preflight.system_failures(require_enabled=False)
        enabled = bool(latest and latest.action == "enable" and not failures)
        return {
            "environment": "paper",
            "feature_enabled": self.settings.paper_execution_enabled,
            "autonomous_enabled": self.settings.autonomous_paper_enabled,
            "kill_switch": "enabled" if enabled else "locked",
            "transmission_ready": enabled,
            "blocking_failures": failures,
            "last_control_event": control_event_payload(latest) if latest else None,
        }

    def _latest_control(self) -> PaperExecutionControlEvent | None:
        return self.session.scalar(
            select(PaperExecutionControlEvent).order_by(
                PaperExecutionControlEvent.created_at.desc()
            )
        )

    def set_control(
        self,
        *,
        action: str,
        reason: str,
        reviewer: str,
        typed_confirmation: str,
        expected_latest_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Append a control event; ``expected_latest_id`` makes the write conditional."""
        required = "ENABLE PAPER EXECUTION" if action == "enable" else "DISABLE PAPER EXECUTION"
        if typed_confirmation != required:
            raise PaperExecutionError(f'type exactly "{required}"')
        lock_control_writes(self.session)
        try:
            if action == "enable":
                # The strategy server runs with the research feature off, and a stop there must
                # still be releasable; every research transmission checks the flag itself.
                failures = [
                    failure
                    for failure in self.preflight.system_failures(require_enabled=False)
                    if failure != "paper_execution_feature_disabled"
                ]
                if failures:
                    raise PaperExecutionError(f"cannot enable paper execution: {failures}")
            if expected_latest_id is not None and (
                (latest := self._latest_control()) is None or latest.id != expected_latest_id
            ):
                raise PaperExecutionError("paper control changed concurrently; not applied")
        except PaperExecutionError:
            self.session.rollback()  # releases the write lock
            raise
        event = PaperExecutionControlEvent(
            action=action,
            reason=reason,
            reviewer=reviewer,
            confirmation_hash=hash_payload(typed_confirmation),
        )
        self.session.add(event)
        self.session.commit()
        return self.control_state()

    def release_connectivity_lock(self, reconciliation: dict[str, Any]) -> bool:
        """Re-enable after a system connectivity lock once broker state is repeatedly clean.

        Human disables and locks caused by order, outbox or account-state failures stay manual.
        """
        latest = self._latest_control()
        if (
            latest is None
            or latest.action != "disable"
            or latest.reviewer != "system"
            or not connectivity_only_lock(latest.reason)
            or not _clean_reconciliation(reconciliation)
        ):
            return False
        prior = list(
            self.session.execute(
                select(WorkflowRun.status, WorkflowRun.metrics["reconciliation"])
                .where(
                    WorkflowRun.workflow_name == "paper_lifecycle",
                    WorkflowRun.started_at > latest.created_at,
                    WorkflowRun.finished_at.is_not(None),
                )
                .order_by(WorkflowRun.started_at.desc())
                .limit(CONNECTIVITY_RELEASE_CYCLES - 1)
            )
        )
        if len(prior) < CONNECTIVITY_RELEASE_CYCLES - 1 or not all(
            status == "succeeded" and _clean_reconciliation(result) for status, result in prior
        ):
            return False
        try:
            self.set_control(
                action="enable",
                reason=f"automatic release after {CONNECTIVITY_RELEASE_CYCLES} clean "
                f"reconciliations; lock was: {latest.reason}"[:400],
                reviewer="system",
                typed_confirmation="ENABLE PAPER EXECUTION",
                # A human stop written since the decision wins; never enable over it.
                expected_latest_id=latest.id,
            )
        except PaperExecutionError:
            return False
        return True

    async def submit_policy_entry(
        self, intent_id: UUID, *, priority_audit: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Submit one idempotent entry after the versioned autonomous policy approves it."""

        intent, approval, risk, security = self.preflight.load_valid_intent(intent_id)
        if approval.approval_mode.value != "policy":
            raise PaperExecutionError("autonomous entry requires a policy approval")
        existing = self.session.scalar(
            select(PaperExecutionRecord).where(
                PaperExecutionRecord.trade_intent_id == intent.id,
                PaperExecutionRecord.side == "buy",
            )
        )
        if existing:
            return self.execution_payload(existing)
        live = await self.preflight.live_preflight(intent, risk, security)
        portfolio = live.pop("portfolio")
        baseline = self.preflight.entry_baseline(intent, portfolio)
        entry_ceiling = Decimal(live["entry_ceiling"])
        quantity = (intent.maximum_notional / entry_ceiling).to_integral_value(rounding=ROUND_FLOOR)
        if quantity <= 0:
            raise PaperExecutionError("approved notional cannot purchase one whole share")
        return await self.lifecycle.submit_policy_order(
            intent=intent,
            symbol=security.ticker,
            side="buy",
            quantity=quantity,
            limit_price=entry_ceiling,
            baseline_quantity=baseline,
            policy_reason="entry_policy_passed",
            audit={
                "approval_id": str(approval.id),
                "risk_proposal_id": str(risk.id),
                "market_price": live["market_price"],
                **(priority_audit or {}),
            },
        )

    async def submit_policy_exit(self, entry_execution_id: UUID, *, reason: str) -> dict[str, Any]:
        return await self.lifecycle.submit_policy_exit(entry_execution_id, reason=reason)

    async def ensure_policy_target_exit(self, entry_execution_id: UUID) -> dict[str, Any]:
        return await self.lifecycle.ensure_policy_target_exit(entry_execution_id)

    async def reconcile(self, *, allow_recovery_submission: bool = True) -> dict[str, Any]:
        return await self.lifecycle.reconcile(allow_recovery_submission=allow_recovery_submission)

    async def cancel(
        self, execution_id: UUID, *, reviewer: str, typed_confirmation: str
    ) -> dict[str, Any]:
        return await self.lifecycle.cancel(
            execution_id,
            reviewer=reviewer,
            typed_confirmation=typed_confirmation,
        )

    def list_executions(
        self, *, limit: int = 50, offset: int = 0, include_active: bool = False
    ) -> list[dict[str, Any]]:
        return self.read_model.list_executions(
            limit=limit, offset=offset, include_active=include_active
        )

    def execution_payload(
        self,
        execution: PaperExecutionRecord,
        *,
        event_limit: int = 100,
        event_offset: int = 0,
    ) -> dict[str, Any]:
        return self.read_model.execution_payload(
            execution,
            event_limit=event_limit,
            event_offset=event_offset,
        )
