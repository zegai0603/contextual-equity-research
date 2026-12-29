from __future__ import annotations

import zlib
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import feedparser
import orjson
import pytest
import respx
from httpx import RemoteProtocolError, Response

import quant_research.adapters.sec as sec_module
from quant_research.adapters.http import ProviderSafetyError
from quant_research.adapters.sec import (
    SEC_PUBLIC_INDEX_MAX_BYTES,
    SEC_PUBLIC_OBSERVED_BASIS,
    SecCompanyFactsSource,
    SecCurrentFilingsError,
    SecCurrentFilingsSource,
    SecHistoricalFiling,
    SecIssuerFiling,
    SecTickerReferenceSource,
    issuer_filing_manifest,
    reconciled_sec_acceptance_clock,
    sec_acceptance_header_source_failure,
    sec_submission_header,
)
from quant_research.domain.source_schemas import RawDocument

from .source_adapter_support import ATOM


def _sec_header(*, accession: str, form: str, ciks: tuple[str, ...], accepted: str) -> bytes:
    filers = b"".join(
        (b"FILER:\n\n\tCOMPANY DATA:\n\t\tCENTRAL INDEX KEY: " + cik.encode() + b"\n\n")
        for cik in ciks
    )
    return (
        b"<SEC-HEADER>\n"
        + f"<ACCEPTANCE-DATETIME>{accepted}\n".encode()
        + f"ACCESSION NUMBER: {accession}\n".encode()
        + f"CONFORMED SUBMISSION TYPE: {form}\n".encode()
        + filers
        + b"</SEC-HEADER>\n"
    )


def test_reconciled_acceptance_clock_requires_exact_filer_identity() -> None:
    header = sec_submission_header(
        _sec_header(
            accession="0001628280-23-007260",
            form="10-K",
            ciks=("0001895262", "0001169055"),
            accepted="20230309142652",
        )
    )
    assert header is not None
    assert header.cik == "0001895262"
    assert header.filer_ciks == ("0001895262", "0001169055")

    api_accepted_at = datetime(2023, 3, 9, 14, 26, 52, tzinfo=UTC)
    clock = reconciled_sec_acceptance_clock(
        api_accepted_at,
        header,
        accession="0001628280-23-007260",
        cik="0001169055",
        form="10-K",
    )
    assert clock is not None
    assert clock.accepted_at == datetime(2023, 3, 9, 19, 26, 52, tzinfo=UTC)
    assert clock.api_accepted_at == api_accepted_at
    assert (
        reconciled_sec_acceptance_clock(
            api_accepted_at,
            header,
            accession="0001628280-23-007260",
            cik="0000000001",
            form="10-K",
        )
        is None
    )
    assert (
        reconciled_sec_acceptance_clock(
            api_accepted_at,
            header,
            accession="0001628280-23-007260",
            cik="0001169055",
            form="10-Q",
        )
        is None
    )


def test_acceptance_header_source_authenticates_retained_complete_submission() -> None:
    accession = "0000101778-23-000030"
    # Exact retained historical-input-builder.v7 envelope; raw_bytes keeps only the closed
    # SEC-HEADER of the 22 MB submission whose sha256 is
    # 709f9fef6d00aff1616571d787cebbb80be69dd030580a32326503c203e75ccf.
    fixtures = Path(__file__).parent / "fixtures/sec_headers"
    body = (fixtures / f"mro-{accession}-retained-submission.json").read_bytes()
    assert sha256(body).hexdigest() == (
        "324f216d318cc8fc50e456240b04b77ec5ab231def9851c09422276124a93703"
    )
    raw = RawDocument.model_validate(orjson.loads(body))

    # Retained historical complete submissions use a direct hyphenated accession
    # path and may carry a co-registrant envelope CIK.  The SEC header binds target
    # FILER identity separately.
    assert str(raw.canonical_url).endswith(f"/{accession}.txt")
    assert sec_acceptance_header_source_failure(raw, accession=accession, form="10-K") is None
    assert (
        sec_acceptance_header_source_failure(
            raw.model_copy(update={"provider_metadata": raw.provider_metadata | {"form": "10-Q"}}),
            accession=accession,
            form="10-K",
        )
        == "sec_header_authentication_failed:metadata_form_mismatch"
    )
    assert (
        sec_acceptance_header_source_failure(
            raw.model_copy(
                update={
                    "canonical_url": "https://example.com/forged",
                    "provider_metadata": raw.provider_metadata
                    | {"authenticated_origin": "https://example.com"},
                }
            ),
            accession=accession,
            form="10-K",
        )
        == "sec_header_authentication_failed:authenticated_origin_mismatch"
    )
    assert (
        sec_acceptance_header_source_failure(
            raw.model_copy(
                update={
                    "canonical_url": (
                        "https://www.sec.gov/Archives/edgar/data/101778/"
                        "000010177823000030/primary.htm"
                    )
                }
            ),
            accession=accession,
            form="10-K",
        )
        == "sec_header_authentication_failed:accession_path_mismatch"
    )
    assert (
        sec_acceptance_header_source_failure(
            raw.model_copy(
                update={"provider_metadata": raw.provider_metadata | {"issuer_cik": "1"}}
            ),
            accession=accession,
            form="10-K",
        )
        == "sec_header_authentication_failed:metadata_issuer_cik_mismatch"
    )
    nested_complete = raw.model_copy(
        update={
            "canonical_url": (
                "https://www.sec.gov/Archives/edgar/data/101778/"
                "000010177823000030/0000101778-23-000030.txt"
            )
        }
    )
    assert (
        sec_acceptance_header_source_failure(nested_complete, accession=accession, form="10-K")
        is None
    )


def test_submission_header_ignores_filer_text_outside_closed_sec_header() -> None:
    content = (
        _sec_header(
            accession="0000000001-24-000001",
            form="10-K",
            ciks=("0000000001",),
            accepted="20240308163000",
        )
        + b"<DOCUMENT>\n<TEXT>\nFILER:\n CENTRAL INDEX KEY: 0000000002\n</TEXT>\n</DOCUMENT>"
    )
    header = sec_submission_header(content)

    assert header is not None
    assert header.filer_ciks == ("0000000001",)
    assert (
        reconciled_sec_acceptance_clock(
            datetime(2024, 3, 8, 21, 30, tzinfo=UTC),
            header,
            accession="0000000001-24-000001",
            cik="0000000002",
            form="10-K",
        )
        is None
    )
    assert sec_submission_header(content.replace(b"</SEC-HEADER>", b"")) is None


@pytest.mark.parametrize(
    ("receipt", "receipt_sha256", "accession", "form", "ciks", "accepted"),
    [
        (
            "ne-0001628280-23-007260-index-headers.html",
            "1019002c317517aaf20665cfc1eb9c8f307901ced43bbcfa88417f60e5cac306",
            "0001628280-23-007260",
            "10-K",
            ("0001895262", "0001169055"),
            datetime(2023, 3, 9, 19, 26, 52, tzinfo=UTC),
        ),
        (
            "mro-0000101778-23-000030-index-headers.html",
            "e14015bea38137ae22fe1b29d0063efc8c823c48331b12da6bc9fb2b7f5ced42",
            "0000101778-23-000030",
            "10-K",
            ("0000101778",),
            datetime(2023, 2, 16, 21, 12, 52, tzinfo=UTC),
        ),
        (
            "mro-0000101778-24-000094-index-headers.html",
            "ee6d152a8d4d1596b6a320cd9f5ad76b4a3d4dae92356b7e8e7af5bf76c495ca",
            "0000101778-24-000094",
            "8-K",
            ("0000101778",),
            datetime(2024, 5, 1, 20, 36, 28, tzinfo=UTC),
        ),
    ],
)
def test_submission_header_parses_retained_native_index_receipts(
    receipt: str,
    receipt_sha256: str,
    accession: str,
    form: str,
    ciks: tuple[str, ...],
    accepted: datetime,
) -> None:
    # Exact SEC index-header responses captured 2026-09-06.
    body = (Path(__file__).parent / "fixtures/sec_headers" / receipt).read_bytes()
    assert sha256(body).hexdigest() == receipt_sha256
    header = sec_submission_header(body)

    assert header is not None
    assert (header.accession, header.form, header.filer_ciks, header.accepted_at) == (
        accession,
        form,
        ciks,
        accepted,
    )
    assert (
        reconciled_sec_acceptance_clock(
            accepted,
            header,
            accession=accession,
            cik=ciks[-1],
            form=form,
        )
        is not None
    )


@respx.mock
async def test_index_header_retains_api_provenance_without_fetching_full_submission() -> None:
    filing = SecIssuerFiling(
        accession="0001628280-23-007260",
        form="10-K",
        accepted_at=datetime(2023, 3, 9, 14, 26, 52, tzinfo=UTC),
        primary_document="ne-20221231.htm",
    )
    url = (
        "https://www.sec.gov/Archives/edgar/data/1169055/000162828023007260/"
        "0001628280-23-007260-index-headers.html"
    )
    body = _sec_header(
        accession=filing.accession,
        form=filing.form,
        ciks=("0001895262", "0001169055"),
        accepted="20230309142652",
    )
    route = respx.get(url).mock(return_value=Response(200, content=body))
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        document = await source.get_filing_index_header("0001169055", filing)
    finally:
        await source.client.close()

    assert route.call_count == 1
    assert document.raw_bytes == body
    assert str(document.canonical_url) == url
    assert document.published_at == datetime(2023, 3, 9, 19, 26, 52, tzinfo=UTC)
    assert document.first_seen_at == document.retrieved_at
    assert document.provider_metadata["acceptance_source"] == "index_header"
    assert document.provider_metadata["api_accepted_at"] == "2023-03-09T14:26:52+00:00"
    assert document.provider_metadata["index_header_raw_sha256"] == sha256(body).hexdigest()


@respx.mock
async def test_indexed_filing_accepts_a_matching_second_filer() -> None:
    filing = SecHistoricalFiling(
        cik="0001169055",
        company_name="",
        form="10-K",
        filed_date=date(2023, 3, 9),
        archive_path="edgar/data/1169055/0001628280-23-007260.txt",
    )
    url = "https://www.sec.gov/Archives/edgar/data/1169055/0001628280-23-007260.txt"
    respx.get(url).mock(
        return_value=Response(
            200,
            content=_sec_header(
                accession=filing.accession,
                form=filing.form,
                ciks=("0001895262", "0001169055"),
                accepted="20230309142652",
            ),
        )
    )
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        document = await source.get_indexed_filing(filing)
    finally:
        await source.client.close()

    assert document.provider_metadata["issuer_cik"] == "0001169055"
    assert document.published_at == datetime(2023, 3, 9, 19, 26, 52, tzinfo=UTC)


def test_manifest_acceptance_overrides_apply_before_cutoff_selection() -> None:
    api_accepted_at = datetime(2024, 5, 1, 16, 36, 28, tzinfo=UTC)
    submissions = {
        "cik": "0000123456",
        "filings": {
            "recent": {
                "accessionNumber": ["0000123456-24-000001"],
                "form": ["10-Q"],
                "acceptanceDateTime": [api_accepted_at.isoformat()],
                "primaryDocument": ["quarterly.htm"],
            }
        },
    }
    manifest = issuer_filing_manifest(
        submissions,
        "0000123456",
        datetime(2024, 5, 1, 17, tzinfo=UTC),
        acceptance_overrides={"0000123456-24-000001": datetime(2024, 5, 1, 20, 36, 28, tzinfo=UTC)},
    )
    assert manifest.metadata_complete is False
    assert manifest.incomplete_reason == "latest_periodic_filing_not_in_recent_manifest"


def _sec_atom(entries: list[tuple[str, datetime, str]]) -> bytes:
    body = "".join(
        (
            "<entry>"
            f"<title>{provider_id} filing</title>"
            f"<id>urn:sec:{provider_id}</id>"
            f"<updated>{published.isoformat().replace('+00:00', 'Z')}</updated>"
            f'<category term="{form}" />'
            f'<link href="https://www.sec.gov/Archives/{provider_id}-index.html" />'
            "</entry>"
        )
        for provider_id, published, form in entries
    )
    return f'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">{body}</feed>'.encode()


