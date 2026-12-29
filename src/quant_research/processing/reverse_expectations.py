from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from quant_research.domain.enums import DetectorMaturity, DetectorType, OpportunityOrigin
from quant_research.domain.financials import (
    CapitalClaim,
    CashFlowAdjustment,
    CashFlowBridge,
    CashStatus,
    FinancialMetric,
    LeverageStatus,
    MetricStatus,
    MetricUnit,
    NormalizationPeriod,
    PeriodType,
    SBCMethod,
    SBCTreatment,
    ShareCountDefinition,
    TreatmentDisposition,
    ValuationScenario,
)
from quant_research.domain.source_schemas import DetectorFinding, EvidenceFinding
from quant_research.processing.noncontrolling_reserve import (
    NONCONTROLLING_RESERVE_ADJUSTMENT,
    NONCONTROLLING_RESERVE_EXCEEDS_CAPACITY,
    NONCONTROLLING_RESERVE_SNAPSHOT_KEY,
    noncontrolling_ownership_reserve,
)
from quant_research.processing.reverse_expectations_contract import (
    build_reverse_expectations_contract,
)
from quant_research.processing.valuation import (
    ReverseDCFOutOfBoundsError,
    discounted_cash_flow_value,
    equity_value_from_bridge,
    reconcile_cash_flow,
    run_reverse_dcf,
)

# Base case for the reverse-expectations target: modest growth rather than flat. The
# 2019-2026 point-in-time study found 2% adds about a quarter more lots at the same
# win rate; the per-path paper kill rule decides whether it keeps trading.
REVERSE_EXPECTATIONS_BASE_GROWTH = Decimal("0.02")


