from datetime import UTC, datetime, timedelta

import pytest

from quant_research.adapters.sec import SecCurrentFilingsSource
from quant_research.db.models import ModelRun
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.orchestration.source_assets import _known_sec_provider_ids
from quant_research.services.pipeline_documents import DocumentIngestor
from quant_research.storage import MemoryObjectStore


def _event_raw(public_at: datetime, *, complete: bool) -> RawDocument:
    accession = "0001104659-26-111403"
    metadata = {
        "form": "8-K",
        "accession": accession,
        "issuer_cik": "0000001750",
        "filer_ciks": ["0000001750"],
        "header_accepted_at": public_at.isoformat(),
        "public_available_at": public_at.isoformat(),
        "authenticated_origin": "https://www.sec.gov",
        "acceptance_source": "submission_header",
        "complete_submission": complete,
    }
    return RawDocument(
        provider_id=f"{accession}:complete-submission" if complete else f"{accession}-index.htm",
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=(
            f"https://www.sec.gov/Archives/edgar/data/1750/{accession}.txt"
            if complete
            else "https://www.sec.gov/Archives/edgar/data/1750/000110465926111403/event.htm"
        ),
        title="AAR 8-K",
        raw_bytes=b"<p>Results disclosure.</p>" if complete else b"<p>Exhibit furnished.</p>",
        content_type="text/html",
        published_at=public_at,
        first_seen_at=public_at,
        retrieved_at=public_at,
        effective_at=public_at,
        provider_metadata=metadata,
    )


def _mark_extracted(session, document_id) -> None:
    session.add(
        ModelRun(
            provider="deterministic",
            model_name="rules-v3",
            prompt_version="atomic-claims.v1",
            schema_version="event.v1",
            input_hash="fixture",
            request_payload={"document_id": str(document_id)},
            response_payload={},
            latency_ms=0,
            success=True,
        )
    )
    session.flush()


async def test_complete_event_representation_replays_primary_and_preserves_both_sources(
    session,
) -> None:
    public_at = datetime.now(UTC) - timedelta(hours=1)
    ingestor = DocumentIngestor(session, MemoryObjectStore())
    primary = ingestor.ingest(_event_raw(public_at, complete=False))
    assert primary is not None
    source = session.get(type(primary.record.source), primary.record.source_id)
    adapter = SecCurrentFilingsSource("Contextual test@example.com")
    try:
        assert (
            _known_sec_provider_ids(session, adapter=adapter, source=source, cursor=public_at)
            == frozenset()
        )
        complete = ingestor.ingest(_event_raw(public_at, complete=True))
        assert complete is not None
        assert complete.record.id != primary.record.id
        assert primary.record.normalized_text == "Exhibit furnished."
        assert complete.record.normalized_text == "Results disclosure."
        assert (
            _known_sec_provider_ids(session, adapter=adapter, source=source, cursor=public_at)
            == frozenset()
        )
        _mark_extracted(session, complete.record.id)
        assert _known_sec_provider_ids(
            session, adapter=adapter, source=source, cursor=public_at
        ) == frozenset({"0001104659-26-111403-index.htm", "0001104659-26-111403-index.html"})
        assert ingestor.ingest(_event_raw(public_at, complete=True)) is None
    finally:
        await adapter.client.close()


@pytest.mark.parametrize(
    "corruption",
    [
        "marker",
        "null_marker",
        "null_filers",
        "other_filers",
        "origin",
        "clock",
        "issuer",
        "accession",
        "url",
        "provider",
        "proof",
    ],
)
async def test_known_event_requires_authenticated_complete_representation(
    session, corruption
) -> None:
    public_at = datetime.now(UTC) - timedelta(hours=1)
    stored = DocumentIngestor(session, MemoryObjectStore()).ingest(
        _event_raw(public_at, complete=True)
    )
    assert stored is not None
    document = stored.record
    _mark_extracted(session, document.id)
    metadata = document.provider_metadata
    if corruption == "marker":
        document.provider_metadata = metadata | {"complete_submission": False}
    elif corruption == "null_marker":
        document.provider_metadata = metadata | {
            "complete_submission": None,
            "archive_path": "edgar/data/1750/0001104659-26-111403.txt",
        }
    elif corruption == "null_filers":
        document.provider_metadata = metadata | {"filer_ciks": None}
    elif corruption == "other_filers":
        document.provider_metadata = metadata | {"filer_ciks": ["0000001751"]}
    elif corruption == "origin":
        document.provider_metadata = metadata | {"authenticated_origin": "https://other.test"}
    elif corruption == "clock":
        document.provider_metadata = metadata | {
            "header_accepted_at": (public_at - timedelta(seconds=1)).isoformat()
        }
    elif corruption == "issuer":
        document.provider_metadata = metadata | {"issuer_cik": "0000001751"}
    elif corruption == "accession":
        document.provider_metadata = metadata | {"accession": "0001104659-26-111404"}
    elif corruption == "url":
        document.canonical_url = document.canonical_url.replace("1750", "1751")
    elif corruption == "provider":
        document.provider_id = "unbound:complete-submission"
    else:
        document.normalized_text = "Changed after source proof."
    adapter = SecCurrentFilingsSource("Contextual test@example.com")
    try:
        assert (
            _known_sec_provider_ids(
                session, adapter=adapter, source=document.source, cursor=public_at
            )
            == frozenset()
        )
    finally:
        await adapter.client.close()