def _sec_atom_with_urls(
    entries: list[tuple[str, str, datetime, str, str]],
) -> bytes:
    body = "".join(
        (
            "<entry>"
            f"<title>{title}</title>"
            f"<id>{entry_id}</id>"
            f"<updated>{published.isoformat().replace('+00:00', 'Z')}</updated>"
            f'<category term="{form}" />'
            f'<link href="{url}" />'
            "</entry>"
        )
        for title, entry_id, published, form, url in entries
    )
    return f'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">{body}</feed>'.encode()


@respx.mock
async def test_sec_native_form_streams_recover_deep_replay_with_amendments(monkeypatch) -> None:
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 6, 12, tzinfo=UTC)

    monkeypatch.setattr(sec_module, "datetime", FrozenDatetime)
    fixture_dir = Path(__file__).parent / "fixtures/sec"
    fixtures = {
        ("8-K", "0"): (fixture_dir / "current-8-K-0.atom").read_bytes(),
        ("8-K", "100"): (fixture_dir / "current-8-K-100.atom").read_bytes(),
        ("10-K", "0"): (fixture_dir / "current-10-K-0.atom").read_bytes(),
    }
    assert sha256(fixtures[("8-K", "0")]).hexdigest() == (
        "51c1c49b552269e3b1fd9564c408e32d3d7c968426677dba1dc8d8718f93bc08"
    )
    known = frozenset(
        entry.link.rsplit("/", 1)[1]
        for body in fixtures.values()
        for entry in feedparser.parse(body).entries
    )
    assert any(
        entry.category == "8-K/A"
        for body in fixtures.values()
        for entry in feedparser.parse(body).entries
    )

    def page(request):
        params = request.url.params
        if "type" not in params:
            assert params["start"] == "0"
            return Response(
                200, content=_sec_atom([("ownership", datetime(2026, 10, 6, 9, tzinfo=UTC), "4")])
            )
        return Response(200, content=fixtures.get((params["type"], params["start"]), _sec_atom([])))

    route = respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=page
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1000)
    source.unfiltered_offset_limit = 100
    try:
        result = await source.poll(
            datetime(2026, 10, 2, 15, 30, tzinfo=UTC), known_provider_ids=known
        )
    finally:
        await source.client.close()
    assert result.documents == ()
    assert result.metadata_pages == route.call_count == 10
    assert {call.request.url.params.get("type") for call in route.calls} == (
        source.allowed_forms | {None}
    )
    assert result.next_cursor == result.coverage_through
    assert result.backlog_remaining is False
    assert result.followup_requests == 0


@pytest.mark.parametrize("document_budget", [1, 2])
@respx.mock
async def test_sec_filtered_forms_preserve_global_timestamp_group(document_budget) -> None:
    cursor = datetime(2026, 8, 5, 12, tzinfo=UTC)
    boundary = cursor + timedelta(minutes=1)

    def page(request):
        params = request.url.params
        if "type" not in params:
            entries = [("unrelated", boundary, "4")]
        elif params["start"] == "0" and params["type"] in {"10-K", "10-Q"}:
            form = params["type"]
            entries = [(form, boundary, form + "/A")]
        else:
            entries = []
        return Response(200, content=_sec_atom(entries))

    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(side_effect=page)
    body_route = respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(200, text="<html>native filing body</html>")
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1000)
    source.unfiltered_offset_limit = 100
    source.max_documents = document_budget
    try:
        if document_budget == 1:
            with pytest.raises(SecCurrentFilingsError, match="timestamp_group_exceeds_budget"):
                await source.poll(cursor)
            assert body_route.call_count == 0
        else:
            result = await source.poll(cursor)
            assert {document.provider_metadata["form"] for document in result.documents} == {
                "10-K/A",
                "10-Q/A",
            }
            assert result.next_cursor == result.coverage_through
    finally:
        await source.client.close()


@respx.mock
async def test_sec_filtered_streams_share_page_budget_and_fail_closed() -> None:
    cursor = datetime(2026, 8, 5, 12, tzinfo=UTC)
    route = respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(200, content=_sec_atom([("ownership", cursor + timedelta(minutes=1), "4")])),
            Response(200, content=_sec_atom([])),
        ]
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1000)
    source.unfiltered_offset_limit = 100
    source.max_pages = 2
    try:
        with pytest.raises(SecCurrentFilingsError, match="cursor_not_reached"):
            await source.poll(cursor)
    finally:
        await source.client.close()
    assert route.call_count == 2
    assert route.calls[1].request.url.params["type"] == "10-K"


@respx.mock
async def test_sec_filtered_stream_rejects_different_admitted_form() -> None:
    cursor = datetime(2026, 8, 5, 12, tzinfo=UTC)
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        return_value=Response(
            200, content=_sec_atom([("wrong-stream", cursor + timedelta(minutes=1), "10-Q")])
        )
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1000)
    source.unfiltered_offset_limit = 0
    try:
        with pytest.raises(SecCurrentFilingsError, match="current_feed_filter_mismatch"):
            await source.poll(cursor)
    finally:
        await source.client.close()


@respx.mock
async def test_sec_html_success_cannot_prove_exhausted_feed() -> None:
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        return_value=Response(200, text="<html>temporarily unavailable</html>")
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        with pytest.raises(SecCurrentFilingsError, match="invalid_current_feed"):
            await source.poll(datetime(2026, 8, 5, 12, tzinfo=UTC))
    finally:
        await source.client.close()


@pytest.mark.parametrize("form", ["10-Q", "10-Q/A", "10-K/A", "20-F/A", "40-F/A"])
@respx.mock
async def test_sec_feed_parses_and_fetches_filing(form: str) -> None:
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(
                200,
                content=ATOM.replace(b"10-Q", form.encode()),
                headers={"content-type": "application/atom+xml"},
            ),
            Response(200, content=_sec_atom([])),
        ]
    )
    respx.get("https://www.sec.gov/Archives/example-index.html").mock(
        return_value=Response(
            200,
            text=(
                "<table><tr><td>1</td><td>Quarterly report</td>"
                "<td><a href='/ix?doc=/Archives/example-10q.htm'>example-10q.htm</a></td>"
                f"<td>{form}</td></tr></table>"
            ),
        )
    )
    respx.get("https://www.sec.gov/Archives/example-10q.htm").mock(
        return_value=Response(200, text="<html><p>Primary filing body</p></html>")
    )
    source = SecCurrentFilingsSource("Contextual test@example.com")
    try:
        result = await source.poll(datetime(2026, 8, 5, 11, tzinfo=UTC))
    finally:
        await source.client.close()
    assert len(result.documents) == 1
    assert result.documents[0].provider_metadata["form"] == form
    assert str(result.documents[0].canonical_url) == "https://www.sec.gov/Archives/example-10q.htm"
    assert result.documents[0].provider_metadata["primary_document_resolved"] is True
    assert b"Primary filing body" in result.documents[0].raw_bytes


@pytest.mark.parametrize("form", ["8-K", "8-K/A", "6-K", "6-K/A"])
@respx.mock
async def test_sec_event_feed_retains_authenticated_same_accession_exhibits(form: str) -> None:
    accession = "0001104659-26-111403"
    index_url = (
        f"https://www.sec.gov/Archives/edgar/data/1750/000110465926111403/{accession}-index.htm"
    )
    public_at = datetime(2026, 9, 28, 20, 58, 22, tzinfo=UTC)
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(
                200,
                content=_sec_atom_with_urls(
                    [
                        ("AAR results", f"urn:sec:{accession}", public_at, form, index_url),
                    ]
                ),
            ),
            Response(200, content=_sec_atom([])),
        ]
    )
    body = _sec_header(
        accession=accession, form=form, ciks=("0000001750",), accepted="20260928165822"
    ) + (
        b"<DOCUMENT>\n<TYPE>"
        + form.encode()
        + b"\n<FILENAME>event.htm\n<TEXT><p>See Exhibit99.1.</p></TEXT>\n</DOCUMENT>\n"
        b"<DOCUMENT>\n<TYPE>EX-99.1\n<FILENAME>release.htm\n"
        b"<TEXT><p>Authenticated earnings release.</p></TEXT>\n</DOCUMENT>"
    )
    canonical_url = f"https://www.sec.gov/Archives/edgar/data/1750/{accession}.txt"
    filing_route = respx.get(canonical_url).mock(
        return_value=Response(200, content=body, headers={"content-type": "text/plain"})
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        result = await source.poll(public_at - timedelta(minutes=1))
    finally:
        await source.client.close()
    (raw,) = result.documents
    assert str(raw.canonical_url) == canonical_url
    assert raw.provider_id == f"{accession}:complete-submission"
    assert raw.published_at == raw.effective_at == public_at
    assert raw.raw_bytes == body
    assert raw.provider_metadata["complete_submission"] is True
    assert raw.provider_metadata["issuer_cik"] == "0000001750"
    assert raw.provider_metadata["header_accepted_at"] == public_at.isoformat()
    assert raw.provider_metadata["acceptance_source"] == "submission_header"
    from quant_research.processing.normalize import normalize_document

    assert "Authenticated earnings release." in normalize_document(raw).text
    assert filing_route.call_count == result.followup_requests == 1


@pytest.mark.parametrize(("batch_limit", "followup_limit"), [(1, 1_000), (50, 1_000), (50, 3)])
@pytest.mark.parametrize("prior_primary", [False, True])
@respx.mock
async def test_oversize_complete_event_retains_primary_and_continues_siblings(
    session, batch_limit: int, followup_limit: int, prior_primary: bool
) -> None:
    from quant_research.orchestration.source_assets import (
        _known_sec_provider_ids,
        _record_success_cursor,
    )
    from quant_research.services.pipeline_documents import DocumentIngestor
    from quant_research.storage import MemoryObjectStore

    accession = "0001104659-26-111403"
    sibling = "0001104659-26-111404"
    public_at = datetime(2026, 9, 28, 20, 58, 22, tzinfo=UTC)
    directory = "https://www.sec.gov/Archives/edgar/data/1750/000110465926111403"
    index_url = f"{directory}/{accession}-index.htm"
    entries = [
        ("Large event", "urn:sec:large", public_at, "8-K", index_url),
        (
            "Next event",
            "urn:sec:next",
            public_at + timedelta(minutes=1),
            "8-K",
            f"https://www.sec.gov/Archives/edgar/data/1750/000110465926111404/{sibling}-index.htm",
        ),
    ]
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(200, content=_sec_atom_with_urls(entries)),
            Response(200, content=_sec_atom([])),
            Response(200, content=_sec_atom_with_urls(entries)),
            Response(200, content=_sec_atom([])),
        ]
    )
    complete_route = respx.get(
        f"https://www.sec.gov/Archives/edgar/data/1750/{accession}.txt"
    ).mock(return_value=Response(200, content=b"x" * 20_000_001))
    respx.get(index_url).mock(
        return_value=Response(
            200,
            text=f"<table><tr><td>8-K</td><td><a href='{directory}/event.htm'>"
            "Primary event</a></td></tr></table>",
        )
    )
    primary_route = respx.get(f"{directory}/event.htm").mock(
        return_value=Response(200, text="<p>Primary event; see exhibits.</p>")
    )
    sibling_route = respx.get(f"https://www.sec.gov/Archives/edgar/data/1750/{sibling}.txt").mock(
        return_value=Response(
            200,
            content=_sec_header(
                accession=sibling, form="8-K", ciks=("0000001750",), accepted="20260928165922"
            )
            + b"<DOCUMENT>\n<TYPE>8-K\n<TEXT><p>Next event.</p></TEXT>\n</DOCUMENT>",
        )
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1_000)
    source.max_documents = batch_limit
    source.max_followups = followup_limit
    split = batch_limit == 1 or followup_limit == 3
    try:
        first = await source.poll(public_at - timedelta(minutes=1))
        fallback = first.documents[0]
        assert fallback.provider_id == f"{accession}-index.htm"
        assert str(fallback.canonical_url) == f"{directory}/event.htm"
        assert fallback.provider_metadata["complete_submission"] is False
        assert fallback.provider_metadata["complete_submission_limitation"] == (
            "provider_response_too_large"
        )
        assert fallback.provider_metadata["primary_document_resolved"] is True
        assert "acceptance_source" not in fallback.provider_metadata
        assert fallback.published_at == fallback.effective_at == public_at
        assert first.followup_requests == (3 if split else 4)
        assert first.followup_requests <= followup_limit
        ingestor = DocumentIngestor(session, MemoryObjectStore())
        prior_metadata = {
            key: value
            for key, value in fallback.provider_metadata.items()
            if not key.startswith("complete_submission")
        }
        stored = ingestor.ingest(
            fallback.model_copy(update={"provider_metadata": prior_metadata})
            if prior_primary
            else fallback
        )
        assert stored is not None
        frozen_metadata = stored.record.provider_metadata.copy()
        if prior_primary:
            assert ingestor.ingest(fallback) is None
            assert not _known_sec_provider_ids(
                session, adapter=source, source=stored.record.source, cursor=public_at
            )
        _record_success_cursor(
            session,
            source=stored.record.source,
            cursor_row=None,
            cursor_value=first.next_cursor.isoformat(),
            cursor_before=(public_at - timedelta(minutes=1)).isoformat(),
            adapter=source,
            sec_result=first,
        )
        assert stored.record.provider_metadata == frozen_metadata
        known = _known_sec_provider_ids(
            session, adapter=source, source=stored.record.source, cursor=public_at
        )
        assert known == frozenset({f"{accession}-index.htm"})
        if split:
            assert first.backlog_remaining is True
            assert first.next_cursor == public_at
            second = await source.poll(first.next_cursor, known_provider_ids=known)
            assert [document.provider_id for document in second.documents] == [
                f"{sibling}:complete-submission"
            ]
            assert second.backlog_remaining is False
            assert second.next_cursor == second.coverage_through
        else:
            assert [document.provider_id for document in first.documents] == [
                f"{accession}-index.htm",
                f"{sibling}:complete-submission",
            ]
            assert first.backlog_remaining is False
            assert first.next_cursor == first.coverage_through
        assert (
            complete_route.call_count == primary_route.call_count == sibling_route.call_count == 1
        )
    finally:
        await source.client.close()


