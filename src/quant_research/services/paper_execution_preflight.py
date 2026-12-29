from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.config import Settings
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    PaperExecutionControlEvent,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
    ResearchApproval,
    RiskProposal,
    Security,
    TradeIntentInvalidation,
)
from quant_research.domain.falsifiers import intrinsic_value_monitoring
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.processing.valuation import MODERATE_RISK_POLICY
from quant_research.services.paper_case_checks import price_break_trigger
from quant_research.services.paper_market_price import (
    StaleMarketPrice,
    current_market_price,
    stale_message,
)
from quant_research.services.price_basis import current_frozen_price_basis
from quant_research.services.research_intents import authenticated_exit_policy
from quant_research.services.research_policy import portfolio_nav_complete
from quant_research.services.research_workflow import ResearchWorkflow


class PreflightClient(Protocol):
    async def get_account(self) -> dict[str, Any]: ...
    async def get_asset(self, symbol: str) -> dict[str, Any]: ...
    async def get_clock(self) -> dict[str, Any]: ...
    async def get_latest_trade(self, symbol: str) -> dict[str, Any]: ...
    async def get_latest_quote(self, symbol: str) -> dict[str, Any]: ...


class PreflightPortfolioSource(Protocol):
    async def get_snapshot(self) -> PortfolioSnapshotInput: ...


def current_risk_capacity(
    *,
    nav: Decimal,
    cash: Decimal,
    downside_fraction: Decimal,
    average_daily_dollar_volume: Decimal,
    sector_exposure: Decimal,
    experimental: bool,
    uncertainty_multiplier: Decimal,
) -> Decimal:
    """Recompute the production entry capacity from current portfolio state."""

    sizing = MODERATE_RISK_POLICY.size_position(
        nav=nav,
        cash=cash,
        downside_fraction=downside_fraction,
        average_daily_dollar_volume=average_daily_dollar_volume,
        sector_exposure=sector_exposure,
        experimental=experimental,
    )
    return (sizing.maximum_notional * uncertainty_multiplier).quantize(Decimal("0.01"))


