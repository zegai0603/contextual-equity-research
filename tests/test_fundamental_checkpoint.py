import multiprocessing
import os
import signal
from base64 import b64encode
from datetime import UTC, datetime
from tempfile import TemporaryFile

import pytest
from sqlalchemy import create_engine, select

from quant_research.adapters.sec import issuer_filing_manifest
from quant_research.db.models import FundamentalSnapshot, Security, WorkflowRun
from quant_research.orchestration import fundamental_assets
from quant_research.orchestration.support import daily_research_result
from quant_research.services.research_recovery import research_session_from_context
from quant_research.services.sec_filing_evidence import FilingDocuments
from tests.test_fundamental_manifest_recovery import refresh as refresh
from tests.test_sec_filing_evidence import _clock_headers, _submissions


def test_native_bytes_and_errors_are_reusable_without_retained_bodies(session):
    security = session.scalar(select(Security))
    now = datetime.now(UTC)
    raw = next(
        iter(
            _clock_headers(
                security, issuer_filing_manifest(_submissions(now), security.cik, now), now
            ).values()
        )
    )
    raw = raw.model_copy(
        update={
            "provider_metadata": raw.provider_metadata
            | {"public_release_index": {"raw_bytes_base64": b64encode(b"index" * 200_000).decode()}}
        }
    )
    with TemporaryFile() as file:
        documents = FilingDocuments(file)
        documents[raw.provider_id] = raw
        error = RuntimeError("source unavailable")
        documents["failed"] = error
        assert documents[raw.provider_id] == raw
        assert documents[raw.provider_id] == raw
        assert documents["failed"] is error
        assert all(
            all(isinstance(value, int) for value in entry)
            for entry in documents.entries.values()
            if not isinstance(entry, BaseException)
        )


@pytest.mark.parametrize("first_attempt", ["ordinary", "retry", "priority"])
def test_sigkill_preserves_atomic_issuer_checkpoint_and_resumes(
    session, refresh, monkeypatch, tmp_path, first_attempt
):
    retry_first = first_attempt == "retry"
    priority_first = first_attempt == "priority"
    # Use a file-backed DB so the parent observes actual committed work after SIGKILL.
    session.commit()
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'crash.db'}")
    with engine.connect() as destination:
        session.connection().connection.driver_connection.backup(
            destination.connection.driver_connection
        )
    session.close()
    session.bind = engine
    security = session.scalar(select(Security))
    second = Security(
        ticker="SECOND",
        name="Second",
        cik="0000654321",
        exchange="NASDAQ",
        active_from=security.active_from,
        sector="Technology",
        eligibility_price=security.eligibility_price,
        eligibility_price_as_of=security.eligibility_price_as_of,
        last_price=security.last_price,
        avg_daily_dollar_volume=security.avg_daily_dollar_volume,
    )
    session.add(second)
    session.flush()
    if priority_first:
        monkeypatch.setattr(
            fundamental_assets, "research_source_security_ids", lambda *args: {second.id}
        )
    if retry_first:
        now = datetime.now(UTC)
        session.add(
            WorkflowRun(
                workflow_name="daily_fundamental_refresh",
                started_at=now,
                finished_at=now,
                status="blocked",
                metrics={
                    "research_session": research_session_from_context(object()).isoformat(),
                    "retry_first_next": True,
                    "retry_security_ids": [str(second.id)],
                    "backlog_remaining": True,
                },
            )
        )
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            orchestrator_run_id="crash",
            started_at=datetime.now(UTC),
            status="running",
        )
    )
    session.commit()
    second_cik = second.cik
    refresh.needs_primary = False
    monkeypatch.setattr(fundamental_assets, "daily_research_result", daily_research_result)
    original = fundamental_assets.SecCompanyFactsSource.get_companyfacts

    def killed_refresh():
        session.close()
        engine.dispose(close=False)

        async def fetch(self, cik):
            if cik == second_cik:
                os.kill(os.getpid(), signal.SIGKILL)
            return await original(self, cik)

        fundamental_assets.SecCompanyFactsSource.get_companyfacts = fetch
        refresh.run(bounded=True, run_id="crash")

    process = multiprocessing.get_context("fork").Process(target=killed_refresh)
    process.start()
    process.join(15)
    if process.is_alive():
        process.kill()
        process.join()
        raise AssertionError("isolated crash drill timed out")
    assert process.exitcode == -signal.SIGKILL
    session.expire_all()
    checkpoint = session.scalar(
        select(WorkflowRun).where(WorkflowRun.orchestrator_run_id == "crash")
    )
    assert checkpoint.status == "running" and checkpoint.finished_at is None
    assert (
        checkpoint.metrics["research_session"]
        == research_session_from_context(object()).isoformat()
    )
    assert checkpoint.metrics["completed_security_ids"] == (
        [] if retry_first or priority_first else [str(security.id)]
    )
    assert checkpoint.metrics["remaining_security_ids"] == (
        [str(security.id)] if retry_first or priority_first else []
    )
    assert checkpoint.metrics["retry_security_ids"] == [str(second.id)]
    assert checkpoint.metrics["retry_first_next"] is not retry_first
    assert checkpoint.metrics["priority_first_next"] is not priority_first
    assert len(list(session.scalars(select(FundamentalSnapshot)))) == (
        0 if retry_first or priority_first else 1
    )
    result = refresh.run(bounded=True, run_id="resume")
    assert result["facts"] == (2 if retry_first or priority_first else 1)
    assert refresh.persisted_tickers == (
        ["TEST", "SECOND"] if retry_first else ["SECOND", "TEST"] if priority_first else ["SECOND"]
    )
    assert set(result["completed_security_ids"]) == {str(security.id), str(second.id)}
    assert result["remaining_security_ids"] == []
    assert len(list(session.scalars(select(FundamentalSnapshot)))) == 2


async def test_rejected_transport_response_releases_body_frames():
    import httpx
    import pytest

    from quant_research.adapters.http import ProviderResponseTooLargeError, RateLimitedHttpClient

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(3):
                yield b"x" * (512 * 1024)

    client = RateLimitedHttpClient(
        1000,
        allowed_origins=frozenset({"https://example.com"}),
        max_response_bytes=1024 * 1024,
        total_deadline_seconds=10,
    )
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Stream()))
    )
    with TemporaryFile() as file:
        documents = FilingDocuments(file)
        for i in range(3):
            with pytest.raises(ProviderResponseTooLargeError) as captured:
                await client.get("https://example.com/filing")
            documents[str(i)] = captured.value
        for error in documents.values():
            assert isinstance(error, ProviderResponseTooLargeError)
            assert error.__traceback__ is error.__cause__ is error.__context__ is None
            assert "while streaming" in str(error)
        assert file.tell() == 0
    await client.close()


async def test_rejected_status_preserves_retry_identity_without_retaining_body():
    import httpx
    import pytest

    from quant_research.adapters.http import RateLimitedHttpClient

    client = RateLimitedHttpClient(
        1000,
        allowed_origins=frozenset({"https://example.com"}),
        max_response_bytes=1024 * 1024,
        retry_attempts=1,
    )
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(403, content=b"x" * 524288))
    )
    with TemporaryFile() as file:
        documents = FilingDocuments(file)
        for i in range(4):
            with pytest.raises(httpx.HTTPStatusError) as captured:
                await client.get("https://example.com/filing")
            message = str(captured.value)
            documents[str(i)] = captured.value
            error = documents[str(i)]
            assert error.response.status_code == 403
            assert str(error.request.url) == "https://example.com/filing"
            assert str(error) == message
            assert error.response.content == b""
        assert file.tell() == 0
    await client.close()
