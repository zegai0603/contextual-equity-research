import pytest
from sqlalchemy.orm import Session

from quant_research.db.models import Security
from quant_research.services.evaluation import (
    audit_candidate_evidence,
    consolidate_execution_blockers,
    research_underwriting_resolution,
)
from tests.paper_execution_support import _daily_queue_candidate
from tests.trade_ready_support import _valuation_assumptions, _workflow

GAP = "Pro-forma acquisitions, commitments and other mandatory common-equity claims review"


@pytest.mark.parametrize(
    "category", ["source_evidence", "unsupported_processing", "financial_eligibility"]
)
def test_evidence_audit_shows_underwriting_cause_and_retains_raw_gates(
    session: Session, category: str
) -> None:
    candidate = _daily_queue_candidate(session)
    security = session.get(Security, candidate.security_id)
    assert security is not None
    candidate.research_priority = candidate.research_priority | {"missing_core_evidence": [GAP]}
    session.commit()
    reason = "The remaining acquisition payments need a source-backed common-equity reconciliation."
    assumptions = _valuation_assumptions(security) | {
        "valuation_role": "screen_diagnostic",
        "falsifiers": [],
        "underwriting_resolution": {
            "schema_version": "underwriting-resolution.v1",
            "status": "blocked",
            "blockers": [
                {"code": "claims_unresolved", "category": category, "reason": reason, "gap": GAP}
            ],
        },
    }
    workflow = _workflow(session)
    research = workflow.create_research_snapshot(candidate.id, assumptions)
    # Retry must reuse the immutable packet, including its explanation.
    assert workflow.create_research_snapshot(candidate.id, assumptions).id == research.id
    raw = list(research.readiness_failures)
    assert "missing_two_executable_falsifiers" in raw
    assert "screen_diagnostic_not_underwritten_target" in raw

    blockers = audit_candidate_evidence(session, candidate)["audit"]["core_execution_blockers"]

    assert f"{category}: {reason}" in blockers
    assert "missing_two_executable_falsifiers" not in blockers
    assert f"missing_bounded_decision_sensitivity:{GAP}" not in blockers
    assert research.readiness_failures == raw


def test_legacy_and_malformed_packets_do_not_hide_readiness_failures(session: Session) -> None:
    candidate = _daily_queue_candidate(session)
    security = session.get(Security, candidate.security_id)
    assert security is not None
    assumptions = _valuation_assumptions(security) | {
        "underwriting_resolution": {"status": "blocked", "blockers": [{"reason": "incomplete"}]},
    }
    research = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert research_underwriting_resolution(research) is None
    assert research_underwriting_resolution(None) is None
    failures = ["stale_current_review_price", "missing_two_executable_falsifiers"]
    assert consolidate_execution_blockers(failures) == failures


def test_root_reporting_keeps_independent_financial_failures() -> None:
    resolution = {
        "status": "blocked",
        "blockers": [
            {
                "code": "claims_unresolved",
                "category": "source_evidence",
                "reason": "Missing claims evidence.",
                "gap": GAP,
            }
        ],
    }
    displayed = consolidate_execution_blockers(
        [
            "missing_two_executable_falsifiers",
            "stale_current_review_price",
            "invalid_base_downside_ordering",
            "decision_sensitivity_crosses_entry_ceiling:other gap",
        ],
        underwriting_resolution=resolution,
    )
    assert displayed == [
        "source_evidence: Missing claims evidence.",
        "stale_current_review_price",
        "invalid_base_downside_ordering",
        "decision_sensitivity_crosses_entry_ceiling:other gap",
    ]


@pytest.mark.parametrize(
    "damage",
    [
        None,
        "missing",
        "foreign_candidate",
        "diagnostic",
        "invalid_valuation",
        "missing_contract",
        "changed_output",
        "missing_falsifiers",
        "duplicate_falsifiers",
        "missing_mechanism",
        "wrong_valuation_id",
        "malformed_inputs",
        "nontext_mechanism",
    ],
)
def test_completed_underwrite_supersedes_only_discovery_downside_gap(session: Session, damage):
    from copy import deepcopy
    from uuid import uuid4

    from quant_research.services.evaluation import (
        _underwritten_downside_present,
        audit_candidate_evidence,
    )

    candidate = _daily_queue_candidate(session)
    candidate.missing_evidence = ["Mechanistic downside and explicit thesis kill criteria"]
    session.commit()
    security = session.get(Security, candidate.security_id)
    research = _workflow(session).create_research_snapshot(
        candidate.id, _valuation_assumptions(security)
    )
    before = list(research.readiness_failures)
    blocks = audit_candidate_evidence(session, candidate)["audit"]["core_execution_blockers"]
    assert "missing_bounded_downside_and_falsifiers" not in blocks
    assert set(before) <= set(blocks)
    assert "missing_portfolio_relative_risk_proposal" in blocks
    session.expunge(research)
    payload = deepcopy(research.payload)
    if damage == "missing":
        assert not _underwritten_downside_present(candidate, None)
        return
    elif damage == "foreign_candidate":
        research.candidate_id = uuid4()
    elif damage == "diagnostic":
        payload["valuation_role"] = "screen_diagnostic"
    elif damage == "invalid_valuation":
        payload["valuation"]["valid"] = False
    elif damage == "missing_contract":
        payload["assumptions"].pop("valuation_contract")
    elif damage == "changed_output":
        payload["valuation"]["outputs"]["downside_value_per_share"] = "NaN"
    elif damage == "missing_falsifiers":
        payload["falsifiers"] = ["unstructured warning"]
    elif damage == "duplicate_falsifiers":
        payload["falsifiers"] = [payload["falsifiers"][0]] * 2
    elif damage == "missing_mechanism":
        payload["downside_mechanism"] = " "
    elif damage == "malformed_inputs":
        payload["valuation"]["inputs"] = []
    elif damage == "nontext_mechanism":
        payload["downside_mechanism"] = {"not": "a narrative"}
    elif damage == "wrong_valuation_id":
        payload["valuation_run_id"] = str(uuid4())
    research.payload = payload
    assert _underwritten_downside_present(candidate, research) is (damage is None)
    assert candidate.missing_evidence == ["Mechanistic downside and explicit thesis kill criteria"]
    assert research.readiness_failures == before
