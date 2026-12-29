from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select

import quant_research.services.pipeline_documents as pipeline_documents_module
import quant_research.services.pipeline_events as pipeline_events_module
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    CandidatePublication,
    CandidateStatusTransition,
    Claim,
    DeadLetter,
    Document,
    EventCluster,
    MarketEvent,
    ModelRun,
    ResearchApproval,
    Security,
)
from quant_research.domain.enums import CandidateStatus, EvidenceTier, SourceType
from quant_research.domain.source_schemas import EntityMatch, RawDocument
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.daily_queue import DailyQueuePublisher
from quant_research.services.market_calendar import latest_completed_us_equity_session
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.pipeline_documents import DocumentIngestor
from quant_research.services.pipeline_universe import SecurityUniverse
from quant_research.storage import MemoryObjectStore
from tests.event_candidate_support import event_candidate


def raw_document(
    provider_id: str,
    source_name: str = "issuer_ir",
    tier: EvidenceTier = EvidenceTier.PRIMARY,
    suffix: str = "",
    text_override: str | None = None,
) -> RawDocument:
    now = datetime.now(UTC)
    text = text_override or (
        "Test Systems (NASDAQ: TEST) lowered revenue guidance by 12 percent. "
        "Management expects annual revenue of $900 million and free cash flow of $120 million. "
        "The company announced restructuring savings of $60 million. "
        f"{suffix}"
    )
    return RawDocument(
        provider_id=provider_id,
        source_name=source_name,
        source_type=SourceType.ISSUER_IR if tier == EvidenceTier.PRIMARY else SourceType.NEWS,
        evidence_tier=tier,
        canonical_url=f"https://example.com/{provider_id}",
        title="Test Systems resets guidance and restructures",
        raw_bytes=text.encode(),
        content_type="text/plain",
        published_at=now,
        first_seen_at=now,
        retrieved_at=now,
        effective_at=now,
    )


pytestmark = pytest.mark.usefixtures("persisted_completed_price_bar")


def test_security_universe_cache_is_reused_and_invalidated_by_persisted_change(
    session,
) -> None:
    universe = SecurityUniverse(session)

    first = universe.load()
    replay = universe.load()
    assert replay is first

    security = session.scalar(select(Security))
    assert security is not None
    security.name = "Renamed Test Systems"
    session.commit()
    refreshed = universe.load()

    assert refreshed is not first
    assert refreshed.content_hash != first.content_hash
    assert refreshed.inputs[0].name == "Renamed Test Systems"


async def test_pipeline_is_idempotent_and_source_linked(session) -> None:
    pipeline = ResearchPipeline(session, MemoryObjectStore(), DeterministicModelProvider())
    market_event = await pipeline.process_document(raw_document("first"))
    duplicate = await pipeline.process_document(raw_document("second"))
    assert market_event is not None
    assert duplicate is None
    assert session.scalar(select(func.count()).select_from(Document)) == 1
    assert session.scalar(select(func.count()).select_from(MarketEvent)) == 1
    assert session.scalar(select(func.count()).select_from(Claim)) > 0
    # The event detectors are retired: extraction writes the event but no candidate.
    assert session.scalar(select(func.count()).select_from(Candidate)) == 0
    model_run = session.scalar(select(ModelRun))
    assert model_run is not None
    assert market_event.model_run_id == model_run.id
    assert set(model_run.request_payload) == {
        "document_id",
        "document_sha256",
        "document_text_sha256",
        "universe_count",
        "universe_hash",
    }


