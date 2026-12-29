"""Original MA financing costs are a forecast assumption, never an observed SOFR quote."""

from copy import deepcopy
from decimal import Decimal

import pytest
from bs4 import BeautifulSoup

from quant_research.processing.companyfacts.parent_earnings import (
    primary_earnings_financing_forecast,
)
from tests.test_ma_parent_earnings import originals

PERIOD = {"start": "2026-01-01", "end": "2026-06-30"}
ISSUER = "0001141391"


@pytest.fixture
def soup():
    parsed = BeautifulSoup(originals()[1].raw_bytes, "lxml")
    yield parsed
    parsed.decompose()


def test_exact_full_new_financing_cost_and_source_calibrated_rate_sensitivity(soup):
    proof = primary_earnings_financing_forecast(soup, PERIOD, ISSUER)
    assert Decimal(proof["fixed_annual_effective_cost"]) == Decimal("210165500")
    assert Decimal(proof["floating_assumed_rate"]) == Decimal(".05453")
    assert Decimal(proof["floating_annual_cost"]) == Decimal("27265000")
    assert Decimal(proof["commercial_paper_annual_cost"]) == Decimal("27264000")
    assert Decimal(proof["value"]) == Decimal("264694500")
    assert Decimal(proof["variable_plus_200bp_sensitivity"]) == Decimal("24200000")
    assert Decimal("16257000000") - Decimal("587000000") - Decimal(proof["value"]) == Decimal(
        "15405305500"
    )
    assert sum(Decimal(r["current"]) for r in proof["new_notes"]) == Decimal("5000000000")
    assert "not observed SOFR" in proof["assumption_label"]
    assert (
        primary_earnings_financing_forecast(
            soup, {"start": "2025-01-01", "end": "2025-06-30"}, ISSUER
        )
        is None
    )
    assert (
        primary_earnings_financing_forecast(
            soup, {"start": "2025-01-01", "end": "2025-12-31"}, ISSUER
        )
        is None
    )


