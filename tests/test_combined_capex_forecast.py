"""Complete original combined spending supports a disclosed forecast, not a gross bound."""

from decimal import Decimal

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.reverse_cash_flows import select_cash_flows
from quant_research.services.coverage_authentication import (
    complete_economic_capex,
    resolved_capex_coverage,
)
from quant_research.services.research_errors import ResearchReadinessError
from tests.test_capital_balance_sheet_reconciliation import changed_document
from tests.test_current_economic_components import _source_store
from tests.test_inclusive_equity_sbc import _packet, _source_scope

pytestmark = pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")


def _resolve(scope, store=None):
    security, fundamental, docs, cutoff = scope
    return resolved_capex_coverage(
        security,
        fundamental,
        select_cash_flows(fundamental.metrics),
        {},
        docs,
        cutoff,
        object_store=store or _source_store(docs),
        review_cash=True,
    )


def test_actual_inventory_forecast_preserves_reported_cash_and_unknown_netting():
    scope = _source_scope(*_packet())
    result = _resolve(scope)
    assert result["status"] == "ppe_only" and not complete_economic_capex(result)
    assert scope[1].metrics["capital_expenditure_ltm"]["value"] == "52207000"
    normalization = result["cash_normalization"]
    assert normalization["status"] == "forecast_assumption_available"
    forecast = normalization["combined_capex_forecast"]
    assert forecast["contract"] == "combined-productive-capex-forecast.v1"
    assert forecast["status"] == "assumed"
    assert forecast["productive_capex"] == "52207000"
    assert forecast["other_investment_purchases"] == "650000"
    assert forecast["residual_reserve"] == "122000"
    assert forecast["reserve_amount"] == "772000"
    assert "not a bound" in forecast["assumption_label"]
    assert set(forecast["document_ids"]) == set(scope[2])
    assert _resolve(scope) == result
    for name, amounts in {
        "annual": ("48353000", "700000", "114000"),
        "current_ytd": ("27409000", "650000", "75000"),
        "prior_ytd": ("23555000", "700000", "67000"),
    }.items():
        period = forecast["periods"][name]
        assert tuple(period["amounts"].values()) == amounts
        section = period["statement"]
        assert len(section["investing_rows"]) == 7
        assert sum(Decimal(row["cash_value"]) for row in section["investing_rows"]) == Decimal(
            section["cash_subtotal"]["cash_value"]
        )
        assert section["productive_scope_evidence"]
        assert any(
            row["classification"] == "unspecified_net_investing_receipt"
            for row in section["investing_rows"]
        )


@pytest.mark.parametrize(
    "damage",
    [
        "combined_caption",
        "unknown_caption",
        "omitted_purchase",
        "additional_productive_line",
        "subtotal",
        "dimensional",
        "namespace",
        "net_outflow",
        "contrary_note",
        "scope",
    ],
)
def test_forecast_requires_complete_source_scope_and_inventory(damage):
    facts, raws, cutoff = _packet()
    raw = next(raw for raw in raws if raw.provider_metadata["form"] == "10-Q")
    soup = BeautifulSoup(raw.raw_bytes, "lxml")
    other = soup.find(
        "ix:nonfraction",
        attrs={
            "name": "us-gaap:PaymentsForProceedsFromOtherInvestingActivities",
            "contextref": "c-1",
        },
    )
    productive = soup.find(
        "ix:nonfraction",
        attrs={
            "name": "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
            "contextref": "c-1",
        },
    )
    if damage in {"combined_caption", "unknown_caption"}:
        row = productive if damage == "combined_caption" else other
        label = row.find_parent("tr").find_all("td", recursive=False)[0]
        label.clear()
        label.append(
            "Purchases of property and equipment"
            if damage == "combined_caption"
            else "Unidentified productive spending"
        )
    elif damage == "omitted_purchase":
        soup.find(
            "ix:nonfraction",
            attrs={"name": "us-gaap:PaymentsToAcquireOtherInvestments", "contextref": "c-1"},
        ).find_parent("tr").decompose()
    elif damage == "additional_productive_line":
        productive.find_parent("tr").insert_after(
            BeautifulSoup(str(productive.find_parent("tr")), "lxml").find("tr")
        )
    elif damage == "subtotal":
        item = soup.find(
            "ix:nonfraction",
            attrs={
                "name": "us-gaap:NetCashProvidedByUsedInInvestingActivities",
                "contextref": "c-1",
            },
        )
        item.string = "183,267"
    elif damage == "dimensional":
        other["contextref"] = "missing-aggregate-context"
    elif damage == "namespace":
        other["name"] = "yelp:PaymentsForProceedsFromOtherInvestingActivities"
    elif damage == "net_outflow":
        del other["sign"]
        other.insert_before("(")
        other.insert_after(")")
    elif damage == "contrary_note":
        note = soup.new_tag("div")
        note.string = "Other investing activities include capitalized software purchases."
        soup.body.append(note)
    else:
        for node in soup.find_all(string=True):
            if "Free cash flow is a non-GAAP financial measure" in str(node):
                node.replace_with(str(node).replace("Free cash flow", "Unspecified cash flow"))
    changed = changed_document(raw, soup)
    scope = _source_scope(facts, [changed if value is raw else value for value in raws], cutoff)
    try:
        result = _resolve(scope)
    except (ValueError, ResearchReadinessError):
        return
    assert "combined_capex_forecast" not in result.get("cash_normalization", {})
    assert not complete_economic_capex(result)


def test_forecast_rechecks_immutable_original_not_only_normalized_receipt():
    scope = _source_scope(*_packet())
    store = _source_store(scope[2])
    key = next(iter(store.objects))
    store.objects[key] += b" altered"
    with pytest.raises(ValueError, match="checksum_mismatch|original capex object differs"):
        _resolve(scope, store)
