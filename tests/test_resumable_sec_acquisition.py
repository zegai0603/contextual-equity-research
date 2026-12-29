from datetime import timedelta

import pytest
from sqlalchemy import select

from quant_research.adapters.sec import issuer_filing_manifest
from quant_research.db.models import DeadLetter, FundamentalSnapshot
from quant_research.services.sec_filing_evidence import retained_issuer_filing_evidence
from tests.test_fundamental_manifest_recovery import (
    refresh as refresh,
)
from tests.test_fundamental_manifest_recovery import (
    selected_body_refresh as selected_body_refresh,
)
from tests.test_sec_filing_evidence import _clock_headers


@pytest.fixture
def large_issuer(refresh, selected_body_refresh):
    state = selected_body_refresh
    recent = state.submissions["filings"]["recent"]
    recent.update(
        {
            "accessionNumber": [f"0000123456-26-{i:06d}" for i in range(1001, 1116)],
            "form": ["10-Q"] + ["8-K"] * 114,
            "acceptanceDateTime": [
                (state.observed - timedelta(days=10) + timedelta(minutes=i)).isoformat()
                for i in range(115)
            ],
            "primaryDocument": [f"document{i}.htm" for i in range(115)],
        }
    )
    manifest = issuer_filing_manifest(
        state.submissions, refresh.security.cik, state.observed, max_filings=None
    )
    state.headers = _clock_headers(refresh.security, manifest, state.observed)
    return state


def latest(session):
    return session.scalar(select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc()))


@pytest.mark.parametrize("stage", ["get_filing_index_header", "get_primary_filing"])
def test_child_acquisition_deadline_retains_proven_progress(
    session, refresh, large_issuer, monkeypatch, stage
):
    import asyncio

    from quant_research.orchestration import fundamental_assets

    source = fundamental_assets.SecCompanyFactsSource
    original = getattr(source, stage)
    calls = 0
    expired = False
    cancelled = False

    def clock():
        return 750 if expired else 749.99 if calls else 0

    async def acquire(self, cik, filing):
        nonlocal calls, expired, cancelled
        calls += 1
        if calls == 2:
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                expired = True
        return await original(self, cik, filing)

    monkeypatch.setattr(fundamental_assets, "monotonic", clock)
    monkeypatch.setattr(source, stage, acquire)
    first = refresh.run(bounded=True)
    assert cancelled
    assert first["source_fetch_failures"] == 0
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    manifest = latest(session).metrics["sec_filing_evidence_manifest"]
    assert not manifest["complete"]
    assert manifest["clock_sources"]
    if stage == "get_primary_filing":
        assert sum(row["status"] == "persisted" for row in manifest["documents"]) == 1
    failure = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert failure.exception_message.startswith("filing_acquisition_pending:")


def test_large_manifest_resumes_only_missing_evidence_and_closes_incident(
    session, refresh, large_issuer
):
    state = large_issuer
    first = refresh.run(bounded=True)
    manifest = latest(session).metrics["sec_filing_evidence_manifest"]
    assert manifest["complete"] is False
    assert manifest["incomplete_reason"] == "filing_acquisition_pending:15"
    assert len(manifest["listed_accessions"]) == len(manifest["documents"]) == 115
    assert len(manifest["clock_sources"]) == 100
    assert sum(row["status"] == "persisted" for row in manifest["documents"]) == 100
    assert len(state.header_calls) == len(state.body_calls) == 100
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    assert first["source_fetch_failures"] == 0
    assert first["filing_evidence_incomplete"] == 1
    assert session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None))) is not None

    second = refresh.run(bounded=True)
    manifest = latest(session).metrics["sec_filing_evidence_manifest"]
    assert manifest["complete"] is True
    assert len(manifest["clock_sources"]) == len(manifest["documents"]) == 115
    assert len(state.header_calls) == len(state.body_calls) == 115
    assert second["retry_security_ids"] == []
    assert session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None))) is None


def test_expired_acquisition_budget_preserves_membership_without_loading_retained_bodies(
    session, refresh, large_issuer, monkeypatch
):
    state = large_issuer
    refresh.run(bounded=True)
    saved = latest(session).metrics["sec_filing_evidence_manifest"]
    current = issuer_filing_manifest(
        state.submissions, refresh.security.cik, state.observed, max_filings=None
    )

    def forbidden(*args):
        raise AssertionError("expired pass must not start another retained-object read")

    monkeypatch.setattr(state.store, "get_immutable", forbidden)
    headers, bodies = retained_issuer_filing_evidence(
        session, state.store, refresh.security, current, deadline=0
    )
    assert not headers and not bodies
    assert len(saved["listed_accessions"]) == 115
    assert saved["complete"] is False