@pytest.mark.parametrize("form", ["10-Q", "8-K"])
@respx.mock
async def test_oversize_primary_keeps_index_and_advances_poll(form: str) -> None:
    accession = "0001104659-26-111403"
    sibling = "0001104659-26-111404"
    public_at = datetime(2026, 9, 28, 20, 58, 22, tzinfo=UTC)
    directory = "https://www.sec.gov/Archives/edgar/data/1750/000110465926111403"
    index_url = f"{directory}/{accession}-index.htm"
    sibling_directory = "https://www.sec.gov/Archives/edgar/data/1750/000110465926111404"
    entries = [
        ("Large filing", "urn:sec:large", public_at, form, index_url),
        (
            "Next filing",
            "urn:sec:next",
            public_at + timedelta(minutes=1),
            "10-Q",
            f"{sibling_directory}/{sibling}-index.htm",
        ),
    ]
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(200, content=_sec_atom_with_urls(entries)),
            Response(200, content=_sec_atom([])),
            Response(200, content=_sec_atom_with_urls(entries)),
            Response(200, content=_sec_atom([])),
        ]
    )
    complete_route = respx.get(
        f"https://www.sec.gov/Archives/edgar/data/1750/{accession}.txt"
    ).mock(return_value=Response(200, content=b"x" * 20_000_001))
    index_body = (
        f"<table><tr><td>{form}</td><td><a href='{directory}/large.htm'>"
        "Primary filing</a></td></tr></table>"
    )
    respx.get(index_url).mock(return_value=Response(200, text=index_body))
    primary_route = respx.get(f"{directory}/large.htm").mock(
        return_value=Response(200, content=b"x" * 20_000_001)
    )
    respx.get(f"{sibling_directory}/{sibling}-index.htm").mock(
        return_value=Response(
            200,
            text=f"<table><tr><td>10-Q</td><td><a href='{sibling_directory}/next.htm'>"
            "Quarterly report</a></td></tr></table>",
        )
    )
    respx.get(f"{sibling_directory}/next.htm").mock(
        return_value=Response(200, text="<p>Next filing body.</p>")
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        result = await source.poll(public_at - timedelta(minutes=1))
    finally:
        await source.client.close()
    fallback, following = result.documents
    assert fallback.provider_id == f"{accession}-index.htm"
    assert str(fallback.canonical_url) == index_url
    assert fallback.raw_bytes == index_body.encode()
    assert fallback.provider_metadata["primary_document_resolved"] is False
    assert fallback.provider_metadata["primary_document_limitation"] == (
        "provider_response_too_large"
    )
    assert fallback.provider_metadata.get("complete_submission") in (
        (False,) if form == "8-K" else (None,)
    )
    assert b"Next filing body." in following.raw_bytes
    assert following.provider_metadata["primary_document_resolved"] is True
    assert result.backlog_remaining is False
    assert result.next_cursor == result.coverage_through
    assert primary_route.call_count == 1
    assert complete_route.call_count == (1 if form == "8-K" else 0)


@pytest.mark.parametrize("corruption", ["accession", "issuer", "form", "clock", "private"])
@respx.mock
async def test_sec_event_feed_rejects_unproven_submission_identity_and_public_clock(
    corruption: str,
) -> None:
    accession = "0001104659-26-111403"
    public_at = datetime(2026, 9, 28, 20, 58, 22, tzinfo=UTC)
    index_url = (
        f"https://www.sec.gov/Archives/edgar/data/1750/000110465926111403/{accession}-index.htm"
    )
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(
                200,
                content=_sec_atom_with_urls(
                    [
                        ("AAR", "urn:sec:event", public_at, "8-K", index_url),
                    ]
                ),
            ),
            Response(200, content=_sec_atom([])),
        ]
    )
    body = _sec_header(
        accession="0001104659-26-111404" if corruption == "accession" else accession,
        form="6-K" if corruption == "form" else "8-K",
        ciks=("0000001751" if corruption == "issuer" else "0000001750",),
        accepted="20260928165821" if corruption == "clock" else "20260928165822",
    )
    if corruption == "private":
        body = body.replace(b"</SEC-HEADER>", b"<PRIVATE-TO-PUBLIC>\n</SEC-HEADER>")
    respx.get(f"https://www.sec.gov/Archives/edgar/data/1750/{accession}.txt").mock(
        return_value=Response(200, content=body)
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        with pytest.raises(SecCurrentFilingsError) as raised:
            await source.poll(public_at - timedelta(minutes=1))
    finally:
        await source.client.close()
    assert raised.value.code in {
        "historical_filing_authentication",
        "current_filing_authentication",
    }


@respx.mock
async def test_sec_feed_does_not_advance_when_page_budget_misses_prior_cursor() -> None:
    only_newer = ATOM.replace(b"2026-08-05T12:00:00Z", b"2026-08-05T14:00:00Z").replace(
        b"2026-08-05T10:00:00Z", b"2026-08-05T13:00:00Z"
    )
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        return_value=Response(200, content=only_newer)
    )
    filing_route = respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(200, text="<html>must not be fetched</html>")
    )
    source = SecCurrentFilingsSource("Contextual test@example.com")
    source.max_pages = 1
    try:
        with pytest.raises(SecCurrentFilingsError) as raised:
            await source.poll(datetime(2026, 8, 5, 11, tzinfo=UTC))
    finally:
        await source.client.close()
    assert raised.value.code == "cursor_not_reached"
    assert filing_route.call_count == 0


@respx.mock
async def test_sec_metadata_can_reach_cursor_beyond_ten_pages_before_followups() -> None:
    cursor = datetime(2026, 8, 5, 12, tzinfo=UTC)
    pages = [
        Response(
            200,
            content=_sec_atom(
                [
                    (
                        f"newer-{offset}",
                        cursor + timedelta(minutes=12 - offset),
                        "10-Q" if offset == 11 else "S-1",
                    )
                ]
            ),
        )
        for offset in range(12)
    ]
    pages.append(
        Response(
            200,
            content=_sec_atom([("cursor", cursor, "S-1")]),
        )
    )
    feed_route = respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=pages
    )
    filing_route = respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(200, text="<html>filing body</html>")
    )
    source = SecCurrentFilingsSource(
        "Contextual test@example.com", requests_per_second=1_000, page_size=1
    )
    try:
        result = await source.poll(cursor)
    finally:
        await source.client.close()

    assert feed_route.call_count == 13
    assert filing_route.call_count == 1
    assert result.metadata_pages == 13
    assert [item.provider_id for item in result.documents] == ["newer-11-index.html"]
    assert result.next_cursor == result.coverage_through
    assert result.replay_started_at == cursor
    assert result.backlog_remaining is False


@respx.mock
async def test_sec_bounded_batches_converge_oldest_first() -> None:
    cursor = datetime(2026, 8, 5, 12, tzinfo=UTC)
    entries = [
        (f"filing-{minute}", cursor + timedelta(minutes=minute), "10-Q")
        for minute in range(5, 0, -1)
    ] + [("cursor", cursor, "S-1")]
    page = Response(200, content=_sec_atom(entries))
    exhausted = Response(200, content=_sec_atom([]))
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[page, exhausted, page, exhausted, page, exhausted]
    )
    respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(200, text="<html>filing body</html>")
    )

    batches: list[list[str]] = []
    for _ in range(3):
        source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1_000)
        source.max_documents = 2
        try:
            result = await source.poll(cursor)
        finally:
            await source.client.close()
        batches.append([item.provider_id for item in result.documents])
        cursor = result.next_cursor

    assert batches == [
        ["filing-1-index.html", "filing-2-index.html"],
        ["filing-3-index.html", "filing-4-index.html"],
        ["filing-5-index.html"],
    ]
    assert cursor == result.coverage_through
    assert result.backlog_remaining is False


@respx.mock
async def test_sec_replay_known_accessions_do_not_consume_pending_batch() -> None:
    now = datetime.now(UTC)
    base = now - timedelta(hours=2)
    cursor = base + timedelta(minutes=2)
    entries = [
        (f"filing-{minute}", base + timedelta(minutes=minute), "10-Q") for minute in range(5, 0, -1)
    ] + [("floor", now - timedelta(hours=7), "S-1")]
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(200, content=_sec_atom(entries)),
            Response(200, content=_sec_atom([])),
        ]
    )
    respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(200, text="<html>filing body</html>")
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1_000)
    source.max_documents = 2
    try:
        result = await source.poll(
            cursor,
            known_provider_ids=frozenset({"filing-1-index.html", "filing-2-index.html"}),
        )
    finally:
        await source.client.close()

    assert [item.provider_id for item in result.documents] == [
        "filing-3-index.html",
        "filing-4-index.html",
    ]
    assert result.known_replay_item_count == 2
    assert result.pending_item_count == 3
    assert result.next_cursor == base + timedelta(minutes=4)
    assert result.backlog_remaining is True


@respx.mock
async def test_sec_batch_never_splits_identical_published_timestamp() -> None:
    cursor = datetime(2026, 8, 5, 12, tzinfo=UTC)
    first_boundary = cursor + timedelta(minutes=1)
    second_boundary = cursor + timedelta(minutes=2)
    entries = [
        ("same-b", second_boundary, "10-Q"),
        ("same-a", second_boundary, "10-Q"),
        ("oldest", first_boundary, "10-Q"),
        ("cursor", cursor, "S-1"),
    ]
    page = Response(200, content=_sec_atom(entries))
    exhausted = Response(200, content=_sec_atom([]))
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[page, exhausted, page, exhausted]
    )
    respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(200, text="<html>filing body</html>")
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1_000)
    source.max_documents = 2
    try:
        first = await source.poll(cursor)
        second = await source.poll(first.next_cursor)
    finally:
        await source.client.close()

    assert [item.provider_id for item in first.documents] == ["oldest-index.html"]
    assert first.next_cursor == first_boundary
    assert first.backlog_remaining is True
    assert {item.provider_id for item in second.documents} == {
        "same-a-index.html",
        "same-b-index.html",
    }
    assert second.next_cursor == second.coverage_through
    assert second.backlog_remaining is False


