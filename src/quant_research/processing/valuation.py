from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from quant_research.domain.financials import (
    AssumptionChange,
    AssumptionDifferenceReport,
    CashFlowAdjustment,
    CashFlowBridge,
    FinancialMetric,
    FirstYearConvention,
    ReverseDCFResult,
    ReverseDCFSensitivity,
    ValuationScenario,
    ValuationTarget,
)

ZERO = Decimal("0")
ONE = Decimal("1")


class ReverseDCFOutOfBoundsError(ValueError):
    """The observed value cannot be reproduced within the approved growth range."""


def equity_value_from_bridge(
    enterprise_value: Decimal,
    cash: Decimal,
    debt: Decimal,
    other_senior_claims: Decimal = ZERO,
    contingent_asset_value: Decimal = ZERO,
) -> Decimal:
    return enterprise_value + cash + contingent_asset_value - debt - other_senior_claims


def discounted_cash_flow_value(
    starting_cash_flow: Decimal,
    annual_growth: Decimal,
    years: int,
    discount_rate: Decimal,
    terminal_growth: Decimal,
    first_year_convention: FirstYearConvention = FirstYearConvention.GROW_THEN_DISCOUNT,
    terminal_starting_cash_flow: Decimal | None = None,
) -> Decimal:
    if years < 1:
        raise ValueError("years must be positive")
    if discount_rate <= terminal_growth:
        raise ValueError("discount_rate must exceed terminal_growth")
    if annual_growth <= -ONE or terminal_growth <= -ONE:
        raise ValueError("cash-flow growth rates must exceed minus one")
    if starting_cash_flow <= ZERO:
        raise ValueError("starting_cash_flow must be positive")
    if terminal_starting_cash_flow is None:
        terminal_starting_cash_flow = starting_cash_flow
    if terminal_starting_cash_flow <= ZERO:
        raise ValueError("terminal_starting_cash_flow must be positive")
    value = ZERO
    cash_flow = starting_cash_flow
    for year in range(1, years + 1):
        if year > 1 or first_year_convention == FirstYearConvention.GROW_THEN_DISCOUNT:
            cash_flow *= ONE + annual_growth
        value += cash_flow / ((ONE + discount_rate) ** year)
    growth_steps = (
        years if first_year_convention == FirstYearConvention.GROW_THEN_DISCOUNT else years - 1
    )
    terminal_anchor = terminal_starting_cash_flow * ((ONE + annual_growth) ** growth_steps)
    terminal = terminal_anchor * (ONE + terminal_growth) / (discount_rate - terminal_growth)
    return value + terminal / ((ONE + discount_rate) ** years)


def solve_implied_growth(
    observed_equity_value: Decimal,
    starting_owner_cash_flow: Decimal,
    years: int = 5,
    discount_rate: Decimal = Decimal("0.10"),
    terminal_growth: Decimal = Decimal("0.02"),
    lower_bound: Decimal = Decimal("-0.60"),
    upper_bound: Decimal = Decimal("0.40"),
    iterations: int = 100,
    first_year_convention: FirstYearConvention = FirstYearConvention.GROW_THEN_DISCOUNT,
    terminal_starting_cash_flow: Decimal | None = None,
) -> Decimal:
    if observed_equity_value <= ZERO:
        raise ValueError("observed_equity_value must be positive")
    low, high = lower_bound, upper_bound
    low_value = discounted_cash_flow_value(
        starting_owner_cash_flow,
        low,
        years,
        discount_rate,
        terminal_growth,
        first_year_convention,
        terminal_starting_cash_flow,
    )
    high_value = discounted_cash_flow_value(
        starting_owner_cash_flow,
        high,
        years,
        discount_rate,
        terminal_growth,
        first_year_convention,
        terminal_starting_cash_flow,
    )
    if not low_value <= observed_equity_value <= high_value:
        raise ReverseDCFOutOfBoundsError(
            "observed value is outside the configured reverse-DCF growth bounds; "
            "do not publish a clamped implied growth rate"
        )
    for _ in range(iterations):
        midpoint = (low + high) / 2
        value = discounted_cash_flow_value(
            starting_owner_cash_flow,
            midpoint,
            years,
            discount_rate,
            terminal_growth,
            first_year_convention,
            terminal_starting_cash_flow,
        )
        if value < observed_equity_value:
            low = midpoint
        else:
            high = midpoint
    return (low + high) / 2