@pytest.mark.parametrize("legacy", [False, True])
async def test_complete_event_known_only_after_atomic_extraction_receipt(session, legacy) -> None:
    public_at = datetime.now(UTC) - timedelta(hours=1)
    raw = _event_raw(public_at, complete=True)
    if legacy:
        metadata = raw.provider_metadata.copy()
        del metadata["complete_submission"]
        metadata["archive_path"] = "edgar/data/1750/0001104659-26-111403.txt"
        raw = raw.model_copy(
            update={"provider_id": "0001104659-26-111403", "provider_metadata": metadata}
        )
    stored = DocumentIngestor(session, MemoryObjectStore()).ingest(raw)
    assert stored is not None
    adapter = SecCurrentFilingsSource("Contextual test@example.com")
    try:
        args = dict(adapter=adapter, source=stored.record.source, cursor=public_at)
        assert not _known_sec_provider_ids(session, **args)
        _mark_extracted(session, stored.record.id)
        run = session.query(ModelRun).one()
        run.prompt_version = "financial-inputs.v1"
        session.flush()
        assert not _known_sec_provider_ids(session, **args)
        run.prompt_version = "atomic-claims.v1"
        session.flush()
        assert _known_sec_provider_ids(session, **args)
    finally:
        await adapter.client.close()


@pytest.mark.parametrize(
    "corruption", [None, "limitation", "primary", "origin", "provider", "url", "index", "proof"]
)
async def test_oversize_primary_is_known_only_for_explicit_bound_fallback(
    session, corruption
) -> None:
    public_at = datetime.now(UTC) - timedelta(hours=1)
    raw = _event_raw(public_at, complete=False)
    raw = raw.model_copy(
        update={
            "provider_metadata": {
                "form": "8-K",
                "complete_submission": False,
                "complete_submission_limitation": "provider_response_too_large",
                "primary_document_resolved": True,
                "authenticated_origin": "https://www.sec.gov",
                "filing_index_url": "https://www.sec.gov/Archives/edgar/data/1750/"
                "000110465926111403/0001104659-26-111403-index.htm",
            }
        }
    )
    stored = DocumentIngestor(session, MemoryObjectStore()).ingest(raw)
    assert stored is not None
    document = stored.record
    if corruption == "limitation":
        document.provider_metadata = document.provider_metadata | {
            "complete_submission_limitation": "unknown"
        }
    elif corruption == "primary":
        document.provider_metadata = document.provider_metadata | {
            "primary_document_resolved": False
        }
    elif corruption == "origin":
        document.provider_metadata = document.provider_metadata | {
            "authenticated_origin": "https://other.test"
        }
    elif corruption == "provider":
        document.provider_id = "0001104659-26-111404-index.htm"
    elif corruption == "url":
        document.canonical_url = document.canonical_url.replace("111403/", "111404/")
    elif corruption == "index":
        document.provider_metadata = document.provider_metadata | {
            "filing_index_url": "https://www.sec.gov/Archives/edgar/data/1750/"
            "000110465926111404/0001104659-26-111403-index.htm"
        }
    elif corruption == "proof":
        document.normalized_text = "Changed after source proof."
    adapter = SecCurrentFilingsSource("Contextual test@example.com")
    try:
        known = _known_sec_provider_ids(
            session, adapter=adapter, source=document.source, cursor=public_at
        )
        assert known == (frozenset() if corruption else frozenset({raw.provider_id}))
        from quant_research.adapters.sec import authenticated_complete_event_identity

        assert (
            authenticated_complete_event_identity(
                document.provider_id,
                document.canonical_url,
                document.published_at,
                document.provider_metadata,
            )
            is None
        )
    finally:
        await adapter.client.close()


@pytest.mark.parametrize("backlog", [False, True])
async def test_cap_receipts_expire_only_outside_completed_replay_boundary(session, backlog) -> None:
    from quant_research.orchestration.source_assets import _record_success_cursor

    public_at = datetime.now(UTC) - timedelta(hours=1)
    stored = DocumentIngestor(session, MemoryObjectStore()).ingest(
        _event_raw(public_at, complete=False)
    )
    assert stored is not None
    source = stored.record.source
    source.retrieval_policy = {
        "coverage": {
            "cap_fallbacks": {
                "current": {"published_at": public_at.isoformat()},
                "old": {"published_at": (public_at - timedelta(hours=8)).isoformat()},
                "invalid": {"published_at": "invalid"},
            }
        }
    }
    adapter = SecCurrentFilingsSource("Contextual test@example.com")
    try:
        cursor = public_at - timedelta(hours=10) if backlog else public_at
        _record_success_cursor(
            session,
            source=source,
            cursor_row=None,
            cursor_value=cursor.isoformat(),
            cursor_before=cursor.isoformat(),
            adapter=adapter,
            sec_result=None,
        )
        assert set(source.retrieval_policy["coverage"]["cap_fallbacks"]) == (
            {"current", "old"} if backlog else {"current"}
        )
    finally:
        await adapter.client.close()
