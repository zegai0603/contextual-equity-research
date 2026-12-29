from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.payload_hash import hash_payload
from quant_research.processing.valuation import reward_risk_entry_ceiling

PORTFOLIO_RISK_STATE_VERSION = "portfolio-risk-state.v2"

UNWAIVABLE_FINANCIAL_GATES = {
    "incomplete_portfolio_nav",
    "invalid_base_downside_ordering",
    "missing_base_and_downside_values",
    "missing_current_common_equity_bridge",
    "missing_current_market_price_for_equity_bridge",
    "missing_typed_valuation_contract",
    "missing_valid_valuation_for_risk",
    "missing_valuation_role",
    "screen_diagnostic_not_underwritten_target",
    "stale_capital_structure_snapshot",
    "stale_current_review_price",
}
UNWAIVABLE_MATERIAL_EVIDENCE_GAPS = {
    "Current LTM owner-cash-flow bridge",
    "Current cash-interest add-back",
    "Source-bounded capital sensitivity for the selected valuation model",
    "Source verification for untagged restructuring/TRA cash incidence",
    "TRA cash-flow statement incidence and common-equity treatment",
    "Restructuring cash-flow incidence and recurrence",
    "Normalized owner cash flow when reported OCF diverges from earnings",
    "Complete economic-capex bridge",
    "Pro-forma acquisitions, commitments and other mandatory common-equity claims review",
    "Sourced projected dilution schedule for the selected SBC method",
}
POLICY_WAIVABLE_FAILURES = {"experimental_detector_below_historical_gate"}
POLICY_WAIVABLE_MATERIAL_EVIDENCE_GAPS = {
    "Source verification for untagged restructuring/TRA cash incidence",
    "Complete economic-capex bridge",
    "Pro-forma acquisitions, commitments and other mandatory common-equity claims review",
    "Sourced projected dilution schedule for the selected SBC method",
}

DECISION_SENSITIVITY_FAILURE_PREFIXES = (
    "invalid_decision_sensitivity:",
    "missing_bounded_decision_sensitivity:",
    "decision_sensitivity_crosses_entry_ceiling:",
)


def _decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


def portfolio_transaction_state_hash(data: PortfolioSnapshotInput) -> str:
    """Hash transaction-sensitive state without mark-to-market values."""

    return hash_payload(
        {
            "cash": _decimal_text(data.cash),
            "positions": sorted(
                (item.ticker.upper(), _decimal_text(item.quantity)) for item in data.positions
            ),
        }
    )


def portfolio_nav_complete(metadata: dict[str, Any]) -> bool:
    """Unresolved merger cash claims cannot support new investment capacity."""

    return metadata.get("monetary_nav_complete", True) is True and not metadata.get(
        "unresolved_stock_merger_claims"
    )


def portfolio_risk_state_hash(data: PortfolioSnapshotInput) -> str:
    """Hash every portfolio input that can change risk capacity."""

    return hash_payload(
        {
            "version": PORTFOLIO_RISK_STATE_VERSION,
            "monetary_nav_complete": portfolio_nav_complete(data.source_metadata),
            "nav": _decimal_text(data.nav),
            "cash": _decimal_text(data.cash),
            "positions": sorted(
                (
                    item.ticker.upper(),
                    _decimal_text(item.quantity),
                    _decimal_text(item.market_value),
                )
                for item in data.positions
            ),
        }
    )


