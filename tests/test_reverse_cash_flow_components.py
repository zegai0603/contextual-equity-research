"""A derived capex component below zero holds the issuer instead of failing the scan."""

from copy import deepcopy

import pytest

from quant_research.processing.reverse_cash_flows import select_cash_flows

PERIOD = {"start": "2025-07-01", "end": "2026-06-30", "unit": "currency", "currency": "USD"}
METRICS = {
    "operating_cash_flow_ltm": PERIOD | {"value": "100000000"},
    "capital_expenditure_ltm": PERIOD
    | {
        "value": "20415000",
        "components": {
            "property_plant_equipment": PERIOD | {"value": "22524000"},
            # ONT's LTM intangibles purchases: annual + current YTD - prior YTD.
            "intangible_assets": PERIOD | {"value": "-2109000"},
        },
    },
}


def test_negative_capex_component_is_an_unavailable_input():
    reasons: list[str] = []
    assert select_cash_flows(METRICS, unavailable_input_reasons=reasons) is None
    assert reasons == ["capex_component_negative"]


@pytest.mark.parametrize("value", ["0", "2109000"])
def test_non_negative_components_still_select(value):
    metrics = deepcopy(METRICS)
    metrics["capital_expenditure_ltm"]["components"]["intangible_assets"]["value"] = value
    flows = select_cash_flows(metrics)
    assert flows is not None and flows.capex == 20415000


def test_a_nested_negative_component_also_holds():
    metrics = deepcopy(METRICS)
    components = metrics["capital_expenditure_ltm"]["components"]
    components["intangible_assets"] = PERIOD | {
        "value": "1000",
        "components": {"software": PERIOD | {"value": "-1"}},
    }
    reasons: list[str] = []
    assert select_cash_flows(metrics, unavailable_input_reasons=reasons) is None
    assert reasons == ["capex_component_negative"]