def test_authentication_failure_stays_actionable_alongside_planned_acquisition(
    session, refresh, large_issuer
):
    large_issuer.body_metadata = {"issuer_cik": "0000999999"}
    result = refresh.run(bounded=True)
    assert result["source_fetch_failures"] == 1
    assert result["retry_security_ids"] == [str(refresh.security.id)]
    assert result["filing_evidence_incomplete"] == 1
    failure = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert failure.exception_message.startswith("filing_body_authentication:")


def test_clock_gap_does_not_defer_unfinished_known_acquisition(
    session, refresh, large_issuer, monkeypatch
):
    from quant_research.adapters.sec import SecCurrentFilingsError
    from quant_research.orchestration import fundamental_assets

    source = fundamental_assets.SecCompanyFactsSource
    original = source.get_filing_index_header
    unknown = next(iter(large_issuer.headers))

    async def header(self, cik, filing):
        if filing.accession == unknown:
            raise SecCurrentFilingsError("filing_public_availability_unresolved", unknown)
        return await original(self, cik, filing)

    monkeypatch.setattr(source, "get_filing_index_header", header)
    first = refresh.run(bounded=True)
    assert first["source_fetch_failures"] == 0
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    failure = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert failure.exception_message.startswith("filing_acquisition_pending:")
    second = refresh.run(bounded=True)
    assert second["source_fetch_failures"] == 0
    assert second["retry_security_ids"] == []
    assert failure.exception_message.startswith("filing_public_availability_unresolved:")
    assert len(large_issuer.body_calls) == 114


def test_retained_empty_text_gap_keeps_pending_work_owned_until_known_acquisition_finishes(
    session, refresh, large_issuer, monkeypatch
):
    from quant_research.orchestration import fundamental_assets

    source = fundamental_assets.SecCompanyFactsSource
    original = source.get_primary_filing
    empty = next(iter(large_issuer.headers))

    async def body(self, cik, filing):
        raw = await original(self, cik, filing)
        return (
            raw.model_copy(update={"raw_bytes": b"<html></html>"})
            if filing.accession == empty
            else raw
        )

    monkeypatch.setattr(source, "get_primary_filing", body)
    first = refresh.run(bounded=True)
    assert first["source_fetch_failures"] == 0
    assert first["filing_text_extraction_limitations"] == 1
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    failure = session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None)))
    assert failure.exception_message.startswith("filing_acquisition_pending:")
    second = refresh.run(bounded=True)
    assert second["source_fetch_failures"] == 0
    assert second["retry_security_ids"] == []
    assert failure.exception_message.startswith("filing_text_extraction_unavailable:")
    assert (
        sum(
            row["status"] == "persisted"
            for row in latest(session).metrics["sec_filing_evidence_manifest"]["documents"]
        )
        == 114
    )


@pytest.mark.parametrize(
    "change", ["header_bytes", "body_bytes", "primary_path", "api_clock", "manifest_hash"]
)
def test_retained_progress_rejects_changed_identity_or_corrupt_evidence(
    session, refresh, large_issuer, change
):
    state = large_issuer
    refresh.run(bounded=True)
    snapshot = latest(session)
    saved = snapshot.metrics["sec_filing_evidence_manifest"]
    first = saved["documents"][0]
    accession = first["accession"]
    if change == "header_bytes":
        state.store.objects[saved["clock_sources"][accession]["object_key"]] = b"corrupt"
    elif change == "body_bytes":
        state.store.objects[first["object_key"]] = b"corrupt"
    elif change == "primary_path":
        state.submissions["filings"]["recent"]["primaryDocument"][0] = "changed.htm"
    elif change == "api_clock":
        state.submissions["filings"]["recent"]["acceptanceDateTime"][0] = (
            state.observed - timedelta(days=10, seconds=1)
        ).isoformat()
    else:
        snapshot = FundamentalSnapshot(
            security_id=snapshot.security_id,
            as_of=snapshot.as_of + timedelta(seconds=1),
            period_end=snapshot.period_end,
            fiscal_period=snapshot.fiscal_period,
            calculation_version=snapshot.calculation_version,
            metrics=snapshot.metrics
            | {"sec_filing_evidence_manifest": saved | {"manifest_hash": "invalid"}},
            source_document_ids=snapshot.source_document_ids,
        )
        session.add(snapshot)
        session.flush()
    current = issuer_filing_manifest(
        state.submissions, refresh.security.cik, snapshot.as_of, max_filings=None
    )
    headers, bodies = retained_issuer_filing_evidence(
        session, state.store, refresh.security, current
    )
    if change == "manifest_hash":
        # A corrupt newer receipt cannot hide separately valid immutable older proof.
        assert accession in headers and accession in bodies
        return
    assert accession not in bodies
    if change in {"header_bytes", "api_clock"}:
        assert accession not in headers
    else:
        assert accession in headers