@respx.mock
async def test_sec_replay_tolerates_out_of_order_overlapping_pages_and_deduplicates() -> None:
    cursor = datetime(2026, 8, 5, 12, tzinfo=UTC)
    page_one = _sec_atom(
        [
            ("newest", cursor + timedelta(minutes=5), "10-Q"),
            ("overlap", cursor + timedelta(minutes=3), "10-Q"),
            ("out-of-order", cursor + timedelta(minutes=4), "10-Q"),
        ]
    )
    page_two = _sec_atom(
        [
            ("overlap", cursor + timedelta(minutes=3), "10-Q"),
            ("oldest", cursor + timedelta(minutes=1), "10-Q"),
        ]
    )
    old_page = _sec_atom(
        [
            ("old-a", cursor - timedelta(minutes=1), "S-1"),
            ("old-b", cursor - timedelta(minutes=2), "S-1"),
        ]
    )
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(200, content=page_one),
            Response(200, content=page_two),
            Response(200, content=old_page),
        ]
    )
    filing_route = respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(200, text="<html>filing body</html>")
    )
    source = SecCurrentFilingsSource(
        "Contextual test@example.com", requests_per_second=1_000, page_size=3
    )
    try:
        result = await source.poll(cursor)
    finally:
        await source.client.close()

    assert [item.provider_id for item in result.documents] == [
        "oldest-index.html",
        "overlap-index.html",
        "out-of-order-index.html",
        "newest-index.html",
    ]
    assert filing_route.call_count == 4
    assert result.metadata_item_count == 7
    assert result.eligible_item_count == 4
    assert result.next_cursor == result.coverage_through


@respx.mock
async def test_sec_replay_excludes_the_moving_publication_head() -> None:
    now = datetime.now(UTC)
    cursor = now - timedelta(hours=2)
    within_lag = now - timedelta(minutes=5)
    completed = now - timedelta(minutes=20)
    old_page = now - timedelta(hours=7)
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(
                200,
                content=_sec_atom(
                    [
                        ("moving", within_lag, "10-Q"),
                        ("completed", completed, "10-Q"),
                    ]
                ),
            ),
            Response(200, content=_sec_atom([("old", old_page, "S-1")])),
        ]
    )
    respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(200, text="<html>filing body</html>")
    )
    source = SecCurrentFilingsSource(
        "Contextual test@example.com", requests_per_second=1_000, page_size=2
    )
    try:
        result = await source.poll(cursor)
    finally:
        await source.client.close()

    assert [item.provider_id for item in result.documents] == ["completed-index.html"]
    assert result.coverage_through <= now - timedelta(minutes=14)
    assert result.next_cursor == result.coverage_through


@respx.mock
async def test_sec_coalesces_authenticated_multi_registrant_accession_aliases() -> None:
    cursor = datetime(2026, 8, 5, 12, tzinfo=UTC)
    published = cursor + timedelta(minutes=1)
    accession = "0001193125-26-358064"
    filename = f"{accession}-index.htm"
    directory = accession.replace("-", "")
    first_url = f"https://www.sec.gov/Archives/edgar/data/1755672/{directory}/{filename}"
    second_url = f"https://www.sec.gov/Archives/edgar/data/30554/{directory}/{filename}"
    entry_id = f"urn:tag:sec.gov,2008:accession-number={accession}"
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(
                200,
                content=_sec_atom_with_urls(
                    [
                        ("8-K - Corteva", entry_id, published, "8-K", first_url),
                        ("8-K - EIDP", entry_id, published, "8-K", second_url),
                    ]
                ),
            ),
            Response(200, content=_sec_atom([("old", cursor, "S-1")])),
        ]
    )
    filing_route = respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(
            200,
            content=_sec_header(
                accession=accession,
                form="8-K",
                ciks=("0001755672", "0000030554"),
                accepted="20260805080100",
            )
            + b"<DOCUMENT><TYPE>8-K<TEXT>shared authenticated filing</TEXT></DOCUMENT>",
        )
    )
    source = SecCurrentFilingsSource(
        "Contextual test@example.com", requests_per_second=1_000, page_size=2
    )
    try:
        result = await source.poll(cursor)
    finally:
        await source.client.close()

    assert len(result.documents) == 1
    assert result.documents[0].provider_id == f"{accession}:complete-submission"
    assert result.documents[0].provider_metadata["filing_index_url"] == first_url
    assert result.documents[0].provider_metadata["cofiling_index_urls"] == [
        first_url,
        second_url,
    ]
    assert result.documents[0].provider_metadata["cofiling_titles"] == [
        "8-K - Corteva",
        "8-K - EIDP",
    ]
    assert filing_route.call_count == 1


@respx.mock
async def test_sec_rejects_duplicate_accession_with_conflicting_timestamp() -> None:
    cursor = datetime(2026, 8, 5, 12, tzinfo=UTC)
    accession = "0001193125-26-358064"
    filename = f"{accession}-index.htm"
    directory = accession.replace("-", "")
    index_url = f"https://www.sec.gov/Archives/edgar/data/1755672/{directory}/{filename}"
    entry_id = f"urn:tag:sec.gov,2008:accession-number={accession}"
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        return_value=Response(
            200,
            content=_sec_atom_with_urls(
                [
                    ("first", entry_id, cursor + timedelta(minutes=2), "8-K", index_url),
                    ("conflict", entry_id, cursor + timedelta(minutes=1), "8-K", index_url),
                ]
            ),
        )
    )
    filing_route = respx.get(url__startswith="https://www.sec.gov/Archives/").mock(
        return_value=Response(200, text="<html>must not be fetched</html>")
    )
    source = SecCurrentFilingsSource(
        "Contextual test@example.com", requests_per_second=1_000, page_size=2
    )
    try:
        with pytest.raises(SecCurrentFilingsError) as raised:
            await source.poll(cursor)
    finally:
        await source.client.close()

    assert raised.value.code == "duplicate_accession_conflict"
    assert filing_route.call_count == 0


async def test_sec_feed_reports_sanitized_bounded_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = SecCurrentFilingsSource("Contextual test@example.com", retry_attempts=1)

    async def fail_request(url: str, **kwargs: object) -> None:
        del url, kwargs
        raise TimeoutError

    monkeypatch.setattr(source.client, "get", fail_request)
    try:
        with pytest.raises(SecCurrentFilingsError) as raised:
            await source.poll(datetime(2026, 8, 5, 11, tzinfo=UTC))
    finally:
        await source.client.close()

    assert raised.value.code == "provider_deadline"
    assert str(raised.value) == (
        "provider_deadline: SEC poll exceeded its bounded request or total deadline"
    )


@respx.mock
async def test_sec_rejects_off_origin_filing_link() -> None:
    malicious = ATOM.replace(
        b"https://www.sec.gov/Archives/example-index.html",
        b"https://127.0.0.1/private",
    )
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        return_value=Response(200, content=malicious)
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", retry_attempts=1)
    try:
        with pytest.raises(ProviderSafetyError, match="origin is not allowlisted"):
            await source.poll(datetime(2026, 8, 5, 11, tzinfo=UTC))
    finally:
        await source.client.close()


@respx.mock
async def test_sec_reference_maps_ticker_cik_and_exchange() -> None:
    respx.get("https://www.sec.gov/files/company_tickers_exchange.json").mock(
        return_value=Response(
            200,
            json={
                "fields": ["cik", "name", "ticker", "exchange"],
                "data": [[123, "Test Systems", "TEST", "Nasdaq"]],
            },
        )
    )
    source = SecTickerReferenceSource("Contextual test@example.com")
    try:
        rows = await source.get_universe(date(2026, 8, 5))
    finally:
        await source.client.close()
    assert rows[0].cik == "0000000123"
    assert rows[0].ticker == "TEST"
    assert rows[0].exchange == "NASDAQ"


@respx.mock
async def test_sec_reference_retries_partial_response_transfer() -> None:
    route = respx.get("https://www.sec.gov/files/company_tickers_exchange.json").mock(
        side_effect=[
            RemoteProtocolError("peer closed response before the declared content length"),
            Response(
                200,
                json={
                    "fields": ["cik", "name", "ticker", "exchange"],
                    "data": [[123, "Test Systems", "TEST", "Nasdaq"]],
                },
            ),
        ]
    )
    source = SecTickerReferenceSource(
        "Contextual test@example.com", requests_per_second=10, retry_attempts=2
    )
    try:
        rows = await source.get_universe(date(2026, 8, 5))
    finally:
        await source.client.close()

    assert rows[0].ticker == "TEST"
    assert route.call_count == 2


def _ownership_header(form: str, role: str, *, tagged: bool) -> bytes:
    if tagged:
        roles = (
            "<REPORTING-OWNER>\n<CIK>0001228861\n</REPORTING-OWNER>\n"
            f"<{role}>\n<CIK>0001725255\n</{role}>\n"
        )
    else:
        roles = (
            "REPORTING-OWNER:\n\n\tCOMPANY DATA:\n"
            "\t\tCENTRAL INDEX KEY: 0001228861\n\n"
            f"{role if role == 'REPORTING-OWNER' else role.replace('-', ' ')}:\n\n\tCOMPANY DATA:\n"
            "\t\tCENTRAL INDEX KEY: 0001725255\n\n"
        )
    return (
        "<SEC-HEADER>\n<ACCEPTANCE-DATETIME>20260810200237\n"
        "ACCESSION NUMBER: 0001104659-26-093575\n"
        f"CONFORMED SUBMISSION TYPE: {form}\n{roles}</SEC-HEADER>\n"
    ).encode()


@pytest.mark.parametrize("tagged", [True, False])
@pytest.mark.parametrize(
    ("form", "role"),
    [
        ("3", "ISSUER"),
        ("4", "ISSUER"),
        ("4/A", "ISSUER"),
        ("5", "ISSUER"),
        ("144", "SUBJECT-COMPANY"),
        ("144/A", "SUBJECT-COMPANY"),
        ("FWP", "SUBJECT-COMPANY"),
        ("425", "SUBJECT-COMPANY"),
        ("25-NSE", "SUBJECT-COMPANY"),
        ("SC 14D9", "SUBJECT-COMPANY"),
        ("SC 14D9/A", "SUBJECT-COMPANY"),
        ("DEFN14A", "SUBJECT-COMPANY"),
        ("DEFN14A/A", "SUBJECT-COMPANY"),
        ("SC 13D/A", "SUBJECT-COMPANY"),
        ("SC 13G", "SUBJECT-COMPANY"),
        ("SCHEDULE 13D", "SUBJECT-COMPANY"),
        ("SCHEDULE 13G/A", "SUBJECT-COMPANY"),
    ],
)
def test_ownership_acceptance_requires_form_specific_issuer_role(
    tagged: bool, form: str, role: str
) -> None:
    header = sec_submission_header(_ownership_header(form, role, tagged=tagged))
    assert header is not None
    assert header.filer_ciks == ()
    api_clock = datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC)
    clock = reconciled_sec_acceptance_clock(
        api_clock, header, accession=header.accession, cik="0001725255", form=form
    )
    assert clock is not None
    assert clock.accepted_at == clock.api_accepted_at == api_clock
    # An unrelated company cannot stand in for an authenticated participant.
    assert (
        reconciled_sec_acceptance_clock(
            api_clock, header, accession=header.accession, cik="0000000001", form=form
        )
        is None
    )


@pytest.mark.parametrize(
    ("form", "role"),
    [
        ("10-K", "ISSUER"),
        ("10-Q", "SUBJECT-COMPANY"),
        ("20-F", "ISSUER"),
        ("8-K", "SUBJECT-COMPANY"),
        ("4", "SUBJECT-COMPANY"),
        ("4", "FILER"),
        ("144", "ISSUER"),
        ("SCHEDULE 13G", "FILER"),
        ("SC 14D9", "FILER"),
        ("DEFN14A", "FILER"),
        ("UNKNOWN", "ISSUER"),
    ],
)
def test_nonapplicable_header_roles_never_authenticate_selected_company(
    form: str, role: str
) -> None:
    header = sec_submission_header(_ownership_header(form, role, tagged=True))
    assert header is not None
    assert (
        reconciled_sec_acceptance_clock(
            datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
            header,
            accession=header.accession,
            cik="0001725255",
            form=form,
        )
        is None
    )


