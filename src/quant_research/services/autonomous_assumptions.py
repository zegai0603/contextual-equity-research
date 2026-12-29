from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    Candidate,
    EvidenceItem,
    Security,
    ValuationRun,
)
from quant_research.domain.enums import EVENT_DETECTOR_TYPES, DetectorType
from quant_research.domain.falsifiers import (
    INTRINSIC_DOWNSIDE_MONITORING,
    automatic_monitoring_policy,
    executable_falsifiers,
    underwritten_falsifiers,
)
from quant_research.domain.financials import (
    CapitalClaim,
    CashFlowBridge,
    CashStatus,
    DCFCalculationLineage,
    FinancialMetric,
    GAAPStatus,
    LeverageStatus,
    MetricStatus,
    NormalizationPeriod,
    PeriodType,
    SBCTreatment,
    SourceReference,
    TargetPriceContract,
    ValuationMethod,
    ValuationScenario,
    ValuationTarget,
)
from quant_research.processing.noncontrolling_reserve import (
    NONCONTROLLING_RESERVE_EXCEEDS_CAPACITY,
    NONCONTROLLING_RESERVE_SNAPSHOT_KEY,
)
from quant_research.processing.reverse_expectations import REVERSE_EXPECTATIONS_BASE_GROWTH
from quant_research.processing.valuation import (
    MODERATE_RISK_POLICY,
    discounted_cash_flow_value,
    parent_earnings_equity_values,
    per_share_value,
    solve_implied_growth,
    target_equity_value,
)
from quant_research.services.evaluation import resolved_core_evidence_gaps
from quant_research.services.event_underwriting import event_underwritten_research_assumptions
from quant_research.services.market_calendar import market_data_is_current
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_policy import decision_sensitivity_contract
from quant_research.services.sec_obligation_resolution import (
    CLAIMS_GAP,
    candidate_claims_resolution,
    convertible_conversion_blockers,
)


def _policy_equity_value_metric(
    source: FinancialMetric,
    *,
    metric_id: str,
    metric_name: str,
    value: Decimal,
    assumption_label: str,
    currency: str | None,
) -> FinancialMetric:
    return source.model_copy(
        update={
            "metric_id": metric_id,
            "metric_name": metric_name,
            "value": value,
            "currency": currency,
            "fiscal_period": "paper_policy_scenario",
            "period_type": PeriodType.FORECAST,
            "status": MetricStatus.ASSUMED,
            "gaap_status": GAAPStatus.NOT_APPLICABLE,
            "capital_claim": CapitalClaim.EQUITY,
            "leverage": LeverageStatus.LEVERED,
            "cash_status": CashStatus.NOT_APPLICABLE,
            "sbc_treatment": SBCTreatment.NOT_APPLICABLE,
            "normalization_period": NormalizationPeriod.REPORTED,
            "assumption_label": assumption_label,
        }
    )


def ownership_reserve_value(scenario: ValuationScenario) -> Decimal:
    """The outside-ownership reserve a screen scenario deducts as a senior claim, or zero."""
    raw = scenario.source_assumption_snapshot.get(NONCONTROLLING_RESERVE_SNAPSHOT_KEY)
    return Decimal(str(json.loads(raw)["value"])) if isinstance(raw, str) else Decimal("0")


def _ownership_reserve_applied(preliminary: dict[str, Any]) -> bool:
    return isinstance(preliminary.get("noncontrolling_ownership_reserve"), dict) and not str(
        preliminary.get("status", "")
    ).startswith("blocked_")


