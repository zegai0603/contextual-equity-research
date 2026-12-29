"""Exact original cash co-tags and investing aliases; no financial eligibility waiver."""

import gzip
import json
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.investing import (
    _primary_investing_section,
    primary_investing_row_classification,
)
from quant_research.processing.inline_xbrl import primary_duration_rows, primary_signed_row
from quant_research.services.sec_evidence_resolution import (
    authenticate_primary_investing_capex,
    resolve_primary_investing_capex,
)
from quant_research.storage import MemoryObjectStore

FIXTURES = Path(__file__).parent / "fixtures" / "current_investing_capex"
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


@pytest.fixture(scope="module")
def packets():
    result = {}
    for ticker in ("CW", "PNR", "PTC"):
        packet = json.loads(
            gzip.decompress((FIXTURES / f"{ticker}-source-scope.json.gz").read_bytes())
        )
        for doc in packet["documents"]:
            assert sha256(doc["raw_text"].encode()).hexdigest() == doc["sha256"]
        result[ticker] = packet
    return result


def scope(packet, role):
    period = packet["fundamental"]["metrics"]["operating_cash_flow_ltm"]["components"][role]
    doc = next(d for d in packet["documents"] if d["provider_id"] == period["accession"])
    soup = BeautifulSoup(doc["raw_text"], "lxml")
    issuer = packet["security"]["cik"]
    contexts, units = primary_duration_rows(soup, period, issuer)
    tables = [
        t
        for t in soup.find_all("table")
        if not t.find("table")
        and t.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
        )
    ]
    assert len(tables) == 1
    return soup, tables[0], period, issuer, contexts, units, doc


def section(packet, role):
    soup, table, period, issuer, contexts, units, _ = scope(packet, role)
    try:
        return _primary_investing_section(table, soup, period, issuer, contexts, units)
    finally:
        soup.decompose()


@pytest.mark.parametrize("role", ["current_ytd", "prior_ytd"])
def test_original_nested_operating_cash_is_one_observation(packets, role):
    packet = packets["PNR"]
    soup, table, period, issuer, contexts, units, _ = scope(packet, role)
    try:
        anchor = table.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
        )
        row = primary_signed_row(
            anchor.find_parent("tr"), period["concept"], issuer, contexts, units
        )
        assert row is not None and Decimal(row["value"]) == Decimal(period["value"])
        result = _primary_investing_section(table, soup, period, issuer, contexts, units)
        assert result is not None
        productive = [
            r
            for r in result["investing_rows"]
            if r["classification"].startswith("capital_expenditure_")
        ]
        assert len(productive) == 1 and productive[0]["classification"] == "capital_expenditure_ppe"
    finally:
        soup.decompose()
    assert packet["missing_accessions"] == ["0000077360-26-000007"]


@pytest.mark.parametrize(
    "defect",
    [
        "context",
        "unit",
        "scale",
        "sign",
        "format",
        "decimals",
        "nil",
        "hidden",
        "namespace",
        "inline_namespace",
        "unknown_concept",
        "duplicate",
        "sibling",
        "value",
    ],
)
def test_nested_operating_tags_reject_conflicting_or_extra_facts(packets, defect):
    soup, table, period, issuer, contexts, units, _ = scope(packets["PNR"], "current_ytd")
    anchor = table.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
    )
    row = anchor.find_parent("tr")
    items = row.find_all("ix:nonfraction", attrs={"contextref": set(contexts)})
    outer, inner = items
    if defect in {"context", "unit", "scale", "sign", "format", "decimals"}:
        key = {"context": "contextref", "unit": "unitref"}.get(defect, defect)
        inner[key] = {"scale": "7", "sign": "+", "decimals": "-9"}.get(defect, "untrusted")
    elif defect == "nil":
        inner["xsi:nil"] = "true"
    elif defect == "hidden":
        inner["style"] = "display:none"
    elif defect in {"namespace", "inline_namespace"}:
        inner["xmlns:" + ("us-gaap" if defect == "namespace" else "ix")] = "urn:untrusted"
    elif defect == "unknown_concept":
        inner["name"] = "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    elif defect == "duplicate":
        outer.append(deepcopy(inner))
    elif defect == "sibling":
        inner.extract()
        outer.string = inner.get_text()
        outer.insert_after(inner)
    elif defect == "value":
        outer.append("9")
    try:
        assert primary_signed_row(row, period["concept"], issuer, contexts, units) is None
    finally:
        soup.decompose()