def test_ownership_cik_outside_sec_header_cannot_authenticate_clock() -> None:
    body = _ownership_header("4", "ISSUER", tagged=True).replace(b"0001725255", b"0000000001")
    body += b"<DOCUMENT><ISSUER>\n<CIK>0001725255\n</ISSUER></DOCUMENT>"
    header = sec_submission_header(body)
    assert header is not None and header.issuer_ciks == ("0000000001",)
    assert (
        reconciled_sec_acceptance_clock(
            datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
            header,
            accession=header.accession,
            cik="0001725255",
            form="4",
        )
        is None
    )


@pytest.mark.parametrize(
    "form", ["144", "SCHEDULE 13G/A", "FWP", "425", "25-NSE", "SC 14D9", "DEFN14A"]
)
def test_matching_filer_cannot_override_a_different_subject_company(form: str) -> None:
    body = _ownership_header(form, "SUBJECT-COMPANY", tagged=True).replace(
        b"0001725255", b"0000000001"
    )
    body = body.replace(
        b"</SEC-HEADER>",
        b"<FILER>\n<CIK>0001725255\n</FILER>\n</SEC-HEADER>",
    )
    header = sec_submission_header(body)
    assert header is not None and header.filer_ciks == ("0001725255",)
    assert (
        reconciled_sec_acceptance_clock(
            datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
            header,
            accession=header.accession,
            cik="0001725255",
            form=form,
        )
        is None
    )


@pytest.mark.parametrize("tagged", [True, False])
@pytest.mark.parametrize("form", ["SC 13D", "SC 13G/A", "SCHEDULE 13D/A", "SCHEDULE 13G"])
def test_schedule_ownership_clock_preserves_subject_and_filed_by_roles(
    tagged: bool, form: str
) -> None:
    # CRBG's real 0001104659-26-092370 header lists the investment fund as
    # SUBJECT-COMPANY and Corebridge as FILED-BY. Both identities stay distinct.
    body = _ownership_header(form, "SUBJECT-COMPANY", tagged=tagged).replace(
        b"0001725255", b"0001517518"
    )
    filed_by = (
        b"<FILED-BY>\n<CIK>0001889539\n</FILED-BY>\n"
        if tagged
        else b"FILED BY:\n\tCOMPANY DATA:\n\t\tCENTRAL INDEX KEY: 0001889539\n"
    )
    header = sec_submission_header(body.replace(b"</SEC-HEADER>", filed_by + b"</SEC-HEADER>"))
    assert header is not None
    assert header.subject_company_ciks == ("0001517518",)
    assert header.filed_by_ciks == ("0001889539",)
    assert header.filer_ciks == ()
    for cik in ("0001517518", "0001889539"):
        assert (
            reconciled_sec_acceptance_clock(
                datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
                header,
                accession=header.accession,
                cik=cik,
                form=form,
            )
            is not None
        )


@pytest.mark.parametrize(
    "form",
    [
        "10-K",
        "8-K",
        "4",
        "144",
        "25-NSE",
        "PX14A6G",
        "F-N",
        "SC TO-I",
        "SC 14D9",
        "DEFN14A",
        "SC 13E3",
        "DFAN14A",
        "PREC14A",
        "PRRN14A",
        "DEFC14A",
        "F-X",
        "F-6 POS",
        "CB",
        "UNKNOWN",
    ],
)
def test_filed_by_cannot_replace_other_forms_required_company_role(form: str) -> None:
    header = sec_submission_header(_ownership_header(form, "FILED-BY", tagged=True))
    assert header is not None and header.filed_by_ciks == ("0001725255",)
    assert (
        reconciled_sec_acceptance_clock(
            datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
            header,
            accession=header.accession,
            cik="0001725255",
            form=form,
        )
        is None
    )


def test_schedule_filed_by_outside_sec_header_cannot_authenticate() -> None:
    body = _ownership_header("SCHEDULE 13G/A", "SUBJECT-COMPANY", tagged=True).replace(
        b"0001725255", b"0000000001"
    )
    body += b"<DOCUMENT><FILED-BY>\n<CIK>0001725255\n</FILED-BY></DOCUMENT>"
    header = sec_submission_header(body)
    assert header is not None and header.filed_by_ciks == ()
    assert (
        reconciled_sec_acceptance_clock(
            datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
            header,
            accession=header.accession,
            cik="0001725255",
            form="SCHEDULE 13G/A",
        )
        is None
    )


@pytest.mark.parametrize("tagged", [True, False])
@pytest.mark.parametrize("form", ["25-NSE", "PX14A6G", "F-6 POS", "SC 14D9/A", "DEFN14A"])
def test_subject_filing_rejects_matching_filed_by_with_different_subject(
    tagged: bool, form: str
) -> None:
    # FRNM's 25-NSE names the issuer as subject and Nasdaq as FILED-BY.
    # These subject-only forms do not admit other participants as the selected company.
    body = _ownership_header(form, "SUBJECT-COMPANY", tagged=tagged).replace(
        b"0001725255", b"0002017526"
    )
    filed_by = (
        b"<FILED-BY>\n<CIK>0001354457\n</FILED-BY>\n"
        if tagged
        else b"FILED BY:\n\tCOMPANY DATA:\n\t\tCENTRAL INDEX KEY: 0001354457\n"
    )
    header = sec_submission_header(body.replace(b"</SEC-HEADER>", filed_by + b"</SEC-HEADER>"))
    assert header is not None
    assert header.subject_company_ciks == ("0002017526",)
    assert header.filed_by_ciks == ("0001354457",)
    for cik, accepted in (("0002017526", True), ("0001354457", False)):
        clock = reconciled_sec_acceptance_clock(
            datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
            header,
            accession=header.accession,
            cik=cik,
            form=form,
        )
        assert (clock is not None) is accepted


@pytest.mark.parametrize("tagged", [True, False])
@pytest.mark.parametrize("form", ["3", "3/A", "4", "4/A", "5", "5/A"])
def test_ownership_clock_preserves_reporting_owner_and_issuer_roles(
    tagged: bool, form: str
) -> None:
    # Alphabet's 0001168404-26-000036 is a Form 4 reporting its Ethos investment.
    body = (
        _ownership_header(form, "ISSUER", tagged=tagged)
        .replace(b"0001228861", b"0001652044")
        .replace(b"0001725255", b"0001788451")
    )
    header = sec_submission_header(body)
    assert header is not None
    assert header.reporting_owner_ciks == ("0001652044",)
    assert header.issuer_ciks == ("0001788451",)
    assert header.filer_ciks == ()
    for cik in ("0001652044", "0001788451"):
        assert (
            reconciled_sec_acceptance_clock(
                datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
                header,
                accession=header.accession,
                cik=cik,
                form=form,
            )
            is not None
        )


@pytest.mark.parametrize("form", ["10-K", "8-K", "SCHEDULE 13G", "FWP", "425", "UNKNOWN"])
def test_reporting_owner_cannot_replace_other_forms_required_role(form: str) -> None:
    header = sec_submission_header(_ownership_header(form, "REPORTING-OWNER", tagged=True))
    assert header is not None and "0001725255" in header.reporting_owner_ciks
    assert (
        reconciled_sec_acceptance_clock(
            datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
            header,
            accession=header.accession,
            cik="0001725255",
            form=form,
        )
        is None
    )


@pytest.mark.parametrize(
    "spoof",
    [
        b"<DOCUMENT><REPORTING-OWNER>\n<CIK>0001652044\n</REPORTING-OWNER></DOCUMENT>",
        b"<DOCUMENT>\n<CIK>0001652044\n</DOCUMENT>",
    ],
)
def test_reporting_owner_or_cik_outside_sec_header_cannot_authenticate(spoof: bytes) -> None:
    body = _ownership_header("4", "ISSUER", tagged=True) + spoof
    header = sec_submission_header(body)
    assert header is not None and "0001652044" not in header.reporting_owner_ciks
    assert (
        reconciled_sec_acceptance_clock(
            datetime(2026, 8, 11, 0, 2, 37, tzinfo=UTC),
            header,
            accession=header.accession,
            cik="0001652044",
            form="4",
        )
        is None
    )


def _assert_observed_public_clock(
    raw: RawDocument, filing: SecIssuerFiling, cik: str, body: bytes, started: datetime
) -> None:
    proof = raw.provider_metadata["public_observation"]
    observed = datetime.fromisoformat(proof["verified_at"])
    requested = datetime.fromisoformat(proof["requested_at"])
    assert started <= requested <= observed <= datetime.now(UTC)
    assert raw.raw_bytes == body
    assert proof["raw_sha256"] == sha256(body).hexdigest()
    assert proof["source_url"] == str(raw.canonical_url)
    assert proof["http_status"] == 200
    assert raw.provider_metadata["issuer_cik"] == cik
    assert raw.provider_metadata["public_availability_basis"] == SEC_PUBLIC_OBSERVED_BASIS
    assert "public_release_index" not in raw.provider_metadata
    assert raw.published_at == raw.first_seen_at == raw.retrieved_at == observed
    assert raw.effective_at == filing.accepted_at
    assert (
        sec_acceptance_header_source_failure(raw, accession=filing.accession, form=filing.form)
        is None
    )
    clock = reconciled_sec_acceptance_clock(
        filing.accepted_at,
        sec_submission_header(body),
        accession=filing.accession,
        cik=cik,
        form=filing.form,
        public_observation=raw,
    )
    assert clock is not None
    assert clock.accepted_at == clock.api_accepted_at == filing.accepted_at
    assert clock.public_available_at == observed > filing.accepted_at
    assert clock.public_availability_basis == SEC_PUBLIC_OBSERVED_BASIS


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("authentic", None),
        ("wrong_issuer", "filing_index_header_authentication"),
        ("wrong_accession", "filing_index_header_authentication"),
        ("wrong_form", "filing_index_header_authentication"),
        ("missing_marker", "filing_public_availability_unresolved"),
        ("body_marker", "filing_public_availability_unresolved"),
        ("body_role", "filing_index_header_authentication"),
    ],
)
@respx.mock
async def test_private_upload_requires_authenticated_public_availability(
    case: str, expected_code: str | None
) -> None:
    filing = SecIssuerFiling(
        accession="0000000000-26-005323",
        form="UPLOAD",
        accepted_at=datetime(2026, 5, 26, 14, 0, 30, tzinfo=UTC),
        primary_document="filename1.pdf",
    )
    body = (
        b"<SEC-HEADER>0000000000-26-005323.hdr.sgml : 20260806\n"
        b"<ACCEPTANCE-DATETIME>20260526100030\n<PRIVATE-TO-PUBLIC>\n"
        b"<ACCESSION-NUMBER>0000000000-26-005323\n<TYPE>UPLOAD\n"
        b"<FILED-FOR>\n<COMPANY-DATA>\n<CIK>0001979610\n"
        b"</COMPANY-DATA>\n</FILED-FOR>\n</SEC-HEADER>"
    )
    if case == "wrong_issuer":
        body = body.replace(b"0001979610", b"0000000001")
    elif case == "wrong_accession":
        body = body.replace(b"0000000000-26-005323", b"0000000000-26-005324")
    elif case == "wrong_form":
        body = body.replace(b"<TYPE>UPLOAD", b"<TYPE>CORRESP")
    elif case == "missing_marker":
        body = body.replace(b"<PRIVATE-TO-PUBLIC>\n", b"")
    elif case == "body_marker":
        body = body.replace(b"<PRIVATE-TO-PUBLIC>\n", b"")
        body += b"<DOCUMENT>\n<PRIVATE-TO-PUBLIC>\n</DOCUMENT>"
    elif case == "body_role":
        body = body.replace(b"FILED-FOR", b"UNKNOWN-ROLE")
        body += b"<DOCUMENT>\n<FILED-FOR>\n<CIK>0001979610\n</FILED-FOR>\n</DOCUMENT>"
    header = sec_submission_header(body)
    assert header is not None
    assert (
        reconciled_sec_acceptance_clock(
            filing.accepted_at,
            header,
            accession=filing.accession,
            cik="0001979610",
            form=filing.form,
        )
        is None
    )
    url = (
        "https://www.sec.gov/Archives/edgar/data/1979610/000000000026005323/"
        "0000000000-26-005323-index-headers.html"
    )
    respx.get(url).mock(return_value=Response(200, content=body))
    if case == "authentic":
        respx.get(
            url__regex=r"https://www\.sec\.gov/Archives/edgar/daily-index/2026/QTR3/master\.202608\d{2}\.idx"
        ).mock(
            return_value=Response(
                200, content=b"CIK|Company Name|Form Type|Date Filed|Filename\n---\n"
            )
        )
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        started = datetime.now(UTC)
        if expected_code is None:
            raw = await source.get_filing_index_header("0001979610", filing)
            _assert_observed_public_clock(raw, filing, "0001979610", body, started)
        else:
            with pytest.raises(SecCurrentFilingsError) as caught:
                await source.get_filing_index_header("0001979610", filing)
            assert caught.value.code == expected_code
    finally:
        await source.client.close()


