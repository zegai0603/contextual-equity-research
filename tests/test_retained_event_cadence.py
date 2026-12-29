"""Already authenticated SEC bodies progress without spending a provider poll."""

from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from quant_research.adapters.sec import SecCurrentFilingsSource
from quant_research.db.models import MarketEvent, ModelRun, Security, SourceCursor
from quant_research.domain.enums import SourceType
from quant_research.orchestration import source_assets
from quant_research.orchestration.support import ensure_source
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.pipeline_documents import DocumentIngestor
from quant_research.services.source_registry import ConfiguredSource
from quant_research.storage import MemoryObjectStore
from tests.test_pipeline import raw_document


def _setup(session, monkeypatch, *, enabled=True, block_provider=True):
    configured = ConfiguredSource(
        name="sec_edgar",
        enabled=enabled,
        source_type="sec",
        evidence_tier="primary",
        cadence="hourly",
        retention="metadata_and_source_copy",
    )
    store = MemoryObjectStore()
    source = ensure_source(session, configured)
    now = datetime.now(UTC)
    source.last_success_at = now - timedelta(hours=2)
    source.last_error = "prior_provider_failure"
    source.retrieval_policy = source.retrieval_policy | {"coverage": {"unchanged": True}}
    cursor = SourceCursor(source_id=source.id, cursor_value=now.isoformat(), last_polled_at=now)
    session.add(cursor)
    session.commit()
    settings = SimpleNamespace(
        sources_config_path="unused",
        sec_user_agent="test test@example.com",
        sec_requests_per_second=1,
    )
    monkeypatch.setattr(source_assets, "get_settings", lambda: settings)
    monkeypatch.setattr(
        source_assets, "load_source_registry", lambda _: {configured.name: configured}
    )
    monkeypatch.setattr(source_assets, "ensure_infrastructure", lambda: store)
    monkeypatch.setattr(source_assets, "SessionLocal", lambda: nullcontext(session))

    def forbidden(*args, **kwargs):
        raise AssertionError("not-due local processing must not construct or poll a provider")

    if block_provider:
        monkeypatch.setattr(SecCurrentFilingsSource, "__init__", forbidden)
        monkeypatch.setattr(SecCurrentFilingsSource, "poll", forbidden)
    log = SimpleNamespace(error=forbidden, exception=lambda *args: None)
    context = SimpleNamespace(log=log, add_output_metadata=lambda _: None)
    return configured, store, source, cursor, context