@pytest.mark.parametrize(
    "change",
    [
        None,
        "failed_extraction",
        "body",
        "clock",
        "url",
        "retained_metadata",
        "retained_poll",
        "retained_poll_old_retry",
        "retained_poll_old_pending",
        "retained_poll_corrupt",
    ],
)
async def test_fundamental_retained_event_is_extracted_once_without_rewriting_source(
    session, change, monkeypatch
):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    accession = "0000123456-26-000099"
    raw = raw_document(f"{accession}:complete-submission", source_name="sec_edgar")
    url = f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/{accession}.txt"
    raw = raw.model_copy(
        update={
            "source_type": SourceType.SEC,
            "canonical_url": url,
            "raw_bytes": b"<SEC-DOCUMENT>\n<DOCUMENT><TYPE>8-K\n<TEXT>"
            + raw.raw_bytes
            + b"</TEXT></DOCUMENT>",
            "provider_metadata": {
                "form": "8-K",
                "complete_submission": True,
                "accession": accession,
                "issuer_cik": security.cik,
                "filer_ciks": [security.cik],
                "authenticated_origin": "https://www.sec.gov",
                "acceptance_source": "submission_header",
                "header_accepted_at": raw.published_at.isoformat(),
                "public_available_at": raw.published_at.isoformat(),
            },
        }
    )
    if change in {"retained_poll_old_retry", "retained_poll_old_pending"}:
        raw = raw.model_copy(
            update={
                name: getattr(raw, name) - timedelta(hours=8)
                for name in ("published_at", "first_seen_at", "retrieved_at", "effective_at")
            }
        )
        raw.provider_metadata.update(
            {
                "header_accepted_at": raw.published_at.isoformat(),
                "public_available_at": raw.published_at.isoformat(),
            }
        )
    store = MemoryObjectStore()
    document = DocumentIngestor(session, store).ingest(raw).record
    session.commit()
    if change == "retained_poll_old_retry":
        session.add(
            DeadLetter(
                job_name="hourly_retained_sec_event",
                source_id=document.source_id,
                external_id=str(document.id),
                exception_type="TimeoutError",
                exception_message="previous source processing timed out",
                payload={},
            )
        )
        session.commit()
    if change == "failed_extraction":
        session.add(
            ModelRun(
                provider="deterministic",
                model_name="rules",
                prompt_version="atomic-claims.v1",
                schema_version="test",
                input_hash="0" * 64,
                request_payload={"document_id": str(document.id)},
                response_payload={},
                latency_ms=0,
                success=False,
                error="interrupted extraction",
            )
        )
        session.commit()
    elif change == "retained_metadata":
        document.provider_metadata = document.provider_metadata | {"complete_submission": False}
        session.commit()
    before = deepcopy(
        (
            document.id,
            document.published_at.replace(tzinfo=UTC),
            document.first_seen_at.replace(tzinfo=UTC),
            document.retrieved_at.replace(tzinfo=UTC),
            document.effective_at.replace(tzinfo=UTC),
            document.provider_metadata,
        )
    )
    if change == "body":
        raw = raw.model_copy(update={"raw_bytes": raw.raw_bytes + b"changed source"})
    elif change == "clock":
        raw = raw.model_copy(update={"effective_at": raw.effective_at + timedelta(minutes=1)})
    elif change == "url":
        raw = raw.model_copy(update={"canonical_url": url.replace("/123456/", "/999999/")})
    pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
    if isinstance(change, str) and change.startswith("retained_poll"):
        from quant_research.adapters.sec import SecCurrentFilingsPollResult, SecCurrentFilingsSource
        from quant_research.orchestration.source_assets import _poll_and_process_source

        async def poll(self, cursor, **kwargs):
            return SecCurrentFilingsPollResult(
                documents=(),
                next_cursor=cursor,
                metadata_pages=1,
                metadata_item_count=0,
                eligible_item_count=0,
                known_replay_item_count=0,
                pending_item_count=0,
                followup_requests=0,
                backlog_remaining=False,
                replay_started_at=cursor,
                coverage_through=cursor,
            )

        monkeypatch.setattr(SecCurrentFilingsSource, "poll", poll)

        async def run():
            return await _poll_and_process_source(
                SecCurrentFilingsSource("test test@example.com"),
                datetime.now(UTC),
                pipeline,
                known_provider_ids=frozenset(),
                object_store=store,
            )

        if change == "retained_poll_corrupt":
            store.objects[document.object_key] = b"a different immutable object"
            failed = await run()
            assert failed[1] == 0
            error = session.scalar(select(DeadLetter))
            assert error.resolved_at is None
            assert error.exception_message == "retained_sec_event_raw_hash_mismatch"
            store.objects[document.object_key] = raw.raw_bytes
        result = await run()
        assert result[1] == 1
        assert (await run())[1] == 0
        assert all(error.resolved_at for error in session.scalars(select(DeadLetter)))
    else:
        market_event = await pipeline.process_document(raw)
        assert (market_event is not None) == (change in {None, "failed_extraction"})
        assert await pipeline.process_document(raw) is None
    assert session.scalar(select(func.count()).select_from(Document)) == 1
    assert session.scalar(select(func.count()).select_from(ModelRun)) == (
        2
        if change == "failed_extraction"
        else 1
        if change
        in {
            None,
            "retained_poll",
            "retained_poll_old_retry",
            "retained_poll_corrupt",
            "retained_poll_old_pending",
        }
        else 0
    )
    assert (
        document.id,
        document.published_at.replace(tzinfo=UTC),
        document.first_seen_at.replace(tzinfo=UTC),
        document.retrieved_at.replace(tzinfo=UTC),
        document.effective_at.replace(tzinfo=UTC),
        document.provider_metadata,
    ) == before


