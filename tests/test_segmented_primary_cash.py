"""Consolidated unrestricted cash requires both source segment inventories and totals."""

import base64
import gzip
import json
from datetime import UTC, datetime
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

import pytest

from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.companyfacts.cash_presentation import (
    primary_cash_reconciliation_accession,
)
from quant_research.processing.companyfacts.normalization import (
    normalize_companyfacts,
    primary_financial_reconciliation_accessions,
)

CUTOFF = datetime(2026, 10, 14, 0, 40, tzinfo=UTC)
CURRENT = "0001193125-26-323642"
OLD = "0001564590-19-028370"
ISSUER = "0000075362"
BROAD = (
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
    "IncludingDisposalGroupAndDiscontinuedOperations"
)
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


@lru_cache
def fixture():
    return json.loads(
        gzip.decompress(
            (
                Path(__file__).parent
                / "fixtures/primary_financial_presentations/PCAR-current-segmented-cash.json.gz"
            ).read_bytes()
        )
    )


def facts():
    row = fixture()["companyfacts"]
    body = gzip.decompress(base64.b64decode(row["companyfacts_gzip_base64"]))
    assert sha256(body).hexdigest() == row["companyfacts_sha256"]
    return json.loads(body)


def original():
    row = fixture()
    body = gzip.decompress(base64.b64decode(row["primary_gzip_base64"]))
    assert sha256(body).hexdigest() == row["primary_raw_sha256"]
    return RawDocument.model_validate(row["primary"]["metadata"] | {"raw_bytes": body})


def test_actual_current_cash_source_replaces_obsolete_dependency_only_with_proof():
    selected = primary_financial_reconciliation_accessions(facts(), CUTOFF)
    assert CURRENT in selected and OLD not in selected
    assert primary_cash_reconciliation_accession(facts(), CUTOFF) == CURRENT
    metrics = normalize_companyfacts(facts(), CUTOFF, primary_documents=[original()])
    assert metrics["cash"]["value"] == "5574700000"
    assert (
        metrics["cash"]["primary_reconciliation"]["contract"]
        == "sec-segmented-unrestricted-cash.v1"
    )


def test_missing_current_original_removes_obsolete_cash_and_retains_hold():
    metrics = normalize_companyfacts(facts(), CUTOFF)
    assert "cash" not in metrics
    assert metrics["cash_primary_coverage"]["accession"] == CURRENT


def test_current_segmented_liabilities_preserve_borrowings_without_receivable_netting():
    metrics = normalize_companyfacts(facts(), CUTOFF, primary_documents=[original()])
    debt = metrics.get("debt_total")
    assert debt is not None
    from decimal import Decimal

    assert Decimal(debt["value"]) == Decimal("14696400000")
    assert debt["debt_basis"] == "carrying"
    assert Decimal(debt["primary_reconciliation"]["total_liabilities"]) == Decimal("23658800000")


@pytest.mark.parametrize(
    "damage",
    [
        "duplicate_context",
        "wrong_axis",
        "axis_namespace",
        "member_namespace",
        "wrong_issuer",
        "wrong_date",
        "extra_period",
        "wrong_unit",
        "wrong_scale",
        "year_swap",
        "hidden_header",
        "hidden_cash",
        "restricted_caption",
        "cash_sibling_amount",
        "cash_amount",
        "asset_amount",
        "duplicate_cash",
        "missing_cash",
        "unbound_cash",
        "elimination",
        "flow_caption",
        "flow_amount",
        "flow_date",
    ],
)
def test_segmented_cash_rejects_incomplete_or_ambiguous_current_source(damage):
    from copy import deepcopy
    from decimal import Decimal

    from bs4 import BeautifulSoup

    from quant_research.processing.companyfacts.cash_presentation import (
        primary_segmented_cash_proof,
    )
    from quant_research.processing.inline_xbrl import primary_proof

    raw = original()
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    key = "C_af8b5244-ac49-42f0-a1f5-b0a1106b2e6b"
    cash = soup.find(
        "ix:nonfraction",
        attrs={"name": "us-gaap:CashAndCashEquivalentsAtCarryingValue", "contextref": key},
    )
    context = soup.find("xbrli:context", attrs={"id": key})
    row, table = cash.find_parent("tr"), cash.find_parent("table")
    if damage == "duplicate_context":
        context.insert_after(deepcopy(context))
    elif damage == "wrong_axis":
        context.find("xbrldi:explicitmember")["dimension"] = "srt:ProductOrServiceAxis"
    elif damage in {"axis_namespace", "member_namespace"}:
        prefix = "us-gaap" if damage == "axis_namespace" else "pcar"
        context.find("xbrldi:explicitmember")["xmlns:" + prefix] = "https://invalid.example"
    elif damage == "wrong_issuer":
        context.find("xbrli:identifier").string = "0000000001"
    elif damage == "wrong_date":
        context.find("xbrli:instant").string = "2025-06-30"
    elif damage == "extra_period":
        context.find("xbrli:period").append(
            BeautifulSoup("<xbrli:startdate>2026-01-01</xbrli:startdate>", "lxml").find(
                "xbrli:startdate"
            )
        )
    elif damage == "wrong_unit":
        cash["unitref"] = "unknown_currency"
    elif damage == "wrong_scale":
        cash["scale"] = "3"
    elif damage in {"year_swap", "hidden_header"}:
        header = next(c for c in table.find_all("td") if c.get_text(strip=True) == "2026")
        if damage == "year_swap":
            header.string = "2025"
        else:
            header.contents[0].wrap(soup.new_tag("span", style="display:none"))
    elif damage == "hidden_cash":
        row["style"] = "display:none"
    elif damage == "restricted_caption":
        row.find("td").string = "Restricted cash and cash equivalents"
    elif damage == "cash_sibling_amount":
        cash.insert_after(" 999 ")
    elif damage == "cash_amount":
        cash.string = "5,407.9"
    elif damage == "asset_amount":
        table.find(
            "ix:nonfraction", attrs={"name": "us-gaap:Assets", "contextref": key}
        ).string = "21,714.7"
    elif damage == "duplicate_cash":
        row.insert_after(deepcopy(row))
    elif damage == "missing_cash":
        row.decompose()
    elif damage in {"unbound_cash", "elimination"}:
        extra = deepcopy(row)
        for f in extra.find_all("ix:nonfraction"):
            f.unwrap()
        if damage == "elimination":
            extra.find("td").string = "Asset eliminations"
        row.insert_after(extra)
    else:
        flow = soup.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:" + BROAD,
                "contextref": "C_08bca147-69c3-40bf-b2a4-ef555a514e0e",
            },
        )
        if damage == "flow_caption":
            flow.find_parent("tr").find(
                "td"
            ).string = "Cash including discontinued operations at end of period"
        elif damage == "flow_amount":
            flow.string = "5,574.8"
        else:
            flow["contextref"] = "C_d1553e3f-9052-4c49-951c-35bd15392fe9"
    try:
        assert (
            primary_segmented_cash_proof(
                soup, ISSUER, "2026-06-30", Decimal("5574700000"), primary_proof(raw)
            )
            is None
        )
    finally:
        soup.decompose()