def _owner_earnings_scenario(
    scenario: ValuationScenario,
    owner_bridge: CashFlowBridge,
    unlevered_bridge: CashFlowBridge,
    stock_based_compensation: Decimal,
    stock_based_compensation_source: FinancialMetric | None = None,
    stock_based_compensation_source_metrics: tuple[FinancialMetric, ...] = (),
) -> tuple[ValuationScenario, CashFlowBridge, CashFlowBridge, FinancialMetric, FinancialMetric]:
    """Deduct sourced SBC economically when no forward dilution schedule exists."""

    sbc = abs(stock_based_compensation)
    if stock_based_compensation_source is not None and (
        stock_based_compensation_source.value != stock_based_compensation
        or stock_based_compensation_source.unit != MetricUnit.CURRENCY
        or stock_based_compensation_source.currency != "USD"
        or stock_based_compensation_source.cash_status != CashStatus.NON_CASH
    ):
        raise ValueError("SBC amount and source metric must reconcile in noncash USD")
    owner_metric = owner_bridge.output_metric
    unlevered_metric = unlevered_bridge.output_metric
    after_sbc_owner = owner_metric.model_copy(
        update={
            "metric_id": f"{owner_metric.metric_id}:after-sbc",
            "metric_name": "shareholder_adjusted_owner_earnings",
            "value": owner_metric.value - sbc,
            "cash_status": CashStatus.MIXED,
            "sbc_treatment": SBCTreatment.ECONOMIC_DEDUCTION,
            "source_metric_ids": (owner_metric.metric_id, f"{owner_metric.metric_id}:sbc"),
        }
    )
    after_sbc_unlevered = unlevered_metric.model_copy(
        update={
            "metric_id": f"{unlevered_metric.metric_id}:after-sbc",
            "metric_name": "normalized_after_sbc_unlevered_cash",
            "value": unlevered_metric.value - sbc,
            "cash_status": CashStatus.MIXED,
            "sbc_treatment": SBCTreatment.ECONOMIC_DEDUCTION,
            "source_metric_ids": (
                unlevered_metric.metric_id,
                f"{unlevered_metric.metric_id}:sbc",
            ),
        }
    )
    if after_sbc_owner.value <= 0 or after_sbc_unlevered.value <= 0:
        raise ReverseDCFOutOfBoundsError(
            "sourced SBC deduction leaves non-positive normalized cash flow"
        )

    def sbc_metric(metric: FinancialMetric) -> FinancialMetric:
        if stock_based_compensation_source is not None:
            return stock_based_compensation_source.model_copy(
                update={"metric_id": f"{metric.metric_id}:sbc"}
            )
        return metric.model_copy(
            update={
                "metric_id": f"{metric.metric_id}:sbc",
                "metric_name": "reported_stock_based_compensation",
                "value": sbc,
                "status": MetricStatus.REPORTED,
                "capital_claim": CapitalClaim.NOT_APPLICABLE,
                "leverage": LeverageStatus.NOT_APPLICABLE,
                "cash_status": CashStatus.NON_CASH,
                "sbc_treatment": SBCTreatment.NOT_APPLICABLE,
                "normalization_period": NormalizationPeriod.REPORTED,
                "source_metric_ids": (),
            }
        )

    def deduct_sbc(starting: FinancialMetric, output: FinancialMetric) -> CashFlowBridge:
        source = sbc_metric(starting)
        return reconcile_cash_flow(
            bridge_id=f"{starting.metric_id}:to-after-sbc",
            starting_metric=starting,
            source_metrics=(source, *stock_based_compensation_source_metrics),
            adjustments=(
                CashFlowAdjustment(
                    adjustment_id="deduct-sbc-economic-cost",
                    label="Sourced stock-based compensation economic cost",
                    amount=-sbc,
                    source_metric_ids=(source.metric_id,),
                    source_value_factors={source.metric_id: Decimal("-1")},
                    recurring=True,
                    disposition=TreatmentDisposition.DEDUCTED,
                ),
            ),
            output_metric=output,
        )

    after_sbc_owner_bridge = deduct_sbc(owner_metric, after_sbc_owner)
    after_sbc_unlevered_bridge = deduct_sbc(unlevered_metric, after_sbc_unlevered)
    if scenario.cash_flow_periods is None:
        raise ValueError("owner-earnings DCF requires explicit cash-flow periods")
    fixed_shares = scenario.share_schedule.current_shares.model_copy(
        update={
            "metric_id": f"{scenario.share_schedule.current_shares.metric_id}:fixed",
            "metric_name": "fixed_current_shares",
            "share_count_definition": ShareCountDefinition.FIXED_CURRENT,
            "assumption_label": "Current shares held fixed because SBC is deducted economically",
        }
    )
    terminal = scenario.cash_flow_periods.terminal_cash.model_copy(
        update={
            "metric_id": f"{scenario.cash_flow_periods.terminal_cash.metric_id}:after-sbc",
            "metric_name": "terminal_after_sbc_unlevered_cash_flow",
            "value": scenario.cash_flow_periods.terminal_cash.value - sbc,
            "cash_status": CashStatus.MIXED,
            "sbc_treatment": SBCTreatment.ECONOMIC_DEDUCTION,
            "source_metric_ids": (
                *scenario.cash_flow_periods.terminal_cash.source_metric_ids,
                f"{unlevered_metric.metric_id}:sbc",
            ),
        }
    )
    owner_earnings = scenario.model_copy(
        update={
            "selected_cash_flow": after_sbc_unlevered,
            "share_schedule": scenario.share_schedule.model_copy(
                update={"projected_shares": fixed_shares}
            ),
            "sbc_method": SBCMethod.OWNER_EARNINGS,
            "source_assumption_snapshot": scenario.source_assumption_snapshot
            | {
                "dilution": "Sourced SBC deducted as an economic cost; current shares fixed",
                "sbc": f"{sbc} deducted from normalized and terminal cash flow",
            },
            "cash_flow_periods": scenario.cash_flow_periods.model_copy(
                update={
                    "normalized_steady_state_cash": after_sbc_unlevered,
                    "terminal_cash": terminal,
                }
            ),
        }
    )
    return (
        owner_earnings,
        after_sbc_owner_bridge,
        after_sbc_unlevered_bridge,
        after_sbc_owner,
        after_sbc_unlevered,
    )


