from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import respx
from httpx import Response
from pypdf.errors import LimitReachedError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.adapters.sec import (
    SecCompanyFactsSource,
    SecHistoricalFiling,
    SecIssuerFilingManifest,
    issuer_filing_manifest,
)
from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import NormalizedDocument, RawDocument
from quant_research.processing.normalize import normalize_document
from quant_research.services import pipeline_documents
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.pipeline_documents import (
    NORMALIZATION_PROOF_METADATA_KEY,
    DocumentIngestor,
)
from quant_research.services.sec_evidence_resolution import MAX_CLAIM_OCCURRENCES
from quant_research.services.sec_filing_evidence import (
    manifest_entry_authentication_failure,
    persist_issuer_filing_manifest,
)
from quant_research.storage import MemoryObjectStore


def _submissions(as_of: datetime) -> dict[str, object]:
    return {
        "cik": "0000123456",
        "filings": {
            "recent": {
                "accessionNumber": [
                    "0000123456-26-000002",
                    "0000123456-26-000001",
                ],
                "form": ["8-K", "10-Q"],
                "acceptanceDateTime": [
                    (as_of - timedelta(days=2)).isoformat(),
                    (as_of - timedelta(days=10)).isoformat(),
                ],
                "primaryDocument": ["event.htm", "quarterly.htm"],
            }
        },
    }


def _clock_headers(
    security: Security, manifest: SecIssuerFilingManifest, observed_at: datetime
) -> dict[str, RawDocument]:
    assert security.cik is not None
    return {
        filing.accession: RawDocument(
            provider_id=filing.accession,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=(
                f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
                f"{filing.accession.replace('-', '')}/{filing.accession}-index-headers.html"
            ),
            title=f"SEC index header {filing.accession}",
            raw_bytes=(
                "<SEC-HEADER>\n"
                f"<ACCEPTANCE-DATETIME>{filing.accepted_at.astimezone(ZoneInfo('America/New_York')).strftime('%Y%m%d%H%M%S')}\n"
                f"ACCESSION NUMBER: {filing.accession}\n"
                f"CONFORMED SUBMISSION TYPE: {filing.form}\n"
                "FILER:\n\tCOMPANY DATA:\n"
                f"\t\tCENTRAL INDEX KEY: {security.cik}\n"
                "</SEC-HEADER>\n"
            ).encode(),
            content_type="text/html",
            published_at=filing.accepted_at,
            effective_at=filing.accepted_at,
            first_seen_at=observed_at,
            retrieved_at=observed_at,
            provider_metadata={
                "authenticated_origin": "https://www.sec.gov",
                "accession": filing.accession,
                "form": filing.form,
                "issuer_cik": security.cik,
            },
        )
        for filing in manifest.filings
    }


def _documents_by_id(session: Session) -> dict[str, Document]:
    return {str(document.id): document for document in session.scalars(select(Document))}


def test_sec_submission_normalization_keeps_textual_exhibits_and_drops_binary_payloads() -> None:
    as_of = datetime(2024, 4, 3, tzinfo=UTC)
    raw = RawDocument(
        provider_id="0001448397-24-017470",
        source_name="sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        canonical_url=(
            "https://www.sec.gov/Archives/edgar/data/1448397/"
            "000114036124017470/0001140361-24-017470.txt"
        ),
        title="SEC 20-F 0001140361-24-017470",
        raw_bytes=(
            b"<SEC-DOCUMENT>fixture\n"
            b"<DOCUMENT><TYPE>20-F\n<TEXT><html><body><p>Main filing text.</p>"
            b"</body></html></TEXT></DOCUMENT>"
            b"<DOCUMENT><TYPE>GRAPHIC\n<TEXT><GRAPHIC>BINARY-SENTINEL"
            b"</GRAPHIC></TEXT></DOCUMENT>"
            b"<DOCUMENT><TYPE>EX-99.1\n<TEXT><html><body><p>Guidance exhibit."
            b"</p></body></html></TEXT></DOCUMENT>"
        ),
        content_type="text/plain",
        published_at=as_of,
        first_seen_at=as_of,
        retrieved_at=as_of,
        effective_at=as_of,
    )

    normalized = normalize_document(raw)

    assert normalized.text == "Main filing text.\n\nGuidance exhibit."
    assert "BINARY-SENTINEL" not in normalized.text
    assert normalized.sha256


def test_manifest_rejects_ambiguous_primary_document_paths() -> None:
    as_of = datetime.now(UTC)
    submissions = _submissions(as_of)
    filings = submissions["filings"]
    assert isinstance(filings, dict)
    recent = filings["recent"]
    assert isinstance(recent, dict)
    recent["primaryDocument"] = ["event.htm?redirect=1", "quarterly.htm"]

    manifest = issuer_filing_manifest(submissions, "0000123456", as_of)

    assert manifest.metadata_complete is False
    assert manifest.incomplete_reason == "invalid_filing_metadata:0000123456-26-000002"


@respx.mock
async def test_historical_master_index_and_submission_acceptance_are_authenticated() -> None:
    index_url = "https://www.sec.gov/Archives/edgar/full-index/2023/QTR4/master.idx"
    archive_path = "edgar/data/123456/0000123456-23-000001.txt"
    respx.get(index_url).mock(
        return_value=Response(
            200,
            text=(
                "CIK|Company Name|Form Type|Date Filed|Filename\n"
                "-----------------------------------------------\n"
                f"123456|Test Corp|10-K|2023-12-29|{archive_path}\n"
            ),
        )
    )
    respx.get(f"https://www.sec.gov/Archives/{archive_path}").mock(
        return_value=Response(
            200,
            content=(
                b"<SEC-HEADER>\n<ACCEPTANCE-DATETIME>20231228180000\n"
                b"ACCESSION NUMBER: 0000123456-23-000001\n"
                b"CONFORMED SUBMISSION TYPE: 10-K\n"
                b"FILER:\n\tCOMPANY DATA:\n\t\tCENTRAL INDEX KEY: 0000123456\n"
                b"</SEC-HEADER>\n"
                b"Test Corp reported revenue of $100 million."
            ),
        )
    )
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        rows = await source.get_quarterly_filing_index(2023, 4)
        filing = await source.get_indexed_filing(rows[0])
    finally:
        await source.client.close()

    assert rows == (
        SecHistoricalFiling(
            cik="0000123456",
            company_name="Test Corp",
            form="10-K",
            filed_date=date(2023, 12, 29),
            archive_path=archive_path,
        ),
    )
    assert rows[0].accession == "0000123456-23-000001"
    assert filing.published_at == datetime(2023, 12, 28, 23, tzinfo=UTC)
    assert filing.first_seen_at > filing.published_at
    assert filing.provider_metadata["acceptance_source"] == "submission_header"


def test_manifest_validates_only_the_bounded_periodic_window() -> None:
    as_of = datetime.now(UTC)
    submissions = _submissions(as_of)
    filings = submissions["filings"]
    assert isinstance(filings, dict)
    recent = filings["recent"]
    assert isinstance(recent, dict)
    recent["accessionNumber"] = [
        "0000123456-26-000002",
        "0000123456-26-000001",
        "invalid-old-accession",
    ]
    recent["form"] = ["8-K", "10-Q", "4"]
    recent["acceptanceDateTime"] = [
        (as_of - timedelta(days=2)).isoformat(),
        (as_of - timedelta(days=10)).isoformat(),
        (as_of - timedelta(days=20)).isoformat(),
    ]
    recent["primaryDocument"] = ["event.htm", "quarterly.htm", "../old.xml"]

    manifest = issuer_filing_manifest(submissions, "0000123456", as_of)

    assert manifest.metadata_complete is True
    assert [filing.accession for filing in manifest.filings] == [
        "0000123456-26-000001",
        "0000123456-26-000002",
    ]


@respx.mock
async def test_nested_primary_document_retains_subject_issuer_archive_path() -> None:
    as_of = datetime.now(UTC)
    submissions = _submissions(as_of)
    filings = submissions["filings"]
    assert isinstance(filings, dict)
    recent = filings["recent"]
    assert isinstance(recent, dict)
    recent["accessionNumber"] = [
        "0000999999-26-000002",
        "0000123456-26-000001",
    ]
    recent["primaryDocument"] = [
        "xslF345X06/doc4.xml",
        "quarterly.htm",
    ]
    manifest = issuer_filing_manifest(submissions, "0000123456", as_of)
    nested = next(filing for filing in manifest.filings if "/" in filing.primary_document)
    expected_url = (
        "https://www.sec.gov/Archives/edgar/data/123456/000099999926000002/xslF345X06/doc4.xml"
    )
    respx.get(expected_url).mock(return_value=Response(200, text="<xml>filing</xml>"))
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        document = await source.get_primary_filing("0000123456", nested)
    finally:
        await source.client.close()

    assert manifest.metadata_complete is True
    assert str(document.canonical_url) == expected_url
    assert document.provider_metadata["issuer_cik"] == "0000123456"
    assert document.provider_metadata["accession_filer_cik"] == "0000999999"


