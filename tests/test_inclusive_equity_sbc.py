"""Actual consolidated issuer equity compensation is a disclosed conservative proxy."""

from copy import deepcopy
from datetime import datetime
from decimal import Decimal

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.financial_metric_payload import INCLUSIVE_EQUITY_SBC_CONCEPT
from quant_research.services.coverage_authentication import economic_sbc_is_authenticated
from quant_research.services.pipeline_documents import record_normalization_proof
from tests.test_capital_balance_sheet_reconciliation import documents, packet
from tests.test_current_economic_components import _scope


def _packet():
    source = packet("YELP")
    return (
        deepcopy(source["facts"]),
        list(documents("YELP")),
        datetime.fromisoformat(source["cutoff"]),
    )


def _source_scope(facts, raws, cutoff):
    scope = _scope(facts, raws, cutoff)
    for document in scope[2].values():
        record_normalization_proof(document, document.sha256)
    return scope


def test_authentic_equity_sbc_is_assumed_deducted_once_with_unexplained_difference():
    scope = _source_scope(*_packet())
    metrics = scope[1].metrics
    cost = metrics["stock_based_compensation_economic_ltm"]
    assert cost["value"] == "127712000"
    assert cost["status"] == "assumed" and cost["gaap_status"] == "non_gaap"
    assert "no exact reconciliation" in cost["assumption_label"]
    assert metrics["stock_based_compensation_ltm"]["value"] == "118005000"
    assert metrics["stock_based_compensation_capitalized_ltm"]["value"] == "9600000"
    assert cost["coverage"]["unexplained_presentation_difference"] == "107000"
    rows = cost["coverage"]["periods"]
    assert {name: value["rows"]["inclusive"]["value"] for name, value in rows.items()} == {
        "annual": "144880000",
        "current_ytd": "60909000",
        "prior_ytd": "78077000",
    }
    assert Decimal(cost["value"]) == Decimal("144880000") + Decimal("60909000") - Decimal(
        "78077000"
    )
    assert economic_sbc_is_authenticated(*scope)


@pytest.mark.parametrize("damage", ["dimensional_only", "caption", "sign", "period"])
def test_inclusive_proxy_requires_same_period_consolidated_visible_positive_cost(damage):
    facts, raws, cutoff = _packet()
    raw = next(raw for raw in raws if raw.provider_metadata["form"] == "10-Q")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    items = soup.find_all(
        "ix:nonfraction", attrs={"name": f"us-gaap:{INCLUSIVE_EQUITY_SBC_CONCEPT}"}
    )
    selected = []
    for item in items:
        context = soup.find("xbrli:context", attrs={"id": item["contextref"]})
        if (
            context.find("xbrldi:explicitmember") is None
            and context.find("xbrli:startdate").get_text() == "2026-01-01"
        ):
            selected.append(item)
    assert len(selected) == 1
    item = selected[0]
    if damage == "dimensional_only":
        item.decompose()
    elif damage == "caption":
        row = item.find_parent("tr")
        label = row.find_all("td", recursive=False)[0]
        label.clear()
        label.append("Stock-based compensation excluding capitalized compensation")
    elif damage == "sign":
        item["sign"] = "-"
    else:
        context = soup.find("xbrli:context", attrs={"id": item["contextref"]})
        context.find("xbrli:startdate").string = "2026-04-01"
    replacement = raw.model_copy(update={"raw_bytes": str(soup).encode()})
    scope = _source_scope(facts, [replacement if value is raw else value for value in raws], cutoff)
    assert not economic_sbc_is_authenticated(*scope)


@pytest.mark.parametrize(
    "damage", ["amount", "period_amount", "reported", "row", "difference", "source_hash"]
)
def test_inclusive_proxy_readback_reproduces_amount_status_period_and_original_source(damage):
    scope = _source_scope(*_packet())
    metrics = scope[1].metrics
    cost = metrics["stock_based_compensation_economic_ltm"]
    if damage == "amount":
        cost["value"] = "118005000"
    elif damage == "period_amount":
        cost["coverage"]["periods"]["current_ytd"]["rows"]["inclusive"]["value"] = "60909001"
    elif damage == "reported":
        cost["status"] = "reported"
    elif damage == "row":
        cost["coverage"]["periods"]["current_ytd"]["rows"]["inclusive"]["source_line"] = (
            "Invented row | 60909"
        )
    elif damage == "difference":
        cost["coverage"]["unexplained_presentation_difference"] = "0"
    else:
        next(iter(scope[2].values())).sha256 = "0" * 64
    assert not economic_sbc_is_authenticated(*scope)
