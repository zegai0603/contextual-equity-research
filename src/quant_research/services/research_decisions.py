from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    CapitalStructureSnapshot,
    EvidenceItem,
    FundamentalSnapshot,
    PaperExecutionRecord,
    PortfolioSnapshot,
    ResearchApproval,
    ResearchCase,
    ResearchSnapshot,
    RiskProposal,
    Security,
    TradeIntentInvalidation,
    ValuationRun,
)
from quant_research.domain.enums import (
    EVENT_DETECTOR_TYPES,
    ApprovalMode,
    CandidateStatus,
    DecisionType,
    DetectorType,
)
from quant_research.domain.financials import TargetPriceContract
from quant_research.domain.research_schemas import ResearchDecisionRequest
from quant_research.payload_hash import hash_payload as _hash_payload
from quant_research.services.filing_coverage import (
    StaleFilingCoverageError,
    approval_source_observations,
    authenticate_approval_source_observations,
)
from quant_research.services.market_calendar import market_data_is_current
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_intents import (
    invalidate_trade_intents,
    lock_security_candidates,
    trade_strategy,
)
from quant_research.services.research_policy import (
    policy_waiver_rationale,
    unwaivable_financial_failures,
)
from quant_research.services.research_valuation import (
    authenticate_cash_capex_contract,
    authenticate_parent_earnings_contract,
)
from quant_research.services.review import ReviewService


def policy_disallowed_failures(
    failures: list[str], decision_sensitivity: dict[str, object]
) -> list[str]:
    """Return readiness failures the deterministic policy cannot waive."""

    return [
        failure
        for failure in failures
        if policy_waiver_rationale(failure, decision_sensitivity) is None
    ]


def financial_contract_failures(
    failures: list[str],
    *,
    policy: bool,
    decision_sensitivity: dict[str, object],
    lineage_failures: set[str] | None = None,
) -> list[str]:
    """Return unwaivable financial and decision-lineage failures."""

    return sorted(
        set(
            unwaivable_financial_failures(
                failures,
                policy=policy,
                decision_sensitivity=decision_sensitivity,
            )
        )
        | (set(failures) & (lineage_failures or set()))
    )


def approval_eligibility_failures(
    *,
    base_failures: list[str] | None = None,
    case_failures: list[str] | None = None,
    candidate_expired: bool = False,
    active_pending_authority: bool = False,
    latest_research: bool = True,
    latest_fundamental: bool = True,
    latest_capital_structure: bool = True,
    latest_portfolio: bool = True,
    risk_expired: bool = False,
    market_data_current: bool = True,
) -> list[str]:
    """Build the complete production approval gate set without persistence lookups."""

    failures = list(base_failures or [])
    failures.extend(f"automated_case:{failure}" for failure in case_failures or [])
    if candidate_expired:
        failures.append("candidate_expired")
    if active_pending_authority:
        failures.append("active_same_security_pending_entry_authority")
    if not latest_research:
        failures.append("risk_not_based_on_latest_research_snapshot")
    if not latest_fundamental:
        failures.append("research_not_based_on_latest_fundamental_snapshot")
    if not latest_capital_structure:
        failures.append("research_not_based_on_latest_capital_structure_snapshot")
    if not latest_portfolio:
        failures.append("risk_not_based_on_latest_portfolio_snapshot")
    if risk_expired:
        failures.append("risk_proposal_expired")
    if not market_data_current:
        failures.append("stale_current_review_price")
    return sorted(set(failures))


