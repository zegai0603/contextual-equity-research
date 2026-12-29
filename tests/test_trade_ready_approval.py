from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    ResearchCase,
    RiskProposal,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import (
    DecisionType,
    DetectorMaturity,
)
from quant_research.domain.research_schemas import (
    PortfolioSnapshotInput,
    ResearchDecisionRequest,
)
from quant_research.processing.valuation import (
    reward_risk_entry_ceiling,
)
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_policy import (
    decision_sensitivity_contract,
    policy_waiver_rationale,
)
from quant_research.services.review import ReviewService
from tests.trade_ready_support import (
    _capital_structure,
    _finding,
    _security,
    _valuation_assumptions,
    _workflow,
)


def test_normal_trade_ready_approval_and_non_execution(session: Session) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    typed_only_assumptions = _valuation_assumptions(security)
    typed_only_assumptions.pop("base_value_per_share")
    typed_only_assumptions.pop("downside_value_per_share")
    research = workflow.create_research_snapshot(candidate.id, typed_only_assumptions)
    assert research.readiness_failures == []
    assert research.payload["capital_structure_snapshot"]["share_count_definition"] == (
        "current_outstanding"
    )
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100000"),
            cash=Decimal("100000"),
        )
    )
    risk = workflow.create_risk_proposal(candidate.id)
    assert risk.readiness_failures == []
    expected_ceiling = reward_risk_entry_ceiling(Decimal("14"), Decimal("7"))
    assert abs(risk.entry_ceiling - expected_ceiling) < Decimal("0.00000001")
    assert risk.proposed_max_notional == Decimal("4000")
    assert risk.constraints["loss_budget_reference"] == "entry_ceiling"
    assert Decimal(risk.constraints["sizing_downside_fraction"]) == Decimal("0.25")
    assert risk.proposed_max_notional * Decimal("0.25") == Decimal("1000")
    approval, intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The version-locked packet supports the bounded risk.",
            typed_ticker="TEST",
        ),
    )
    assert approval.approval_mode.value == "normal"
    assert intent is not None and intent.executable is False
    strategy = intent.risk_constraints["strategy"]
    assert strategy["entry"]["order_type"] == "limit"
    assert strategy["entry"]["limit_price"] == str(risk.entry_ceiling)
    assert strategy["exit"]["base_value_review_price"] == "14"
    assert strategy["exit"]["downside_review_price"] == "7"
    assert strategy["exit"]["automation"] == "broker_resident_target_with_policy_fallbacks"
    assert strategy["exit"]["profit_action"] == "resting_gtc_limit_sell_at_base_value"
    assert [item["id"] for item in strategy["exit"]["falsifiers"]] == [
        "downside_price_break",
        "fundamental_revision_review",
    ]
    assert research.payload["narrative_falsifiers"] == [
        "Owner cash flow falls below 80.",
        "Refinancing requires equity issuance.",
    ]


def test_one_core_fact_cannot_be_reused_as_support_for_every_case_pillar(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    finding = _finding(security, DetectorMaturity.MATURE)
    evidence = finding.evidence[0].model_copy(
        update={"provenance": {"supports_case_pillars": ["variant_wedge"]}}
    )
    candidate = workflow.record_finding(finding.model_copy(update={"evidence": (evidence,)}))
    research = workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))

    case = ReviewService(session).materialize_case(candidate, research)

    assert case.thesis_pillars[0]["source_evidence_ids"]
    assert not case.thesis_pillars[1]["source_evidence_ids"]
    assert "missing_source_backed_case_pillars" in ReviewService.case_completeness_failures(
        case, research
    )