@respx.mock
async def test_xmax_upload_without_release_marker_keeps_public_clock_unusable() -> None:
    body = (
        Path(__file__).parent / "fixtures/sec_headers/xmax-0000000000-26-007650-index-headers.html"
    ).read_bytes()
    assert sha256(body).hexdigest() == (
        "6a5aab0e598e9b344f541d7400bed2bcebeb18546968cf7c3308f0d4b41f378e"
    )
    header = sec_submission_header(body)
    assert header is not None and not header.private_to_public
    assert header.filed_for_ciks == ("0001473334",)
    filing = SecIssuerFiling(header.accession, header.form, header.accepted_at, "filename1.pdf")
    assert (
        reconciled_sec_acceptance_clock(
            filing.accepted_at,
            header,
            accession=filing.accession,
            cik="0001473334",
            form=filing.form,
        )
        is None
    )
    respx.get(
        "https://www.sec.gov/Archives/edgar/data/1473334/000000000026007650/"
        "0000000000-26-007650-index-headers.html"
    ).respond(200, content=body)
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        with pytest.raises(SecCurrentFilingsError, match="filing_public_availability_unresolved"):
            await source.get_filing_index_header("0001473334", filing)
    finally:
        await source.client.close()


def test_private_to_public_marker_blocks_otherwise_valid_filer_clock() -> None:
    body = _sec_header(
        accession="0000000001-24-000001",
        form="CORRESP",
        ciks=("0000000001",),
        accepted="20240308163000",
    ).replace(b"</SEC-HEADER>", b"<PRIVATE-TO-PUBLIC>\n</SEC-HEADER>")
    header = sec_submission_header(body)
    assert header is not None and header.private_to_public
    assert (
        reconciled_sec_acceptance_clock(
            datetime(2024, 3, 8, 21, 30, tzinfo=UTC),
            header,
            accession=header.accession,
            cik="0000000001",
            form="CORRESP",
        )
        is None
    )


@pytest.mark.parametrize(
    "form", ["DRS", "DRS/A", "CORRESP", "10-K", "10-Q/A", "20-F", "40-F", "8-K", "6-K/A"]
)
@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("authentic", None),
        ("wrong_issuer", "filing_index_header_authentication"),
        ("wrong_accession", "filing_index_header_authentication"),
        ("wrong_form", "filing_index_header_authentication"),
        ("wrong_role", "filing_index_header_authentication"),
        ("unknown_form", "filing_index_header_authentication"),
    ],
)
@respx.mock
async def test_private_draft_registration_requires_authenticated_public_availability(
    form: str, case: str, expected_code: str | None
) -> None:
    filing = SecIssuerFiling(
        accession="0001213900-26-090791",
        form=form,
        accepted_at=datetime(2026, 8, 17, 20, 30, 21, tzinfo=UTC),
        primary_document="filename1.htm",
    )
    body = _sec_header(
        accession=filing.accession,
        form=form,
        ciks=("0002074973", "0001727116"),
        accepted="20260817163021",
    ).replace(b"</SEC-HEADER>", b"<PRIVATE-TO-PUBLIC>\n</SEC-HEADER>")
    if case == "wrong_issuer":
        body = body.replace(b"0002074973", b"0000000001")
    elif case == "wrong_accession":
        body = body.replace(filing.accession.encode(), b"0001213900-26-090792")
    elif case == "wrong_form":
        body = body.replace(form.encode(), b"S-1")
    elif case == "wrong_role":
        body = body.replace(b"FILER:", b"FILED FOR:")
    elif case == "unknown_form":
        body = body.replace(form.encode(), b"UNKNOWN")
        filing = SecIssuerFiling(
            accession=filing.accession,
            form="UNKNOWN",
            accepted_at=filing.accepted_at,
            primary_document=filing.primary_document,
        )
    header = sec_submission_header(body)
    assert header is not None
    assert (
        reconciled_sec_acceptance_clock(
            filing.accepted_at,
            header,
            accession=filing.accession,
            cik="0002074973",
            form=filing.form,
        )
        is None
    )
    url = (
        "https://www.sec.gov/Archives/edgar/data/2074973/000121390026090791/"
        "0001213900-26-090791-index-headers.html"
    )
    respx.get(url).mock(return_value=Response(200, content=body))
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        started = datetime.now(UTC)
        if expected_code is None and form in {"DRS", "DRS/A", "CORRESP"}:
            raw = await source.get_filing_index_header("0002074973", filing)
            _assert_observed_public_clock(raw, filing, "0002074973", body, started)
        else:
            with pytest.raises(SecCurrentFilingsError) as caught:
                await source.get_filing_index_header("0002074973", filing)
            assert caught.value.code == (expected_code or "filing_public_availability_unresolved")
    finally:
        await source.client.close()


@pytest.mark.parametrize("marker", [b"", b"<DOCUMENT>\n<PRIVATE-TO-PUBLIC>\n</DOCUMENT>"])
@respx.mock
async def test_draft_registration_without_header_marker_keeps_ordinary_clock(marker: bytes) -> None:
    filing = SecIssuerFiling(
        accession="0001213900-26-090791",
        form="DRS/A",
        accepted_at=datetime(2026, 8, 17, 20, 30, 21, tzinfo=UTC),
        primary_document="filename1.htm",
    )
    body = (
        _sec_header(
            accession=filing.accession,
            form=filing.form,
            ciks=("0002074973",),
            accepted="20260817163021",
        )
        + marker
    )
    header = sec_submission_header(body)
    assert header is not None and not header.private_to_public
    url = (
        "https://www.sec.gov/Archives/edgar/data/2074973/000121390026090791/"
        "0001213900-26-090791-index-headers.html"
    )
    respx.get(url).mock(return_value=Response(200, content=body))
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1_000)
    try:
        raw = await source.get_filing_index_header("0002074973", filing)
    finally:
        await source.client.close()
    assert raw.published_at == filing.accepted_at


@respx.mock
async def test_cstm_sgml_header_authenticates_release_without_large_submission() -> None:
    # Exact SEC responses captured 2026-09-11; the complete DRS/A exceeds50MB.
    fixtures = Path(__file__).parent / "fixtures/sec_headers"
    body = (fixtures / "cstm-0000950123-13-001090.hdr.sgml").read_bytes()
    index = zlib.decompress((fixtures / "master.20130513.idx.zlib").read_bytes())
    assert (
        sha256(index).hexdigest()
        == "9ffaab927cbfdf8ddf3a7351aa8fa22568039a175346d3af99be8411354a0cf1"
    )
    assert (
        sha256(body).hexdigest()
        == "8d53233f9f9b6708f5a36370bea4bec68891c22092928cbb9ed5e8e485dea15e"
    )
    filing = SecIssuerFiling(
        "0000950123-13-001090",
        "DRS/A",
        datetime(2013, 2, 15, 11, 38, 51, tzinfo=UTC),
        "filename1.htm",
    )
    base = "https://www.sec.gov/Archives/edgar/data/1563411/000095012313001090/0000950123-13-001090"
    respx.get(base + "-index-headers.html").respond(404)
    respx.get(base + ".hdr.sgml").respond(200, content=body)
    respx.get(
        "https://www.sec.gov/Archives/edgar/daily-index/2013/QTR2/master.20130513.idx"
    ).respond(200, content=index)
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        raw = await source.get_filing_index_header("0001563411", filing)
    finally:
        await source.client.close()
    assert str(raw.canonical_url) == base + ".hdr.sgml"
    assert raw.raw_bytes == body
    assert raw.effective_at == filing.accepted_at
    assert raw.published_at == datetime(2013, 5, 14, 4, tzinfo=UTC)
    assert raw.provider_metadata["acceptance_source"] == "sgml_header"
    assert raw.provider_metadata["index_header_raw_sha256"] == sha256(body).hexdigest()
    assert source.client._max_response_bytes == 50_000_000
    assert (
        sec_acceptance_header_source_failure(raw, accession=filing.accession, form=filing.form)
        is None
    )
    for url in (
        base.replace("www.sec.gov", "example.com") + ".hdr.sgml",
        base + ".hdr.sgml/forged",
        base.replace("0000950123-13-001090", "0000950123-13-001091") + ".hdr.sgml",
        base.replace("/1563411/", "/1563412/") + ".hdr.sgml",
    ):
        assert (
            sec_acceptance_header_source_failure(
                raw.model_copy(update={"canonical_url": url}),
                accession=filing.accession,
                form=filing.form,
            )
            is not None
        )
    proof = raw.provider_metadata["public_release_index"]
    assert (
        reconciled_sec_acceptance_clock(
            filing.accepted_at,
            sec_submission_header(body),
            accession=filing.accession,
            cik="0001563411",
            form=filing.form,
            public_release_index=proof | {"sha256": "0" * 64},
        )
        is None
    )


@respx.mock
async def test_fhn_periodic_release_preserves_authenticated_public_clock() -> None:
    fixtures = Path(__file__).parent / "fixtures/sec_headers"
    body = (fixtures / "fhn-0000036966-24-000015-index-headers.html").read_bytes()
    index = zlib.decompress((fixtures / "master.20250212.idx.zlib").read_bytes())
    assert (
        sha256(body).hexdigest()
        == "e7fb88cce195e98dd942f87853a531c46cc3c7daeebb3265e586df15d09225bc"
    )
    assert (
        sha256(index).hexdigest()
        == "88dff7ab07ad42387916d30ed28c790fd0a4ac26a604445578b16987bbbebf55"
    )
    filing = SecIssuerFiling(
        "0000036966-24-000015", "10-K", datetime(2024, 2, 22, 23, 16, 25, tzinfo=UTC), ""
    )
    url = (
        "https://www.sec.gov/Archives/edgar/data/36966/000003696624000015/"
        "0000036966-24-000015-index-headers.html"
    )
    respx.get(url).respond(200, content=body)
    respx.get(
        "https://www.sec.gov/Archives/edgar/daily-index/2025/QTR1/master.20250212.idx"
    ).respond(200, content=index)
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        raw = await source.get_filing_index_header("0000036966", filing)
    finally:
        await source.client.close()
    assert raw.raw_bytes == body and str(raw.canonical_url) == url
    assert raw.effective_at == filing.accepted_at
    assert raw.published_at == datetime(2025, 2, 13, 5, tzinfo=UTC)
    assert (
        raw.provider_metadata["public_availability_basis"]
        == "sec_daily_public_release_next_midnight_et"
    )
    assert (
        sec_acceptance_header_source_failure(raw, accession=filing.accession, form=filing.form)
        is None
    )
    proof = raw.provider_metadata["public_release_index"]
    for invalid in (None, proof | {"sha256": "0" * 64}):
        assert (
            reconciled_sec_acceptance_clock(
                filing.accepted_at,
                sec_submission_header(body),
                accession=filing.accession,
                cik="0000036966",
                form=filing.form,
                public_release_index=invalid,
            )
            is None
        )
    clock = reconciled_sec_acceptance_clock(
        filing.accepted_at,
        sec_submission_header(body),
        accession=filing.accession,
        cik="0000036966",
        form=filing.form,
        public_release_index=proof,
    )
    assert clock is not None and clock.public_available_at == raw.published_at


