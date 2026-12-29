from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    Document,
    EvidenceItem,
    FundamentalSnapshot,
    Security,
    ValuationRun,
)
from quant_research.domain.financials import (
    CashFlowBridge,
    CashStatus,
    DebtDefinition,
    GAAPStatus,
    LeverageStatus,
    MetricStatus,
    MetricUnit,
    PeriodType,
    ShareCountDefinition,
    TargetPriceContract,
    TreatmentDisposition,
    ValuationMethod,
    ValuationScenario,
    ValuationTarget,
)
from quant_research.processing.companyfacts.capital import selected_capital_metric
from quant_research.processing.narrative import NarrativeContext, assert_narrative_valid
from quant_research.processing.noncontrolling_reserve import (
    NONCONTROLLING_RESERVE_SNAPSHOT_KEY,
    noncontrolling_ownership_reserve,
    noncontrolling_reserve_basis,
)
from quant_research.processing.reverse_cash_flows import nonrecurring_operating_receipt_metric
from quant_research.processing.reverse_expectations import REVERSE_EXPECTATIONS_BASE_GROWTH
from quant_research.processing.valuation import (
    MODERATE_RISK_POLICY,
    assumption_payload_difference_report,
    discounted_cash_flow_value,
    equity_value_from_bridge,
    parent_earnings_equity_values,
    per_share_value,
    reward_risk_entry_ceiling,
    target_equity_value,
)
from quant_research.services.event_case_evidence import (
    CASE_EVIDENCE_TYPE,
    current_event_case_claims,
)
from quant_research.services.fundamentals import (
    BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION,
    CurrentCapitalBridge,
    capital_debt_assumption,
    capital_inputs_are_compatible,
    cash_interest_assessment_supports_valuation,
    has_reported_noncontrolling_interests,
    has_unreconciled_current_financing_claims,
    untagged_cash_interest_assessment,
)
from quant_research.services.research_errors import ResearchReadinessError


def authenticated_ownership_reserve(
    contract: TargetPriceContract,
    fundamentals: FundamentalSnapshot | None,
    capital_structure: CapitalStructureSnapshot | None,
) -> Decimal:
    """Recompute a cash target's outside-ownership reserve from the current snapshot.

    The receipt must equal the shared pure reserve over the snapshot's ownership and net
    income facts. Its consolidated equity value is the screen's flat case for a DCF lineage
    target, and the pre-reserve base value for a fixed event target.
    """
    scenarios = [contract.scenario]
    if contract.dcf_calculation_lineage is not None:
        scenarios.append(contract.dcf_calculation_lineage.scenario)
    receipts = {
        item.source_assumption_snapshot.get(NONCONTROLLING_RESERVE_SNAPSHOT_KEY)
        for item in scenarios
    }
    if receipts == {None}:
        raise ValueError(
            "common-equity valuation does not support reported noncontrolling ownership"
        )
    raw = receipts.pop()
    if receipts or not isinstance(raw, str) or capital_structure is None:
        raise ValueError("noncontrolling ownership reserve receipt is incomplete")
    receipt = json.loads(raw)
    lineage = contract.dcf_calculation_lineage
    if lineage is not None:
        source = lineage.scenario
        consolidated = equity_value_from_bridge(
            discounted_cash_flow_value(
                source.selected_cash_flow.value,
                REVERSE_EXPECTATIONS_BASE_GROWTH,
                5,
                Decimal("0.10"),
                Decimal("0.02"),
            ),
            capital_structure.cash,
            capital_structure.debt,
            capital_structure.other_senior_claims,
        )
    else:
        consolidated = Decimal(str(receipt.get("consolidated_equity_value")))
        if consolidated - Decimal(str(receipt.get("value"))) != (contract.base_equity_value.value):
            raise ValueError("noncontrolling ownership reserve is not deducted from the target")
    expected = noncontrolling_ownership_reserve(
        noncontrolling_reserve_basis(fundamentals.metrics if fundamentals else None),
        consolidated,
    )
    if expected is None or receipt != expected:
        raise ValueError("noncontrolling ownership reserve does not reproduce from current source")
    return Decimal(expected["value"])


