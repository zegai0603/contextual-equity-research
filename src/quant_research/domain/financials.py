from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class FinancialModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class MetricUnit(StrEnum):
    CURRENCY = "currency"
    SHARES = "shares"
    PER_SHARE = "per_share"
    RATIO = "ratio"
    PERCENT = "percent"
    MULTIPLE = "multiple"


class PeriodType(StrEnum):
    INSTANT = "instant"
    QUARTER = "quarter"
    YEAR_TO_DATE = "year_to_date"
    ANNUAL = "annual"
    LTM = "ltm"
    FORECAST = "forecast"
    TERMINAL = "terminal"


class MetricStatus(StrEnum):
    REPORTED = "reported"
    DERIVED = "derived"
    ASSUMED = "assumed"


class GAAPStatus(StrEnum):
    GAAP = "gaap"
    NON_GAAP = "non_gaap"
    NOT_APPLICABLE = "not_applicable"


class CapitalClaim(StrEnum):
    ENTERPRISE = "enterprise_level"
    EQUITY = "equity_level"
    NOT_APPLICABLE = "not_applicable"


class LeverageStatus(StrEnum):
    LEVERED = "levered"
    UNLEVERED = "unlevered"
    NOT_APPLICABLE = "not_applicable"


class CashStatus(StrEnum):
    CASH = "cash"
    NON_CASH = "non_cash"
    MIXED = "mixed"
    NOT_APPLICABLE = "not_applicable"


class SBCTreatment(StrEnum):
    DILUTION = "dilution"
    ECONOMIC_DEDUCTION = "economic_deduction"
    NON_CASH_ADDBACK = "non_cash_addback"
    INCLUDED = "included"
    NOT_APPLICABLE = "not_applicable"
    UNKNOWN = "unknown"


class SBCMethod(StrEnum):
    CASH_AND_DILUTION = "cash_and_dilution"
    OWNER_EARNINGS = "owner_earnings"


class TreatmentDisposition(StrEnum):
    INCLUDED = "included"
    EXCLUDED = "excluded"
    ADDED_BACK = "added_back"
    DEDUCTED = "deducted"
    CAPTURED_IN_SOURCE = "captured_in_source"
    NOT_APPLICABLE = "not_applicable"
    UNKNOWN = "unknown"


class NormalizationPeriod(StrEnum):
    REPORTED = "reported_or_guided"
    TRANSITION = "transition"
    NORMALIZED = "normalized"
    TERMINAL = "terminal"


class ShareCountDefinition(StrEnum):
    BASIC = "basic"
    WEIGHTED_AVERAGE_DILUTED = "weighted_average_diluted"
    CURRENT_OUTSTANDING = "current_outstanding"
    FULLY_DILUTED = "fully_diluted"
    PROJECTED_DILUTED = "projected_diluted"
    FIXED_CURRENT = "fixed_current"


class ValuationMethod(StrEnum):
    REVERSE_DCF = "reverse_dcf"
    PERPETUAL_DCF = "perpetual_dcf"
    EXIT_MULTIPLE = "exit_multiple"
    BASE_DOWNSIDE_SCENARIO = "base_downside_scenario"


class ValuationTarget(StrEnum):
    ENTERPRISE_VALUE = "enterprise_value"
    EQUITY_VALUE = "equity_value"


class DebtDefinition(StrEnum):
    GROSS_DEBT = "gross_debt"
    NET_DEBT = "net_debt"


class FirstYearConvention(StrEnum):
    GROW_THEN_DISCOUNT = "grow_then_discount"
    STARTING_CASH_IS_YEAR_ONE = "starting_cash_is_year_one"


class SourceReference(FinancialModel):
    url: str | None = None
    document: str | None = None
    location: str | None = None


class LineItemTreatment(FinancialModel):
    disposition: TreatmentDisposition
    recurring: bool | None = None
    source_metric_ids: tuple[str, ...] = ()
    note: str | None = None


def _unknown_treatment() -> LineItemTreatment:
    return LineItemTreatment(disposition=TreatmentDisposition.UNKNOWN)