class PaperExecutionPreflight:
    """Canonical approval, kill-switch, freshness, and risk-capacity gate."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        client: PreflightClient,
        portfolio_source: PreflightPortfolioSource,
        *,
        error_type: type[RuntimeError],
        terminal_statuses: set[str],
    ) -> None:
        self.session = session
        self.settings = settings
        self.client = client
        self.portfolio_source = portfolio_source
        self.error_type = error_type
        self.terminal_statuses = terminal_statuses

    def entry_baseline(
        self, intent: ApprovedTradeIntentRecord, portfolio: PortfolioSnapshot
    ) -> Decimal:
        baseline = self.session.scalar(
            select(PortfolioPosition.quantity).where(
                PortfolioPosition.portfolio_snapshot_id == portfolio.id,
                PortfolioPosition.security_id == intent.security_id,
            )
        ) or Decimal("0")
        if baseline > 0:
            raise self.error_type("an existing paper position already owns this security")
        outstanding_same_security_buy = self.session.scalar(
            select(PaperExecutionRecord.id)
            .join(
                ApprovedTradeIntentRecord,
                ApprovedTradeIntentRecord.id == PaperExecutionRecord.trade_intent_id,
            )
            .where(
                ApprovedTradeIntentRecord.security_id == intent.security_id,
                PaperExecutionRecord.side == "buy",
                PaperExecutionRecord.status.not_in(self.terminal_statuses),
            )
        )
        if outstanding_same_security_buy is not None:
            raise self.error_type("an outstanding paper buy already targets this security")
        return baseline

    def system_failures(self, *, require_enabled: bool) -> list[str]:
        failures: list[str] = []
        if not self.settings.paper_execution_enabled:
            failures.append("paper_execution_feature_disabled")
        if not self.settings.alpaca_api_key or not self.settings.alpaca_api_secret:
            failures.append("missing_alpaca_paper_credentials")
        unresolved = self.session.scalar(
            select(PaperExecutionRecord.id).where(
                PaperExecutionRecord.reconciliation_error.is_not(None)
            )
        )
        if unresolved:
            failures.append("unresolved_execution_reconciliation")
        if require_enabled:
            latest = self.session.scalar(
                select(PaperExecutionControlEvent).order_by(
                    PaperExecutionControlEvent.created_at.desc()
                )
            )
            if latest is None or latest.action != "enable":
                failures.append("paper_execution_kill_switch_locked")
        return failures

    def load_valid_intent(
        self, intent_id: UUID
    ) -> tuple[ApprovedTradeIntentRecord, ResearchApproval, RiskProposal, Security]:
        failures = self.system_failures(require_enabled=True)
        intent = self.session.get(ApprovedTradeIntentRecord, intent_id)
        if intent is None:
            raise LookupError(str(intent_id))
        approval = self.session.get(ResearchApproval, intent.approval_id)
        risk = self.session.get(RiskProposal, approval.risk_proposal_id) if approval else None
        security = self.session.get(Security, intent.security_id)
        if not approval or not risk or not security:
            failures.append("incomplete_approval_chain")
        if intent.side != "buy" or intent.executable:
            failures.append("unsupported_intent_contract")
        if aware_datetime(intent.expires_at) <= utc_now():
            failures.append("approved_intent_expired")
        if self.session.scalar(
            select(TradeIntentInvalidation.id).where(
                TradeIntentInvalidation.trade_intent_id == intent.id
            )
        ):
            failures.append("approved_intent_invalidated")
        if approval is not None:
            from quant_research.services.filing_coverage import (
                authenticate_approval_source_observations,
            )

            try:
                authenticate_approval_source_observations(approval, intent, current_as_of=utc_now())
            except ValueError:
                failures.append("approval_source_observation_unreconciled")
        if approval and risk:
            latest_risk = self.session.scalar(
                select(RiskProposal.id)
                .where(RiskProposal.candidate_id == approval.candidate_id)
                .order_by(RiskProposal.as_of.desc())
            )
            if latest_risk != risk.id:
                failures.append("approval_not_based_on_latest_risk_proposal")
        if failures:
            raise self.error_type(f"paper execution blocked: {sorted(set(failures))}")
        assert approval and risk and security
        return intent, approval, risk, security

    async def live_preflight(
        self,
        intent: ApprovedTradeIntentRecord,
        risk: RiskProposal,
        security: Security,
    ) -> dict[str, Any]:
        account = await self.client.get_account()
        if account.get("status") != "ACTIVE" or account.get("trading_blocked"):
            raise self.error_type("Alpaca paper account is inactive or trading-blocked")
        if account.get("account_blocked") or account.get("currency") != "USD":
            raise self.error_type("Alpaca paper account is blocked or non-USD")
        asset = await self.client.get_asset(security.ticker)
        if (
            asset.get("status") != "active"
            or not asset.get("tradable")
            or asset.get("class") != "us_equity"
        ):
            raise self.error_type("security is not an active, tradable US equity")
        clock = await self.client.get_clock()
        if not clock.get("is_open"):
            raise self.error_type("paper orders are restricted to the regular market session")
        try:
            market = await current_market_price(
                self.client, security.ticker, side="buy", settings=self.settings
            )
        except StaleMarketPrice as error:
            raise self.error_type(stale_message(error)) from error
        observed = market.price
        decision_at = utc_now()
        price_basis = current_frozen_price_basis(
            self.session,
            intent,
            price_as_of=market.as_of,
            source_cutoff=decision_at,
        )
        entry_ceiling = price_basis.valuation_price(intent.entry_ceiling)
        if entry_ceiling is None:
            raise self.error_type(
                "approved price basis is unavailable: "
                + str(
                    price_basis.valuation_reason
                    or price_basis.reason
                    or "nonpositive valuation price"
                )
            )
        if observed > entry_ceiling:
            raise self.error_type("current quote is above the approved entry ceiling")
        try:
            exit_policy = authenticated_exit_policy(intent)
        except ValueError as error:
            raise self.error_type(str(error)) from error
        downside_value = (
            price_basis.valuation_price(Decimal(str(exit_policy["downside_review_price"])))
            if isinstance(exit_policy, dict)
            and exit_policy.get("downside_review_price") is not None
            else None
        )
        if downside_value is None:
            raise self.error_type("approved downside valuation is unavailable or nonpositive")
        if (
            not intrinsic_value_monitoring(exit_policy)
            and downside_value < entry_ceiling
            and observed <= downside_value
        ):
            raise self.error_type("current quote is at or below the approved downside threshold")
        explicit = price_break_trigger(
            exit_policy,
            price=observed,
            evaluated_at=decision_at,
            factor=price_basis.factor,
            cash_offset=price_basis.cash_offset,
        )
        if explicit is not None:
            raise self.error_type("explicit approved price stop is triggered: " + explicit)

        snapshot_input = await self.portfolio_source.get_snapshot()
        portfolio = ResearchWorkflow(self.session).ingest_portfolio(snapshot_input)
        if not portfolio_nav_complete(portfolio.source_metadata):
            raise self.error_type("paper portfolio NAV is incomplete: unresolved merger cash claim")
        if aware_datetime(portfolio.as_of) < utc_now() - timedelta(minutes=5):
            raise self.error_type("authoritative paper portfolio snapshot is stale")
        risk_portfolio = self.session.get(PortfolioSnapshot, risk.portfolio_snapshot_id)
        if risk_portfolio is None:
            raise self.error_type("paper portfolio changed since approval: snapshot is missing")
        approved_transaction_state_hash = risk.constraints.get(
            "portfolio_transaction_state_hash"
        ) or risk_portfolio.source_metadata.get("state_hash")
        current_transaction_state_hash = portfolio.source_metadata.get("state_hash")
        if (
            not approved_transaction_state_hash
            or approved_transaction_state_hash != current_transaction_state_hash
            or risk_portfolio.source_metadata.get("state_hash") != current_transaction_state_hash
        ):
            raise self.error_type(
                "paper portfolio changed since approval: transaction state differs"
            )
        current_capacity = self.current_risk_capacity(
            risk,
            portfolio,
            security,
            current_downside_fraction=(entry_ceiling - downside_value) / entry_ceiling,
        )
        executable_quantity = (intent.maximum_notional / entry_ceiling).to_integral_value(
            rounding=ROUND_FLOOR
        )
        executable_notional = executable_quantity * entry_ceiling
        if executable_notional > current_capacity:
            raise self.error_type("approved notional exceeds current paper portfolio risk capacity")
        return {
            "portfolio": portfolio,
            "account_id_suffix": str(account.get("id") or "")[-6:],
            "observed_price": str(observed),
            "quote_as_of": market.as_of.isoformat(),
            "quote_age_seconds": round(market.age_seconds, 3),
            "market_price": market.metadata(),
            "entry_ceiling": str(entry_ceiling),
            "frozen_entry_ceiling": str(intent.entry_ceiling),
            "price_basis": price_basis.metadata(),
            "maximum_notional": str(intent.maximum_notional),
            "cash": str(portfolio.cash),
            "regular_session_open": True,
            "asset_tradable": True,
            "current_risk_capacity": str(current_capacity),
        }

    def current_risk_capacity(
        self,
        risk: RiskProposal,
        portfolio: PortfolioSnapshot,
        security: Security,
        *,
        current_downside_fraction: Decimal,
    ) -> Decimal:
        candidate = self.session.get(Candidate, risk.candidate_id)
        if candidate is None:
            raise self.error_type("risk candidate is unavailable")
        sector_exposure = self.session.scalar(
            select(func.coalesce(func.sum(PortfolioPosition.market_value), 0))
            .join(Security, Security.id == PortfolioPosition.security_id)
            .where(
                PortfolioPosition.portfolio_snapshot_id == portfolio.id,
                Security.sector == security.sector,
            )
        )
        downside_fraction = max(
            Decimal(str(risk.constraints.get("sizing_downside_fraction", "1"))),
            current_downside_fraction,
        )
        uncertainty_multiplier = Decimal(
            str(risk.constraints.get("policy_uncertainty_multiplier", "1"))
        )
        return current_risk_capacity(
            nav=portfolio.nav,
            cash=portfolio.cash,
            downside_fraction=downside_fraction,
            average_daily_dollar_volume=security.avg_daily_dollar_volume or Decimal("0"),
            sector_exposure=Decimal(str(sector_exposure or 0)),
            experimental=candidate.detector_status != "mature",
            uncertainty_multiplier=uncertainty_multiplier,
        )