@pytest.mark.parametrize("damage", [None, "missing", "cash_row", "source_hash"])
def test_current_capital_replays_the_required_segmented_cash_receipt(damage):
    from types import SimpleNamespace

    from bs4 import BeautifulSoup

    from quant_research.services.sec_evidence_resolution import (
        _authenticate_current_capital,
        _current_capital_inventory,
    )

    raw = original()
    metrics = normalize_companyfacts(facts(), CUTOFF, primary_documents=[raw])
    if damage == "missing":
        metrics["cash"].pop("primary_reconciliation")
    elif damage == "cash_row":
        proof = metrics["cash"]["primary_reconciliation"]
        next(iter(proof["members"].values()))["cash"]["value"] = "5407800001"
    elif damage == "source_hash":
        metrics["cash"]["primary_reconciliation"]["source"]["raw_sha256"] = "0" * 64
    document = SimpleNamespace(
        provider_id=raw.provider_id,
        canonical_url=str(raw.canonical_url),
        published_at=raw.published_at,
        sha256=sha256(raw.raw_bytes).hexdigest(),
    )
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        if damage:
            with pytest.raises(ValueError, match="segmented cash interpretation"):
                _current_capital_inventory(soup, document, metrics, ISSUER, CUTOFF)
        else:
            inventory = _current_capital_inventory(soup, document, metrics, ISSUER, CUTOFF)
            _authenticate_current_capital(metrics, [inventory], ISSUER, CUTOFF)
    finally:
        soup.decompose()


@pytest.mark.parametrize(
    "damage", ["future_retrieval", "naive_observation", "reversed_clocks", "wrong_issuer"]
)
def test_new_cash_source_requires_current_original_identity_and_observation(damage):
    from datetime import timedelta

    raw = original()
    if damage == "future_retrieval":
        raw = raw.model_copy(update={"retrieved_at": CUTOFF + timedelta(seconds=1)})
    elif damage == "naive_observation":
        raw = raw.model_copy(update={"first_seen_at": raw.first_seen_at.replace(tzinfo=None)})
    elif damage == "reversed_clocks":
        raw = raw.model_copy(update={"first_seen_at": raw.retrieved_at + timedelta(seconds=1)})
    else:
        raw = raw.model_copy(
            update={"provider_metadata": raw.provider_metadata | {"issuer_cik": "0000000001"}}
        )
    if damage == "naive_observation":
        # model_copy bypasses RawDocument validation; test the new cash boundary directly.
        from quant_research.processing.companyfacts.cash_presentation import (
            _primary_cash_reconciliation,
        )

        assert _primary_cash_reconciliation(facts(), {}, CUTOFF, [raw]) is None
        return
    metrics = normalize_companyfacts(facts(), CUTOFF, primary_documents=[raw])
    assert "cash" not in metrics
    assert metrics["cash_primary_coverage"]["accession"] == CURRENT


