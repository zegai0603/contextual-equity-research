from __future__ import annotations

from decimal import Decimal

import pytest

from quant_research.domain.financials import (
    CapitalClaim,
    DebtDefinition,
    LeverageStatus,
    MetricStatus,
    MetricUnit,
    SBCMethod,
    SBCTreatment,
    ShareCountDefinition,
    TRAEconomics,
    ValuationMethod,
)
from quant_research.processing.narrative import NarrativeContext, lint_financial_narrative
from quant_research.processing.valuation import (
    assumption_difference_report,
    market_cap,
    per_share_value,
    target_equity_value,
)
from tests.financial_contract_support import _metric, _scenario


def test_invariants_labels_tra_and_scenario_diffs_are_auditable() -> None:
    price = _metric(
        "reference_price",
        Decimal("4.15"),
        unit=MetricUnit.PER_SHARE,
        claim=CapitalClaim.EQUITY,
    )
    shares = _metric(
        "selected_shares",
        Decimal("291"),
        unit=MetricUnit.SHARES,
        share_definition=ShareCountDefinition.FULLY_DILUTED,
    )
    assert market_cap(price, shares) == Decimal("1207.65")
    assert target_equity_value(
        Decimal("2322"),
        _scenario(
            _metric(
                "unlevered_cash",
                Decimal("100"),
                claim=CapitalClaim.ENTERPRISE,
                leverage=LeverageStatus.UNLEVERED,
                sbc=SBCTreatment.DILUTION,
            )
        ),
    ) == Decimal("2122")
    assert per_share_value(Decimal("1207.65"), shares) == Decimal("4.15")

    cash_a = _metric(
        "management_ufcf",
        Decimal("413"),
        claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.UNLEVERED,
    )

    with pytest.raises(ValueError, match="explicit assumption_label"):
        _metric("assumed_tra", Decimal("1"), status=MetricStatus.ASSUMED).model_copy(
            update={"assumption_label": None}
        ).model_validate(
            _metric("reported_tra", Decimal("1")).model_dump()
            | {"status": MetricStatus.ASSUMED, "assumption_label": None}
        )
    with pytest.raises(ValueError, match="sum to one"):
        TRAEconomics(
            percentage_paid_to_holders=Decimal("0.85"),
            percentage_retained_by_company=Decimal("0.10"),
            timing_differences="fixture",
            acceleration_change_of_control_risk="fixture",
            tax_saving_captured_in_management_cash_flow=None,
            cash_flow_statement_location=None,
        )
    tra_packet = TRAEconomics(
        gross_tax_benefits=_metric("gross_tax_benefits", Decimal("100")),
        percentage_paid_to_holders=Decimal("0.85"),
        percentage_retained_by_company=Decimal("0.15"),
        current_scheduled_payments=_metric("scheduled_tra", Decimal("12")),
        actual_cash_payments=_metric("actual_tra", Decimal("7")),
        noncurrent_accounting_liability=_metric("tra_liability", Decimal("68")),
        timing_differences="Cash tax benefits and contractual payments settle on different dates.",
        acceleration_change_of_control_risk=(
            "Agreement accelerates specified amounts on a change of control."
        ),
        tax_saving_captured_in_management_cash_flow=True,
        cash_flow_statement_location="Operating activities, supplemental issuer disclosure",
    )
    assert tra_packet.actual_cash_payments is not None
    assert tra_packet.actual_cash_payments.value == Decimal("7")
    assert tra_packet.noncurrent_accounting_liability is not None
    assert tra_packet.noncurrent_accounting_liability.value != tra_packet.actual_cash_payments.value
    incomplete_tra = TRAEconomics(
        actual_cash_payments=_metric("incomplete_tra_cash", Decimal("7")),
        timing_differences="unresolved",
        acceleration_change_of_control_risk="unresolved",
        tax_saving_captured_in_management_cash_flow=None,
        cash_flow_statement_location=None,
    )
    with pytest.raises(ValueError, match="material TRA cash"):
        _scenario(cash_a).model_copy(update={"tra_economics": incomplete_tra}).model_validate(
            _scenario(cash_a).model_dump() | {"tra_economics": incomplete_tra.model_dump()}
        )

    scenario = _scenario(cash_a.model_copy(update={"sbc_treatment": SBCTreatment.DILUTION}))
    changed = scenario.model_copy(
        update={"version": 2, "time_horizon": "six-year explicit forecast plus terminal value"}
    )
    report = assumption_difference_report(scenario, changed)
    assert {change.field for change in report.changes} == {"time_horizon", "version"}
    method_changed = scenario.model_copy(
        update={
            "version": 2,
            "method": ValuationMethod.EXIT_MULTIPLE,
            "exit_multiple": Decimal("7"),
        }
    )
    method_report = assumption_difference_report(scenario, method_changed)
    assert "method" in {change.field for change in method_report.changes}