def test_valuation_without_reproducible_bases_cannot_pass_normal_approval(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))

    research = workflow.create_research_snapshot(
        candidate.id,
        {
            "base_value_per_share": "14",
            "downside_value_per_share": "7",
            "catalyst_or_evidence_window": "Next 10-Q",
        },
    )

    assert "missing_typed_valuation_contract" in research.readiness_failures

    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    risk = workflow.create_risk_proposal(candidate.id)
    attempted_waivers = {
        failure: "Attempted manual override" for failure in risk.readiness_failures
    }
    with pytest.raises(ResearchReadinessError, match="cannot be waived"):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="Attempting to waive an unreconciled valuation is prohibited.",
                typed_ticker="TEST",
                waived_gates=attempted_waivers,
            ),
        )


def test_immutable_research_blocker_does_not_churn_risk_proposals(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    research = workflow.create_research_snapshot(
        candidate.id,
        {
            "base_value_per_share": "14",
            "downside_value_per_share": "7",
            "catalyst_or_evidence_window": "Next 10-Q",
        },
    )
    first_portfolio = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    first = workflow.create_risk_proposal(
        candidate.id,
        research_snapshot_id=research.id,
        portfolio_snapshot_id=first_portfolio.id,
    )
    second_portfolio = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_portfolio.as_of + timedelta(minutes=10),
            nav=Decimal("98000"),
            cash=Decimal("98000"),
        )
    )
    second = workflow.create_risk_proposal(
        candidate.id,
        research_snapshot_id=research.id,
        portfolio_snapshot_id=second_portfolio.id,
    )

    assert second.id == first.id
    assert "missing_typed_valuation_contract" in first.constraints["unwaivable_research_blockers"]
    assert (
        session.scalar(
            select(func.count())
            .select_from(RiskProposal)
            .where(RiskProposal.candidate_id == candidate.id)
        )
        == 1
    )


def test_mark_to_market_drift_reuses_unchanged_execution_authority(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    first_portfolio = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper"},
        )
    )
    first_risk = workflow.create_risk_proposal(candidate.id)
    first_approval, first_intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The frozen packet supports the unchanged share authority.",
            typed_ticker="TEST",
        ),
    )
    assert first_intent is not None

    refreshed = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_portfolio.as_of + timedelta(minutes=6),
            nav=Decimal("99999.99"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper"},
        )
    )
    second_risk = workflow.create_risk_proposal(
        candidate.id,
        portfolio_snapshot_id=refreshed.id,
    )
    second_approval, second_intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The frozen packet supports the unchanged share authority.",
            typed_ticker="TEST",
        ),
    )

    assert (
        refreshed.source_metadata["risk_state_hash"]
        != first_portfolio.source_metadata["risk_state_hash"]
    )
    assert refreshed.source_metadata["state_hash"] == first_portfolio.source_metadata["state_hash"]
    assert second_risk.id == first_risk.id
    assert second_approval.id == first_approval.id
    assert second_intent is not None and second_intent.id == first_intent.id
    assert (
        session.scalar(
            select(func.count())
            .select_from(RiskProposal)
            .where(RiskProposal.candidate_id == candidate.id)
        )
        == 1
    )
    assert (
        session.scalar(
            select(TradeIntentInvalidation).where(
                TradeIntentInvalidation.trade_intent_id == first_intent.id
            )
        )
        is None
    )


def test_mark_to_market_drift_crossing_share_boundary_creates_new_risk_authority(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    first_portfolio = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC),
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper"},
        )
    )
    first_risk = workflow.create_risk_proposal(candidate.id)
    _, intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The first share boundary is safe.",
            typed_ticker="TEST",
        ),
    )
    assert intent is not None

    refreshed = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_portfolio.as_of + timedelta(minutes=6),
            nav=Decimal("90000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper"},
        )
    )
    second_risk = workflow.create_risk_proposal(
        candidate.id,
        portfolio_snapshot_id=refreshed.id,
    )

    assert refreshed.source_metadata["state_hash"] == first_portfolio.source_metadata["state_hash"]
    assert second_risk.id != first_risk.id
    invalidation = session.scalar(
        select(TradeIntentInvalidation).where(
            TradeIntentInvalidation.trade_intent_id == intent.id,
            TradeIntentInvalidation.reason == "risk_proposal_changed",
        )
    )
    assert invalidation is not None


