from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from quant_research.domain.financials import (
    CapitalClaim,
    CapitalStructure,
    CashFlowBridge,
    CashFlowPeriodSet,
    CashFlowTreatments,
    CashStatus,
    DebtDefinition,
    FinancialMetric,
    FirstYearConvention,
    GAAPStatus,
    LeverageStatus,
    LineItemTreatment,
    MetricStatus,
    MetricUnit,
    NormalizationPeriod,
    PeriodType,
    SBCMethod,
    SBCTreatment,
    ShareCountDefinition,
    ShareSchedule,
    TRAEconomics,
    TreatmentDisposition,
    ValuationMethod,
    ValuationScenario,
    ValuationTarget,
)
from quant_research.processing.reverse_cash_flows import build_reverse_cash_flows


@dataclass(frozen=True)
class ReverseExpectationsContract:
    scenario: ValuationScenario
    owner_cash: Decimal
    unlevered_cash: Decimal
    unlevered_metric: FinancialMetric
    owner_cash_bridge: CashFlowBridge
    unlevered_bridge: CashFlowBridge


def build_reverse_expectations_contract(
    *,
    security_id: UUID,
    as_of: datetime,
    reference_price: Decimal,
    selected_shares: Decimal,
    cash: Decimal,
    debt: Decimal,
    other_senior_claims: Decimal,
    operating_cash_flow: Decimal,
    capital_expenditure: Decimal,
    interest_paid: Decimal,
    assumed_tax_rate: Decimal,
    restructuring_cash: Decimal,
    tra_payments: Decimal,
    restructuring_in_cfo: bool,
    tra_in_cfo: bool,
    forward_dilution_schedule: FinancialMetric | None = None,
    customer_cash_advance_funding: FinancialMetric | None = None,
    nonrecurring_operating_cash_receipts: FinancialMetric | None = None,
    capital_expenditure_source: FinancialMetric | None = None,
    capital_expenditure_source_metrics: tuple[FinancialMetric, ...] = (),
    treasury_income_forecast: FinancialMetric | None = None,
    untagged_interest_label: str | None = None,
    capital_expenditure_reserve: FinancialMetric | None = None,
) -> ReverseExpectationsContract:
    cash_flows = build_reverse_cash_flows(
        security_id=security_id,
        as_of=as_of,
        operating_cash_flow=operating_cash_flow,
        capital_expenditure=capital_expenditure,
        interest_paid=interest_paid,
        assumed_tax_rate=assumed_tax_rate,
        restructuring_cash=restructuring_cash,
        tra_payments=tra_payments,
        restructuring_in_cfo=restructuring_in_cfo,
        tra_in_cfo=tra_in_cfo,
        customer_cash_advance_funding=customer_cash_advance_funding,
        nonrecurring_operating_cash_receipts=nonrecurring_operating_cash_receipts,
        capital_expenditure_source=capital_expenditure_source,
        capital_expenditure_source_metrics=capital_expenditure_source_metrics,
        treasury_income_forecast=treasury_income_forecast,
        untagged_interest_label=untagged_interest_label,
        capital_expenditure_reserve=capital_expenditure_reserve,
    )
    ocf_metric = cash_flows.reported_operating_cash_flow
    restructuring_metric = cash_flows.restructuring_cash
    tra_metric = cash_flows.tra_payments
    owner_cash = cash_flows.owner_cash
    unlevered_cash = cash_flows.unlevered_cash
    unlevered_metric = cash_flows.unlevered_metric
    restructuring_metric_id = restructuring_metric.metric_id
    tra_metric_id = tra_metric.metric_id
    not_applicable = LineItemTreatment(disposition=TreatmentDisposition.NOT_APPLICABLE)
    price_metric = FinancialMetric(
        metric_id=f"{security_id}:reference-price",
        metric_name="reference_price",
        value=reference_price,
        unit=MetricUnit.PER_SHARE,
        currency="USD",
        fiscal_period="spot",
        period_type=PeriodType.INSTANT,
        as_of=as_of,
        status=MetricStatus.REPORTED,
        gaap_status=GAAPStatus.NOT_APPLICABLE,
        capital_claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.NOT_APPLICABLE,
        cash_status=CashStatus.NOT_APPLICABLE,
        sbc_treatment=SBCTreatment.NOT_APPLICABLE,
        treatments=CashFlowTreatments(
            interest=not_applicable,
            taxes=not_applicable,
            capital_expenditure=not_applicable,
            working_capital=not_applicable,
            restructuring=not_applicable,
            litigation=not_applicable,
            tra_payments=not_applicable,
        ),
        confidence=0.99,
    )
    current_shares_metric = FinancialMetric(
        metric_id=f"{security_id}:selected-current-shares",
        metric_name="selected_current_outstanding_shares",
        value=selected_shares,
        unit=MetricUnit.SHARES,
        fiscal_period="current_capital_structure",
        period_type=PeriodType.INSTANT,
        as_of=as_of,
        status=MetricStatus.REPORTED,
        gaap_status=GAAPStatus.GAAP,
        capital_claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.NOT_APPLICABLE,
        cash_status=CashStatus.NON_CASH,
        sbc_treatment=SBCTreatment.DILUTION,
        treatments=CashFlowTreatments(),
        confidence=0.90,
        share_count_definition=ShareCountDefinition.CURRENT_OUTSTANDING,
    )
    if forward_dilution_schedule is not None:
        if (
            forward_dilution_schedule.unit != MetricUnit.SHARES
            or forward_dilution_schedule.share_count_definition
            not in (ShareCountDefinition.PROJECTED_DILUTED, ShareCountDefinition.FULLY_DILUTED)
            or not forward_dilution_schedule.source.document
        ):
            raise ValueError(
                "forward dilution requires a source-documented projected or fully diluted schedule"
            )
        projected_shares_metric = forward_dilution_schedule.model_copy(
            update={
                "value": max(forward_dilution_schedule.value, selected_shares),
                "assumption_label": (
                    "Larger of current outstanding shares and the source-proven forward award "
                    "and issuance schedule"
                ),
            }
        )
    else:
        projected_shares_metric = current_shares_metric.model_copy(
            update={
                "metric_id": f"{security_id}:diagnostic-current-shares",
                "metric_name": "diagnostic_current_shares_not_forward_dilution",
                "status": MetricStatus.ASSUMED,
                "share_count_definition": ShareCountDefinition.PROJECTED_DILUTED,
                "assumption_label": (
                    "Screen diagnostic only; no source-proven forward dilution schedule"
                ),
            }
        )

    def capital_metric(name: str, value: Decimal) -> FinancialMetric:
        return FinancialMetric(
            metric_id=f"{security_id}:{name}",
            metric_name=name,
            value=value,
            unit=MetricUnit.CURRENCY,
            currency="USD",
            fiscal_period="current_capital_structure",
            period_type=PeriodType.INSTANT,
            as_of=as_of,
            status=MetricStatus.REPORTED,
            gaap_status=GAAPStatus.GAAP,
            capital_claim=CapitalClaim.ENTERPRISE,
            leverage=LeverageStatus.NOT_APPLICABLE,
            cash_status=CashStatus.CASH,
            sbc_treatment=SBCTreatment.NOT_APPLICABLE,
            treatments=CashFlowTreatments(),
            confidence=0.95,
        )

    tra_economics = TRAEconomics(
        percentage_paid_to_holders=None,
        percentage_retained_by_company=None,
        actual_cash_payments=(
            tra_metric.model_copy(
                update={"validation_flags": ("cash_flow_statement_location_unverified",)}
            )
            if tra_payments > 0
            else None
        ),
        timing_differences="unresolved_pending_TRA_schedule",
        acceleration_change_of_control_risk="unresolved_pending_TRA_agreement",
        tax_saving_captured_in_management_cash_flow=None,
        cash_flow_statement_location=None,
    )
    terminal_treatments = unlevered_metric.treatments.model_copy(
        update={
            "restructuring": LineItemTreatment(
                disposition=TreatmentDisposition.EXCLUDED,
                recurring=False,
                source_metric_ids=(restructuring_metric_id,),
            ),
            "litigation": LineItemTreatment(
                disposition=TreatmentDisposition.EXCLUDED,
                recurring=False,
                source_metric_ids=(
                    (nonrecurring_operating_cash_receipts.metric_id,)
                    if nonrecurring_operating_cash_receipts is not None
                    else ()
                ),
                note=(
                    "Nonrecurring receipt already excluded from normalized terminal cash; "
                    "reported cash taxes retained without an assumed reversal"
                    if nonrecurring_operating_cash_receipts is not None
                    else None
                ),
            ),
            "tra_payments": LineItemTreatment(
                disposition=TreatmentDisposition.EXCLUDED,
                recurring=False,
                source_metric_ids=(tra_metric_id,),
            ),
        }
    )
    terminal_metric = unlevered_metric.model_copy(
        update={
            "metric_id": f"{security_id}:terminal-unlevered-cash-flow",
            "metric_name": "terminal_normalized_unlevered_cash_flow",
            "fiscal_period": "terminal_year",
            "period_type": PeriodType.TERMINAL,
            "normalization_period": NormalizationPeriod.TERMINAL,
            "treatments": terminal_treatments,
            "source_metric_ids": (unlevered_metric.metric_id,),
        }
    )
    one_time_cash_payments = tuple(
        metric
        for metric in (
            restructuring_metric if restructuring_cash > 0 else None,
            tra_economics.actual_cash_payments,
        )
        if metric is not None
    )

    scenario = ValuationScenario(
        scenario_id=f"reverse-expectations:{security_id}",
        version=1,
        as_of=as_of,
        reference_price=price_metric,
        time_horizon="five-year explicit forecast plus perpetual terminal value",
        method=ValuationMethod.REVERSE_DCF,
        target=ValuationTarget.ENTERPRISE_VALUE,
        selected_cash_flow=unlevered_metric,
        share_schedule=ShareSchedule(
            current_shares=current_shares_metric,
            projected_shares=projected_shares_metric,
        ),
        capital_structure=CapitalStructure(
            gross_debt=capital_metric("gross_debt", debt),
            cash=capital_metric("cash", cash),
            other_senior_claims=capital_metric("other_senior_claims", other_senior_claims),
            debt_definition=DebtDefinition.GROSS_DEBT,
        ),
        sbc_method=SBCMethod.CASH_AND_DILUTION,
        discount_rate=Decimal("0.10"),
        explicit_forecast_years=5,
        terminal_growth=Decimal("0.02"),
        first_year_convention=FirstYearConvention.GROW_THEN_DISCOUNT,
        source_assumption_snapshot={
            **(
                {
                    "economic_capex_metric": capital_expenditure_source.metric_id,
                    "economic_capex_source": json.dumps(
                        {
                            "selected_metric": capital_expenditure_source.model_dump(mode="json"),
                            "source_metrics": [
                                metric.model_dump(mode="json")
                                for metric in capital_expenditure_source_metrics
                            ],
                        },
                        sort_keys=True,
                    ),
                }
                if capital_expenditure_source is not None
                else {}
            ),
            "cash_flow": unlevered_metric.metric_id,
            "capital_structure": "point-in-time market price plus selected filing claims",
            "dilution": projected_shares_metric.assumption_label or "",
            "tax_rate": str(assumed_tax_rate),
            **(
                {"conservative_cash_proxy": unlevered_metric.assumption_label or ""}
                if treasury_income_forecast is not None
                or untagged_interest_label is not None
                or capital_expenditure_reserve is not None
                else {}
            ),
        },
        tra_economics=tra_economics,
        cash_flow_periods=CashFlowPeriodSet(
            current_reported_or_guided_cash=ocf_metric,
            one_time_cash_payments=one_time_cash_payments,
            normalized_steady_state_cash=unlevered_metric,
            expected_future_cost_savings=None,
            cost_savings_already_in_guidance=None,
            terminal_cash=terminal_metric,
        ),
    )
    return ReverseExpectationsContract(
        scenario=scenario,
        owner_cash=owner_cash,
        unlevered_cash=unlevered_cash,
        unlevered_metric=unlevered_metric,
        owner_cash_bridge=cash_flows.owner_cash_bridge,
        unlevered_bridge=cash_flows.unlevered_bridge,
    )
