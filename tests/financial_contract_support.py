from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from quant_research.domain.financials import (
    CapitalClaim,
    CapitalStructure,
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
    TreatmentDisposition,
    ValuationMethod,
    ValuationScenario,
    ValuationTarget,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "gtm_valuation_consistency.json"


def _metric(
    name: str,
    value: Decimal,
    *,
    metric_id: str | None = None,
    unit: MetricUnit = MetricUnit.CURRENCY,
    claim: CapitalClaim = CapitalClaim.NOT_APPLICABLE,
    leverage: LeverageStatus = LeverageStatus.NOT_APPLICABLE,
    status: MetricStatus = MetricStatus.REPORTED,
    sbc: SBCTreatment = SBCTreatment.NOT_APPLICABLE,
    share_definition: ShareCountDefinition | None = None,
    normalization: NormalizationPeriod = NormalizationPeriod.NORMALIZED,
    treatments: CashFlowTreatments | None = None,
    source_ids: tuple[str, ...] = (),
) -> FinancialMetric:
    return FinancialMetric(
        metric_id=metric_id or f"fixture:{name}",
        metric_name=name,
        value=value,
        unit=unit,
        currency="USD" if unit in (MetricUnit.CURRENCY, MetricUnit.PER_SHARE) else None,
        fiscal_period="fixture_ltm",
        period_type=PeriodType.LTM,
        as_of=datetime(2026, 8, 7, tzinfo=UTC),
        status=status,
        gaap_status=GAAPStatus.NON_GAAP,
        capital_claim=claim,
        leverage=leverage,
        cash_status=(
            CashStatus.MIXED if sbc == SBCTreatment.ECONOMIC_DEDUCTION else CashStatus.CASH
        ),
        sbc_treatment=sbc,
        treatments=treatments or CashFlowTreatments(),
        normalization_period=normalization,
        confidence=0.95,
        source_metric_ids=source_ids,
        share_count_definition=share_definition,
        assumption_label="Fixture assumption" if status == MetricStatus.ASSUMED else None,
    )


def _scenario(
    cash_flow: FinancialMetric,
    *,
    version: int = 1,
    method: ValuationMethod = ValuationMethod.REVERSE_DCF,
    target: ValuationTarget = ValuationTarget.ENTERPRISE_VALUE,
    sbc_method: SBCMethod = SBCMethod.CASH_AND_DILUTION,
    projected_shares: Decimal = Decimal("100"),
    material_flags: tuple[str, ...] = (),
) -> ValuationScenario:
    share_definition = (
        ShareCountDefinition.PROJECTED_DILUTED
        if sbc_method == SBCMethod.CASH_AND_DILUTION
        else ShareCountDefinition.FIXED_CURRENT
    )
    current_definition = (
        ShareCountDefinition.CURRENT_OUTSTANDING
        if sbc_method == SBCMethod.CASH_AND_DILUTION
        else ShareCountDefinition.FIXED_CURRENT
    )
    normalized_cash = cash_flow.model_copy(
        update={"normalization_period": NormalizationPeriod.NORMALIZED}
    )
    terminal_treatments = cash_flow.treatments.model_copy(
        update={
            "restructuring": LineItemTreatment(
                disposition=TreatmentDisposition.EXCLUDED, recurring=False
            ),
            "litigation": LineItemTreatment(
                disposition=TreatmentDisposition.EXCLUDED, recurring=False
            ),
            "tra_payments": LineItemTreatment(
                disposition=TreatmentDisposition.EXCLUDED, recurring=False
            ),
        }
    )
    terminal_cash = cash_flow.model_copy(
        update={
            "metric_id": f"{cash_flow.metric_id}:terminal",
            "normalization_period": NormalizationPeriod.TERMINAL,
            "period_type": PeriodType.TERMINAL,
            "treatments": terminal_treatments,
        }
    )
    return ValuationScenario(
        scenario_id="fixture:reverse-dcf",
        version=version,
        as_of=datetime(2026, 8, 7, tzinfo=UTC),
        reference_price=_metric(
            "reference_price",
            Decimal("10"),
            unit=MetricUnit.PER_SHARE,
            claim=CapitalClaim.EQUITY,
        ),
        time_horizon="five-year explicit forecast plus terminal value",
        method=method,
        target=target,
        selected_cash_flow=cash_flow,
        share_schedule=ShareSchedule(
            current_shares=_metric(
                "current_shares",
                Decimal("100"),
                unit=MetricUnit.SHARES,
                claim=CapitalClaim.EQUITY,
                share_definition=current_definition,
            ),
            projected_shares=_metric(
                "projected_shares",
                projected_shares,
                unit=MetricUnit.SHARES,
                claim=CapitalClaim.EQUITY,
                status=MetricStatus.ASSUMED,
                share_definition=share_definition,
            ),
        ),
        capital_structure=CapitalStructure(
            gross_debt=_metric("gross_debt", Decimal("300"), claim=CapitalClaim.ENTERPRISE),
            cash=_metric("cash", Decimal("100"), claim=CapitalClaim.ENTERPRISE),
            other_senior_claims=_metric(
                "other_senior_claims", Decimal("0"), claim=CapitalClaim.ENTERPRISE
            ),
            debt_definition=DebtDefinition.GROSS_DEBT,
        ),
        sbc_method=sbc_method,
        discount_rate=Decimal("0.10") if method != ValuationMethod.EXIT_MULTIPLE else None,
        explicit_forecast_years=5 if method != ValuationMethod.EXIT_MULTIPLE else 2,
        terminal_growth=Decimal("0.02") if method != ValuationMethod.EXIT_MULTIPLE else None,
        exit_multiple=Decimal("8") if method == ValuationMethod.EXIT_MULTIPLE else None,
        first_year_convention=(
            FirstYearConvention.GROW_THEN_DISCOUNT
            if method != ValuationMethod.EXIT_MULTIPLE
            else None
        ),
        source_assumption_snapshot={
            "cash_flow": cash_flow.metric_id,
            "capital_structure": "fixture",
        },
        material_unresolved_flags=material_flags,
        cash_flow_periods=(
            CashFlowPeriodSet(
                current_reported_or_guided_cash=cash_flow,
                normalized_steady_state_cash=normalized_cash,
                terminal_cash=terminal_cash,
            )
            if method in (ValuationMethod.REVERSE_DCF, ValuationMethod.PERPETUAL_DCF)
            else None
        ),
    )