def reverse_expectations_finding(
    *,
    security_id: UUID,
    as_of: datetime,
    reference_price: Decimal,
    selected_shares: Decimal,
    market_cap: Decimal,
    enterprise_value: Decimal,
    cash: Decimal,
    debt: Decimal,
    other_senior_claims: Decimal,
    operating_cash_flow: Decimal,
    capital_expenditure: Decimal,
    forward_dilution_schedule: FinancialMetric | None = None,
    customer_cash_advance_funding: FinancialMetric | None = None,
    nonrecurring_operating_cash_receipts: FinancialMetric | None = None,
    interest_paid: Decimal = Decimal("0"),
    assumed_tax_rate: Decimal = Decimal("0.25"),
    restructuring_cash: Decimal = Decimal("0"),
    tra_payments: Decimal = Decimal("0"),
    stock_based_compensation: Decimal | None = None,
    stock_based_compensation_source: FinancialMetric | None = None,
    stock_based_compensation_source_metrics: tuple[FinancialMetric, ...] = (),
    restructuring_in_cfo: bool = True,
    tra_in_cfo: bool = True,
    evidence: tuple[EvidenceFinding, ...] = (),
    missing_core_evidence: tuple[str, ...] = ("Source-linked cash-flow bridge incidence flags",),
    quality_penalty: float = 0,
    quality_adjustments: tuple[str, ...] = (),
    maturity: DetectorMaturity = DetectorMaturity.EXPERIMENTAL,
    noncontrolling_ownership: dict[str, Any] | None = None,
    current_financing_claim_review: dict[str, Any] | None = None,
    capital_expenditure_source: FinancialMetric | None = None,
    capital_expenditure_source_metrics: tuple[FinancialMetric, ...] = (),
    treasury_income_forecast: FinancialMetric | None = None,
    untagged_interest_label: str | None = None,
    capital_expenditure_reserve: FinancialMetric | None = None,
    noncontrolling_reserve_basis: dict[str, Any] | None = None,
) -> DetectorFinding:
    arguments = dict(locals())
    if reference_price * selected_shares != market_cap:
        raise ValueError("market cap must equal reference price times selected shares")
    if market_cap + debt + other_senior_claims - cash != enterprise_value:
        raise ValueError("enterprise value does not reconcile to selected capital claims")
    if stock_based_compensation_source is not None:
        source_date = stock_based_compensation_source.as_of
        if (
            (source_date.tzinfo is None or as_of.tzinfo is None or source_date > as_of)
            if isinstance(source_date, datetime)
            else source_date > as_of.date()
        ) or (
            stock_based_compensation_source.value != stock_based_compensation
            or stock_based_compensation_source.unit != MetricUnit.CURRENCY
            or stock_based_compensation_source.currency != "USD"
            or stock_based_compensation_source.cash_status != CashStatus.NON_CASH
        ):
            raise ValueError(
                "SBC source must be available by the valuation cutoff and match an amount"
            )
    contract = build_reverse_expectations_contract(
        security_id=security_id,
        as_of=as_of,
        reference_price=reference_price,
        selected_shares=selected_shares,
        forward_dilution_schedule=forward_dilution_schedule,
        cash=cash,
        debt=debt,
        other_senior_claims=other_senior_claims,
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
    scenario = contract.scenario
    owner_cash = contract.owner_cash
    unlevered_cash = contract.unlevered_cash
    unlevered_metric = contract.unlevered_metric
    owner_cash_bridge = contract.owner_cash_bridge
    unlevered_bridge = contract.unlevered_bridge
    cash_flow_bridges = [owner_cash_bridge, unlevered_bridge]
    alternative_cash_flows: tuple[FinancialMetric, ...] = ()
    after_sbc_metric: FinancialMetric | None = None
    selected_owner_cash = owner_cash
    if forward_dilution_schedule is None and stock_based_compensation is not None:
        (
            scenario,
            after_sbc_owner_bridge,
            after_sbc_unlevered_bridge,
            after_sbc_owner_metric,
            after_sbc_metric,
        ) = _owner_earnings_scenario(
            scenario,
            owner_cash_bridge,
            unlevered_bridge,
            stock_based_compensation,
            stock_based_compensation_source,
            stock_based_compensation_source_metrics,
        )
        cash_flow_bridges.extend((after_sbc_owner_bridge, after_sbc_unlevered_bridge))
        selected_owner_cash = after_sbc_owner_metric.value
    elif stock_based_compensation is not None and stock_based_compensation > 0:
        sbc_metric_id = f"{security_id}:reported-stock-based-compensation"
        after_sbc_metric = unlevered_metric.model_copy(
            update={
                "metric_id": f"{security_id}:after-sbc-unlevered-cash-flow",
                "metric_name": "normalized_after_sbc_unlevered_cash",
                "value": unlevered_cash - stock_based_compensation,
                "sbc_treatment": SBCTreatment.ECONOMIC_DEDUCTION,
                "cash_status": CashStatus.MIXED,
                "source_metric_ids": (unlevered_metric.metric_id, sbc_metric_id),
            }
        )
        if after_sbc_metric.value > 0:
            alternative_cash_flows = (after_sbc_metric,)
    if (
        nonrecurring_operating_cash_receipts is not None
        or capital_expenditure_source is not None
        or treasury_income_forecast is not None
        or untagged_interest_label is not None
        or capital_expenditure_reserve is not None
    ):
        scenario = scenario.model_copy(
            update={
                "source_assumption_snapshot": scenario.source_assumption_snapshot
                | {
                    "cash_flow_bridges": json.dumps(
                        [bridge.model_dump(mode="json") for bridge in cash_flow_bridges],
                        sort_keys=True,
                    )
                }
            }
        )
    reverse_result = run_reverse_dcf(
        scenario,
        alternative_cash_flows=alternative_cash_flows,
        discount_rates=(Decimal("0.08"), Decimal("0.10"), Decimal("0.12"), Decimal("0.14")),
    )
    central_growth = reverse_result.implied_growth
    implied: dict[str, dict[str, str]] = {}
    for point in reverse_result.sensitivity:
        if point.cash_flow_metric_id != scenario.selected_cash_flow.metric_id:
            continue
        implied.setdefault(str(point.discount_rate), {})[str(point.terminal_growth)] = str(
            point.implied_growth
        )
    flat_enterprise_value = discounted_cash_flow_value(
        scenario.selected_cash_flow.value,
        REVERSE_EXPECTATIONS_BASE_GROWTH,
        5,
        Decimal("0.10"),
        Decimal("0.02"),
    )
    flat_equity_value = equity_value_from_bridge(
        flat_enterprise_value, cash, debt, other_senior_claims
    )
    severity = max(min(float(-central_growth) * 200, 30), 0)
    flat_case_upside = max(float(flat_equity_value / market_cap - 1), 0) if market_cap > 0 else 0
    valuation_support = min(flat_case_upside * 15, 20)
    score_before_quality = min(45 + severity + valuation_support, 95)
    score = max(score_before_quality - max(quality_penalty, 0), 0)
    expectations_gap_present = central_growth < 0 and flat_equity_value > market_cap
    finding = DetectorFinding(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        security_id=security_id,
        as_of=as_of,
        origin_type=OpportunityOrigin.UNIVERSE_SCAN,
        variant_wedge=(
            (
                "The current equity value requires a persistent owner-cash-flow decline that "
                "may be too severe relative to a survivable flat case."
            )
            if expectations_gap_present
            else (
                "The reverse DCF does not identify a negative-expectations valuation gap: the "
                "market-implied cash-flow path is non-negative or the flat case is below the "
                "current equity value."
            )
        ),
        market_implied_assumption=(
            f"The reverse DCF is model-implied, using {scenario.selected_cash_flow.metric_name} "
            f"of {scenario.selected_cash_flow.value}; five-year implied annual growth is "
            f"{central_growth:.2%}."
        ),
        economic_mechanism=(
            "Normalized cash flow after capex and non-duplicated restructuring/TRA incidence is "
            "unlevered with after-tax cash interest and reconciled from enterprise value to equity."
        ),
        preliminary_valuation={
            "method": "reverse_enterprise_dcf",
            "market_cap": str(market_cap),
            "enterprise_value": str(enterprise_value),
            "normalized_owner_cash_flow": str(selected_owner_cash),
            "after_tax_interest_added_back": str(
                Decimal("0")
                if treasury_income_forecast is not None or untagged_interest_label is not None
                else abs(interest_paid) * (Decimal("1") - assumed_tax_rate)
            ),
            **(
                {"untagged_cash_interest": "assumed_zero_add_back"}
                if untagged_interest_label is not None
                else {}
            ),
            **(
                {"assumed_treasury_income_deduction": str(treasury_income_forecast.value)}
                if treasury_income_forecast is not None
                else {}
            ),
            **(
                {"assumed_capex_reserve_deduction": str(capital_expenditure_reserve.value)}
                if capital_expenditure_reserve is not None
                else {}
            ),
            "normalized_unlevered_cash_flow": str(scenario.selected_cash_flow.value),
            "flat_case_enterprise_value": str(flat_enterprise_value),
            "flat_case_equity_value": str(flat_equity_value),
            "cash": str(cash),
            "debt": str(debt),
            "other_senior_claims": str(other_senior_claims),
            "implied_growth_grid": implied,
            "valuation_contract": scenario.model_dump(mode="json"),
            "reverse_dcf_result": reverse_result.model_dump(mode="json"),
            "cash_flow_bridges": [bridge.model_dump(mode="json") for bridge in cash_flow_bridges],
            "cash_flow_definition_sensitivity": [
                point.model_dump(mode="json") for point in reverse_result.sensitivity
            ],
            "after_sbc_unlevered_cash_flow": (
                after_sbc_metric.model_dump(mode="json") if after_sbc_metric else None
            ),
            "score_before_quality": score_before_quality,
            "quality_penalty": quality_penalty,
            "quality_adjustments": list(quality_adjustments),
            "expectations_gap_present": expectations_gap_present,
        },
        downside_mechanism=(
            "Owner cash flow declines faster or longer than implied, or refinancing and dilution "
            "consume the apparent valuation cushion."
        ),
        falsifiers=(
            "Normalized owner cash flow falls below the implied-decline path.",
            "A refinancing, TRA or dilution claim materially reduces common-equity cash flow.",
        ),
        evidence=evidence,
        missing_core_evidence=missing_core_evidence,
        missing_confirmatory_evidence=("Evidence that operating retention is stabilizing",),
        maturity_status=maturity,
        research_priority_score=score,
        calculation_version="reverse-expectations.v20",
    )
    ownership_unvalued = bool(
        noncontrolling_ownership and noncontrolling_ownership.get("status") == "reported_interests"
    )
    financing_unreconciled = bool(
        current_financing_claim_review
        and current_financing_claim_review.get("status") == "current_lease_split_unreconciled"
    )
    reserve = (
        noncontrolling_ownership_reserve(noncontrolling_reserve_basis, flat_equity_value)
        if ownership_unvalued and not financing_unreconciled
        else None
    )
    if reserve is not None and flat_equity_value - Decimal(reserve["value"]) - market_cap > 0:
        return _reserved_ownership_finding(arguments, reserve, flat_equity_value)
    if ownership_unvalued or financing_unreconciled:
        claim_label = (
            "outside ownership and unresolved current financing claims"
            if ownership_unvalued and financing_unreconciled
            else "unresolved current financing claims"
            if financing_unreconciled
            else "outside ownership"
        )
        claim_key = "unresolved_financing_claims" if financing_unreconciled else "outside_ownership"
        capacity = flat_equity_value - market_cap
        blocked = finding.model_copy(
            update={
                "variant_wedge": (
                    f"The consolidated flat case leaves conditional room for {claim_label}; "
                    "reconcile those claims before judging the parent common shares."
                    if capacity > 0
                    else f"The consolidated flat case offers no room for {claim_label} "
                    "at the current parent share price."
                ),
                "market_implied_assumption": (
                    f"Under the stated flat-case assumptions, {claim_label} value of "
                    f"{capacity} USD would exhaust the apparent research opportunity. "
                    f"This is a model threshold, not an estimate or bound of {claim_label}."
                    if capacity > 0
                    else f"The stated consolidated flat case has a shortfall of {-capacity} USD "
                    f"before assigning any nonnegative value to {claim_label}."
                ),
                "economic_mechanism": (
                    "Consolidated cash generation after reinvestment and economic SBC supports "
                    "enterprise research. Parent common-equity value also depends on "
                    f"{claim_label}, "
                    "which this automatic model does not value."
                ),
                "preliminary_valuation": {
                    "status": (
                        "blocked_unreconciled_current_financing_claims"
                        if financing_unreconciled
                        else "blocked_unreconciled_common_equity_ownership"
                    ),
                    "method": (
                        "consolidated_enterprise_financing_claim_screen"
                        if financing_unreconciled
                        else "consolidated_enterprise_ownership_screen"
                    ),
                    "limitation_type": "automatic_model_coverage",
                    "normalized_consolidated_unlevered_cash_flow": str(
                        scenario.selected_cash_flow.value
                    ),
                    "flat_case_consolidated_enterprise_value": str(flat_enterprise_value),
                    "parent_market_cap": str(market_cap),
                    f"selected_net_claims_excluding_{claim_key}": str(
                        debt + other_senior_claims - cash
                    ),
                    (
                        "financing_claim_capacity"
                        if financing_unreconciled
                        else "ownership_claim_capacity"
                    ): str(capacity),
                    **(
                        {"noncontrolling_ownership": noncontrolling_ownership}
                        if ownership_unvalued
                        else {}
                    ),
                    **(
                        {"current_financing_claim_review": current_financing_claim_review}
                        if financing_unreconciled
                        else {}
                    ),
                    "policy_assumptions": {
                        "cash_flow_growth": "0",
                        "forecast_years": 5,
                        "discount_rate": "0.10",
                        "terminal_growth": "0.02",
                        "cash_interest_tax_rate": str(assumed_tax_rate),
                        f"{claim_key}_value_floor": "0",
                        f"{claim_key}_floor_status": "assumed_for_research_ranking",
                        **(
                            {
                                "outside_ownership_value_floor": "0",
                                "outside_ownership_floor_status": "assumed_for_research_ranking",
                            }
                            if financing_unreconciled and ownership_unvalued
                            else {}
                        ),
                    },
                    "ranking_basis": (
                        f"Conditional maximum research score assuming zero {claim_label} "
                        "value. Parent market cap plus selected net claims excludes "
                        f"{claim_label}; "
                        "it is not an observed consolidated enterprise market quote."
                    ),
                    "quality_adjustments": list(quality_adjustments),
                    "quality_penalty": quality_penalty,
                },
                "missing_core_evidence": tuple(
                    dict.fromkeys(
                        (
                            *missing_core_evidence,
                            (
                                "Current financing-claim amount and non-overlap reconciliation"
                                if financing_unreconciled
                                else "Parent ownership valuation of consolidated cash flow"
                            ),
                            *(
                                ("Parent ownership valuation of consolidated cash flow",)
                                if financing_unreconciled and ownership_unvalued
                                else ()
                            ),
                        )
                    )
                ),
                "downside_mechanism": (
                    f"Unreconciled {claim_label} or weaker consolidated cash generation "
                    "may consume the entire apparent opportunity."
                ),
                "falsifiers": (
                    f"The value of {claim_label} exceeds the flat-case claim capacity.",
                    "Reconciled consolidated cash generation eliminates that capacity.",
                ),
            }
        )
        if reserve is None:
            return blocked
        # A bounded reserve exists but leaves no parent value: block on the economics.
        reserve_value = Decimal(reserve["value"])
        remaining = capacity - reserve_value
        return blocked.model_copy(
            update={
                "variant_wedge": (
                    "The conservative outside-ownership reserve exceeds the consolidated "
                    "flat-case capacity at the current parent share price."
                ),
                "market_implied_assumption": (
                    f"The outside-ownership reserve of {reserve_value} USD exceeds the "
                    f"flat-case ownership capacity of {capacity} USD by {-remaining} USD."
                ),
                "preliminary_valuation": blocked.preliminary_valuation
                | {
                    "status": NONCONTROLLING_RESERVE_EXCEEDS_CAPACITY,
                    "method": "consolidated_enterprise_ownership_reserve_screen",
                    "limitation_type": "financial_eligibility",
                    "flat_case_consolidated_equity_value": str(flat_equity_value),
                    "noncontrolling_ownership_reserve": reserve,
                    "capacity_after_ownership_reserve": str(remaining),
                    "ranking_basis": (
                        "Blocked: the reserved outside-ownership claim leaves no flat-case "
                        "value above the parent market cap."
                    ),
                },
            }
        )
    return finding


def _reserved_ownership_finding(
    arguments: dict[str, Any], reserve: dict[str, Any], consolidated_equity_value: Decimal
) -> DetectorFinding:
    """Value the parent with the outside-ownership reserve deducted as a senior claim."""

    value = Decimal(reserve["value"])
    finding = reverse_expectations_finding(
        **(
            arguments
            | {
                "other_senior_claims": arguments["other_senior_claims"] + value,
                "enterprise_value": arguments["enterprise_value"] + value,
                "noncontrolling_ownership": None,
                "noncontrolling_reserve_basis": None,
                "quality_adjustments": (
                    *arguments["quality_adjustments"],
                    NONCONTROLLING_RESERVE_ADJUSTMENT,
                ),
            }
        )
    )
    preliminary = dict(finding.preliminary_valuation)
    scenario = dict(preliminary["valuation_contract"])
    scenario["source_assumption_snapshot"] = dict(scenario["source_assumption_snapshot"]) | {
        NONCONTROLLING_RESERVE_SNAPSHOT_KEY: json.dumps(reserve, sort_keys=True)
    }
    preliminary["valuation_contract"] = scenario
    return finding.model_copy(
        update={
            "economic_mechanism": (
                f"{finding.economic_mechanism} A conservative outside-ownership reserve is "
                "deducted as a senior claim before parent common-equity value."
            ),
            "preliminary_valuation": preliminary
            | {
                "noncontrolling_ownership": arguments["noncontrolling_ownership"],
                "noncontrolling_ownership_reserve": reserve,
                "flat_case_consolidated_equity_value": str(consolidated_equity_value),
                "other_senior_claims_excluding_ownership_reserve": str(
                    arguments["other_senior_claims"]
                ),
            },
        }
    )


def parent_earnings_finding(
    *,
    security_id: UUID,
    as_of: datetime,
    reference_price: Decimal,
    selected_shares: Decimal,
    cash: Decimal,
    debt: Decimal,
    other_senior_claims: Decimal,
    model: Any,
    selected_share_metric: FinancialMetric | None = None,
    equity_currency_translation: Any = None,
    evidence: tuple[EvidenceFinding, ...] = (),
    missing_core_evidence: tuple[str, ...] = (),
    maturity: DetectorMaturity = DetectorMaturity.EXPERIMENTAL,
) -> DetectorFinding:
    """Rank an authenticated earnings estimate without converting income into cash."""
    from quant_research.domain.financials import (
        CapitalStructure,
        DebtDefinition,
        ParentEarningsCapitalization,
        ShareSchedule,
        ValuationMethod,
        ValuationTarget,
    )
    from quant_research.processing.valuation import parent_earnings_equity_values

    typed_model = ParentEarningsCapitalization.model_validate(model)
    earnings = typed_model.earnings_bridge.output_metric

    def metric(name: str, value: Decimal, unit: MetricUnit) -> FinancialMetric:
        return earnings.model_copy(
            update={
                "metric_id": f"{security_id}:{name}",
                "metric_name": name,
                "value": value,
                "unit": unit,
                "currency": None if unit == MetricUnit.SHARES else "USD",
                "as_of": as_of,
                "period_type": PeriodType.INSTANT,
                "fiscal_period": "current",
                "status": MetricStatus.REPORTED,
                "source_metric_ids": (),
                "normalization_period": NormalizationPeriod.REPORTED,
                "cash_status": CashStatus.NOT_APPLICABLE,
                "leverage": LeverageStatus.NOT_APPLICABLE,
                "sbc_treatment": SBCTreatment.NOT_APPLICABLE,
                "share_count_definition": ShareCountDefinition.CURRENT_OUTSTANDING
                if unit == MetricUnit.SHARES
                else None,
            }
        )

    shares = selected_share_metric or metric("current_shares", selected_shares, MetricUnit.SHARES)
    if shares.value != selected_shares or shares.unit != MetricUnit.SHARES:
        raise ValueError("selected share source differs from the capital denominator")
    scenario = ValuationScenario(
        scenario_id=f"parent-earnings:{security_id}",
        version=1,
        as_of=as_of,
        reference_price=metric("reference_price", reference_price, MetricUnit.PER_SHARE),
        time_horizon="Modeled sustainable common earnings, no cash-flow forecast",
        method=ValuationMethod.BASE_DOWNSIDE_SCENARIO,
        target=ValuationTarget.EQUITY_VALUE,
        selected_cash_flow=earnings,
        share_schedule=ShareSchedule(
            current_shares=shares,
            projected_shares=shares.model_copy(
                update={
                    "share_count_definition": ShareCountDefinition.FIXED_CURRENT,
                    "assumption_label": (
                        "Current shares held fixed; recognized SBC retained in common earnings"
                    ),
                }
            ),
        ),
        capital_structure=CapitalStructure(
            gross_debt=metric("gross_debt", debt, MetricUnit.CURRENCY),
            cash=metric("cash", cash, MetricUnit.CURRENCY),
            other_senior_claims=metric(
                "other_senior_claims", other_senior_claims, MetricUnit.CURRENCY
            ),
            debt_definition=DebtDefinition.GROSS_DEBT,
        ),
        sbc_method=SBCMethod.OWNER_EARNINGS,
        explicit_forecast_years=0,
        parent_earnings_capitalization=typed_model,
        equity_currency_translation=equity_currency_translation,
        source_assumption_snapshot={
            "model": json.loads(typed_model.source_proof.location or "")["contract"],
            "base": "10x normalized ordinary-common earnings",
            "downside": "20% earnings stress at exact multiple 1/.14",
            "source_accounting_signals": json.dumps(
                [
                    {
                        "start": period["start"],
                        "end": period["end"],
                        "disclosures": period.get("accounting_signals", []),
                    }
                    for period in json.loads(typed_model.source_proof.location or "")["periods"]
                    if period.get("accounting_signals")
                ],
                sort_keys=True,
            ),
            "incidence": (
                "Noncash common income; interest, tax, depreciation and recognized SBC "
                "retained. No consolidated cash addition or second debt deduction."
            ),
            "risk": (
                "Declared modeled multiples are not cash-flow values, calibrated "
                "returns or guaranteed bounds; capitalized costs and earnings "
                "durability remain risks."
            ),
        },
    )
    base, downside = parent_earnings_equity_values(scenario)
    market_cap = reference_price * selected_shares
    translated_earnings = earnings.value * (
        scenario.equity_currency_translation.rate if scenario.equity_currency_translation else 1
    )
    implied_change = (market_cap + other_senior_claims) / (translated_earnings * Decimal(10)) - 1
    upside = max(float(base / market_cap - 1), 0)
    score = min(45 + min(max(float(-implied_change) * 200, 0), 30) + min(upside * 15, 20), 95)
    return DetectorFinding(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        security_id=security_id,
        as_of=as_of,
        origin_type=OpportunityOrigin.UNIVERSE_SCAN,
        variant_wedge=(
            "Source-attributed ordinary-common earnings support an explicitly "
            "modeled earnings-multiple comparison with the current common share "
            "price."
        ),
        market_implied_assumption=(
            f"At the declared 10x multiple, the current equity quote requires "
            f"earnings {implied_change:+.2%} versus normalized common earnings; "
            f"this is a model comparison, not a sourced forecast."
        ),
        economic_mechanism=(
            "Parent/common attribution excludes subsidiary outside ownership "
            "before capitalization. Recognized interest, tax, depreciation and SBC "
            "remain costs; identified gains are normalized once."
        ),
        preliminary_valuation={
            "method": "ordinary_common_earnings_capitalization",
            "status": "source_supported",
            "valuation_contract": scenario.model_dump(mode="json"),
            "cash_flow_bridges": [typed_model.earnings_bridge.model_dump(mode="json")],
            "base_equity_value": str(base),
            "downside_equity_value": str(downside),
            "expectations_gap_present": base > market_cap,
            "score_before_quality": score,
        },
        downside_mechanism=(
            "Common earnings deteriorate or the valuation multiple compresses; "
            "financing, contingent claims, participation and capitalized costs can "
            "impair realization."
        ),
        falsifiers=(
            "Normalized ordinary-common earnings decline more than 40%.",
            (
                "A refinancing, participation or contingent claim consumes modeled "
                "common-equity value."
            ),
        ),
        evidence=evidence,
        missing_core_evidence=missing_core_evidence,
        maturity_status=maturity,
        research_priority_score=score,
        calculation_version="reverse-expectations.v26",
    )
