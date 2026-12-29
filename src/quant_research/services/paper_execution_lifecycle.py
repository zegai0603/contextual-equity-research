from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    PaperExecutionRecord,
    Security,
)
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.payload_hash import hash_payload
from quant_research.services.market_calendar import NEW_YORK
from quant_research.services.paper_case_checks import is_terminally_settled
from quant_research.services.paper_execution_ledger import (
    PaperExecutionLedger,
    alpaca_limit_price,
    alpaca_target_price,
    decimal_text,
)
from quant_research.services.paper_execution_preflight import PaperExecutionPreflight
from quant_research.services.paper_execution_read_model import PaperExecutionReadModel
from quant_research.services.paper_execution_reconciliation import PaperExecutionReconciler
from quant_research.services.paper_market_price import (
    StaleMarketPrice,
    current_market_price,
    stale_message,
)
from quant_research.services.price_basis import (
    current_frozen_price_basis,
    current_open_position_quantity,
    latest_share_actions_coverage,
)
from quant_research.services.research_workflow import ResearchWorkflow

_ROLLOVER_COVERAGE_REASON = "share_basis:incomplete_share_action_coverage"


def coverage_current_for_new_york_day(coverage: dict[str, Any] | None, cutoff: datetime) -> bool:
    """True when a complete action ledger already covers the cutoff's New York trading date.

    The daily refresh stamps coverage with its UTC date, so from 00:00 UTC until the next
    refresh lands the basis reads as incomplete although no US session has opened since the
    ledger was taken.
    """

    if not coverage or coverage.get("complete") is not True:
        return False
    if coverage.get("source") != "alpaca_corporate_actions" or not coverage.get("source_reference"):
        return False
    try:
        end = date.fromisoformat(str(coverage["end"]))
    except (KeyError, ValueError):
        return False
    return end >= cutoff.astimezone(NEW_YORK).date()


class LifecycleClient(Protocol):
    async def get_account(self) -> dict[str, Any]: ...
    async def get_asset(self, symbol: str) -> dict[str, Any]: ...
    async def get_clock(self) -> dict[str, Any]: ...
    async def get_latest_trade(self, symbol: str) -> dict[str, Any]: ...
    async def get_latest_quote(self, symbol: str) -> dict[str, Any]: ...
    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None: ...
    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]: ...
    async def cancel_order(self, broker_order_id: str) -> bool: ...
    async def list_contextual_orders(self, after: datetime) -> list[dict[str, Any]]: ...


class LifecyclePortfolioSource(Protocol):
    async def get_snapshot(self) -> PortfolioSnapshotInput: ...