def _reverse_policy_inputs(
    candidate: Candidate,
    claims_resolution: dict[str, Any] | None = None,
) -> tuple[ValuationScenario, CashFlowBridge]:
    preliminary = (candidate.research_priority or {}).get("preliminary_valuation")
    if not isinstance(preliminary, dict):
        raise ResearchReadinessError("deterministic policy requires structured valuation inputs")
    raw_scenario = preliminary.get("valuation_contract")
    raw_bridges = preliminary.get("cash_flow_bridges")
    if not isinstance(raw_scenario, dict) or not isinstance(raw_bridges, list):
        raise ResearchReadinessError("deterministic policy requires a reverse-DCF contract")
    reverse_scenario = ValuationScenario.model_validate(raw_scenario)
    owner_bridge = (
        reverse_scenario.parent_earnings_capitalization.earnings_bridge
        if reverse_scenario.parent_earnings_capitalization is not None
        else next(
            (
                CashFlowBridge.model_validate(item)
                for item in raw_bridges
                if isinstance(item, dict)
                and isinstance(item.get("output_metric"), dict)
                and item["output_metric"].get("capital_claim") == CapitalClaim.EQUITY.value
                and (
                    reverse_scenario.sbc_method.value != "owner_earnings"
                    or item["output_metric"].get("sbc_treatment")
                    == SBCTreatment.ECONOMIC_DEDUCTION.value
                )
            ),
            None,
        )
    )
    if owner_bridge is None:
        raise ResearchReadinessError("deterministic policy requires a reconciled owner-cash bridge")
    if claims_resolution is not None and claims_resolution.get("status") == "bounded":
        original = reverse_scenario.capital_structure.other_senior_claims
        # The only senior claim the screen may already carry is its outside-ownership reserve.
        reserved = ownership_reserve_value(reverse_scenario)
        if original is None or original.value != reserved:
            raise ResearchReadinessError(
                "additional obligations overlap unreconciled existing senior claims"
            )
        obligations = claims_resolution["obligations"]
        additional = Decimal(claims_resolution["upper_bound"])
        metric = original.model_copy(
            update={
                "metric_id": f"{original.metric_id}:source-cash-obligations",
                "value": reserved + additional,
                "status": MetricStatus.ASSUMED,
                "source": SourceReference(
                    document=", ".join(item["document_id"] for item in obligations),
                    location="; ".join(
                        f"{item['evidence_start']}:{item['evidence_end']}" for item in obligations
                    ),
                ),
                "assumption_label": (
                    "Full undiscounted remaining cash maximum paid immediately; no tax benefit"
                ),
            }
        )
        reverse_scenario = reverse_scenario.model_copy(
            update={
                "capital_structure": reverse_scenario.capital_structure.model_copy(
                    update={"other_senior_claims": metric}
                ),
                "source_assumption_snapshot": reverse_scenario.source_assumption_snapshot
                | {
                    "additional_cash_obligations": str(additional),
                    "claims_incidence": (
                        "Other liabilities; financing payments; no OCF or debt double deduction"
                    ),
                    "claims_manifest_hash": str(claims_resolution["manifest_hash"]),
                },
            }
        )
    return reverse_scenario, owner_bridge