def _retained(session, store, number=99):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    accession = f"0000123456-26-{number:06d}"
    raw = raw_document(
        f"{accession}:complete-submission", source_name="sec_edgar", suffix=str(number)
    )
    raw = raw.model_copy(
        update={
            "source_type": SourceType.SEC,
            "canonical_url": f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/{accession}.txt",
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
    document = DocumentIngestor(session, store).ingest(raw).record
    session.commit()
    return document


def _provider_state(source, cursor):
    return deepcopy(
        (
            source.last_success_at.replace(tzinfo=UTC),
            source.last_error,
            source.retrieval_policy["coverage"],
            cursor.cursor_value,
            cursor.last_polled_at.replace(tzinfo=UTC),
        )
    )


def test_not_due_cycle_extracts_retained_source_once_without_provider_advancement(
    session, monkeypatch
):
    _, store, source, cursor, context = _setup(session, monkeypatch)
    document = _retained(session, store)
    before = _provider_state(source, cursor)
    clocks = (
        document.published_at,
        document.first_seen_at,
        document.retrieved_at,
        document.effective_at,
    )
    first = source_assets._run_hourly_primary_ingestion(context)
    assert session.scalar(select(func.count()).select_from(ModelRun)) == 1
    assert first["market_events"] == 1
    assert first["documents"] == first["documents_stored"] == 0
    metric = first["source_metrics"][0]
    assert metric["status"] == "skipped" and metric["empty_reason"] == "not_due"
    assert metric["request_count"] == 0
    assert metric["retained_event_processing"]["processed"] == 1
    second = source_assets._run_hourly_primary_ingestion(context)
    assert second["market_events"] == 0
    assert session.scalar(select(func.count()).select_from(ModelRun)) == 1
    assert session.scalar(select(func.count()).select_from(MarketEvent)) == 1
    assert _provider_state(source, cursor) == before
    assert (
        document.published_at,
        document.first_seen_at,
        document.retrieved_at,
        document.effective_at,
    ) == clocks


def test_source_configuration_refresh_preserves_only_known_runtime_receipts(session):
    configured = ConfiguredSource("sec_edgar", True, "sec", "primary", "hourly", "metadata")
    source = ensure_source(session, configured)
    receipt = {
        "processed": 3,
        "failed_document_ids": [],
        "observed_at": "2026-10-12T15:00:00+00:00",
    }
    source.retrieval_policy = {
        "retained_event_processing": receipt,
        "coverage": {"x": 1},
        "configuration": {"stale": True},
        "unexpected": True,
    }
    ensure_source(session, configured)
    assert source.retrieval_policy["retained_event_processing"] == receipt
    assert source.retrieval_policy["coverage"] == {"x": 1}
    assert source.retrieval_policy["configuration"] == {}
    assert "unexpected" not in source.retrieval_policy


def test_disabled_sec_source_does_no_local_work(session, monkeypatch):
    _, store, _, _, context = _setup(session, monkeypatch, enabled=False)
    _retained(session, store)
    result = source_assets._run_hourly_primary_ingestion(context)
    assert result["source_metrics"] == []
    assert session.scalar(select(func.count()).select_from(ModelRun)) == 0


@pytest.mark.parametrize("clock", ["published_at", "first_seen_at", "retrieved_at", "effective_at"])
def test_retained_unknown_future_source_is_not_admitted(session, monkeypatch, clock):
    _, store, source, cursor, context = _setup(session, monkeypatch)
    document = _retained(session, store)
    setattr(document, clock, datetime.now(UTC) + timedelta(days=1))
    session.commit()
    before = _provider_state(source, cursor)
    result = source_assets._run_hourly_primary_ingestion(context)
    assert result["source_metrics"][0]["retained_event_processing"]["processed"] == 0
    assert session.scalar(select(func.count()).select_from(ModelRun)) == 0
    assert _provider_state(source, cursor) == before


@pytest.mark.parametrize("damage", ["body", "identity", "normalization"])
def test_retained_source_failure_rotates_without_provider_health_changes(
    session, monkeypatch, damage
):
    from quant_research.db.models import DeadLetter

    _, store, source, cursor, context = _setup(session, monkeypatch)
    first = _retained(session, store, 1)
    second = _retained(session, store, 2)
    if damage == "body":
        store.objects[first.object_key] = b"incorrect source bytes"
    elif damage == "identity":
        first.provider_metadata = first.provider_metadata | {"issuer_cik": "0000999999"}
    else:
        first.normalized_text += " changed"
    session.commit()
    before = _provider_state(source, cursor)
    monkeypatch.setattr(SecCurrentFilingsSource, "max_documents", 1)
    failed = source_assets._run_hourly_primary_ingestion(context)["source_metrics"][0][
        "retained_event_processing"
    ]
    assert failed["processed"] == 1 and failed["extracted"] == 0
    assert failed["failed_document_ids"] == [str(first.id)]
    next_batch = source_assets._run_hourly_primary_ingestion(context)["source_metrics"][0][
        "retained_event_processing"
    ]
    assert next_batch["processed"] == next_batch["extracted"] == 1
    model = session.scalar(select(ModelRun))
    assert model.request_payload["document_id"] == str(second.id)
    assert session.scalar(select(DeadLetter)).resolved_at is None
    assert _provider_state(source, cursor) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["timeout", "cancel"])
async def test_partial_retained_work_and_receipt_survive_interrupt(session, monkeypatch, interrupt):
    import asyncio

    from quant_research.db.models import DeadLetter
    from quant_research.services.pipeline import ResearchPipeline

    _, store, source, cursor, _ = _setup(session, monkeypatch)
    first = _retained(session, store, 1)
    second = _retained(session, store, 2)
    before = _provider_state(source, cursor)
    provider = DeterministicModelProvider()
    original = provider.extract
    calls = 0
    # The interrupt fires during the second extraction by construction, not by racing a
    # short wall-clock deadline against the first document (whose processing and per-document
    # gc.collect() can outlast one second on a loaded or long-lived worker). The run keeps its
    # production deadline; the timeout case expires that deadline from inside the second call.
    real_timeout = asyncio.timeout
    deadlines = []

    def recorded_timeout(delay):
        deadlines.append(real_timeout(delay))
        return deadlines[-1]

    async def slow_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            if interrupt == "cancel":
                raise asyncio.CancelledError()
            deadlines[0].reschedule(asyncio.get_running_loop().time())
            await asyncio.sleep(10)
        return await original(*args, **kwargs)

    monkeypatch.setattr(provider, "extract", slow_second)
    monkeypatch.setattr(asyncio, "timeout", recorded_timeout)
    pipeline = ResearchPipeline(session, store, provider)
    call = source_assets._process_retained_sec_events(
        SecCurrentFilingsSource,
        datetime.now(UTC),
        pipeline,
        object_store=store,
    )
    if interrupt == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await call
    else:
        await call
    receipt = source.retrieval_policy["retained_event_processing"]
    assert receipt["processed"] == 2 and receipt["extracted"] == 1
    assert receipt["failed_document_ids"] == [str(second.id)]
    assert receipt.get("interrupted", False) == (interrupt == "cancel")
    assert receipt["deadline_exhausted"] == (interrupt == "timeout")
    assert session.scalar(select(ModelRun)).request_payload["document_id"] == str(first.id)
    assert session.scalar(select(DeadLetter)).external_id == str(second.id)
    assert _provider_state(source, cursor) == before


def test_due_cycle_runs_one_retained_batch_and_one_provider_poll(session, monkeypatch):
    from quant_research.adapters.sec import SecCurrentFilingsPollResult

    _, store, _, cursor, context = _setup(session, monkeypatch, block_provider=False)
    cursor.last_polled_at = datetime.now(UTC) - timedelta(hours=2)
    session.commit()
    _retained(session, store)
    counts = {"retained": 0, "poll": 0}
    original = source_assets._process_retained_sec_events

    async def retained(*args, **kwargs):
        counts["retained"] += 1
        return await original(*args, **kwargs)

    async def poll(self, cursor, **kwargs):
        counts["poll"] += 1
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

    monkeypatch.setattr(source_assets, "_process_retained_sec_events", retained)
    monkeypatch.setattr(SecCurrentFilingsSource, "poll", poll)
    result = source_assets._run_hourly_primary_ingestion(context)
    assert counts == {"retained": 1, "poll": 1}
    assert result["source_metrics"][0]["retained_event_processing"]["extracted"] == 1
    assert result["source_metrics"][0]["request_count"] == 1


def test_messageless_provider_failure_still_schedules_sec_error_retry(session, monkeypatch):
    configured, _, source, cursor, context = _setup(session, monkeypatch, block_provider=False)
    cursor.last_polled_at = datetime.now(UTC) - timedelta(hours=2)
    source.last_error = None
    session.commit()

    async def poll(self, cursor, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(SecCurrentFilingsSource, "poll", poll)
    result = source_assets._run_hourly_primary_ingestion(context)
    assert result["source_metrics"][0]["status"] == "failed"
    assert source.last_error == "TimeoutError"
    polled_at = cursor.last_polled_at.replace(tzinfo=UTC)
    assert source_assets.source_poll_due(
        configured,
        cursor,
        now=polled_at + timedelta(minutes=15),
        source_error=source.last_error,
    )


def test_no_extraction_return_is_not_reported_as_successful_extraction(session, monkeypatch):
    _, store, source, _, context = _setup(session, monkeypatch)
    _retained(session, store)

    async def no_extraction(*args, **kwargs):
        return None

    monkeypatch.setattr(source_assets.ResearchPipeline, "process_document", no_extraction)
    source_assets._run_hourly_primary_ingestion(context)
    receipt = source.retrieval_policy["retained_event_processing"]
    assert receipt["processed"] == 1
    assert receipt["extracted"] == receipt["market_events"] == 0
    assert receipt["failed_document_ids"] == []
    assert session.scalar(select(func.count()).select_from(ModelRun)) == 0


def test_batch_limit_retains_fifo_without_spending_provider_requests(session, monkeypatch):
    _, store, _, _, context = _setup(session, monkeypatch)
    documents = [_retained(session, store, number) for number in (1, 2, 3)]
    assert SecCurrentFilingsSource.max_documents == 50
    monkeypatch.setattr(SecCurrentFilingsSource, "max_documents", 2)
    first = source_assets._run_hourly_primary_ingestion(context)
    assert first["source_metrics"][0]["retained_event_processing"]["processed"] == 2
    assert {m.request_payload["document_id"] for m in session.scalars(select(ModelRun))} == {
        str(document.id) for document in documents[:2]
    }
    second = source_assets._run_hourly_primary_ingestion(context)
    assert second["source_metrics"][0]["retained_event_processing"]["processed"] == 1
    assert session.scalar(select(func.count()).select_from(ModelRun)) == 3


def test_extraction_run_without_document_id_does_not_hide_retained_filings(
    session, monkeypatch
):
    _, store, _, _, context = _setup(session, monkeypatch)
    document = _retained(session, store)
    session.add(
        ModelRun(
            provider="deterministic",
            model_name="legacy",
            prompt_version="atomic-claims.v1",
            schema_version="v1",
            input_hash="0" * 64,
            request_payload={},
            response_payload={},
            latency_ms=0,
            success=True,
        )
    )
    session.commit()
    result = source_assets._run_hourly_primary_ingestion(context)
    assert result["source_metrics"][0]["retained_event_processing"]["processed"] == 1
    assert str(document.id) in {
        m.request_payload.get("document_id") for m in session.scalars(select(ModelRun))
    }