class PaperExecutionLifecycle:
    """Canonical policy-exit, durable-submission, and reconciliation boundary."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        client: LifecycleClient,
        portfolio_source: LifecyclePortfolioSource,
        preflight: PaperExecutionPreflight,
        ledger: PaperExecutionLedger,
        read_model: PaperExecutionReadModel,
        *,
        error_type: type[RuntimeError],
        terminal_statuses: set[str],
        resting_target_reason: str,
    ) -> None:
        self.session = session
        self.settings = settings
        self.client = client
        self.portfolio_source = portfolio_source
        self.preflight = preflight
        self.ledger = ledger
        self.read_model = read_model
        self.error_type = error_type
        self.terminal_statuses = terminal_statuses
        self.resting_target_reason = resting_target_reason
        self.reconciler = PaperExecutionReconciler(
            session,
            client,
            portfolio_source,
            preflight,
            ledger,
            read_model,
            error_type=error_type,
            terminal_statuses=terminal_statuses,
        )

    async def submit_policy_exit(self, entry_execution_id: UUID, *, reason: str) -> dict[str, Any]:
        """Exit a filled policy position using a fresh marketable paper limit."""

        failures = self.preflight.system_failures(require_enabled=True)
        if failures:
            raise self.error_type(f"paper execution blocked: {sorted(set(failures))}")
        entry = self.session.get(PaperExecutionRecord, entry_execution_id)
        if entry is None or entry.side != "buy" or entry.filled_quantity <= 0:
            raise self.error_type("a filled paper entry is required for policy exit")
        if is_terminally_settled(self.session, entry):
            raise self.error_type("paper position is closed by a terminal settlement")
        intent = self.session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
        security = self.session.get(Security, intent.security_id) if intent else None
        if intent is None or security is None or entry.first_filled_at is None:
            raise self.error_type("exit approval chain is incomplete")
        basis_cutoff = utc_now()
        sells = list(
            self.session.scalars(
                select(PaperExecutionRecord)
                .where(
                    PaperExecutionRecord.trade_intent_id == entry.trade_intent_id,
                    PaperExecutionRecord.side == "sell",
                )
                .order_by(PaperExecutionRecord.attempt_number)
            )
        )
        active = next(
            (item for item in reversed(sells) if item.status not in self.terminal_statuses),
            None,
        )
        if active:
            if (
                active.policy_reason != self.resting_target_reason
                or reason == "base_value_target_reached"
            ):
                return self.read_model.execution_payload(active)
            await self.cancel_resting_target(active)
            if active.status not in self.terminal_statuses:
                return self.read_model.execution_payload(active)
            basis_cutoff = utc_now()
        remaining_quantity = current_open_position_quantity(
            self.session, intent, entry, sells, basis_cutoff=basis_cutoff
        )
        if remaining_quantity is None:
            raise self.error_type("approved price basis is unavailable")
        if remaining_quantity <= 0:
            if sells:
                return self.read_model.execution_payload(sells[-1])
            raise self.error_type("paper position is already fully exited")
        account = await self.client.get_account()
        clock = await self.client.get_clock()
        asset = await self.client.get_asset(security.ticker)
        if account.get("status") != "ACTIVE" or account.get("trading_blocked"):
            raise self.error_type("Alpaca paper account is inactive or trading-blocked")
        if not clock.get("is_open"):
            raise self.error_type("paper exits are restricted to the regular market session")
        if asset.get("status") != "active" or not asset.get("tradable"):
            raise self.error_type("security is not tradable for paper exit")
        try:
            market = await current_market_price(
                self.client, security.ticker, side="sell", settings=self.settings
            )
        except StaleMarketPrice as error:
            raise self.error_type(stale_message(error)) from error
        observed = market.price
        snapshot_input = await self.portfolio_source.get_snapshot()
        portfolio = ResearchWorkflow(self.session).ingest_portfolio(snapshot_input)
        position = next(
            (item for item in snapshot_input.positions if item.ticker.upper() == security.ticker),
            None,
        )
        available = position.quantity if position else Decimal("0")
        quantity = min(remaining_quantity, available)
        if quantity <= 0:
            raise self.error_type("paper portfolio has no long quantity available to exit")
        collar = Decimal(str(self.settings.autonomous_paper_exit_collar_fraction))
        limit_price = (observed * (Decimal("1") - collar)).quantize(Decimal("0.01"))
        return await self.submit_policy_order(
            intent=intent,
            symbol=security.ticker,
            side="sell",
            quantity=quantity,
            limit_price=limit_price,
            baseline_quantity=available,
            policy_reason=reason,
            audit={
                "entry_execution_id": str(entry.id),
                "observed_price": str(observed),
                "quote_as_of": market.as_of.isoformat(),
                "market_price": market.metadata(),
                "portfolio_snapshot_id": str(portfolio.id),
                "exit_collar_fraction": str(collar),
            },
        )

    async def ensure_policy_target_exit(self, entry_execution_id: UUID) -> dict[str, Any]:
        """Keep one broker-resident GTC sell limit at the versioned base value."""

        failures = self.preflight.system_failures(require_enabled=True)
        if failures:
            raise self.error_type(f"paper execution blocked: {sorted(set(failures))}")
        entry = self.session.get(PaperExecutionRecord, entry_execution_id)
        if entry is None or entry.side != "buy" or entry.filled_quantity <= 0:
            raise self.error_type("a filled paper entry is required for a target exit")
        if is_terminally_settled(self.session, entry):
            raise self.error_type("paper position is closed by a terminal settlement")
        intent = self.session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
        security = self.session.get(Security, intent.security_id) if intent else None
        if intent is None or security is None or security.market_data_as_of is None:
            raise self.error_type("exit approval chain is incomplete")
        basis_cutoff = utc_now()
        price_basis = current_frozen_price_basis(
            self.session,
            intent,
            price_as_of=basis_cutoff,
            source_cutoff=basis_cutoff,
        )
        strategy = (intent.risk_constraints or {}).get("strategy", {})
        exit_policy = strategy.get("exit", {}) if isinstance(strategy, dict) else {}
        frozen_base_value = exit_policy.get("base_value_review_price")
        base_value = (
            price_basis.valuation_price(Decimal(str(frozen_base_value)))
            if frozen_base_value is not None
            else None
        )
        sells = list(
            self.session.scalars(
                select(PaperExecutionRecord)
                .where(
                    PaperExecutionRecord.trade_intent_id == entry.trade_intent_id,
                    PaperExecutionRecord.side == "sell",
                )
                .order_by(PaperExecutionRecord.attempt_number)
            )
        )
        active = next(
            (item for item in reversed(sells) if item.status not in self.terminal_statuses),
            None,
        )
        if base_value is None:
            if active and active.policy_reason == self.resting_target_reason:
                if (
                    price_basis.reason == _ROLLOVER_COVERAGE_REASON
                    and coverage_current_for_new_york_day(
                        latest_share_actions_coverage(
                            self.session, intent.security_id, basis_cutoff
                        ),
                        basis_cutoff,
                    )
                ):
                    # Keep the resting target through the UTC rollover; the next pass re-prices it.
                    return self.read_model.execution_payload(active)
                await self.cancel_resting_target(active, reason="valuation_price_unavailable")
            raise self.error_type(
                "approved price basis is unavailable: "
                + str(
                    price_basis.valuation_reason
                    or price_basis.reason
                    or "nonpositive valuation price"
                )
            )
        remaining_quantity = current_open_position_quantity(
            self.session, intent, entry, sells, basis_cutoff=basis_cutoff
        )
        if remaining_quantity is None:
            raise self.error_type("approved price basis is unavailable")
        if active:
            if active.policy_reason != self.resting_target_reason:
                return self.read_model.execution_payload(active)
            active_remaining = active.quantity - active.filled_quantity
            if active_remaining == remaining_quantity and active.limit_price == alpaca_target_price(
                base_value
            ):
                return self.read_model.execution_payload(active)
            await self.cancel_resting_target(
                active, reason="entry_quantity_or_valuation_target_changed"
            )
            if active.status not in self.terminal_statuses:
                return self.read_model.execution_payload(active)
            basis_cutoff = utc_now()
            sells = list(
                self.session.scalars(
                    select(PaperExecutionRecord)
                    .where(
                        PaperExecutionRecord.trade_intent_id == entry.trade_intent_id,
                        PaperExecutionRecord.side == "sell",
                    )
                    .order_by(PaperExecutionRecord.attempt_number)
                )
            )
            remaining_quantity = current_open_position_quantity(
                self.session, intent, entry, sells, basis_cutoff=basis_cutoff
            )
            if remaining_quantity is None:
                raise self.error_type("approved price basis is unavailable")
        if remaining_quantity <= 0:
            if sells:
                return self.read_model.execution_payload(sells[-1])
            raise self.error_type("paper position is already fully exited")

        account = await self.client.get_account()
        asset = await self.client.get_asset(security.ticker)
        if account.get("status") != "ACTIVE" or account.get("trading_blocked"):
            raise self.error_type("Alpaca paper account is inactive or trading-blocked")
        if asset.get("status") != "active" or not asset.get("tradable"):
            raise self.error_type("security is not tradable for paper exit")
        snapshot_input = await self.portfolio_source.get_snapshot()
        portfolio = ResearchWorkflow(self.session).ingest_portfolio(snapshot_input)
        position = next(
            (item for item in snapshot_input.positions if item.ticker.upper() == security.ticker),
            None,
        )
        available = position.quantity if position else Decimal("0")
        quantity = min(remaining_quantity, available)
        if quantity <= 0:
            raise self.error_type("paper portfolio has no long quantity available to exit")
        return await self.submit_policy_order(
            intent=intent,
            symbol=security.ticker,
            side="sell",
            quantity=quantity,
            limit_price=alpaca_target_price(base_value),
            baseline_quantity=available,
            policy_reason=self.resting_target_reason,
            time_in_force="gtc",
            audit={
                "entry_execution_id": str(entry.id),
                "portfolio_snapshot_id": str(portfolio.id),
                "base_value_target": str(base_value),
                "frozen_base_value_target": str(frozen_base_value),
                "price_basis": price_basis.metadata(),
                "broker_resident": True,
            },
        )

    async def cancel_resting_target(
        self,
        execution: PaperExecutionRecord,
        *,
        reason: str = "higher_priority_exit_trigger",
    ) -> None:
        """Cancel a target limit before a different deterministic exit takes precedence."""

        await self.reconciler.cancel_and_reconcile(
            execution,
            event_prefix="policy_target_cancel",
            audit={"reason": reason, "environment": "paper"},
        )

    async def submit_policy_order(
        self,
        *,
        intent: ApprovedTradeIntentRecord,
        symbol: str,
        side: str,
        quantity: Decimal,
        limit_price: Decimal,
        baseline_quantity: Decimal,
        policy_reason: str,
        audit: dict[str, Any],
        time_in_force: str = "day",
    ) -> dict[str, Any]:
        limit_price = alpaca_limit_price(limit_price)
        if limit_price <= 0:
            raise self.error_type("policy limit is below Alpaca's price increment")
        latest_attempt = self.session.scalar(
            select(func.max(PaperExecutionRecord.attempt_number)).where(
                PaperExecutionRecord.trade_intent_id == intent.id,
                PaperExecutionRecord.side == side,
            )
        )
        attempt_number = int(latest_attempt or 0) + 1
        client_order_id = f"contextual-{intent.id.hex[:20]}-{side}-{attempt_number}"
        request = {
            "symbol": symbol,
            "qty": decimal_text(quantity),
            "side": side,
            "type": "limit",
            "time_in_force": time_in_force,
            "limit_price": decimal_text(limit_price),
            "extended_hours": False,
            "client_order_id": client_order_id,
        }
        execution = PaperExecutionRecord(
            trade_intent_id=intent.id,
            challenge_id=None,
            client_order_id=client_order_id,
            environment="paper",
            symbol=symbol,
            side=side,
            submission_mode="autonomous_policy",
            policy_reason=policy_reason,
            attempt_number=attempt_number,
            baseline_quantity=baseline_quantity,
            quantity=quantity,
            limit_price=limit_price,
            worst_case_notional=quantity * limit_price,
            request_hash=hash_payload(request),
            status="submission_pending",
        )
        self.session.add(execution)
        try:
            self.session.flush()
            self.ledger.append_event(
                execution,
                "policy_submission_pending",
                None,
                {"request": request, "policy_reason": policy_reason, **audit},
            )
            self.session.commit()
        except IntegrityError as error:
            self.session.rollback()
            existing = self.session.scalar(
                select(PaperExecutionRecord).where(
                    PaperExecutionRecord.trade_intent_id == intent.id,
                    PaperExecutionRecord.side == side,
                    PaperExecutionRecord.attempt_number == attempt_number,
                )
            )
            if existing:
                return self.read_model.execution_payload(existing)
            raise self.error_type("policy order was already submitted") from error
        await self.submit_durable_order(execution, request, event_type="policy_submitted")
        if execution.filled_quantity > 0:
            await self.sync_filled_portfolio([execution])
        return self.read_model.execution_payload(execution)

    async def submit_durable_order(
        self,
        execution: PaperExecutionRecord,
        request: dict[str, Any],
        *,
        event_type: str,
    ) -> None:
        """Resolve one durable outbox record without ever retrying an ambiguous POST."""

        order = await self.client.get_order_by_client_id(execution.client_order_id)
        if order is None:
            try:
                order = await self.client.submit_order(request)
            except (httpx.HTTPError, TimeoutError) as submission_error:
                try:
                    order = await self.client.get_order_by_client_id(execution.client_order_id)
                except Exception as verification_error:
                    self.ledger.mark_reconciliation_required(
                        execution,
                        "submission_ambiguous:"
                        f"{type(submission_error).__name__}:"
                        f"{type(verification_error).__name__}",
                    )
                    return
                if order is not None:
                    self.ledger.apply_broker_order(
                        execution, order, "submission_resolved_by_client_id"
                    )
                    return
                if (
                    isinstance(submission_error, httpx.HTTPStatusError)
                    and submission_error.response.status_code == 422
                ):
                    self.ledger.mark_submission_rejected(execution, submission_error)
                    return
                reason = (
                    f"HTTPStatusError:{submission_error.response.status_code}"
                    if isinstance(submission_error, httpx.HTTPStatusError)
                    else type(submission_error).__name__
                )
                self.ledger.mark_reconciliation_required(execution, reason)
                return
        self.ledger.apply_broker_order(execution, order, event_type)

    async def reconcile(self, *, allow_recovery_submission: bool = True) -> dict[str, Any]:
        return await self.reconciler.reconcile(allow_recovery_submission=allow_recovery_submission)

    async def cancel(
        self, execution_id: UUID, *, reviewer: str, typed_confirmation: str
    ) -> dict[str, Any]:
        return await self.reconciler.cancel(
            execution_id,
            reviewer=reviewer,
            typed_confirmation=typed_confirmation,
        )

    async def sync_filled_portfolio(self, executions: list[PaperExecutionRecord]) -> int:
        return await self.reconciler.sync_filled_portfolio(executions)
