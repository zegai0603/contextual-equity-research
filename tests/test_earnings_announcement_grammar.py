"""Original primary announcements and narrow adverse source-context controls."""

import gzip
import json
from datetime import date
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.services.sec_event_terms import _earnings_announcement_period as parse_period


def _earnings_announcement_period(text, issuer):
    return parse_period(text, issuer, as_of=date(2026, 10, 11))


def original(ticker):
    rows = json.loads(
        gzip.decompress(
            (
                Path(__file__).parent / "fixtures/sec/earnings-announcement-grammar.json.gz"
            ).read_bytes()
        )
    )
    row = next(row for row in rows if row["ticker"] == ticker)
    assert sha256(row["normalized_text"].encode()).hexdigest() == row["normalized_sha256"]
    return row["normalized_text"], row["issuer"]


@pytest.mark.parametrize("ticker", ["DIOD", "BLZE"])
def test_original_primary_earnings_release_explicitly_reports_current_period(ticker):
    text, issuer = original(ticker)
    period, spans = _earnings_announcement_period(text, issuer)
    assert period == date(2026, 6, 30)
    assert len(spans) == 1
    assert spans[0] in text
    assert "issued a press release announcing its financial results" in spans[0]


def test_quarter_number_and_incidental_table_date_do_not_establish_announcement_end():
    assert _earnings_announcement_period(*original("EXE")) is None


@pytest.mark.parametrize(
    "defect",
    [
        "issuer",
        "cover",
        "duplicate_cover",
        "actor",
        "company_definition",
        "outside_item",
        "prospective",
        "negated",
        "conflicting_period",
        "malformed_date",
        "no_ended_date",
        "exhibit_only",
        "meaningful_name_word",
    ],
)
def test_primary_issuer_period_context_must_remain_unambiguous(defect):
    text, issuer = original("BLZE")
    statement = (
        "the Company issued a press release announcing its financial results "
        "for the quarter ended June 30, 2026"
    )
    if defect == "issuer":
        issuer = "Other Inc."
    elif defect == "cover":
        text = text.replace("Backblaze, Inc.\n(Exact name", "Other Inc.\n(Exact name")
    elif defect == "duplicate_cover":
        text = text.replace(
            "Backblaze, Inc.\n(Exact name",
            "Other Inc.\n(Exact name of registrant as specified in its charter)\n"
            "Backblaze, Inc.\n(Exact name",
        )
    elif defect == "actor":
        text = text.replace(statement, statement.replace("the Company", "Other Inc."))
    elif defect == "company_definition":
        text = text.replace("On August 3, 2026", 'Other Inc. (the "Company")\nOn August 3, 2026')
    elif defect == "outside_item":
        text = text.replace("Item 2.02 Results", "Item 7.01 Results")
    elif defect in {"prospective", "negated"}:
        verb = "will issue" if defect == "prospective" else "did not issue"
        text = text.replace("issued a press release", verb + " a press release")
    elif defect == "conflicting_period":
        text = text.replace(
            "Item 9.01 Financial Statements",
            statement.replace("June 30", "September 30") + ".\nItem 9.01 Financial Statements",
        )
    elif defect == "malformed_date":
        text = text.replace(statement, statement.replace("June 30", "June 31"))
    elif defect == "no_ended_date":
        text = text.replace(statement, statement.replace(" ended June 30, 2026", ""))
    elif defect == "exhibit_only":
        text = text.replace(statement, "the Company issued a press release")
        text += "\n" + statement
    elif defect == "meaningful_name_word":
        issuer = "Backblaze Storage Inc."
    assert _earnings_announcement_period(text, issuer) is None


def test_explicit_named_actor_remains_bound_to_cover_registrant():
    text, issuer = original("DIOD")
    text = text.replace(
        "Diodes Incorporated (the “Company”) issued",
        "Other Incorporated (the “Company”) issued",
    )
    assert _earnings_announcement_period(text, issuer) is None


def test_arbitrary_parenthetical_suffix_is_not_an_issuer_alias():
    text, _ = original("DIOD")
    assert _earnings_announcement_period(text, "DIODES INC /OTHER/") is None


@pytest.mark.parametrize("stated", ["December 3, 2026", "August 99, 2026"])
def test_active_issuance_date_must_be_valid_and_known(stated):
    text, issuer = original("BLZE")
    text = text.replace("On August 3, 2026", "On " + stated)
    assert _earnings_announcement_period(text, issuer) is None
