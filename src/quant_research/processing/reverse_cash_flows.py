from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from quant_research.domain.financials import (
    CapitalClaim,
    CashFlowAdjustment,
    CashFlowBridge,
    CashFlowTreatments,
    CashStatus,
    FinancialMetric,
    GAAPStatus,
    LeverageStatus,
    LineItemTreatment,
    MetricStatus,
    MetricUnit,
    NormalizationPeriod,
    PeriodType,
    SBCTreatment,
    SourceReference,
    TreatmentDisposition,
)
from quant_research.processing.valuation import ReverseDCFOutOfBoundsError, reconcile_cash_flow

ASSUMED_TREASURY_CASH_LABEL = (
    "Normalized cash flow after deducting the assumed recurring treasury-income forecast; "
    "paid interest is retained with no after-tax add-back."
)
ASSUMED_CAPEX_RESERVE_CASH_LABEL = (
    "Normalized cash flow after deducting an assumed capex reserve beside PP&E-only capex."
)


@dataclass(frozen=True)
class ReverseCashFlows:
    reported_operating_cash_flow: FinancialMetric
    restructuring_cash: FinancialMetric
    tra_payments: FinancialMetric
    owner_cash: Decimal
    unlevered_cash: Decimal
    unlevered_metric: FinancialMetric
    owner_cash_bridge: CashFlowBridge
    unlevered_bridge: CashFlowBridge


def nonrecurring_operating_receipt_metric(
    metrics: dict[str, Any], as_of: datetime
) -> FinancialMetric | None:
    coverage = metrics.get("nonrecurring_operating_cash_receipts_coverage")
    if isinstance(coverage, dict) and coverage.get("status") == "partial":
        raise ValueError("nonrecurring operating receipts require complete source reconciliation")
    payload = metrics.get("nonrecurring_operating_cash_receipts_ltm")
    if payload is None:
        return None
    operating = metrics.get("operating_cash_flow_ltm") or metrics.get("operating_cash_flow") or {}
    if (
        not isinstance(payload, dict)
        or payload.get("unit") not in {"USD", "currency"}
        or payload.get("currency", "USD") != "USD"
        or not payload.get("accession")
        or not isinstance(payload.get("primary_reconciliation"), dict)
        or not payload["primary_reconciliation"]
        or payload.get("tax_treatment") != "reported_cash_taxes_retained_no_assumed_reversal"
        or not all(
            payload.get(key) and payload.get(key) == operating.get(key) for key in ("start", "end")
        )
    ):
        raise ValueError(
            "nonrecurring operating receipts require source-linked same-period USD proof"
        )
    try:
        value = Decimal(str(payload["value"]))
        period_end = date.fromisoformat(str(payload["end"]))
        filed = date.fromisoformat(str(payload["filed"]))
    except (KeyError, ValueError, InvalidOperation) as error:
        raise ValueError(
            "nonrecurring operating receipt value or source clock is invalid"
        ) from error
    if not value.is_finite() or value < 0 or period_end > as_of.date() or filed > as_of.date():
        raise ValueError("nonrecurring operating receipt value or source clock is invalid")
    return FinancialMetric(
        metric_id=str(
            payload.get("metric_id")
            or f"sec:{payload['accession']}:nonrecurring-operating-cash-receipts"
        ),
        metric_name="nonrecurring_operating_cash_receipts_ltm",
        value=value,
        unit=MetricUnit.CURRENCY,
        currency="USD",
        fiscal_period=f"{payload['start']}/{payload['end']}",
        period_type=PeriodType.LTM,
        as_of=as_of,
        status=MetricStatus.REPORTED,
        source=SourceReference(
            document=str(payload["accession"]), location=json.dumps(payload, sort_keys=True)
        ),
        gaap_status=GAAPStatus.GAAP,
        capital_claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        cash_status=CashStatus.CASH,
        sbc_treatment=SBCTreatment.NOT_APPLICABLE,
        confidence=0.95,
    )


