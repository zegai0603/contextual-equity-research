"""Cash-only primary captions never admit restricted/composite cash or stale fallback."""

import gzip
import json
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from hashlib import sha256

import pytest
from bs4 import BeautifulSoup

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.cash_presentation import _primary_cash_candidate
from quant_research.processing.companyfacts.liabilities import _primary_liability_rows
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)
from quant_research.processing.inline_xbrl import inline_primary_values, primary_contexts_and_units
from tests.test_companyfacts_normalization import (
    _incorporated_exhibit_cash_document,
    _incorporated_exhibit_cash_facts,
)
from tests.test_obsolete_financial_sources import FIXTURES, _source


def _original():
    metadata = json.loads((FIXTURES / "JACK-current-source.json").read_text())
    body = gzip.decompress((FIXTURES / "JACK-current.html.gz").read_bytes())
    assert sha256(body).hexdigest() == metadata["sha256"]
    return RawDocument.model_validate(
        {k: v for k, v in metadata.items() if k in RawDocument.model_fields} | {"raw_bytes": body}
    )


def test_authentic_cash_only_source_reconciles_cash_and_current_liability_readers():
    facts, cutoff = _source("JACK")
    original = _original()
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=(original,))
    cash = metrics["cash"]
    assert cash["value"] == "46318000"
    assert cash["end"] == "2026-07-05"
    assert cash["concept"] == "Cash"
    assert cash["primary_reconciliation"]["presentation_label"] == "Cash"
    assert cash["primary_reconciliation"]["raw_sha256"] == sha256(original.raw_bytes).hexdigest()
    required = primary_financial_reconciliation_accessions(facts, cutoff)
    assert "0000807882-16-000033" not in required
    assert original.provider_id in required
    assert metrics["current_capital_reconciliation"]["anchors"]["cash"]["value"] == "46318000"
    soup = BeautifulSoup(original.raw_bytes, "lxml")
    contexts, units = primary_contexts_and_units(soup)
    rows = _primary_liability_rows(
        soup,
        partial(
            inline_primary_values,
            period_end="2026-07-05",
            issuer_cik="0000807882",
            contexts=contexts,
            units=units,
            require_aggregate_context=True,
        ),
    )
    assert rows is not None
    assert rows[2] == Decimal("2802315000")
    assert "Restricted cash 25,453" in " ".join(rows[0].stripped_strings)
    # Duplicate delivery of identical original bytes never adds a second cash balance.
    duplicate = normalize_companyfacts(facts, cutoff, primary_documents=(original, original))
    assert duplicate["cash"] == cash


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "caption",
        "restricted",
        "composite",
        "issuer",
        "period",
        "unit",
        "qname",
        "namespace",
        "conflicting_fact",
    ],
)
def test_unproven_current_cash_never_falls_back_to_old_2016_amount(damage):
    facts, cutoff = _source("JACK")
    original = _original()
    soup = BeautifulSoup(original.raw_bytes, "lxml")
    current = soup.find("ix:nonfraction", attrs={"name": "us-gaap:Cash", "contextref": "c-3"})
    row = current.find_parent("tr")
    context = soup.find(attrs={"id": "c-3"})
    if damage in {"caption", "restricted"}:
        row.find("td").clear()
        row.find("td").append("Funds available" if damage == "caption" else "Restricted cash")
    elif damage == "composite":
        current["name"] = "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
    elif damage == "issuer":
        context.find("xbrli:identifier").string = "0000000001"
    elif damage == "period":
        context.find("xbrli:instant").string = "2025-07-05"
    elif damage == "unit":
        soup.find(attrs={"id": current["unitref"]}).find("xbrli:measure").string = "iso4217:EUR"
    elif damage == "qname":
        current["name"] = "jack:Cash"
    elif damage == "namespace":
        current["xmlns:us-gaap"] = "https://not-fasb.example/"
    elif damage == "conflicting_fact":
        facts = deepcopy(facts)
        facts["facts"]["us-gaap"]["Cash"]["units"]["USD"].append(
            {
                "val": 1,
                "end": "2026-07-05",
                "filed": "2026-08-12",
                "form": "10-Q",
                "fp": "Q3",
                "accn": original.provider_id,
            }
        )
    documents = (
        ()
        if damage == "missing"
        else (original.model_copy(update={"raw_bytes": str(soup).encode()}),)
    )
    metrics = normalize_companyfacts(facts, cutoff, primary_documents=documents)
    assert "cash" not in metrics
    assert metrics["cash_primary_coverage"]["status"] == "primary_reconciliation_required"
    assert metrics["current_capital_reconciliation"]["anchors"]["cash"] == {}


def test_conflicting_incorporated_cash_keeps_current_source_required_without_fallback():
    facts = _incorporated_exhibit_cash_facts()
    original = _incorporated_exhibit_cash_document()
    current = facts["facts"]["us-gaap"]["Cash"]["units"]["USD"]
    current.append(current[0] | {"val": 1})
    facts["facts"]["us-gaap"]["CashAndCashEquivalentsAtCarryingValue"] = {
        "units": {"USD": [current[0] | {"end": "2022-12-31", "accn": "0000080661-23-000007"}]}
    }
    cutoff = datetime(2024, 2, 27, tzinfo=UTC)
    assert _primary_cash_candidate(facts, cutoff)["accn"] == original.provider_id
    assert original.provider_id in primary_financial_reconciliation_accessions(facts, cutoff)
    metrics = normalize_companyfacts(facts, cutoff, supplementary_documents=(original,))
    assert "cash" not in metrics
    assert metrics["cash_primary_coverage"]["status"] == "primary_reconciliation_required"


def test_early_deficit_heading_cannot_hide_unreconciled_liabilities():
    original = _original()
    soup = BeautifulSoup(original.raw_bytes, "lxml")
    current = soup.find("ix:nonfraction", attrs={"name": "us-gaap:Cash", "contextref": "c-3"})
    table = current.find_parent("table")
    debt = table.find(
        "ix:nonfraction", attrs={"name": "us-gaap:LongTermDebtAndCapitalLeaseObligationsCurrent"}
    )
    heading = soup.new_tag("tr")
    cell = soup.new_tag("td")
    cell.string = "Stockholders’ deficit"
    heading.append(cell)
    debt.find_parent("tr").insert_before(heading)
    contexts, units = primary_contexts_and_units(soup)
    assert (
        _primary_liability_rows(
            soup,
            partial(
                inline_primary_values,
                period_end="2026-07-05",
                issuer_cik="0000807882",
                contexts=contexts,
                units=units,
                require_aggregate_context=True,
            ),
        )
        is None
    )