async def _fetch_manifest(
    security: Security,
    as_of: datetime,
) -> tuple[SecIssuerFilingManifest, dict[str, RawDocument | BaseException]]:
    assert security.cik is not None
    manifest = issuer_filing_manifest(_submissions(as_of), security.cik, as_of)
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        rows = await asyncio.gather(
            *(source.get_primary_filing(security.cik, filing) for filing in manifest.filings)
        )
    finally:
        await source.client.close()
    return manifest, {row.provider_id: row for row in rows}


@respx.mock
async def test_complete_issuer_manifest_fetches_and_persists_every_filing_idempotently(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.cik is not None
    as_of = datetime.now(UTC)
    route = respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Routine quarterly filing body.</p></html>"),
            Response(200, text="<html><p>Routine current filing body.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    store = MemoryObjectStore()
    normalize_calls = 0
    original_normalize = pipeline_documents.normalize_document

    def counted_normalize(raw: RawDocument) -> NormalizedDocument:
        nonlocal normalize_calls
        normalize_calls += 1
        return original_normalize(raw)

    monkeypatch.setattr(pipeline_documents, "normalize_document", counted_normalize)

    first = persist_issuer_filing_manifest(session, store, security, manifest, fetched)
    session.commit()
    second = persist_issuer_filing_manifest(session, store, security, manifest, fetched)
    session.commit()

    assert route.call_count == 2
    assert first["complete"] is True
    assert second == first
    assert normalize_calls == 2
    assert first["listed_accessions"] == [
        "0000123456-26-000001",
        "0000123456-26-000002",
    ]
    assert session.scalar(select(func.count()).select_from(Document)) == 2
    assert all(
        NORMALIZATION_PROOF_METADATA_KEY in document.provider_metadata
        for document in session.scalars(select(Document))
    )


@respx.mock
async def test_persisted_manifest_retains_authenticated_header_clock_provenance(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.cik is not None
    as_of = datetime.now(UTC).replace(microsecond=0)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Routine quarterly filing body.</p></html>"),
            Response(200, text="<html><p>Routine current filing body.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    headers = {
        filing.accession: RawDocument(
            provider_id=filing.accession,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=(
                f"https://www.sec.gov/Archives/edgar/data/{int(security.cik)}/"
                f"{filing.accession.replace('-', '')}/{filing.accession}-index-headers.html"
            ),
            title=f"SEC index header {filing.accession}",
            raw_bytes=(
                "<SEC-HEADER>\n"
                f"<ACCEPTANCE-DATETIME>{filing.accepted_at.astimezone(ZoneInfo('America/New_York')).strftime('%Y%m%d%H%M%S')}\n"
                f"ACCESSION NUMBER: {filing.accession}\n"
                f"CONFORMED SUBMISSION TYPE: {filing.form}\n"
                "FILER:\n\tCOMPANY DATA:\n"
                f"\t\tCENTRAL INDEX KEY: {security.cik}\n"
                "</SEC-HEADER>\n"
            ).encode(),
            content_type="text/html",
            published_at=filing.accepted_at,
            effective_at=filing.accepted_at,
            first_seen_at=as_of,
            retrieved_at=as_of,
            provider_metadata={
                "authenticated_origin": "https://www.sec.gov",
                "accession": filing.accession,
                "form": filing.form,
                "issuer_cik": security.cik,
            },
        )
        for filing in manifest.filings
    }

    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
        clock_headers=headers,
    )

    assert payload["complete"] is True
    assert payload["schema_version"] == "sec-issuer-filing-manifest.v2"
    assert set(payload["clock_sources"]) == {filing.accession for filing in manifest.filings}
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        period_end=date(2026, 6, 30),
        fiscal_period="latest_available",
        metrics={"sec_filing_evidence_manifest": payload},
        source_document_ids=[],
        calculation_version="fixture.v1",
    )
    session.flush()
    screen, review_required = claims_coverage_screen(
        security, fundamentals, as_of, _documents_by_id(session)
    )
    assert review_required is False
    assert screen["coverage_status"] == "complete"
    assert screen["coverage_contract"] == "sec-issuer-filing-manifest.v2"
    fundamentals.metrics = {
        "sec_filing_evidence_manifest": dict(payload)
        | {"schema_version": "sec-issuer-filing-manifest.v1"}
    }
    legacy, review_required = claims_coverage_screen(
        security, fundamentals, as_of, _documents_by_id(session)
    )
    assert review_required is True
    assert legacy["coverage_status"] == "incomplete"


@respx.mock
async def test_persisted_exact_body_reauthenticates_fresh_metadata_without_normalizing(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, text="<html><p>Authenticated filing.</p></html>")
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    normalize_calls = 0
    original_normalize = pipeline_documents.normalize_document

    def counted_normalize(raw: RawDocument) -> NormalizedDocument:
        nonlocal normalize_calls
        normalize_calls += 1
        return original_normalize(raw)

    monkeypatch.setattr(pipeline_documents, "normalize_document", counted_normalize)
    persist_issuer_filing_manifest(session, MemoryObjectStore(), security, manifest, fetched)
    session.commit()

    accession = manifest.filings[0].accession
    raw = fetched[accession]
    assert isinstance(raw, RawDocument)
    fetched[accession] = raw.model_copy(
        update={"provider_metadata": raw.provider_metadata | {"authenticated_origin": "other"}}
    )
    replay = persist_issuer_filing_manifest(
        session, MemoryObjectStore(), security, manifest, fetched
    )

    assert normalize_calls == 1
    assert replay["complete"] is False
    documents = replay["documents"]
    assert isinstance(documents, list)
    first = documents[0]
    assert isinstance(first, dict)
    assert first["failure"] == {
        "type": "filing_authentication_failed",
        "message": "filing_authentication_failed:authenticated_origin_mismatch",
    }


@respx.mock
async def test_persisted_exact_body_rejects_corrupt_stored_link_without_normalizing(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, text="<html><p>Authenticated filing.</p></html>")
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    normalize_calls = 0
    original_normalize = pipeline_documents.normalize_document

    def counted_normalize(raw: RawDocument) -> NormalizedDocument:
        nonlocal normalize_calls
        normalize_calls += 1
        return original_normalize(raw)

    monkeypatch.setattr(pipeline_documents, "normalize_document", counted_normalize)
    persist_issuer_filing_manifest(session, MemoryObjectStore(), security, manifest, fetched)
    session.commit()

    raw = fetched[manifest.filings[0].accession]
    assert isinstance(raw, RawDocument)
    stored = session.scalar(select(Document).where(Document.provider_id == raw.provider_id))
    assert stored is not None
    stored.object_key = ""
    session.commit()

    replay = persist_issuer_filing_manifest(
        session, MemoryObjectStore(), security, manifest, fetched
    )

    assert normalize_calls == 1
    assert replay["complete"] is False
    documents = replay["documents"]
    assert isinstance(documents, list)
    first = documents[0]
    assert isinstance(first, dict)
    assert first["failure"] == {
        "type": "filing_authentication_failed",
        "message": "filing_authentication_failed:object_reference_mismatch",
    }


@respx.mock
async def test_legacy_or_tampered_normalization_proof_reparses_and_rejects_stored_text(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, text="<html><p>Authenticated filing.</p></html>")
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    normalize_calls = 0
    original_normalize = pipeline_documents.normalize_document

    def counted_normalize(raw: RawDocument) -> NormalizedDocument:
        nonlocal normalize_calls
        normalize_calls += 1
        return original_normalize(raw)

    monkeypatch.setattr(pipeline_documents, "normalize_document", counted_normalize)
    persist_issuer_filing_manifest(session, MemoryObjectStore(), security, manifest, fetched)
    session.commit()

    stored = session.scalar(select(Document))
    assert stored is not None
    stored.normalized_text = "tampered"
    session.commit()

    replay = persist_issuer_filing_manifest(
        session, MemoryObjectStore(), security, manifest, fetched
    )

    assert normalize_calls == 3
    assert replay["complete"] is False
    documents = replay["documents"]
    assert isinstance(documents, list)
    first = documents[0]
    assert isinstance(first, dict)
    assert first["failure"] == {
        "type": "filing_authentication_failed",
        "message": "filing_authentication_failed:normalized_text_hash_mismatch",
    }


@respx.mock
async def test_changed_normalization_contract_reparses_then_refreshes_proof(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, text="<html><p>Authenticated filing.</p></html>")
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    normalize_calls = 0
    original_normalize = pipeline_documents.normalize_document

    def counted_normalize(raw: RawDocument) -> NormalizedDocument:
        nonlocal normalize_calls
        normalize_calls += 1
        return original_normalize(raw)

    monkeypatch.setattr(pipeline_documents, "normalize_document", counted_normalize)
    persist_issuer_filing_manifest(session, MemoryObjectStore(), security, manifest, fetched)
    session.commit()

    stored = session.scalar(select(Document))
    assert stored is not None
    proof = stored.provider_metadata[NORMALIZATION_PROOF_METADATA_KEY]
    assert isinstance(proof, dict)
    stored.provider_metadata = stored.provider_metadata | {
        NORMALIZATION_PROOF_METADATA_KEY: proof | {"contract_sha256": "stale"}
    }
    session.commit()

    replay = persist_issuer_filing_manifest(
        session, MemoryObjectStore(), security, manifest, fetched
    )

    assert normalize_calls == 2
    assert replay["complete"] is True
    refreshed = stored.provider_metadata[NORMALIZATION_PROOF_METADATA_KEY]
    assert isinstance(refreshed, dict)
    assert refreshed["contract_sha256"] != "stale"


@respx.mock
async def test_changed_content_type_reparses_before_reusing_stored_text(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(
            200,
            text="<html><p>Authenticated filing.</p></html>",
            headers={"content-type": "text/html"},
        )
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    normalize_calls = 0
    original_normalize = pipeline_documents.normalize_document

    def counted_normalize(raw: RawDocument) -> NormalizedDocument:
        nonlocal normalize_calls
        normalize_calls += 1
        return original_normalize(raw)

    monkeypatch.setattr(pipeline_documents, "normalize_document", counted_normalize)
    persist_issuer_filing_manifest(session, MemoryObjectStore(), security, manifest, fetched)
    session.commit()

    accession = manifest.filings[0].accession
    raw = fetched[accession]
    assert isinstance(raw, RawDocument)
    fetched[accession] = raw.model_copy(update={"content_type": "text/plain"})
    replay = persist_issuer_filing_manifest(
        session, MemoryObjectStore(), security, manifest, fetched
    )

    assert normalize_calls == 2
    assert replay["complete"] is False
    documents = replay["documents"]
    assert isinstance(documents, list)
    first = documents[0]
    assert isinstance(first, dict)
    assert first["failure"] == {
        "type": "filing_authentication_failed",
        "message": "filing_authentication_failed:normalized_text_hash_mismatch",
    }


@respx.mock
async def test_source_cannot_supply_a_normalization_proof(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, text="<html><p>Authenticated filing.</p></html>")
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    accession = manifest.filings[0].accession
    raw = fetched[accession]
    assert isinstance(raw, RawDocument)
    fetched[accession] = raw.model_copy(
        update={
            "provider_metadata": raw.provider_metadata
            | {NORMALIZATION_PROOF_METADATA_KEY: {"contract_sha256": "source-forged"}}
        }
    )

    persist_issuer_filing_manifest(session, MemoryObjectStore(), security, manifest, fetched)

    stored = session.scalar(select(Document).where(Document.provider_id == accession))
    assert stored is not None
    proof = stored.provider_metadata[NORMALIZATION_PROOF_METADATA_KEY]
    assert isinstance(proof, dict)
    assert proof["contract_sha256"] != "source-forged"


@respx.mock
async def test_targeted_fetch_links_legacy_same_hash_without_trusting_stale_identity(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Target periodic filing.</p></html>"),
            Response(200, text="<html><p>Target current filing.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    accession = "0000123456-26-000001"
    target = fetched[accession]
    assert isinstance(target, RawDocument)
    accession_path = accession.replace("-", "")
    legacy = target.model_copy(
        update={
            "provider_id": f"{accession}-index.htm",
            "canonical_url": (
                "https://www.sec.gov/Archives/edgar/data/123456/"
                f"{accession_path}/{accession}-index.htm"
            ),
        }
    )
    store = MemoryObjectStore()
    stored = DocumentIngestor(session, store).ingest(legacy)
    assert stored is not None
    legacy_document = stored.record

    first = persist_issuer_filing_manifest(session, store, security, manifest, fetched)
    session.commit()
    second = persist_issuer_filing_manifest(session, store, security, manifest, fetched)
    session.commit()

    assert first["complete"] is True
    assert second == first
    entry = first["documents"][0]  # type: ignore[index]
    assert entry["document_id"] == str(legacy_document.id)
    assert entry["sha256"] == legacy_document.sha256
    assert entry["object_key"] == legacy_document.object_key
    assert entry["fetch_provenance"]["provider_id"] == accession
    session.refresh(legacy_document)
    assert legacy_document.provider_id == f"{accession}-index.htm"
    assert legacy_document.canonical_url.endswith(f"/{accession}-index.htm")
    assert session.scalar(select(func.count()).select_from(Document)) == 2


@respx.mock
async def test_provider_collision_with_different_hash_fails_closed_deterministically(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Fresh periodic filing.</p></html>"),
            Response(200, text="<html><p>Fresh current filing.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    accession = "0000123456-26-000001"
    target = fetched[accession]
    assert isinstance(target, RawDocument)
    collision = target.model_copy(
        update={"raw_bytes": b"<html><p>Different legacy content.</p></html>"}
    )
    assert DocumentIngestor(session, MemoryObjectStore()).ingest(collision) is not None

    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
    )

    assert payload["complete"] is False
    unresolved = payload["documents"][0]  # type: ignore[index]
    assert unresolved["failure"] == {
        "type": "filing_authentication_failed",
        "message": "filing_authentication_failed:linked_content_missing",
    }


@respx.mock
async def test_persistence_rejects_fabricated_clock_header_envelope(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.cik is not None
    as_of = datetime.now(UTC).replace(microsecond=0)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Quarterly filing body.</p></html>"),
            Response(200, text="<html><p>Current filing body.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    headers = {
        accession: header.model_copy(
            update={
                "source_name": "fabricated",
                "source_type": SourceType.NEWS,
                "evidence_tier": EvidenceTier.REPUTABLE_NEWS,
                "canonical_url": "https://example.com/header.html",
                "provider_metadata": header.provider_metadata
                | {"authenticated_origin": "https://example.com"},
            }
        )
        for accession, header in _clock_headers(security, manifest, as_of).items()
    }

    payload = persist_issuer_filing_manifest(
        session, MemoryObjectStore(), security, manifest, fetched, clock_headers=headers
    )

    assert payload["schema_version"] == "sec-issuer-filing-manifest.v2"
    assert payload["complete"] is False
    assert payload["clock_sources"] == {}
    assert payload["incomplete_reason"] == (
        "unresolved_filings:0000123456-26-000001,0000123456-26-000002"
    )


@respx.mock
async def test_one_missing_manifest_filing_remains_incomplete(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, text="<html><p>Primary filing body.</p></html>")
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    fetched["0000123456-26-000002"] = RuntimeError("controlled missing filing")

    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
    )

    assert payload["complete"] is False
    assert payload["incomplete_reason"] == ("unresolved_filings:0000123456-26-000002")
    unresolved = payload["documents"][1]  # type: ignore[index]
    assert unresolved["failure"] == {
        "type": "RuntimeError",
        "message": "controlled missing filing",
    }


@respx.mock
async def test_malformed_pdf_isolated_without_orphaning_valid_filing(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Authenticated periodic filing.</p></html>"),
            Response(
                200,
                content=b"%PDF-1.7\nmalformed",
                headers={"content-type": "application/pdf"},
            ),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    store = MemoryObjectStore()

    payload = persist_issuer_filing_manifest(session, store, security, manifest, fetched)
    session.commit()

    assert payload["complete"] is False
    assert payload["incomplete_reason"] == "unresolved_filings:0000123456-26-000002"
    unresolved = payload["documents"][1]  # type: ignore[index]
    assert unresolved["failure"]["type"] == "PdfStreamError"
    documents = list(session.scalars(select(Document)))
    assert len(documents) == 1
    assert set(store.objects) == {documents[0].object_key}


@respx.mock
async def test_pdf_resource_limit_isolated_per_manifest_filing(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, text="<html><p>Authenticated filing.</p></html>")
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    original_normalize = pipeline_documents.normalize_document
    limited_accession = manifest.filings[0].accession

    def limit_one_pdf(raw: RawDocument) -> NormalizedDocument:
        if raw.provider_id == limited_accession:
            raise LimitReachedError("bounded parser limit")
        return original_normalize(raw)

    monkeypatch.setattr(pipeline_documents, "normalize_document", limit_one_pdf)
    store = MemoryObjectStore()

    payload = persist_issuer_filing_manifest(session, store, security, manifest, fetched)
    session.commit()

    assert payload["complete"] is False
    unresolved = payload["documents"][0]  # type: ignore[index]
    assert unresolved["failure"] == {
        "type": "LimitReachedError",
        "message": "bounded parser limit",
    }
    rejected = unresolved["rejected_receipt"]
    assert store.get_immutable(rejected["object_key"]) == fetched[limited_accession].raw_bytes
    documents = list(session.scalars(select(Document)))
    assert len(documents) == 1
    assert set(store.objects) == {documents[0].object_key, rejected["object_key"]}


@pytest.mark.parametrize("metadata_mismatch", [False, True])
@respx.mock
async def test_empty_ingested_filing_has_deterministic_authentication_failure(
    session: Session,
    metadata_mismatch: bool,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Routine periodic filing body.</p></html>"),
            Response(200, text="<html><p>Routine current filing body.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    accession = "0000123456-26-000001"
    raw = fetched[accession]
    assert isinstance(raw, RawDocument)
    fetched[accession] = raw.model_copy(
        update={
            "raw_bytes": f"<html><!-- {as_of.isoformat()} --></html>".encode(),
            "content_type": "text/html",
            "provider_metadata": raw.provider_metadata
            | ({"issuer_cik": "0000000001"} if metadata_mismatch else {}),
        }
    )
    assert normalize_document(fetched[accession]).text == ""  # type: ignore[arg-type]

    store = MemoryObjectStore()
    payload = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        fetched,
    )

    assert payload["complete"] is False
    unresolved = payload["documents"][0]  # type: ignore[index]
    assert unresolved["failure"] == {
        "type": "filing_authentication_failed",
        "message": "filing_authentication_failed:"
        + ("issuer_cik_mismatch" if metadata_mismatch else "empty_normalized_text"),
    }
    assert unresolved["document_id"] is None
    assert unresolved["sha256"] is None
    assert "fetch_provenance" not in unresolved
    assert session.scalar(select(Document).where(Document.provider_id == accession)) is None
    if metadata_mismatch:
        assert "rejected_receipt" not in unresolved
    else:
        from hashlib import sha256

        receipt = unresolved["rejected_receipt"]
        rejected_raw = fetched[accession]
        assert isinstance(rejected_raw, RawDocument)
        assert store.get_immutable(receipt["object_key"]) == rejected_raw.raw_bytes
        assert receipt["sha256"] == sha256(rejected_raw.raw_bytes).hexdigest()
        assert receipt["source"] == rejected_raw.model_dump(mode="json", exclude={"raw_bytes"})
        assert "normalized_text_sha256" not in receipt


@pytest.mark.parametrize(
    ("mismatch", "expected_message"),
    [
        (
            "metadata",
            "filing_authentication_failed:authenticated_origin_mismatch",
        ),
        ("url", "filing_authentication_failed:canonical_url_not_sec_archive"),
        ("path", "filing_authentication_failed:accession_path_mismatch"),
        ("news_source", "filing_authentication_failed:source_name_mismatch"),
        ("source_type", "filing_authentication_failed:source_type_mismatch"),
        ("evidence_tier", "filing_authentication_failed:evidence_tier_mismatch"),
        ("provider", "filing_authentication_failed:provider_id_mismatch"),
        ("issuer_cik", "filing_authentication_failed:issuer_cik_mismatch"),
        ("timestamp", "filing_authentication_failed:accepted_at_mismatch"),
        ("future_timestamp", "filing_authentication_failed:accepted_at_mismatch"),
    ],
)
@respx.mock
async def test_ingested_filing_authentication_mismatch_has_bounded_reason_code(
    session: Session,
    mismatch: str,
    expected_message: str,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, text="<html><p>Authenticated filing body.</p></html>")
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    accession = "0000123456-26-000001"
    raw = fetched[accession]
    assert isinstance(raw, RawDocument)
    filing = next(row for row in manifest.filings if row.accession == accession)
    if mismatch == "metadata":
        fetched[accession] = raw.model_copy(
            update={
                "provider_metadata": dict(raw.provider_metadata)
                | {"authenticated_origin": "https://example.invalid"}
            }
        )
    elif mismatch == "url":
        fetched[accession] = raw.model_copy(
            update={
                "canonical_url": (
                    "https://example.invalid/Archives/edgar/data/123456/"
                    f"{accession.replace('-', '')}/quarterly.htm"
                )
            }
        )
    elif mismatch == "path":
        fetched[accession] = raw.model_copy(
            update={
                "canonical_url": str(raw.canonical_url).replace(
                    accession.replace("-", ""),
                    "000000000026000000",
                )
            }
        )
    elif mismatch == "news_source":
        fetched[accession] = raw.model_copy(
            update={
                "source_name": "alpha_vantage_news",
                "source_type": SourceType.NEWS,
                "evidence_tier": EvidenceTier.REPUTABLE_NEWS,
            }
        )
    elif mismatch == "source_type":
        fetched[accession] = raw.model_copy(update={"source_type": SourceType.NEWS})
    elif mismatch == "evidence_tier":
        fetched[accession] = raw.model_copy(update={"evidence_tier": EvidenceTier.REPUTABLE_NEWS})
    elif mismatch == "provider":
        fetched[accession] = raw.model_copy(update={"provider_id": f"{accession}-wrong"})
    elif mismatch == "issuer_cik":
        fetched[accession] = raw.model_copy(
            update={"provider_metadata": dict(raw.provider_metadata) | {"issuer_cik": "0000999999"}}
        )
    elif mismatch == "timestamp":
        fetched[accession] = raw.model_copy(
            update={"published_at": filing.accepted_at + timedelta(seconds=1)}
        )
    else:
        fetched[accession] = raw.model_copy(
            update={"published_at": filing.accepted_at + timedelta(days=1)}
        )

    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
    )

    assert payload["complete"] is False
    unresolved = payload["documents"][0]  # type: ignore[index]
    assert unresolved["document_id"] is None
    assert unresolved["sha256"] is None
    assert unresolved["failure"] == {
        "type": "filing_authentication_failed",
        "message": expected_message,
    }
    assert len(expected_message) <= 300


@respx.mock
async def test_claim_terms_have_exact_spans_and_no_term_requires_complete_manifest(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC).replace(microsecond=0)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(
                200,
                text="<html><p>Quarterly statements contain no special claim.</p></html>",
            ),
            Response(200, text="<html><p>The issuer authorized preferred stock.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
        clock_headers=_clock_headers(security, manifest, as_of),
    )
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        period_end=date(2026, 6, 30),
        fiscal_period="latest_available",
        metrics={"sec_filing_evidence_manifest": payload},
        source_document_ids=[],
        calculation_version="fixture.v1",
    )
    session.flush()

    matched, review_required = claims_coverage_screen(
        security, fundamentals, as_of, _documents_by_id(session)
    )

    assert review_required is True
    assert matched["status"] == "review_required"
    match = matched["matching_claim_documents"][0]  # type: ignore[index]
    assert match["term"] == "preferred stock"
    assert match["evidence_text"] == "preferred stock"
    incomplete = dict(payload) | {"complete": False}
    fundamentals.metrics = {"sec_filing_evidence_manifest": incomplete}
    unknown, review_required = claims_coverage_screen(
        security, fundamentals, as_of, _documents_by_id(session)
    )
    assert review_required is True
    assert unknown["coverage_status"] == "incomplete"


@respx.mock
async def test_no_term_proof_is_clear_only_for_complete_issuer_manifest(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC).replace(microsecond=0)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Routine quarterly filing body.</p></html>"),
            Response(200, text="<html><p>Routine current filing body.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
        clock_headers=_clock_headers(security, manifest, as_of),
    )
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        period_end=date(2026, 6, 30),
        fiscal_period="latest_available",
        metrics={"sec_filing_evidence_manifest": payload},
        source_document_ids=[],
        calculation_version="fixture.v1",
    )

    clear, review_required = claims_coverage_screen(
        security, fundamentals, as_of, _documents_by_id(session)
    )
    assert review_required is False
    assert clear["status"] == "clear"
    fundamentals.metrics = {"sec_filing_evidence_manifest": dict(payload) | {"complete": False}}
    unknown, review_required = claims_coverage_screen(
        security, fundamentals, as_of, _documents_by_id(session)
    )
    assert review_required is True
    assert unknown["status"] == "unknown"


@respx.mock
async def test_downstream_claim_screen_rejects_manifest_document_with_wrong_source(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC).replace(microsecond=0)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Routine periodic filing body.</p></html>"),
            Response(200, text="<html><p>Routine current filing body.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
        clock_headers=_clock_headers(security, manifest, as_of),
    )
    periodic_entry = next(
        entry
        for entry in payload["documents"]  # type: ignore[union-attr]
        if entry["accession"] == payload["latest_periodic_accession"]
    )
    document = _documents_by_id(session)[str(periodic_entry["document_id"])]
    news_source = Source(
        name="forged_news_source",
        source_type=SourceType.NEWS,
        evidence_tier=EvidenceTier.REPUTABLE_NEWS,
        retrieval_policy={},
    )
    session.add(news_source)
    session.flush()
    document.source = news_source
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        period_end=date(2026, 6, 30),
        fiscal_period="latest_available",
        metrics={"sec_filing_evidence_manifest": payload},
        source_document_ids=[],
        calculation_version="fixture.v1",
    )
    session.flush()

    screen, review_required = claims_coverage_screen(
        security,
        fundamentals,
        as_of,
        _documents_by_id(session),
    )

    assert review_required is True
    assert screen["status"] == "unknown"
    assert screen["coverage_status"] == "incomplete"
    assert screen["unresolved_accessions"] == [payload["latest_periodic_accession"]]


@respx.mock
async def test_exact_contextual_dismissals_clear_only_with_complete_manifest(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC).replace(microsecond=0)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(
                200,
                text=(
                    "<html><p>Preferred Stock, 10 shares authorized; none issued.</p>"
                    "<p>Series A Preferred Stock Purchase Rights.</p>"
                    "<p>The debt covenants limit our ability to issue certain preferred stock.</p>"
                    "<p>Lease Purchase Agreements. Rental merchandise is leased to customers "
                    "under lease-to-own agreements.</p></html>"
                ),
            ),
            Response(200, text="<html><p>Routine current filing body.</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
        clock_headers=_clock_headers(security, manifest, as_of),
    )
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        period_end=date(2026, 6, 30),
        fiscal_period="latest_available",
        metrics={"sec_filing_evidence_manifest": payload},
        source_document_ids=[],
        calculation_version="fixture.v1",
    )

    clear, review_required = claims_coverage_screen(
        security, fundamentals, as_of, _documents_by_id(session)
    )

    assert review_required is False
    assert clear["status"] == "clear"
    assert clear["matching_claim_documents"] == []
    dismissed = clear["dismissed_claim_documents"]
    assert isinstance(dismissed, list)
    assert {item["resolution_reason"] for item in dismissed} == {
        "authorized_preferred_stock_none_issued",
        "series_a_preferred_stock_purchase_right_title",
        "future_preferred_stock_issuance_covenant",
        "customer_lease_purchase_terminology",
    }

    fundamentals.metrics = {"sec_filing_evidence_manifest": dict(payload) | {"complete": False}}
    unknown, review_required = claims_coverage_screen(
        security, fundamentals, as_of, _documents_by_id(session)
    )
    assert review_required is True
    assert unknown["status"] == "unknown"


@respx.mock
async def test_claim_match_overflow_keeps_complete_manifest_fail_closed(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    as_of = datetime.now(UTC).replace(microsecond=0)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        side_effect=[
            Response(200, text="<html><p>Routine quarterly filing body.</p></html>"),
            Response(200, text=f"<html><p>{'earnout ' * (MAX_CLAIM_OCCURRENCES + 1)}</p></html>"),
        ]
    )
    manifest, fetched = await _fetch_manifest(security, as_of)
    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        security,
        manifest,
        fetched,
        clock_headers=_clock_headers(security, manifest, as_of),
    )
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=as_of,
        period_end=date(2026, 6, 30),
        fiscal_period="latest_available",
        metrics={"sec_filing_evidence_manifest": payload},
        source_document_ids=[],
        calculation_version="fixture.v1",
    )

    screen, review_required = claims_coverage_screen(
        security, fundamentals, as_of, _documents_by_id(session)
    )

    assert review_required is True
    assert screen["coverage_status"] == "complete"
    assert screen["status"] == "review_required"
    assert screen["claim_match_overflow"] is True
    assert screen["claim_occurrence_count"] == MAX_CLAIM_OCCURRENCES + 1
    assert len(screen["matching_claim_documents"]) == MAX_CLAIM_OCCURRENCES  # type: ignore[arg-type]