async def test_sec_processing_has_one_timeout_and_closes_transport(session, monkeypatch):
    import asyncio

    from quant_research.adapters.sec import SecCurrentFilingsSource
    from quant_research.orchestration.source_assets import _poll_and_process_source

    async def slow_poll(self, cursor, **kwargs):
        await asyncio.sleep(1)
        raise AssertionError("the shared deadline did not stop the provider")

    monkeypatch.setattr(SecCurrentFilingsSource, "poll", slow_poll)
    adapter = SecCurrentFilingsSource("test test@example.com")
    adapter.total_deadline_seconds = 0.01
    store = MemoryObjectStore()
    pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
    with pytest.raises(TimeoutError):
        await _poll_and_process_source(
            adapter,
            datetime.now(UTC),
            pipeline,
            known_provider_ids=frozenset(),
            object_store=store,
        )
    assert adapter.client._client.is_closed


async def test_provider_id_is_idempotent_before_expensive_normalization(
    session, monkeypatch
) -> None:
    pipeline = ResearchPipeline(session, MemoryObjectStore(), DeterministicModelProvider())
    first = await pipeline.process_document(raw_document("stable-provider-id"))
    monkeypatch.setattr(
        pipeline_documents_module,
        "normalize_document",
        lambda _: (_ for _ in ()).throw(AssertionError("duplicate was normalized")),
    )
    replay = await pipeline.process_document(
        raw_document(
            "stable-provider-id",
            text_override=(
                "Test Systems (NASDAQ: TEST) later published corrected revenue guidance "
                "of $850 million."
            ),
        )
    )
    assert first is not None
    assert replay is None
    assert session.scalar(select(func.count()).select_from(Document)) == 1


def test_validated_ingest_rejects_before_persisting(session) -> None:
    ingestor = pipeline_documents_module.DocumentIngestor(session, MemoryObjectStore())

    result = ingestor.ingest_validated(
        raw_document("rejected-before-persist"),
        lambda _normalized: "authentication_failed",
    )

    assert result.validation_failure == "authentication_failed"
    assert result.stored is None
    assert session.scalar(select(func.count()).select_from(Document)) == 0


async def test_same_economic_event_forms_one_cluster(session) -> None:
    pipeline = ResearchPipeline(session, MemoryObjectStore(), DeterministicModelProvider())
    await pipeline.process_document(raw_document("a", suffix="Initial issuer release."))
    await pipeline.process_document(raw_document("b", suffix="Independent follow-up report."))
    assert session.scalar(select(func.count()).select_from(Document)) == 2
    assert session.scalar(select(func.count()).select_from(MarketEvent)) == 1
    assert session.scalar(select(func.count()).select_from(EventCluster)) == 1


async def test_benign_corroboration_attaches_claims_without_invalidation(
    session, monkeypatch
) -> None:
    pipeline = ResearchPipeline(session, MemoryObjectStore(), DeterministicModelProvider())
    market_event = await pipeline.process_document(
        raw_document("benign-primary", tier=EvidenceTier.PRIMARY)
    )
    assert market_event is not None
    claims_before = session.scalar(select(func.count()).select_from(Claim))
    invalidations: list[dict[str, object]] = []

    def record_invalidation(*_: object, **kwargs: object) -> int:
        invalidations.append(kwargs)
        return 0

    monkeypatch.setattr(pipeline_events_module, "invalidate_trade_intents", record_invalidation)

    corroborated = await pipeline.process_document(
        raw_document(
            "benign-news",
            "independent_news",
            EvidenceTier.REPUTABLE_NEWS,
            suffix=(
                "Independent reporting cited customers, distributors, factories, logistics "
                "providers, regional sales teams, order cadence, utilization, delivery "
                "schedules, contract renewals, and inventory movement."
            ),
        )
    )

    cluster = session.scalar(select(EventCluster))
    assert corroborated is not None and corroborated.id == market_event.id
    assert cluster is not None and cluster.corroboration_count == 2
    assert cluster.contradiction_status != "critical"
    assert session.scalar(select(func.count()).select_from(Claim)) > claims_before
    assert invalidations == []
    assert session.scalar(select(func.count()).select_from(Candidate)) == 0


