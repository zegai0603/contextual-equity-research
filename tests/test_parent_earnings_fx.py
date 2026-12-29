from datetime import timedelta, timezone
from decimal import Decimal

import pytest

from quant_research.domain.financials import ValuationScenario
from quant_research.processing.valuation import parent_earnings_equity_values
from tests.test_parent_earnings_valuation import earnings_scenario


def translated_scenario(currency="EUR", rate="1.1181"):
    payload = earnings_scenario().model_dump(mode="json")
    model = payload["parent_earnings_capitalization"]
    for metric in (
        model["earnings_bridge"]["starting_metric"],
        *model["earnings_bridge"]["source_metrics"],
        model["earnings_bridge"]["output_metric"],
        payload["selected_cash_flow"],
    ):
        metric["currency"] = currency
    as_of = earnings_scenario().as_of
    payload["equity_currency_translation"] = {
        "source_currency": currency,
        "target_currency": "USD",
        "rate": rate,
        "rate_date": as_of.date().isoformat(),
        "observed_at": as_of.isoformat(),
        "source": {"document": "fx-original", "location": "source replay required"},
    }
    return payload


def test_native_equity_is_translated_once_before_usd_claims():
    payload = translated_scenario()
    payload["capital_structure"]["other_senior_claims"] = payload["capital_structure"][
        "gross_debt"
    ] | {"value": "25"}
    scenario = ValuationScenario.model_validate(payload)
    assert parent_earnings_equity_values(scenario) == (
        Decimal("1000") * Decimal("1.1181") - 25,
        Decimal("80") / Decimal(".14") * Decimal("1.1181") - 25,
    )
    assert scenario.selected_cash_flow.currency == "EUR"


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "inverse",
        "double",
        "negative",
        "nan",
        "future",
        "future_rate",
        "stale",
        "capital_eur",
    ],
)
def test_translation_is_a_narrow_current_parent_boundary(damage):
    payload = translated_scenario()
    fx = payload["equity_currency_translation"]
    if damage == "missing":
        payload.pop("equity_currency_translation")
    elif damage == "inverse":
        fx.update(source_currency="USD", target_currency="EUR")
    elif damage == "double":
        payload["selected_cash_flow"]["currency"] = "USD"
    elif damage in {"negative", "nan"}:
        fx["rate"] = "-1" if damage == "negative" else "NaN"
    elif damage == "future":
        fx["observed_at"] = (earnings_scenario().as_of + timedelta(seconds=1)).isoformat()
    elif damage == "future_rate":
        fx["rate_date"] = (earnings_scenario().as_of.date() + timedelta(days=1)).isoformat()
    elif damage == "stale":
        fx["rate_date"] = (earnings_scenario().as_of.date() - timedelta(days=6)).isoformat()
    else:
        payload["capital_structure"]["cash"]["currency"] = "EUR"
    with pytest.raises(ValueError):
        ValuationScenario.model_validate(payload)


def test_fx_calendar_freshness_is_utc_invariant():
    payload = translated_scenario()
    baseline = ValuationScenario.model_validate(payload)
    offset = timezone(timedelta(hours=-12))
    payload["as_of"] = baseline.as_of.astimezone(offset).isoformat()
    payload["equity_currency_translation"]["observed_at"] = baseline.as_of.astimezone(
        offset
    ).isoformat()
    assert parent_earnings_equity_values(
        ValuationScenario.model_validate(payload)
    ) == parent_earnings_equity_values(baseline)


@pytest.mark.parametrize(
    "currency,rate",
    [("GBP", "1.3"), ("CAD", "0.7")],
)
def test_other_supported_native_equity_translates_once(currency, rate):
    scenario = ValuationScenario.model_validate(translated_scenario(currency, rate))
    assert parent_earnings_equity_values(scenario) == (
        Decimal("1000") * Decimal(rate),
        Decimal("80") / Decimal(".14") * Decimal(rate),
    )


@pytest.mark.parametrize("currency", ["GBP", "CAD"])
def test_cross_currency_metric_mismatch_remains_blocked(currency):
    payload = translated_scenario(currency)
    payload["selected_cash_flow"]["currency"] = "EUR"
    with pytest.raises(ValueError):
        ValuationScenario.model_validate(payload)