_DELIVERY_SCRIPT = (
    b'<script type="text/javascript"  src="/iTjs/3ren/fj/Ra9h/1L5g/'
    b'c1O9GDJXzmmLbbw5Ot/Ij1uUB8pAw/fmFvFGV/vRE4"></script>'
)
_DELIVERY_BODY = (
    b'<html><body><ix:nonFraction contextRef="FY2025">100</ix:nonFraction></body></html>\n'
)
_ROTATED_DELIVERY_SCRIPT = (
    b'<script type="text/javascript"  src="/8LPJi5BK6rsZ-Zc0t6na50mVhkQ/'
    b'S35krXzDDQSwLhw5/EzQmBQE/QGUbYAk/nFCg"></script>'
)
_SHORT_NAMESPACE_DELIVERY_SCRIPT = (
    b'<script type="text/javascript"  src="/QQpw/SBxk/Vaws3/_e/ukQ/'
    b'ahaE2chLLGzQfS/Ji1MAQ/Zg9QCV/p9Knc"></script>'
)


async def _delivery_case(session, *, retained=None, fresh=None, alter=None):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    observed = datetime.now(UTC).replace(microsecond=0)
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, content=retained or _DELIVERY_BODY)
    )
    manifest, fetched = await _fetch_manifest(security, observed)
    store = MemoryObjectStore()
    original = persist_issuer_filing_manifest(session, store, security, manifest, fetched)
    filing = manifest.filings[0]
    document = session.scalar(select(Document).where(Document.provider_id == filing.accession))
    raw = fetched[filing.accession]
    fresh = (
        fresh
        if fresh is not None
        else _DELIVERY_BODY.replace(b"</body>", _DELIVERY_SCRIPT + b"</body>")
    )
    changed = raw.model_copy(
        update={"raw_bytes": fresh, "retrieved_at": observed + timedelta(hours=1)}
    )
    if alter is not None:
        changed = alter(changed, document, store)
    updated = fetched | {filing.accession: changed}
    canonical = {}
    payload = persist_issuer_filing_manifest(
        session, store, security, manifest, updated, canonical_filings=canonical
    )
    entry = payload["documents"][0]
    return security, manifest, document, store, original, payload, entry, canonical, updated


