import gzip
from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
import respx
from httpx import Response

from quant_research.adapters.sec import (
    SEC_PUBLIC_INDEX_MAX_BYTES,
    SecCompanyFactsSource,
    SecIssuerFiling,
    reconciled_sec_acceptance_clock,
    sec_submission_header,
)

FIXTURES = Path(__file__).parent / "fixtures/sec"
CASES = [
    ("0001067294", "20140529", accession)
    for accession in (
        "0000000000-13-070747",
        "0000000000-14-003544",
        "0000000000-14-008963",
        "0000000000-14-010551",
    )
] + [
    ("0001580808", "20140417", accession)
    for accession in (
        "0000000000-13-069913",
        "0000000000-14-004414",
        "0001193125-14-067734",
        "0000000000-14-012070",
        "0001193125-14-104265",
        "0001193125-14-106664",
    )
]


def proof(day, content=None):
    body = content if content is not None else (FIXTURES / f"master.{day}.idx.gz").read_bytes()
    return {
        "source_url": f"https://www.sec.gov/Archives/edgar/daily-index/2014/QTR2/master.{day}.idx.gz",
        "authenticated_origin": "https://www.sec.gov",
        "sha256": sha256(body).hexdigest(),
        "raw_bytes_base64": b64encode(body).decode(),
    }


@pytest.mark.parametrize("cik,day,accession", CASES)
def test_actual_compressed_daily_editions_prove_all_cbrl_aten_clocks(cik, day, accession):
    header = sec_submission_header((FIXTURES / f"{accession}.hdr.sgml").read_bytes())
    assert header is not None
    clock = reconciled_sec_acceptance_clock(
        header.accepted_at,
        header,
        accession=accession,
        cik=cik,
        form=header.form,
        public_release_index=proof(day),
    )
    assert clock is not None
    expected = (
        datetime(2014, 5, 30, 4, tzinfo=UTC)
        if cik == "0001067294"
        else datetime(2014, 4, 18, 4, tzinfo=UTC)
    )
    assert clock.public_available_at == expected
    assert clock.accepted_at == header.accepted_at
    assert clock.public_availability_basis == "sec_daily_public_release_next_midnight_et"


@pytest.mark.parametrize(
    "change",
    [
        "hash",
        "not_gzip",
        "truncated",
        "oversized",
        "wrong_cik",
        "wrong_form",
        "conflicting_duplicate",
        "wrong_url",
    ],
)
def test_compressed_index_fails_closed(change):
    cik, day, accession = CASES[0]
    header = sec_submission_header((FIXTURES / f"{accession}.hdr.sgml").read_bytes())
    body = (FIXTURES / f"master.{day}.idx.gz").read_bytes()
    if change == "not_gzip":
        body = b"not gzip"
    elif change == "truncated":
        body = body[:-10]
    elif change == "oversized":
        body = gzip.compress(b"x" * (SEC_PUBLIC_INDEX_MAX_BYTES + 1))
    elif change in {"wrong_cik", "wrong_form", "conflicting_duplicate"}:
        decoded = gzip.decompress(body)
        if change == "wrong_cik":
            decoded = decoded.replace(b"1067294|", b"1067295|")
        elif change == "wrong_form":
            decoded = decoded.replace(b"|UPLOAD|", b"|CORRESP|")
        else:
            decoded += (
                f"1067294|Issuer|UPLOAD|20140101|edgar/data/1067294/{accession}.txt\n".encode()
            )
        body = gzip.compress(decoded)
    candidate = proof(day, body)
    if change == "hash":
        candidate["sha256"] = "0" * 64
    elif change == "wrong_url":
        candidate["source_url"] += "?download=1"
    assert (
        reconciled_sec_acceptance_clock(
            header.accepted_at,
            header,
            accession=accession,
            cik=cik,
            form=header.form,
            public_release_index=candidate,
        )
        is None
    )


@respx.mock
@pytest.mark.asyncio
async def test_native_adapter_falls_back_to_compressed_edition_and_caches_exact_bytes():
    source = SecCompanyFactsSource("Contextual test@example.com", requests_per_second=1000)
    candidate = proof("20140529")
    compressed_url = candidate["source_url"]
    plain = respx.get(compressed_url.removesuffix(".gz")).mock(return_value=Response(403))
    compressed = respx.get(compressed_url).mock(
        return_value=Response(200, content=(FIXTURES / "master.20140529.idx.gz").read_bytes())
    )
    try:
        for cik, _day, accession in CASES[:4]:
            header_bytes = (FIXTURES / f"{accession}.hdr.sgml").read_bytes()
            header = sec_submission_header(header_bytes)
            url = (
                f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
                f"{accession.replace('-', '')}/{accession}"
            )
            respx.get(url + "-index-headers.html").mock(return_value=Response(404))
            respx.get(url + ".hdr.sgml").mock(return_value=Response(200, content=header_bytes))
            raw = await source.get_filing_index_header(
                cik, SecIssuerFiling(accession, header.form, header.accepted_at, "filename1.pdf")
            )
            assert raw.provider_metadata["public_release_index"] == candidate
            assert raw.published_at == datetime(2014, 5, 30, 4, tzinfo=UTC)
        assert plain.call_count == compressed.call_count == 1
    finally:
        await source.client.close()
