"""A disclosed purchase obligation reduces value without inventing share quantities."""

import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.capital import (
    CURRENT_CAPITAL_CONTRACT,
    current_capital_proforma_metrics,
    current_capital_share_proof,
    primary_capital_transactions,
    reconcile_current_capital,
    selected_capital_metric,
)
from quant_research.processing.companyfacts.normalization import normalize_companyfacts
from quant_research.processing.inline_xbrl import primary_proof
from quant_research.services.sec_evidence_resolution import (
    _authenticate_current_capital,
    _current_capital_inventory,
)
from tests.test_capital_balance_sheet_reconciliation import current, documents, packet

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
ISSUER = "0001345016"
CUTOFF = datetime.fromisoformat(packet("YELP")["cutoff"])


@pytest.fixture(scope="module")
def original():
    return normalize_companyfacts(
        packet("YELP")["facts"], CUTOFF, primary_documents=documents("YELP")
    )


def inventory(change=None):
    raw = current("YELP")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        if change:
            change(soup)
        return primary_capital_transactions(
            soup, ISSUER, primary_proof(raw), CUTOFF, date(2026, 6, 30)
        )
    finally:
        soup.decompose()


def test_original_reserves_subsequent_obligation_once_without_share_credit(original):
    ledger = original["current_capital_reconciliation"]
    assert ledger["contract"] == CURRENT_CAPITAL_CONTRACT
    assert ledger["status"] == "supported"
    assert len(ledger["events"]) == 1
    event = ledger["events"][0]
    assert event["type"] == "completed_common_repurchase"
    assert event["period_start"] == "2026-07-01"
    assert event["effective_date"] == "2026-08-07"
    assert event["date_basis"] == "disclosed_interval_end_not_settlement_date"
    assert Decimal(event["purchase_consideration"]) == Decimal("25000000")
    assert Decimal(event["assumed_excise_reserve"]) == Decimal("250000")
    assert event["repurchased_shares"] is None
    assert Decimal(ledger["deltas"]["cash"]) == Decimal("-25250000")
    assert ledger["deltas"]["current_shares"] == "0"
    assert original["cash"]["value"] == "94142000"
    assert original["current_shares"]["value"] == "54263621"
    assert original["current_shares"]["end"] == "2026-07-31"
    assert "proforma_current_shares" not in original
    selected = selected_capital_metric(original, "cash")
    assert Decimal(selected["value"]) == Decimal("68892000")
    assert (selected["status"], selected["gaap_status"]) == ("assumed", "non_gaap")
    assert original["cash"]["metric_id"] in selected["source_metric_ids"]
    assert current_capital_share_proof(ledger)["events"][0]["repurchased_shares"] is None
    assert (
        current_capital_share_proof(ledger)["events"][0]["captured_by_reported_anchor"][
            "current_shares"
        ]
        is None
    )


