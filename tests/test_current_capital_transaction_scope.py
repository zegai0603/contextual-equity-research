"""Actual authorizations and investment receipts do not become issuer settlements."""

import gzip
import json
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.capital import (
    primary_capital_transactions,
    reconcile_current_capital,
)
from quant_research.services.sec_evidence_resolution import _current_capital_inventory

FIXTURES = Path(__file__).parent / "fixtures" / "current_capital_reconciliation"
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


@pytest.fixture(scope="module")
def originals():
    packets = {}
    for ticker in ("TRMB", "WOR"):
        packet = json.loads(gzip.decompress((FIXTURES / f"{ticker}-scope.json.gz").read_bytes()))
        assert sha256(packet["raw_text"].encode()).hexdigest() == packet["document"]["sha256"]
        packets[ticker] = packet
    return packets


def inventory(packet, change=None):
    soup = BeautifulSoup(packet["raw_text"], "lxml")
    ledger = packet["capital_receipt"]
    if change:
        text = " ".join(ledger["unresolved"][0].split())
        paragraph = next(
            p
            for p in soup.find_all(["p", "div"])
            if p.find(["p", "div"]) is None
            and " ".join(p.get_text(" ", strip=True).split()) == text
        )
        change(soup, paragraph)
    try:
        return primary_capital_transactions(
            soup,
            ledger["issuer_cik"],
            ledger["source_inventory"][0],
            datetime.fromisoformat(packet["cutoff"]),
            min(date.fromisoformat(v["end"]) for v in ledger["anchors"].values()),
        )
    finally:
        soup.decompose()


@pytest.mark.parametrize("ticker", ["TRMB", "WOR"])
def test_original_scope_reconciles_without_changing_reported_balances(originals, ticker):
    packet = originals[ticker]
    prior = packet["capital_receipt"]
    result = inventory(packet)
    ledger = reconcile_current_capital(prior["anchors"], [result], prior["issuer_cik"])
    assert ledger["status"] == "supported"
    assert ledger["events"] == []
    assert ledger["unresolved"] == []
    assert ledger["excluded"] == prior["unresolved"]
    assert ledger["deltas"] == {"cash": "0", "current_shares": "0", "debt_total": "0"}
    assert ledger["anchors"] == prior["anchors"]


@pytest.mark.parametrize("ticker", ["TRMB", "WOR"])
def test_approval_original_inventory_reproduces_same_scope(originals, ticker):
    packet = originals[ticker]
    prior = packet["capital_receipt"]
    soup = BeautifulSoup(packet["raw_text"], "lxml")
    document = SimpleNamespace(**packet["document"])
    document.published_at = datetime.fromisoformat(document.published_at)
    try:
        readback = _current_capital_inventory(
            soup,
            document,
            prior["anchors"],
            prior["issuer_cik"],
            datetime.fromisoformat(packet["cutoff"]),
        )
    finally:
        soup.decompose()
    assert readback == inventory(packet)


@pytest.mark.parametrize(
    "assertion",
    [
        " We repurchased shares for $20 million.",
        " Repurchases totaled $20 million.",
        " We paid $20 million for common shares.",
        " We completed buybacks under this program.",
        " A purchase of common shares settled for $20 million.",
        " We used $20 million of cash for purchases.",
    ],
)
def test_authorization_does_not_hide_same_paragraph_completed_activity(originals, assertion):
    result = inventory(originals["TRMB"], lambda _, p: p.append(assertion))
    assert result["unresolved"]


def test_authorization_does_not_hide_completed_cash_fact(originals):
    def change(soup, p):
        fact = soup.new_tag("ix:nonfraction")
        fact["name"] = "us-gaap:PaymentsForRepurchaseOfCommonStock"
        fact.string = "20"
        p.append(fact)

    assert inventory(originals["TRMB"], change)["unresolved"]


def test_authorization_does_not_hide_adjacent_completed_activity(originals):
    def change(soup, p):
        other = soup.new_tag("p")
        other.string = (
            "Subsequent to July 3, 2026, we repurchased shares on the open market "
            "for an aggregate purchase price of $20 million."
        )
        p.insert_after(other)

    assert inventory(originals["TRMB"], change)["unresolved"]


@pytest.mark.parametrize("replacement", ["may approve", "did not approve", "plans to approve"])
def test_authorization_requires_affirmative_board_assertion(originals, replacement):
    def change(_, p):
        p.string = p.get_text(" ", strip=True).replace("approved", replacement)

    assert inventory(originals["TRMB"], change)["unresolved"]


@pytest.mark.parametrize(
    "assertion",
    [
        " On September 1, 2026, we issued common shares for cash.",
        " On September 1, 2026, the Company sold its common stock.",
        " We received offering proceeds of $20 million.",
        " On September 1, 2026, we completed an offering of common shares.",
        " We received common stock in settlement of a transaction.",
        " In addition, we received common shares of Worthington Enterprises.",
        " We have issued common shares for cash.",
    ],
)
def test_investment_receipt_does_not_hide_own_transaction_in_same_paragraph(originals, assertion):
    assert inventory(originals["WOR"], lambda _, p: p.append(assertion))["unresolved"]


@pytest.mark.parametrize(
    "old,new",
    [
        ("included in other assets", "included in equity"),
        ("included in other assets", "not included in other assets"),
        ("which are recorded", "which may be recorded"),
        ("of both Hexagon Composites and Hexagon Purus", "of our company"),
    ],
)
def test_investment_receipt_requires_explicit_foreign_asset_scope(originals, old, new):
    def change(_, p):
        p.string = p.get_text(" ", strip=True).replace(old, new)

    assert inventory(originals["WOR"], change)["unresolved"]


def test_investment_receipt_does_not_hide_issuance_proceeds_fact(originals):
    def change(soup, p):
        fact = soup.new_tag("ix:nonfraction")
        fact["name"] = "us-gaap:ProceedsFromIssuanceOfCommonStock"
        fact.string = "100"
        p.append(fact)

    assert inventory(originals["WOR"], change)["unresolved"]