def test_dimensioned_read_is_explicit_and_keeps_issuer_and_currency_guards(packets):
    soup, table, period, issuer, contexts, units, _ = scope(packets["CW"], "current_ytd")
    item = table.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:" + period["concept"], "contextref": set(contexts)},
    )
    row = item.find_parent("tr")
    # Controlled caller context: this tests the flag, not a forged source admission.
    dimensional = {key: (value[0], value[1], False) for key, value in contexts.items()}
    try:
        assert primary_signed_row(row, period["concept"], issuer, dimensional, units) is None
        assert primary_signed_row(
            row, period["concept"], issuer, dimensional, units, require_aggregate_context=False
        )
        assert (
            primary_signed_row(
                row,
                period["concept"],
                "0000000001",
                dimensional,
                units,
                require_aggregate_context=False,
            )
            is None
        )
        assert (
            primary_signed_row(
                row, period["concept"], issuer, dimensional, {}, require_aggregate_context=False
            )
            is None
        )
    finally:
        soup.decompose()


def test_complete_cw_sections_preserve_gross_capex_and_separate_grant(packets):
    values = []
    for role in ("annual", "current_ytd", "prior_ytd"):
        result = section(packets["CW"], role)
        assert result is not None
        assert sum(Decimal(row["cash_value"]) for row in result["investing_rows"]) == Decimal(
            result["cash_subtotal"]["cash_value"]
        )
        capex = [
            row
            for row in result["investing_rows"]
            if row["classification"].startswith("capital_expenditure_")
        ]
        assert len(capex) == 1
        values.append(-Decimal(capex[0]["cash_value"]))
    assert values == list(map(Decimal, ["89692000", "41283000", "35154000"]))
    assert values[0] + values[1] - values[2] == Decimal("95821000")
    current = section(packets["CW"], "current_ytd")
    grant = next(
        row
        for row in current["investing_rows"]
        if row["classification"] == "productive_asset_grant_receipt"
    )
    assert Decimal(grant["cash_value"]) == Decimal("8528000")


def test_original_capex_publication_and_raw_readback_reproduce(packets):
    packet = packets["CW"]
    periods, sources = {}, {}
    store = MemoryObjectStore()
    for role in ("annual", "current_ytd", "prior_ytd"):
        soup, _, period, issuer, _, _, doc = scope(packet, role)
        soup.decompose()
        result = section(packet, role)
        periods[role] = period | result
        components = {
            r["classification"]: -Decimal(r["cash_value"])
            for r in result["investing_rows"]
            if r["classification"].startswith("capital_expenditure_")
        }
        assert resolve_primary_investing_capex(doc["normalized_text"], periods[role], components)
        document = SimpleNamespace(**doc)
        document.object_key = store.put_immutable(
            "sec_edgar", doc["provider_id"], doc["raw_text"].encode()
        )
        sources[role] = document
    assert (
        authenticate_primary_investing_capex(periods, sources, issuer, object_store=store) is None
    )
    altered = deepcopy(periods)
    altered["current_ytd"]["investing_rows"][0]["cash_value"] = "0"
    with pytest.raises(ValueError, match="inventory differs"):
        authenticate_primary_investing_capex(altered, sources, issuer, object_store=store)


@pytest.mark.parametrize(
    "defect", ["namespace", "caption", "direction", "amount", "grant_namespace", "grant_direction"]
)
def test_new_investing_aliases_reject_changed_source_incidence(packets, defect):
    rows = section(packets["CW"], "current_ytd")["investing_rows"]
    row = deepcopy(
        next(
            r
            for r in rows
            if r["classification"]
            == (
                "productive_asset_grant_receipt"
                if defect.startswith("grant")
                else "capital_expenditure_ppe"
            )
        )
    )
    if defect == "namespace":
        row["namespace_uri"] = "urn:untrusted"
    elif defect == "caption":
        row["source_text"] = "purchases of tax equity investments"
    elif defect in {"direction", "grant_direction"}:
        row["cash_value"] = str(-Decimal(row["cash_value"]))
    elif defect == "amount":
        row["value"] = str(Decimal(row["value"]) + 1)
    elif defect == "grant_namespace":
        row["issuer_namespace"] = False
    assert primary_investing_row_classification(row) is None


def test_ptc_hedge_and_tax_equity_read_by_their_non_capital_elements(packets):
    # A solar tax-equity contribution and net-investment hedge settlements carry standard
    # elements whose definitions exclude productive spending, so they no longer hold capex.
    for role in ("annual", "current_ytd", "prior_ytd"):
        rows = section(packets["PTC"], role)["investing_rows"]
        roles = {row["source_text"]: row["classification"] for row in rows}
        if role != "annual":  # The annual statement has no tax-equity line.
            assert roles["contribution to solar energy equity investment"] == (
                "non_capital_investing"
            )
        assert roles["settlement of net investment hedges"] == "non_capital_investing"
        assert roles["additions to property and equipment"] == "capital_expenditure_ppe"