@respx.mock
async def test_oversized_public_release_index_is_rejected_before_caching() -> None:
    body = (
        Path(__file__).parent / "fixtures/sec_headers/fhn-0000036966-24-000015-index-headers.html"
    ).read_bytes()
    filing = SecIssuerFiling(
        "0000036966-24-000015", "10-K", datetime(2024, 2, 22, 23, 16, 25, tzinfo=UTC), ""
    )
    respx.get(
        "https://www.sec.gov/Archives/edgar/data/36966/000003696624000015/"
        "0000036966-24-000015-index-headers.html"
    ).respond(200, content=body)
    index = respx.get(
        "https://www.sec.gov/Archives/edgar/daily-index/2025/QTR1/master.20250212.idx"
    ).respond(200, content=b"x" * (SEC_PUBLIC_INDEX_MAX_BYTES + 1))
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        with pytest.raises(SecCurrentFilingsError) as caught:
            await source.get_filing_index_header("0000036966", filing)
        assert caught.value.code == "filing_public_availability_unresolved"
        assert index.call_count == 1
        assert source._public_release_indexes == {}
    finally:
        await source.client.close()


@pytest.mark.parametrize("field", ["issuer", "accession", "form"])
@respx.mock
async def test_sgml_header_identity_mismatch_does_not_fall_through(field: str) -> None:
    filing = SecIssuerFiling(
        "0000950123-13-001090",
        "DRS/A",
        datetime(2013, 2, 15, 11, 38, 51, tzinfo=UTC),
        "filename1.htm",
    )
    body = (
        Path(__file__).parent / "fixtures/sec_headers/cstm-0000950123-13-001090.hdr.sgml"
    ).read_bytes()
    old, new = {
        "issuer": (b"0001563411", b"0001563412"),
        "accession": (b"0000950123-13-001090", b"0000950123-13-001091"),
        "form": (b"DRS/A", b"DRS"),
    }[field]
    base = "https://www.sec.gov/Archives/edgar/data/1563411/000095012313001090/0000950123-13-001090"
    respx.get(base + "-index-headers.html").respond(404)
    respx.get(base + ".hdr.sgml").respond(200, content=body.replace(old, new))
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        with pytest.raises(SecCurrentFilingsError) as caught:
            await source.get_filing_index_header("0001563411", filing)
        assert caught.value.code == "filing_index_header_authentication"
    finally:
        await source.client.close()


@pytest.mark.parametrize("statuses", [(503,), (404, 503), (404, 404, 200), (404, 404, 404)])
@respx.mock
async def test_header_fallback_advances_only_on_404(statuses) -> None:
    from httpx import HTTPStatusError

    filing = SecIssuerFiling(
        "0001563411-26-000192", "10-Q", datetime(2026, 7, 30, 20, tzinfo=UTC), "current.htm"
    )
    body = _sec_header(
        accession=filing.accession,
        form=filing.form,
        ciks=("0001563411",),
        accepted="20260730160000",
    )
    base = "https://www.sec.gov/Archives/edgar/data/1563411/000156341126000192/0001563411-26-000192"
    routes = [
        respx.get(base + suffix).respond(status, content=body if status == 200 else b"")
        for suffix, status in zip(
            ("-index-headers.html", ".hdr.sgml", ".txt"), statuses, strict=False
        )
    ]
    source = SecCompanyFactsSource(
        "Contextual test@example.com", requests_per_second=1000, retry_attempts=1
    )
    try:
        if statuses[-1] == 200:
            raw = await source.get_filing_index_header("0001563411", filing)
            assert raw.provider_metadata["acceptance_source"] == "submission_header"
        else:
            with pytest.raises(HTTPStatusError) as caught:
                await source.get_filing_index_header("0001563411", filing)
            assert caught.value.response.status_code == statuses[-1]
        assert all(route.call_count == 1 for route in routes)
    finally:
        await source.client.close()


@pytest.mark.parametrize("override", [None, 1000])
@respx.mock
async def test_filing_body_budget_is_opt_in_and_keeps_metadata_endpoints_bounded(override):
    filing = SecHistoricalFiling(
        cik="0001819810",
        company_name="Redwire",
        form="8-K",
        filed_date=date(2025, 1, 21),
        archive_path="edgar/data/1819810/0001819810-25-000016.txt",
    )
    body = (
        _sec_header(
            accession=filing.accession,
            form=filing.form,
            ciks=(filing.cik,),
            accepted="20250121084503",
        )
        + b"x" * 200
    )
    route = respx.get("https://www.sec.gov/Archives/" + filing.archive_path).respond(
        200, content=body
    )
    primary = SecIssuerFiling(
        filing.accession,
        filing.form,
        datetime(2025, 1, 21, 13, 45, 3, tzinfo=UTC),
        "rdw-20250120.htm",
    )
    base = "https://www.sec.gov/Archives/edgar/data/1819810/000181981025000016/"
    for url in (
        base + primary.primary_document,
        base + filing.accession + "-index-headers.html",
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0001819810.json",
    ):
        respx.get(url).respond(200, content=body)
    source = SecCompanyFactsSource(
        "Contextual test@example.com",
        requests_per_second=1000,
        retry_attempts=1,
        maximum_response_bytes=100,
        filing_body_maximum_response_bytes=override,
    )
    try:
        if override is None:
            with pytest.raises(ProviderSafetyError, match="100-byte budget"):
                await source.get_indexed_filing(filing)
            with pytest.raises(ProviderSafetyError, match="100-byte budget"):
                await source.get_primary_filing(filing.cik, primary)
        else:
            raw = await source.get_indexed_filing(filing)
            assert raw.raw_bytes == body
            assert raw.provider_metadata["acceptance_source"] == "submission_header"
            assert raw.published_at == primary.accepted_at
            route.respond(200, content=body.replace(b"0001819810", b"0001819811"))
            with pytest.raises(SecCurrentFilingsError, match="does not match"):
                await source.get_indexed_filing(filing)
            primary_raw = await source.get_primary_filing(filing.cik, primary)
            assert primary_raw.raw_bytes == body
            assert primary_raw.provider_metadata["primary_document_resolved"] is True
            assert str(primary_raw.canonical_url) == base + primary.primary_document
            assert primary_raw.published_at == primary.accepted_at
            from quant_research.processing.normalize import normalize_document
            from quant_research.services.sec_filing_evidence import (
                _fresh_fetch_authentication_failure,
            )

            normalized = normalize_document(primary_raw)
            identity = {
                "accession": filing.accession,
                "form": filing.form,
                "primary_document": primary.primary_document,
                "issuer_cik": filing.cik,
                "accepted_at": primary.accepted_at,
            }
            assert _fresh_fetch_authentication_failure(primary_raw, normalized, **identity) is None
            wrong_issuer = primary_raw.model_copy(
                update={
                    "provider_metadata": primary_raw.provider_metadata
                    | {"issuer_cik": "0000000001"}
                }
            )
            assert (
                _fresh_fetch_authentication_failure(wrong_issuer, normalized, **identity)
                == "filing_authentication_failed:issuer_cik_mismatch"
            )
        for request in (
            source.get_companyfacts(filing.cik),
            source.get_filing_index_header(filing.cik, primary),
        ):
            with pytest.raises(ProviderSafetyError, match="100-byte budget"):
                await request
    finally:
        await source.client.close()


@pytest.mark.parametrize("budget", [0, -1])
def test_filing_body_budget_must_be_positive(budget):
    with pytest.raises(ValueError, match="positive"):
        SecCompanyFactsSource(
            "Contextual test@example.com", filing_body_maximum_response_bytes=budget
        )


@pytest.mark.parametrize("override", [None, 2000])
@respx.mock
async def test_complete_submission_budget_does_not_expand_primary_or_metadata(override):
    filing = SecHistoricalFiling(
        "0001819810",
        "Redwire",
        "8-K",
        date(2025, 1, 21),
        "edgar/data/1819810/0001819810-25-000016.txt",
    )
    body = (
        _sec_header(
            accession=filing.accession,
            form=filing.form,
            ciks=(filing.cik,),
            accepted="20250121084503",
        )
        + b"x" * 1000
    )
    assert 1000 < len(body) < 2000
    route = respx.get("https://www.sec.gov/Archives/" + filing.archive_path).respond(
        200, content=body
    )
    primary = SecIssuerFiling(
        filing.accession,
        filing.form,
        datetime(2025, 1, 21, 13, 45, 3, tzinfo=UTC),
        "rdw-20250120.htm",
    )
    base = "https://www.sec.gov/Archives/edgar/data/1819810/000181981025000016/"
    for url in (
        base + primary.primary_document,
        base + filing.accession + "-index-headers.html",
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0001819810.json",
    ):
        respx.get(url).respond(200, content=body)
    source = SecCompanyFactsSource(
        "Contextual test@example.com",
        requests_per_second=1000,
        retry_attempts=1,
        maximum_response_bytes=100,
        filing_body_maximum_response_bytes=1000,
        complete_submission_maximum_response_bytes=override,
    )
    try:
        if override is None:
            with pytest.raises(ProviderSafetyError, match="1000-byte budget"):
                await source.get_indexed_filing(filing)
        else:
            raw = await source.get_indexed_filing(filing)
            assert raw.raw_bytes == body
            assert raw.published_at == primary.accepted_at
            route.respond(200, content=body.replace(b"0001819810", b"0001819811"))
            with pytest.raises(SecCurrentFilingsError, match="does not match"):
                await source.get_indexed_filing(filing)
            route.respond(200, content=b"x" * (override + 1))
            with pytest.raises(ProviderSafetyError, match="2000-byte budget"):
                await source.get_indexed_filing(filing)
        with pytest.raises(ProviderSafetyError, match="1000-byte budget"):
            await source.get_primary_filing(filing.cik, primary)
        for request in (
            source.get_companyfacts(filing.cik),
            source.get_filing_index_header(filing.cik, primary),
        ):
            with pytest.raises(ProviderSafetyError, match="100-byte budget"):
                await request
    finally:
        await source.client.close()


@pytest.mark.parametrize("budget", [0, -1])
def test_complete_submission_budget_must_be_positive(budget):
    with pytest.raises(ValueError, match="positive"):
        SecCompanyFactsSource(
            "Contextual test@example.com", complete_submission_maximum_response_bytes=budget
        )


@pytest.mark.parametrize(
    "case",
    orjson.loads(
        (Path(__file__).parent / "fixtures/sec_headers/related-role-headers.json").read_bytes()
    ),
    ids=lambda case: f"{case['ticker']}-{case['form']}",
)
@respx.mock
async def test_actual_related_form_headers_authenticate_selected_manifest_issuer(case):
    body = (Path(__file__).parent / "fixtures/sec_headers" / case["fixture"]).read_bytes()
    assert sha256(body).hexdigest() == case["sha256"]
    api = datetime.fromisoformat(case["api_accepted_at"].replace("Z", "+00:00"))
    filing = SecIssuerFiling(case["accession"], case["form"], api, case["primary_document"])
    respx.get(case["source_url"]).respond(200, content=body)
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        raw = await source.get_filing_index_header(case["cik"], filing)
        assert raw.raw_bytes == body
        assert raw.published_at == datetime.fromisoformat(case["accepted_at"])
        assert (
            sec_acceptance_header_source_failure(raw, accession=filing.accession, form=filing.form)
            is None
        )
        header = sec_submission_header(body)
        for identity in (
            {"accession": filing.accession, "form": filing.form, "cik": "0000000001"},
            {"accession": "0000000001-26-000001", "form": filing.form, "cik": case["cik"]},
            {"accession": filing.accession, "form": "10-K", "cik": case["cik"]},
        ):
            assert reconciled_sec_acceptance_clock(api, header, **identity) is None
    finally:
        await source.client.close()


@pytest.mark.parametrize(
    ("name", "cik", "form", "count"),
    [
        ("ehc-0000785161-26-000205-index-headers.html.zlib", "0000785161", "S-3ASR", 146),
        ("ohi-0000000000-15-026015-index-headers.html.zlib", "0000888491", "UPLOAD", 500),
    ],
)
def test_actual_large_headers_remain_bounded_and_preserve_party_roles(name, cik, form, count):
    raw = zlib.decompress((Path(__file__).parent / "fixtures/sec_headers" / name).read_bytes())
    assert 100_000 < raw.index(b"</SEC-HEADER>") < 1_000_000
    header = sec_submission_header(raw)
    assert header is not None and header.form == form
    parties = header.filed_for_ciks if form == "UPLOAD" else header.filer_ciks
    assert cik in parties and len(parties) == count
    # The larger finite prefix never permits a body role or an unbounded header.
    spoofed = raw.replace(cik.encode(), b"0000000001") + (
        b"<DOCUMENT><FILER><CIK>" + cik.encode() + b"</FILER></DOCUMENT>"
    )
    parsed = sec_submission_header(spoofed)
    assert parsed is not None and cik not in parsed.filer_ciks + parsed.filed_for_ciks
    oversized = raw.replace(b"</SEC-HEADER>", b" " * 1_000_000 + b"</SEC-HEADER>", 1)
    assert sec_submission_header(oversized) is None


