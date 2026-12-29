from __future__ import annotations

from sqlalchemy import select

from quant_research.db.models import Document
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.evaluation import (
    audit_candidate_evidence,
    consolidate_execution_blockers,
)
from quant_research.services.pipeline import ResearchPipeline
from quant_research.storage import MemoryObjectStore
from tests.event_candidate_support import event_candidate
from tests.test_pipeline import raw_document


async def test_audit_advances_coherent_early_idea_without_full_model(session) -> None:
    candidate = await event_candidate(
        session,
        MemoryObjectStore(),
        raw_document(
            "audit-early-stage",
            text_override=(
                "Test Systems (NASDAQ: TEST) lowered revenue guidance by 12 percent. "
                "Management expects annual revenue of $900 million and free cash flow "
                "of $120 million."
            ),
        ),
    )
    assert candidate is not None
    candidate.research_priority = {}
    # The retired event detectors stored this gap on every candidate they created.
    candidate.missing_evidence = [
        *candidate.missing_evidence,
        "Mechanistic downside and explicit thesis kill criteria",
    ]
    audit = audit_candidate_evidence(session, candidate)
    assert audit["audit"]["research_action"] == "advance_to_diligence"
    assert audit["audit"]["judgment_readiness"] == "diligence_required"
    assert (
        "missing_valuation_or_market_implied_expectations"
        in audit["audit"]["core_execution_blockers"]
    )
    assert "missing_bounded_downside_and_falsifiers" in audit["audit"]["core_execution_blockers"]
    assert "missing_versioned_research_snapshot" in audit["audit"]["core_execution_blockers"]
    assert "missing_portfolio_relative_risk_proposal" in audit["audit"]["core_execution_blockers"]
    claims = audit["evidence"]["claim_audits"]
    assert claims and all("attribution_issue" in claim for claim in claims)


def test_execution_blockers_collapse_research_and_risk_stage_duplicates() -> None:
    assert consolidate_execution_blockers(
        [
            "unresolved_core_evidence:cash bridge",
            "research_readiness:unresolved_core_evidence:cash bridge",
            "risk_readiness:unresolved_core_evidence:cash bridge",
            "risk_readiness:missing_two_executable_falsifiers",
        ]
    ) == [
        "unresolved_core_evidence:cash bridge",
        "missing_two_executable_falsifiers",
    ]


async def test_audit_blocks_ambiguous_table_claims_from_reliance(
    session, persisted_completed_price_bar
) -> None:
    dense_values = " | ".join(str(value) for value in range(2020, 2040))
    candidate = await event_candidate(
        session,
        MemoryObjectStore(),
        raw_document(
            "audit-ambiguous-table",
            text_override=(
                "Test Systems (NASDAQ: TEST) reported earnings.\n"
                f"Revenue | {dense_values} | $900 million"
            ),
        ),
    )
    assert candidate is not None
    audit = audit_candidate_evidence(session, candidate)
    assert audit["audit"]["research_action"] == "automatic_reextract_required"
    assert audit["audit"]["calibration"] == "too_lenient_invalid_inputs"
    assert audit["evidence"]["claims_requiring_recheck"] >= 1


async def test_audit_rejects_security_that_disagrees_with_sec_archive_cik(session) -> None:
    pipeline = ResearchPipeline(session, MemoryObjectStore(), DeterministicModelProvider())
    candidate = await event_candidate(
        session, MemoryObjectStore(), raw_document("wrong-source-cik")
    )
    assert candidate is not None
    document = session.scalar(select(Document))
    assert document is not None
    document.canonical_url = (
        "https://www.sec.gov/Archives/edgar/data/1823466/000119312526342638/filing.htm"
    )
    session.commit()

    audit = audit_candidate_evidence(session, candidate)

    assert audit["audit"]["research_action"] == "reject_entity_mismatch"
    assert "source_cik_does_not_match_security" in audit["audit"]["core_execution_blockers"]
    assert audit["evidence"]["source_cik_matches_security"] is False
    assert pipeline.publish_daily_queue() == []
