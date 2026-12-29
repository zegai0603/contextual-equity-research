from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    Candidate,
    PortfolioPosition,
    PortfolioSnapshot,
    ResearchSnapshot,
    RiskProposal,
    Security,
    ValuationRun,
)
from quant_research.domain.enums import CandidateStatus, DetectorMaturity
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.payload_hash import hash_payload as _hash_payload
from quant_research.processing.noncontrolling_reserve import (
    NONCONTROLLING_RESERVE_METHOD,
    NONCONTROLLING_RESERVE_SNAPSHOT_KEY,
)
from quant_research.processing.valuation import MODERATE_RISK_POLICY, PositionSizingResult
from quant_research.services.fundamentals import ASSUMED_ZERO_INTEREST_ADD_BACK
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_intents import (
    five_trading_days as _five_trading_days,
)
from quant_research.services.research_intents import (
    invalidate_trade_intents,
)
from quant_research.services.research_intents import (
    portfolio_input_state_hash as _portfolio_input_state_hash,
)
from quant_research.services.research_policy import (
    PORTFOLIO_RISK_STATE_VERSION,
    policy_uncertainty_multiplier,
    policy_waiver_rationale,
    portfolio_nav_complete,
    portfolio_risk_state_hash,
    unwaivable_financial_failures,
)
from quant_research.services.review import ReviewService
from quant_research.services.sec_evidence_resolution import (
    PPE_ONLY_CAPEX_RESERVE_METHOD,
    PPE_ONLY_CAPEX_RESERVE_RATE,
    TREASURY_CASH_YIELD_FALLBACK_METHOD,
    TREASURY_CASH_YIELD_FALLBACK_RATE,
)


def _recorded_assumption_field(valuation: ValuationRun | None, key: str, field: str) -> str | None:
    """One field of a JSON receipt recorded in the published valuation's scenario."""
    scenario = (valuation.inputs or {}).get("scenario") if valuation is not None else None
    snapshot = scenario.get("source_assumption_snapshot") if isinstance(scenario, dict) else None
    raw = snapshot.get(key) if isinstance(snapshot, dict) else None
    if not isinstance(raw, str):
        return None
    receipt = json.loads(raw)
    value = receipt.get(field) if isinstance(receipt, dict) else None
    return str(value) if value is not None else None


def treasury_income_forecast_method(valuation: ValuationRun | None) -> str | None:
    """The assumed treasury-income forecast method deducted by the published valuation."""
    return _recorded_assumption_field(valuation, "treasury_income_forecast", "method")


def cash_interest_assessment_status(valuation: ValuationRun | None) -> str | None:
    """The untagged cash-interest assumption recorded by the published valuation."""
    return _recorded_assumption_field(valuation, "cash_interest_assessment", "status")


def capex_reserve_method(valuation: ValuationRun | None) -> str | None:
    """The assumed capex reserve method deducted by the published valuation."""
    return _recorded_assumption_field(valuation, "combined_capex_forecast", "method")


def noncontrolling_reserve_method(valuation: ValuationRun | None) -> str | None:
    """The outside-ownership reserve method deducted by the published valuation."""
    return _recorded_assumption_field(valuation, NONCONTROLLING_RESERVE_SNAPSHOT_KEY, "method")


@dataclass(frozen=True)
class RiskProposalEvaluation:
    failures: list[str]
    downside_fraction: Decimal
    entry_ceiling: Decimal
    sizing: PositionSizingResult
    uncertainty_multiplier: Decimal
    proposed_max_notional: Decimal
    binding_constraint: str
    policy_waivable_failures: list[str]
    unwaivable_research_blockers: list[str]