def _policy_equity_values(
    reverse_scenario: ValuationScenario,
    security: Security,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, datetime]:
    if reverse_scenario.parent_earnings_capitalization is not None:
        if security.last_price is None or security.market_data_as_of is None:
            raise ResearchReadinessError("deterministic policy requires a current price snapshot")
        base, downside = parent_earnings_equity_values(reverse_scenario)
        if base <= 0 or downside <= 0:
            raise ResearchReadinessError(
                "earnings capitalization does not leave a positive common-equity downside"
            )
        return (
            Decimal("0"),
            Decimal("-0.20"),
            base,
            downside,
            security.last_price,
            security.market_data_as_of,
        )
    if (
        reverse_scenario.method != ValuationMethod.REVERSE_DCF
        or reverse_scenario.target != ValuationTarget.ENTERPRISE_VALUE
        or reverse_scenario.cash_flow_periods is None
        or reverse_scenario.discount_rate is None
        or reverse_scenario.terminal_growth is None
        or reverse_scenario.first_year_convention is None
    ):
        raise ResearchReadinessError("deterministic policy supports reverse-enterprise DCF only")
    if security.last_price is None or security.market_data_as_of is None:
        raise ResearchReadinessError("deterministic policy requires a current price snapshot")

    claims_metric = reverse_scenario.capital_structure.other_senior_claims
    claims = claims_metric.value if claims_metric is not None else Decimal("0")
    observed_enterprise_value = (
        security.last_price * reverse_scenario.share_schedule.current_shares.value
        + reverse_scenario.capital_structure.gross_debt.value
        + claims
        - reverse_scenario.capital_structure.cash.value
    )
    if observed_enterprise_value <= 0:
        raise ResearchReadinessError("deterministic policy requires positive enterprise value")

    cash_flow = reverse_scenario.selected_cash_flow.value
    terminal_cash_flow = reverse_scenario.cash_flow_periods.terminal_cash.value
    implied_growth = solve_implied_growth(
        observed_enterprise_value,
        cash_flow,
        years=reverse_scenario.explicit_forecast_years,
        discount_rate=reverse_scenario.discount_rate,
        terminal_growth=reverse_scenario.terminal_growth,
        first_year_convention=reverse_scenario.first_year_convention,
        terminal_starting_cash_flow=terminal_cash_flow,
    )
    downside_growth = max(
        min(implied_growth - Decimal("0.10"), Decimal("-0.10")),
        Decimal("-0.60"),
    )
    enterprise_values = (
        discounted_cash_flow_value(
            cash_flow,
            growth,
            reverse_scenario.explicit_forecast_years,
            reverse_scenario.discount_rate,
            reverse_scenario.terminal_growth,
            reverse_scenario.first_year_convention,
            terminal_cash_flow,
        )
        for growth in (REVERSE_EXPECTATIONS_BASE_GROWTH, downside_growth)
    )
    base_equity_value, downside_equity_value = (
        target_equity_value(enterprise_value, reverse_scenario)
        for enterprise_value in enterprise_values
    )
    if downside_equity_value <= 0 or base_equity_value <= downside_equity_value:
        raise ResearchReadinessError(
            "deterministic stress does not leave a bounded positive common-equity downside"
        )
    return (
        implied_growth,
        downside_growth,
        base_equity_value,
        downside_equity_value,
        security.last_price,
        security.market_data_as_of,
    )


def _policy_scenario(
    reverse_scenario: ValuationScenario,
    owner_bridge: CashFlowBridge,
) -> ValuationScenario:
    if reverse_scenario.parent_earnings_capitalization is not None:
        return reverse_scenario.model_copy(
            update={
                "scenario_id": f"{reverse_scenario.scenario_id}:paper-policy",
                "version": max(
                    reverse_scenario.version,
                    aware_datetime(reverse_scenario.as_of).date().toordinal(),
                ),
            }
        )
    return reverse_scenario.model_copy(
        update={
            "scenario_id": f"{reverse_scenario.scenario_id}:paper-policy",
            "version": max(
                reverse_scenario.version,
                aware_datetime(reverse_scenario.as_of).date().toordinal(),
            ),
            "time_horizon": "five-year deterministic paper-policy base/downside",
            "method": ValuationMethod.BASE_DOWNSIDE_SCENARIO,
            "target": ValuationTarget.EQUITY_VALUE,
            "selected_cash_flow": owner_bridge.output_metric,
            "discount_rate": None,
            "explicit_forecast_years": 0,
            "terminal_growth": None,
            "first_year_convention": None,
            "cash_flow_periods": None,
            "source_assumption_snapshot": reverse_scenario.source_assumption_snapshot
            | {
                "policy_base": "Flat normalized unlevered cash flow",
                "policy_downside": (
                    "The more conservative of ten percentage points below the current "
                    "market-implied rate and a ten-percent annual cash-flow decline"
                ),
            },
        }
    )