@pytest.mark.parametrize(
    "damage",
    [
        "principal",
        "principal_period",
        "principal_issuer",
        "principal_scheme",
        "principal_duplicate_context",
        "principal_hidden",
        "principal_namespace",
        "principal_nil",
        "principal_unit",
        "principal_scale",
        "spread_namespace",
        "spread_period",
        "spread_scenario",
        "spread_duplicate_dimension",
        "spread_missing_dimension",
        "spread_custom_namespace",
        "spread_extra_context",
        "spread_hidden",
        "spread_nil",
        "spread_negative",
        "rate_unit",
        "rate_divided_unit",
        "rate_hidden",
        "rate_duplicate",
        "rate_wrong_instrument",
        "effective_below_coupon",
        "fixed_missing_effective",
        "fixed_extra_effective",
        "fixed_hidden",
        "inventory_total",
        "instrument_period",
        "instrument_duplicate",
        "unknown_new_borrowing",
        "swapped_displayed_periods",
        "unbound_extra_debt_row",
        "future_issuance",
        "extra_capitalized_interest",
    ],
)
def test_financing_source_scope_and_all_new_costs_fail_closed(soup, damage):
    principal = soup.find(id="f-843")
    spread = soup.find(id="f-841")
    cp_rate = soup.find(id="f-852")
    table = next(
        t
        for t in soup.find_all("table")
        if "Effective Interest Rate" in t.get_text(" ", strip=True)
        and t.find(
            "ix:nonfraction", attrs={"name": "us-gaap:DebtLongtermAndShorttermCombinedAmount"}
        )
    )
    fixed = next(
        f
        for f in table.find_all(
            "ix:nonfraction",
            attrs={"name": "us-gaap:DebtInstrumentInterestRateEffectivePercentage"},
        )
        if f.get_text() == "5.063"
    )
    context = soup.find(
        "xbrli:context", id=(principal if damage.startswith("principal") else spread)["contextref"]
    )
    if damage == "principal":
        principal.string = "5.001"
    elif damage == "principal_period":
        context.find("xbrli:instant").string = "2026-07-01"
    elif damage == "principal_issuer":
        context.find("xbrli:identifier").string = "0000000001"
    elif damage == "principal_scheme":
        context.find("xbrli:identifier")["scheme"] = "https://wrong.invalid"
    elif damage == "principal_duplicate_context":
        context.insert_after(deepcopy(context))
    elif damage == "principal_hidden":
        principal["style"] = "display:none"
    elif damage == "principal_namespace":
        principal["xmlns:us-gaap"] = "https://wrong.invalid"
    elif damage == "principal_nil":
        principal["xsi:nil"] = "true"
    elif damage == "principal_unit":
        principal["unitref"] = "shares"
    elif damage == "principal_scale":
        principal["scale"] = "6"
    elif damage == "spread_namespace":
        spread["xmlns:us-gaap"] = "https://wrong.invalid"
    elif damage == "spread_period":
        context.find("xbrli:startdate").string = "2026-04-01"
    elif damage == "spread_scenario":
        context.append(BeautifulSoup("<xbrli:scenario/>", "lxml").find("xbrli:scenario"))
    elif damage == "spread_duplicate_dimension":
        context.find("xbrli:segment").append(deepcopy(context.find("xbrldi:explicitmember")))
    elif damage == "spread_missing_dimension":
        context.find("xbrldi:explicitmember").decompose()
    elif damage == "spread_custom_namespace":
        context.find_all("xbrldi:explicitmember")[-1]["xmlns:ma"] = "https://wrong.invalid"
    elif damage == "spread_extra_context":
        context.append(deepcopy(context.find("xbrli:period")))
    elif damage == "spread_hidden":
        spread["style"] = "display:none"
    elif damage == "spread_nil":
        spread["xsi:nil"] = "true"
    elif damage == "spread_negative":
        spread["sign"] = "-"
    elif damage == "rate_unit":
        cp_rate["unitref"] = "usd"
    elif damage == "rate_divided_unit":
        soup.find("xbrli:unit", id="number").append(
            BeautifulSoup("<xbrli:divide/>", "lxml").find("xbrli:divide")
        )
    elif damage == "rate_hidden":
        cp_rate["style"] = "display:none"
    elif damage == "rate_duplicate":
        cp_rate.insert_after(deepcopy(cp_rate))
    elif damage == "rate_wrong_instrument":
        cp_rate["contextref"] = principal["contextref"]
    elif damage == "effective_below_coupon":
        fixed.string = "1.000"
    elif damage == "fixed_missing_effective":
        fixed.decompose()
    elif damage == "fixed_extra_effective":
        fixed.insert_after(deepcopy(fixed))
    elif damage == "fixed_hidden":
        fixed["style"] = "display:none"
    elif damage == "inventory_total":
        total = next(
            f
            for f in table.find_all(
                "ix:nonfraction", attrs={"name": "us-gaap:DebtInstrumentCarryingAmount"}
            )
            if f.get_text() == "24,798"
        )
        total.string = "24,799"
    elif damage == "instrument_period":
        soup.find("xbrli:context", id=fixed["contextref"]).find(
            "xbrli:instant"
        ).string = "2026-07-01"
    elif damage == "instrument_duplicate":
        fixed.find_parent("tr").insert_after(deepcopy(fixed.find_parent("tr")))
    elif damage == "unknown_new_borrowing":
        row = next(
            r
            for r in table.find_all("tr")
            if len(
                r.find_all("ix:nonfraction", attrs={"name": "us-gaap:DebtInstrumentCarryingAmount"})
            )
            == 2
            and r.find(
                "ix:nonfraction", attrs={"name": "us-gaap:DebtInstrumentCarryingAmount"}
            ).get_text()
            == "300"
        )
        row.find(
            "ix:nonfraction", attrs={"name": "us-gaap:DebtInstrumentCarryingAmount"}
        ).string = "301"
    elif damage == "swapped_displayed_periods":
        for text in table.find_all(string=True):
            if str(text) in {"June 30,", "December 31,", "2026", "2025"}:
                text.replace_with(
                    {
                        "June 30,": "December 31,",
                        "December 31,": "June 30,",
                        "2026": "2025",
                        "2025": "2026",
                    }[str(text)]
                )
    elif damage == "unbound_extra_debt_row":
        table.append(
            BeautifulSoup("<tr><th>Additional financing</th><td>500</td><td>0</td></tr>", "lxml").tr
        )
    elif damage == "future_issuance":
        text = next(
            t for t in soup.find_all(string=True) if "In June 2026, the Company issued" in str(t)
        )
        text.replace_with(str(text).replace("In June 2026", "In December 2026"))
    elif damage == "extra_capitalized_interest":
        table.insert_after(
            BeautifulSoup(
                "<div>During the six months ended June 30, 2026, we capitalized $50 million "
                "of interest costs that will be amortized over the next year.</div>",
                "lxml",
            ).div
        )
    with pytest.raises(ValueError):
        primary_earnings_financing_forecast(soup, PERIOD, ISSUER)