class CashFlowTreatments(FinancialModel):
    interest: LineItemTreatment = Field(default_factory=_unknown_treatment)
    taxes: LineItemTreatment = Field(default_factory=_unknown_treatment)
    capital_expenditure: LineItemTreatment = Field(default_factory=_unknown_treatment)
    working_capital: LineItemTreatment = Field(default_factory=_unknown_treatment)
    restructuring: LineItemTreatment = Field(default_factory=_unknown_treatment)
    litigation: LineItemTreatment = Field(default_factory=_unknown_treatment)
    tra_payments: LineItemTreatment = Field(default_factory=_unknown_treatment)


class FinancialMetric(FinancialModel):
    metric_id: str = Field(min_length=1)
    metric_name: str = Field(min_length=1)
    value: Decimal
    unit: MetricUnit
    currency: str | None = None
    fiscal_period: str = Field(min_length=1)
    period_type: PeriodType
    as_of: date | datetime
    status: MetricStatus
    source: SourceReference = Field(default_factory=SourceReference)
    gaap_status: GAAPStatus
    capital_claim: CapitalClaim
    leverage: LeverageStatus
    cash_status: CashStatus
    sbc_treatment: SBCTreatment
    treatments: CashFlowTreatments = Field(default_factory=CashFlowTreatments)
    normalization_period: NormalizationPeriod = NormalizationPeriod.REPORTED
    confidence: float = Field(ge=0, le=1)
    validation_flags: tuple[str, ...] = ()
    source_metric_ids: tuple[str, ...] = ()
    share_count_definition: ShareCountDefinition | None = None
    assumption_label: str | None = None

    @model_validator(mode="after")
    def validate_semantics(self) -> FinancialMetric:
        if self.unit in (MetricUnit.CURRENCY, MetricUnit.PER_SHARE) and not self.currency:
            raise ValueError("monetary metrics require a currency")
        if self.unit == MetricUnit.SHARES and self.share_count_definition is None:
            raise ValueError("share metrics require a share-count definition")
        if self.status == MetricStatus.DERIVED and not self.source_metric_ids:
            raise ValueError("derived metrics require source_metric_ids")
        if self.status == MetricStatus.ASSUMED and not self.assumption_label:
            raise ValueError("assumed metrics require an explicit assumption_label")
        return self


class CashFlowAdjustment(FinancialModel):
    adjustment_id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    amount: Decimal
    source_metric_ids: tuple[str, ...] = Field(min_length=1)
    source_value_factors: dict[str, Decimal]
    recurring: bool
    disposition: TreatmentDisposition
    note: str | None = None

    @model_validator(mode="after")
    def validate_formula_inputs(self) -> CashFlowAdjustment:
        if set(self.source_value_factors) != set(self.source_metric_ids):
            raise ValueError(
                "cash-flow adjustment factors must cover exactly its source metric IDs"
            )
        return self


class CashFlowBridge(FinancialModel):
    bridge_id: str = Field(min_length=1)
    starting_metric: FinancialMetric
    source_metrics: tuple[FinancialMetric, ...]
    adjustments: tuple[CashFlowAdjustment, ...]
    output_metric: FinancialMetric

    @model_validator(mode="after")
    def reconcile(self) -> CashFlowBridge:
        expected = self.starting_metric.value + sum(
            (adjustment.amount for adjustment in self.adjustments), Decimal("0")
        )
        if expected != self.output_metric.value:
            raise ValueError(
                f"cash-flow bridge does not reconcile: expected {expected}, "
                f"got {self.output_metric.value}"
            )
        expected_sources = {self.starting_metric.metric_id}
        for adjustment in self.adjustments:
            expected_sources.update(adjustment.source_metric_ids)
        if not expected_sources.issubset(set(self.output_metric.source_metric_ids)):
            raise ValueError("cash-flow bridge output is missing input provenance")
        source_ids = [metric.metric_id for metric in self.source_metrics]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("cash-flow bridge source metrics must have unique IDs")
        adjustment_sources = {
            source_id
            for adjustment in self.adjustments
            for source_id in adjustment.source_metric_ids
        }
        if not adjustment_sources.issubset(set(source_ids)):
            raise ValueError("cash-flow bridge adjustments reference unresolved source metrics")
        source_by_id = {metric.metric_id: metric for metric in self.source_metrics}
        for adjustment in self.adjustments:
            formula_amount = sum(
                (
                    source_by_id[source_id].value * adjustment.source_value_factors[source_id]
                    for source_id in adjustment.source_metric_ids
                ),
                Decimal("0"),
            )
            if formula_amount != adjustment.amount:
                raise ValueError(
                    f"cash-flow adjustment {adjustment.adjustment_id} does not reproduce "
                    "from its source-value factors"
                )
        for metric in self.source_metrics:
            if metric.status == MetricStatus.DERIVED and not set(metric.source_metric_ids).issubset(
                set(source_ids)
            ):
                raise ValueError(
                    "derived bridge source metric dependencies must be embedded in source_metrics"
                )
        return self