def deterministic_research_assumptions(
    candidate: Candidate,
    security: Security,
    *,
    claims_resolution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert a validated reverse-DCF screen into a conservative paper-policy packet."""

    reverse_scenario, owner_bridge = _reverse_policy_inputs(candidate, claims_resolution)
    (
        implied_growth,
        downside_growth,
        base_equity_value,
        downside_equity_value,
        last_price,
        market_data_as_of,
    ) = _policy_equity_values(reverse_scenario, security)
    calculation_scenario = reverse_scenario.model_copy(
        update={
            "as_of": (
                reverse_scenario.as_of
                if reverse_scenario.parent_earnings_capitalization is not None
                else market_data_as_of
            ),
            "reference_price": reverse_scenario.reference_price.model_copy(
                update={"value": last_price, "as_of": market_data_as_of}
            ),
        }
    )
    policy_scenario = _policy_scenario(
        calculation_scenario,
        owner_bridge,
    )
    contract = TargetPriceContract(
        scenario=policy_scenario,
        base_equity_value=_policy_equity_value_metric(
            owner_bridge.output_metric,
            metric_id=f"{candidate.id}:paper-policy-base-equity",
            metric_name="paper_policy_base_equity_value",
            value=base_equity_value,
            currency=policy_scenario.reference_price.currency,
            assumption_label=(
                "10x normalized ordinary-common earnings; modeled noncash equity estimate"
                if policy_scenario.parent_earnings_capitalization
                else "Flat normalized cash flow under the recorded DCF assumptions"
            ),
        ),
        downside_equity_value=_policy_equity_value_metric(
            owner_bridge.output_metric,
            metric_id=f"{candidate.id}:paper-policy-downside-equity",
            metric_name="paper_policy_downside_equity_value",
            value=downside_equity_value,
            currency=policy_scenario.reference_price.currency,
            assumption_label=(
                (
                    "20% common earnings stress at declared multiple1/.14; modeled noncash "
                    "equity estimate"
                )
                if policy_scenario.parent_earnings_capitalization
                else (
                    "Normalized cash-flow growth stressed ten percentage points below the "
                    "market-implied rate"
                )
            ),
        ),
        dcf_calculation_lineage=None
        if policy_scenario.parent_earnings_capitalization
        else DCFCalculationLineage(
            scenario=calculation_scenario,
            base_growth=REVERSE_EXPECTATIONS_BASE_GROWTH,
            downside_growth=downside_growth,
        ),
    )
    earnings_sensitivities = {}
    if policy_scenario.parent_earnings_capitalization is not None:
        translation = policy_scenario.equity_currency_translation
        fx_rate = translation.rate if translation else Decimal(1)
        earnings = policy_scenario.selected_cash_flow.value * fx_rate
        claims = policy_scenario.capital_structure.other_senior_claims
        shares = policy_scenario.share_schedule.projected_shares.value
        earnings_sensitivities = {
            "model": json.loads(
                policy_scenario.parent_earnings_capitalization.source_proof.location or "{}"
            )["contract"],
            "native_earnings_currency": policy_scenario.selected_cash_flow.currency,
            "equity_currency": policy_scenario.reference_price.currency,
            "source_accounting_signals": policy_scenario.source_assumption_snapshot.get(
                "source_accounting_signals", "[]"
            ),
            "receivables_program_incidence": policy_scenario.source_assumption_snapshot.get(
                "receivables_program_incidence", "{}"
            ),
            "cost_recognition": (
                "Recognized interest, tax, depreciation and SBC retained with no addbacks. "
                "Source capitalized costs are sustainability/refinancing risks; annual "
                "disclosures are not LTM cash costs or bounds. Earnings stresses below "
                "include possible future recognition or impairment, without invented costs."
            ),
            "interpretation": (
                "Declared modeled earnings/multiple sensitivities, not cash flow, "
                "calibrated returns or guaranteed bounds"
            ),
            "earnings_multiple_grid": [
                {
                    "earnings_stress": str(shock),
                    "capitalization_rate": str(rate),
                    "multiple": str(Decimal(1) / rate),
                    "equity_value": str(
                        earnings * (1 - shock) / rate - (claims.value if claims else 0)
                    ),
                    "per_current_share": str(
                        (earnings * (1 - shock) / rate - (claims.value if claims else 0)) / shares
                    ),
                }
                for shock in (Decimal(0), Decimal(".20"), Decimal(".40"))
                for rate in (Decimal(".08"), Decimal(".10"), Decimal(".12"), Decimal(".14"))
            ],
        }
        if translation is not None:
            earnings_sensitivities["currency_translation"] = {
                "receipt": translation.model_dump(mode="json"),
                "interpretation": (
                    "Declared 10% translation shocks around the observed reference rate; "
                    "not exchange-rate forecasts or bounds. Native earnings remain unchanged."
                ),
                "base_equity_grid": [
                    {
                        "translation_change": str(change),
                        "usd_per_eur": str(fx_rate * (1 + change)),
                        "equity_value": str(
                            earnings * (1 + change) / Decimal(".10")
                            - (claims.value if claims else 0)
                        ),
                    }
                    for change in (Decimal("-.10"), Decimal(0), Decimal(".10"))
                ],
            }
    evidence_deadline = candidate.expires_at or utc_now() + timedelta(days=7)
    return {
        "valuation_role": "screen_diagnostic",
        "catalyst_or_evidence_window": (
            f"Re-underwrite on new primary evidence or by "
            f"{aware_datetime(evidence_deadline).date()}"
        ),
        "evidence_deadline_at": aware_datetime(evidence_deadline).isoformat(),
        "valuation_contract": contract.model_dump(mode="json"),
        "sensitivities": earnings_sensitivities
        or {
            "base_growth": str(REVERSE_EXPECTATIONS_BASE_GROWTH),
            "market_implied_growth": str(implied_growth),
            "downside_growth": str(downside_growth),
            "downside_stress_spread": "-0.10",
            "required_reward_risk": str(MODERATE_RISK_POLICY.required_reward_risk),
            "policy": "deterministic-paper-v1",
        },
    }


def automatic_underwritten_research_assumptions(
    candidate: Candidate,
    security: Security,
    *,
    claims_resolution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a distinct automated base/downside decision model from sourced inputs.

    The reverse DCF remains the expectation screen.  This writer separately records the
    conservative investment assumptions (flat normalized owner cash flow in the base and
    the explicit growth stress in downside) so an underwritten target is never created by
    changing the screen's label alone.
    """

    diagnostic = deterministic_research_assumptions(
        candidate, security, claims_resolution=claims_resolution
    )
    contract = TargetPriceContract.model_validate(diagnostic["valuation_contract"])
    scenario = contract.scenario.model_copy(
        update={
            "scenario_id": f"{contract.scenario.scenario_id}:auto-underwrite",
            "source_assumption_snapshot": contract.scenario.source_assumption_snapshot
            | {
                "underwriting_mode": "automated_source_bounded",
                "monitoring_policy": INTRINSIC_DOWNSIDE_MONITORING,
                "underwriting_basis": (
                    (
                        "Source-attributed normalized common earnings with recognized "
                        "interest/tax/D&A/SBC retained, actual claims and declared "
                        "earnings/multiple stresses"
                    )
                    if contract.scenario.parent_earnings_capitalization
                    else (
                        "Source-linked normalized owner cash flow, reconciled capital claims, "
                        "and explicit base/downside stress assumptions"
                    )
                ),
            },
        }
    )
    underwritten_contract = contract.model_copy(update={"scenario": scenario})
    downside_price = per_share_value(
        underwritten_contract.downside_equity_value.value,
        underwritten_contract.scenario.share_schedule.projected_shares,
    )
    packet = diagnostic | {
        "valuation_role": "underwritten_target",
        "valuation_contract": underwritten_contract.model_dump(mode="json"),
        "sensitivities": dict(diagnostic.get("sensitivities", {}))
        | {"policy": "automatic-source-bounded-underwrite-v2"},
        "underwriting_basis": "automatic_source_bounded",
        "falsifiers": underwritten_falsifiers(
            downside_price, monitoring_policy=INTRINSIC_DOWNSIDE_MONITORING
        ),
    }
    if scenario.source_assumption_snapshot.get("receivables_program_incidence"):
        packet["falsifiers"][1]["statement"] += (
            " Reconcile receivables-program fees, collateral, refinancing and conditional "
            "recourse again against the updated source before relying on common earnings."
        )
    if claims_resolution is not None and claims_resolution.get("status") == "bounded":
        shares = underwritten_contract.scenario.share_schedule.projected_shares.value
        base = underwritten_contract.base_equity_value.value
        downside = underwritten_contract.downside_equity_value.value
        spread = Decimal(claims_resolution["upper_bound"]) - Decimal(
            claims_resolution["lower_bound"]
        )
        # Untagged leftover claim text cannot be sized; the entry test keeps a fixed haircut.
        kept = Decimal(1) - Decimal(claims_resolution.get("untagged_claim_haircut", "0"))
        packet["common_equity_claims_resolution"] = claims_resolution
        packet["decision_sensitivities"] = [
            {
                "gap": CLAIMS_GAP,
                "status": "bounded",
                "base_value_per_share": str(base * kept / shares),
                "downside_value_per_share": str(downside * kept / shares),
                "calculation": (
                    "Fixed model and share basis; full remaining cash maximum deducted once"
                    + (
                        "; untagged claim haircut on both values"
                        if "untagged_claim_haircut" in claims_resolution
                        else ""
                    )
                ),
                "lower_cash_claim": claims_resolution["lower_bound"],
                "upper_cash_claim": claims_resolution["upper_bound"],
                "lower_claim_base_value_per_share": str((base + spread) * kept / shares),
                "lower_claim_downside_value_per_share": str((downside + spread) * kept / shares),
                "source_resolution": claims_resolution,
            }
        ]
    return packet


def lineage_aware_research_assumptions(
    session: Session, candidate: Candidate, security: Security, *, object_store: Any = None
) -> dict[str, Any]:
    """Assign the next scenario version from immutable prior lineage.

    The generated policy packet is otherwise unchanged. An exact retry reuses the prior
    version, while any contract or provenance-bearing sensitivity change advances exactly
    one version. A failed transaction therefore calculates the same next version on retry.
    """

    claims_resolution = (
        candidate_claims_resolution(session, candidate, object_store=object_store)
        if candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS
        else None
    )
    preliminary = (candidate.research_priority or {}).get("preliminary_valuation", {})
    if (
        candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS
        and isinstance(preliminary, dict)
        and (
            str(preliminary.get("status", "")).startswith("blocked_unreconciled_")
            or preliminary.get("status") == NONCONTROLLING_RESERVE_EXCEEDS_CAPACITY
        )
    ):
        # Research can retain a sourced mechanism before a defensible denominator exists.
        # The ordinary snapshot writer records the gaps and creates no valuation run.
        deadline = candidate.expires_at or utc_now() + timedelta(days=7)
        diagnostic_assumptions: dict[str, Any] = {
            "valuation_role": "screen_diagnostic",
            "evidence_deadline_at": aware_datetime(deadline).isoformat(),
            "catalyst_or_evidence_window": (
                "Parent ownership valuation is outside automatic model coverage."
                if preliminary.get("status") == "blocked_unreconciled_common_equity_ownership"
                else "Reconcile the current financing lease split before common-equity valuation."
                if preliminary.get("status") == "blocked_unreconciled_current_financing_claims"
                else "The outside-ownership reserve leaves no parent value; re-screen on new "
                "results."
                if preliminary.get("status") == NONCONTROLLING_RESERVE_EXCEEDS_CAPACITY
                else "Reconcile the source cash-flow bridge before valuation."
            ),
        }
        return diagnostic_assumptions | {
            "underwriting_resolution": _underwriting_diagnostics(
                session, candidate, security, diagnostic_assumptions, claims_resolution
            )
        }
    if candidate.detector_type in EVENT_DETECTOR_TYPES:
        base_assumptions = event_underwritten_research_assumptions(
            session, candidate, security, object_store=object_store
        )
    elif candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS:
        supplied_underwrite = (candidate.research_priority or {}).get(
            "underwritten_target_assumptions"
        )
        base_assumptions = (
            dict(supplied_underwrite)
            if isinstance(supplied_underwrite, dict)
            else automatic_underwritten_research_assumptions(
                candidate, security, claims_resolution=claims_resolution
            )
        )
    else:
        detector = candidate.detector_type.value if candidate.detector_type else "unknown"
        raise ResearchReadinessError(
            f"automatic underwriter has no typed valuation contract for detector {detector}"
        )
    resolution = _underwriting_diagnostics(
        session, candidate, security, base_assumptions, claims_resolution
    )
    assumptions = (
        None
        if resolution["blockers"]
        else _produce_underwritten_target(session, candidate, security, base_assumptions)
    )
    if assumptions is None:
        if not resolution["blockers"]:
            resolution = {
                "schema_version": "underwriting-resolution.v1",
                "status": "blocked",
                "blockers": [
                    {
                        "code": "incomplete_underwriting_provenance",
                        "category": "source_evidence",
                        "reason": "Current market data, source support, case pillars, "
                        "deadline or executable falsifiers are incomplete.",
                    }
                ],
            }
        if candidate.detector_type in EVENT_DETECTOR_TYPES:
            raise ResearchReadinessError("event_underwriting_did_not_meet_research_provenance_gate")
        assumptions = deterministic_research_assumptions(candidate, security)
    assumptions["underwriting_resolution"] = resolution
    contract = TargetPriceContract.model_validate(assumptions["valuation_contract"])
    latest = session.scalar(
        select(ValuationRun)
        .where(ValuationRun.candidate_id == candidate.id)
        .order_by(ValuationRun.as_of.desc(), ValuationRun.id.desc())
    )
    if latest is None:
        return assumptions
    prior_scenario_payload = (latest.inputs or {}).get("scenario")
    if not isinstance(prior_scenario_payload, dict):
        return assumptions
    prior_scenario = ValuationScenario.model_validate(prior_scenario_payload)
    if prior_scenario.scenario_id != contract.scenario.scenario_id:
        return assumptions

    current_contract = contract.model_dump(mode="json")
    current_contract["scenario"]["version"] = prior_scenario.version
    prior_contract = {
        "scenario": prior_scenario_payload,
        "base_equity_value": (latest.inputs or {}).get("base_equity_value"),
        "downside_equity_value": (latest.inputs or {}).get("downside_equity_value"),
        "dcf_calculation_lineage": (latest.inputs or {}).get("dcf_calculation_lineage"),
    }
    same_inputs = (
        current_contract == prior_contract
        and dict(assumptions.get("sensitivities", {})) == latest.sensitivities
    )
    version = prior_scenario.version if same_inputs else prior_scenario.version + 1
    assumptions["valuation_contract"]["scenario"]["version"] = version
    return assumptions


def _underwriting_diagnostics(
    session: Session,
    candidate: Candidate,
    security: Security,
    supplied: dict[str, Any],
    claims_resolution: dict[str, Any] | None,
) -> dict[str, Any]:
    blockers = list(claims_resolution.get("blockers", [])) if claims_resolution else []
    preliminary = (candidate.research_priority or {}).get("preliminary_valuation", {})
    if (
        isinstance(preliminary, dict)
        and preliminary.get("status") == "blocked_unreconciled_current_financing_claims"
    ):
        blockers.append(
            {
                "code": "current_financing_claim_model_unsupported",
                "gap": "Current financing lease split within reported lease liabilities",
                "category": "unsupported_processing",
                "reason": (
                    "The current filing combines lease liabilities while the annual source "
                    "includes finance leases. The historical split is not a current claim estimate."
                ),
            }
        )
    if (
        isinstance(preliminary, dict)
        and preliminary.get("status") == NONCONTROLLING_RESERVE_EXCEEDS_CAPACITY
    ):
        reserve = preliminary.get("noncontrolling_ownership_reserve") or {}
        blockers.append(
            {
                "code": "outside_ownership_exceeds_capacity",
                "gap": "Parent ownership valuation of consolidated cash flow",
                "category": "financial_eligibility",
                "reason": (
                    f"The outside-ownership reserve of {reserve.get('value')} USD exceeds the "
                    f"flat-case capacity of {preliminary.get('ownership_claim_capacity')} USD."
                ),
            }
        )
    elif (
        isinstance(preliminary, dict)
        and not preliminary.get("valuation_contract", {}).get("parent_earnings_capitalization")
        and not _ownership_reserve_applied(preliminary)
        and (
            preliminary.get("status") == "blocked_unreconciled_common_equity_ownership"
            or (preliminary.get("noncontrolling_ownership") or {}).get("status")
            == "reported_interests"
        )
    ):
        blockers.append(
            {
                "code": "noncontrolling_ownership_model_unsupported",
                "gap": "Parent ownership valuation of consolidated cash flow",
                "category": "unsupported_processing",
                "reason": (
                    "Source-attributed common earnings require "
                    f"{preliminary['parent_earnings_source_limitation']}."
                    if preliminary.get("parent_earnings_source_limitation")
                    else "Source-attributed parent common earnings are unavailable for this "
                    "cash-flow valuation; outside ownership cannot be inferred."
                ),
            }
        )
    if (
        claims_resolution
        and claims_resolution.get("status") in {"bounded", "assumed_reserve"}
        and supplied.get("common_equity_claims_resolution") != claims_resolution
    ):
        blockers.append(
            {
                "code": "claim_resolution_not_in_target",
                "gap": CLAIMS_GAP,
                "category": "unsupported_processing",
                "reason": (
                    "The target does not incorporate the authenticated additional cash claims."
                ),
            }
        )
    if claims_resolution and claims_resolution.get("convertible_conversion_bounds"):
        try:
            target = TargetPriceContract.model_validate(supplied["valuation_contract"])
            base_value_per_share: Decimal | None = per_share_value(
                target.base_equity_value.value, target.scenario.share_schedule.projected_shares
            )
        except (ArithmeticError, KeyError, TypeError, ValueError):
            base_value_per_share = None
        blockers.extend(
            convertible_conversion_blockers(
                claims_resolution,
                base_value_per_share=base_value_per_share,
                current_price=security.last_price,
            )
        )
    evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    resolved = resolved_core_evidence_gaps(evidence)
    gaps = [
        str(gap)
        for gap in (candidate.research_priority or {}).get("missing_core_evidence", [])
        if str(gap) not in resolved
    ]
    _, failures = decision_sensitivity_contract(
        supplied, unresolved_gaps=gaps, current_price=security.last_price
    )
    for failure in failures:
        code, _, gap = failure.partition(":")
        if any(item.get("gap") == gap for item in blockers):
            continue
        financial = code == "decision_sensitivity_crosses_entry_ceiling"
        blockers.append(
            {
                "code": code,
                "gap": gap,
                "category": "financial_eligibility" if financial else "source_evidence",
                "reason": (
                    "The source-bounded downside does not preserve the required entry ceiling."
                    if financial
                    else f"The evidence does not establish a decision-safe bound: {gap}."
                ),
            }
        )
    return {
        "schema_version": "underwriting-resolution.v1",
        "status": "blocked" if blockers else "ready",
        "blockers": blockers,
    }


def _produce_underwritten_target(
    session: Session,
    candidate: Candidate,
    security: Security,
    supplied: dict[str, Any],
) -> dict[str, Any] | None:
    """Promote an autonomous target only when its decision inputs are reproducible.

    A supplied target is evidence, not an authorization to relabel a screen.  The
    research snapshot remains the final validator, but this producer prevents an
    incomplete screen packet from ever entering that path as an underwritten target.
    """

    priority = candidate.research_priority or {}
    falsifiers = supplied.get("falsifiers", [])
    if supplied.get("underwriting_basis") in {"event_source_bounded", "automatic_source_bounded"}:
        try:
            if automatic_monitoring_policy(supplied) != INTRINSIC_DOWNSIDE_MONITORING:
                return None
        except ValueError:
            return None
    if (
        not market_data_is_current(security.market_data_as_of)
        or not isinstance(supplied.get("valuation_contract"), dict)
        or not supplied.get("catalyst_or_evidence_window")
        or not (supplied.get("evidence_deadline_at") or candidate.expires_at)
        or not all(
            priority.get(field)
            for field in (
                "variant_wedge",
                "market_implied_assumption",
                "economic_mechanism",
            )
        )
        or len(executable_falsifiers(falsifiers)) < 2
    ):
        return None
    evidence = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    if not any(
        item.role.value == "core"
        and item.status == "active"
        and item.confidence >= 0.70
        and item.statement.strip()
        and (item.source_url or item.document_id is not None or item.claim_id is not None)
        for item in evidence
    ):
        return None
    missing_core = priority.get("missing_core_evidence", [])
    unresolved = (
        [str(gap) for gap in missing_core if str(gap) not in resolved_core_evidence_gaps(evidence)]
        if isinstance(missing_core, list)
        else []
    )
    _, sensitivity_failures = decision_sensitivity_contract(
        supplied,
        unresolved_gaps=unresolved,
        current_price=security.last_price,
    )
    if sensitivity_failures:
        return None
    deadline = supplied.get("evidence_deadline_at")
    if not deadline and candidate.expires_at is not None:
        deadline = aware_datetime(candidate.expires_at).isoformat()
    return dict(supplied) | {
        "valuation_role": "underwritten_target",
        "evidence_deadline_at": deadline,
    }