def _validate_capex_source_lineage(
    scenario: ValuationScenario, fundamentals: FundamentalSnapshot | None, *, required: bool = False
) -> None:
    if fundamentals is None:
        return
    published = scenario.source_assumption_snapshot.get("economic_capex_source")
    if published is None:
        automatic_cash = (
            scenario.parent_earnings_capitalization is None
            and scenario.scenario_id.startswith(("event-underwrite:", "reverse-expectations:"))
        )
        if (
            required
            or automatic_cash
            or any(
                key in scenario.source_assumption_snapshot
                for key in ("economic_capex_coverage", "economic_capex_metric")
            )
        ):
            raise ValueError("economic capex coverage requires its typed source lineage")
        return
    from quant_research.processing.companyfacts.facts import (
        financial_component_source_metrics,
        financial_source_metric,
    )

    try:
        binding = json.loads(published)
        selected_id = binding["selected_metric"]["metric_id"]
        matches = [
            metric
            for key, metric in fundamentals.metrics.items()
            if key in {"capital_expenditure", "capital_expenditure_ltm"}
            and isinstance(metric, dict)
            and metric.get("metric_id") == selected_id
        ]
        if len(matches) != 1:
            raise ValueError("capex source must match one selected fundamental metric")
        expected: dict[str, Any] = {
            "selected_metric": financial_source_metric(matches[0]).model_dump(mode="json"),
            "source_metrics": [
                metric.model_dump(mode="json")
                for metric in financial_component_source_metrics(matches[0], scenario.as_of)
            ],
        }
        if binding != expected:
            raise ValueError("capex source dependencies differ from current fundamentals")
        declared = scenario.source_assumption_snapshot.get("economic_capex_metric", selected_id)
        if declared != selected_id:
            raise ValueError("capex source metric does not match its valuation dependency")
        bridges = [
            CashFlowBridge.model_validate(item)
            for item in json.loads(scenario.source_assumption_snapshot["cash_flow_bridges"])
        ]
        deductions = [
            (bridge, adjustment)
            for bridge in bridges
            for adjustment in bridge.adjustments
            if selected_id in adjustment.source_metric_ids
        ]
        if len(deductions) != 1:
            raise ValueError("selected capex must be deducted exactly once")
        bridge, adjustment = deductions[0]
        source_by_id = {
            metric.metric_id: metric.model_dump(mode="json") for metric in bridge.source_metrics
        }
        if any(
            source_by_id.get(metric["metric_id"]) != metric
            for metric in (expected["selected_metric"], *expected["source_metrics"])
        ) or adjustment.source_value_factors != {selected_id: Decimal("-1")}:
            raise ValueError("capex deduction must retain its complete source dependencies")
        from quant_research.processing.reverse_cash_flows import select_cash_flows

        flows = select_cash_flows(fundamentals.metrics)
        if flows is None or fundamentals.metrics.get(flows.selected_keys[1]) != matches[0]:
            raise ValueError("capex deduction must use the current coherent cash period")
        operating = fundamentals.metrics[flows.selected_keys[0]]
        predecessors = [bridge.starting_metric]
        for _ in bridges:
            for item in bridges:
                if item.output_metric in predecessors and item.starting_metric not in predecessors:
                    if (
                        item.output_metric.status
                        not in {MetricStatus.ASSUMED, MetricStatus.DERIVED}
                        or item.output_metric.period_type != PeriodType.FORECAST
                        or item.output_metric.gaap_status == GAAPStatus.GAAP
                        or any(
                            source.status != MetricStatus.ASSUMED
                            or source.period_type != PeriodType.FORECAST
                            for source in item.source_metrics
                            if source.metric_id
                            in {
                                source_id
                                for adjustment in item.adjustments
                                for source_id in adjustment.source_metric_ids
                            }
                        )
                    ):
                        raise ValueError("forecast cash requires explicit modeled adjustments")
                    predecessors.append(item.starting_metric)
        roots = [
            metric
            for metric in predecessors
            if not any(item.output_metric == metric for item in bridges)
        ]
        if len(roots) != 1:
            raise ValueError("cash capex deduction requires one connected source root")
        root = roots[0]
        generic_period = (
            root.metric_name == "reported_operating_cash_flow"
            and root.fiscal_period == "selected_reported_period"
            and root.period_type == PeriodType.LTM
        )
        if (
            root.status == MetricStatus.ASSUMED
            or root.value != flows.operating_cash
            or root.unit != MetricUnit.CURRENCY
            or root.currency != "USD"
            or not isinstance(operating, dict)
            or not (
                generic_period
                or (
                    root.metric_name == operating.get("metric_name")
                    and root.fiscal_period == operating.get("fiscal_period")
                    and root.period_type.value == operating.get("period_type")
                )
            )
        ):
            raise ValueError("reported cash starter must match current source operating cash")
        connected = {(bridge.output_metric.metric_id, bridge.output_metric.value)}
        for _ in bridges:
            connected.update(
                (item.output_metric.metric_id, item.output_metric.value)
                for item in bridges
                if (item.starting_metric.metric_id, item.starting_metric.value) in connected
            )
        if (
            scenario.selected_cash_flow.metric_id,
            scenario.selected_cash_flow.value,
        ) not in connected:
            raise ValueError("selected cash flow is disconnected from capex deduction")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(
            "economic capex requires matching complete typed source lineage"
        ) from error


def _actual_filing_subject(
    fundamentals: FundamentalSnapshot,
    manifest: Any,
    *,
    session: Session | None,
    subject_security: Security | None,
) -> Security:
    security = (
        session.get(Security, fundamentals.security_id) if session is not None else subject_security
    )
    if (
        not isinstance(manifest, dict)
        or security is None
        or security.id != fundamentals.security_id
        or not isinstance(security.cik, str)
        or not security.cik.isdigit()
        or security.cik.zfill(10) != str(manifest.get("issuer_cik") or "")
    ):
        raise ValueError("financial source requires its actual issuer subject")
    return security


