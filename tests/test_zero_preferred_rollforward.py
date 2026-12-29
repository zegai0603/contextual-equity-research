import gzip
import json
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.processing.normalize import _html_to_text
from quant_research.services.sec_evidence_resolution import scan_claim_occurrences

_FIXTURE = Path(__file__).parent / "fixtures/parent-earnings/ENS-originals.json.gz"
_SOURCE = next(
    doc
    for doc in json.loads(gzip.decompress(_FIXTURE.read_bytes()))["documents"]
    if doc["provider_id"] == "0001628280-26-056208"
)
RAW = _SOURCE["raw_text"].encode()
TEXT = _html_to_text(RAW)[0]
COVER = "For the quarterly period ended July 5, 2026\n"
HEADER = next(line for line in TEXT.splitlines() if "| | Preferred Stock | | Common Stock" in line)
START = TEXT.index(HEADER)
END = TEXT.index("The following demonstrates", START)
TABLE = TEXT[START:END] + "End of table.\n"
ZERO_LINE = next(line for line in TEXT.splitlines() if "no shares issued or outstanding" in line)


def test_authentic_complete_filing_dismisses_only_three_zero_preferred_mentions():
    assert (
        sha256(RAW).hexdigest()
        == "01ddec86d923383d50f898871334129b3fcb7ed5f9b4080bc22bed0a3ed22c78"
    )
    assert (
        sha256(TEXT.encode()).hexdigest()
        == "dc8f4c3f5e0d81152b83d3221002e9e82cb140903c217460b0b8663269ed71a6"
    )
    result = scan_claim_occurrences(TEXT, "10-Q")
    assert result.observed_count == 5
    assert [item["term"] for item in result.retained] == [
        "purchase agreement",
        "purchase agreement",
    ]
    assert [item["resolution_reason"] for item in result.dismissed] == [
        "authorized_preferred_stock_none_issued",
        "zero_preferred_stock_equity_rollforward_column",
        "zero_preferred_stock_equity_rollforward_column",
    ]
    for item in (*result.dismissed, *result.retained):
        assert TEXT[item["evidence_start"] : item["evidence_end"]] == item["evidence_text"]


@pytest.mark.parametrize("conjunction", ["and", "or"])
def test_explicit_negative_issuance_preserves_same_clause_guard(conjunction):
    line = ZERO_LINE.replace("issued or outstanding", f"issued {conjunction} outstanding")
    assert not scan_claim_occurrences(COVER + line, "10-Q").retained


@pytest.mark.parametrize(
    "mutation",
    [
        "not no shares issued or outstanding",
        "if approved, no shares issued or outstanding",
        "no shares issued or outstanding except for Class B",
        "no shares issued or outstanding; 10 shares outstanding",
        "no shares issued or outstanding; 1 share remains issued",
        "no shares issued or outstanding; common stock has none issued",
    ],
)
def test_negative_phrase_does_not_hide_contradictions(mutation):
    line = ZERO_LINE.replace("no shares issued or outstanding", mutation)
    if "common stock" in mutation:
        line = line.replace("no shares issued or outstanding; ", "10 shares outstanding; ")
    assert scan_claim_occurrences(COVER + line, "10-Q").retained


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("$ | —", "$ | 1"),
        ("$ | —", "$ | unknown"),
        ("$ | —", "$ | "),
        ("| | Preferred Stock | | Common Stock", "| | Common Stock | | Preferred Stock"),
        ("| | Preferred Stock", "| | Preferred Stock Class A"),
        ("| | Common Stock", "| | Preferred Stock Class B"),
        ("Balance at July 5, 2026", "Closing equity"),
        ("Balance at July 5, 2026", "Balance at July 5, 2027"),
        ("Balance at March 31, 2026", "Balance at March 31, 2027"),
        ("Balance at July 5, 2026", "Balance at July 45, 2026"),
        ("Other comprehensive income:", "Preferred issuance:"),
        (
            "Other comprehensive income: | | | | | | | | | | | | | | —",
            "Other comprehensive income: | | | | | | | | | | | | | | 1",
        ),
        (
            "Other comprehensive income: | | | | | | | | | | | | | | —",
            "Other comprehensive income: | | | | | | | | | | | | | | unknown",
        ),
        ("Stock-based compensation | | —", "Stock-based compensation | | unknown"),
        ("Stock-based compensation | | —", "Stock-based compensation | | "),
        ("Stock-based compensation | | —", "Stock-based compensation | | 1"),
    ],
)
def test_rollforward_requires_exact_zero_column_and_dated_complete_rows(before, after):
    assert before in TABLE
    result = scan_claim_occurrences(COVER + TABLE.replace(before, after), "10-Q")
    assert result.retained


@pytest.mark.parametrize(
    ("cover", "form"),
    [
        ("", "10-Q"),
        (COVER.replace("2026", "2025"), "10-Q"),
        (COVER + COVER.replace("2026", "2025"), "10-Q"),
        (COVER, "8-K"),
        (COVER, "4"),
    ],
)
def test_rollforward_requires_unambiguous_periodic_cover(cover, form):
    assert scan_claim_occurrences(cover + TABLE, form).retained


def test_rollforward_heading_does_not_dismiss_separate_preferred_or_contract_terms():
    text = COVER + TABLE + "Preferred stock issued after quarter end. A purchase agreement remains."
    result = scan_claim_occurrences(text, "10-Q/A")
    assert len(result.dismissed) == 1
    assert [item["term"] for item in result.retained] == ["preferred stock", "purchase agreement"]


def test_header_alone_and_missing_first_balance_stay_unknown():
    assert scan_claim_occurrences(COVER + HEADER, "10-Q").retained
    lines = TABLE.splitlines()
    assert scan_claim_occurrences(COVER + "\n".join(lines[:1] + lines[2:]), "10-Q").retained