class TRAEconomics(FinancialModel):
    gross_tax_benefits: FinancialMetric | None = None
    percentage_paid_to_holders: Decimal | None = Field(default=None, ge=0, le=1)
    percentage_retained_by_company: Decimal | None = Field(default=None, ge=0, le=1)
    current_scheduled_payments: FinancialMetric | None = None
    actual_cash_payments: FinancialMetric | None = None
    noncurrent_accounting_liability: FinancialMetric | None = None
    timing_differences: str
    acceleration_change_of_control_risk: str
    tax_saving_captured_in_management_cash_flow: bool | None
    cash_flow_statement_location: str | None

    @model_validator(mode="after")
    def reconcile_percentages(self) -> TRAEconomics:
        percentages = (
            self.percentage_paid_to_holders,
            self.percentage_retained_by_company,
        )
        if (percentages[0] is None) != (percentages[1] is None):
            raise ValueError("TRA paid and retained percentages must be supplied together")
        if (
            percentages[0] is not None
            and percentages[1] is not None
            and percentages[0] + percentages[1] != Decimal("1")
        ):
            raise ValueError("TRA paid and retained percentages must sum to one")
        return self


class ShareSchedule(FinancialModel):
    current_shares: FinancialMetric
    projected_shares: FinancialMetric

    @model_validator(mode="after")
    def validate_share_metrics(self) -> ShareSchedule:
        for metric in (self.current_shares, self.projected_shares):
            if metric.unit != MetricUnit.SHARES:
                raise ValueError("share schedule entries must use share units")
            if metric.value <= 0:
                raise ValueError("share schedule entries must be positive")
        if self.current_shares.share_count_definition in (
            ShareCountDefinition.WEIGHTED_AVERAGE_DILUTED,
            ShareCountDefinition.PROJECTED_DILUTED,
        ):
            raise ValueError(
                "spot market capitalization cannot use a weighted-average or projected share count"
            )
        return self


class CapitalStructure(FinancialModel):
    gross_debt: FinancialMetric
    cash: FinancialMetric
    other_senior_claims: FinancialMetric | None = None
    debt_definition: DebtDefinition = DebtDefinition.GROSS_DEBT

    @model_validator(mode="after")
    def prevent_gross_net_mix(self) -> CapitalStructure:
        for metric in (self.gross_debt, self.cash, self.other_senior_claims):
            if metric is not None and (metric.unit != MetricUnit.CURRENCY or metric.value < 0):
                raise ValueError("capital balances must be non-negative currency metrics")
        if self.debt_definition != DebtDefinition.GROSS_DEBT:
            raise ValueError("capital structure must store gross debt and cash separately")
        if "net_debt" in self.gross_debt.metric_name.lower():
            raise ValueError("gross debt cannot be populated with a net-debt metric")
        return self


class CashFlowPeriodSet(FinancialModel):
    current_reported_or_guided_cash: FinancialMetric
    one_time_cash_payments: tuple[FinancialMetric, ...] = ()
    normalized_steady_state_cash: FinancialMetric
    expected_future_cost_savings: FinancialMetric | None = None
    cost_savings_already_in_guidance: bool | None = None
    terminal_cash: FinancialMetric

    @model_validator(mode="after")
    def separate_periods(self) -> CashFlowPeriodSet:
        if self.normalized_steady_state_cash.normalization_period != NormalizationPeriod.NORMALIZED:
            raise ValueError("steady-state cash must be classified as normalized")
        if self.terminal_cash.normalization_period != NormalizationPeriod.TERMINAL:
            raise ValueError("terminal cash must be classified as terminal")
        for metric in self.one_time_cash_payments:
            if metric.cash_status != CashStatus.CASH:
                raise ValueError("one-time cash payments must be cash metrics")
        return self