def reconcile_cash_flow(
    *,
    bridge_id: str,
    starting_metric: FinancialMetric,
    source_metrics: tuple[FinancialMetric, ...],
    adjustments: tuple[CashFlowAdjustment, ...],
    output_metric: FinancialMetric,
) -> CashFlowBridge:
    """Create a sign-explicit, source-linked bridge and fail if it does not tie."""

    return CashFlowBridge(
        bridge_id=bridge_id,
        starting_metric=starting_metric,
        source_metrics=source_metrics,
        adjustments=adjustments,
        output_metric=output_metric,
    )


def market_cap(price: FinancialMetric, shares: FinancialMetric) -> Decimal:
    if price.value <= ZERO or shares.value <= ZERO:
        raise ValueError("price and selected shares must be positive")
    return price.value * shares.value


def enterprise_value(scenario: ValuationScenario) -> Decimal:
    claims = scenario.capital_structure.other_senior_claims
    return (
        market_cap(scenario.reference_price, scenario.share_schedule.current_shares)
        + scenario.capital_structure.gross_debt.value
        + (claims.value if claims is not None else ZERO)
        - scenario.capital_structure.cash.value
    )


def target_equity_value(target_enterprise_value: Decimal, scenario: ValuationScenario) -> Decimal:
    claims = scenario.capital_structure.other_senior_claims
    return (
        target_enterprise_value
        - scenario.capital_structure.gross_debt.value
        - (claims.value if claims is not None else ZERO)
        + scenario.capital_structure.cash.value
    )


def per_share_value(equity_value: Decimal, future_shares: FinancialMetric) -> Decimal:
    if future_shares.value <= ZERO:
        raise ValueError("future share count must be positive")
    return equity_value / future_shares.value


def parent_earnings_equity_values(scenario: ValuationScenario) -> tuple[Decimal, Decimal]:
    """Modeled common earnings values; financing costs are already in net income."""

    model = scenario.parent_earnings_capitalization
    if model is None:
        raise ValueError("parent earnings values require the typed earnings contract")
    earnings = model.earnings_bridge.output_metric.value
    claims = scenario.capital_structure.other_senior_claims
    additional = claims.value if claims is not None else ZERO
    rate = (
        scenario.equity_currency_translation.rate if scenario.equity_currency_translation else ONE
    )
    values = (
        earnings * model.base_multiple * rate - additional,
        earnings
        * (ONE - model.downside_earnings_stress)
        / model.downside_capitalization_rate
        * rate
        - additional,
    )
    if not all(value.is_finite() for value in values):
        raise ValueError("parent earnings estimates require finite common values")
    if (
        "reported-thousands-conservative-share-bound.v1"
        in scenario.share_schedule.current_shares.validation_flags
        and min(values) <= 0
    ):
        raise ValueError("assumed upper share endpoint requires positive common equity values")
    return values


def _observed_target_value(scenario: ValuationScenario) -> Decimal:
    if scenario.target == ValuationTarget.ENTERPRISE_VALUE:
        return enterprise_value(scenario)
    return market_cap(scenario.reference_price, scenario.share_schedule.current_shares)