def test_scenario_inputs_cannot_change_without_a_version_increment(session: Session) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))

    with pytest.raises(ValueError, match="without incrementing the scenario version"):
        workflow.create_research_snapshot(
            candidate.id,
            _valuation_assumptions(
                security,
                base_value_per_share=Decimal("13"),
                version=1,
            ),
        )

    changed_sensitivity = _valuation_assumptions(security)
    changed_sensitivity["sensitivities"] = {"discount_rate": "0.12"}
    with pytest.raises(ValueError, match="without incrementing the scenario version"):
        workflow.create_research_snapshot(candidate.id, changed_sensitivity)

    changed_identity = _valuation_assumptions(security, version=2)
    contract = changed_identity["valuation_contract"]
    assert isinstance(contract, dict)
    scenario = contract["scenario"]
    assert isinstance(scenario, dict)
    scenario["scenario_id"] = "fixture-bypass-attempt"
    with pytest.raises(ValueError, match="scenario ID changed"):
        workflow.create_research_snapshot(candidate.id, changed_identity)


def test_stale_price_is_an_unwaivable_financial_gate(session: Session) -> None:
    security = _security(session)
    security.market_data_as_of = datetime.now(UTC) - timedelta(days=8)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    research = workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    assert "stale_current_review_price" in research.readiness_failures


def test_typed_valuation_uses_fresh_security_price_not_stale_candidate_copy(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    candidate.current_review_price = Decimal("1")
    security.market_data_as_of = datetime.now(UTC)
    research = workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    assert research.readiness_failures == []
    assert Decimal(research.payload["capital_structure_snapshot"]["reference_price"]) == Decimal(
        "8.50"
    )


def test_material_dilution_gap_cannot_be_waived_for_execution(session: Session) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    finding = _finding(security, DetectorMaturity.MATURE).model_copy(
        update={
            "missing_core_evidence": (
                "Sourced projected dilution schedule for the selected SBC method",
            )
        }
    )
    candidate = workflow.record_finding(finding)
    workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    risk = workflow.create_risk_proposal(candidate.id)
    waivers = {failure: "Attempted waiver" for failure in risk.readiness_failures}
    with pytest.raises(ResearchReadinessError, match="cannot be waived"):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="Attempting to waive a material dilution gap.",
                typed_ticker="TEST",
                waived_gates=waivers,
            ),
        )