class ParentEarningsCapitalization(FinancialModel):
    """Source-attributed common earnings, with declared earnings-multiple estimates."""

    earnings_bridge: CashFlowBridge
    source_proof: SourceReference
    base_multiple: Decimal = Decimal("10")
    downside_earnings_stress: Decimal = Decimal("0.20")
    downside_capitalization_rate: Decimal = Decimal("0.14")

    @model_validator(mode="after")
    def validate_earnings(self) -> ParentEarningsCapitalization:
        earnings = self.earnings_bridge.output_metric
        if (
            not earnings.value.is_finite()
            or earnings.value <= 0
            or earnings.unit != MetricUnit.CURRENCY
            or earnings.capital_claim != CapitalClaim.EQUITY
            or earnings.leverage != LeverageStatus.LEVERED
            or earnings.cash_status != CashStatus.NON_CASH
            or earnings.sbc_treatment != SBCTreatment.INCLUDED
            or earnings.normalization_period != NormalizationPeriod.NORMALIZED
            or not self.source_proof.document
            or not self.source_proof.location
            or any(
                metric.unit != MetricUnit.CURRENCY
                or metric.currency != earnings.currency
                or metric.capital_claim != CapitalClaim.EQUITY
                or metric.leverage != LeverageStatus.LEVERED
                or metric.cash_status != CashStatus.NON_CASH
                or metric.sbc_treatment != SBCTreatment.INCLUDED
                for metric in (
                    self.earnings_bridge.starting_metric,
                    *self.earnings_bridge.source_metrics,
                )
            )
        ):
            raise ValueError(
                "parent earnings require a positive source-linked common-income bridge"
            )
        if (
            self.base_multiple != Decimal("10")
            or self.downside_earnings_stress != Decimal("0.20")
            or self.downside_capitalization_rate != Decimal("0.14")
        ):
            raise ValueError(
                "parent earnings must preserve the declared capitalization assumptions"
            )
        return self


class EquityCurrencyTranslation(FinancialModel):
    """Observed FX for translating native parent equity into the listed quote currency."""

    source_currency: str
    target_currency: str
    rate: Decimal
    rate_date: date
    observed_at: datetime
    source: SourceReference

    @model_validator(mode="after")
    def validate_translation(self) -> EquityCurrencyTranslation:
        if (
            self.source_currency not in {"EUR", "GBP", "CAD"}
            or self.target_currency != "USD"
            or not self.rate.is_finite()
            or self.rate <= 0
            or self.observed_at.tzinfo is None
            or self.rate_date > self.observed_at.astimezone(UTC).date()
            or not self.source.document
            or not self.source.location
        ):
            raise ValueError("equity translation requires dated sourced USD per native currency")
        return self

    def require_current(self, cutoff: datetime) -> None:
        if (
            cutoff.tzinfo is None
            or self.observed_at > cutoff
            or not 0 <= (cutoff.astimezone(UTC).date() - self.rate_date).days <= 5
        ):
            raise ValueError("equity FX source is stale or future")