async def test_contradictory_news_marks_the_event_and_invalidates_intents(
    session, monkeypatch
) -> None:
    pipeline = ResearchPipeline(session, MemoryObjectStore(), DeterministicModelProvider())
    market_event = await pipeline.process_document(
        raw_document("primary-first", tier=EvidenceTier.PRIMARY)
    )
    assert market_event is not None
    invalidations: list[dict[str, object]] = []

    def record_invalidation(*_: object, **kwargs: object) -> int:
        invalidations.append(kwargs)
        return 0

    monkeypatch.setattr(pipeline_events_module, "invalidate_trade_intents", record_invalidation)

    updated = await pipeline.process_document(
        raw_document(
            "contradictory-news",
            "alpha_vantage_news",
            EvidenceTier.REPUTABLE_NEWS,
            text_override=(
                "Test Systems (NASDAQ: TEST) lowered revenue guidance by 12 percent. "
                "Management expects annual revenue of $800 million and free cash flow of "
                "$80 million. The company announced restructuring savings of $20 million. "
                "Reporters separately interviewed factory managers, customers, distributors, "
                "logistics providers, former employees, and regional suppliers. Their field "
                "notes covered order cadence, utilization, delivery schedules, contract "
                "renewals, and inventory movement."
            ),
        )
    )

    cluster = session.scalar(select(EventCluster))
    assert updated is not None and updated.id == market_event.id
    assert cluster is not None and cluster.contradiction_status == "critical"
    assert len(invalidations) == 1
    assert invalidations[0]["reason"] == "material_evidence_contradiction"
    assert invalidations[0]["security_id"] == market_event.security_id
    assert pipeline.publish_daily_queue() == []
    assert session.scalar(select(func.count()).select_from(Candidate)) == 0
    assert session.scalar(select(func.count()).select_from(CandidatePublication)) == 0
    assert session.scalar(select(func.count()).select_from(ResearchApproval)) == 0
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0


async def test_model_entity_must_be_independently_resolved(session) -> None:
    class HallucinatedEntityProvider:
        async def extract(self, document, securities):
            baseline = await DeterministicModelProvider().extract(document, securities)
            return baseline.model_copy(
                update={
                    "entities": (
                        EntityMatch(
                            ticker="TEST",
                            cik="0000123456",
                            confidence=0.99,
                            matched_text="invented identity",
                        ),
                    )
                }
            )

    pipeline = ResearchPipeline(session, MemoryObjectStore(), HallucinatedEntityProvider())
    unnamed = raw_document(
        "unnamed-news",
        "alpha_vantage_news",
        EvidenceTier.REPUTABLE_NEWS,
        text_override=(
            "An unnamed manufacturer lowered revenue guidance and expects revenue of "
            "$800 million after restructuring."
        ),
    ).model_copy(update={"title": "Industry update"})
    market_event = await pipeline.process_document(unnamed)

    assert market_event is None
    assert session.scalar(select(func.count()).select_from(Document)) == 1
    assert session.scalar(select(func.count()).select_from(MarketEvent)) == 0


async def test_daily_queue_is_capped_at_five(session) -> None:
    store = MemoryObjectStore()
    pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
    await event_candidate(session, store, raw_document("only"), research_priority_score=80)
    published = pipeline.publish_daily_queue()
    assert len(published) <= 5
    assert published[0].status == CandidateStatus.DAILY_QUEUE