def run_reverse_dcf(
    scenario: ValuationScenario,
    *,
    alternative_cash_flows: tuple[FinancialMetric, ...] = (),
    discount_rates: tuple[Decimal, ...] = (
        Decimal("0.08"),
        Decimal("0.10"),
        Decimal("0.12"),
    ),
    terminal_growth_rates: tuple[Decimal, ...] = (Decimal("0"), Decimal("0.02")),
    tolerance: Decimal = Decimal("0.000001"),
) -> ReverseDCFResult:
    if scenario.method.value != "reverse_dcf":
        raise ValueError("run_reverse_dcf requires a reverse-DCF scenario")
    assert scenario.discount_rate is not None
    assert scenario.terminal_growth is not None
    assert scenario.first_year_convention is not None
    observed = _observed_target_value(scenario)
    assert scenario.cash_flow_periods is not None
    terminal_cash_flow = scenario.cash_flow_periods.terminal_cash.value
    implied_growth = solve_implied_growth(
        observed,
        scenario.selected_cash_flow.value,
        years=scenario.explicit_forecast_years,
        discount_rate=scenario.discount_rate,
        terminal_growth=scenario.terminal_growth,
        first_year_convention=scenario.first_year_convention,
        terminal_starting_cash_flow=terminal_cash_flow,
    )
    reproduced = discounted_cash_flow_value(
        scenario.selected_cash_flow.value,
        implied_growth,
        scenario.explicit_forecast_years,
        scenario.discount_rate,
        scenario.terminal_growth,
        scenario.first_year_convention,
        terminal_cash_flow,
    )
    error = abs(reproduced - observed)
    allowed_error = max(abs(observed) * tolerance, tolerance)
    if error > allowed_error:
        raise ValueError(
            f"reverse DCF failed to reproduce observed value: error {error} > {allowed_error}"
        )

    sensitivity: list[ReverseDCFSensitivity] = []
    cash_flows = (scenario.selected_cash_flow,) + alternative_cash_flows
    seen: set[tuple[str, Decimal, Decimal]] = set()
    for cash_flow in cash_flows:
        if cash_flow.capital_claim != scenario.selected_cash_flow.capital_claim or (
            cash_flow.leverage != scenario.selected_cash_flow.leverage
        ):
            raise ValueError(
                "reverse-DCF cash-definition sensitivities must match the target claim"
            )
        for discount_rate in discount_rates:
            for terminal_growth in terminal_growth_rates:
                if terminal_growth >= discount_rate:
                    raise ValueError("sensitivity terminal growth must be below discount rate")
                key = (cash_flow.metric_id, discount_rate, terminal_growth)
                if key in seen:
                    continue
                seen.add(key)
                solved = solve_implied_growth(
                    observed,
                    cash_flow.value,
                    years=scenario.explicit_forecast_years,
                    discount_rate=discount_rate,
                    terminal_growth=terminal_growth,
                    first_year_convention=scenario.first_year_convention,
                    terminal_starting_cash_flow=(
                        terminal_cash_flow
                        if cash_flow.metric_id == scenario.selected_cash_flow.metric_id
                        else cash_flow.value
                    ),
                )
                rerun = discounted_cash_flow_value(
                    cash_flow.value,
                    solved,
                    scenario.explicit_forecast_years,
                    discount_rate,
                    terminal_growth,
                    scenario.first_year_convention,
                    (
                        terminal_cash_flow
                        if cash_flow.metric_id == scenario.selected_cash_flow.metric_id
                        else cash_flow.value
                    ),
                )
                sensitivity.append(
                    ReverseDCFSensitivity(
                        cash_flow_metric_id=cash_flow.metric_id,
                        discount_rate=discount_rate,
                        terminal_growth=terminal_growth,
                        implied_growth=solved,
                        reproduced_value=rerun,
                        reproduction_error=abs(rerun - observed),
                    )
                )
    return ReverseDCFResult(
        scenario_id=scenario.scenario_id,
        scenario_version=scenario.version,
        target=scenario.target,
        observed_value=observed,
        starting_cash_flow_metric_id=scenario.selected_cash_flow.metric_id,
        first_year_convention=scenario.first_year_convention,
        explicit_forecast_years=scenario.explicit_forecast_years,
        discount_rate=scenario.discount_rate,
        terminal_growth=scenario.terminal_growth,
        implied_growth=implied_growth,
        reproduced_value=reproduced,
        reproduction_error=error,
        tolerance=allowed_error,
        sensitivity=tuple(sensitivity),
    )


def assumption_difference_report(
    previous: ValuationScenario, current: ValuationScenario
) -> AssumptionDifferenceReport:
    if previous.scenario_id != current.scenario_id:
        raise ValueError("cannot diff scenarios with different scenario IDs")
    if current.version <= previous.version:
        raise ValueError("scenario versions must increase")
    return assumption_payload_difference_report(
        scenario_id=current.scenario_id,
        previous_version=previous.version,
        current_version=current.version,
        previous=previous.model_dump(mode="json"),
        current=current.model_dump(mode="json"),
    )


