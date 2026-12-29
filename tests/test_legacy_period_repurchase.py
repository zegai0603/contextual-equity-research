"""Legacy candidate gaps must close only through authenticated, intact period evidence."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import EvidenceItem, MarketEvent, Security
from quant_research.domain.enums import SourceType
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.evaluation import resolved_core_evidence_gaps
from quant_research.services.event_underwriting import _model_run_terms, _require_term_evidence
from quant_research.services.pipeline_documents import DocumentIngestor
from quant_research.services.research_errors import ResearchReadinessError
from tests.event_candidate_support import event_candidate
from tests.test_completed_period_repurchase import _source
from tests.test_event_underwriting import _fundamentals, _raw_document
from tests.trade_ready_support import _fixture_store, _workflow


async def _legacy_period_candidate(session: Session):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security)
    public_at = datetime.now(UTC)
    accession = "0000123456-26-000003"
    original = _raw_document(
        f"{accession}-index.htm",
        "Test Systems (NASDAQ: TEST) completed a share repurchase. "
        "Details are furnished in Exhibit 99.1.",
    ).model_copy(
        update={
            "source_name": "sec_edgar",
            "source_type": SourceType.SEC,
            "canonical_url": (
                "https://www.sec.gov/Archives/edgar/data/123456/000012345626000003/event.htm"
            ),
            "published_at": public_at,
            "effective_at": public_at,
            "provider_metadata": {"form": "8-K", "authenticated_origin": "https://www.sec.gov"},
        }
    )
    source = _source("XRAY")
    text = source["text"].replace(source["issuer"], security.name)
    complete = original.model_copy(
        update={
            "provider_id": f"{accession}:complete-submission",
            "canonical_url": f"https://www.sec.gov/Archives/edgar/data/123456/{accession}.txt",
            "raw_bytes": original.raw_bytes + b"\n" + text.encode(),
            "provider_metadata": {
                "form": "8-K",
                "accession": accession,
                "issuer_cik": "0000123456",
                "filer_ciks": ["0000123456"],
                "complete_submission": True,
                "acceptance_source": "submission_header",
                "authenticated_origin": "https://www.sec.gov",
                "header_accepted_at": public_at.isoformat(),
                "public_available_at": public_at.isoformat(),
            },
        }
    )
    store = _fixture_store(session)
    retained = DocumentIngestor(session, store).ingest(complete)
    candidate = await event_candidate(session, store, original)
    assert candidate is not None and retained is not None
    return security, candidate, retained.record


async def test_legacy_effective_date_gap_closes_for_captured_completed_period(session: Session):
    security, candidate, _ = await _legacy_period_candidate(session)
    timing_gap = "Event underwriting source term: effective_date"
    assert timing_gap in candidate.research_priority["missing_core_evidence"]
    event = session.get(MarketEvent, candidate.market_event_id)
    original_id = event.model_run_id
    terms, successor, _ = _model_run_terms(session, candidate)
    assert successor.id != original_id
    assert terms["effective_date"] is None
    assert terms["repurchase_period_end"] == "2026-06-30"
    evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    # The bounded period resolves the old timing requirement, without inventing
    # an effective date or changing the original candidate/model response.
    assert timing_gap in resolved_core_evidence_gaps(evidence)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    snapshot = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert snapshot.valuation_run_id is not None
    assert not any(timing_gap in failure for failure in snapshot.readiness_failures)
    assert event.model_run_id == original_id


@pytest.mark.parametrize(
    "damage", ["missing_evidence", "missing_span", "tampered_span", "inactive"]
)
async def test_legacy_period_provenance_damage_never_reaches_valuation(
    session: Session, damage: str
):
    _, candidate, document = await _legacy_period_candidate(session)
    terms, successor, _ = _model_run_terms(session, candidate)
    evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    period = next(
        item
        for item in evidence
        if item.provenance.get("underwriting_term") == "repurchase_period_end"
    )
    required = ("repurchase_cash", "repurchased_shares", "repurchase_period_end")
    assert _require_term_evidence(session, evidence, terms, required, model_run=successor) == [
        str(document.id)
    ]
    if damage == "missing_evidence":
        evidence.remove(period)
    elif damage == "missing_span":
        terms["repurchase_period_end_evidence"] = None
    elif damage == "tampered_span":
        span = terms["repurchase_period_end_evidence"]
        document.normalized_text = (
            document.normalized_text[: span["start"]]
            + "X"
            + document.normalized_text[span["start"] + 1 :]
        )
    else:
        period.status = "inactive"
    with pytest.raises(
        ResearchReadinessError, match="(?:primary_provenance|repurchase_period_end)"
    ):
        _require_term_evidence(session, evidence, terms, required, model_run=successor)