def _delivery_read_failure(security, manifest, document, entry):
    filing = manifest.filings[0]
    return manifest_entry_authentication_failure(
        entry,
        document,
        accession=filing.accession,
        form=filing.form,
        primary_document=filing.primary_document,
        issuer_cik=security.cik,
        accepted_at=filing.accepted_at,
        public_available_at=filing.available_at,
    )


@pytest.mark.parametrize("mode", ["insert", "remove", "rotate"])
@pytest.mark.parametrize(
    "script", [_DELIVERY_SCRIPT, _ROTATED_DELIVERY_SCRIPT, _SHORT_NAMESPACE_DELIVERY_SCRIPT]
)
@respx.mock
async def test_terminal_delivery_variant_keeps_exact_canonical_body(session, mode, script):
    from hashlib import sha256

    from quant_research.services.fundamentals import fundamental_decision_metrics
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    wrapped = _DELIVERY_BODY.replace(b"</body>", script + b"</body>")
    retained = _DELIVERY_BODY if mode == "insert" else wrapped
    fresh = (
        wrapped
        if mode == "insert"
        else _DELIVERY_BODY
        if mode == "remove"
        else wrapped.replace(b'src="/', b'src="/AnotherOpaqueNamespace123456/')
    )
    (
        security,
        manifest,
        document,
        store,
        original,
        payload,
        entry,
        canonical,
        updated,
    ) = await _delivery_case(session, retained=retained, fresh=fresh)
    assert payload["complete"] is True
    assert entry["sha256"] == document.sha256 == sha256(retained).hexdigest()
    receipt = entry["delivery_variation"]
    assert receipt["sha256"] == sha256(fresh).hexdigest()
    assert store.get_immutable(receipt["object_key"]) == fresh
    assert store.get_immutable(entry["object_key"]) == retained
    assert canonical[document.provider_id].raw_bytes == retained
    # SQLite reloads the retained UTC fixture without tzinfo.
    assert canonical[document.provider_id].retrieved_at == document.retrieved_at.replace(tzinfo=UTC)
    assert updated[document.provider_id].raw_bytes == fresh
    assert _delivery_read_failure(security, manifest, document, entry) is None
    assert issuer_filing_manifest_hash(payload) == payload["manifest_hash"]
    assert fundamental_decision_metrics(
        {"sec_filing_evidence_manifest": original}
    ) == fundamental_decision_metrics({"sec_filing_evidence_manifest": payload})
    count = session.scalar(select(func.count()).select_from(Document))
    replay = persist_issuer_filing_manifest(session, store, security, manifest, updated)
    assert replay == payload
    assert session.scalar(select(func.count()).select_from(Document)) == count == 1