@pytest.mark.parametrize(
    "sensitivity,expected_failure",
    [
        *[
            (
                {
                    "gap": "Complete economic-capex bridge",
                    "status": "bounded",
                    "base_value_per_share": base,
                    "downside_value_per_share": downside,
                },
                "invalid_decision_sensitivity:Complete economic-capex bridge",
            )
            for base, downside in [("NaN", "7"), ("Infinity", "7"), ("14", "-Infinity")]
        ],
        (
            {
                "gap": "Complete economic-capex bridge",
                "status": "unknown",
                "base_value_per_share": "14",
                "downside_value_per_share": "7",
            },
            "invalid_decision_sensitivity:Complete economic-capex bridge",
        ),
        (
            {
                "gap": "Complete economic-capex bridge",
                "status": "bounded",
                "base_value_per_share": "10",
                "downside_value_per_share": "7",
            },
            "decision_sensitivity_crosses_entry_ceiling:Complete economic-capex bridge",
        ),
    ],
)
def test_invalid_or_entry_crossing_sensitivity_blocks_policy_approval(
    session: Session,
    sensitivity: dict[str, str],
    expected_failure: str,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    finding = _finding(security, DetectorMaturity.MATURE).model_copy(
        update={"missing_core_evidence": ("Complete economic-capex bridge",)}
    )
    candidate = workflow.record_finding(finding)
    assumptions = _valuation_assumptions(security)
    assumptions["decision_sensitivities"] = [sensitivity]
    research = workflow.create_research_snapshot(candidate.id, assumptions)
    assert expected_failure in research.readiness_failures
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    risk = workflow.create_risk_proposal(candidate.id)
    waivers = {failure: "Attempted policy waiver" for failure in risk.readiness_failures}
    with pytest.raises(ResearchReadinessError, match="cannot waive hard gates"):
        workflow.decide(
            candidate.id,
            ResearchDecisionRequest(
                decision=DecisionType.APPROVE,
                rationale="Attempted approval with an invalid decision sensitivity.",
                reviewer="autonomous-paper-policy.v1",
                typed_ticker="TEST",
                waived_gates=waivers,
            ),
            policy=True,
        )


@pytest.mark.parametrize("price", [None, "NaN", "Infinity", "-Infinity", "0", "-1"])
def test_invalid_price_cannot_clear_bounded_sensitivity(price: str | None) -> None:
    gap = "Complete economic-capex bridge"
    contract, failures = decision_sensitivity_contract(
        {
            "decision_sensitivities": [
                {
                    "gap": gap,
                    "status": "bounded",
                    "base_value_per_share": "14",
                    "downside_value_per_share": "7",
                }
            ]
        },
        unresolved_gaps=[gap],
        current_price=Decimal(price) if price is not None else None,
    )
    assert contract["covered_gaps"] == []
    assert failures == [f"decision_sensitivity_crosses_entry_ceiling:{gap}"]


def test_bounded_unknown_remains_visible_and_receives_policy_uncertainty_cap(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    finding = _finding(security, DetectorMaturity.MATURE).model_copy(
        update={"missing_core_evidence": ("Complete economic-capex bridge",)}
    )
    candidate = workflow.record_finding(finding)
    assumptions = _valuation_assumptions(security)
    assumptions["decision_sensitivities"] = [
        {
            "gap": "Complete economic-capex bridge",
            "status": "bounded",
            "base_value_per_share": "14",
            "downside_value_per_share": "7",
        }
    ]
    research = workflow.create_research_snapshot(candidate.id, assumptions)
    assert research.payload["decision_sensitivity"]["covered_gaps"] == [
        "Complete economic-capex bridge"
    ]
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    risk = workflow.create_risk_proposal(candidate.id)
    assert risk.constraints["policy_uncertainty_multiplier"] == "0.25"
    waivers = {
        failure: rationale
        for failure in risk.readiness_failures
        if (rationale := policy_waiver_rationale(failure, risk.constraints["decision_sensitivity"]))
        is not None
    }
    approval, intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The explicit bounded sensitivity preserves the entry test.",
            reviewer="autonomous-paper-policy.v1",
            typed_ticker="TEST",
            waived_gates=waivers,
        ),
        policy=True,
    )
    assert approval.approval_mode.value == "policy"
    assert intent is not None
    assert (
        "unresolved_core_evidence:Complete economic-capex bridge"
        in intent.risk_constraints["waived_gates"]
    )


def test_approval_lineage_freezes_case_research_valuation_and_risk(session: Session) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    research = workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    portfolio = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    risk = workflow.create_risk_proposal(candidate.id)
    approval, intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="Freeze the contemporaneous case and valuation lineage.",
            typed_ticker="TEST",
        ),
    )
    assert intent is not None
    lineage = dict(intent.risk_constraints["approval_lineage"])
    assert lineage == {
        "schema_version": "approval-lineage.v1",
        "status": "frozen",
        "frozen_at_approval": True,
        "candidate_id": str(candidate.id),
        "security_id": str(security.id),
        "research_snapshot_id": str(research.id),
        "research_snapshot_version": research.version,
        "research_as_of": research.as_of.replace(tzinfo=UTC).isoformat(),
        "research_evidence_hash": research.evidence_hash,
        "valuation_run_id": str(research.valuation_run_id),
        "valuation_role": "underwritten_target",
        "risk_proposal_id": str(risk.id),
        "risk_portfolio_snapshot_id": str(portfolio.id),
        "approval_id": str(approval.id),
        "approval_input_hash": approval.input_hash,
        "case_id": lineage["case_id"],
        "case_status": "untested",
        "case_hash": lineage["case_hash"],
        "source_observation_proof_hash": approval.source_observation_proofs["receipt_hash"],
    }
    research_case = session.get(ResearchCase, UUID(lineage["case_id"]))
    assert research_case is not None
    research_case.variant_wedge = "A later case view must not rewrite the entry lineage."
    session.commit()
    session.expire(intent)
    assert intent.risk_constraints["approval_lineage"] == lineage


