from base64 import b64encode
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.adapters.sec import (
    _sec_release_index_matches,
    reconciled_sec_acceptance_clock,
    sec_submission_header,
)

ACCESSION = "0000000000-15-002246"
PATH = f"edgar/data/1589526/{ACCESSION}.txt"
ROW = f"1589526|Blue Bird Corp|UPLOAD|20150115|{PATH}"
ALIAS = f"1589526|Hennessy Capital Acquisition Corp.|UPLOAD|20150115|{PATH}"


def _proof(rows):
    raw = (
        "CIK|Company Name|Form Type|Date Filed|Filename\n----------\n" + "\n".join(rows)
    ).encode()
    return {
        "source_url": "https://www.sec.gov/Archives/edgar/daily-index/2015/QTR2/master.20150413.idx",
        "authenticated_origin": "https://www.sec.gov",
        "sha256": sha256(raw).hexdigest(),
        "raw_bytes_base64": b64encode(raw).decode(),
    }


@pytest.mark.parametrize("rows", [[ROW], [ROW, ALIAS], [ROW, ROW, ALIAS]])
def test_sec_release_index_accepts_same_filing_under_historical_names(rows):
    assert _sec_release_index_matches(
        _proof(rows), date(2015, 4, 13), ACCESSION, "0001589526", "UPLOAD"
    )


@pytest.mark.parametrize(
    "bad_row",
    [
        ALIAS.replace("1589526|", "1589527|", 1),
        ALIAS.replace("|UPLOAD|", "|CORRESP|"),
        ALIAS.replace("|20150115|", "|20150116|"),
        "malformed row",
    ],
)
def test_sec_release_index_rejects_conflicting_identity_or_date(bad_row):
    assert not _sec_release_index_matches(
        _proof([ROW, bad_row]), date(2015, 4, 13), ACCESSION, "0001589526", "UPLOAD"
    )


@pytest.mark.parametrize(
    "change", [{"sha256": "0" * 64}, {"authenticated_origin": "https://other.test"}]
)
def test_duplicate_rows_do_not_bypass_source_authentication(change):
    assert not _sec_release_index_matches(
        _proof([ROW, ALIAS]) | change, date(2015, 4, 13), ACCESSION, "0001589526", "UPLOAD"
    )


@pytest.mark.parametrize("accession", ["0000950123-14-004352", "0000950123-14-005022"])
@pytest.mark.parametrize("corruption", [None, "hash", "identity", "release_before_acceptance"])
def test_explicit_public_release_precedes_archive_wrapper(accession, corruption):
    raw = (Path(__file__).parent / "fixtures" / "sec" / f"{accession}.hdr.sgml").read_bytes()
    if corruption == "release_before_acceptance":
        raw = raw.replace(b"<PUBLIC-REL-DATE>20140908", b"<PUBLIC-REL-DATE>20130101")
    header = sec_submission_header(raw)
    assert header is not None
    assert header.public_release_date != header.archive_date
    indexed_accession = "0000950123-14-000000" if corruption == "identity" else accession
    filed = "20140429" if accession.endswith("004352") else "20140506"
    content = (
        "CIK|Company Name|Form Type|Date Filed|Filename\n----------\n"
        f"1604481|Euronav NV|DRS|{filed}|edgar/data/1604481/{indexed_accession}.txt\n"
    ).encode()
    proof = {
        "source_url": "https://www.sec.gov/Archives/edgar/daily-index/2014/QTR3/master.20140908.idx",
        "authenticated_origin": "https://www.sec.gov",
        "sha256": "0" * 64 if corruption == "hash" else sha256(content).hexdigest(),
        "raw_bytes_base64": b64encode(content).decode(),
    }
    clock = reconciled_sec_acceptance_clock(
        header.accepted_at,
        header,
        accession=accession,
        cik="0001604481",
        form="DRS",
        public_release_index=proof,
    )
    if corruption:
        assert clock is None
    else:
        assert clock is not None
        assert clock.public_available_at == datetime(2014, 9, 9, 4, tzinfo=UTC)