def evaluate_risk_proposal(
    *,
    readiness_failures: list[str],
    now: datetime,
    portfolio_as_of: datetime,
    current_price: Decimal | None,
    valuation_entry_ceiling: Decimal | None,
    valuation_downside_value: Decimal | None,
    has_held_position: bool,
    nav: Decimal,
    cash: Decimal,
    average_daily_dollar_volume: Decimal,
    sector_exposure: Decimal,
    experimental: bool,
    decision_sensitivity: dict[str, object],
    treasury_income_method: str | None = None,
    cash_interest_status: str | None = None,
    capex_reserve_method: str | None = None,
    noncontrolling_reserve_method: str | None = None,
) -> RiskProposalEvaluation:
    """Evaluate the production risk contract without persistence or wall-clock coupling."""

    failures = list(readiness_failures)
    aware_portfolio_as_of = (
        portfolio_as_of.replace(tzinfo=UTC)
        if portfolio_as_of.tzinfo is None
        else portfolio_as_of.astimezone(UTC)
    )
    aware_now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    if aware_now - aware_portfolio_as_of > timedelta(days=1):
        failures.append("stale_portfolio_snapshot")
    if current_price is None or valuation_entry_ceiling is None or valuation_downside_value is None:
        downside_fraction = Decimal("1")
        entry_ceiling = current_price or Decimal("0")
        failures.append("missing_valid_valuation_for_risk")
    else:
        entry_ceiling = valuation_entry_ceiling.quantize(Decimal("0.00000001"))
        if (
            valuation_entry_ceiling <= 0
            or valuation_downside_value < 0
            or valuation_downside_value >= valuation_entry_ceiling
        ):
            failures.append("invalid_downside_at_entry_ceiling")
            downside_fraction = Decimal("1")
        else:
            downside_fraction = (
                valuation_entry_ceiling - valuation_downside_value
            ) / valuation_entry_ceiling
        if current_price > valuation_entry_ceiling:
            failures.append("current_price_above_two_to_one_entry_ceiling")
    if has_held_position:
        failures.append("existing_position_in_security")
    sizing = MODERATE_RISK_POLICY.size_position(
        nav=nav,
        cash=cash,
        downside_fraction=downside_fraction,
        average_daily_dollar_volume=average_daily_dollar_volume,
        sector_exposure=sector_exposure,
        experimental=experimental,
    )
    failures = sorted(set(failures))
    uncertainty_multiplier = policy_uncertainty_multiplier(
        failures,
        decision_sensitivity,
        treasury_cash_yield_fallback=(
            treasury_income_method == TREASURY_CASH_YIELD_FALLBACK_METHOD
        ),
        untagged_cash_interest=cash_interest_status == ASSUMED_ZERO_INTEREST_ADD_BACK,
        ppe_only_capex_reserve=capex_reserve_method == PPE_ONLY_CAPEX_RESERVE_METHOD,
        noncontrolling_ownership_reserve=(
            noncontrolling_reserve_method == NONCONTROLLING_RESERVE_METHOD
        ),
    )
    proposed_max_notional = (sizing.maximum_notional * uncertainty_multiplier).quantize(
        Decimal("0.01")
    )
    if proposed_max_notional <= 0:
        failures = sorted(set(failures) | {"no_positive_position_capacity"})
    return RiskProposalEvaluation(
        failures=failures,
        downside_fraction=downside_fraction,
        entry_ceiling=entry_ceiling,
        sizing=sizing,
        uncertainty_multiplier=uncertainty_multiplier,
        proposed_max_notional=proposed_max_notional,
        binding_constraint=(
            "policy_evidence_uncertainty"
            if uncertainty_multiplier < 1
            else sizing.binding_constraint
        ),
        policy_waivable_failures=[
            failure
            for failure in failures
            if policy_waiver_rationale(failure, decision_sensitivity) is not None
        ],
        unwaivable_research_blockers=sorted(
            set(
                unwaivable_financial_failures(
                    readiness_failures,
                    policy=False,
                    decision_sensitivity=decision_sensitivity,
                )
            )
        ),
    )


