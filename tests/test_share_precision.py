"""Assumed source precision must be conservative at every scalar boundary."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from quant_research.processing.share_basis import (
    SHARE_PRECISION_ASSUMPTION,
    SHARE_PRECISION_CONTRACT,
    reconcile_share_basis,
)
from quant_research.services.fundamentals import _apply_market_cap, listed_share_count
from quant_research.services.universe import MINIMUM_MARKET_CAP
from tests.share_basis_support import share_basis_metrics

NOW = datetime(2026, 10, 13, 22, tzinfo=UTC)


def metric():
    return {
        "value": "581556000",
        "end": "2026-07-27",
        "filed": "2026-07-30",
        "accession": "source",
        "unit": "shares",
        "concept": "ConservativeReportedShareCountUpper",
        "status": "assumed",
        "validation_flags": [SHARE_PRECISION_CONTRACT],
        "assumption_label": SHARE_PRECISION_ASSUMPTION,
        "share_precision": {
            "contract": SHARE_PRECISION_CONTRACT,
            "reported_value": "581555",
            "reported_unit": "thousands",
            "rounding_convention": "not_disclosed",
            "estimate": "581555000",
            "assumed_delta": "1000",
            "lower": "581554000",
            "upper": "581556000",
            "method": "positive_parent_equity_only",
            "assumption": SHARE_PRECISION_ASSUMPTION,
        },
    }


def coverage():
    value = share_basis_metrics(NOW)["share_actions_coverage"]
    value["start"] = "2026-06-01"
    return value


def test_minimum_market_cap_uses_lower_while_valuation_retains_upper():
    price = MINIMUM_MARKET_CAP / Decimal("581555000")
    security = SimpleNamespace(
        eligibility_price=price,
        eligibility_price_as_of=NOW,
        security_type="common_stock",
        liquidity_feed="sip",
    )
    metrics = {
        "current_shares": metric(),
        "share_count_quality": {"status": "ok"},
        "share_actions_coverage": coverage(),
    }
    assert _apply_market_cap(security, metrics, NOW) == Decimal("581556000")
    assert security.market_cap < MINIMUM_MARKET_CAP < price * Decimal("581556000")
    assert "assumed_precision_lower_bound" in security.market_cap_source


@pytest.mark.parametrize(
    "damage", ["missing", "both_missing", "reversed", "widened", "relabel", "estimate", "label"]
)
def test_ambiguous_precision_receipt_disables_both_endpoints(damage):
    fact = metric()
    p = fact["share_precision"]
    if damage == "missing":
        fact.pop("share_precision")
    elif damage == "both_missing":
        fact.pop("share_precision")
        fact.pop("validation_flags")
    elif damage == "reversed":
        p["lower"], p["upper"] = p["upper"], p["lower"]
    elif damage == "widened":
        p["lower"] = "581553000"
    elif damage == "relabel":
        fact["status"] = "reported"
    elif damage == "estimate":
        p["estimate"] = "581554000"
    else:
        fact["assumption_label"] = "Exact source shares"
    assert (
        reconcile_share_basis(fact, coverage(), price_as_of=NOW, as_of=NOW)["status"]
        == "unavailable"
    )


def test_split_and_ads_transform_both_endpoints_exactly_once():
    actions = coverage()
    actions["actions"] = [
        {
            "id": "split",
            "type": "forward_splits",
            "effective_date": "2026-09-01",
            "process_date": "2026-09-01",
            "new_rate": "2",
            "old_rate": "1",
            "source_reference": "official-action",
            "retrieved_at": NOW.isoformat(),
        }
    ]
    basis = reconcile_share_basis(metric(), actions, price_as_of=NOW, as_of=NOW)
    assert basis["status"] == "ok"
    adr = SimpleNamespace(
        security_type="adr", adr_ratio=Decimal(5), adr_ratio_as_of=NOW, adr_ratio_source="source"
    )
    assert listed_share_count(adr, Decimal(basis["shares"])) == Decimal("581556000") * 2 / 5
    assert (
        listed_share_count(adr, Decimal(basis["eligibility_lower_shares"]))
        == Decimal("581554000") * 2 / 5
    )


def test_positive_valuation_boundary_uses_upper_and_refuses_nonpositive_equity():
    from quant_research.processing.valuation import parent_earnings_equity_values, per_share_value
    from tests.test_parent_earnings_valuation import earnings_scenario

    scenario = earnings_scenario()
    selected = scenario.share_schedule.current_shares.model_copy(
        update={
            "value": Decimal("581556000"),
            "validation_flags": (SHARE_PRECISION_CONTRACT,),
        }
    )
    scenario = scenario.model_copy(
        update={
            "share_schedule": scenario.share_schedule.model_copy(
                update={"current_shares": selected}
            )
        }
    )
    equity = parent_earnings_equity_values(scenario)[0]
    price = equity / Decimal("581555000")
    assert per_share_value(equity, selected) < price
    claims = scenario.capital_structure.gross_debt.model_copy(update={"value": equity + 1})
    scenario = scenario.model_copy(
        update={
            "capital_structure": scenario.capital_structure.model_copy(
                update={"other_senior_claims": claims}
            )
        }
    )
    with pytest.raises(ValueError, match="positive common equity"):
        parent_earnings_equity_values(scenario)