class ValuationScenario(FinancialModel):
    scenario_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    as_of: datetime
    reference_price: FinancialMetric
    time_horizon: str = Field(min_length=1)
    method: ValuationMethod
    target: ValuationTarget
    selected_cash_flow: FinancialMetric
    share_schedule: ShareSchedule
    capital_structure: CapitalStructure
    sbc_method: SBCMethod
    discount_rate: Decimal | None = Field(default=None, gt=0, lt=1)
    explicit_forecast_years: int = Field(ge=0)
    terminal_growth: Decimal | None = None
    exit_multiple: Decimal | None = Field(default=None, gt=0)
    first_year_convention: FirstYearConvention | None = None
    source_assumption_snapshot: dict[str, str]
    material_unresolved_flags: tuple[str, ...] = ()
    allow_transition_terminal_override: bool = False
    tra_economics: TRAEconomics | None = None
    cash_flow_periods: CashFlowPeriodSet | None = None
    parent_earnings_capitalization: ParentEarningsCapitalization | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    equity_currency_translation: EquityCurrencyTranslation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def valuation_type_check(self) -> ValuationScenario:
        if self.reference_price.unit != MetricUnit.PER_SHARE or self.reference_price.value <= 0:
            raise ValueError("reference price must be positive and use per-share units")
        monetary_metrics = [
            self.reference_price,
            self.selected_cash_flow,
            self.capital_structure.gross_debt,
            self.capital_structure.cash,
        ]
        if self.capital_structure.other_senior_claims is not None:
            monetary_metrics.append(self.capital_structure.other_senior_claims)
        if self.tra_economics is not None:
            monetary_metrics.extend(
                metric
                for metric in (
                    self.tra_economics.gross_tax_benefits,
                    self.tra_economics.current_scheduled_payments,
                    self.tra_economics.actual_cash_payments,
                    self.tra_economics.noncurrent_accounting_liability,
                )
                if metric is not None
            )
        if self.cash_flow_periods is not None:
            monetary_metrics.extend(
                (
                    self.cash_flow_periods.current_reported_or_guided_cash,
                    *self.cash_flow_periods.one_time_cash_payments,
                    self.cash_flow_periods.normalized_steady_state_cash,
                    self.cash_flow_periods.terminal_cash,
                )
            )
            if self.cash_flow_periods.expected_future_cost_savings is not None:
                monetary_metrics.append(self.cash_flow_periods.expected_future_cost_savings)
        if any(metric.unit != MetricUnit.CURRENCY for metric in monetary_metrics[1:]):
            raise ValueError("valuation cash flows and capital balances require currency units")
        scenario_currency = self.reference_price.currency
        translation = self.equity_currency_translation
        if translation is not None and (
            self.parent_earnings_capitalization is None
            or self.method != ValuationMethod.BASE_DOWNSIDE_SCENARIO
            or self.target != ValuationTarget.EQUITY_VALUE
            or self.selected_cash_flow.currency != translation.source_currency
            or scenario_currency != translation.target_currency
        ):
            raise ValueError("equity FX requires the exact current native-parent scenario")
        if translation is not None:
            translation.require_current(self.as_of)
        mismatches = [
            metric.metric_id
            for metric in monetary_metrics
            if metric.unit in (MetricUnit.CURRENCY, MetricUnit.PER_SHARE)
            and metric.currency != scenario_currency
            and not (translation is not None and metric is self.selected_cash_flow)
        ]
        if mismatches:
            raise ValueError(
                f"valuation monetary metrics must use scenario currency {scenario_currency}; "
                f"convert with sourced point-in-time FX before validation: {mismatches}"
            )
        if self.material_unresolved_flags:
            raise ValueError(
                "material unresolved figures block publication: "
                + ", ".join(self.material_unresolved_flags)
            )
        if (
            self.tra_economics is not None
            and self.tra_economics.actual_cash_payments is not None
            and self.tra_economics.actual_cash_payments.value != 0
            and (
                self.tra_economics.tax_saving_captured_in_management_cash_flow is None
                or not self.tra_economics.cash_flow_statement_location
                or "unresolved" in self.tra_economics.timing_differences.casefold()
                or "unresolved" in self.tra_economics.acceleration_change_of_control_risk.casefold()
            )
        ):
            raise ValueError(
                "material TRA cash requires statement incidence, timing, acceleration, "
                "and management-cash-flow treatment"
            )
        if self.target == ValuationTarget.ENTERPRISE_VALUE and (
            self.selected_cash_flow.capital_claim != CapitalClaim.ENTERPRISE
            or self.selected_cash_flow.leverage != LeverageStatus.UNLEVERED
        ):
            raise ValueError("enterprise value requires unlevered enterprise cash flow")
        if self.target == ValuationTarget.EQUITY_VALUE and (
            self.selected_cash_flow.capital_claim != CapitalClaim.EQUITY
            or self.selected_cash_flow.leverage != LeverageStatus.LEVERED
        ):
            raise ValueError("equity value requires cash flow after interest and senior claims")
        if "ebitda" in self.selected_cash_flow.metric_name.lower():
            treatments = self.selected_cash_flow.treatments
            required = (
                treatments.taxes,
                treatments.capital_expenditure,
                treatments.working_capital,
                treatments.restructuring,
                treatments.litigation,
                treatments.tra_payments,
            )
            if any(item.disposition == TreatmentDisposition.UNKNOWN for item in required):
                raise ValueError(
                    "EBITDA requires an explicit bridge through taxes, capex, and working capital"
                )
        parent = self.parent_earnings_capitalization
        if parent is not None:
            if (
                self.method != ValuationMethod.BASE_DOWNSIDE_SCENARIO
                or self.target != ValuationTarget.EQUITY_VALUE
                or self.selected_cash_flow != parent.earnings_bridge.output_metric
                or self.sbc_method != SBCMethod.OWNER_EARNINGS
                or self.cash_flow_periods is not None
                or self.discount_rate is not None
                or self.terminal_growth is not None
                or self.exit_multiple is not None
                or self.explicit_forecast_years != 0
                or self.share_schedule.projected_shares.value
                != self.share_schedule.current_shares.value
            ):
                raise ValueError("parent earnings require their exact noncash equity scenario")
        elif self.sbc_method == SBCMethod.CASH_AND_DILUTION:
            if self.selected_cash_flow.sbc_treatment == SBCTreatment.ECONOMIC_DEDUCTION:
                raise ValueError("cash-and-dilution method cannot also deduct SBC")
            if self.share_schedule.projected_shares.share_count_definition not in (
                ShareCountDefinition.PROJECTED_DILUTED,
                ShareCountDefinition.FULLY_DILUTED,
            ):
                raise ValueError("cash-and-dilution method requires projected diluted shares")
        else:
            if self.selected_cash_flow.sbc_treatment != SBCTreatment.ECONOMIC_DEDUCTION:
                raise ValueError("owner-earnings method must deduct SBC as an economic cost")
            if (
                self.share_schedule.projected_shares.value
                > self.share_schedule.current_shares.value
            ):
                raise ValueError(
                    "owner-earnings method cannot add dilution to a fixed-share schedule"
                )
        cash_flow_name = self.selected_cash_flow.metric_name.lower().replace("-", " ")
        if (
            "debt_repayment" in cash_flow_name or "debt repayment" in cash_flow_name
        ) and self.selected_cash_flow.sbc_treatment == SBCTreatment.ECONOMIC_DEDUCTION:
            raise ValueError("after-SBC value creation cannot be labelled debt-repayment cash")
        if self.method in (ValuationMethod.REVERSE_DCF, ValuationMethod.PERPETUAL_DCF):
            if self.cash_flow_periods is None:
                raise ValueError(
                    "DCF methods require separate current, normalized, and terminal cash"
                )
            if self.discount_rate is None or self.terminal_growth is None:
                raise ValueError("DCF methods require discount and terminal-growth rates")
            terminal = self.cash_flow_periods.terminal_cash
            if self.selected_cash_flow.value <= 0 or terminal.value <= 0:
                raise ValueError("DCF starting and terminal cash flows must be positive")
            if (
                terminal.capital_claim != self.selected_cash_flow.capital_claim
                or terminal.leverage != self.selected_cash_flow.leverage
            ):
                raise ValueError("terminal cash must preserve the selected cash-flow capital claim")
            if (
                self.sbc_method == SBCMethod.OWNER_EARNINGS
                and terminal.sbc_treatment != SBCTreatment.ECONOMIC_DEDUCTION
            ) or (
                self.sbc_method == SBCMethod.CASH_AND_DILUTION
                and terminal.sbc_treatment == SBCTreatment.ECONOMIC_DEDUCTION
            ):
                raise ValueError("terminal cash must preserve the scenario SBC method")
            if self.terminal_growth <= -1:
                raise ValueError("terminal growth must exceed minus one")
            if self.terminal_growth >= self.discount_rate:
                raise ValueError("terminal growth must be below the discount rate")
            if self.explicit_forecast_years < 1 or self.first_year_convention is None:
                raise ValueError(
                    "DCF methods require an explicit forecast and first-year convention"
                )
            if self.exit_multiple is not None:
                raise ValueError("perpetual DCF cannot silently include an exit multiple")
        if self.method == ValuationMethod.EXIT_MULTIPLE and self.exit_multiple is None:
            raise ValueError("exit-multiple valuation requires an exit multiple")
        if (
            self.selected_cash_flow.normalization_period == NormalizationPeriod.TRANSITION
            and self.method in (ValuationMethod.REVERSE_DCF, ValuationMethod.PERPETUAL_DCF)
            and not self.allow_transition_terminal_override
        ):
            raise ValueError("transition-period cash cannot be grown perpetually without override")
        terminal_cash = (
            self.cash_flow_periods.terminal_cash
            if self.cash_flow_periods is not None
            else self.selected_cash_flow
        )
        for treatment in (
            terminal_cash.treatments.restructuring,
            terminal_cash.treatments.litigation,
            terminal_cash.treatments.tra_payments,
        ):
            if (
                terminal_cash.normalization_period == NormalizationPeriod.TERMINAL
                and treatment.disposition
                in (
                    TreatmentDisposition.INCLUDED,
                    TreatmentDisposition.DEDUCTED,
                    TreatmentDisposition.CAPTURED_IN_SOURCE,
                )
                and treatment.recurring is not True
            ):
                raise ValueError("one-time cash costs cannot enter terminal cash flow")
        if not self.source_assumption_snapshot:
            raise ValueError("valuation requires a source/assumption snapshot")
        return self