@pytest.mark.parametrize("change", [None, "text", "attribute", "script", "duplicate"])
@pytest.mark.parametrize("body_count", [1, 4])
@respx.mock
async def test_delivery_variant_preserves_empty_trailing_body(session, change, body_count):
    trailer = b'<body bgcolor="#ffffff" style="font-family: serif;">\n<br>\n</body>\n'
    retained = _DELIVERY_BODY.replace(b"</body>", _DELIVERY_SCRIPT + b"</body>")
    retained = retained.replace(b"</html>", trailer * body_count + b"</html>")
    fresh = retained.replace(_DELIVERY_SCRIPT, _ROTATED_DELIVERY_SCRIPT)
    if change == "text":
        fresh = fresh.replace(b"<br>", b"new financial fact<br>")
    elif change == "attribute":
        fresh = fresh.replace(b"#ffffff", b"#eeeeee")
    elif change == "script":
        fresh = fresh.replace(b"<br>", _DELIVERY_SCRIPT)
    elif change == "duplicate":
        fresh = fresh.replace(trailer, trailer + trailer)
    _, _, document, store, _, payload, entry, _, _ = await _delivery_case(
        session, retained=retained, fresh=fresh
    )
    assert payload["complete"] is (change is None)
    assert store.get_immutable(document.object_key) == retained
    assert ("delivery_variation" in entry) is (change is None)


