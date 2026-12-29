from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select

from quant_research.db.models import CandidatePublication, Document
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.audit_trail import AuditTrailService
from quant_research.services.pipeline import ResearchPipeline
from quant_research.storage import MemoryObjectStore
from tests.event_candidate_support import event_candidate
from tests.test_pipeline import raw_document


async def test_daily_publication_is_hash_verified_source_linked_and_idempotent(
    session, persisted_completed_price_bar
) -> None:
    pipeline = ResearchPipeline(session, MemoryObjectStore(), DeterministicModelProvider())
    candidate = await event_candidate(
        session,
        MemoryObjectStore(),
        raw_document("audit-publication"),
    )
    assert candidate is not None

    pipeline.publish_daily_queue()
    pipeline.publish_daily_queue()

    assert session.scalar(select(func.count()).select_from(CandidatePublication)) == 1
    bundle = AuditTrailService(session).bundle(candidate.id)
    publication = bundle["publication"]
    payload = publication["payload"]
    document = session.scalar(select(Document).where(Document.provider_id == "audit-publication"))
    assert document is not None
    assert publication["hash_verified"] is True
    assert payload["candidate"]["score"]["final"] == candidate.final_score
    assert payload["feature_snapshot"]["calculation_version"]
    assert payload["claims"]
    assert payload["automated_evaluation"]["audit"]["research_action"]
    assert payload["sources"][0]["content_sha256"] == document.sha256
    assert payload["sources"][0]["object_key"] == document.object_key


async def test_material_change_creates_new_publication_without_rewriting_prior(
    session, persisted_completed_price_bar
) -> None:
    pipeline = ResearchPipeline(session, MemoryObjectStore(), DeterministicModelProvider())
    candidate = await event_candidate(
        session,
        MemoryObjectStore(),
        raw_document("audit-version"),
    )
    assert candidate is not None
    pipeline.publish_daily_queue()
    audit = AuditTrailService(session)
    first = audit.bundle(candidate.id)["publication"]

    candidate.research_priority = {
        **candidate.research_priority,
        "variant_wedge": "A reviewer-corrected conclusion supported by the same source set.",
    }
    session.flush()
    second = audit.publish(candidate)
    session.commit()

    assert second.version == 2
    assert audit.bundle(candidate.id)["publication"]["version"] == 2
    prior = audit.bundle(candidate.id, publication_id=UUID(first["id"]))["publication"]
    assert prior["version"] == 1
    assert prior["payload_sha256"] == first["payload_sha256"]
    assert prior["hash_verified"] is True