def test_experimental_override_and_snapshot_invalidation(session: Session) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.EXPERIMENTAL))
    workflow.create_research_snapshot(
        candidate.id,
        _valuation_assumptions(security),
    )
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    risk = workflow.create_risk_proposal(candidate.id)
    assert risk.readiness_failures == ["experimental_detector_below_historical_gate"]
    approval, intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The primary evidence and downside case justify a small experimental size.",
            typed_ticker="TEST",
            waived_gates={
                "experimental_detector_below_historical_gate": (
                    "Detector is experimental, so the reduced risk cap is intentionally used."
                )
            },
        ),
    )
    assert approval.approval_mode.value == "override"
    assert intent is not None
    updated_research = workflow.create_research_snapshot(
        candidate.id,
        _valuation_assumptions(
            security,
            base_value_per_share=Decimal("13"),
            version=2,
            catalyst="Updated 10-Q date",
        ),
    )
    changes = updated_research.payload["valuation"]["inputs"]["assumption_difference_report"][
        "changes"
    ]
    changed_fields = {change["field"] for change in changes}
    assert "base_equity_value.value" in changed_fields
    assert "scenario.version" in changed_fields
    invalidation = session.scalar(
        select(TradeIntentInvalidation).where(TradeIntentInvalidation.trade_intent_id == intent.id)
    )
    assert invalidation is not None
    assert invalidation.reason == "research_snapshot_changed"
    stored = session.get(ApprovedTradeIntentRecord, intent.id)
    assert stored is not None and stored.executable is False


def test_new_approval_supersedes_prior_trade_intent(session: Session) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    workflow.create_research_snapshot(
        candidate.id,
        _valuation_assumptions(security),
    )
    first_portfolio = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    first_risk = workflow.create_risk_proposal(candidate.id)
    _, first_intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The first version-locked packet supports bounded paper risk.",
            typed_ticker="TEST",
        ),
    )
    assert first_intent is not None

    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_portfolio.as_of + timedelta(minutes=5),
            nav=Decimal("95000"),
            cash=Decimal("95000"),
        )
    )
    second_risk = workflow.create_risk_proposal(candidate.id)
    _, second_intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The refreshed portfolio packet still supports bounded paper risk.",
            typed_ticker="TEST",
        ),
    )

    assert second_intent is not None and second_intent.id != first_intent.id
    assert first_risk.id != second_risk.id
    invalidations = list(
        session.scalars(
            select(TradeIntentInvalidation).where(
                TradeIntentInvalidation.trade_intent_id == first_intent.id
            )
        )
    )
    assert {item.reason for item in invalidations} == {
        "portfolio_snapshot_changed",
        "risk_proposal_changed",
        "superseded_by_new_approval",
    }
    superseded = next(item for item in invalidations if item.reason == "superseded_by_new_approval")
    assert superseded.observed_hash
    assert superseded.details == {
        "new_approval_id": str(second_intent.approval_id),
        "new_risk_proposal_id": str(second_risk.id),
    }
    assert (
        session.scalar(
            select(TradeIntentInvalidation).where(
                TradeIntentInvalidation.trade_intent_id == second_intent.id
            )
        )
        is None
    )