@respx.mock
async def test_els_unparseable_html_uses_exact_sgml_and_authenticated_public_release():
    fixtures = Path(__file__).parent / "fixtures/sec_headers"
    html = (fixtures / "els-0000000000-18-025334-index-headers.html").read_bytes()
    sgml = (fixtures / "els-0000000000-18-025334.hdr.sgml").read_bytes()
    index = zlib.decompress((fixtures / "master.20181001.idx.zlib").read_bytes())
    assert sec_submission_header(html) is None
    filing = SecIssuerFiling(
        "0000000000-18-025334",
        "UPLOAD",
        datetime(2018, 8, 15, 20, 39, 15, tzinfo=UTC),
        "filename1.pdf",
    )
    base = "https://www.sec.gov/Archives/edgar/data/895417/000000000018025334/0000000000-18-025334"
    respx.get(base + "-index-headers.html").respond(200, content=html)
    respx.get(base + ".hdr.sgml").respond(200, content=sgml)
    respx.get(
        "https://www.sec.gov/Archives/edgar/daily-index/2018/QTR4/master.20181001.idx"
    ).respond(200, content=index)
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        raw = await source.get_filing_index_header("0000895417", filing)
        assert raw.raw_bytes == sgml and str(raw.canonical_url) == base + ".hdr.sgml"
        assert raw.effective_at == filing.accepted_at
        assert raw.published_at == datetime(2018, 10, 2, 4, tzinfo=UTC)
        assert (
            sec_acceptance_header_source_failure(raw, accession=filing.accession, form=filing.form)
            is None
        )
        proof = raw.provider_metadata["public_release_index"]
        assert (
            reconciled_sec_acceptance_clock(
                filing.accepted_at,
                sec_submission_header(sgml),
                accession=filing.accession,
                form=filing.form,
                cik="0000895417",
                public_release_index=proof | {"sha256": "0" * 64},
            )
            is None
        )
    finally:
        await source.client.close()


@pytest.mark.parametrize("case", ["wrong_role", "wrong_accession", "wrong_form", "malformed_final"])
@respx.mock
async def test_unparseable_html_fallback_cannot_override_parsed_mismatch_or_bad_final(case):
    filing = SecIssuerFiling(
        "0000000001-26-000001", "8-K", datetime(2026, 8, 10, 20, tzinfo=UTC), "current.htm"
    )
    valid = _sec_header(
        accession=filing.accession,
        form=filing.form,
        ciks=("0000000001",),
        accepted="20260810160000",
    )
    body = valid
    if case == "wrong_role":
        body = body.replace(b"FILER:", b"ISSUER:")
    elif case == "wrong_accession":
        body = body.replace(b"0000000001-26-000001", b"0000000001-26-000002")
    elif case == "wrong_form":
        body = body.replace(b"8-K", b"10-K")
    else:
        body = b"unparseable HTML"
    base = "https://www.sec.gov/Archives/edgar/data/1/000000000126000001/0000000001-26-000001"
    respx.get(base + "-index-headers.html").respond(200, content=body)
    fallback = respx.get(base + ".hdr.sgml").respond(
        200, content=b"still malformed" if case == "malformed_final" else valid
    )
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        with pytest.raises(SecCurrentFilingsError, match="filing_index_header_authentication"):
            await source.get_filing_index_header("0000000001", filing)
        assert fallback.call_count == (1 if case == "malformed_final" else 0)
    finally:
        await source.client.close()


@pytest.mark.parametrize("failure", ["server", "cancel"])
@respx.mock
async def test_unparseable_html_sgml_failure_propagates(failure):
    import asyncio

    from httpx import HTTPStatusError

    filing = SecIssuerFiling(
        "0000000001-26-000001", "8-K", datetime(2026, 8, 10, 20, tzinfo=UTC), "current.htm"
    )
    base = "https://www.sec.gov/Archives/edgar/data/1/000000000126000001/0000000001-26-000001"
    respx.get(base + "-index-headers.html").respond(200, content=b"missing SEC header")
    route = respx.get(base + ".hdr.sgml")
    if failure == "server":
        route.respond(503)
    else:

        async def canceled(request):
            raise asyncio.CancelledError

        route.mock(side_effect=canceled)
    source = SecCompanyFactsSource(
        "Contextual test@example.com", requests_per_second=1000, retry_attempts=1
    )
    try:
        with pytest.raises(HTTPStatusError if failure == "server" else asyncio.CancelledError):
            await source.get_filing_index_header("0000000001", filing)
        if failure == "server":
            assert route.call_count == 1
    finally:
        await source.client.close()


@pytest.mark.parametrize(
    ("accession", "cik", "form", "accepted"),
    [
        ("0000950103-26-013782", "0001637873", "SC14D9C", "2026-09-10T21:20:24+00:00"),
        ("0002077096-26-000271", "0000095029", "SC 14D9", "2026-09-28T20:01:22+00:00"),
        ("0001140361-26-037504", "0001535929", "DEFN14A", "2026-09-24T11:07:27+00:00"),
    ],
)
@pytest.mark.parametrize("mismatch", [None, "issuer", "accession", "form", "role"])
async def test_subject_company_header_authenticates_exact_issuer(
    accession, cik, form, accepted, mismatch
):
    ticker = {"SC14D9C": "acva", "SC 14D9": "rgr", "DEFN14A": "voya"}[form]
    body = (
        Path(__file__).parent / f"fixtures/sec_headers/{ticker}-{accession}-index-headers.html"
    ).read_bytes()
    if mismatch == "issuer":
        cik = "0000000001"
    elif mismatch == "accession":
        accession = accession[:-1] + "9"
    elif mismatch == "form":
        form = "10-K"
    elif mismatch == "role":
        body = body.replace(b"SUBJECT-COMPANY", b"FILER")
    filing = SecIssuerFiling(accession, form, datetime.fromisoformat(accepted), "")
    url = (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
        f"{accession}-index-headers.html"
    )
    source = SecCompanyFactsSource("test test@example.com", requests_per_second=100)
    try:
        with respx.mock:
            respx.get(url).mock(return_value=Response(200, content=body))
            if mismatch:
                with pytest.raises(
                    SecCurrentFilingsError, match="filing_index_header_authentication"
                ):
                    await source.get_filing_index_header(cik, filing)
            else:
                raw = await source.get_filing_index_header(cik, filing)
                assert raw.published_at == filing.accepted_at
                assert raw.provider_metadata["issuer_cik"] == cik
                assert raw.raw_bytes == body
    finally:
        await source.client.close()


@pytest.mark.parametrize(
    ("fixture", "cik", "accepted", "digest"),
    [
        (
            "cprt-0001193125-26-393827-index-headers.html",
            "0000900075",
            "2026-09-17T12:36:11+00:00",
            "a554a9405e612966b01ceee18daa61ec645605792856953ab3017e18ff5c8ee8",
        ),
        (
            "cprt-0001193125-26-393827-index-headers.html",
            "0001637873",
            "2026-09-17T12:36:11+00:00",
            "a554a9405e612966b01ceee18daa61ec645605792856953ab3017e18ff5c8ee8",
        ),
        (
            "rgr-0001193805-26-001242-index-headers.html",
            "0000095029",
            "2026-09-17T20:05:58+00:00",
            "79a282d974ebba88d4c4bcf5e480de28c47dcb9594d55ecc85922db5ff8293cc",
        ),
        (
            "rgr-0001193805-26-001242-index-headers.html",
            "0002086731",
            "2026-09-17T20:05:58+00:00",
            "79a282d974ebba88d4c4bcf5e480de28c47dcb9594d55ecc85922db5ff8293cc",
        ),
    ],
)
@respx.mock
async def test_actual_tender_offer_headers_preserve_subject_and_bidder_scope(
    fixture: str,
    cik: str,
    accepted: str,
    digest: str,
) -> None:
    body = (Path(__file__).parent / "fixtures/sec_headers" / fixture).read_bytes()
    assert sha256(body).hexdigest() == digest
    header = sec_submission_header(body)
    assert header is not None and header.filer_ciks == ()
    clock = datetime.fromisoformat(accepted)
    assert header.accepted_at == clock
    filing = SecIssuerFiling(header.accession, "SC TO-T", clock, "unused.htm")
    url = (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
        f"{header.accession.replace('-', '')}/{header.accession}-index-headers.html"
    )
    respx.get(url).respond(200, content=body)
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        raw = await source.get_filing_index_header(cik, filing)
    finally:
        await source.client.close()
    assert raw.raw_bytes == body
    assert str(raw.canonical_url) == url
    assert raw.provider_metadata["issuer_cik"] == cik
    assert raw.published_at == raw.effective_at == clock
    assert raw.provider_metadata["public_availability_basis"] == "sec_acceptance_header"
    assert (
        sec_acceptance_header_source_failure(raw, accession=filing.accession, form=filing.form)
        is None
    )
    # Same accession bytes do not make the issuer-scoped envelope interchangeable.
    other_cik = (header.subject_company_ciks + header.filed_by_ciks)[
        0 if cik in header.filed_by_ciks else 1
    ]
    mismatched = raw.model_copy(
        update={
            "provider_metadata": raw.provider_metadata | {"issuer_cik": other_cik},
        }
    )
    assert (
        sec_acceptance_header_source_failure(
            mismatched, accession=filing.accession, form=filing.form
        )
        == "sec_header_authentication_failed:metadata_issuer_cik_mismatch"
    )


@pytest.mark.parametrize("form", ["SC TO-T", "SC TO-T/A"])
@pytest.mark.parametrize(
    "role",
    ["SUBJECT COMPANY", "FILED BY", "FILER", "REPORTING-OWNER", "ISSUER", "FILED FOR", "body_only"],
)
def test_tender_offer_clock_requires_exact_applicable_header_role(form: str, role: str) -> None:
    cik = "0001637873"
    raw = _sec_header(
        accession="0001193125-26-393827",
        form=form,
        ciks=(cik,),
        accepted="20260917083611",
    )
    if role == "body_only":
        raw = raw.replace(cik.encode(), b"0000000001") + (
            b"<DOCUMENT><SUBJECT-COMPANY><CIK>" + cik.encode() + b"</SUBJECT-COMPANY></DOCUMENT>"
        )
    else:
        raw = raw.replace(b"FILER:", role.encode() + b":")
    header = sec_submission_header(raw)
    assert header is not None
    identity = {"accession": header.accession, "cik": cik, "form": form}
    clock = reconciled_sec_acceptance_clock(header.accepted_at, header, **identity)
    assert (clock is not None) == (role in {"SUBJECT COMPANY", "FILED BY"})
    for changed in (
        {"cik": "0000000999"},
        {"accession": "0001193125-26-000001"},
        {"form": "10-K"},
    ):
        assert (
            reconciled_sec_acceptance_clock(header.accepted_at, header, **(identity | changed))
            is None
        )
    unknown = sec_submission_header(raw.replace(form.encode(), b"SC TO-UNKNOWN"))
    assert unknown is not None
    if role != "FILER":
        assert (
            reconciled_sec_acceptance_clock(
                unknown.accepted_at,
                unknown,
                accession=unknown.accession,
                cik=cik,
                form=unknown.form,
            )
            is None
        )


@pytest.mark.parametrize("form", ["10-Q/A/A", "10-Q/B", "S-1/A"])
@respx.mock
async def test_sec_feed_amendment_filter_does_not_admit_other_forms(form: str) -> None:
    respx.get(url__startswith="https://www.sec.gov/cgi-bin/browse-edgar").mock(
        side_effect=[
            Response(200, content=ATOM.replace(b"10-Q", form.encode())),
            Response(200, content=_sec_atom([])),
        ]
    )
    source = SecCurrentFilingsSource("Contextual test@example.com", requests_per_second=1000)
    try:
        result = await source.poll(datetime(2026, 8, 5, 11, tzinfo=UTC))
    finally:
        await source.client.close()
    assert result.documents == ()
    assert result.followup_requests == 0