def assumption_payload_difference_report(
    *,
    scenario_id: str,
    previous_version: int,
    current_version: int,
    previous: dict[str, Any],
    current: dict[str, Any],
) -> AssumptionDifferenceReport:
    if current_version <= previous_version:
        raise ValueError("scenario versions must increase")
    changes: list[AssumptionChange] = []

    def compare(path: str, old: Any, new: Any) -> None:
        if isinstance(old, dict) and isinstance(new, dict):
            for key in sorted(old.keys() | new.keys()):
                compare(f"{path}.{key}" if path else key, old.get(key), new.get(key))
            return
        if old != new:
            changes.append(AssumptionChange(field=path, previous=old, current=new))

    compare("", previous, current)
    return AssumptionDifferenceReport(
        scenario_id=scenario_id,
        previous_version=previous_version,
        current_version=current_version,
        changes=tuple(changes),
    )


def reward_risk_entry_ceiling(
    base_value: Decimal, downside_value: Decimal, required_reward_risk: Decimal = Decimal("2")
) -> Decimal:
    if required_reward_risk <= ZERO:
        raise ValueError("required_reward_risk must be positive")
    if base_value <= downside_value:
        raise ValueError("base_value must exceed downside_value")
    return (base_value + required_reward_risk * downside_value) / (ONE + required_reward_risk)


@dataclass(frozen=True)
class PositionSizingResult:
    maximum_notional: Decimal
    binding_constraint: str
    capacities: dict[str, Decimal]


@dataclass(frozen=True)
class RiskPolicy:
    calculation_version: str
    mature_position_cap: Decimal
    experimental_position_cap: Decimal
    mature_loss_budget: Decimal
    experimental_loss_budget: Decimal
    sector_cap: Decimal
    daily_adv_participation: Decimal
    exit_days: int
    required_reward_risk: Decimal

    def size_position(
        self,
        *,
        nav: Decimal,
        cash: Decimal,
        downside_fraction: Decimal,
        average_daily_dollar_volume: Decimal,
        sector_exposure: Decimal,
        experimental: bool,
    ) -> PositionSizingResult:
        if nav <= ZERO:
            raise ValueError("nav must be positive")
        if not ZERO < downside_fraction <= ONE:
            raise ValueError("downside_fraction must be between zero and one")
        position_cap = nav * (
            self.experimental_position_cap if experimental else self.mature_position_cap
        )
        loss_budget = nav * (
            self.experimental_loss_budget if experimental else self.mature_loss_budget
        )
        sector_headroom = max(nav * self.sector_cap - sector_exposure, ZERO)
        capacities = {
            "position_cap": position_cap,
            "loss_budget": loss_budget / downside_fraction,
            "liquidity": (
                max(average_daily_dollar_volume, ZERO)
                * self.daily_adv_participation
                * self.exit_days
            ),
            "sector_headroom": sector_headroom,
            "available_cash": max(cash, ZERO),
        }
        binding = min(capacities, key=capacities.__getitem__)
        return PositionSizingResult(capacities[binding], binding, capacities)

    def constraint_metadata(self) -> dict[str, str | int]:
        return {
            "position_cap_mature": str(self.mature_position_cap),
            "position_cap_experimental": str(self.experimental_position_cap),
            "loss_budget_mature": str(self.mature_loss_budget),
            "loss_budget_experimental": str(self.experimental_loss_budget),
            "daily_adv_participation": str(self.daily_adv_participation),
            "exit_days": self.exit_days,
            "sector_cap": str(self.sector_cap),
            "required_reward_risk": str(self.required_reward_risk),
        }


MODERATE_RISK_POLICY = RiskPolicy(
    calculation_version="moderate-risk-policy.v3",
    mature_position_cap=Decimal("0.05"),
    experimental_position_cap=Decimal("0.025"),
    mature_loss_budget=Decimal("0.01"),
    experimental_loss_budget=Decimal("0.005"),
    sector_cap=Decimal("0.25"),
    daily_adv_participation=Decimal("0.15"),
    exit_days=3,
    required_reward_risk=Decimal("2.0"),
)