@pytest.mark.parametrize(
    "defect",
    [
        "currency",
        "issuer",
        "period",
        "future",
        "axis",
        "srt_namespace",
        "member_namespace",
        "fact_namespace",
        "inline_namespace",
        "negative",
        "authorization",
        "employee",
        "tax_missing",
        "tax_fake",
        "tax_contradiction",
        "duplicate_conflict",
        "same_text_forged_duplicate",
        "mda_conflict",
        "mda_malformed",
    ],
)
def test_ambiguous_or_unauthenticated_subsequent_obligation_holds(original, defect):
    def change(soup):
        item = soup.find(attrs={"id": "f-1059"})
        context = soup.find("xbrli:context", attrs={"id": item["contextref"]})
        block = item.find_parent("div")
        if defect == "currency":
            item["unitref"] = "shares"
        elif defect == "issuer":
            context.find("xbrli:identifier").string = "0000000001"
        elif defect in {"period", "future"}:
            context.find("xbrli:enddate" if defect == "future" else "xbrli:startdate").string = (
                "2027-08-07" if defect == "future" else "2026-06-01"
            )
        elif defect == "axis":
            context.find("xbrldi:explicitmember")["dimension"] = "us-gaap:StatementScenarioAxis"
        elif defect in {"srt_namespace", "member_namespace"}:
            context["xmlns:" + ("srt" if defect == "srt_namespace" else "yelp")] = "urn:forged"
        elif defect in {"fact_namespace", "inline_namespace"}:
            item["xmlns:" + ("us-gaap" if defect == "fact_namespace" else "ix")] = "urn:forged"
        elif defect == "negative":
            item["sign"] = "-"
        elif defect in {"authorization", "employee"}:
            text = next(t for t in block.strings if "the Company repurchased shares" in t)
            text.replace_with(
                str(text).replace(
                    "the Company repurchased shares",
                    "the Company authorized repurchases"
                    if defect == "authorization"
                    else "the Company repurchased employee withholding shares",
                )
            )
        elif defect in {"tax_missing", "tax_fake"}:
            for text in list(soup.strings):
                if "All purchase prices exclude" in text:
                    text.replace_with(
                        str(text).replace(
                            "All purchase prices exclude",
                            "All purchase prices include"
                            if defect == "tax_missing"
                            else "Not all purchase prices exclude",
                        )
                    )
        elif defect == "tax_contradiction":
            block.append(" All purchase prices include the 1% excise tax on stock repurchases.")
        elif defect == "duplicate_conflict":
            copied = deepcopy(item)
            copied.string = "26.0"
            item.insert_after(copied)
        elif defect == "same_text_forged_duplicate":
            copied = deepcopy(block)
            copied.find("ix:nonfraction")["xmlns:us-gaap"] = "urn:forged"
            block.insert_after(copied)
        elif defect in {"mda_conflict", "mda_malformed"}:
            for text in list(soup.strings):
                if "Subsequent to June 30, 2026, we repurchased" in text:
                    text.replace_with(
                        str(text).replace(
                            "$25.0 million",
                            "$26.0 million" if defect == "mda_conflict" else "$25..0 million",
                        )
                    )

    ledger = reconcile_current_capital(original, [inventory(change)], ISSUER)
    assert ledger["status"] == "reconciliation_required"
    assert ledger["component_status"]["cash"] == "reconciliation_required"
    assert "proforma_cash" not in current_capital_proforma_metrics(original, ledger, CUTOFF)


@pytest.mark.parametrize("cash_end", ["2026-07-01", "2026-07-31", "2026-08-07", "2026-09-30"])
def test_overlap_or_later_cash_does_not_prove_purchase_obligation_settled(original, cash_end):
    changed = deepcopy(original)
    changed["cash"]["end"] = cash_end
    ledger = reconcile_current_capital(changed, [inventory()], ISSUER)
    assert ledger["component_status"]["cash"] == "reconciliation_required"
    assert len(ledger["events"]) == 1
    assert ledger["deltas"]["cash"] == "0"


def test_duplicate_source_deduplication_preserves_one_reserve(original):
    captured = inventory()
    ledger = reconcile_current_capital(original, [captured, deepcopy(captured)], ISSUER)
    assert len(ledger["events"]) == 1
    assert Decimal(ledger["deltas"]["cash"]) == Decimal("-25250000")
    changed = deepcopy(captured)
    changed["events"][0]["share_policy"] = "fabricated_share_credit"
    assert reconcile_current_capital(original, [captured, changed], ISSUER)["status"] == (
        "reconciliation_required"
    )


@pytest.mark.parametrize("damage", [None, "amount", "tax", "shares", "basis", "status", "contract"])
def test_raw_readback_reproduces_reserve_and_unknown_quantity(original, damage):
    raw = current("YELP")
    proof = primary_proof(raw)
    document = SimpleNamespace(
        provider_id=raw.provider_id,
        canonical_url=str(raw.canonical_url),
        published_at=raw.published_at,
        sha256=proof["raw_sha256"],
    )
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    try:
        reproduced = _current_capital_inventory(soup, document, original, ISSUER, CUTOFF)
    finally:
        soup.decompose()
    changed = json.loads(json.dumps(original))
    event = changed["current_capital_reconciliation"]["events"][0]
    if damage == "amount":
        event["purchase_consideration"] = "0"
    elif damage == "tax":
        event["assumed_excise_reserve"] = "0"
    elif damage == "shares":
        event["repurchased_shares"] = "1000000"
    elif damage == "basis":
        event["date_basis"] = "exact_settlement"
    elif damage == "status":
        changed["proforma_cash"]["status"] = "reported"
    elif damage == "contract":
        changed["current_capital_reconciliation"]["contract"] = "sec-known-transaction-capital.v1"
    if damage:
        with pytest.raises(ValueError, match="current capital"):
            _authenticate_current_capital(changed, [reproduced], ISSUER, CUTOFF)
    else:
        _authenticate_current_capital(changed, [reproduced], ISSUER, CUTOFF)
