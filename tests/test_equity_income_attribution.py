"""Actual source parent income, separate from NCI equity movements and cash ownership."""

import gzip
from copy import deepcopy
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.parent_earnings import primary_equity_income_attribution

FIXTURES = Path(__file__).parent / "fixtures/current_capital_reconciliation"
pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


def attribution(label="current", start="2026-01-01", end="2026-06-30", mutate=None):
    soup = BeautifulSoup(gzip.decompress((FIXTURES / f"MA-{label}.html.gz").read_bytes()), "lxml")
    try:
        if mutate:
            mutate(soup)
        return primary_equity_income_attribution(soup, {"start": start, "end": end}, "0001141391")
    finally:
        soup.decompose()


@pytest.mark.parametrize(
    "label,start,end,value,nci_end,movement",
    [
        ("annual", "2025-01-01", "2025-12-31", "14968000000", "9000000", "-21000000"),
        ("current", "2026-01-01", "2026-06-30", "8270000000", "-5000000", "-14000000"),
        ("current", "2025-01-01", "2025-06-30", "6981000000", "21000000", "-9000000"),
    ],
)
def test_original_parent_and_common_income_reconcile_without_reported_nci_zero(
    label, start, end, value, nci_end, movement
):
    proof = attribution(label, start, end)
    assert proof["parent_row"]["value"] == proof["common_row"]["value"] == value
    assert proof["ledger"][-1]["signed_values"]["nci"] == nci_end
    income = next(r for r in proof["ledger"] if r["label"] == "net income")
    assert income["columns"]["nci"]["fact"] is None
    assert income["columns"]["nci"]["display"] in {"", "—"}
    activity = next(
        r for r in proof["ledger"] if r["label"] == "activity related to non-controlling interests"
    )
    assert activity["signed_values"]["nci"] == movement
    assert not any(
        r["concept"] == "NetIncomeLossAttributableToNoncontrollingInterest"
        and r["source_text"] == "net income"
        for r in proof["rows"]
    )


@pytest.mark.parametrize(
    "defect",
    [
        "parent_amount",
        "parent_context",
        "parent_missing",
        "namespace",
        "issuer",
        "scheme",
        "duplicate_context",
        "wrong_period",
        "scenario",
        "nci_income",
        "nci_hidden",
        "shifted_column",
        "movement_label",
        "missing_movement",
        "end_balance",
        "preferred",
        "participating",
        "eps",
        "custom_namespace",
        "unknown_movement",
        "duplicate_income",
        "scale",
        "unit",
        "nil",
        "hidden",
    ],
)
def test_current_source_mutations_refuse_attribution(defect):
    def change(soup):
        tag = soup.find(
            "ix:nonfraction", attrs={"name": "us-gaap:ProfitLoss", "contextref": "c-49"}
        )
        row = tag.find_parent("tr")
        table = tag.find_parent("table")
        ctx = soup.find("xbrli:context", id="c-49")
        if defect == "parent_amount":
            tag.string = "8,271"
        elif defect == "parent_context":
            ctx.find("xbrldi:explicitmember").string = "us-gaap:RetainedEarningsMember"
        elif defect == "parent_missing":
            tag.unwrap()
        elif defect == "namespace":
            ctx.find("xbrldi:explicitmember")["xmlns:us-gaap"] = "http://wrong.invalid/2026"
        elif defect == "issuer":
            ctx.find("xbrli:identifier").string = "9999999999"
        elif defect == "scheme":
            ctx.find("xbrli:identifier")["scheme"] = "wrong"
        elif defect == "duplicate_context":
            ctx.insert_after(deepcopy(ctx))
        elif defect == "wrong_period":
            ctx.find("xbrli:startdate").string = "2026-02-01"
        elif defect == "scenario":
            ctx.append(soup.new_tag("xbrli:scenario"))
        elif defect in {"nci_income", "nci_hidden"}:
            cell = row.find_all("td", recursive=False)[23]
            cell.string = "1"
            if defect == "nci_hidden":
                cell["style"] = "display:none"
        elif defect == "shifted_column":
            row.find_all("td", recursive=False)[23]["colspan"] = "3"
        elif defect in {"movement_label", "missing_movement"}:
            movement = next(
                r
                for r in table.find_all("tr")
                if r.get_text(" ", strip=True).startswith("Activity related")
            )
            if defect == "movement_label":
                movement.find("td").string = "Net income attributable to non-controlling interests"
            else:
                movement.decompose()
        elif defect == "end_balance":
            table.find(
                "ix:nonfraction",
                attrs={
                    "name": (
                        "us-gaap:StockholdersEquityIncludingPortionAttributableTo"
                        "NoncontrollingInterest"
                    ),
                    "contextref": "c-39",
                },
            ).string = "6"
        elif defect in {"preferred", "participating"}:
            new = deepcopy(tag)
            new["name"] = "us-gaap:" + (
                "PreferredStockDividendsAndOtherAdjustments"
                if defect == "preferred"
                else "ParticipatingSecuritiesDistributedAndUndistributedEarningsLossBasic"
            )
            tag.insert_after(new)
        elif defect == "eps":
            eps = next(
                t
                for t in soup.find_all("table")
                if "Numerator" in t.get_text() and "Earnings per Share" in t.get_text()
            )
            eps.find(
                "ix:nonfraction", attrs={"name": "us-gaap:ProfitLoss", "contextref": "c-1"}
            ).string = "8,269"
        elif defect == "custom_namespace":
            table.find(
                "ix:nonfraction",
                attrs={
                    "name": "ma:TreasuryStockValueAcquiredCostMethodTradeDateBasis",
                    "contextref": "c-49",
                },
            )["xmlns:ma"] = "http://wrong.invalid/20260630"
        elif defect == "unknown_movement":
            row.insert_after(
                BeautifulSoup("<tr><td>Unexplained activity</td><td>100</td></tr>", "lxml").tr
            )
        elif defect == "duplicate_income":
            row.insert_after(deepcopy(row))
        elif defect == "scale":
            tag["scale"] = "3"
        elif defect == "unit":
            tag["unitref"] = "shares"
        elif defect == "nil":
            tag["xsi:nil"] = "true"
        elif defect == "hidden":
            tag["style"] = "display:none"

    try:
        result = attribution(mutate=change)
    except ValueError:
        return
    assert result is None


@pytest.mark.parametrize(
    "defect", ["sibling", "third", "context", "scale", "value", "nil", "namespace", "hidden"]
)
def test_annual_nested_duplicate_is_only_one_exact_same_fact(defect):
    def change(soup):
        outer = soup.find(id="f-368")
        inner = soup.find(id="f-369")
        if defect == "sibling":
            outer.insert_after(inner.extract())
        elif defect == "third":
            inner.append(deepcopy(inner))
        elif defect == "context":
            inner["contextref"] = "c-54"
        elif defect == "scale":
            inner["scale"] = "3"
        elif defect == "value":
            inner.string = "6,484"
        elif defect == "nil":
            inner["xsi:nil"] = "true"
        elif defect == "namespace":
            inner["xmlns:us-gaap"] = "http://wrong.invalid/2025"
        elif defect == "hidden":
            inner["style"] = "display:none"

    with pytest.raises(ValueError):
        attribution("annual", "2025-01-01", "2025-12-31", change)