def build_reverse_cash_flows(
    *,
    security_id: UUID,
    as_of: datetime,
    operating_cash_flow: Decimal,
    capital_expenditure: Decimal,
    interest_paid: Decimal,
    assumed_tax_rate: Decimal,
    restructuring_cash: Decimal,
    tra_payments: Decimal,
    restructuring_in_cfo: bool,
    tra_in_cfo: bool,
    customer_cash_advance_funding: FinancialMetric | None = None,
    nonrecurring_operating_cash_receipts: FinancialMetric | None = None,
    capital_expenditure_source: FinancialMetric | None = None,
    capital_expenditure_source_metrics: tuple[FinancialMetric, ...] = (),
    treasury_income_forecast: FinancialMetric | None = None,
    untagged_interest_label: str | None = None,
    capital_expenditure_reserve: FinancialMetric | None = None,
) -> ReverseCashFlows:
    if untagged_interest_label is not None and (interest_paid != 0 or not untagged_interest_label):
        raise ValueError(
            "untagged cash interest retention requires a label and no reported interest"
        )
    if treasury_income_forecast is not None and (
        treasury_income_forecast.unit != MetricUnit.CURRENCY
        or treasury_income_forecast.currency != "USD"
        or treasury_income_forecast.status != MetricStatus.ASSUMED
        or treasury_income_forecast.period_type != PeriodType.FORECAST
        or not treasury_income_forecast.source.document
        or not treasury_income_forecast.value.is_finite()
        or treasury_income_forecast.value <= 0
    ):
        raise ValueError("treasury forecast requires a positive source-linked USD assumption")
    if capital_expenditure_reserve is not None and (
        capital_expenditure_reserve.unit != MetricUnit.CURRENCY
        or capital_expenditure_reserve.currency != "USD"
        or capital_expenditure_reserve.status != MetricStatus.ASSUMED
        or capital_expenditure_reserve.period_type != PeriodType.FORECAST
        or not capital_expenditure_reserve.source.document
        or not capital_expenditure_reserve.assumption_label
        or not capital_expenditure_reserve.value.is_finite()
        or capital_expenditure_reserve.value <= 0
    ):
        raise ValueError("capex reserve requires a positive source-linked USD assumption")
    if capital_expenditure_source is None and capital_expenditure_source_metrics:
        raise ValueError("capex dependencies require their selected source metric")
    if capital_expenditure_source is not None:
        for metric in (capital_expenditure_source, *capital_expenditure_source_metrics):
            source_as_of = metric.as_of
            future = (
                source_as_of.tzinfo is None or as_of.tzinfo is None or source_as_of > as_of
                if isinstance(source_as_of, datetime)
                else source_as_of > as_of.date()
            )
            if (
                future
                or metric.unit != MetricUnit.CURRENCY
                or metric.currency != "USD"
                or metric.cash_status != CashStatus.CASH
                or not metric.source.document
                or not metric.value.is_finite()
                or metric.value < 0
            ):
                raise ValueError("capex requires available source-linked USD cash dependencies")
        if capital_expenditure_source.value != abs(capital_expenditure):
            raise ValueError("capex amount and selected source metric must reconcile")
    captured = LineItemTreatment(disposition=TreatmentDisposition.CAPTURED_IN_SOURCE)
    ocf_metric = FinancialMetric(
        metric_id=f"{security_id}:reported-operating-cash-flow",
        metric_name="reported_operating_cash_flow",
        value=operating_cash_flow,
        unit=MetricUnit.CURRENCY,
        currency="USD",
        fiscal_period="selected_reported_period",
        period_type=PeriodType.LTM,
        as_of=as_of,
        status=MetricStatus.REPORTED,
        source=SourceReference(location="selected SEC Companyfacts operating cash flow"),
        gaap_status=GAAPStatus.GAAP,
        capital_claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        cash_status=CashStatus.CASH,
        sbc_treatment=SBCTreatment.NON_CASH_ADDBACK,
        treatments=CashFlowTreatments(
            interest=captured,
            taxes=captured,
            capital_expenditure=LineItemTreatment(disposition=TreatmentDisposition.EXCLUDED),
            working_capital=captured,
            restructuring=captured,
            litigation=LineItemTreatment(disposition=TreatmentDisposition.UNKNOWN),
            tra_payments=captured,
        ),
        confidence=0.95,
    )
    capex_metric_id = f"{security_id}:reported-economic-capex"
    restructuring_metric_id = f"{security_id}:reported-restructuring-cash"
    tra_metric_id = f"{security_id}:reported-tra-payment"

    def reported_cash_metric(metric_id: str, name: str, value: Decimal) -> FinancialMetric:
        return FinancialMetric(
            metric_id=metric_id,
            metric_name=name,
            value=abs(value),
            unit=MetricUnit.CURRENCY,
            currency="USD",
            fiscal_period="selected_reported_period",
            period_type=PeriodType.LTM,
            as_of=as_of,
            status=MetricStatus.REPORTED,
            source=SourceReference(location=f"selected SEC Companyfacts {name}"),
            gaap_status=GAAPStatus.GAAP,
            capital_claim=CapitalClaim.EQUITY,
            leverage=LeverageStatus.LEVERED,
            cash_status=CashStatus.CASH,
            sbc_treatment=SBCTreatment.NOT_APPLICABLE,
            treatments=CashFlowTreatments(),
            normalization_period=NormalizationPeriod.TRANSITION,
            confidence=0.80,
        )

    capex_metric = capital_expenditure_source or reported_cash_metric(
        capex_metric_id, "reported_economic_capex", capital_expenditure
    )
    capex_metric_id = capex_metric.metric_id
    capex_dependency_ids = {metric.metric_id for metric in capital_expenditure_source_metrics}
    restructuring_metric = reported_cash_metric(
        restructuring_metric_id, "reported_restructuring_cash_payment", restructuring_cash
    )
    tra_metric = reported_cash_metric(tra_metric_id, "reported_tra_cash_payment", tra_payments)
    owner_adjustments = [
        CashFlowAdjustment(
            adjustment_id="deduct-economic-capex",
            label="Economic capital expenditure",
            amount=-abs(capital_expenditure),
            source_metric_ids=(capex_metric_id,),
            source_value_factors={capex_metric_id: Decimal("-1")},
            recurring=True,
            disposition=TreatmentDisposition.DEDUCTED,
        )
    ]
    if nonrecurring_operating_cash_receipts is not None:
        receipt = nonrecurring_operating_cash_receipts
        if (
            receipt.unit != MetricUnit.CURRENCY
            or receipt.currency != "USD"
            or not receipt.source.document
            or not receipt.value.is_finite()
            or receipt.value < 0
        ):
            raise ValueError(
                "nonrecurring operating receipts require a source-linked USD cash metric"
            )
        owner_adjustments.append(
            CashFlowAdjustment(
                adjustment_id="deduct-nonrecurring-operating-cash-receipts",
                label="Exclude nonrecurring operating cash receipts; retain reported cash taxes",
                amount=-receipt.value,
                source_metric_ids=(receipt.metric_id,),
                source_value_factors={receipt.metric_id: Decimal("-1")},
                recurring=False,
                disposition=TreatmentDisposition.DEDUCTED,
                note="No assumed reversal of cash taxes attributable to the receipt",
            )
        )
    if customer_cash_advance_funding is not None:
        if (
            customer_cash_advance_funding.unit != MetricUnit.CURRENCY
            or customer_cash_advance_funding.currency != "USD"
            or not customer_cash_advance_funding.source.document
        ):
            raise ValueError("customer advance funding requires a source-linked USD cash metric")
        funding_id = customer_cash_advance_funding.metric_id
        owner_adjustments.append(
            CashFlowAdjustment(
                adjustment_id="deduct-customer-cash-advance-funding",
                label="Recurring net customer advance funding classified in investing cash flow",
                amount=-customer_cash_advance_funding.value,
                source_metric_ids=(funding_id,),
                source_value_factors={funding_id: Decimal("-1")},
                recurring=True,
                disposition=TreatmentDisposition.DEDUCTED,
            )
        )
    if treasury_income_forecast is not None:
        treasury_id = treasury_income_forecast.metric_id
        owner_adjustments.append(
            CashFlowAdjustment(
                adjustment_id="deduct-assumed-treasury-income",
                label="Assumed nonoperating-income forecast deduction",
                amount=-treasury_income_forecast.value,
                source_metric_ids=(treasury_id,),
                source_value_factors={treasury_id: Decimal("-1")},
                recurring=True,
                disposition=TreatmentDisposition.DEDUCTED,
            )
        )
    if capital_expenditure_reserve is not None:
        reserve_id = capital_expenditure_reserve.metric_id
        owner_adjustments.append(
            CashFlowAdjustment(
                adjustment_id="deduct-assumed-combined-capex-reserve",
                label="Assumed capex reserve beside PP&E-only capex",
                amount=-capital_expenditure_reserve.value,
                source_metric_ids=(reserve_id,),
                source_value_factors={reserve_id: Decimal("-1")},
                recurring=True,
                disposition=TreatmentDisposition.DEDUCTED,
            )
        )
    if restructuring_in_cfo and restructuring_cash:
        owner_adjustments.append(
            CashFlowAdjustment(
                adjustment_id="add-back-nonrecurring-restructuring-cash",
                label="Non-recurring restructuring cash captured in reported CFO",
                amount=abs(restructuring_cash),
                source_metric_ids=(restructuring_metric_id,),
                source_value_factors={restructuring_metric_id: Decimal("1")},
                recurring=False,
                disposition=TreatmentDisposition.ADDED_BACK,
            )
        )
    if tra_in_cfo and tra_payments:
        owner_adjustments.append(
            CashFlowAdjustment(
                adjustment_id="add-back-nonrecurring-tra-payment",
                label="Non-recurring TRA payment captured in reported CFO",
                amount=abs(tra_payments),
                source_metric_ids=(tra_metric_id,),
                source_value_factors={tra_metric_id: Decimal("1")},
                recurring=False,
                disposition=TreatmentDisposition.ADDED_BACK,
            )
        )
    owner_cash = operating_cash_flow + sum(
        (adjustment.amount for adjustment in owner_adjustments), Decimal("0")
    )
    # An assumed treasury deduction or an untagged cash interest retains paid interest in
    # reported OCF; no after-tax add-back is credited.
    retained_interest = treasury_income_forecast is not None or untagged_interest_label is not None
    after_tax_interest = (
        Decimal("0")
        if retained_interest
        else abs(interest_paid) * (Decimal("1") - assumed_tax_rate)
    )
    unlevered_cash = owner_cash + after_tax_interest
    if treasury_income_forecast is not None and owner_cash <= 0:
        raise ReverseDCFOutOfBoundsError(
            "assumed treasury-income deduction leaves non-positive normalized cash flow"
        )
    if capital_expenditure_reserve is not None and owner_cash <= 0:
        raise ReverseDCFOutOfBoundsError(
            "assumed capex reserve leaves non-positive normalized cash flow"
        )
    assumed_cash_label = (
        " ".join(
            label
            for label in (
                f"{ASSUMED_TREASURY_CASH_LABEL} {treasury_income_forecast.assumption_label}"
                if treasury_income_forecast is not None
                else None,
                f"{ASSUMED_CAPEX_RESERVE_CASH_LABEL} {capital_expenditure_reserve.assumption_label}"
                if capital_expenditure_reserve is not None
                else None,
            )
            if label is not None
        )
        or None
    )
    owner_source_ids = {ocf_metric.metric_id}
    for adjustment in owner_adjustments:
        owner_source_ids.update(adjustment.source_metric_ids)
    owner_metric = FinancialMetric(
        metric_id=f"{security_id}:normalized-owner-cash-flow",
        metric_name="actual_levered_free_cash_flow",
        value=owner_cash,
        unit=MetricUnit.CURRENCY,
        currency="USD",
        fiscal_period="normalized_ltm",
        period_type=PeriodType.LTM,
        as_of=as_of,
        status=MetricStatus.ASSUMED if assumed_cash_label else MetricStatus.DERIVED,
        gaap_status=GAAPStatus.NON_GAAP,
        capital_claim=CapitalClaim.EQUITY,
        leverage=LeverageStatus.LEVERED,
        cash_status=CashStatus.CASH,
        sbc_treatment=SBCTreatment.NON_CASH_ADDBACK,
        treatments=CashFlowTreatments(
            interest=captured,
            taxes=captured,
            capital_expenditure=LineItemTreatment(
                disposition=TreatmentDisposition.DEDUCTED,
                recurring=True,
                source_metric_ids=(capex_metric_id,),
            ),
            working_capital=captured,
            restructuring=(
                LineItemTreatment(
                    disposition=TreatmentDisposition.ADDED_BACK,
                    recurring=False,
                    source_metric_ids=(restructuring_metric_id,),
                )
                if restructuring_in_cfo and restructuring_cash
                else captured
            ),
            litigation=(
                LineItemTreatment(
                    disposition=TreatmentDisposition.DEDUCTED,
                    recurring=False,
                    source_metric_ids=(nonrecurring_operating_cash_receipts.metric_id,),
                    note="Nonrecurring cash receipt excluded; reported cash taxes retained",
                )
                if nonrecurring_operating_cash_receipts is not None
                else LineItemTreatment(disposition=TreatmentDisposition.UNKNOWN)
            ),
            tra_payments=(
                LineItemTreatment(
                    disposition=TreatmentDisposition.ADDED_BACK,
                    recurring=False,
                    source_metric_ids=(tra_metric_id,),
                )
                if tra_in_cfo and tra_payments
                else captured
            ),
        ),
        normalization_period=NormalizationPeriod.NORMALIZED,
        confidence=0.90,
        source_metric_ids=tuple(sorted(owner_source_ids)),
        assumption_label=assumed_cash_label,
    )
    owner_cash_bridge = reconcile_cash_flow(
        bridge_id=f"{security_id}:ocf-to-owner-cash",
        starting_metric=ocf_metric,
        source_metrics=tuple(
            metric
            for metric in (
                capex_metric,
                *capital_expenditure_source_metrics,
                restructuring_metric,
                tra_metric,
                customer_cash_advance_funding,
                nonrecurring_operating_cash_receipts,
                treasury_income_forecast,
                capital_expenditure_reserve,
            )
            if metric is not None
            and (
                metric.metric_id in capex_dependency_ids
                or metric.metric_id
                in {
                    source_id
                    for adjustment in owner_adjustments
                    for source_id in adjustment.source_metric_ids
                }
            )
        ),
        adjustments=tuple(owner_adjustments),
        output_metric=owner_metric,
    )
    interest_metric_id = f"{security_id}:reported-cash-interest"
    interest_metric = reported_cash_metric(
        interest_metric_id, "reported_cash_interest", interest_paid
    )
    tax_rate_metric = FinancialMetric(
        metric_id=f"{security_id}:assumed-tax-rate",
        metric_name="assumed_tax_rate",
        value=assumed_tax_rate,
        unit=MetricUnit.RATIO,
        fiscal_period="normalized_ltm",
        period_type=PeriodType.FORECAST,
        as_of=as_of,
        status=MetricStatus.ASSUMED,
        gaap_status=GAAPStatus.NOT_APPLICABLE,
        capital_claim=CapitalClaim.NOT_APPLICABLE,
        leverage=LeverageStatus.NOT_APPLICABLE,
        cash_status=CashStatus.NOT_APPLICABLE,
        sbc_treatment=SBCTreatment.NOT_APPLICABLE,
        confidence=0.70,
        assumption_label="Screen-level normalized cash tax rate",
    )
    after_tax_interest_metric = FinancialMetric(
        metric_id=f"{security_id}:derived-after-tax-cash-interest",
        metric_name="after_tax_cash_interest",
        value=after_tax_interest,
        unit=MetricUnit.CURRENCY,
        currency="USD",
        fiscal_period="normalized_ltm",
        period_type=PeriodType.LTM,
        as_of=as_of,
        status=MetricStatus.DERIVED,
        gaap_status=GAAPStatus.NON_GAAP,
        capital_claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.UNLEVERED,
        cash_status=CashStatus.CASH,
        sbc_treatment=SBCTreatment.NOT_APPLICABLE,
        confidence=0.70,
        source_metric_ids=(interest_metric.metric_id, tax_rate_metric.metric_id),
    )
    unlevered_label = (
        " ".join(
            label
            for label in (
                assumed_cash_label,
                untagged_interest_label if treasury_income_forecast is None else None,
            )
            if label
        )
        or None
    )
    unlevered_metric = FinancialMetric(
        metric_id=f"{security_id}:normalized-unlevered-cash-flow",
        metric_name="normalized_unlevered_cash_flow",
        value=unlevered_cash,
        unit=MetricUnit.CURRENCY,
        currency="USD",
        fiscal_period="normalized_ltm",
        period_type=PeriodType.LTM,
        as_of=as_of,
        status=(
            MetricStatus.ASSUMED
            if retained_interest or capital_expenditure_reserve is not None
            else MetricStatus.DERIVED
        ),
        gaap_status=GAAPStatus.NON_GAAP,
        capital_claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.UNLEVERED,
        cash_status=CashStatus.CASH,
        sbc_treatment=SBCTreatment.DILUTION,
        treatments=owner_metric.treatments.model_copy(
            update={
                "interest": (
                    LineItemTreatment(
                        disposition=TreatmentDisposition.CAPTURED_IN_SOURCE,
                        note=(
                            "Paid interest retained; no add-back with assumed treasury income"
                            if treasury_income_forecast is not None
                            else "Untagged paid interest retained in reported OCF; no add-back"
                        ),
                    )
                    if retained_interest
                    else LineItemTreatment(
                        disposition=TreatmentDisposition.ADDED_BACK,
                        recurring=True,
                        source_metric_ids=(after_tax_interest_metric.metric_id,),
                        note="Cash interest added back after assumed tax benefit",
                    )
                )
            }
        ),
        normalization_period=NormalizationPeriod.NORMALIZED,
        confidence=0.88,
        source_metric_ids=(
            (owner_metric.metric_id,)
            if retained_interest
            else (owner_metric.metric_id, after_tax_interest_metric.metric_id)
        ),
        assumption_label=unlevered_label,
    )
    unlevered_bridge = reconcile_cash_flow(
        bridge_id=f"{security_id}:owner-cash-to-unlevered-cash",
        starting_metric=owner_metric,
        adjustments=(
            ()
            if retained_interest
            else (
                CashFlowAdjustment(
                    adjustment_id="add-back-after-tax-interest",
                    label="After-tax cash interest",
                    amount=after_tax_interest,
                    source_metric_ids=(after_tax_interest_metric.metric_id,),
                    source_value_factors={after_tax_interest_metric.metric_id: Decimal("1")},
                    recurring=True,
                    disposition=TreatmentDisposition.ADDED_BACK,
                ),
            )
        ),
        source_metrics=(
            ()
            if retained_interest
            else (interest_metric, tax_rate_metric, after_tax_interest_metric)
        ),
        output_metric=unlevered_metric,
    )
    return ReverseCashFlows(
        reported_operating_cash_flow=ocf_metric,
        restructuring_cash=restructuring_metric,
        tra_payments=tra_metric,
        owner_cash=owner_cash,
        unlevered_cash=unlevered_cash,
        unlevered_metric=unlevered_metric,
        owner_cash_bridge=owner_cash_bridge,
        unlevered_bridge=unlevered_bridge,
    )