@pytest.mark.parametrize(
    "damage",
    [
        "missing_leaf",
        "duplicate_leaf",
        "unknown_leaf",
        "renamed_borrowing",
        "sibling_amount",
        "liability_member",
        "third_member",
        "segment_total",
        "current_subtotal",
        "equity_total",
        "year_swap",
        "hidden_amount",
        "local_namespace",
        "unbound_current",
        "duplicate_blank",
        "extra_elimination",
    ],
)
def test_segmented_liability_inventory_requires_complete_source_crossfoots(damage):
    from copy import deepcopy
    from functools import partial

    from bs4 import BeautifulSoup

    from quant_research.processing.companyfacts.cash_presentation import _primary_segmented_column
    from quant_research.processing.companyfacts.liabilities import _primary_liability_rows
    from quant_research.processing.companyfacts.tables import _primary_statement_cells
    from quant_research.processing.inline_xbrl import (
        inline_primary_values,
        primary_contexts_and_units,
    )

    soup = BeautifulSoup(original().raw_bytes, "lxml")
    fact = soup.find("ix:nonfraction", attrs={"name": "pcar:CommercialPaperAndBankLoans"})
    row, table = fact.find_parent("tr"), fact.find_parent("table")
    if damage == "missing_leaf":
        row.decompose()
    elif damage == "duplicate_leaf":
        row.insert_after(deepcopy(row))
    elif damage == "unknown_leaf":
        fact["name"] = "pcar:UnclassifiedFinancialObligation"
    elif damage == "renamed_borrowing":
        row.find("td").string = "Other assets"
    elif damage == "sibling_amount":
        fact.insert_after(" 999 ")
    elif damage == "liability_member":
        fact["contextref"] = "C_af8b5244-ac49-42f0-a1f5-b0a1106b2e6b"
    elif damage == "third_member":
        original_context = soup.find("xbrli:context", attrs={"id": fact["contextref"]})
        context = deepcopy(original_context)
        context["id"] = "third-segment"
        context.find("xbrldi:explicitmember").string = "pcar:ThirdMember"
        original_context.insert_after(context)
        fact["contextref"] = "third-segment"
    elif damage in {"segment_total", "current_subtotal", "equity_total"}:
        concept = {
            "segment_total": "Liabilities",
            "current_subtotal": "LiabilitiesCurrent",
            "equity_total": "StockholdersEquity",
        }[damage]
        table.find("ix:nonfraction", attrs={"name": "us-gaap:" + concept}).string = "1.0"
    elif damage == "year_swap":
        next(
            cell for cell in table.find_all("td") if cell.get_text(strip=True) == "2026"
        ).string = "2025"
    elif damage == "hidden_amount":
        fact["style"] = "display:none"
    elif damage == "local_namespace":
        fact["xmlns:pcar"] = "https://invalid.example/pcar"
    elif damage == "unbound_current":
        dividend = table.find(
            "ix:nonfraction", attrs={"name": "us-gaap:DividendsPayableCurrent"}
        ).find_parent("tr")
        scope = _primary_segmented_column(table, "2026-06-30")
        cells = [
            cell
            for a, b, cell in _primary_statement_cells(dividend)
            if a >= scope[0] and b <= scope[1]
        ]
        cells[-1].append("999")
    elif damage == "duplicate_blank":
        dividend = table.find(
            "ix:nonfraction", attrs={"name": "us-gaap:DividendsPayableCurrent"}
        ).find_parent("tr")
        dividend.insert_after(deepcopy(dividend))
    else:
        row.insert_before(
            BeautifulSoup("<tr><td>Intersegment eliminations</td></tr>", "lxml").find("tr")
        )
    contexts, units = primary_contexts_and_units(soup)
    read = partial(
        inline_primary_values,
        period_end="2026-06-30",
        issuer_cik=ISSUER,
        contexts=contexts,
        units=units,
        require_aggregate_context=True,
    )
    try:
        assert _primary_liability_rows(soup, read, interpretations=[]) is None
    finally:
        soup.decompose()


@pytest.mark.parametrize("damage", ["missing", "total", "member", "source"])
def test_segmented_liability_receipt_is_mandatory_at_current_capital_readback(damage):
    from types import SimpleNamespace

    from bs4 import BeautifulSoup

    from quant_research.services.sec_evidence_resolution import _current_capital_inventory

    raw = original()
    metrics = normalize_companyfacts(facts(), CUTOFF, primary_documents=[raw])
    proof = metrics["primary_liability_statement_interpretation"]
    assert proof["contract"] == "sec-segmented-liability-statement.v1"
    if damage == "missing":
        metrics.pop("primary_liability_statement_interpretation")
    elif damage == "total":
        proof["total_liabilities"] = "1"
    elif damage == "member":
        proof["subtotals"][0]["members"].pop(next(iter(proof["subtotals"][0]["members"])))
    else:
        proof["primary_reconciliation"]["raw_sha256"] = "0" * 64
    document = SimpleNamespace(
        provider_id=raw.provider_id,
        canonical_url=str(raw.canonical_url),
        published_at=raw.published_at,
        sha256=sha256(raw.raw_bytes).hexdigest(),
    )
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        with pytest.raises(ValueError, match="liability subtotal interpretation"):
            _current_capital_inventory(soup, document, metrics, ISSUER, CUTOFF)
    finally:
        soup.decompose()
