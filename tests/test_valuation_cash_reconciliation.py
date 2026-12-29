from __future__ import annotations

import json
from decimal import Decimal

import pytest

from quant_research.domain.financials import (
    CapitalClaim,
    CashFlowAdjustment,
    LeverageStatus,
    MetricStatus,
    SBCTreatment,
    TreatmentDisposition,
)
from quant_research.processing.valuation import (
    reconcile_cash_flow,
)
from tests.financial_contract_support import FIXTURE_PATH, _metric


def test_gtm_fixture_reconciles_all_required_cash_definitions() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text())
    price = Decimal(fixture["price"])
    shares = Decimal(fixture["current_shares"])
    net_debt = Decimal(fixture["net_debt"])
    ufcf = Decimal(fixture["management_ufcf"])
    sbc = Decimal(fixture["stock_based_compensation"])
    interest = Decimal(fixture["cash_interest"])
    exceptional = Decimal(fixture["exceptional_cash_costs"])
    tra = Decimal(fixture["near_term_tra_payment"])
    expected = {key: Decimal(value) for key, value in fixture["expected"].items()}

    calculated_market_cap = price * shares
    calculated_enterprise_value = calculated_market_cap + net_debt
    assert calculated_market_cap == expected["market_cap"]
    assert calculated_enterprise_value == expected["enterprise_value"]

    ufcf_metric = _metric(
        "management_defined_ufcf",
        ufcf,
        claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.UNLEVERED,
        sbc=SBCTreatment.DILUTION,
    )
    sbc_metric = _metric("reported_sbc", sbc, metric_id="fixture:sbc")
    interest_metric = _metric("reported_cash_interest", interest, metric_id="fixture:interest")
    exceptional_metric = _metric(
        "reported_exceptional_cash", exceptional, metric_id="fixture:exceptional"
    )
    tra_metric = _metric("reported_tra_cash", tra, metric_id="fixture:tra")
    after_sbc_metric = _metric(
        "normalized_after_sbc_unlevered_cash",
        expected["after_sbc_unlevered_cash"],
        claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.UNLEVERED,
        status=MetricStatus.DERIVED,
        sbc=SBCTreatment.ECONOMIC_DEDUCTION,
        source_ids=(ufcf_metric.metric_id, "fixture:sbc"),
    )
    after_sbc_bridge = reconcile_cash_flow(
        bridge_id="gtm:ufcf-to-after-sbc-unlevered",
        starting_metric=ufcf_metric,
        source_metrics=(sbc_metric,),
        adjustments=(
            CashFlowAdjustment(
                adjustment_id="deduct-sbc",
                label="SBC economic cost",
                amount=-sbc,
                source_metric_ids=("fixture:sbc",),
                source_value_factors={"fixture:sbc": Decimal("-1")},
                recurring=True,
                disposition=TreatmentDisposition.DEDUCTED,
            ),
        ),
        output_metric=after_sbc_metric,
    )
    assert after_sbc_bridge.output_metric.value == Decimal("311000000")

    debt_repayment_metric = _metric(
        "cash_potentially_available_for_debt_repayment",
        expected["potential_debt_repayment_cash"],
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        status=MetricStatus.DERIVED,
        sbc=SBCTreatment.DILUTION,
        source_ids=(
            ufcf_metric.metric_id,
            "fixture:interest",
            "fixture:exceptional",
            "fixture:tra",
        ),
    )
    debt_bridge = reconcile_cash_flow(
        bridge_id="gtm:ufcf-to-debt-repayment-cash",
        starting_metric=ufcf_metric,
        source_metrics=(interest_metric, exceptional_metric, tra_metric),
        adjustments=(
            CashFlowAdjustment(
                adjustment_id="deduct-interest",
                label="Cash interest",
                amount=-interest,
                source_metric_ids=("fixture:interest",),
                source_value_factors={"fixture:interest": Decimal("-1")},
                recurring=True,
                disposition=TreatmentDisposition.DEDUCTED,
            ),
            CashFlowAdjustment(
                adjustment_id="deduct-exceptional",
                label="Exceptional cash costs",
                amount=-exceptional,
                source_metric_ids=("fixture:exceptional",),
                source_value_factors={"fixture:exceptional": Decimal("-1")},
                recurring=False,
                disposition=TreatmentDisposition.DEDUCTED,
            ),
            CashFlowAdjustment(
                adjustment_id="deduct-tra",
                label="Near-term TRA payment",
                amount=-tra,
                source_metric_ids=("fixture:tra",),
                source_value_factors={"fixture:tra": Decimal("-1")},
                recurring=False,
                disposition=TreatmentDisposition.DEDUCTED,
            ),
        ),
        output_metric=debt_repayment_metric,
    )
    assert debt_bridge.output_metric.value == Decimal("289000000")

    owner_earnings_metric = _metric(
        "shareholder_adjusted_owner_earnings",
        expected["fixed_share_owner_earnings"],
        claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        status=MetricStatus.DERIVED,
        sbc=SBCTreatment.ECONOMIC_DEDUCTION,
        source_ids=(debt_repayment_metric.metric_id, "fixture:sbc"),
    )
    owner_bridge = reconcile_cash_flow(
        bridge_id="gtm:debt-repayment-to-owner-earnings",
        starting_metric=debt_repayment_metric,
        source_metrics=(sbc_metric,),
        adjustments=(
            CashFlowAdjustment(
                adjustment_id="deduct-sbc-owner-cost",
                label="SBC economic cost",
                amount=-sbc,
                source_metric_ids=("fixture:sbc",),
                source_value_factors={"fixture:sbc": Decimal("-1")},
                recurring=True,
                disposition=TreatmentDisposition.DEDUCTED,
            ),
        ),
        output_metric=owner_earnings_metric,
    )
    assert owner_bridge.output_metric.value == Decimal("187000000")
    with pytest.raises(ValueError, match="unresolved source metrics"):
        reconcile_cash_flow(
            bridge_id="gtm:orphan-provenance",
            starting_metric=ufcf_metric,
            source_metrics=(),
            adjustments=(
                CashFlowAdjustment(
                    adjustment_id="orphan-sbc",
                    label="Unresolved SBC",
                    amount=-sbc,
                    source_metric_ids=("fixture:sbc",),
                    source_value_factors={"fixture:sbc": Decimal("-1")},
                    recurring=True,
                    disposition=TreatmentDisposition.DEDUCTED,
                ),
            ),
            output_metric=after_sbc_metric,
        )
    with pytest.raises(ValueError, match="does not reproduce"):
        reconcile_cash_flow(
            bridge_id="gtm:wrong-source-formula",
            starting_metric=ufcf_metric,
            source_metrics=(sbc_metric,),
            adjustments=(
                CashFlowAdjustment(
                    adjustment_id="wrong-sbc",
                    label="Incorrect SBC formula",
                    amount=-sbc,
                    source_metric_ids=("fixture:sbc",),
                    source_value_factors={"fixture:sbc": Decimal("-0.5")},
                    recurring=True,
                    disposition=TreatmentDisposition.DEDUCTED,
                ),
            ),
            output_metric=after_sbc_metric,
        )