@pytest.mark.parametrize("change", [None, "comment", "text", "script", "between", "many"])
@respx.mock
async def test_terminal_delivery_variant_preserves_trailing_comments(session, change):
    trailer = b"<!-- Field: Set; Name: xdx -->\n<!-- extension <value>100</value> -->\n"
    if change == "between":
        trailer = b"<!-- one -->financial text<!-- two -->"
    elif change == "many":
        trailer = b"<!-- extension -->\n" * 128 + b"financial text"
    retained = _DELIVERY_BODY.replace(b"</body>", _DELIVERY_SCRIPT + b"</body>") + trailer
    fresh = _DELIVERY_BODY.replace(b"</body>", _ROTATED_DELIVERY_SCRIPT + b"</body>") + trailer
    if change == "comment":
        fresh = fresh.replace(b"<value>100</value>", b"<value>101</value>")
    elif change == "text":
        fresh += b"disclosed financial fact"
    elif change == "script":
        fresh += _ROTATED_DELIVERY_SCRIPT
    security, manifest, document, store, _, payload, entry, canonical, _ = await _delivery_case(
        session, retained=retained, fresh=fresh
    )
    assert payload["complete"] is (change is None)
    assert store.get_immutable(document.object_key) == retained
    if change is None:
        assert canonical[document.provider_id].raw_bytes == retained
        assert store.get_immutable(entry["delivery_variation"]["object_key"]) == fresh
        assert _delivery_read_failure(security, manifest, document, entry) is None
    else:
        assert entry["status"] == "unresolved"
        assert "delivery_variation" not in entry
        assert entry["accession"] not in canonical


@respx.mock
async def test_terminal_delivery_variant_keeps_compatible_normalization_proof(session):
    before = {}

    def compatible_proof(raw, document, store):
        proof = document.provider_metadata[NORMALIZATION_PROOF_METADATA_KEY]
        document.provider_metadata = document.provider_metadata | {
            NORMALIZATION_PROOF_METADATA_KEY: proof
            | {"contract_sha256": pipeline_documents._PREVIOUS_NON_PDF_CONTRACT}
        }
        assert pipeline_documents.has_current_normalization_proof(
            document, document.sha256, document.content_type
        )
        before.update(document.provider_metadata)
        return raw

    _, _, document, _, _, payload, _, _, _ = await _delivery_case(session, alter=compatible_proof)
    assert payload["complete"] is True
    assert document.provider_metadata == before


def test_authentic_sec_empty_body_delivery_changes_no_disclosure_bytes():
    import gzip
    import json
    from hashlib import sha256
    from pathlib import Path

    from quant_research.services.sec_filing_evidence import _TERMINAL_DELIVERY_SCRIPT

    fixture = Path(__file__).parent / "fixtures/sec-empty-body-delivery"
    receipt = json.loads((fixture / "receipt.json").read_text())
    bodies = []
    for row in receipt["originals"]:
        body = gzip.decompress((fixture / f"{row['name']}.html.gz").read_bytes())
        assert sha256(body).hexdigest() == row["sha256"]
        assert len(_TERMINAL_DELIVERY_SCRIPT.findall(body)) == 1
        bodies.append(body)
    assert bodies[0] != bodies[1]
    assert _TERMINAL_DELIVERY_SCRIPT.sub(b"", bodies[0]) == _TERMINAL_DELIVERY_SCRIPT.sub(
        b"", bodies[1]
    )


def test_terminal_delivery_comment_state_is_bounded():
    import tracemalloc

    from quant_research.services.sec_filing_evidence import _TERMINAL_DELIVERY_SCRIPT

    body = _DELIVERY_BODY.replace(b"</body>", _DELIVERY_SCRIPT + b"</body>")
    body += b"<!--" + b"a" * 3_000_000 + b"-->"
    tracemalloc.start()
    try:
        match = _TERMINAL_DELIVERY_SCRIPT.search(body)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert match is not None
    assert peak < 8_000_000


@pytest.mark.parametrize(
    "path",
    [
        b"https://other.example/opaque/script",
        b"//other.example/opaque/script",
        b"/other//local/script",
        b"/8LPJi5BK6rsZ-Zc0t6na50mVhkQ/filename.js",
        b"/8LPJi5BK6rsZ-Zc0t6na50mVhkQ/trailing/slash/",
        b"/8LPJi5BK6rsZ-Zc0t6na50mVhkQ/a/../b/c",
        b"/8LPJi5BK6rsZ-Zc0t6na50mVhkQ/a/b/c?query=1",
        b"/8LPJi5BK6rsZ-Zc0t6na50mVhkQ/a/b/c#fragment",
    ],
)
@respx.mock
async def test_terminal_delivery_variant_rejects_non_delivery_paths(session, path):
    script = b'<script type="text/javascript"  src="' + path + b'"></script>'
    fresh = _DELIVERY_BODY.replace(b"</body>", script + b"</body>")
    _, _, _, _, _, payload, entry, canonical, _ = await _delivery_case(session, fresh=fresh)
    assert payload["complete"] is False
    assert entry["status"] == "unresolved"
    assert "delivery_variation" not in entry
    assert entry["accession"] not in canonical


@pytest.mark.parametrize("change", ["xbrl", "text", "hidden", "inline", "extra", "misplaced"])
@respx.mock
async def test_rotated_delivery_keeps_other_source_bytes_significant(session, change):
    fresh = _DELIVERY_BODY.replace(b"</body>", _ROTATED_DELIVERY_SCRIPT + b"</body>")
    if change == "xbrl":
        fresh = fresh.replace(b"FY2025", b"FY2026")
    elif change == "text":
        fresh = fresh.replace(b">100<", b">101<")
    elif change == "hidden":
        fresh = fresh.replace(b"<body>", b'<body><ix:hidden value="changed"/>')
    elif change == "inline":
        fresh = fresh.replace(b"></script>", b">100</script>")
    elif change == "extra":
        fresh = fresh.replace(_ROTATED_DELIVERY_SCRIPT, _ROTATED_DELIVERY_SCRIPT * 2)
    else:
        fresh = fresh.replace(_ROTATED_DELIVERY_SCRIPT, b"").replace(
            b"<body>", b"<body>" + _ROTATED_DELIVERY_SCRIPT
        )
    _, _, _, _, _, payload, entry, canonical, _ = await _delivery_case(session, fresh=fresh)
    assert payload["complete"] is False
    assert entry["status"] == "unresolved"
    assert "delivery_variation" not in entry
    assert entry["accession"] not in canonical


@pytest.mark.parametrize(
    "change",
    [
        "xbrl",
        "text",
        "hidden",
        "inline_script",
        "other_path",
        "misplaced",
        "additional",
        "media",
        "issuer",
        "form",
        "clock",
        "origin",
        "retained_corrupt",
        "retained_missing",
        "retained_issuer",
        "retained_proof",
    ],
)
@respx.mock
async def test_terminal_delivery_variant_rejects_other_changes(session, change):
    def alter(raw, document, store):
        body = raw.raw_bytes
        if change == "xbrl":
            body = body.replace(b"FY2025", b"FY2026")
        elif change == "text":
            body = body.replace(b">100<", b">101<")
        elif change == "hidden":
            body = body.replace(b"<body>", b'<body><ix:hidden value="changed"/>')
        elif change == "inline_script":
            body = body.replace(b"></script>", b">100</script>")
        elif change == "other_path":
            body = body.replace(b"/iTjs/", b"https://other.example/")
        elif change == "misplaced":
            body = body.replace(_DELIVERY_SCRIPT, b"").replace(
                b"<body>", b"<body>" + _DELIVERY_SCRIPT
            )
        elif change == "additional":
            body = body.replace(_DELIVERY_SCRIPT, _DELIVERY_SCRIPT * 2)
        elif change == "media":
            return raw.model_copy(update={"content_type": "text/plain"})
        elif change == "clock":
            return raw.model_copy(update={"published_at": raw.published_at + timedelta(seconds=1)})
        elif change in {"issuer", "form", "origin"}:
            key, value = {
                "issuer": ("issuer_cik", "999999"),
                "form": ("form", "8-K"),
                "origin": ("authenticated_origin", "https://other.example"),
            }[change]
            return raw.model_copy(
                update={"provider_metadata": raw.provider_metadata | {key: value}}
            )
        elif change == "retained_corrupt":
            store.objects[document.object_key] += b"corrupt"
        elif change == "retained_missing":
            store.objects.pop(document.object_key)
        elif change == "retained_issuer":
            document.provider_metadata = document.provider_metadata | {"issuer_cik": "999999"}
        elif change == "retained_proof":
            document.provider_metadata = document.provider_metadata | {
                NORMALIZATION_PROOF_METADATA_KEY: {}
            }
        return raw.model_copy(update={"raw_bytes": body})

    _, _, _, _, _, payload, entry, canonical, _ = await _delivery_case(session, alter=alter)
    assert payload["complete"] is False
    assert entry["status"] == "unresolved"
    assert "delivery_variation" not in entry
    assert entry["accession"] not in canonical


@pytest.mark.parametrize(
    "change",
    [
        "contract",
        "retained_sha256",
        "retained_object_key",
        "object_key",
        "sha256",
        "retained_retrieved_at",
        "retrieved_at",
        "issuer_cik",
        "form",
        "published_at",
        "normalized_text_sha256",
        "canonical_hash",
    ],
)
@respx.mock
async def test_terminal_delivery_receipt_tampering_fails_reader(session, change):
    from copy import deepcopy

    security, manifest, document, _, _, _, original, _, _ = await _delivery_case(session)
    entry = deepcopy(original)
    receipt = entry["delivery_variation"]
    if change == "canonical_hash":
        entry["sha256"] = "0" * 64
    elif change in {"issuer_cik", "form", "published_at", "normalized_text_sha256"}:
        receipt["fetch_provenance"][change] = "tampered"
    else:
        receipt[change] = "tampered"
    assert _delivery_read_failure(security, manifest, document, entry) is not None