def metric_value(metrics: dict[str, object], key: str) -> Decimal | None:
    value = metrics.get(key)
    if not isinstance(value, dict) or "value" not in value:
        return None
    try:
        return Decimal(str(value["value"]))
    except InvalidOperation:
        return None


def metric_unit(metrics: dict[str, object], key: str) -> str | None:
    value = metrics.get(key)
    if not isinstance(value, dict) or not value.get("unit"):
        return None
    if value.get("unit") == "currency":
        currency = value.get("currency")
        return str(currency) if currency else None
    return str(value["unit"])


@dataclass(frozen=True)
class CashFlowSelection:
    selected_keys: tuple[str, ...]
    operating_cash: Decimal
    capex: Decimal
    interest_paid_value: Decimal | None
    interest_paid: Decimal
    restructuring_value: Decimal | None
    restructuring: Decimal
    tra_value: Decimal | None
    tra_payments: Decimal
    sbc_value: Decimal | None
    customer_funding: dict[str, object] | None = None


def _negative_component(payload: object) -> bool:
    components = payload.get("components") if isinstance(payload, dict) else None
    if not isinstance(components, dict):
        return False
    for child in components.values():
        if not isinstance(child, dict):
            continue
        try:
            if Decimal(str(child.get("value"))) < 0:
                return True
        except InvalidOperation:
            pass
        if _negative_component(child):
            return True
    return False