class ResearchDecisionService:
    calculation_version = "research-workflow.v1"

    def __init__(self, session: Session, *, object_store: Any = None) -> None:
        self.session = session
        self.object_store = object_store

    def _authenticate_new_earnings_approval(
        self, candidate: Candidate, research: ResearchSnapshot
    ) -> None:
        def mapping(value: Any) -> dict[str, Any]:
            return value if isinstance(value, dict) else {}

        valuation = (
            self.session.get(ValuationRun, research.valuation_run_id)
            if research.valuation_run_id
            else None
        )
        assumptions = mapping(research.payload.get("assumptions"))
        raw_contract = mapping(assumptions.get("valuation_contract"))
        inputs = mapping(valuation.inputs) if valuation is not None else {}
        earnings = (
            mapping(inputs.get("scenario")).get("parent_earnings_capitalization")
            or mapping(raw_contract.get("scenario")).get("parent_earnings_capitalization")
            or (
                valuation is not None
                and mapping(valuation.sensitivities).get("model") == "ordinary-common-earnings.v1"
            )
            or mapping(assumptions.get("common_equity_claims_resolution")).get("valuation_basis")
            == "parent_common_earnings"
            or self.session.scalar(
                select(EvidenceItem.id).where(
                    EvidenceItem.candidate_id == candidate.id,
                    EvidenceItem.evidence_type == "sec_parent_common_earnings",
                )
            )
            is not None
        )
        if not earnings:
            return
        if valuation is None or valuation.candidate_id != candidate.id or not valuation.valid:
            raise ResearchReadinessError("parent_earnings_new_approval_requires_published_model")
        contract = TargetPriceContract.model_validate(raw_contract)
        published = TargetPriceContract.model_validate(
            {
                name: inputs.get(name)
                for name in (
                    "scenario",
                    "base_equity_value",
                    "downside_equity_value",
                    "dcf_calculation_lineage",
                )
            }
        )
        if contract != published:
            raise ValueError("parent earnings approval differs from published contract")
        identity = research.payload.get("input_lineage", {}).get("fundamental_snapshot_id")
        fundamentals = self.session.get(FundamentalSnapshot, UUID(identity)) if identity else None
        if fundamentals is None or fundamentals.security_id != candidate.security_id:
            raise ResearchReadinessError(
                "parent_earnings_new_approval_requires_current_fundamentals"
            )
        authenticate_parent_earnings_contract(
            contract,
            fundamentals,
            session=self.session,
            supplied_claims=assumptions.get("common_equity_claims_resolution"),
            object_store=self.object_store,
        )

    def _authenticate_new_cash_approval(
        self, candidate: Candidate, research: ResearchSnapshot
    ) -> None:
        def mapping(value: Any) -> dict[str, Any]:
            return value if isinstance(value, dict) else {}

        valuation = (
            self.session.get(ValuationRun, research.valuation_run_id)
            if (research.valuation_run_id)
            else None
        )
        inputs = mapping(valuation.inputs) if valuation is not None else {}
        assumptions = mapping(research.payload.get("assumptions"))
        raw_contract = mapping(assumptions.get("valuation_contract"))
        scenarios = [mapping(inputs.get("scenario")), mapping(raw_contract.get("scenario"))]
        if (
            any(s.get("parent_earnings_capitalization") for s in scenarios)
            or self.session.scalar(
                select(EvidenceItem.id).where(
                    EvidenceItem.candidate_id == candidate.id,
                    EvidenceItem.evidence_type == "sec_parent_common_earnings",
                )
            )
            is not None
        ):
            # The preceding earnings admission authenticates this independent family.
            return
        cash = (
            candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS
            or any(
                str(s.get("scenario_id", "")).startswith("reverse-expectations:")
                or any(
                    k in mapping(s.get("source_assumption_snapshot"))
                    for k in (
                        "economic_capex_source",
                        "economic_capex_coverage",
                        "economic_capex_metric",
                    )
                )
                for s in scenarios
            )
            or inputs.get("dcf_calculation_lineage") is not None
            or self.session.scalar(
                select(EvidenceItem.id).where(
                    EvidenceItem.candidate_id == candidate.id,
                    EvidenceItem.evidence_type == "sec_xbrl_cash_flow_bridge",
                )
            )
            is not None
        )
        if not cash:
            return
        if valuation is None or valuation.candidate_id != candidate.id or not valuation.valid:
            raise ResearchReadinessError("economic_capex_new_approval_requires_published_model")
        contract = TargetPriceContract.model_validate(raw_contract)
        published = TargetPriceContract.model_validate(
            {
                name: inputs.get(name)
                for name in (
                    "scenario",
                    "base_equity_value",
                    "downside_equity_value",
                    "dcf_calculation_lineage",
                )
            }
        )
        if contract != published:
            raise ValueError("cash approval differs from published contract")
        identity = mapping(research.payload.get("input_lineage")).get("fundamental_snapshot_id")
        fundamentals = self.session.get(FundamentalSnapshot, UUID(identity)) if identity else None
        if fundamentals is None or fundamentals.security_id != candidate.security_id:
            raise ResearchReadinessError(
                "economic_capex_new_approval_requires_current_fundamentals"
            )
        authenticate_cash_capex_contract(
            contract,
            fundamentals,
            session=self.session,
            object_store=self.object_store,
            required=True,
            decision_as_of=utc_now(),
        )

    def decide(
        self, candidate_id: UUID, request: ResearchDecisionRequest, *, policy: bool = False
    ) -> tuple[ResearchApproval, ApprovedTradeIntentRecord]:
        candidate = self.session.get(Candidate, candidate_id)
        if candidate is None:
            raise LookupError(str(candidate_id))
        security = self._security(candidate)
        locked = {item.id: item for item in lock_security_candidates(self.session, security.id)}
        candidate = locked.get(candidate_id)
        if candidate is None:
            raise LookupError(str(candidate_id))
        if request.typed_ticker.upper() != security.ticker.upper():
            raise ResearchReadinessError("typed ticker confirmation does not match")
        candidate_expired = bool(
            policy
            and candidate.expires_at is not None
            and aware_datetime(candidate.expires_at) <= utc_now()
        )
        if "candidate_expired" in approval_eligibility_failures(
            candidate_expired=candidate_expired
        ):
            raise ResearchReadinessError("autonomous policy cannot approve an expired candidate")
        if policy:
            active_authority = self.session.scalar(
                select(ApprovedTradeIntentRecord)
                .join(
                    ResearchApproval,
                    ResearchApproval.id == ApprovedTradeIntentRecord.approval_id,
                )
                .where(
                    ApprovedTradeIntentRecord.security_id == security.id,
                    ResearchApproval.reviewer == request.reviewer,
                    ResearchApproval.candidate_id != candidate.id,
                    ApprovedTradeIntentRecord.expires_at > utc_now(),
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
                .order_by(
                    ApprovedTradeIntentRecord.created_at,
                    ApprovedTradeIntentRecord.id,
                )
                .limit(1)
            )
            if "active_same_security_pending_entry_authority" in approval_eligibility_failures(
                active_pending_authority=active_authority is not None
            ):
                raise ResearchReadinessError(
                    "autonomous policy security already has active pending entry authority"
                )
        risk = self.session.scalar(
            select(RiskProposal)
            .where(RiskProposal.candidate_id == candidate.id)
            .order_by(RiskProposal.as_of.desc())
        )
        if risk is None:
            raise ResearchReadinessError("risk proposal is required before approval")
        research = self.session.get(ResearchSnapshot, risk.research_snapshot_id)
        assert research is not None
        review = ReviewService(self.session)
        research_case = review.materialize_case(candidate, research)
        case_failures = review.case_completeness_failures(research_case, research)
        case_snapshot = self._case_snapshot(research_case)
        latest_research_id = self.session.scalar(
            select(ResearchSnapshot.id)
            .where(ResearchSnapshot.candidate_id == candidate.id)
            .order_by(ResearchSnapshot.version.desc())
        )
        latest_portfolio = self.session.scalar(
            select(PortfolioSnapshot).order_by(PortfolioSnapshot.as_of.desc())
        )
        input_lineage = research.payload.get("input_lineage", {})
        if not isinstance(input_lineage, dict):
            input_lineage = {}
        latest_fundamental_id = self.session.scalar(
            select(FundamentalSnapshot.id)
            .where(FundamentalSnapshot.security_id == security.id)
            .order_by(FundamentalSnapshot.as_of.desc())
        )
        latest_capital_id = self.session.scalar(
            select(CapitalStructureSnapshot.id)
            .where(CapitalStructureSnapshot.security_id == security.id)
            .order_by(CapitalStructureSnapshot.as_of.desc())
        )
        risk_portfolio = self.session.get(PortfolioSnapshot, risk.portfolio_snapshot_id)
        failures = approval_eligibility_failures(
            base_failures=list(risk.readiness_failures),
            case_failures=case_failures,
            latest_research=latest_research_id == risk.research_snapshot_id,
            latest_fundamental=(
                latest_fundamental_id is None
                or input_lineage.get("fundamental_snapshot_id") == str(latest_fundamental_id)
            ),
            latest_capital_structure=(
                latest_capital_id is None
                or input_lineage.get("capital_structure_snapshot_id") == str(latest_capital_id)
            ),
            latest_portfolio=(
                latest_portfolio is not None
                and risk_portfolio is not None
                and latest_portfolio.source_metadata.get("state_hash")
                == risk_portfolio.source_metadata.get("state_hash")
            ),
            risk_expired=aware_datetime(risk.expires_at) <= utc_now(),
            market_data_current=market_data_is_current(security.market_data_as_of),
        )
        raw_decision_sensitivity = risk.constraints.get("decision_sensitivity", {})
        decision_sensitivity = (
            raw_decision_sensitivity if isinstance(raw_decision_sensitivity, dict) else {}
        )
        if policy:
            disallowed = policy_disallowed_failures(failures, decision_sensitivity)
            if disallowed:
                raise ResearchReadinessError(
                    f"autonomous policy cannot waive hard gates: {disallowed}"
                )
        decision_lineage_failures = {
            "risk_not_based_on_latest_research_snapshot",
            "research_not_based_on_latest_fundamental_snapshot",
            "research_not_based_on_latest_capital_structure_snapshot",
        }
        financial_hard_failures = financial_contract_failures(
            failures,
            policy=policy,
            decision_sensitivity=decision_sensitivity,
            lineage_failures=decision_lineage_failures,
        )
        if financial_hard_failures:
            raise ResearchReadinessError(
                f"financial contract failures cannot be waived: {financial_hard_failures}"
            )
        missing_waivers = [failure for failure in failures if not request.waived_gates.get(failure)]
        if missing_waivers:
            raise ResearchReadinessError(
                f"each failed gate requires an override rationale: {missing_waivers}"
            )
        mode = (
            ApprovalMode.POLICY
            if policy
            else (ApprovalMode.OVERRIDE if failures else ApprovalMode.NORMAL)
        )
        input_payload = {
            "candidate_id": str(candidate.id),
            "research_snapshot_id": str(research.id),
            "research_hash": research.evidence_hash,
            "risk_proposal_id": str(risk.id),
            "risk": risk.constraints,
            "failures": failures,
            "case": case_snapshot,
        }
        input_hash = _hash_payload(input_payload)
        existing_approval = self.session.scalar(
            select(ResearchApproval)
            .where(
                ResearchApproval.candidate_id == candidate.id,
                ResearchApproval.reviewer == request.reviewer,
                ResearchApproval.input_hash == input_hash,
                ResearchApproval.decision == DecisionType.APPROVE,
            )
            .order_by(ResearchApproval.created_at.desc())
        )
        if existing_approval is not None:
            existing_intent = self.session.scalar(
                select(ApprovedTradeIntentRecord).where(
                    ApprovedTradeIntentRecord.approval_id == existing_approval.id
                )
            )
            invalidated = (
                existing_intent is not None
                and self.session.scalar(
                    select(TradeIntentInvalidation.id).where(
                        TradeIntentInvalidation.trade_intent_id == existing_intent.id
                    )
                )
                is not None
            )
            if (
                existing_intent is not None
                and not invalidated
                and aware_datetime(existing_intent.expires_at) > utc_now()
            ):
                try:
                    authenticate_approval_source_observations(existing_approval, existing_intent)
                except ValueError as error:
                    raise ResearchReadinessError(
                        "approval_source_observation_unreconciled"
                    ) from error
                ReviewService(self.session).transition_candidate(
                    candidate,
                    CandidateStatus.APPROVED_TRADE_INTENT,
                    reason="active_trade_intent_reused",
                    actor=request.reviewer,
                    workflow_name="research_decision",
                    workflow_run_id=str(existing_approval.id),
                    effective_at=existing_approval.created_at,
                )
                self.session.commit()
                return existing_approval, existing_intent
        if candidate.detector_type in EVENT_DETECTOR_TYPES:
            # The event entry path is retired; its stored candidates are never approved again.
            raise ResearchReadinessError("event_detector_entry_path_retired")
        try:
            self._authenticate_new_earnings_approval(candidate, research)
        except ValueError as error:
            raise ResearchReadinessError(
                "parent_earnings_new_approval_source_unreconciled"
            ) from error
        try:
            self._authenticate_new_cash_approval(candidate, research)
        except ValueError as error:
            raise ResearchReadinessError(
                "economic_capex_new_approval_source_unreconciled"
            ) from error
        try:
            source_observation_proofs = approval_source_observations(
                self.session,
                candidate=candidate,
                research=research,
                risk_id=risk.id,
                input_hash=input_hash,
                checked_at=utc_now(),
            )
        except StaleFilingCoverageError as error:
            # Discovery admits session-scoped coverage; the candidate stays ready and is retried
            # after the hourly renewal of admitted issuers restores two-hour coverage.
            raise ResearchReadinessError("approval_filing_coverage_renewal_pending") from error
        except (TypeError, ValueError) as error:
            raise ResearchReadinessError("approval_source_observation_unreconciled") from error
        approval = ResearchApproval(
            source_observation_proofs=source_observation_proofs,
            candidate_id=candidate.id,
            research_snapshot_id=research.id,
            risk_proposal_id=risk.id,
            decision=DecisionType.APPROVE,
            rationale=request.rationale,
            reviewer=request.reviewer,
            approval_mode=mode,
            typed_ticker=request.typed_ticker.upper(),
            waived_gates=[
                {"gate": gate, "rationale": request.waived_gates[gate]} for gate in failures
            ],
            input_hash=input_hash,
        )
        self.session.add(approval)
        self.session.flush()
        invalidate_trade_intents(
            self.session,
            security_id=security.id,
            reason="superseded_by_new_approval",
            observed_hash=approval.input_hash,
            unfilled_only=True,
            details={
                "new_approval_id": str(approval.id),
                "new_risk_proposal_id": str(risk.id),
            },
        )
        approval_lineage = {
            "schema_version": "approval-lineage.v1",
            "status": "frozen",
            "frozen_at_approval": True,
            "candidate_id": str(candidate.id),
            "security_id": str(security.id),
            "research_snapshot_id": str(research.id),
            "research_snapshot_version": research.version,
            "research_as_of": aware_datetime(research.as_of).isoformat(),
            "research_evidence_hash": research.evidence_hash,
            "valuation_run_id": (
                str(research.valuation_run_id) if research.valuation_run_id else None
            ),
            "valuation_role": research.payload.get("valuation_role"),
            "risk_proposal_id": str(risk.id),
            "risk_portfolio_snapshot_id": str(risk.portfolio_snapshot_id),
            "approval_id": str(approval.id),
            "approval_input_hash": approval.input_hash,
            "case_id": str(research_case.id),
            "case_status": research_case.status.value,
            "case_hash": _hash_payload(case_snapshot),
        }
        if source_observation_proofs is not None:
            approval_lineage["source_observation_proof_hash"] = source_observation_proofs[
                "receipt_hash"
            ]
        intent = ApprovedTradeIntentRecord(
            approval_id=approval.id,
            security_id=security.id,
            side="buy",
            maximum_notional=risk.proposed_max_notional,
            entry_ceiling=risk.entry_ceiling,
            expires_at=risk.expires_at,
            price_timestamp=risk.as_of,
            risk_constraints=risk.constraints
            | {
                "approval_mode": mode.value,
                "waived_gates": failures,
                "strategy": trade_strategy(research, risk),
                "approval_lineage": approval_lineage,
            },
            executable=False,
        )
        self.session.add(intent)
        ReviewService(self.session).transition_candidate(
            candidate,
            CandidateStatus.APPROVED_TRADE_INTENT,
            reason="trade_intent_approved",
            actor=request.reviewer,
            workflow_name="research_decision",
            workflow_run_id=str(approval.id),
            effective_at=approval.created_at,
        )
        self.session.commit()
        self.session.refresh(approval)
        self.session.refresh(intent)
        return approval, intent

    def _security(self, candidate: Candidate) -> Security:
        security_id = candidate.security_id
        if security_id is None and candidate.market_event is not None:
            security_id = candidate.market_event.security_id
        security = self.session.get(Security, security_id) if security_id else None
        if security is None:
            raise ResearchReadinessError("candidate has no resolved security")
        return security

    @staticmethod
    def _case_snapshot(research_case: ResearchCase) -> dict[str, object]:
        return {
            "id": str(research_case.id),
            "status": research_case.status.value,
            "variant_wedge": research_case.variant_wedge,
            "facts": list(research_case.facts),
            "inferences": list(research_case.inferences),
            "thesis_pillars": list(research_case.thesis_pillars),
            "valuation_tasks": list(research_case.valuation_tasks),
            "evidence_gaps": list(research_case.evidence_gaps),
            "thresholds": list(research_case.thresholds),
            "catalysts": list(research_case.catalysts),
            "downside_checklist": list(research_case.downside_checklist),
            "red_team_questions": list(research_case.red_team_questions),
        }