@respx.mock
async def test_terminal_delivery_receipt_storage_readback_must_match(session, monkeypatch):
    original = MemoryObjectStore.get_immutable

    def corrupt_receipt(self, key):
        return b"corrupt" if key.startswith("sec_filing_delivery/") else original(self, key)

    monkeypatch.setattr(MemoryObjectStore, "get_immutable", corrupt_receipt)
    with pytest.raises(ValueError, match="filing_delivery_receipt_integrity_failed"):
        await _delivery_case(session)


@pytest.mark.parametrize("field", ["first_seen_at", "retrieved_at", "effective_at"])
@respx.mock
async def test_terminal_delivery_rejects_incoherent_acquisition_clocks(session, field):
    def alter(raw, document, store):
        value = raw.published_at - timedelta(seconds=1)
        if field == "effective_at":
            value = raw.effective_at + timedelta(seconds=1)
        return raw.model_copy(update={field: value})

    _, _, _, _, _, payload, entry, _, _ = await _delivery_case(session, alter=alter)
    assert payload["complete"] is False
    assert "delivery_variation" not in entry


@pytest.mark.parametrize("field", ["first_seen_at", "retrieved_at", "effective_at"])
@respx.mock
async def test_terminal_delivery_reader_rejects_incoherent_acquisition_clocks(session, field):
    security, manifest, document, _, _, _, entry, _, _ = await _delivery_case(session)
    entry["delivery_variation"][field] = (
        manifest.filings[0].accepted_at - timedelta(seconds=1)
    ).isoformat()
    assert _delivery_read_failure(security, manifest, document, entry) is not None


@respx.mock
async def test_terminal_delivery_shared_cofiler_requires_own_retained_identity(session):
    from dataclasses import replace

    security, manifest, document, store, _, _, _, _, fetched = await _delivery_case(session)
    other = Security(
        ticker="COFILER",
        name="Other issuer",
        cik="0000999999",
        exchange="NYSE",
        sector="Technology",
        active_from=date(2020, 1, 1),
    )
    session.add(other)
    session.flush()
    cofilings = {}
    for accession, raw in fetched.items():
        cofilings[accession] = raw.model_copy(
            update={
                "raw_bytes": _DELIVERY_BODY,
                "canonical_url": str(raw.canonical_url).replace("/123456/", "/999999/"),
                "provider_metadata": raw.provider_metadata | {"issuer_cik": other.cik},
            }
        )
    scoped = replace(manifest, cik=other.cik)
    assert (
        persist_issuer_filing_manifest(session, store, other, scoped, cofilings)["complete"] is True
    )
    accession = manifest.filings[0].accession
    cofilings[accession] = cofilings[accession].model_copy(
        update={"raw_bytes": fetched[accession].raw_bytes}
    )
    blocked = persist_issuer_filing_manifest(session, store, other, scoped, cofilings)
    assert blocked["complete"] is False
    assert (
        blocked["documents"][0]["failure"]["message"]
        == "filing_authentication_failed:content_hash_mismatch"
    )
    assert document.provider_metadata["issuer_cik"] == security.cik


@pytest.mark.parametrize(
    "tail",
    [
        b"</BODY>\n</HTML>\n</TEXT>\n</DOCUMENT>\n",  # Exact captured APPS 10-K boundary.
        b"</body></html>\n</TEXT>\n</DOCUMENT>\n",  # APPS S-8 and HR registration statements.
        b"</body>\n</html>\n",  # ABG/CRSP periodic and HR/XIFR EFFECT filings.
        b"</BODY></HTML>\n</TEXT>\n</DOCUMENT>\n",  # XIFR POS AM.
        b"</Body> \t\r\n</Html>\r\n",
    ],
)
@respx.mock
async def test_terminal_delivery_recognizes_retained_closing_envelopes(session, tail):
    body = _DELIVERY_BODY.replace(b"</body></html>\n", tail)
    fresh = body.replace(tail, _DELIVERY_SCRIPT + tail)
    security, manifest, document, store, _, payload, entry, canonical, _ = await _delivery_case(
        session, retained=body, fresh=fresh
    )
    assert payload["complete"] is True
    assert canonical[document.provider_id].raw_bytes == body
    assert store.get_immutable(entry["delivery_variation"]["object_key"]) == fresh
    assert _delivery_read_failure(security, manifest, document, entry) is None


@pytest.mark.parametrize(
    "change",
    [
        "unpaired_text",
        "unpaired_document",
        "trailing_content",
        "trailing_comment",
        "changed_closing_case",
        "changed_closing_space",
        "xbrl",
        "second_script",
        "after_html",
    ],
)
@respx.mock
async def test_terminal_delivery_closing_envelope_keeps_every_other_byte_significant(
    session, change
):
    tail = b"</BODY>\n</HTML>\n</TEXT>\n</DOCUMENT>\n"
    if change == "unpaired_text":
        tail = b"</BODY>\n</HTML>\n</TEXT>\n"
    elif change == "unpaired_document":
        tail = b"</BODY>\n</HTML>\n</DOCUMENT>\n"
    elif change == "trailing_content":
        tail += b"altered financial data"
    elif change == "trailing_comment":
        tail += b"<!-- other source content -->"
    body = _DELIVERY_BODY.replace(b"</body></html>\n", tail)
    fresh = body.replace(tail, _DELIVERY_SCRIPT + tail)
    if change == "changed_closing_case":
        fresh = fresh.replace(b"</BODY>", b"</body>")
    elif change == "changed_closing_space":
        fresh = fresh.replace(b"</HTML>\n", b"</HTML> \n")
    elif change == "xbrl":
        fresh = fresh.replace(b"FY2025", b"FY2026")
    elif change == "second_script":
        fresh = fresh.replace(_DELIVERY_SCRIPT, _DELIVERY_SCRIPT * 2)
    elif change == "after_html":
        fresh = body.replace(b"</HTML>", b"</HTML>" + _DELIVERY_SCRIPT)
    _, _, _, _, _, payload, entry, _, _ = await _delivery_case(session, retained=body, fresh=fresh)
    assert payload["complete"] is False
    assert "delivery_variation" not in entry


async def _cofiler_scope_case(session, change=None):
    from copy import deepcopy
    from dataclasses import replace

    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    original, manifest, document, store, _, _, _, _, fetched = await _delivery_case(session)
    target = Security(
        ticker="SCOPED",
        name="Scoped target",
        cik="0000999999",
        exchange="NYSE",
        sector="Technology",
        active_from=date(2020, 1, 1),
    )
    session.add(target)
    session.flush()
    own = replace(manifest, cik=target.cik)
    raw = fetched[manifest.filings[0].accession]
    scoped = {
        accession: value.model_copy(
            update={
                "raw_bytes": _DELIVERY_BODY,
                "canonical_url": str(value.canonical_url).replace("/123456/", "/999999/"),
                "provider_metadata": value.provider_metadata | {"issuer_cik": target.cik},
            }
        )
        for accession, value in fetched.items()
    }
    headers = _clock_headers(target, own, own.cutoff)
    prior = persist_issuer_filing_manifest(
        session, store, target, own, scoped, clock_headers=headers
    )
    assert prior["complete"] is True
    prior_copy = deepcopy(prior)
    observed = own.cutoff
    snapshot_security = target.id
    if change == "future":
        observed += timedelta(days=1)
    elif change == "wrong_security":
        snapshot_security = original.id
    elif change == "manifest_hash":
        prior["manifest_hash"] = "invalid"
    elif change == "entry_hash":
        prior["documents"][0]["sha256"] = "0" * 64
    elif change == "entry_issuer":
        prior["documents"][0]["fetch_provenance"]["issuer_cik"] = original.cik
    elif change == "entry_form":
        prior["documents"][0]["fetch_provenance"]["form"] = "8-K"
    elif change == "recursive":
        prior["documents"][0]["delivery_variation"] = {"retained_scope": {}}
    elif change == "clock_url":
        prior["clock_sources"][raw.provider_id]["source_url"] = str(
            headers[raw.provider_id].canonical_url
        ).replace("www.sec.gov", "evil.example")
    elif change == "clock_issuer":
        prior["clock_sources"][raw.provider_id]["source_url"] = str(
            headers[raw.provider_id].canonical_url
        ).replace("/999999/", "/123456/")
    elif change == "clock_corrupt":
        store.objects[prior["clock_sources"][raw.provider_id]["object_key"]] += b"bad"
    if change not in {None, "manifest_hash"}:
        prior["manifest_hash"] = issuer_filing_manifest_hash(prior)
    snapshot = FundamentalSnapshot(
        security_id=snapshot_security,
        as_of=observed,
        period_end=date(2026, 6, 30),
        fiscal_period="Q2",
        calculation_version="scope-test",
        metrics={"sec_filing_evidence_manifest": prior},
    )
    if change != "missing":
        session.add(snapshot)
        session.flush()
    current = replace(own, cutoff=own.cutoff + timedelta(hours=2))
    scoped[raw.provider_id] = scoped[raw.provider_id].model_copy(
        update={
            "raw_bytes": raw.raw_bytes,
            "first_seen_at": current.cutoff,
            "retrieved_at": current.cutoff,
        }
    )
    canonical = {}
    payload = persist_issuer_filing_manifest(
        session, store, target, current, scoped, clock_headers=headers, canonical_filings=canonical
    )
    return target, current, document, store, payload, canonical, snapshot, prior_copy, scoped