def test_narrative_lint_rejects_gtm_failure_modes() -> None:
    context = NarrativeContext(
        structured_multiples={"ev_to_ufcf": Decimal("5.62")},
        structured_percentages={"implied_growth": Decimal("-0.105")},
        debt_definition=DebtDefinition.NET_DEBT,
        sbc_method=SBCMethod.OWNER_EARNINGS,
        prior_multiple=Decimal("5.6"),
        applied_multiple=Decimal("7.0"),
        constant_enterprise_value_case=True,
    )
    issues = lint_financial_narrative(
        "GTM is a 5x business. Debt is $1.1bn. Cash available for debt repayment is $187m. "
        "Revenue is growing. There is no rerating and this is a constant multiple case. "
        "The market guarantees a decline of -11% and -21%. Target price is $9.",
        context,
    )
    codes = {issue.code for issue in issues}
    assert {
        "untraceable_multiple",
        "gross_net_debt_label_mismatch",
        "after_sbc_not_literal_cash",
        "unspecified_growth_period",
        "hidden_rerating",
        "constant_ev_is_not_constant_multiple",
        "market_guarantee_claim",
        "untraceable_percentage",
        "unsupported_target_price",
        "untraceable_currency_value",
    }.issubset(codes)
    assert not lint_financial_narrative(
        "GTM trades at 5x, explicitly rounded from the calculated 5.62x.",
        NarrativeContext(structured_multiples={"ev_to_ufcf": Decimal("5.62")}),
    )
    invented = lint_financial_narrative(
        "Our 12-month target price is $999 under the base case.",
        NarrativeContext(
            target_price_method="base_downside_scenario",
            target_price_horizon="12 months",
            target_price_assumptions=("source-linked base case",),
            structured_currency_values={"base_target_price": Decimal("10")},
        ),
    )
    assert {issue.code for issue in invented} == {
        "untraceable_currency_value",
        "untraceable_target_price",
    }
    for unsupported in (
        "Our 12-month target price is USD 999 under the base case.",
        "Our 12-month target price is 999 under the base case.",
        "Our 12-month price target is 999 under the base case.",
        "Our fair value target is 999 under the base case.",
    ):
        assert "untraceable_target_price" in {
            issue.code
            for issue in lint_financial_narrative(
                unsupported,
                NarrativeContext(
                    target_price_method="base_downside_scenario",
                    target_price_horizon="12 months",
                    target_price_assumptions=("source-linked base case",),
                    structured_currency_values={"base_target_price": Decimal("10")},
                ),
            )
        }
    reverse_issues = lint_financial_narrative(
        "The model-implied decline is -11%.",
        NarrativeContext(
            structured_percentages={"implied_growth": Decimal("-0.11")},
            valuation_method=ValuationMethod.REVERSE_DCF,
            selected_cash_flow_label="normalized_unlevered_cash_flow",
        ),
    )
    assert {issue.code for issue in reverse_issues} == {"missing_reverse_dcf_cash_definition"}