def test_default_manifest_limit_is_preserved_for_nonresumable_callers(refresh, large_issuer):
    manifest = issuer_filing_manifest(
        large_issuer.submissions, refresh.security.cik, large_issuer.observed
    )
    assert manifest.metadata_complete is False
    assert manifest.incomplete_reason == "filing_manifest_exceeds_budget:115>100"


def test_partial_header_failure_does_not_discard_verified_progress(
    session, refresh, large_issuer, monkeypatch
):
    from quant_research.orchestration import fundamental_assets

    state = large_issuer
    source = fundamental_assets.SecCompanyFactsSource
    original = source.get_filing_index_header
    broken = next(iter(state.headers))

    async def header(self, cik, filing):
        if filing.accession == broken:
            raise RuntimeError("transient header outage")
        return await original(self, cik, filing)

    monkeypatch.setattr(source, "get_filing_index_header", header)
    first = refresh.run(bounded=True)
    saved = latest(session).metrics["sec_filing_evidence_manifest"]
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    assert len(saved["clock_sources"]) == 99
    assert saved["complete"] is False
    monkeypatch.setattr(source, "get_filing_index_header", original)
    refresh.run(bounded=True)
    assert latest(session).metrics["sec_filing_evidence_manifest"]["complete"] is True
    assert len(state.body_calls) == 115


def test_newly_listed_filing_is_required_during_resume(session, refresh, large_issuer):
    state = large_issuer
    refresh.run(bounded=True)
    recent = state.submissions["filings"]["recent"]
    for key, value in {
        "accessionNumber": "0000123456-26-009999",
        "form": "8-K",
        "acceptanceDateTime": (state.observed - timedelta(days=1)).isoformat(),
        "primaryDocument": "new.htm",
    }.items():
        recent[key].append(value)
    current = issuer_filing_manifest(
        state.submissions, refresh.security.cik, state.observed, max_filings=None
    )
    state.headers = _clock_headers(refresh.security, current, state.observed)
    refresh.run(bounded=True)
    saved = latest(session).metrics["sec_filing_evidence_manifest"]
    assert saved["complete"] is True
    assert len(saved["documents"]) == len(saved["clock_sources"]) == 116
    assert len(state.header_calls) == len(state.body_calls) == 116


def test_expired_acquisition_budget_persists_all_membership_and_resumes(
    session, refresh, large_issuer, monkeypatch
):
    from quant_research.orchestration import fundamental_assets
    from quant_research.services import sec_filing_evidence

    state = large_issuer
    monkeypatch.setattr(fundamental_assets, "monotonic", lambda: 800 if state.body_calls else 0)
    monkeypatch.setattr(sec_filing_evidence, "monotonic", fundamental_assets.monotonic)
    first = refresh.run(bounded=True)
    saved = latest(session).metrics["sec_filing_evidence_manifest"]
    assert first["retry_security_ids"] == [str(refresh.security.id)]
    assert not saved["complete"] and len(saved["listed_accessions"]) == 115
    assert sum(row["status"] == "persisted" for row in saved["documents"]) == 1
    monkeypatch.setattr(fundamental_assets, "monotonic", lambda: 0)
    monkeypatch.setattr(sec_filing_evidence, "monotonic", fundamental_assets.monotonic)
    for _ in range(2):
        refresh.run(bounded=True)
    assert latest(session).metrics["sec_filing_evidence_manifest"]["complete"]
    assert len(state.body_calls) == 115


def test_archive_headers_and_bodies_do_not_accumulate_live_responses(
    refresh, large_issuer, monkeypatch
):
    import weakref

    from quant_research.orchestration import fundamental_assets

    source = fundamental_assets.SecCompanyFactsSource
    header = source.get_filing_index_header
    body = source.get_primary_filing
    live = []

    async def fetch(method, self, cik, filing):
        # Retained transport results must be released as the next request starts.
        assert sum(reference() is not None for reference in live) <= 2
        document = (await method(self, cik, filing)).model_copy()
        live.append(weakref.ref(document))
        return document

    async def fetch_header(self, cik, filing):
        return await fetch(header, self, cik, filing)

    async def fetch_body(self, cik, filing):
        return await fetch(body, self, cik, filing)

    monkeypatch.setattr(source, "get_filing_index_header", fetch_header)
    monkeypatch.setattr(source, "get_primary_filing", fetch_body)
    refresh.run(bounded=True)
    assert len(live) == 200