def test_new_same_security_approval_supersedes_prior_unfilled_authority(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    portfolio = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )

    first_candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    workflow.create_research_snapshot(first_candidate.id, _valuation_assumptions(security))
    workflow.create_risk_proposal(first_candidate.id, portfolio_snapshot_id=portfolio.id)
    _, first_intent = workflow.decide(
        first_candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The first same-security packet supports bounded paper risk.",
            typed_ticker="TEST",
        ),
    )
    assert first_intent is not None

    second_candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    workflow.create_research_snapshot(second_candidate.id, _valuation_assumptions(security))
    workflow.create_risk_proposal(second_candidate.id, portfolio_snapshot_id=portfolio.id)
    _, second_intent = workflow.decide(
        second_candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The later same-security packet becomes the sole entry authority.",
            typed_ticker="TEST",
        ),
    )

    assert second_intent is not None
    superseded = session.scalar(
        select(TradeIntentInvalidation).where(
            TradeIntentInvalidation.trade_intent_id == first_intent.id,
            TradeIntentInvalidation.reason == "superseded_by_new_approval",
        )
    )
    assert superseded is not None
    assert superseded.details["new_approval_id"] == str(second_intent.approval_id)
    assert (
        session.scalar(
            select(TradeIntentInvalidation).where(
                TradeIntentInvalidation.trade_intent_id == second_intent.id
            )
        )
        is None
    )


def test_shared_production_risk_and_approval_contracts_fail_closed() -> None:
    from quant_research.services.portfolio_risk import evaluate_risk_proposal
    from quant_research.services.research_decisions import approval_eligibility_failures

    decision_at = datetime(2026, 1, 5, 22, tzinfo=UTC)
    evaluation = evaluate_risk_proposal(
        readiness_failures=[],
        now=decision_at,
        portfolio_as_of=decision_at,
        current_price=Decimal("101"),
        valuation_entry_ceiling=Decimal("100"),
        valuation_downside_value=Decimal("80"),
        has_held_position=False,
        nav=Decimal("100000"),
        cash=Decimal("0"),
        average_daily_dollar_volume=Decimal("10000000"),
        sector_exposure=Decimal("0"),
        experimental=False,
        decision_sensitivity={},
    )

    assert "current_price_above_two_to_one_entry_ceiling" in evaluation.failures
    assert "no_positive_position_capacity" in evaluation.failures
    assert evaluation.proposed_max_notional == 0
    assert approval_eligibility_failures(
        base_failures=evaluation.failures,
        candidate_expired=True,
        active_pending_authority=True,
        latest_research=False,
        latest_fundamental=False,
        latest_capital_structure=False,
        latest_portfolio=False,
        risk_expired=True,
        market_data_current=False,
    ) == [
        "active_same_security_pending_entry_authority",
        "candidate_expired",
        "current_price_above_two_to_one_entry_ceiling",
        "no_positive_position_capacity",
        "research_not_based_on_latest_capital_structure_snapshot",
        "research_not_based_on_latest_fundamental_snapshot",
        "risk_not_based_on_latest_portfolio_snapshot",
        "risk_not_based_on_latest_research_snapshot",
        "risk_proposal_expired",
        "stale_current_review_price",
    ]


def test_unresolved_fraction_changes_risk_identity_and_cannot_grant_capacity() -> None:
    from quant_research.services.research_policy import (
        portfolio_nav_complete,
        portfolio_risk_state_hash,
    )

    portfolio = PortfolioSnapshotInput(
        as_of=datetime(2026, 6, 9, 21, tzinfo=UTC),
        nav=Decimal(1000),
        cash=Decimal(1000),
    )
    unresolved = portfolio.model_copy(
        update={
            "source_metadata": {
                "monetary_nav_complete": False,
                "unresolved_stock_merger_claims": [{"action_id": "merger", "quantity": "1/2"}],
            }
        }
    )
    assert portfolio_nav_complete(portfolio.source_metadata)
    assert not portfolio_nav_complete(unresolved.source_metadata)
    assert portfolio_risk_state_hash(portfolio) != portfolio_risk_state_hash(unresolved)