async def test_daily_queue_republish_is_stable_and_expires_older_publication(
    session, monkeypatch
) -> None:
    store = MemoryObjectStore()
    pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
    old = await event_candidate(
        session, store, raw_document("old-queue"), research_priority_score=80
    )
    assert old is not None
    assert [item.id for item in pipeline.publish_daily_queue()] == [old.id]

    new = Candidate(
        market_event_id=None,
        security_id=old.security_id,
        detector_run_id=old.detector_run_id,
        detector_type=old.detector_type,
        origin_type=old.origin_type,
        as_of=(old.as_of or old.created_at) + timedelta(days=1),
        feature_snapshot_id=old.feature_snapshot_id,
        status=CandidateStatus.SCORED,
        gross_score=old.gross_score + 1,
        penalty_score=old.penalty_score,
        final_score=old.final_score + 1,
        bucket=old.bucket,
        urgent=old.urgent,
        detector_status=old.detector_status,
        score_components=old.score_components,
        hard_gate_failures=old.hard_gate_failures,
        why_surfaced=old.why_surfaced,
        first_rejection=old.first_rejection,
        missing_evidence=old.missing_evidence,
        research_priority=old.research_priority,
        current_review_price=old.current_review_price,
    )
    session.add(new)
    session.commit()

    monkeypatch.setattr(
        "quant_research.services.daily_queue.utc_now", lambda: new.as_of + timedelta(seconds=1)
    )
    # A distinct event/source is required; a new ID or score alone does not earn a slot.
    new.market_event_id = old.market_event_id
    old_publication = session.scalar(select(CandidatePublication))
    assert old_publication is not None
    from quant_research.db.models import EvidenceItem

    session.add(
        EvidenceItem(
            candidate_id=new.id,
            role="core",
            evidence_type="test",
            statement="New independently sourced financial evidence",
            source_url="https://www.sec.gov/new-quarter",
            confidence=1,
            provenance={"source_document_ids": ["0000123456-26-999999"]},
        )
    )
    session.commit()

    transition_count_before_failure = session.scalar(
        select(func.count()).select_from(CandidateStatusTransition)
    )

    def reject_ledger_write(*_: object) -> None:
        raise RuntimeError("controlled pipeline ledger failure")

    event.listen(CandidateStatusTransition, "before_insert", reject_ledger_write)
    try:
        with pytest.raises(RuntimeError, match="controlled pipeline ledger failure"):
            pipeline.publish_daily_queue()
    finally:
        event.remove(CandidateStatusTransition, "before_insert", reject_ledger_write)
    session.rollback()
    session.refresh(old)
    session.refresh(new)
    assert old.status == CandidateStatus.DAILY_QUEUE
    assert new.status == CandidateStatus.SCORED
    assert (
        session.scalar(select(func.count()).select_from(CandidateStatusTransition))
        == transition_count_before_failure
    )

    assert [item.id for item in pipeline.publish_daily_queue()] == [new.id]
    assert old.status == CandidateStatus.EXPIRED
    assert new.status == CandidateStatus.DAILY_QUEUE
    expiry = session.scalar(
        select(CandidateStatusTransition).where(
            CandidateStatusTransition.candidate_id == old.id,
            CandidateStatusTransition.new_status == CandidateStatus.EXPIRED,
        )
    )
    assert expiry is not None
    assert expiry.reason == "superseded_detector_security_candidate"
    assert expiry.workflow_name == "publish_daily_queue"
    assert expiry.expiry_cutoff is not None
    transition_count = session.scalar(select(func.count()).select_from(CandidateStatusTransition))
    assert [item.id for item in pipeline.publish_daily_queue()] == [new.id]
    assert (
        session.scalar(select(func.count()).select_from(CandidateStatusTransition))
        == transition_count
    )


@pytest.mark.parametrize(
    "prepared_status",
    [
        CandidateStatus.EVIDENCE_GATHERING,
        CandidateStatus.VALUATION_READY,
        CandidateStatus.READY_FOR_REVIEW,
    ],
)
async def test_daily_queue_republication_preserves_prepared_research(
    session, prepared_status
) -> None:
    store = MemoryObjectStore()
    pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
    candidate = await event_candidate(
        session, store, raw_document("prepared-queue"), research_priority_score=80
    )
    assert candidate is not None
    assert [item.id for item in pipeline.publish_daily_queue()] == [candidate.id]
    candidate.status = prepared_status
    session.commit()
    transitions = session.scalar(select(func.count()).select_from(CandidateStatusTransition))

    for _ in range(2):
        assert [item.id for item in pipeline.publish_daily_queue()] == [candidate.id]
        assert candidate.status == prepared_status
        assert (
            session.scalar(select(func.count()).select_from(CandidateStatusTransition))
            == transitions
        )

    candidate.status = CandidateStatus.EXPIRED
    session.commit()
    assert pipeline.publish_daily_queue() == []
    candidate.status = CandidateStatus.REJECTED
    session.commit()
    assert pipeline.publish_daily_queue() == []


