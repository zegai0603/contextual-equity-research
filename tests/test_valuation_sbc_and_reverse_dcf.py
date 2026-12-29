from __future__ import annotations

from decimal import Decimal

import pytest

from quant_research.domain.financials import (
    CapitalClaim,
    LeverageStatus,
    SBCMethod,
    SBCTreatment,
    ValuationTarget,
)
from quant_research.processing.valuation import (
    discounted_cash_flow_value,
    enterprise_value,
    run_reverse_dcf,
)
from tests.financial_contract_support import _metric, _scenario


def test_dcf_does_not_replace_an_explicit_zero_terminal_base() -> None:
    with pytest.raises(ValueError, match="terminal_starting_cash_flow must be positive"):
        discounted_cash_flow_value(
            Decimal("100"),
            Decimal("0"),
            5,
            Decimal("0.10"),
            Decimal("0.02"),
            terminal_starting_cash_flow=Decimal("0"),
        )


@pytest.mark.parametrize("growth", [Decimal("-1"), Decimal("-1.1")])
def test_dcf_rejects_growth_that_reverses_cash_flow_sign(growth: Decimal) -> None:
    with pytest.raises(ValueError, match="growth rates must exceed minus one"):
        discounted_cash_flow_value(
            Decimal("100"),
            growth,
            5,
            Decimal("0.10"),
            Decimal("0.02"),
        )


def test_sbc_methods_are_mutually_exclusive() -> None:
    pre_sbc = _metric(
        "cash_potentially_available_for_debt_repayment",
        Decimal("289"),
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        sbc=SBCTreatment.DILUTION,
    )
    after_sbc = _metric(
        "shareholder_adjusted_owner_earnings",
        Decimal("187"),
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        sbc=SBCTreatment.ECONOMIC_DEDUCTION,
    )
    with pytest.raises(ValueError, match="cannot also deduct SBC"):
        _scenario(
            pre_sbc.model_copy(update={"sbc_treatment": SBCTreatment.ECONOMIC_DEDUCTION}),
            target=ValuationTarget.EQUITY_VALUE,
        )
    owner_cash = after_sbc.model_copy(
        update={"capital_claim": CapitalClaim.EQUITY, "leverage": LeverageStatus.LEVERED}
    )
    with pytest.raises(ValueError, match="cannot add dilution to a fixed-share schedule"):
        _scenario(
            owner_cash,
            target=ValuationTarget.EQUITY_VALUE,
            sbc_method=SBCMethod.OWNER_EARNINGS,
            projected_shares=Decimal("101"),
        )


def test_reverse_dcf_reprices_observed_value_and_has_cash_definition_sensitivity() -> None:
    cash_flow = _metric(
        "normalized_unlevered_cash_flow",
        Decimal("100"),
        claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.UNLEVERED,
        sbc=SBCTreatment.DILUTION,
    )
    alternative = cash_flow.model_copy(
        update={
            "metric_id": "fixture:after-sbc-unlevered",
            "metric_name": "normalized_after_sbc_unlevered_cash",
            "value": Decimal("85"),
            "sbc_treatment": SBCTreatment.ECONOMIC_DEDUCTION,
        }
    )
    scenario = _scenario(cash_flow)
    result = run_reverse_dcf(scenario, alternative_cash_flows=(alternative,))
    assert result.starting_cash_flow_metric_id == cash_flow.metric_id
    assert result.reproduction_error <= result.tolerance
    assert result.reproduced_value == pytest.approx(enterprise_value(scenario), rel=Decimal("1e-6"))
    assert len(result.sensitivity) == 12
    assert result.interpretation == "model_implied_not_market_guaranteed"

    assert scenario.cash_flow_periods is not None
    higher_terminal_periods = scenario.cash_flow_periods.model_copy(
        update={
            "terminal_cash": scenario.cash_flow_periods.terminal_cash.model_copy(
                update={"value": Decimal("120")}
            )
        }
    )
    higher_terminal = scenario.model_copy(update={"cash_flow_periods": higher_terminal_periods})
    higher_terminal_result = run_reverse_dcf(higher_terminal)
    assert higher_terminal_result.reproduction_error <= higher_terminal_result.tolerance
    assert higher_terminal_result.implied_growth != result.implied_growth
