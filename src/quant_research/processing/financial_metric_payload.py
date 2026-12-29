"""Type SEC metric payloads as FinancialMetric records without changing their values."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from quant_research.domain.financials import (
    CapitalClaim,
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
    ShareCountDefinition,
    SourceReference,
    TreatmentDisposition,
)

INCLUSIVE_EQUITY_SBC_CONCEPT = (
    "AdjustmentsToAdditionalPaidInCapitalSharebasedCompensation"
    "RequisiteServicePeriodRecognitionValue"
)
INCLUSIVE_EQUITY_SBC_LABEL = (
    "stock-based compensation (inclusive of capitalized stock-based compensation)"
)
INCLUSIVE_EQUITY_SBC_TREATMENT = "assumed_inclusive_equity_compensation_proxy"
INCLUSIVE_EQUITY_SBC_ASSUMPTION = (
    "Deduct source-reported consolidated equity compensation inclusive of capitalized costs "
    "once as an economic-compensation proxy. The difference from expense plus rounded "
    "capitalized disclosures remains unexplained; no exact reconciliation is claimed."
)


def sec_metric_id(name: str, payload: dict[str, Any]) -> str:
    source = payload.get("accession") or payload.get("filed") or "unfiled"
    period = payload.get("end") or payload.get("frame") or "unknown-period"
    concept = payload.get("concept") or name
    return f"sec:{name}:{concept}:{period}:{source}"


def _period_type(payload: dict[str, Any]) -> PeriodType:
    fiscal_period = str(payload.get("fiscal_period") or "")
    if fiscal_period == "LTM":
        return PeriodType.LTM
    duration = fact_duration_days(payload)
    if duration is not None and 350 <= duration <= 380:
        return PeriodType.ANNUAL
    if fiscal_period.startswith("Q"):
        return PeriodType.QUARTER
    if payload.get("start"):
        return PeriodType.YEAR_TO_DATE
    return PeriodType.INSTANT


def _cash_flow_treatments(name: str) -> CashFlowTreatments:
    unknown = LineItemTreatment(disposition=TreatmentDisposition.UNKNOWN)
    not_applicable = LineItemTreatment(disposition=TreatmentDisposition.NOT_APPLICABLE)
    if name.startswith("operating_cash_flow"):
        captured = LineItemTreatment(disposition=TreatmentDisposition.CAPTURED_IN_SOURCE)
        return CashFlowTreatments(
            interest=captured,
            taxes=captured,
            capital_expenditure=LineItemTreatment(disposition=TreatmentDisposition.EXCLUDED),
            working_capital=captured,
            restructuring=captured,
            litigation=captured,
            tra_payments=captured,
        )
    if name.startswith("capital_expenditure"):
        return CashFlowTreatments(
            interest=not_applicable,
            taxes=not_applicable,
            capital_expenditure=LineItemTreatment(disposition=TreatmentDisposition.DEDUCTED),
            working_capital=not_applicable,
            restructuring=not_applicable,
            litigation=not_applicable,
            tra_payments=not_applicable,
        )
    return CashFlowTreatments(
        interest=unknown,
        taxes=unknown,
        capital_expenditure=unknown,
        working_capital=unknown,
        restructuring=unknown,
        litigation=unknown,
        tra_payments=unknown,
    )


def typed_metric_payload(name: str, payload: dict[str, Any], as_of: datetime) -> dict[str, Any]:
    metric_id = sec_metric_id(name, payload)
    form = str(payload.get("form") or "")
    status = MetricStatus.DERIVED if form == "calculated" else MetricStatus.REPORTED
    components = payload.get("components", {})
    if name.startswith(("stock_based_compensation_economic", "capital_expenditure")):
        components = {
            key: typed_metric_payload(f"{name}.{key}", component, as_of)
            for key, component in components.items()
        }
    typed_components = {
        component_name: component
        | {"metric_id": sec_metric_id(f"{name}.{component_name}", component)}
        for component_name, component in components.items()
        if isinstance(component, dict)
    }
    source_metric_ids = tuple(
        str(component["metric_id"]) for component in typed_components.values()
    )
    unit_text = str(payload.get("currency") or payload.get("unit") or "")
    unit = MetricUnit.SHARES if unit_text == "shares" else MetricUnit.CURRENCY
    share_definition = None
    if unit == MetricUnit.SHARES:
        concept = str(payload.get("concept") or "")
        share_definition = (
            ShareCountDefinition.WEIGHTED_AVERAGE_DILUTED
            if "WeightedAverageNumberOfDilutedShares" in concept
            else ShareCountDefinition.CURRENT_OUTSTANDING
        )
    monetary_balance = name == "cash" or name.startswith("debt_")
    cash_flow = name.startswith(
        (
            "operating_cash_flow",
            "capital_expenditure",
            "income_taxes_paid",
            "interest_paid",
            "restructuring_cash",
            "tra_payments",
            "customer_cash_advance_funding",
            "nonrecurring_operating_cash_receipts",
        )
    )
    capital_claim = (
        CapitalClaim.EQUITY
        if name.startswith("operating_cash_flow")
        else CapitalClaim.ENTERPRISE
        if monetary_balance
        else CapitalClaim.NOT_APPLICABLE
    )
    leverage = (
        LeverageStatus.LEVERED
        if name.startswith("operating_cash_flow")
        else LeverageStatus.NOT_APPLICABLE
    )
    cash_status = (
        CashStatus.NON_CASH
        if name.startswith("stock_based_compensation") or unit == MetricUnit.SHARES
        else CashStatus.CASH
        if cash_flow or monetary_balance
        else CashStatus.MIXED
    )
    sbc_treatment = (
        SBCTreatment.NON_CASH_ADDBACK
        if name.startswith("operating_cash_flow")
        else SBCTreatment.INCLUDED
        if name.startswith("stock_based_compensation")
        else SBCTreatment.NOT_APPLICABLE
    )
    validation_flags: list[str] = []
    coverage = payload.get("coverage")
    if isinstance(coverage, dict) and coverage.get("status") in {"partial", "ppe_only"}:
        validation_flags.append(f"capital_expenditure_coverage:{coverage['status']}")
    metric = FinancialMetric(
        metric_id=metric_id,
        metric_name=name,
        value=Decimal(str(payload["value"])),
        unit=unit,
        currency=unit_text if unit == MetricUnit.CURRENCY else None,
        fiscal_period=str(payload.get("fiscal_period") or payload.get("end") or "unknown"),
        period_type=_period_type(payload),
        as_of=date.fromisoformat(str(payload["filed"])) if payload.get("filed") else as_of,
        status=status,
        source=SourceReference(
            document=str(payload.get("accession")) if payload.get("accession") else None,
            location=(payload.get("primary_reconciliation") or {}).get("source_concept")
            or (str(payload.get("concept")) if payload.get("concept") else None),
        ),
        gaap_status=GAAPStatus.GAAP,
        capital_claim=capital_claim,
        leverage=leverage,
        cash_status=cash_status,
        sbc_treatment=sbc_treatment,
        treatments=_cash_flow_treatments(name),
        normalization_period=NormalizationPeriod.REPORTED,
        confidence=0.95 if status == MetricStatus.DERIVED else 0.98,
        validation_flags=tuple(validation_flags),
        source_metric_ids=source_metric_ids,
        share_count_definition=share_definition,
    )
    typed_payload = payload | metric.model_dump(mode="json")
    if (
        name.startswith("stock_based_compensation_economic")
        and isinstance(coverage, dict)
        and coverage.get("treatment") == INCLUSIVE_EQUITY_SBC_TREATMENT
    ):
        typed_payload.update(
            status="assumed",
            gaap_status="non_gaap",
            assumption_label=INCLUSIVE_EQUITY_SBC_ASSUMPTION,
        )
    if typed_components:
        typed_payload["components"] = typed_components
    return typed_payload


def fact_duration_days(fact: dict[str, Any]) -> int | None:
    start = date.fromisoformat(fact["start"]) if fact.get("start") else None
    end = date.fromisoformat(fact["end"]) if fact.get("end") else None
    return (end - start).days if start is not None and end is not None else None