async def test_evidence_audit_can_advance_low_score_coherent_idea(session) -> None:
    store = MemoryObjectStore()
    pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
    candidate = await event_candidate(
        session,
        store,
        raw_document(
            "low-score-coherent",
            text_override=(
                "Test Systems (NASDAQ: TEST) expects annual revenue of $900 million "
                "and free cash flow of $120 million after lowering guidance."
            ),
        ),
        research_priority_score=40,
    )
    assert candidate is not None and candidate.final_score < 65
    diagnostics: dict[str, object] = {}
    published = pipeline.publish_daily_queue(diagnostics=diagnostics)
    assert [item.id for item in published] == [candidate.id]
    assert diagnostics == {
        "eligible_candidate_count": 1,
        "queue_day": latest_completed_us_equity_session().isoformat(),
        "current_candidate_count": 1,
        "latest_finding_count": 1,
        "audit_action_counts": {"advance_to_diligence": 1},
        "selected_candidate_count": 1,
        "audit_excluded_candidate_count": 0,
        "audit_excluded_candidates": [],
        "audit_excluded_candidates_truncated": False,
        "attention_policy": "research-attention.v1",
        "attention_selected_reasons": {str(candidate.id): "new_research"},
        "attention_suppressed_counts": {},
    }


async def test_evidence_audit_excludes_high_score_ambiguous_extraction(session) -> None:
    store = MemoryObjectStore()
    pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
    dense_values = " | ".join(str(value) for value in range(2020, 2040))
    candidate = await event_candidate(
        session,
        store,
        raw_document(
            "high-score-ambiguous",
            text_override=(
                "Test Systems (NASDAQ: TEST) reported earnings.\n"
                f"Revenue | {dense_values} | $900 million"
            ),
        ),
        research_priority_score=90,
    )
    assert candidate is not None
    first_diagnostics: dict[str, object] = {}
    assert pipeline.publish_daily_queue(diagnostics=first_diagnostics) == []
    action_counts = first_diagnostics["audit_action_counts"]
    assert isinstance(action_counts, dict)
    assert action_counts != {"advance_to_diligence": 1}
    action = next(iter(action_counts))
    assert first_diagnostics == {
        "eligible_candidate_count": 1,
        "queue_day": latest_completed_us_equity_session().isoformat(),
        "current_candidate_count": 1,
        "latest_finding_count": 1,
        "audit_action_counts": {action: 1},
        "selected_candidate_count": 0,
        "audit_excluded_candidate_count": 1,
        "audit_excluded_candidates": [
            {
                "candidate_id": str(candidate.id),
                "ticker": "TEST",
                "action": action,
            }
        ],
        "audit_excluded_candidates_truncated": False,
        "attention_policy": "research-attention.v1",
        "attention_selected_reasons": {},
        "attention_suppressed_counts": {},
    }
    second_diagnostics: dict[str, object] = {}
    assert pipeline.publish_daily_queue(diagnostics=second_diagnostics) == []
    assert second_diagnostics == first_diagnostics
    assert candidate.status == CandidateStatus.SCORED

    candidate.status = CandidateStatus.READY_FOR_REVIEW
    session.commit()
    prepared_diagnostics: dict[str, object] = {}
    assert pipeline.publish_daily_queue(diagnostics=prepared_diagnostics) == []
    assert prepared_diagnostics == first_diagnostics
    assert candidate.status == CandidateStatus.READY_FOR_REVIEW


def test_daily_queue_exclusion_diagnostics_are_bounded(session) -> None:
    security = session.scalar(select(Security))
    assert security is not None
    sample = cast(
        Candidate,
        SimpleNamespace(id=uuid4(), security_id=security.id),
    )
    diagnostics = DailyQueuePublisher(session)._diagnostics(
        eligible_count=26,
        queue_day=datetime.now(UTC).date().isoformat(),
        current_count=26,
        latest_count=26,
        action_counts=Counter({"await_automatic_evidence_refresh": 26}),
        selected_count=0,
        excluded=[(sample, "await_automatic_evidence_refresh")] * 26,
    )
    assert diagnostics["audit_excluded_candidate_count"] == 26
    assert len(diagnostics["audit_excluded_candidates"]) == 25
    assert diagnostics["audit_excluded_candidates_truncated"] is True


