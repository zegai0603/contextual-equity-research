"""Exact current primary Item2.02 associations, with immutable original source clocks."""

import gzip
import json
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalize import normalize_document
from quant_research.services.sec_event_terms import (
    _earnings_announcement_period,
    associated_earnings_source,
)

FIXTURES = Path(__file__).parent / "fixtures/sec/earnings_current_originals"


def original(ticker):
    row = next(
        row
        for row in json.loads((FIXTURES / "metadata.json").read_text())
        if row["ticker"] == ticker
    )
    documents = []
    for kind in ("event", "periodic"):
        data = row[kind]
        raw = gzip.decompress((FIXTURES / data["raw_file"]).read_bytes())
        assert sha256(raw).hexdigest() == data["sha256"]
        documents.append(
            RawDocument.model_validate(
                {k: v for k, v in data.items() if k in RawDocument.model_fields}
                | {"raw_bytes": raw}
            )
        )
    return row, *documents


@pytest.mark.parametrize("ticker", ["AGCO", "BKR", "CVNA"])
def test_authentic_current_earnings_association_reproduces_exact_period_and_clocks(ticker):
    row, event, periodic = original(ticker)
    cutoff = max(
        getattr(document, clock)
        for document in (event, periodic)
        for clock in ("published_at", "first_seen_at", "retrieved_at")
    )
    result = associated_earnings_source(
        event,
        periodic,
        row["issuer"],
        row["cik"],
        cutoff,
        row["selection"] | {"status": "selected"},
    )
    assert result["status"] == "verified"
    assert result["period_end"] == "2026-06-30"
    assert result["event_sha256"] == row["event"]["sha256"]
    text = normalize_document(event).text
    assert len(result["announcement_spans"]) == 1
    assert all(span in text for span in result["announcement_spans"])
    assert result["published_at"] == event.published_at.isoformat()
    assert result["first_seen_at"] == event.first_seen_at.isoformat()
    assert result["retrieved_at"] == event.retrieved_at.isoformat()
    if ticker == "AGCO":
        # Keep both actual clocks; source authentication owns the complete submission header.
        assert row["submission_row"]["acceptanceDateTime"] == "2026-07-30T16:44:04.000Z"
        assert event.published_at == datetime(2026, 7, 30, 12, 44, 4, tzinfo=UTC)


@pytest.mark.parametrize(
    "damage",
    [
        "unknown_suffix",
        "nonterminal_suffix",
        "wrong_cover",
        "duplicate_cover",
        "other_definition",
        "extra_definition",
        "malformed_definition",
        "future_date",
        "malformed_date",
        "negated",
        "prospective",
        "wrong_item",
        "conflicting_period",
        "exhibit_only",
    ],
)
def test_new_definition_and_cover_forms_remain_exact(damage):
    row, event, _ = original("AGCO")
    text = normalize_document(event).text
    issuer = row["issuer"]
    statement = (
        "On July 30, 2026, AGCO Corporation (“AGCO” or the “Company”) issued a press release "
        "reporting its financial results for the second quarter ended June 30, 2026"
    )
    assert statement in text
    if damage == "unknown_suffix":
        issuer = "AGCO CORP /OTHER"
    elif damage == "nonterminal_suffix":
        issuer = "AGCO /DE CORP"
    elif damage == "wrong_cover":
        text = text.replace("AGCO CORPORATION\n(Exact name", "OTHER CORPORATION\n(Exact name")
    elif damage == "duplicate_cover":
        text = text.replace(
            "AGCO CORPORATION\n(Exact name",
            "AGCO CORPORATION\n(Exact name of Registrant as specified in its charter)\n"
            "AGCO CORPORATION\n(Exact name",
        )
    elif damage == "other_definition":
        text = text.replace(
            statement,
            "Other Corporation (“AGCO” or the “Company”)\n"
            + statement.replace("AGCO Corporation (“AGCO” or the “Company”)", "the Company"),
        )
    elif damage in {"extra_definition", "malformed_definition"}:
        replacement = (
            "(“AGCO” or the “Company” and affiliates)"
            if damage == "extra_definition"
            else "(“AGCO or the “Company”)"
        )
        text = text.replace("(“AGCO” or the “Company”)", replacement)
    elif damage in {"future_date", "malformed_date"}:
        text = text.replace(
            "On July 30, 2026",
            "On December 30, 2026" if damage == "future_date" else "On July 99, 2026",
        )
    elif damage in {"negated", "prospective"}:
        text = text.replace(
            "issued a press release",
            "did not issue a press release"
            if damage == "negated"
            else "will issue a press release",
        )
    elif damage == "wrong_item":
        text = text.replace("Item 2.02.", "Item 7.01.")
    elif damage == "conflicting_period":
        text = text.replace(
            "Item 9.01.", statement.replace("June 30, 2026", "March 31, 2026") + ".\nItem 9.01."
        )
    elif damage == "exhibit_only":
        text = text.replace(statement, "The Company issued a release") + "\n" + statement
    assert _earnings_announcement_period(text, issuer, as_of=date(2026, 10, 12)) is None


@pytest.mark.parametrize(
    "damage",
    [
        "foreign_actor",
        "wrong_cover",
        "future_end",
        "invalid_end",
        "future_announcement",
        "invalid_announcement",
        "conflicting_period",
        "negated",
        "prospective",
        "wrong_item",
        "exhibit_only",
    ],
)
def test_fiscal_quarter_requires_exact_completed_primary_issuer_period(damage):
    row, event, _ = original("CVNA")
    text = normalize_document(event).text
    statement = (
        'On July 29, 2026, Carvana Co. (the "Company") announced its financial results '
        "for the fiscal quarter ended June 30, 2026"
    )
    assert statement in text
    changes = {
        "foreign_actor": ('Carvana Co. (the "Company")', 'Other Co. (the "Company")'),
        "wrong_cover": ("CARVANA CO.\n(Exact name", "OTHER CO.\n(Exact name"),
        "future_end": ("ended June 30, 2026", "ended December 31, 2026"),
        "invalid_end": ("ended June 30, 2026", "ended June 99, 2026"),
        "future_announcement": ("On July 29, 2026", "On December 29, 2026"),
        "invalid_announcement": ("On July 29, 2026", "On July 99, 2026"),
        "negated": ("announced its", "did not announce its"),
        "prospective": ("announced its", "will announce its"),
        "wrong_item": ("Item 2.02 Results", "Item 7.01 Results"),
    }
    if damage == "conflicting_period":
        text = text.replace(
            "Item 9.01", statement.replace("June 30", "March 31") + ".\nItem 9.01", 1
        )
    elif damage == "exhibit_only":
        text = text.replace(statement, "The Company issued a release") + "\n" + statement
    else:
        old, new = changes[damage]
        assert old in text
        text = text.replace(old, new)
    assert _earnings_announcement_period(text, row["issuer"], as_of=date(2026, 10, 12)) is None
