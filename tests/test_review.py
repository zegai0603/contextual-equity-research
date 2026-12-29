import pytest

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    ImmutableRecordError,
    ResearchCase,
    ResearchCaseRevision,
)
from quant_research.domain.enums import CaseStatus, EvidenceTier
from quant_research.services.review import ReviewService
from quant_research.storage import MemoryObjectStore
from tests.event_candidate_support import event_candidate
from tests.test_pipeline import raw_document


async def test_case_creation_is_idempotent_and_does_not_create_trade_intent(session) -> None:
    candidate = await event_candidate(
        session,
        MemoryObjectStore(),
        raw_document("case", tier=EvidenceTier.PRIMARY),
    )
    assert candidate is not None

    first = ReviewService(session).ensure_case(candidate)
    second = ReviewService(session).ensure_case(candidate)
    session.commit()

    assert first.id == second.id
    assert session.query(ResearchCase).count() == 1
    assert session.query(ApprovedTradeIntentRecord).count() == 0


async def test_news_claims_are_not_presented_as_verified_case_facts(session) -> None:
    candidate = await event_candidate(
        session,
        MemoryObjectStore(),
        raw_document(
            "news-case",
            source_name="alpha_vantage_news",
            tier=EvidenceTier.REPUTABLE_NEWS,
        ),
    )
    assert candidate is not None

    case = ReviewService(session).ensure_case(candidate)

    assert case.facts == []


async def test_legacy_case_revisions_stay_immutable(session) -> None:
    candidate = await event_candidate(
        session,
        MemoryObjectStore(),
        raw_document("case-revision", tier=EvidenceTier.PRIMARY),
    )
    assert candidate is not None
    case = ReviewService(session).ensure_case(candidate)
    revision = ResearchCaseRevision(
        research_case_id=case.id,
        version=1,
        status=CaseStatus.EVIDENCE_GATHERING,
        snapshot={"variant_wedge": "A durable expectations gap."},
        reviewer="owner",
    )
    session.add(revision)
    session.commit()

    revision.reviewer = "tampered"
    with pytest.raises(ImmutableRecordError):
        session.commit()