async def test_multiple_metrics_in_one_sentence_become_atomic_claims(session) -> None:
    pipeline = ResearchPipeline(session, MemoryObjectStore(), DeterministicModelProvider())
    market_event = await pipeline.process_document(
        raw_document(
            "multi-metric",
            text_override=(
                "Test Systems (NASDAQ: TEST) announced $85 million of annual restructuring "
                "savings and an 8 percent headcount reduction."
            ),
        )
    )
    assert market_event is not None
    values = {claim.metric: claim.value for claim in session.scalars(select(Claim))}
    assert values["savings"] == 85
    assert values["headcount"] == 8


async def test_filing_table_rows_do_not_assign_years_as_metric_values(session) -> None:
    market_event = await ResearchPipeline(
        session, MemoryObjectStore(), DeterministicModelProvider()
    ).process_document(
        raw_document(
            "table-rows",
            text_override=(
                "Test Systems (NASDAQ: TEST) reported quarterly earnings.\n"
                "Revenues | $ 6,913 million | $ 6,849 million\n"
                "Free cash flow | $ 504 million | $ 339 million"
            ),
        )
    )
    assert market_event is not None
    values = {claim.metric: claim.value for claim in session.scalars(select(Claim))}
    assert values["revenue"] == 6913
    assert values["cash flow"] == 504


async def test_parenthesized_filing_values_are_negative_and_valuation_labels_are_ignored(
    session,
) -> None:
    market_event = await ResearchPipeline(
        session, MemoryObjectStore(), DeterministicModelProvider()
    ).process_document(
        raw_document(
            "negative-table-values",
            text_override=(
                "Test Systems (NASDAQ: TEST) reported quarterly earnings.\n"
                "Net cash flow used for investing activities | $ ( 3,115 ) million\n"
                "Cash flow hedges | 8 | 8\n"
                "Franchises | $337 | Discounted cash flow | 10 years"
            ),
        )
    )
    assert market_event is not None
    claims = list(session.scalars(select(Claim)))
    assert len(claims) == 1
    assert claims[0].metric == "cash flow"
    assert claims[0].value == -3115


async def test_qualitative_management_change_is_extracted_as_an_event(session) -> None:
    market_event = await ResearchPipeline(
        session, MemoryObjectStore(), DeterministicModelProvider()
    ).process_document(
        raw_document(
            "management-change",
            text_override=(
                "Test Systems (NASDAQ: TEST) announced the resignation of its chief "
                "financial officer to join another company."
            ),
        )
    )
    assert market_event is not None
    assert market_event.subtype == "resignation"


async def test_one_malformed_disclosure_is_dead_lettered_without_stalling_the_poll(
    session, monkeypatch
):
    from types import SimpleNamespace

    from quant_research.adapters.sec import SecCurrentFilingsPollResult, SecCurrentFilingsSource
    from quant_research.db.models import DeadLetter
    from quant_research.orchestration.source_assets import _poll_and_process_source

    published = datetime(2026, 10, 15, 11, tzinfo=UTC)
    documents = [
        SimpleNamespace(
            provider_id=f"doc-{n}", canonical_url=f"https://x/{n}", published_at=published
        )
        for n in range(3)
    ]

    async def poll(self, cursor, **kwargs):
        return SecCurrentFilingsPollResult(
            documents=tuple(documents),
            next_cursor=cursor,
            metadata_pages=1,
            metadata_item_count=3,
            eligible_item_count=3,
            known_replay_item_count=0,
            pending_item_count=0,
            followup_requests=0,
            backlog_remaining=False,
            replay_started_at=cursor,
            coverage_through=cursor,
        )

    monkeypatch.setattr(SecCurrentFilingsSource, "poll", poll)
    store = MemoryObjectStore()
    pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
    processed = []

    async def process(document, **kwargs):
        if document.provider_id == "doc-1":
            raise ValueError("event_classification_primary_source_invalid")
        processed.append(document.provider_id)

    monkeypatch.setattr(pipeline, "process_document", process)

    result = await _poll_and_process_source(
        SecCurrentFilingsSource("test test@example.com"),
        published,
        pipeline,
        known_provider_ids=frozenset(),
        object_store=store,
    )

    assert processed == ["doc-0", "doc-2"]
    assert result[0] == documents  # the cursor still advances past the bad document
    letter = session.scalar(select(DeadLetter))
    assert letter.job_name == "hourly_source_ingestion:sec_edgar:document"
    assert letter.external_id == "doc-1"