def unavailable_input(reasons: list[str] | None, reason: str) -> None:
    if reasons is not None:
        reasons.append(reason)


def select_cash_flows(
    metrics: dict[str, object], *, unavailable_input_reasons: list[str] | None = None
) -> CashFlowSelection | None:
    suffix = "_ltm" if metric_value(metrics, "operating_cash_flow_ltm") is not None else ""
    selected_keys = tuple(
        f"{key}{suffix}"
        for key in (
            "operating_cash_flow",
            "capital_expenditure",
            "interest_paid",
            "restructuring_cash",
            "tra_payments",
            "stock_based_compensation",
        )
    )
    economic_key = "stock_based_compensation_economic" + suffix
    if economic_key in metrics:
        selected_keys = selected_keys[:-1] + (economic_key,)
    operating_payload = metrics.get(selected_keys[0])
    if not isinstance(operating_payload, dict):
        unavailable_input(unavailable_input_reasons, "missing_operating_cash_flow")
        return None
    period = (operating_payload.get("start"), operating_payload.get("end"))
    values = []
    for key in selected_keys:
        payload = metrics.get(key)
        value = metric_value(metrics, key)
        if isinstance(payload, dict) and (payload.get("start"), payload.get("end")) != period:
            value = None
        values.append(value)
    operating_cash, capex, interest_paid_value, restructuring_value, tra_value, sbc_value = values
    funding_key = f"customer_cash_advance_funding{suffix}"
    funding = metrics.get(funding_key)
    if isinstance(funding, dict) and (
        (funding.get("start"), funding.get("end")) != period
        or metric_unit(metrics, funding_key) != "USD"
    ):
        unavailable_input(
            unavailable_input_reasons, "customer_funding_period_or_currency_unreconciled"
        )
        return None
    if operating_cash is None or capex is None:
        unavailable_input(
            unavailable_input_reasons, "missing_or_misaligned_operating_cash_flow_or_capex"
        )
        return None
    if _negative_component(metrics.get(selected_keys[1])):
        # A derived LTM component (annual + YTD - prior YTD) can net below zero; the
        # capex bridge cannot net it, so this issuer is held rather than failing the scan.
        unavailable_input(unavailable_input_reasons, "capex_component_negative")
        return None
    units = {
        metric_unit(metrics, key) for key in selected_keys if metric_value(metrics, key) is not None
    }
    if units - {"USD"}:
        unavailable_input(unavailable_input_reasons, "cash_flow_currency_unreconciled")
        return None
    if operating_cash <= capex:
        return None
    return CashFlowSelection(
        selected_keys=selected_keys,
        operating_cash=operating_cash,
        capex=capex,
        interest_paid_value=interest_paid_value,
        interest_paid=interest_paid_value or Decimal("0"),
        restructuring_value=restructuring_value,
        restructuring=restructuring_value or Decimal("0"),
        tra_value=tra_value,
        tra_payments=tra_value or Decimal("0"),
        sbc_value=sbc_value,
        customer_funding=funding if isinstance(funding, dict) else None,
    )