class AssumptionChange(FinancialModel):
    field: str
    previous: object
    current: object


class AssumptionDifferenceReport(FinancialModel):
    scenario_id: str
    previous_version: int
    current_version: int
    changes: tuple[AssumptionChange, ...]


class ReverseDCFSensitivity(FinancialModel):
    cash_flow_metric_id: str
    discount_rate: Decimal
    terminal_growth: Decimal
    implied_growth: Decimal
    reproduced_value: Decimal
    reproduction_error: Decimal


class ReverseDCFResult(FinancialModel):
    scenario_id: str
    scenario_version: int
    target: ValuationTarget
    observed_value: Decimal
    starting_cash_flow_metric_id: str
    first_year_convention: FirstYearConvention
    explicit_forecast_years: int
    discount_rate: Decimal
    terminal_growth: Decimal
    implied_growth: Decimal
    reproduced_value: Decimal
    reproduction_error: Decimal
    tolerance: Decimal
    sensitivity: tuple[ReverseDCFSensitivity, ...]
    interpretation: str = "model_implied_not_market_guaranteed"


class DCFCalculationLineage(FinancialModel):
    """Inputs that reproduce an automatically generated base/downside target."""

    scenario: ValuationScenario
    base_growth: Decimal
    downside_growth: Decimal

    @model_validator(mode="after")
    def validate_lineage(self) -> DCFCalculationLineage:
        if self.scenario.method != ValuationMethod.REVERSE_DCF:
            raise ValueError("DCF target lineage requires a reverse-DCF source scenario")
        if self.scenario.target != ValuationTarget.ENTERPRISE_VALUE:
            raise ValueError("DCF target lineage requires an enterprise-value source scenario")
        if self.downside_growth >= self.base_growth:
            raise ValueError("DCF downside growth must be below base growth")
        return self


