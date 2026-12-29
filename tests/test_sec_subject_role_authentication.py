"""Genuine subject headers; API, bodies and workflow delivery are mechanism fixtures."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import Request, Response
from sqlalchemy import select

from quant_research.adapters.sec import (
    SecCompanyFactsSource,
    SecIssuerFiling,
    issuer_filing_manifest,
    reconciled_sec_acceptance_clock,
    sec_acceptance_header_source_failure,
    sec_submission_header,
)
from quant_research.db.models import DeadLetter, FundamentalSnapshot, Security, WorkflowRun
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.orchestration import fundamental_assets
from quant_research.services.research_recovery import research_session_from_context
from quant_research.services.sec_filing_evidence import (
    persist_issuer_filing_manifest,
    retained_issuer_filing_evidence,
)
from quant_research.storage import MemoryObjectStore
from tests.test_fundamental_manifest_recovery import refresh as refresh
from tests.test_fundamental_manifest_recovery import selected_body_refresh as selected_body_refresh
from tests.test_sec_filing_evidence import _clock_headers

FIXTURE = Path(__file__).parent / "fixtures/sec_subject_roles"
RECEIPTS = {
    row["ticker"]: row for row in json.loads((FIXTURE / "receipt.json").read_text())["documents"]
}
SUBJECTS = ["ABVX", "LEGN", "ETD"]


def _original(ticker):
    row = RECEIPTS[ticker]
    body = (FIXTURE / row["artifact"]).read_bytes()
    assert sha256(body).hexdigest() == row["sha256"] and row["http_status"] == 200
    header = sec_submission_header(body)
    assert header is not None
    # Deliberately distinct synthetic API input; the source's header clock is unchanged.
    api = header.accepted_at + timedelta(hours=4)
    filing = SecIssuerFiling(row["accession"], row["form"], api, "subject.htm", api.isoformat())
    observed = datetime.fromisoformat(row["verified_at"])
    raw = RawDocument(
        provider_id=filing.accession,
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=row["source_url"],
        title=f"Original {ticker} subject header",
        raw_bytes=body,
        content_type=row["content_type"],
        published_at=header.accepted_at,
        effective_at=header.accepted_at,
        first_seen_at=observed,
        retrieved_at=observed,
        provider_metadata={
            "authenticated_origin": "https://www.sec.gov",
            "issuer_cik": row["expected_cik"],
            "accession": filing.accession,
            "form": filing.form,
        },
    )
    return filing, raw


def _clock(ticker, filing, raw, **kwargs):
    return reconciled_sec_acceptance_clock(
        filing.accepted_at,
        sec_submission_header(raw.raw_bytes),
        accession=filing.accession,
        cik=RECEIPTS[ticker]["expected_cik"],
        form=filing.form,
        **kwargs,
    )


async def _adapter(ticker, filing, raw):
    calls = []

    async def get(url, **kwargs):
        assert url == RECEIPTS[ticker]["source_url"]  # No fallback or live source access.
        calls.append(url)
        return Response(
            200,
            content=raw.raw_bytes,
            headers={"content-type": raw.content_type},
            request=Request("GET", url),
        )

    source = SimpleNamespace(client=SimpleNamespace(get=get), _public_release_indexes={})
    actual = await SecCompanyFactsSource.get_filing_index_header(
        source, RECEIPTS[ticker]["expected_cik"], filing
    )
    assert len(calls) == 1
    return actual


@pytest.mark.asyncio
@pytest.mark.parametrize("ticker", SUBJECTS)
async def test_original_subject_header_authenticates(ticker):
    filing, original = _original(ticker)
    actual = await _adapter(ticker, filing, original)
    assert actual.raw_bytes == original.raw_bytes
    assert (
        sec_acceptance_header_source_failure(actual, accession=filing.accession, form=filing.form)
        is None
    )
    clock = _clock(ticker, filing, actual)
    assert clock.accepted_at == clock.public_available_at == original.effective_at
    assert clock.api_accepted_at == filing.accepted_at != clock.accepted_at
    assert actual.published_at == actual.effective_at == original.effective_at


@pytest.mark.parametrize("ticker", SUBJECTS)
@pytest.mark.parametrize(
    "damage",
    [
        "issuer",
        "accession",
        "form",
        "no_subject",
        "filer",
        "filed_by",
        "outside_header",
        "private",
        "naive",
    ],
)
def test_original_subject_identity_and_clock_negatives(ticker, damage):
    filing, raw = _original(ticker)
    body = raw.raw_bytes
    target = RECEIPTS[ticker]["expected_cik"].encode()
    if damage in {"issuer", "no_subject", "filer", "filed_by", "outside_header"}:
        body = body.replace(b"<CIK>" + target, b"<CIK>0000000001", 1)
        if damage == "no_subject":
            body = body.replace(b"SUBJECT-COMPANY", b"UNKNOWN-COMPANY")
        elif damage in {"filer", "filed_by"}:
            role = b"FILER" if damage == "filer" else b"FILED-BY"
            addition = b"<" + role + b"><CIK>" + target + b"</CIK></" + role + b">"
            body = body.replace(b"</SEC-HEADER>", addition + b"</SEC-HEADER>")
        elif damage == "outside_header":
            body += (
                b"<DOCUMENT><SUBJECT-COMPANY><CIK>"
                + target
                + b"</CIK></SUBJECT-COMPANY></DOCUMENT>"
            )
    elif damage == "accession":
        body = body.replace(filing.accession.encode(), b"0000000001-26-000001")
    elif damage == "form":
        body = body.replace(b"<TYPE>" + filing.form.encode(), b"<TYPE>10-K")
    elif damage == "private":
        body = body.replace(b"</SEC-HEADER>", b"<PRIVATE-TO-PUBLIC>\n</SEC-HEADER>")
    elif damage == "naive":
        filing = replace(filing, accepted_at=filing.accepted_at.replace(tzinfo=None))
    assert _clock(ticker, filing, raw.model_copy(update={"raw_bytes": body})) is None


@pytest.mark.parametrize("ticker", SUBJECTS)
def test_exact_form_amendment_preserves_subject_role(ticker):
    filing, raw = _original(ticker)
    form = filing.form + "/A"
    body = raw.raw_bytes.replace(b"<TYPE>" + filing.form.encode(), b"<TYPE>" + form.encode())
    filing = replace(filing, form=form)
    changed = raw.model_copy(update={"raw_bytes": body})
    assert _clock(ticker, filing, changed) is not None
    header = sec_submission_header(body)
    assert (
        reconciled_sec_acceptance_clock(
            filing.accepted_at,
            header,
            accession=filing.accession,
            cik=header.filed_by_ciks[0],
            form=form,
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("ticker", ["SBLK", "BCE"])
async def test_original_related_filing_keeps_subject_and_filed_by_distinct(ticker):
    filing, raw = _original(ticker)
    actual = await _adapter(ticker, filing, raw)
    assert actual.raw_bytes == raw.raw_bytes
    header = sec_submission_header(raw.raw_bytes)
    assert len(header.subject_company_ciks) == len(header.filed_by_ciks) == 1
    assert header.subject_company_ciks != header.filed_by_ciks
    for cik in (*header.subject_company_ciks, *header.filed_by_ciks):
        assert (
            reconciled_sec_acceptance_clock(
                filing.accepted_at, header, accession=filing.accession, cik=cik, form=filing.form
            )
            is not None
        )
    assert (
        sec_acceptance_header_source_failure(actual, accession=filing.accession, form=filing.form)
        is None
    )


@pytest.mark.parametrize("ticker", ["SBLK", "BCE"])
@pytest.mark.parametrize(
    "damage",
    [
        "third_issuer",
        "removed_filed_by",
        "wrong_form",
        "wrong_accession",
        "ambiguous_subject",
        "ambiguous_filed_by",
        "unknown_role",
        "outside_header",
        "private",
        "naive",
    ],
)
def test_related_filing_role_and_clock_failures(ticker, damage):
    filing, raw = _original(ticker)
    header = sec_submission_header(raw.raw_bytes)
    cik = RECEIPTS[ticker]["expected_cik"]
    if damage == "third_issuer":
        cik = "0000000001"
    elif damage == "removed_filed_by":
        header = replace(header, filed_by_ciks=())
    elif damage == "wrong_form":
        filing = replace(filing, form="10-K")
    elif damage == "wrong_accession":
        filing = replace(filing, accession="0000000001-26-000001")
    elif damage == "ambiguous_subject":
        header = replace(header, subject_company_ciks=header.subject_company_ciks + ("0000000001",))
    elif damage == "ambiguous_filed_by":
        header = replace(header, filed_by_ciks=header.filed_by_ciks + ("0000000001",))
    elif damage == "unknown_role":
        header = replace(header, filed_by_ciks=(), filer_ciks=(cik,))
    elif damage == "outside_header":
        body = raw.raw_bytes.replace(b"FILED-BY", b"OTHER-ROLE")
        body += b"<DOCUMENT><FILED-BY><CIK>" + cik.encode() + b"</FILED-BY></DOCUMENT>"
        header = sec_submission_header(body)
    elif damage == "private":
        header = replace(header, private_to_public=True)
    elif damage == "naive":
        filing = replace(filing, accepted_at=filing.accepted_at.replace(tzinfo=None))
    assert (
        reconciled_sec_acceptance_clock(
            filing.accepted_at, header, accession=filing.accession, cik=cik, form=filing.form
        )
        is None
    )


@pytest.mark.parametrize("form", ["DFAN14A", "F-X"])
def test_related_filing_cannot_be_parent_financial_authority(form):
    from quant_research.processing.companyfacts.parent_earnings import (
        _primary_parent_common_earnings,
    )
    from tests.test_ma_parent_earnings import originals

    facts, cutoff, documents = {"cik": "0001141391"}, datetime.now(UTC), originals()
    related = [
        raw.model_copy(update={"provider_metadata": raw.provider_metadata | {"form": form}})
        for raw in documents
    ]
    assert _primary_parent_common_earnings(facts, cutoff, related) == {
        "status": "unsupported",
        "reason": "missing_source_attributed_common_earnings_periods",
    }


@pytest.mark.parametrize("ticker", ["SBLK", "BCE"])
def test_related_filing_subject_does_not_require_a_filing_agent(ticker):
    filing, raw = _original(ticker)
    header = sec_submission_header(raw.raw_bytes)
    header = replace(header, filed_by_ciks=())
    assert (
        reconciled_sec_acceptance_clock(
            filing.accepted_at,
            header,
            accession=filing.accession,
            cik=header.subject_company_ciks[0],
            form=filing.form,
        )
        is not None
    )


@pytest.mark.parametrize("ticker", ["SBLK", "BCE"])
def test_related_filing_keeps_original_public_clock_at_manifest_cutoff(ticker):
    filing, raw = _original(ticker)
    clock = _clock(ticker, filing, raw)
    assert clock is not None
    manifest = issuer_filing_manifest(
        _submissions(ticker, filing, raw),
        RECEIPTS[ticker]["expected_cik"],
        clock.public_available_at - timedelta(seconds=1),
        acceptance_overrides={filing.accession: clock.accepted_at},
        public_availability_overrides={filing.accession: clock.public_available_at},
    )
    assert all(item.accession != filing.accession for item in manifest.filings)


def _submissions(ticker, filing, raw):
    periodic = RECEIPTS[ticker]["expected_cik"] + "-26-000001"
    return {
        "cik": RECEIPTS[ticker]["expected_cik"],
        "filings": {
            "recent": {
                "accessionNumber": [periodic, filing.accession],
                "form": ["10-Q", filing.form],
                "acceptanceDateTime": [
                    (raw.effective_at - timedelta(days=30)).isoformat(),
                    filing.api_accepted_at,
                ],
                "primaryDocument": ["quarter.htm", filing.primary_document],
            }
        },
    }


@pytest.mark.parametrize("ticker", SUBJECTS)
def test_failed_subject_checkpoint_retries_through_real_collector_and_retained_readback(
    session,
    refresh,
    selected_body_refresh,
    monkeypatch,
    ticker,
):
    """Real source auth/collector/manifest; synthetic API, bodies and normalized finance."""
    import quant_research.adapters.sec as adapter

    filing, raw = _original(ticker)
    refresh.security.cik = RECEIPTS[ticker]["expected_cik"]
    session.commit()
    state = selected_body_refresh
    state.submissions.clear()
    state.submissions.update(_submissions(ticker, filing, raw))
    clock = _clock(ticker, filing, raw)
    cutoff = datetime.now(UTC)
    manifest = issuer_filing_manifest(
        state.submissions,
        refresh.security.cik,
        cutoff,
        acceptance_overrides={filing.accession: clock.accepted_at},
        public_availability_overrides={filing.accession: clock.public_available_at},
    )
    state.headers = _clock_headers(refresh.security, manifest, cutoff)
    source = fundamental_assets.SecCompanyFactsSource
    existing_fetch = source.get_filing_index_header

    async def original_fetch(self, cik, item):
        if item.accession != filing.accession:
            return await existing_fetch(self, cik, item)
        state.header_calls.append(item.accession)
        return await _adapter(ticker, item, raw)

    monkeypatch.setattr(source, "get_filing_index_header", original_fetch)
    actual_clock = adapter.reconciled_sec_acceptance_clock

    def old_rule(api, header, **kwargs):
        # Exact earlier behavior for the demonstrated forms, not a passing stub.
        if header is not None and header.form.removesuffix("/A") in {"F-6EF", "DFRN14A"}:
            return None
        return actual_clock(api, header, **kwargs)

    with monkeypatch.context() as old:
        old.setattr(adapter, "reconciled_sec_acceptance_clock", old_rule)
        failed = refresh.run(bounded=True)
    before = session.scalar(select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc()))
    saved = deepcopy(before.metrics["sec_filing_evidence_manifest"])
    assert failed["source_fetch_failures"] == 1
    assert failed["retry_security_ids"] == [str(refresh.security.id)]
    assert saved["complete"] is False and "unresolved_filings" in saved["incomplete_reason"]
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=before.as_of,
            finished_at=datetime.now(UTC),
            status="blocked",
            metrics=failed
            | {"research_session": research_session_from_context(object()).isoformat()},
        )
    )
    session.commit()
    repaired = refresh.run(bounded=True)
    after = session.scalar(select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc()))
    payload = after.metrics["sec_filing_evidence_manifest"]
    assert repaired["filing_manifest_retries_at_start"] == 1
    assert repaired["source_fetch_failures"] == 0 and repaired["retry_security_ids"] == []
    assert payload["complete"] is True
    assert payload["listed_accessions"] == saved["listed_accessions"]
    assert before.metrics["sec_filing_evidence_manifest"] == saved
    assert payload["clock_sources"][filing.accession]["sha256"] == sha256(raw.raw_bytes).hexdigest()
    assert payload["clock_sources"][filing.accession]["accepted_at"] == raw.effective_at.isoformat()
    assert payload["clock_sources"][filing.accession]["api_accepted_at"] == filing.api_accepted_at
    assert state.header_calls.count(filing.accession) == 2
    assert [item.accession for item in state.body_calls].count(filing.accession) == 1
    assert session.scalar(select(DeadLetter).where(DeadLetter.resolved_at.is_(None))) is None
    current = replace(manifest, cutoff=after.as_of + timedelta(seconds=1))
    retained, bodies = retained_issuer_filing_evidence(
        session, state.store, refresh.security, current
    )
    assert retained[filing.accession].raw_bytes == raw.raw_bytes
    assert retained[filing.accession].effective_at == raw.effective_at
    assert bodies[filing.accession].effective_at == raw.effective_at


async def _body(cik, filing):
    async def get(url, **kwargs):
        return Response(
            200,
            text=f"<html><p>Synthetic required body {filing.accession}.</p></html>",
            headers={"content-type": "text/html"},
        )

    return await SecCompanyFactsSource.get_primary_filing(
        SimpleNamespace(client=SimpleNamespace(get=get), _filing_body_maximum_response_bytes=10000),
        cik,
        filing,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    ["none", "api", "header", "source", "member", "body_issuer", "header_hash", "body_hash"],
)
async def test_original_subject_role_does_not_replace_manifest_authentication(session, damage):
    filing, raw = _original("ABVX")
    security = session.scalar(select(Security))
    security.cik = RECEIPTS["ABVX"]["expected_cik"]
    cutoff = datetime.now(UTC)
    clock = _clock("ABVX", filing, raw)
    manifest = issuer_filing_manifest(
        _submissions("ABVX", filing, raw),
        security.cik,
        cutoff,
        acceptance_overrides={filing.accession: clock.accepted_at},
        public_availability_overrides={filing.accession: clock.public_available_at},
    )
    headers = _clock_headers(security, manifest, cutoff)
    headers[filing.accession] = raw
    bodies = {item.accession: await _body(security.cik, item) for item in manifest.filings}
    if damage == "api":
        manifest = replace(
            manifest,
            clock_candidates=tuple(
                replace(item, api_accepted_at=None) if item.accession == filing.accession else item
                for item in manifest.clock_candidates
            ),
        )
    elif damage == "header":
        headers.pop(filing.accession)
    elif damage == "source":
        headers[filing.accession] = raw.model_copy(
            update={"canonical_url": "https://example.com/header"}
        )
    elif damage == "member":
        bodies.pop(
            next(item.accession for item in manifest.filings if item.accession != filing.accession)
        )
    elif damage == "body_issuer":
        bodies[filing.accession] = bodies[filing.accession].model_copy(
            update={
                "provider_metadata": bodies[filing.accession].provider_metadata
                | {"issuer_cik": "0000000001"}
            }
        )
    store = MemoryObjectStore()
    payload = persist_issuer_filing_manifest(
        session, store, security, manifest, bodies, clock_headers=headers
    )
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=cutoff,
            fiscal_period="mechanism-fixture",
            period_end=cutoff.date(),
            source_document_ids=[],
            metrics={"sec_filing_evidence_manifest": payload},
            calculation_version="fixture",
        )
    )
    session.commit()
    if damage in {"header_hash", "body_hash"}:
        if damage == "header_hash":
            key = payload["clock_sources"][filing.accession]["object_key"]
        else:
            entry = next(
                row for row in payload["documents"] if row["accession"] == filing.accession
            )
            key = entry["object_key"]
        store.objects[key] += b"corrupted immutable mechanism fixture"
    assert payload["complete"] is (damage in {"none", "header_hash", "body_hash"})
    retained, reused = retained_issuer_filing_evidence(
        session, store, security, replace(manifest, cutoff=datetime.now(UTC))
    )
    if damage == "none":
        assert retained[filing.accession].raw_bytes == raw.raw_bytes
        assert set(reused) == {item.accession for item in manifest.filings}
    elif damage in {"header_hash", "body_hash"}:
        assert filing.accession not in reused
        if damage == "header_hash":
            assert filing.accession not in retained