def _validate_current_capital_selection(
    scenario: ValuationScenario, metrics: dict[str, Any], *, require_cash: bool
) -> None:
    ledger = metrics.get("current_capital_reconciliation")
    if not isinstance(ledger, dict):
        raise ValueError("target requires current capital source reconciliation")
    from quant_research.processing.companyfacts.facts import financial_source_metric

    try:
        declared = json.loads(scenario.source_assumption_snapshot["current_capital_reconciliation"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("target requires its current capital transaction receipt") from error
    if declared != ledger:
        raise ValueError("target current capital transaction receipt differs")
    if require_cash:
        for field, key in (("cash", "cash"), ("gross_debt", "debt_total")):
            if "proforma_" + key in metrics and getattr(
                scenario.capital_structure, field
            ) != financial_source_metric(selected_capital_metric(metrics, key)):
                raise ValueError("target relabels or changes known-transaction capital")
    if "proforma_current_shares" in metrics or "share_precision" in selected_capital_metric(
        metrics, "current_shares"
    ):
        supplied = scenario.share_schedule.current_shares
        expected = financial_source_metric(selected_capital_metric(metrics, "current_shares"))
        if "share_precision" in selected_capital_metric(metrics, "current_shares"):
            from quant_research.processing.share_basis import share_precision_lower

            share_precision_lower(selected_capital_metric(metrics, "current_shares"))
            if scenario.parent_earnings_capitalization is None:
                raise ValueError("share precision receipt supports only parent-equity valuation")
            # Exact split/ADS adjusted value is independently bound to current Capital below.
            expected = expected.model_copy(update={"value": supplied.value})
        if supplied != expected.model_copy(
            update={
                "capital_claim": supplied.capital_claim,
                "sbc_treatment": supplied.sbc_treatment,
            }
        ):
            raise ValueError("target relabels or changes known-transaction shares")


def _validate_assumed_cash_deduction(
    scenario: ValuationScenario,
    forecast: dict[str, Any],
    *,
    snapshot_key: str,
    metric_id: str,
    adjustment_id: str,
    value_key: str,
    source_documents: str,
    restorable_adjustment_ids: frozenset[str] = frozenset(),
) -> list[CashFlowBridge]:
    """Bind a disclosed forecast to its authenticated receipt and once-only deduction.

    ``restorable_adjustment_ids`` are later additions of a different cash item, such as the
    after-tax interest add-back after a capex reserve; any other addition still fails.
    """
    if scenario.source_assumption_snapshot.get(snapshot_key) != json.dumps(
        forecast, sort_keys=True
    ):
        raise ValueError(f"{snapshot_key} assumption does not reproduce from its source")
    bridges = [
        CashFlowBridge.model_validate(item)
        for item in json.loads(scenario.source_assumption_snapshot.get("cash_flow_bridges", "[]"))
    ]
    deductions = [
        (bridge, adjustment)
        for bridge in bridges
        for adjustment in bridge.adjustments
        if adjustment.adjustment_id == adjustment_id or metric_id in adjustment.source_metric_ids
    ]
    if len(deductions) != 1:
        raise ValueError(f"{snapshot_key} must be deducted once")
    bridge, adjustment = deductions[0]
    sources = [item for item in bridge.source_metrics if item.metric_id == metric_id]
    source = sources[0] if len(sources) == 1 else None
    # A reverse-DCF lineage derives its unlevered and after-SBC cash from the deducted
    # output; later bridges may only remove cash, never restore the deducted income.
    derived = [bridge.output_metric]
    for _ in bridges:
        for item in bridges:
            if (
                item.starting_metric in derived
                and item.output_metric not in derived
                and all(
                    change.amount <= 0 or change.adjustment_id in restorable_adjustment_ids
                    for change in item.adjustments
                )
            ):
                derived.append(item.output_metric)
    if (
        source is None
        or source.status != MetricStatus.ASSUMED
        or source.period_type != PeriodType.FORECAST
        or source.value != Decimal(forecast[value_key])
        or source.source.document != source_documents
        or source.assumption_label != forecast["assumption_label"]
        or adjustment.adjustment_id != adjustment_id
        or adjustment.amount != -source.value
        or adjustment.source_value_factors != {metric_id: Decimal("-1")}
        or adjustment.disposition != TreatmentDisposition.DEDUCTED
        or not adjustment.recurring
        or scenario.selected_cash_flow not in derived
        or scenario.selected_cash_flow.status != MetricStatus.ASSUMED
        or forecast["assumption_label"] not in (scenario.selected_cash_flow.assumption_label or "")
    ):
        raise ValueError(f"{snapshot_key} bridge differs from its source assumption")
    return bridges


def _validate_untagged_cash_interest(
    scenario: ValuationScenario, assessment: dict[str, Any] | None
) -> None:
    """Bind a recorded zero interest add-back to its current receipt and to no add-back.

    Contracts that record no receipt claim no untagged-interest assumption.
    """
    recorded = scenario.source_assumption_snapshot.get("cash_interest_assessment")
    if recorded is None:
        return
    if assessment is None or recorded != json.dumps(assessment, sort_keys=True):
        raise ValueError("cash interest assessment does not reproduce from current sources")
    bridges = [
        CashFlowBridge.model_validate(item)
        for item in json.loads(scenario.source_assumption_snapshot.get("cash_flow_bridges", "[]"))
    ]
    selected = scenario.selected_cash_flow
    if any(
        item.adjustment_id == "add-back-after-tax-interest"
        for bridge in bridges
        for item in bridge.adjustments
    ) or (
        selected.leverage == LeverageStatus.UNLEVERED
        and (
            selected.status != MetricStatus.ASSUMED
            or selected.treatments.interest.disposition == TreatmentDisposition.ADDED_BACK
        )
    ):
        raise ValueError("untagged cash interest bridge credits an interest add-back")


def authenticate_cash_capex_contract(
    contract: TargetPriceContract,
    fundamentals: FundamentalSnapshot | None,
    *,
    session: Session | None = None,
    filing_documents_by_id: dict[str, Document] | None = None,
    object_store: Any = None,
    required: bool = False,
    decision_as_of: datetime | None = None,
    subject_security: Security | None = None,
) -> None:
    """Current cash targets and NEW admissions share original capex source authority."""
    scenarios = [contract.scenario]
    if contract.dcf_calculation_lineage is not None:
        scenarios.append(contract.dcf_calculation_lineage.scenario)
    for scenario in scenarios:
        _validate_capex_source_lineage(
            scenario,
            fundamentals,
            required=scenario.parent_earnings_capitalization is None
            and (
                required
                or scenario.selected_cash_flow.cash_status in {CashStatus.CASH, CashStatus.MIXED}
            ),
        )
    cash = [scenario for scenario in scenarios if scenario.parent_earnings_capitalization is None]
    if not cash or not (
        required
        or any(
            scenario.scenario_id.startswith(("event-underwrite:", "reverse-expectations:"))
            or "economic_capex_source" in scenario.source_assumption_snapshot
            or scenario.selected_cash_flow.cash_status in {CashStatus.CASH, CashStatus.MIXED}
            for scenario in cash
        )
    ):
        return
    if fundamentals is None:
        raise ValueError("economic capex publication requires current source fundamentals")
    selected_cash = selected_capital_metric(fundamentals.metrics, "cash")
    from quant_research.clock import aware_datetime
    from quant_research.processing.reverse_cash_flows import select_cash_flows
    from quant_research.services.coverage_authentication import (
        claims_coverage_screen,
        complete_economic_capex,
        resolved_capex_coverage,
    )

    if (
        decision_as_of is None
        or decision_as_of.tzinfo is None
        or (aware_datetime(fundamentals.as_of) > decision_as_of)
    ):
        raise ValueError("economic capex fundamentals are unavailable at the decision cutoff")

    manifest = fundamentals.metrics.get("sec_filing_evidence_manifest", {})
    if not isinstance(manifest, dict):
        raise ValueError("economic capex source manifest has invalid structure")
    entries = manifest.get("documents", [])
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("economic capex document inventory has invalid structure")
    security = _actual_filing_subject(
        fundamentals, manifest, session=session, subject_security=subject_security
    )
    documents = filing_documents_by_id
    if documents is None and session is not None:
        from quant_research.services.sec_filing_evidence import filing_source_document_ids

        ids = filing_source_document_ids(fundamentals.metrics)
        documents = {
            str(document.id): document
            for document in session.scalars(select(Document).where(Document.id.in_(ids)))
        }
    flows = select_cash_flows(fundamentals.metrics)
    if flows is None:
        raise ValueError("economic capex publication requires coherent source cash periods")
    claims, _ = claims_coverage_screen(security, fundamentals, decision_as_of, documents or {})
    coverage = resolved_capex_coverage(
        security,
        fundamentals,
        flows,
        claims,
        documents or {},
        decision_as_of,
        object_store=object_store,
        review_cash=True,
    )
    if isinstance(coverage, dict) and coverage.get("cash_normalization", {}).get("status") == (
        "normalization_required"
    ):
        raise ResearchReadinessError(
            str(
                coverage["cash_normalization"].get(
                    "reason", "nonrecurring_operating_cash_receipt_reconciliation_required"
                )
            )
        )
    normalization = coverage.get("cash_normalization", {}) if isinstance(coverage, dict) else {}
    from quant_research.services.sec_evidence_resolution import (
        PPE_ONLY_CAPEX_RESERVE_CONTRACT,
        accepted_assumed_capex_forecast,
        refused_capex_reserve_reason,
        resolved_treasury_income_assessment,
        treasury_assessment_supports_valuation,
    )

    capex_forecast = normalization.get("combined_capex_forecast")
    accepted_forecast = accepted_assumed_capex_forecast(coverage)
    if capex_forecast is not None and (
        accepted_forecast is None
        or accepted_forecast is not capex_forecast
        or accepted_forecast.get("productive_capex")
        != fundamentals.metrics[flows.selected_keys[1]]["value"]
    ):
        raise ValueError("combined capex forecast does not reproduce from current source")
    # A PP&E-only reserve, like a treasury haircut, may back the fixed-stress policy target.
    ppe_only_reserve = bool(
        capex_forecast and capex_forecast["contract"] == PPE_ONLY_CAPEX_RESERVE_CONTRACT
    )
    treasury_assessment = resolved_treasury_income_assessment(
        fundamentals,
        documents or {},
        security.cik or "",
        decision_as_of,
        object_store=object_store,
    )
    if treasury_assessment.get(
        "contract"
    ) != "sec-treasury-income-assessment.v1" or treasury_assessment.get("status") not in {
        "assumed",
        "not_identified",
    }:
        raise ResearchReadinessError("treasury_income_normalization_unresolved")
    forecast = treasury_assessment if treasury_assessment["status"] == "assumed" else None
    if forecast and not treasury_assessment_supports_valuation(forecast):
        raise ValueError("treasury forecast requires a supported source and interest treatment")
    # Reported debt without a cash-interest tag: zero add-back, only in the exact receipt shape.
    cash_interest = untagged_cash_interest_assessment(fundamentals, flows.selected_keys[0])
    untagged_interest = (
        cash_interest if cash_interest_assessment_supports_valuation(cash_interest) else None
    )
    if (
        selected_cash.get("status") == MetricStatus.ASSUMED.value
        or capex_forecast
        or forecast
        or any("cash_interest_assessment" in item.source_assumption_snapshot for item in cash)
    ):
        scenario = contract.scenario
        lineage = contract.dcf_calculation_lineage
        assumed_capital = bool(
            selected_cash.get("status") == MetricStatus.ASSUMED.value
            or (capex_forecast and not ppe_only_reserve)
        )
        # A treasury-only haircut may also back the reverse-expectations policy target: a
        # reproduced DCF stress at the policy base growth with at least a 10% annual decline.
        fixed_stress_lineage = (
            lineage is not None
            and not assumed_capital
            and scenario.target == ValuationTarget.EQUITY_VALUE
            and lineage.scenario.method == ValuationMethod.REVERSE_DCF
            and lineage.scenario.target == ValuationTarget.ENTERPRISE_VALUE
            and lineage.base_growth == REVERSE_EXPECTATIONS_BASE_GROWTH
            and lineage.downside_growth <= Decimal("-0.10")
        )
        if (
            scenario.method != ValuationMethod.BASE_DOWNSIDE_SCENARIO
            or not (
                fixed_stress_lineage
                or (scenario.target == ValuationTarget.ENTERPRISE_VALUE and lineage is None)
            )
            or not contract.base_equity_value.value > contract.downside_equity_value.value > 0
            or (
                (assumed_capital or fixed_stress_lineage)
                and scenario.share_schedule.projected_shares.value
                < scenario.share_schedule.current_shares.value
            )
        ):
            raise ValueError(
                "assumed capital cash, capex, treasury income or cash interest requires a "
                "fixed-stress target without share credit"
            )
    for scenario in cash:
        _validate_current_capital_selection(scenario, fundamentals.metrics, require_cash=True)
        if scenario.source_assumption_snapshot.get("treasury_income_assessment") != json.dumps(
            treasury_assessment, sort_keys=True
        ):
            raise ValueError("treasury income assessment does not reproduce from current sources")
        if forecast:
            bridges = _validate_assumed_cash_deduction(
                scenario,
                forecast,
                snapshot_key="treasury_income_forecast",
                metric_id=f"treasury-forecast:{forecast['source']['accession']}",
                adjustment_id="deduct-assumed-treasury-income",
                value_key="value",
                source_documents=",".join(forecast["document_ids"]),
            )
            if scenario.source_assumption_snapshot.get(
                "conservative_cash_proxy"
            ) != scenario.selected_cash_flow.assumption_label or any(
                item.adjustment_id == "add-back-after-tax-interest"
                for bridge in bridges
                for item in bridge.adjustments
            ):
                raise ValueError("treasury forecast bridge restores income or interest benefit")
        elif "treasury_income_forecast" in scenario.source_assumption_snapshot or any(
            any(item.metric_id.startswith("treasury-forecast:") for item in bridge.source_metrics)
            or any(
                adjustment.adjustment_id == "deduct-assumed-treasury-income"
                or any(key.startswith("treasury-forecast:") for key in adjustment.source_metric_ids)
                for adjustment in bridge.adjustments
            )
            for bridge in (
                CashFlowBridge.model_validate(item)
                for item in json.loads(
                    scenario.source_assumption_snapshot.get("cash_flow_bridges", "[]")
                )
            )
        ):
            raise ValueError("treasury no-identified-income assessment cannot supply a forecast")
        _validate_untagged_cash_interest(scenario, untagged_interest)
        if capex_forecast:
            _validate_assumed_cash_deduction(
                scenario,
                capex_forecast,
                snapshot_key="combined_capex_forecast",
                metric_id=f"combined-capex-forecast:{fundamentals.id}",
                adjustment_id="deduct-assumed-combined-capex-reserve",
                value_key="reserve_amount",
                source_documents=",".join(capex_forecast["document_ids"]),
                # A reverse bridge may add back after-tax interest after the PP&E-only reserve.
                restorable_adjustment_ids=(
                    frozenset({"add-back-after-tax-interest"}) if ppe_only_reserve else frozenset()
                ),
            )
    if not complete_economic_capex(coverage) and not capex_forecast:
        if (
            isinstance(coverage, dict)
            and isinstance(coverage.get("status"), str)
            and coverage["status"] in {"ppe_only", "partial"}
        ):
            raise ResearchReadinessError(
                refused_capex_reserve_reason(coverage)
                or "economic_capex_source_coverage_incomplete"
            )
        raise ValueError(
            "economic capex requires authenticated complete current source reproduction"
        )


def _validate_nonrecurring_receipt_bridge(
    scenario: ValuationScenario, fundamentals: FundamentalSnapshot | None
) -> None:
    if fundamentals is None:
        return
    receipt = nonrecurring_operating_receipt_metric(fundamentals.metrics, scenario.as_of)
    if receipt is None or receipt.value == 0:
        return
    try:
        payload = json.loads(scenario.source_assumption_snapshot["cash_flow_bridges"])
        bridges = [CashFlowBridge.model_validate(item) for item in payload]
        deductions = [
            (bridge, adjustment)
            for bridge in bridges
            for adjustment in bridge.adjustments
            if receipt.metric_id in adjustment.source_metric_ids
        ]
        if len(deductions) != 1:
            raise ValueError("receipt must be excluded exactly once")
        bridge, adjustment = deductions[0]
        source = next(
            metric for metric in bridge.source_metrics if metric.metric_id == receipt.metric_id
        )
        reported_ocf = Decimal(str(fundamentals.metrics["operating_cash_flow_ltm"]["value"]))
        if (
            source.value != receipt.value
            or source.currency != receipt.currency
            or source.source != receipt.source
            or bridge.starting_metric.value != reported_ocf
            or adjustment.amount != -receipt.value
            or adjustment.source_value_factors != {receipt.metric_id: Decimal("-1")}
            or adjustment.recurring is not False
            or adjustment.disposition != TreatmentDisposition.DEDUCTED
            or bridge.output_metric.treatments.litigation.disposition
            != TreatmentDisposition.DEDUCTED
        ):
            raise ValueError("receipt adjustment does not match current source cash")
        connected = {(bridge.output_metric.metric_id, bridge.output_metric.value)}
        for _ in bridges:
            connected.update(
                (item.output_metric.metric_id, item.output_metric.value)
                for item in bridges
                if (item.starting_metric.metric_id, item.starting_metric.value) in connected
            )
        if (
            scenario.selected_cash_flow.metric_id,
            scenario.selected_cash_flow.value,
        ) not in connected:
            raise ValueError("selected cash flow is disconnected from receipt exclusion")
        if (
            scenario.selected_cash_flow.treatments.litigation.disposition
            != TreatmentDisposition.DEDUCTED
        ):
            raise ValueError("selected cash flow restores a nonrecurring receipt")
    except (KeyError, TypeError, ValueError, StopIteration) as exc:
        raise ValueError(
            "typed valuation requires a reproducible source-linked "
            "nonrecurring cash receipt exclusion"
        ) from exc


def authenticate_parent_earnings_contract(
    contract: TargetPriceContract,
    fundamental_snapshot: FundamentalSnapshot | None,
    *,
    session: Session | None = None,
    filing_documents_by_id: dict[str, Document] | None = None,
    supplied_claims: Any = None,
    object_store: Any = None,
    subject_security: Security | None = None,
) -> None:
    """Shared current authority for publication and NEW earnings approvals."""
    scenario = contract.scenario
    if scenario.parent_earnings_capitalization is None:
        raise ValueError("parent earnings contract is required")
    scoped_incidence = scenario.source_assumption_snapshot.get("receivables_program_incidence")
    scoped_claims = (
        isinstance(supplied_claims, dict)
        and supplied_claims.get("valuation_basis") == "parent_common_earnings"
    )
    from quant_research.services.coverage_authentication import claims_coverage_screen
    from quant_research.services.sec_evidence_resolution import (
        authenticated_parent_earnings_model,
    )

    if fundamental_snapshot is None:
        raise ValueError("parent earnings publication requires current source fundamentals")
    manifest = fundamental_snapshot.metrics.get("sec_filing_evidence_manifest", {})
    security = _actual_filing_subject(
        fundamental_snapshot, manifest, session=session, subject_security=subject_security
    )
    entries = manifest.get("documents", [])
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("parent earnings document inventory has invalid structure")
    documents = filing_documents_by_id
    if documents is None and session is not None:
        from quant_research.services.sec_filing_evidence import filing_source_document_ids

        ids = filing_source_document_ids(fundamental_snapshot.metrics)
        documents = {
            str(document.id): document
            for document in session.scalars(select(Document).where(Document.id.in_(ids)))
        }
    if documents is None:
        raise ValueError("parent earnings publication requires retained original source documents")
    authenticated = authenticated_parent_earnings_model(
        fundamental_snapshot,
        documents,
        security.cik or "",
        scenario.as_of,
        object_store=object_store,
    )
    if scenario.parent_earnings_capitalization != authenticated:
        raise ValueError("parent earnings valuation differs from authenticated source bridge")
    frozen_fx = fundamental_snapshot.metrics.get("equity_currency_translation")
    if (
        scenario.equity_currency_translation.model_dump(mode="json")
        if scenario.equity_currency_translation is not None
        else None
    ) != frozen_fx:
        raise ValueError("parent equity currency translation differs from authenticated source")
    _validate_current_capital_selection(scenario, fundamental_snapshot.metrics, require_cash=False)
    from quant_research.services.filing_coverage import CoverageFreshness

    # Only the reverse-expectations scan writes parent-earnings scenarios; this reproduces its
    # screen at the scan clock. Approval and entry freshness are proven by their own receipts.
    screen, _ = claims_coverage_screen(
        security,
        fundamental_snapshot,
        scenario.as_of,
        documents,
        parent_earnings=authenticated,
        coverage_rule=CoverageFreshness.DISCOVERY,
    )
    resolution = screen["obligation_resolution"]
    assert isinstance(resolution, dict)
    if scoped_claims and supplied_claims != resolution:
        raise ValueError("earnings-scoped claim resolution does not reproduce")
    if (scoped_incidence or resolution.get("recognized_expense_claim_documents")) and (
        scoped_incidence != json.dumps(resolution, sort_keys=True)
    ):
        raise ValueError("earnings-scoped receivables incidence does not reproduce")
    if parent_earnings_equity_values(scenario) != (
        contract.base_equity_value.value,
        contract.downside_equity_value.value,
    ):
        raise ValueError("parent earnings target values do not reproduce")


def prepare_valuation_contract(
    assumptions: dict[str, Any],
    *,
    current_price: Decimal | None,
    capital_structure: CapitalStructureSnapshot | None,
    current_capital: CurrentCapitalBridge | None,
    readiness: list[str],
    verified_additional_claims: Decimal = Decimal("0"),
    fundamental_snapshot: FundamentalSnapshot | None = None,
    session: Session | None = None,
    filing_documents_by_id: dict[str, Document] | None = None,
    object_store: Any = None,
    decision_as_of: datetime | None = None,
    subject_security: Security | None = None,
) -> tuple[TargetPriceContract | None, Decimal | None, Decimal | None]:
    contract_payload = assumptions.get("valuation_contract")
    if contract_payload is None:
        readiness.append("missing_typed_valuation_contract")
        _add_missing_values_failure(assumptions, readiness)
        return None, None, None
    if not isinstance(contract_payload, dict):
        raise ValueError("valuation_contract must be an object")
    contract = TargetPriceContract.model_validate(contract_payload)
    scenario = contract.scenario
    scoped_incidence = scenario.source_assumption_snapshot.get("receivables_program_incidence")
    supplied_claims = assumptions.get("common_equity_claims_resolution")
    scoped_claims = (
        isinstance(supplied_claims, dict)
        and supplied_claims.get("valuation_basis") == "parent_common_earnings"
    )
    if (scoped_incidence or scoped_claims) and scenario.parent_earnings_capitalization is None:
        raise ValueError("earnings-scoped receivables incidence cannot support a cash valuation")
    ownership_reserve = Decimal("0")
    if scenario.parent_earnings_capitalization is not None:
        authenticate_parent_earnings_contract(
            contract,
            fundamental_snapshot,
            session=session,
            filing_documents_by_id=filing_documents_by_id,
            supplied_claims=supplied_claims,
            object_store=object_store,
            subject_security=subject_security,
        )
    elif has_reported_noncontrolling_interests(fundamental_snapshot):
        ownership_reserve = authenticated_ownership_reserve(
            contract, fundamental_snapshot, capital_structure
        )
        _validate_nonrecurring_receipt_bridge(scenario, fundamental_snapshot)
    else:
        _validate_nonrecurring_receipt_bridge(scenario, fundamental_snapshot)
        if NONCONTROLLING_RESERVE_SNAPSHOT_KEY in scenario.source_assumption_snapshot:
            raise ValueError("noncontrolling ownership reserve requires reported interests")
    if has_unreconciled_current_financing_claims(fundamental_snapshot):
        raise ValueError("common-equity valuation requires the current financing lease split")
    authenticate_cash_capex_contract(
        contract,
        fundamental_snapshot,
        session=session,
        filing_documents_by_id=filing_documents_by_id,
        object_store=object_store,
        decision_as_of=decision_as_of or utc_now(),
        subject_security=subject_security,
    )
    if contract.dcf_calculation_lineage is not None:
        _validate_nonrecurring_receipt_bridge(
            contract.dcf_calculation_lineage.scenario, fundamental_snapshot
        )
    if current_price is None or capital_structure is None or current_capital is None:
        raise ValueError("typed valuation contract requires a current capital-structure snapshot")
    if scenario.reference_price.value != current_price:
        raise ValueError("valuation reference price does not match the current review price")
    if scenario.share_schedule.current_shares.value != capital_structure.current_shares:
        raise ValueError("selected current shares do not match the capital snapshot")
    if (
        scenario.share_schedule.current_shares.share_count_definition
        != ShareCountDefinition.CURRENT_OUTSTANDING
    ):
        raise ValueError("capital snapshot requires point-in-time current outstanding shares")
    if scenario.capital_structure.gross_debt.value != capital_structure.debt:
        raise ValueError("selected gross debt does not match the capital snapshot")
    if scenario.capital_structure.cash.value != capital_structure.cash:
        raise ValueError("selected cash does not match the capital snapshot")
    selected_claims = scenario.capital_structure.other_senior_claims
    if verified_additional_claims < 0:
        raise ValueError("verified additional claims must be nonnegative")
    if (
        selected_claims is None
        or selected_claims.value
        != capital_structure.other_senior_claims + verified_additional_claims + ownership_reserve
    ):
        raise ValueError("selected senior claims do not match the capital snapshot")
    if scenario.capital_structure.debt_definition != DebtDefinition.GROSS_DEBT:
        raise ValueError("target-price publication must bridge gross debt and cash")
    if capital_structure.calculation_version == BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION:
        bound = capital_debt_assumption(fundamental_snapshot) if fundamental_snapshot else None
        debt_metric = scenario.capital_structure.gross_debt
        lineage_source = scenario.source_assumption_snapshot
        bounded_model = lineage_source.get("bounded_capital_event_contract")
        if (
            bound is None
            or fundamental_snapshot is None
            or not capital_inputs_are_compatible(capital_structure, fundamental_snapshot)
            or debt_metric.status != MetricStatus.ASSUMED
            or debt_metric.assumption_label != bound["assumption_label"]
            or debt_metric.source is None
            or debt_metric.source.document != bound["accession"]
            or bound["source_metric_id"] not in debt_metric.source_metric_ids
            or lineage_source.get("capital_debt_evidence_hash") != bound["evidence_hash"]
            or bounded_model not in {"cash_merger_issuer_target.v1", "fixed_stress_event.v1"}
            or scenario.method != ValuationMethod.BASE_DOWNSIDE_SCENARIO
            or scenario.target != ValuationTarget.ENTERPRISE_VALUE
            or contract.dcf_calculation_lineage is not None
            or verified_additional_claims != 0
        ):
            raise ValueError("bounded capital requires matching explicit source-backed assumption")
        try:
            endpoints = json.loads(lineage_source["capital_debt_endpoints"])
            if len(endpoints) != 2:
                raise ValueError("both debt endpoints required")
            for endpoint, name in zip(endpoints, ("lower_bound", "upper_bound"), strict=True):
                debt = Decimal(bound[name])
                base = contract.base_equity_value.value + (
                    capital_structure.debt - debt
                    if bounded_model == "fixed_stress_event.v1"
                    else Decimal("0")
                )
                downside = contract.downside_equity_value.value + capital_structure.debt - debt
                shares = scenario.share_schedule.projected_shares.value
                ceiling = reward_risk_entry_ceiling(base / shares, downside / shares)
                expected = {
                    "endpoint": name,
                    "debt": str(debt),
                    "base_equity_value": str(base),
                    "downside_equity_value": str(downside),
                    "base_value_per_share": str(base / shares),
                    "downside_value_per_share": str(downside / shares),
                    "derived_entry_ceiling": str(ceiling),
                    "crosses_entry_ceiling": current_price > ceiling,
                }
                if endpoint != expected or downside <= 0 or base <= downside:
                    raise ValueError("debt endpoints do not reproduce")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("bounded capital requires reproducible event debt endpoints") from exc

    lineage = contract.dcf_calculation_lineage
    if lineage is not None:
        source = lineage.scenario
        if (
            source.cash_flow_periods is None
            or source.discount_rate is None
            or source.terminal_growth is None
            or source.first_year_convention is None
        ):
            raise ValueError("DCF target lineage requires complete DCF inputs")
        terminal_cash = source.cash_flow_periods.terminal_cash.value
        equity_values = tuple(
            target_equity_value(
                discounted_cash_flow_value(
                    source.selected_cash_flow.value,
                    growth,
                    source.explicit_forecast_years,
                    source.discount_rate,
                    source.terminal_growth,
                    source.first_year_convention,
                    terminal_cash,
                ),
                source,
            )
            for growth in (lineage.base_growth, lineage.downside_growth)
        )
        if equity_values != (
            contract.base_equity_value.value,
            contract.downside_equity_value.value,
        ):
            raise ValueError("DCF target values do not reproduce from their calculation lineage")

    future_shares = scenario.share_schedule.projected_shares
    base_value = per_share_value(contract.base_equity_value.value, future_shares)
    downside_value = per_share_value(contract.downside_equity_value.value, future_shares)
    supplied_base = _decimal_or_none(assumptions.get("base_value_per_share"))
    supplied_downside = _decimal_or_none(assumptions.get("downside_value_per_share"))
    if supplied_base is not None and supplied_base != base_value:
        raise ValueError("base target price does not reconcile to equity value and shares")
    if supplied_downside is not None and supplied_downside != downside_value:
        raise ValueError("downside target price does not reconcile to equity value and shares")
    narrative = assumptions.get("valuation_narrative")
    if narrative is not None:
        assert_narrative_valid(
            str(narrative),
            NarrativeContext(
                debt_definition=scenario.capital_structure.debt_definition,
                sbc_method=scenario.sbc_method,
                selected_cash_flow_label=scenario.selected_cash_flow.metric_name,
                valuation_method=scenario.method,
                target_price_method=scenario.method.value,
                target_price_horizon=scenario.time_horizon,
                target_price_assumptions=tuple(scenario.source_assumption_snapshot.values()),
                structured_currency_values={
                    "base_equity_value": contract.base_equity_value.value,
                    "downside_equity_value": contract.downside_equity_value.value,
                    "base_target_price": base_value,
                    "downside_target_price": downside_value,
                },
            ),
        )
    return contract, base_value, downside_value


def create_valuation_run(
    session: Session,
    candidate: Candidate,
    contract: TargetPriceContract | None,
    *,
    current_price: Decimal | None,
    base_value: Decimal | None,
    downside_value: Decimal | None,
    assumptions: dict[str, Any],
) -> ValuationRun | None:
    if current_price is None or base_value is None or downside_value is None or contract is None:
        return None
    scenario = contract.scenario
    current_contract_payload = contract.model_dump(mode="json")
    current_sensitivities = dict(assumptions.get("sensitivities", {}))
    difference_report: dict[str, Any] | None = None
    matched_scenario_lineage = False
    prior_valuations = list(
        session.scalars(
            select(ValuationRun)
            .where(ValuationRun.candidate_id == candidate.id)
            .order_by(ValuationRun.as_of.desc())
        )
    )
    for prior in prior_valuations:
        prior_payload = (prior.inputs or {}).get("scenario")
        if not isinstance(prior_payload, dict):
            continue
        prior_scenario = ValuationScenario.model_validate(prior_payload)
        if prior_scenario.scenario_id != scenario.scenario_id:
            continue
        matched_scenario_lineage = True
        prior_contract_payload = {
            "scenario": prior_payload,
            "base_equity_value": (prior.inputs or {}).get("base_equity_value"),
            "downside_equity_value": (prior.inputs or {}).get("downside_equity_value"),
            "dcf_calculation_lineage": (prior.inputs or {}).get("dcf_calculation_lineage"),
        }
        if prior_scenario.version == scenario.version:
            if (
                prior_contract_payload != current_contract_payload
                or prior.sensitivities != current_sensitivities
            ):
                raise ValueError(
                    "scenario inputs changed without incrementing the scenario version"
                )
            break
        difference_report = assumption_payload_difference_report(
            scenario_id=scenario.scenario_id,
            previous_version=prior_scenario.version,
            current_version=scenario.version,
            previous=prior_contract_payload,
            current=current_contract_payload,
        ).model_dump(mode="json")
        sensitivity_changes = assumption_payload_difference_report(
            scenario_id=scenario.scenario_id,
            previous_version=prior_scenario.version,
            current_version=scenario.version,
            previous={"sensitivities": prior.sensitivities},
            current={"sensitivities": current_sensitivities},
        ).model_dump(mode="json")["changes"]
        difference_report["changes"].extend(sensitivity_changes)
        break
    if prior_valuations and not matched_scenario_lineage:
        raise ValueError(
            "scenario ID changed without an explicit lineage; preserve the scenario ID "
            "and increment its version so assumptions can be diffed"
        )
    valuation = ValuationRun(
        candidate_id=candidate.id,
        method=scenario.method.value,
        as_of=utc_now(),
        inputs={
            "scenario": scenario.model_dump(mode="json"),
            "base_equity_value": contract.base_equity_value.model_dump(mode="json"),
            "downside_equity_value": contract.downside_equity_value.model_dump(mode="json"),
            "dcf_calculation_lineage": (
                contract.dcf_calculation_lineage.model_dump(mode="json")
                if contract.dcf_calculation_lineage is not None
                else None
            ),
            "assumption_difference_report": difference_report,
            "sensitivities": current_sensitivities,
        },
        outputs={
            "base_value_per_share": str(base_value),
            "downside_value_per_share": str(downside_value),
            "upside_fraction": str(base_value / current_price - 1),
            "downside_fraction": str(max(1 - downside_value / current_price, Decimal("0"))),
            "entry_ceiling": str(
                reward_risk_entry_ceiling(
                    base_value,
                    downside_value,
                    MODERATE_RISK_POLICY.required_reward_risk,
                )
            ),
            "selected_future_share_count": scenario.share_schedule.projected_shares.model_dump(
                mode="json"
            ),
            "method": scenario.method.value,
            "time_horizon": scenario.time_horizon,
            "cash_flow_definition": scenario.selected_cash_flow.metric_name,
            "debt_definition": scenario.capital_structure.debt_definition.value,
            "source_assumption_snapshot": scenario.source_assumption_snapshot,
        },
        sensitivities=current_sensitivities,
        calculation_version="scenario-valuation.v2",
        valid=base_value > downside_value,
    )
    session.add(valuation)
    session.flush()
    return valuation


def build_research_packet(
    candidate: Candidate,
    security: Security,
    evidence: list[EvidenceItem],
    *,
    priority: dict[str, Any],
    assumptions: dict[str, Any],
    falsifiers: list[Any],
    input_hash: str,
    valuation: ValuationRun | None,
    valuation_contract: TargetPriceContract | None,
    capital_structure: CapitalStructureSnapshot | None,
    current_capital: CurrentCapitalBridge | None,
    decision_sensitivity: dict[str, Any],
    valuation_role: str | None,
    fundamental_snapshot: FundamentalSnapshot | None = None,
) -> dict[str, Any]:
    event_case = assumptions.get("underwriting_basis") == "event_source_bounded"
    case_claims, case_ids = (
        current_event_case_claims(
            evidence,
            candidate=candidate,
            security=security,
            fundamentals=fundamental_snapshot,
            capital=capital_structure,
            current=current_capital,
            contract=valuation_contract,
            assumptions=assumptions,
        )
        if event_case
        else ({}, set())
    )
    return {
        "input_hash": input_hash,
        "ticker": security.ticker,
        "detector_type": candidate.detector_type.value if candidate.detector_type else None,
        "variant_wedge": case_claims.get(
            "variant_wedge", priority.get("variant_wedge", candidate.why_surfaced)
        ),
        "market_implied_assumption": case_claims.get(
            "market_implied_assumption", priority.get("market_implied_assumption")
        ),
        "economic_mechanism": case_claims.get(
            "economic_mechanism", priority.get("economic_mechanism")
        ),
        "downside_mechanism": priority.get("downside_mechanism", candidate.first_rejection),
        "falsifiers": falsifiers,
        "catalyst_or_evidence_window": assumptions.get("catalyst_or_evidence_window"),
        "assumptions": assumptions,
        "decision_sensitivity": decision_sensitivity,
        "valuation_role": valuation_role,
        "evidence": [
            {
                "id": str(item.id),
                "role": item.role.value,
                "status": item.status,
                "statement": item.statement,
                "source_url": item.source_url,
                "document_id": str(item.document_id) if item.document_id else None,
                "claim_id": str(item.claim_id) if item.claim_id else None,
                "evidence_text": item.evidence_text,
                "confidence": item.confidence,
                "provenance": {
                    key: value
                    for key, value in (
                        item.provenance if isinstance(item.provenance, dict) else {}
                    ).items()
                    if not event_case or str(item.id) in case_ids or key != "supports_case_pillars"
                },
            }
            for item in evidence
            if not event_case
            or item.evidence_type != CASE_EVIDENCE_TYPE
            or str(item.id) in case_ids
        ],
        "valuation_run_id": str(valuation.id) if valuation else None,
        "valuation": (
            {
                "scenario_id": valuation_contract.scenario.scenario_id,
                "scenario_version": valuation_contract.scenario.version,
                "inputs": valuation.inputs,
                "outputs": valuation.outputs,
                "calculation_version": valuation.calculation_version,
                "valid": valuation.valid,
            }
            if valuation and valuation_contract
            else None
        ),
        "capital_structure_snapshot": (
            {
                "id": str(capital_structure.id),
                "as_of": (
                    security.market_data_as_of.isoformat()
                    if security.market_data_as_of
                    else capital_structure.as_of.isoformat()
                ),
                "static_snapshot_as_of": capital_structure.as_of.isoformat(),
                "reference_price": str(current_capital.price),
                "selected_shares": str(capital_structure.current_shares),
                "share_count_definition": "current_outstanding",
                "market_cap": str(current_capital.market_cap),
                "cash": str(capital_structure.cash),
                "gross_debt": str(capital_structure.debt),
                "debt_basis": (
                    "source_supported_upper_bound_assumption"
                    if capital_structure.calculation_version
                    == BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION
                    else "normalized_debt"
                ),
                "debt_assumption": (
                    capital_debt_assumption(fundamental_snapshot)
                    if fundamental_snapshot is not None
                    and capital_structure.calculation_version
                    == BOUNDED_CAPITAL_STRUCTURE_CALCULATION_VERSION
                    else None
                ),
                "calculation_version": capital_structure.calculation_version,
                "source_document_ids": capital_structure.source_document_ids,
                "net_debt": str(capital_structure.debt - capital_structure.cash),
                "other_senior_claims": str(capital_structure.other_senior_claims),
                "enterprise_value": str(current_capital.enterprise_value),
            }
            if capital_structure and current_capital
            else None
        ),
    }


def _add_missing_values_failure(assumptions: dict[str, Any], readiness: list[str]) -> None:
    if _decimal_or_none(assumptions.get("base_value_per_share")) is None or (
        _decimal_or_none(assumptions.get("downside_value_per_share")) is None
    ):
        readiness.append("missing_base_and_downside_values")


def _decimal_or_none(value: object) -> Decimal | None:
    return None if value is None or value == "" else Decimal(str(value))