class PortfolioRiskService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def ingest_portfolio(self, data: PortfolioSnapshotInput) -> PortfolioSnapshot:
        state_hash = _portfolio_input_state_hash(data)
        risk_state_hash = portfolio_risk_state_hash(data)
        source_metadata = dict(data.source_metadata) | {
            "state_hash": state_hash,
            "risk_state_hash": risk_state_hash,
            "risk_state_version": PORTFOLIO_RISK_STATE_VERSION,
        }
        payload = data.model_dump(mode="json") | {"source_metadata": source_metadata}
        digest = _hash_payload(payload)
        existing = self.session.scalar(
            select(PortfolioSnapshot).where(PortfolioSnapshot.source_hash == digest)
        )
        if existing:
            return existing
        latest = self.session.scalar(
            select(PortfolioSnapshot).order_by(PortfolioSnapshot.as_of.desc())
        )
        requested_tickers = [item.ticker.upper() for item in data.positions]
        securities = list(
            self.session.scalars(
                select(Security)
                .where(
                    Security.ticker.in_(set(requested_tickers)),
                    Security.active_to.is_(None),
                )
                .order_by(Security.ticker, Security.active_from.desc())
            )
        )
        security_by_ticker: dict[str, Security] = {}
        for available_security in securities:
            security_by_ticker.setdefault(available_security.ticker, available_security)
        for ticker in requested_tickers:
            if ticker not in security_by_ticker:
                raise ResearchReadinessError(f"portfolio ticker not found: {ticker}")
        snapshot = PortfolioSnapshot(
            as_of=data.as_of,
            nav=data.nav,
            cash=data.cash,
            source_hash=digest,
            source_metadata=source_metadata,
        )
        self.session.add(snapshot)
        self.session.flush()
        for item in data.positions:
            resolved_security = security_by_ticker[item.ticker.upper()]
            self.session.add(
                PortfolioPosition(
                    portfolio_snapshot_id=snapshot.id,
                    security_id=resolved_security.id,
                    quantity=item.quantity,
                    market_value=item.market_value,
                )
            )
        if latest is None or latest.source_metadata.get("state_hash") != state_hash:
            invalidate_trade_intents(
                self.session,
                reason="portfolio_snapshot_changed",
                observed_hash=state_hash,
                details={
                    "portfolio_snapshot_id": str(snapshot.id),
                    "as_of": data.as_of.isoformat(),
                    "source": source_metadata.get("source"),
                    "transaction_state_hash": state_hash,
                },
            )
        self.session.commit()
        self.session.refresh(snapshot)
        return snapshot

    def create_risk_proposal(
        self,
        candidate_id: UUID,
        research_snapshot_id: UUID | None = None,
        portfolio_snapshot_id: UUID | None = None,
    ) -> RiskProposal:
        candidate = self.session.get(Candidate, candidate_id)
        if candidate is None:
            raise LookupError(str(candidate_id))
        research = (
            self.session.get(ResearchSnapshot, research_snapshot_id)
            if research_snapshot_id
            else self.session.scalar(
                select(ResearchSnapshot)
                .where(ResearchSnapshot.candidate_id == candidate.id)
                .order_by(ResearchSnapshot.version.desc())
            )
        )
        portfolio = (
            self.session.get(PortfolioSnapshot, portfolio_snapshot_id)
            if portfolio_snapshot_id
            else self.session.scalar(
                select(PortfolioSnapshot).order_by(PortfolioSnapshot.as_of.desc())
            )
        )
        if research is None or portfolio is None:
            raise ResearchReadinessError("research and portfolio snapshots are required")
        security = self._security(candidate)
        valuation = (
            self.session.get(ValuationRun, research.valuation_run_id)
            if research.valuation_run_id
            else None
        )
        current_price = security.last_price or candidate.current_review_price
        positions = list(
            self.session.scalars(
                select(PortfolioPosition).where(
                    PortfolioPosition.portfolio_snapshot_id == portfolio.id
                )
            )
        )
        has_held_position = any(
            position.security_id == security.id and position.quantity > 0 for position in positions
        )
        position_security_ids = {position.security_id for position in positions}
        sector_by_security_id: dict[UUID, str | None] = {
            security_id: sector
            for security_id, sector in self.session.execute(
                select(Security.id, Security.sector).where(Security.id.in_(position_security_ids))
            ).tuples()
        }
        sector_exposure = sum(
            (
                position.market_value
                for position in positions
                if sector_by_security_id.get(position.security_id) == security.sector
            ),
            Decimal("0"),
        )
        decision_sensitivity = research.payload.get("decision_sensitivity", {})
        if not isinstance(decision_sensitivity, dict):
            decision_sensitivity = {}
        now = utc_now()
        treasury_method = treasury_income_forecast_method(valuation)
        cash_interest_status = cash_interest_assessment_status(valuation)
        capex_method = capex_reserve_method(valuation)
        ownership_method = noncontrolling_reserve_method(valuation)
        evaluation = evaluate_risk_proposal(
            readiness_failures=list(research.readiness_failures)
            + (
                []
                if portfolio_nav_complete(portfolio.source_metadata)
                else ["incomplete_portfolio_nav"]
            ),
            now=now,
            portfolio_as_of=portfolio.as_of,
            current_price=current_price,
            valuation_entry_ceiling=(
                Decimal(str(valuation.outputs["entry_ceiling"])) if valuation is not None else None
            ),
            valuation_downside_value=(
                Decimal(str(valuation.outputs["downside_value_per_share"]))
                if valuation is not None
                else None
            ),
            has_held_position=has_held_position,
            nav=portfolio.nav,
            cash=portfolio.cash,
            average_daily_dollar_volume=security.avg_daily_dollar_volume or Decimal("0"),
            sector_exposure=sector_exposure,
            experimental=candidate.detector_status != DetectorMaturity.MATURE.value,
            decision_sensitivity=decision_sensitivity,
            treasury_income_method=treasury_method,
            cash_interest_status=cash_interest_status,
            capex_reserve_method=capex_method,
            noncontrolling_reserve_method=ownership_method,
        )
        failures = evaluation.failures
        downside_fraction = evaluation.downside_fraction
        entry_ceiling = evaluation.entry_ceiling
        sizing = evaluation.sizing
        uncertainty_multiplier = evaluation.uncertainty_multiplier
        proposed_max_notional = evaluation.proposed_max_notional
        policy_waivable_failures = evaluation.policy_waivable_failures
        calculation_version = MODERATE_RISK_POLICY.calculation_version
        binding_constraint = evaluation.binding_constraint
        executable_quantity = (
            (proposed_max_notional / entry_ceiling).to_integral_value(rounding=ROUND_FLOOR)
            if entry_ceiling > 0
            else Decimal("0")
        )
        unwaivable_research_blockers = evaluation.unwaivable_research_blockers
        latest_risk = self.session.scalar(
            select(RiskProposal)
            .where(RiskProposal.candidate_id == candidate.id)
            .order_by(RiskProposal.as_of.desc())
        )
        if (
            unwaivable_research_blockers
            and not has_held_position
            and latest_risk is not None
            and latest_risk.research_snapshot_id == research.id
            and latest_risk.constraints.get("unwaivable_research_blockers")
            == unwaivable_research_blockers
        ):
            # Recomputing a portfolio-sensitive proposal cannot make an immutable
            # research blocker approvable.  Retain the prior diagnostic instead of
            # churning proposals and invalidations; held positions never take this path.
            self.session.commit()
            return latest_risk
        if (
            latest_risk is not None
            and latest_risk.research_snapshot_id == research.id
            and latest_risk.entry_ceiling == entry_ceiling
            and latest_risk.binding_constraint == binding_constraint
            and latest_risk.readiness_failures == failures
            and latest_risk.calculation_version == calculation_version
            and latest_risk.constraints.get("portfolio_transaction_state_hash")
            == portfolio.source_metadata.get("state_hash")
            and aware_datetime(latest_risk.expires_at) > now
            and (latest_risk.proposed_max_notional / latest_risk.entry_ceiling).to_integral_value(
                rounding=ROUND_FLOOR
            )
            == executable_quantity
        ):
            if candidate.status == CandidateStatus.VALUATION_READY:
                ReviewService(self.session).transition_candidate(
                    candidate,
                    CandidateStatus.READY_FOR_REVIEW,
                    reason="risk_execution_authority_reused",
                    actor="research-workflow",
                    workflow_name="propose_risk",
                    workflow_run_id=str(latest_risk.id),
                    effective_at=now,
                )
            self.session.commit()
            return latest_risk
        risk_input_hash = _hash_payload(
            {
                "candidate_id": str(candidate.id),
                "research_hash": research.evidence_hash,
                "portfolio_risk_state_hash": (
                    portfolio.source_metadata.get("risk_state_hash") or portfolio.source_hash
                ),
                "current_price": str(current_price) if current_price is not None else None,
                "market_data_as_of": (
                    security.market_data_as_of.isoformat() if security.market_data_as_of else None
                ),
                "failures": failures,
                "raw_sizing": {
                    "maximum_notional": str(sizing.maximum_notional),
                    "binding_constraint": sizing.binding_constraint,
                    "capacities": {key: str(value) for key, value in sizing.capacities.items()},
                },
                "uncertainty_multiplier": str(uncertainty_multiplier),
                "calculation_version": calculation_version,
            }
        )
        if (
            latest_risk is not None
            and latest_risk.constraints.get("input_hash") == risk_input_hash
            and aware_datetime(latest_risk.expires_at) > now
        ):
            if candidate.status == CandidateStatus.VALUATION_READY:
                ReviewService(self.session).transition_candidate(
                    candidate,
                    CandidateStatus.READY_FOR_REVIEW,
                    reason="risk_proposal_reused",
                    actor="research-workflow",
                    workflow_name="propose_risk",
                    workflow_run_id=risk_input_hash,
                    effective_at=now,
                )
            self.session.commit()
            return latest_risk
        proposal = RiskProposal(
            candidate_id=candidate.id,
            research_snapshot_id=research.id,
            portfolio_snapshot_id=portfolio.id,
            as_of=now,
            proposed_max_notional=proposed_max_notional,
            entry_ceiling=entry_ceiling,
            expires_at=_five_trading_days(now),
            constraints={key: str(value) for key, value in sizing.capacities.items()}
            | MODERATE_RISK_POLICY.constraint_metadata()
            | {
                "input_hash": risk_input_hash,
                "portfolio_risk_state_hash": portfolio.source_metadata.get("risk_state_hash"),
                "portfolio_risk_state_version": portfolio.source_metadata.get("risk_state_version"),
                "portfolio_transaction_state_hash": portfolio.source_metadata.get("state_hash"),
                "executable_quantity": str(executable_quantity),
                "loss_budget_reference": "entry_ceiling",
                "sizing_downside_fraction": str(downside_fraction),
                "pre_uncertainty_maximum_notional": str(sizing.maximum_notional),
                "policy_uncertainty_multiplier": str(uncertainty_multiplier),
                **(
                    {
                        "treasury_income_sizing": {
                            "method": treasury_method,
                            "multiplier": str(uncertainty_multiplier),
                            "reason": (
                                "Treasury income was not reconciled from primary statements; "
                                "the valuation deducts an assumed "
                                f"{TREASURY_CASH_YIELD_FALLBACK_RATE:.0%} yield on reported "
                                "cash, so notional is quartered."
                            ),
                        }
                    }
                    if treasury_method == TREASURY_CASH_YIELD_FALLBACK_METHOD
                    else {}
                ),
                **(
                    {
                        "cash_interest_sizing": {
                            "status": cash_interest_status,
                            "multiplier": str(uncertainty_multiplier),
                            "reason": (
                                "Reported debt has no tagged cash interest paid; the valuation "
                                "keeps interest inside US-GAAP operating cash flow with no "
                                "after-tax add-back, so notional is quartered (not compounded "
                                "with other quarter-size reasons)."
                            ),
                        }
                    }
                    if cash_interest_status == ASSUMED_ZERO_INTEREST_ADD_BACK
                    else {}
                ),
                **(
                    {
                        "capex_reserve_sizing": {
                            "method": capex_method,
                            "multiplier": str(uncertainty_multiplier),
                            "reason": (
                                "Capex coverage is PP&E only; the valuation deducts an assumed "
                                "reserve of the larger of unspecified net investing receipts "
                                f"and {PPE_ONLY_CAPEX_RESERVE_RATE:.0%} of PP&E capex, so "
                                "notional is quartered (not compounded with other quarter-size "
                                "reasons)."
                            ),
                        }
                    }
                    if capex_method == PPE_ONLY_CAPEX_RESERVE_METHOD
                    else {}
                ),
                **(
                    {
                        "noncontrolling_ownership_reserve_sizing": {
                            "method": ownership_method,
                            "multiplier": str(uncertainty_multiplier),
                            "reason": (
                                "Outside subsidiary ownership is not source-valued; the "
                                "valuation deducts an assumed reserve of the larger of its "
                                "carrying value and the outside earnings share of the flat "
                                "case, so notional is quartered (not compounded with other "
                                "quarter-size reasons)."
                            ),
                        }
                    }
                    if ownership_method == NONCONTROLLING_RESERVE_METHOD
                    else {}
                ),
                "policy_waivable_failures": policy_waivable_failures,
                "unwaivable_research_blockers": unwaivable_research_blockers,
                "decision_sensitivity": decision_sensitivity,
                "valuation_role": research.payload.get("valuation_role"),
            },
            binding_constraint=binding_constraint,
            readiness_failures=failures,
            calculation_version=calculation_version,
        )
        self.session.add(proposal)
        self.session.flush()
        invalidate_trade_intents(
            self.session,
            candidate_id=candidate.id,
            reason="risk_proposal_changed",
            observed_hash=_hash_payload(
                {
                    "risk_proposal_id": str(proposal.id),
                    "calculation_version": proposal.calculation_version,
                    "maximum_notional": str(proposal.proposed_max_notional),
                    "entry_ceiling": str(proposal.entry_ceiling),
                }
            ),
            details={
                "new_risk_proposal_id": str(proposal.id),
                "calculation_version": proposal.calculation_version,
            },
        )
        ReviewService(self.session).transition_candidate(
            candidate,
            CandidateStatus.READY_FOR_REVIEW,
            reason="risk_proposal_created",
            actor="research-workflow",
            workflow_name="propose_risk",
            workflow_run_id=risk_input_hash,
            effective_at=proposal.as_of,
        )
        self.session.commit()
        self.session.refresh(proposal)
        return proposal

    def _security(self, candidate: Candidate) -> Security:
        security_id = candidate.security_id
        if security_id is None and candidate.market_event is not None:
            security_id = candidate.market_event.security_id
        security = self.session.get(Security, security_id) if security_id else None
        if security is None:
            raise ResearchReadinessError("candidate has no resolved security")
        return security