@respx.mock
async def test_cofiler_delivery_reuses_authenticated_target_scope_without_relabeling(session):
    from quant_research.services.fundamentals import fundamental_decision_metrics

    (
        target,
        manifest,
        document,
        store,
        payload,
        canonical,
        snapshot,
        prior,
        fetched,
    ) = await _cofiler_scope_case(session)
    entry = payload["documents"][0]
    assert payload["complete"] is True
    scope = entry["delivery_variation"]["retained_scope"]
    assert scope["snapshot_id"] == str(snapshot.id)
    assert scope["entry"] == prior["documents"][0]
    assert entry["fetch_provenance"] == prior["documents"][0]["fetch_provenance"]
    assert document.provider_metadata["issuer_cik"] == "0000123456"
    assert canonical[document.provider_id].provider_metadata["issuer_cik"] == "0000123456"
    assert entry["fetch_provenance"]["issuer_cik"] == target.cik
    assert canonical[document.provider_id].raw_bytes == _DELIVERY_BODY
    assert snapshot.metrics["sec_filing_evidence_manifest"] == prior
    filing = manifest.filings[0]
    assert (
        manifest_entry_authentication_failure(
            entry,
            document,
            accession=filing.accession,
            form=filing.form,
            primary_document=filing.primary_document,
            issuer_cik=target.cik,
            accepted_at=filing.accepted_at,
            public_available_at=filing.available_at,
            manifest_cutoff=manifest.cutoff,
        )
        is None
    )
    assert fundamental_decision_metrics(
        {"sec_filing_evidence_manifest": payload}
    ) == fundamental_decision_metrics({"sec_filing_evidence_manifest": prior})
    replay = persist_issuer_filing_manifest(
        session,
        store,
        target,
        manifest,
        fetched,
        clock_headers=_clock_headers(target, manifest, manifest.cutoff),
    )
    assert replay["documents"] == payload["documents"]


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "future",
        "wrong_security",
        "manifest_hash",
        "entry_hash",
        "entry_issuer",
        "entry_form",
        "recursive",
        "clock_url",
        "clock_issuer",
        "clock_corrupt",
    ],
)
@respx.mock
async def test_cofiler_delivery_requires_exact_prior_target_proof(session, change):
    _, _, _, _, payload, canonical, _, _, _ = await _cofiler_scope_case(session, change)
    assert payload["complete"] is False
    assert payload["documents"][0]["status"] == "unresolved"
    assert payload["documents"][0]["accession"] not in canonical


@pytest.mark.parametrize(
    "change",
    [
        "snapshot",
        "observed_at",
        "manifest_hash",
        "entry",
        "clock_header",
        "clock_source",
        "missing_cutoff",
        "early_cutoff",
        "deleted_snapshot",
        "detached",
    ],
)
@respx.mock
async def test_cofiler_delivery_reader_revalidates_target_proof(session, change):
    from copy import deepcopy
    from uuid import uuid4

    target, manifest, document, _, payload, _, snapshot, _, _ = await _cofiler_scope_case(session)
    entry = deepcopy(payload["documents"][0])
    scope = entry["delivery_variation"]["retained_scope"]
    cutoff = manifest.cutoff
    if change == "snapshot":
        scope["snapshot_id"] = str(uuid4())
    elif change == "observed_at":
        scope["observed_at"] = manifest.cutoff.isoformat()
    elif change == "manifest_hash":
        scope["manifest_hash"] = "bad"
    elif change == "entry":
        scope["entry"]["fetch_provenance"]["issuer_cik"] = "0000123456"
    elif change == "clock_header":
        scope["clock_header_base64"] = "Y29ycnVwdA=="
    elif change == "clock_source":
        scope["clock_source"]["source_url"] = "https://evil.example/header"
    elif change == "missing_cutoff":
        cutoff = None
    elif change == "early_cutoff":
        cutoff = snapshot.as_of - timedelta(seconds=1)
    elif change == "deleted_snapshot":
        from sqlalchemy import delete

        session.execute(delete(FundamentalSnapshot).where(FundamentalSnapshot.id == snapshot.id))
        session.flush()
    elif change == "detached":
        session.expunge(document)
    filing = manifest.filings[0]
    assert (
        manifest_entry_authentication_failure(
            entry,
            document,
            accession=filing.accession,
            form=filing.form,
            primary_document=filing.primary_document,
            issuer_cik=target.cik,
            accepted_at=filing.accepted_at,
            public_available_at=filing.available_at,
            manifest_cutoff=cutoff,
        )
        is not None
    )


@respx.mock
async def test_cofiler_delivery_replays_original_scope_after_bounded_history_fills(session):
    from dataclasses import replace

    target, manifest, document, store, payload, _, original, _, fetched = await _cofiler_scope_case(
        session
    )
    for offset in range(9):
        session.add(
            FundamentalSnapshot(
                security_id=target.id,
                as_of=manifest.cutoff + timedelta(seconds=offset),
                period_end=date(2026, 6, 30),
                fiscal_period="Q2",
                calculation_version="scope-replay",
                metrics={"sec_filing_evidence_manifest": payload},
            )
        )
    session.flush()
    current = replace(manifest, cutoff=manifest.cutoff + timedelta(hours=1))
    result = persist_issuer_filing_manifest(session, store, target, current, fetched)
    assert result["complete"] is True
    scope = result["documents"][0]["delivery_variation"]["retained_scope"]
    assert scope["snapshot_id"] == str(original.id)
    assert "delivery_variation" not in scope["entry"]


@pytest.mark.parametrize("current_first", [False, True])
@pytest.mark.parametrize(
    "state",
    [
        "both",
        "legacy_only",
        "missing_current_proof",
        "changed_visible_text",
        "changed_hidden_attribute",
    ],
)
@respx.mock
async def test_delivery_selects_matching_normalization_not_arbitrary_provider_row(
    session, monkeypatch, state, current_first
):
    from hashlib import sha256

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    now = datetime.now(UTC).replace(microsecond=0)
    body = (
        b'<html><body><p data-period="FY2025">Original statement.</p>'
        b"<div>Footnote disclosure.</div></body></html>\n"
    )
    respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
        return_value=Response(200, content=body)
    )
    manifest, fetched = await _fetch_manifest(security, now)
    accession = manifest.filings[0].accession
    raw = fetched[accession]
    store = MemoryObjectStore()

    def old_normalizer(value):
        normalized = normalize_document(value)
        return normalized.model_copy(update={"text": "Original statement."})

    current = None
    if current_first and state != "legacy_only":
        current = DocumentIngestor(session, store).ingest(raw).record
    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_documents, "NORMALIZATION_CONTRACT_SHA256", "legacy-contract")
        legacy.setattr(pipeline_documents, "normalize_document", old_normalizer)
        old = (
            DocumentIngestor(session, store)
            .ingest(raw.model_copy(update={"retrieved_at": now + timedelta(hours=1)}))
            .record
        )
    before = (
        old.id,
        old.sha256,
        old.normalized_text_sha256,
        old.normalized_text,
        dict(old.provider_metadata),
    )
    if state != "legacy_only":
        if current is None:
            current = DocumentIngestor(session, store).ingest(raw).record
        assert current.id != old.id and current.sha256 == old.sha256
        assert current.normalized_text_sha256 != old.normalized_text_sha256
        assert old.retrieved_at > current.retrieved_at
        if state == "missing_current_proof":
            current.provider_metadata = {
                k: v
                for k, v in current.provider_metadata.items()
                if k != NORMALIZATION_PROOF_METADATA_KEY
            }
    fresh = body.replace(b"</body>", _DELIVERY_SCRIPT + b"</body>")
    if state == "changed_visible_text":
        fresh = fresh.replace(b"Footnote disclosure.", b"Changed economic disclosure.")
    elif state == "changed_hidden_attribute":
        fresh = fresh.replace(b"FY2025", b"FY2026")
    updated = fetched | {accession: raw.model_copy(update={"raw_bytes": fresh})}
    canonical = {}
    payload = persist_issuer_filing_manifest(
        session, store, security, manifest, updated, canonical_filings=canonical
    )
    entry = payload["documents"][0]
    if state == "both":
        assert entry["status"] == "persisted"
        assert entry["document_id"] == str(current.id)
        assert (
            entry["fetch_provenance"]["normalized_text_sha256"]
            == sha256(normalize_document(raw).text.encode()).hexdigest()
        )
        assert canonical[accession].raw_bytes == body
        assert _delivery_read_failure(security, manifest, current, entry) is None
    else:
        assert entry["status"] == "unresolved"
        assert accession not in canonical
    assert (
        old.id,
        old.sha256,
        old.normalized_text_sha256,
        old.normalized_text,
        old.provider_metadata,
    ) == before