class TargetPriceContract(FinancialModel):
    scenario: ValuationScenario
    base_equity_value: FinancialMetric
    downside_equity_value: FinancialMetric
    dcf_calculation_lineage: DCFCalculationLineage | None = None

    @model_validator(mode="after")
    def validate_target_values(self) -> TargetPriceContract:
        if self.scenario.target not in {
            ValuationTarget.EQUITY_VALUE,
            ValuationTarget.ENTERPRISE_VALUE,
        }:
            raise ValueError("target-price contracts require an equity or enterprise scenario")
        for metric in (self.base_equity_value, self.downside_equity_value):
            if metric.unit != MetricUnit.CURRENCY or metric.capital_claim != CapitalClaim.EQUITY:
                raise ValueError("target-price equity values must be equity-level currency metrics")
            if metric.value <= 0:
                raise ValueError("target-price equity values must be positive")
            if metric.currency != self.scenario.reference_price.currency:
                raise ValueError(
                    "target-price equity values must use the scenario currency; "
                    "convert with sourced point-in-time FX before validation"
                )
        if self.base_equity_value.value <= self.downside_equity_value.value:
            raise ValueError("base equity value must exceed downside equity value")
        if self.dcf_calculation_lineage is not None:
            source = self.dcf_calculation_lineage.scenario
            if (
                source.reference_price != self.scenario.reference_price
                or source.share_schedule != self.scenario.share_schedule
                or source.capital_structure != self.scenario.capital_structure
            ):
                raise ValueError(
                    "DCF target lineage must use the target scenario's price, shares, and capital"
                )
        return self