def decision_sensitivity_contract(
    assumptions: dict[str, Any],
    *,
    unresolved_gaps: list[str],
    current_price: Decimal | None,
) -> tuple[dict[str, Any], list[str]]:
    """Normalize source-backed decision sensitivities without hiding unknown inputs.

    Discovery valuations remain available. This contract is only an approval gate for
    unresolved, policy-waivable evidence gaps that can change the entry decision.
    """

    raw_items = assumptions.get("decision_sensitivities", [])
    items = raw_items if isinstance(raw_items, list) else []
    by_gap = {
        str(item.get("gap")): item for item in items if isinstance(item, dict) and item.get("gap")
    }
    failures: list[str] = []
    scenarios: list[dict[str, Any]] = []
    covered_gaps: list[str] = []
    for gap in sorted(set(unresolved_gaps)):
        item = by_gap.get(gap)
        if item is None:
            failures.append(f"missing_bounded_decision_sensitivity:{gap}")
            scenarios.append(
                {
                    "gap": gap,
                    "status": "unknown",
                    "base_value_per_share": None,
                    "downside_value_per_share": None,
                    "derived_entry_ceiling": None,
                    "crosses_entry_ceiling": None,
                }
            )
            continue
        status = str(item.get("status") or "unknown")
        try:
            base_value = Decimal(str(item["base_value_per_share"]))
            downside_value = Decimal(str(item["downside_value_per_share"]))
        except (KeyError, InvalidOperation, TypeError, ValueError):
            base_value = None
            downside_value = None
        valid = (
            (
                status == "bounded"
                or (
                    status == "assumed_reserve"
                    and gap
                    == (
                        "Pro-forma acquisitions, commitments and other mandatory "
                        "common-equity claims review"
                    )
                    and isinstance(item.get("source_resolution"), dict)
                    and item["source_resolution"].get("status") == "assumed_reserve"
                    and item["source_resolution"]
                    == assumptions.get("common_equity_claims_resolution")
                )
            )
            and base_value is not None
            and downside_value is not None
            and base_value.is_finite()
            and downside_value.is_finite()
            and base_value > downside_value >= 0
        )
        if not valid:
            failures.append(f"invalid_decision_sensitivity:{gap}")
            scenarios.append(
                {
                    "gap": gap,
                    "status": status,
                    "base_value_per_share": (str(base_value) if base_value is not None else None),
                    "downside_value_per_share": (
                        str(downside_value) if downside_value is not None else None
                    ),
                    "derived_entry_ceiling": None,
                    "crosses_entry_ceiling": None,
                }
            )
            continue
        assert base_value is not None and downside_value is not None
        derived_ceiling = reward_risk_entry_ceiling(base_value, downside_value)
        crosses = (
            current_price is None
            or not current_price.is_finite()
            or current_price <= 0
            or current_price > derived_ceiling
        )
        if crosses:
            failures.append(f"decision_sensitivity_crosses_entry_ceiling:{gap}")
        else:
            covered_gaps.append(gap)
        scenarios.append(
            {
                "gap": gap,
                "status": status,
                "base_value_per_share": str(base_value),
                "downside_value_per_share": str(downside_value),
                "derived_entry_ceiling": str(derived_ceiling),
                "crosses_entry_ceiling": crosses,
            }
        )
    return (
        {
            "schema_version": "decision-sensitivity.v1",
            "required_gaps": sorted(set(unresolved_gaps)),
            "covered_gaps": covered_gaps,
            "missing_gaps": sorted(set(unresolved_gaps) - set(covered_gaps)),
            "current_review_price": str(current_price) if current_price is not None else None,
            "scenarios": scenarios,
        },
        failures,
    )


def policy_waiver_rationale(
    failure: str, decision_sensitivity: dict[str, Any] | None = None
) -> str | None:
    """Return the recorded paper-policy rationale for an explicitly waivable gate."""

    if failure in POLICY_WAIVABLE_FAILURES:
        return (
            "Detector immaturity is isolated to Alpaca Paper with the experimental position "
            "and scenario-loss caps."
        )
    if failure.startswith("unresolved_core_evidence:"):
        gap = failure.removeprefix("unresolved_core_evidence:")
        covered = set((decision_sensitivity or {}).get("covered_gaps", []))
        if gap in POLICY_WAIVABLE_MATERIAL_EVIDENCE_GAPS and gap in covered:
            return (
                "The unresolved input remains explicit and is covered by a versioned source-backed "
                "sensitivity that does not cross the entry ceiling; the paper-only policy applies "
                "a 75% notional reduction and requires re-underwriting when evidence changes."
            )
    return None


def policy_uncertainty_multiplier(
    failures: list[str],
    decision_sensitivity: dict[str, Any] | None = None,
    *,
    treasury_cash_yield_fallback: bool = False,
    untagged_cash_interest: bool = False,
    ppe_only_capex_reserve: bool = False,
    noncontrolling_ownership_reserve: bool = False,
) -> Decimal:
    """Quarter size, once, for waived evidence gaps or a tolerated valuation assumption.

    The assumptions are a cash-yield treasury-income haircut, a zero interest add-back
    for reported debt without a cash-interest tag, an assumed capex reserve beside
    PP&E-only capex, and an assumed outside-ownership reserve deducted as a senior claim.
    Several reasons never compound.
    """
    unresolved_policy_gaps = [
        failure
        for failure in failures
        if failure.startswith("unresolved_core_evidence:")
        and policy_waiver_rationale(failure, decision_sensitivity) is not None
    ]
    return (
        Decimal("0.25")
        if unresolved_policy_gaps
        or treasury_cash_yield_fallback
        or untagged_cash_interest
        or ppe_only_capex_reserve
        or noncontrolling_ownership_reserve
        else Decimal("1")
    )


def unwaivable_financial_failures(
    failures: list[str],
    *,
    policy: bool,
    decision_sensitivity: dict[str, Any] | None = None,
) -> list[str]:
    return [
        failure
        for failure in failures
        if failure in UNWAIVABLE_FINANCIAL_GATES
        or failure.startswith(DECISION_SENSITIVITY_FAILURE_PREFIXES)
        or failure.startswith("unreconciled_material_figure:")
        or (
            failure.startswith("unresolved_core_evidence:")
            and failure.removeprefix("unresolved_core_evidence:")
            in UNWAIVABLE_MATERIAL_EVIDENCE_GAPS
            and not (policy and policy_waiver_rationale(failure, decision_sensitivity) is not None)
        )
    ]
