from __future__ import annotations

from decimal import Decimal

import pytest

from quant_research.domain.financials import (
    CapitalClaim,
    LeverageStatus,
    LineItemTreatment,
    MetricStatus,
    MetricUnit,
    NormalizationPeriod,
    SBCMethod,
    SBCTreatment,
    ShareCountDefinition,
    ShareSchedule,
    TargetPriceContract,
    TreatmentDisposition,
    ValuationMethod,
    ValuationScenario,
    ValuationTarget,
)
from tests.financial_contract_support import _metric, _scenario


@pytest.mark.parametrize("field", ["gross_debt", "cash", "other_senior_claims"])
@pytest.mark.parametrize("invalid", [{"value": "-1"}, {"unit": "ratio"}])
def test_capital_bridge_rejects_negative_balances_and_non_currency_units(
    field: str, invalid: dict[str, str]
) -> None:
    scenario = _scenario(
        _metric(
            "unlevered_cash",
            Decimal("100"),
            claim=CapitalClaim.ENTERPRISE,
            leverage=LeverageStatus.UNLEVERED,
            sbc=SBCTreatment.DILUTION,
        )
    )
    payload = scenario.model_dump(mode="json")
    payload["capital_structure"][field].update(invalid)
    with pytest.raises(ValueError, match="non-negative currency"):
        ValuationScenario.model_validate(payload)


@pytest.mark.parametrize("field", ["reference_price", "selected_cash_flow"])
def test_valuation_rejects_dimensionally_incorrect_inputs(field: str) -> None:
    scenario = _scenario(
        _metric(
            "unlevered_cash",
            Decimal("100"),
            claim=CapitalClaim.ENTERPRISE,
            leverage=LeverageStatus.UNLEVERED,
            sbc=SBCTreatment.DILUTION,
        )
    )
    payload = scenario.model_dump(mode="json")
    payload[field]["unit"] = "ratio"
    with pytest.raises(ValueError, match="units"):
        ValuationScenario.model_validate(payload)


@pytest.mark.parametrize(
    "invalid",
    [
        {"capital_claim": "equity_level", "leverage": "levered"},
        {"sbc_treatment": "non_cash_addback"},
        {"unit": "ratio"},
        {"value": "0"},
    ],
)
def test_terminal_cash_preserves_ownership_sbc_and_units(invalid: dict[str, str]) -> None:
    scenario = _scenario(
        _metric(
            "owner_cash",
            Decimal("100"),
            claim=CapitalClaim.ENTERPRISE,
            leverage=LeverageStatus.UNLEVERED,
            sbc=SBCTreatment.ECONOMIC_DEDUCTION,
        ),
        sbc_method=SBCMethod.OWNER_EARNINGS,
    )
    payload = scenario.model_dump(mode="json")
    payload["cash_flow_periods"]["terminal_cash"].update(invalid)
    with pytest.raises(ValueError):
        ValuationScenario.model_validate(payload)


def test_valuation_contract_rejects_mixed_currency_inputs_and_targets() -> None:
    cash_flow = _metric(
        "levered_owner_cash",
        Decimal("100"),
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        sbc=SBCTreatment.DILUTION,
    )
    scenario = _scenario(
        cash_flow,
        method=ValuationMethod.BASE_DOWNSIDE_SCENARIO,
        target=ValuationTarget.EQUITY_VALUE,
    )
    payload = scenario.model_dump(mode="json")
    payload["capital_structure"]["gross_debt"]["currency"] = "JPY"

    with pytest.raises(ValueError, match="scenario currency USD"):
        ValuationScenario.model_validate(payload)

    base = _metric("base_equity_value", Decimal("1400"), claim=CapitalClaim.EQUITY).model_copy(
        update={"currency": "GBP"}
    )
    downside = _metric("downside_equity_value", Decimal("700"), claim=CapitalClaim.EQUITY)
    with pytest.raises(ValueError, match="scenario currency"):
        TargetPriceContract(
            scenario=scenario,
            base_equity_value=base,
            downside_equity_value=downside,
        )


def test_valuation_type_checks_block_mismatches_and_terminal_errors() -> None:
    equity_cash = _metric(
        "owner_earnings",
        Decimal("100"),
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        sbc=SBCTreatment.DILUTION,
    )
    with pytest.raises(ValueError, match="enterprise value requires"):
        _scenario(equity_cash)

    ebitda = _metric(
        "adjusted_ebitda",
        Decimal("100"),
        claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.UNLEVERED,
        sbc=SBCTreatment.DILUTION,
    )
    with pytest.raises(ValueError, match="EBITDA requires an explicit bridge"):
        _scenario(ebitda)

    unlevered = _metric(
        "normalized_unlevered_cash",
        Decimal("100"),
        claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.UNLEVERED,
        sbc=SBCTreatment.DILUTION,
    )
    with pytest.raises(ValueError, match="material unresolved figures"):
        _scenario(unlevered, material_flags=("share_count_conflict",))
    with pytest.raises(ValueError, match="transition-period cash"):
        _scenario(
            unlevered.model_copy(update={"normalization_period": NormalizationPeriod.TRANSITION})
        )
    terminal_treatments = unlevered.treatments.model_copy(
        update={
            "restructuring": LineItemTreatment(
                disposition=TreatmentDisposition.DEDUCTED,
                recurring=False,
            )
        }
    )
    scenario = _scenario(unlevered)
    assert scenario.cash_flow_periods is not None
    bad_periods = scenario.cash_flow_periods.model_copy(
        update={
            "terminal_cash": scenario.cash_flow_periods.terminal_cash.model_copy(
                update={"treatments": terminal_treatments}
            )
        }
    )
    with pytest.raises(ValueError, match="one-time cash costs"):
        ValuationScenario.model_validate(
            scenario.model_dump() | {"cash_flow_periods": bad_periods.model_dump()}
        )
    with pytest.raises(ValueError, match="terminal growth"):
        _scenario(unlevered).model_copy(
            update={"discount_rate": Decimal("0.02"), "terminal_growth": Decimal("0.02")}
        ).model_validate(
            _scenario(unlevered).model_dump()
            | {"discount_rate": Decimal("0.02"), "terminal_growth": Decimal("0.02")}
        )


def test_share_metrics_require_an_explicit_definition() -> None:
    with pytest.raises(ValueError, match="share-count definition"):
        _metric("shares", Decimal("100"), unit=MetricUnit.SHARES)
    with pytest.raises(ValueError, match="spot market capitalization"):
        ShareSchedule(
            current_shares=_metric(
                "weighted_average_shares",
                Decimal("100"),
                unit=MetricUnit.SHARES,
                share_definition=ShareCountDefinition.WEIGHTED_AVERAGE_DILUTED,
            ),
            projected_shares=_metric(
                "projected_shares",
                Decimal("105"),
                unit=MetricUnit.SHARES,
                status=MetricStatus.ASSUMED,
                share_definition=ShareCountDefinition.PROJECTED_DILUTED,
            ),
        )
