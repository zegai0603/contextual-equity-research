from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    DetectorRun,
    FeatureSnapshot,
    FundamentalSnapshot,
    Security,
    SecurityEligibilitySnapshot,
)
from quant_research.domain.enums import (
    CandidateStatus,
    DetectorType,
    EvidenceRole,
    OpportunityOrigin,
)
from quant_research.domain.financials import (
    CapitalClaim,
    CashFlowTreatments,
    CashStatus,
    FinancialMetric,
    GAAPStatus,
    LeverageStatus,
    MetricStatus,
    MetricUnit,
    PeriodType,
    SBCTreatment,
    ShareCountDefinition,
    SourceReference,
)
from quant_research.domain.source_schemas import DetectorFinding, EvidenceFinding
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.capital import selected_capital_metric
from quant_research.processing.companyfacts.facts import (
    financial_component_source_metrics,
    financial_source_metric,
)
from quant_research.processing.noncontrolling_reserve import noncontrolling_reserve_basis
from quant_research.processing.reverse_cash_flows import (
    CashFlowSelection,
    metric_unit,
    nonrecurring_operating_receipt_metric,
    select_cash_flows,
    unavailable_input,
)
from quant_research.processing.reverse_expectations import (
    parent_earnings_finding,
    reverse_expectations_finding,
)
from quant_research.processing.share_basis import reconcile_share_basis
from quant_research.processing.valuation import ReverseDCFOutOfBoundsError
from quant_research.services.coverage_authentication import (
    claims_coverage_screen,
    complete_economic_capex,
    economic_sbc_is_authenticated,
    has_economic_sbc_signal,
    resolved_capex_coverage,
)
from quant_research.services.detector_scan_context import (
    COMPLETE_NEGATIVE_SCREEN,
    DISCOVERY_RESCAN_DELTA_LIMIT,
    assess_security_eligibility_at,
    candidate_replacement_delta,
    discovery_input_fingerprint,
    eligibility_input_lineage,
    expire_superseded_screen_candidates,
    load_detector_scan_context,
    negative_screen_fingerprints,
)
from quant_research.services.filing_coverage import (
    CoverageFreshness,
    sec_feed_evidence_scope,
)
from quant_research.services.fundamentals import (
    CurrentCapitalBridge,
    capital_bridge_at_price,
    capital_debt_assumption,
    capital_inputs_are_compatible,
    cash_interest_assessment_supports_valuation,
    has_reported_noncontrolling_interests,
    has_unreconciled_current_financing_claims,
    is_stale_normalizer,
    listed_share_count,
    untagged_cash_interest_assessment,
)
from quant_research.services.research_candidates import finding_qualifies_for_candidate
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_intents import (
    lock_security_candidates,
    research_only_candidate_ids,
)
from quant_research.services.research_workflow import ResearchWorkflow
from quant_research.services.reverse_expectations_inputs import (
    ReverseExpectationsInputs,
    preload_reverse_expectations_inputs,
)
from quant_research.services.review import CandidateStatusChange, ReviewService
from quant_research.services.sec_evidence_resolution import (
    PPE_ONLY_CAPEX_RESERVE_CONTRACT,
    TREASURY_CASH_YIELD_FALLBACK_METHOD,
    accepted_assumed_capex_forecast,
    accepted_ppe_only_capex_reserve,
    authenticated_parent_earnings_model,
    refused_capex_reserve_reason,
    resolved_treasury_income_assessment,
    treasury_assessment_supports_valuation,
)
from quant_research.services.universe import EligibilityStatus

REVERSE_EXPECTATIONS_CALCULATION_VERSION = "reverse-expectations.v42"
REVERSE_SCAN_BATCH_SIZE = 25
POINT_IN_TIME_INPUT_CONTRACT = "detector-point-in-time-inputs.v1"
_PREPARATION_CANDIDATE_STATUSES = (
    CandidateStatus.SCORED,
    CandidateStatus.DAILY_QUEUE,
    CandidateStatus.EVIDENCE_GATHERING,
    CandidateStatus.VALUATION_READY,
    CandidateStatus.READY_FOR_REVIEW,
)


def _reverse_input_fingerprint(
    security: Security,
    eligibility: SecurityEligibilitySnapshot | None,
    inputs: ReverseExpectationsInputs,
    as_of: datetime,
) -> str:
    fundamentals = inputs.fundamentals
    capital = inputs.capital
    price = inputs.price
    from quant_research.services.filing_coverage import discovery_coverage_is_fresh

    coverage_fresh = fundamentals is not None and discovery_coverage_is_fresh(fundamentals, as_of)
    return discovery_input_fingerprint(
        {
            "contract": "reverse-expectations-discovery-input.v2",
            "filing_inventory_fresh": coverage_fresh,
            "security_inputs_used": {
                "id": str(security.id),
                "cik": security.cik,
                "adr_ratio": str(security.adr_ratio) if security.adr_ratio is not None else None,
                "adr_ratio_as_of": (
                    aware_datetime(security.adr_ratio_as_of).isoformat()
                    if security.adr_ratio_as_of is not None
                    else None
                ),
                "adr_ratio_source": security.adr_ratio_source,
            },
            "eligibility": eligibility_input_lineage(eligibility),
            "fundamentals": (
                {
                    "id": str(fundamentals.id),
                    "as_of": aware_datetime(fundamentals.as_of).isoformat(),
                    "period_end": (
                        fundamentals.period_end.isoformat()
                        if fundamentals.period_end is not None
                        else None
                    ),
                    "fiscal_period": fundamentals.fiscal_period,
                    "metrics": fundamentals.metrics,
                    "source_document_ids": fundamentals.source_document_ids,
                    "calculation_version": fundamentals.calculation_version,
                }
                if fundamentals is not None
                else None
            ),
            "capital": (
                {
                    "id": str(capital.id),
                    "as_of": aware_datetime(capital.as_of).isoformat(),
                    "price": str(capital.price),
                    "current_shares": str(capital.current_shares),
                    "market_cap": str(capital.market_cap),
                    "cash": str(capital.cash),
                    "debt": str(capital.debt),
                    "other_senior_claims": str(capital.other_senior_claims),
                    "enterprise_value": str(capital.enterprise_value),
                    "source_document_ids": capital.source_document_ids,
                    "calculation_version": capital.calculation_version,
                }
                if capital is not None
                else None
            ),
            "price": (
                {
                    "value": str(price[0]),
                    "as_of": aware_datetime(price[1]).isoformat(),
                    "price_bar_id": price[2],
                }
                if price is not None
                else None
            ),
            "maturity": inputs.maturity.value,
        }
    )


def _negative_screen_fingerprint(
    fingerprint: str | None, inputs: ReverseExpectationsInputs | None, as_of: datetime
) -> str | None:
    from quant_research.services.filing_coverage import discovery_coverage_is_fresh
    from quant_research.services.sec_filing_evidence import filing_source_document_ids

    if (
        fingerprint is None
        or inputs is None
        or inputs.fundamentals is None
        or inputs.fundamentals.calculation_version != COMPANYFACTS_CALCULATION_VERSION
    ):
        return None
    manifest = inputs.fundamentals.metrics.get("sec_filing_evidence_manifest")
    if not isinstance(manifest, dict) or manifest.get("complete") is not True:
        return None
    if not discovery_coverage_is_fresh(inputs.fundamentals, as_of):
        return None
    document_ids = {
        str(identity) for identity in filing_source_document_ids(inputs.fundamentals.metrics)
    }
    if not document_ids or not document_ids <= inputs.filing_documents_by_id.keys():
        return None
    return discovery_input_fingerprint(
        {
            "contract": COMPLETE_NEGATIVE_SCREEN,
            "runtime_revision": os.environ.get("SOURCE_REVISION"),
            "producer": COMPANYFACTS_CALCULATION_VERSION,
            "input_fingerprint": fingerprint,
            "documents": {
                identity: {
                    **{
                        name: getattr(document, name)
                        for name in (
                            "provider_id",
                            "canonical_url",
                            "object_key",
                            "sha256",
                            "normalized_text_sha256",
                            "provider_metadata",
                            "content_type",
                        )
                    },
                    "source_id": str(document.source_id),
                    "source_authority": {
                        "name": document.source.name,
                        "source_type": document.source.source_type.value,
                        "evidence_tier": document.source.evidence_tier.value,
                    },
                    "normalized_text_digest": sha256(document.normalized_text.encode()).hexdigest(),
                    "clocks": {
                        name: aware_datetime(getattr(document, name)).isoformat()
                        for name in (
                            "published_at",
                            "effective_at",
                            "first_seen_at",
                            "retrieved_at",
                        )
                    },
                }
                for identity in sorted(document_ids)
                for document in (inputs.filing_documents_by_id[identity],)
            },
        }
    )


@dataclass(frozen=True)
class _ReverseQuality:
    missing_core: tuple[str, ...]
    adjustments: tuple[str, ...]
    penalty: float
    material_transition_cash_unreconciled: bool
    cash_flow_quality: object
    capex_coverage: object
    cash_bridge_unreconciled: bool = False
    treasury_income_assessment: object = None
    cash_interest_assessment: object = None

    @property
    def untagged_cash_interest(self) -> dict[str, Any] | None:
        """The accepted zero-add-back receipt, or None when interest needs no assumption."""
        assessment = self.cash_interest_assessment
        return (
            assessment
            if isinstance(assessment, dict)
            and "untagged_cash_interest_zero_add_back" in self.adjustments
            else None
        )

    @property
    def ppe_only_capex_reserve(self) -> dict[str, Any] | None:
        """The accepted PP&E-only capex reserve receipt, or None when capex needs none."""
        # The adjustment is recorded only after the selected capex value reproduced.
        reserve = accepted_assumed_capex_forecast(self.capex_coverage)
        return (
            reserve
            if reserve is not None
            and reserve["contract"] == PPE_ONLY_CAPEX_RESERVE_CONTRACT
            and "assumed_ppe_only_capex_reserve_deducted" in self.adjustments
            else None
        )


def _assess_reverse_quality(
    fundamentals: FundamentalSnapshot,
    capital: CapitalStructureSnapshot,
    flows: CashFlowSelection,
    *,
    has_source_bounded_sbc_treatment: bool,
    common_equity_claims_review_required: bool,
    capex_coverage: object | None = None,
    treasury_income_assessment: object = None,
    cash_interest_assessment: object = None,
) -> _ReverseQuality | None:
    missing_core: list[str] = []
    adjustments: list[str] = []
    penalty = 0.0
    cash_bridge_unreconciled = False
    if not treasury_assessment_supports_valuation(treasury_income_assessment):
        missing_core.append("Treasury income normalization for the endogenous-growth model")
        adjustments.append("treasury_income_requires_endogenous_model_reconciliation")
        cash_bridge_unreconciled = True
    elif isinstance(treasury_income_assessment, dict) and (
        treasury_income_assessment["status"] == "assumed"
    ):
        # The assumed forecast is deducted from operating cash flow instead of blocking.
        adjustments.append(
            "treasury_income_cash_yield_fallback_deducted"
            if treasury_income_assessment["method"] == TREASURY_CASH_YIELD_FALLBACK_METHOD
            else "treasury_income_assumed_forecast_deducted"
        )
    if has_reported_noncontrolling_interests(fundamentals) and (
        noncontrolling_reserve_basis(fundamentals.metrics) is None
    ):
        # A bounded reserve is deducted by the valuation instead; only an unbounded
        # outside interest stays an ownership gap.
        missing_core.append("Parent ownership valuation of consolidated cash flow")
        adjustments.append("noncontrolling_ownership_outside_automatic_model_coverage")
    if has_unreconciled_current_financing_claims(fundamentals):
        missing_core.append("Current financing lease split within reported lease liabilities")
        adjustments.append("current_financing_claims_outside_automatic_model_coverage")
    if capital_debt_assumption(fundamentals) is not None:
        missing_core.append("Source-bounded capital sensitivity for the selected valuation model")
        adjustments.append("unclassified_liability_bound_requires_model_sensitivity")
        cash_bridge_unreconciled = True
    if selected_capital_metric(fundamentals.metrics, "cash").get("status") == "assumed":
        missing_core.append("Repurchase cash and share bound for the endogenous-growth model")
        adjustments.append("assumed_capital_proxy_requires_model_sensitivity")
        cash_bridge_unreconciled = True
    operating_key, capex_key = flows.selected_keys[:2]
    current_year = operating_key.endswith("_ltm") and capex_key.endswith("_ltm")
    if not current_year:
        operating = fundamentals.metrics.get(operating_key, {})
        try:
            start = date.fromisoformat(str(operating.get("start")))
            end = date.fromisoformat(str(operating.get("end")))
            current_year = (
                350 <= (end - start).days <= 380
                and fundamentals.metrics.get("cash", {}).get("end") == end.isoformat()
                and 0 <= (fundamentals.as_of.date() - end).days <= 550
            )
        except (TypeError, ValueError):
            current_year = False
    if not current_year:
        missing_core.append("Current LTM owner-cash-flow bridge")
        cash_bridge_unreconciled = True
    if capital.debt > 0 and flows.interest_paid_value is None:
        if cash_interest_assessment_supports_valuation(cash_interest_assessment, capital.debt):
            # US GAAP keeps interest paid in OCF: no add-back instead of a hold.
            adjustments.append("untagged_cash_interest_zero_add_back")
        else:
            missing_core.append("Current cash-interest add-back")
            cash_bridge_unreconciled = True
    if flows.restructuring_value is None or flows.tra_value is None:
        adjustments.append("untagged_transition_cash_retained_in_reported_ocf")
    if flows.tra_value not in (None, Decimal("0")):
        missing_core.append("TRA cash-flow statement incidence and common-equity treatment")
        adjustments.append("tra_cash_incidence_unverified")
        penalty += 4
    if flows.restructuring_value not in (None, Decimal("0")):
        missing_core.append("Restructuring cash-flow incidence and recurrence")
        adjustments.append("restructuring_cash_incidence_unverified")
        penalty += 4
    cash_flow_quality = fundamentals.metrics.get("cash_flow_quality", {})
    if isinstance(cash_flow_quality, dict):
        status = cash_flow_quality.get("status")
        if status == "normalization_required":
            receipt_coverage = fundamentals.metrics.get(
                "nonrecurring_operating_cash_receipts_coverage", {}
            )
            missing_core.append(
                "Source-linked timing and incidence of nonrecurring operating cash receipts"
                if isinstance(receipt_coverage, dict)
                and receipt_coverage.get("status") == "partial"
                else "Normalized owner cash flow when reported OCF diverges from earnings"
            )
            adjustments.append("reported_ocf_requires_normalization")
            cash_bridge_unreconciled = True
        if status == "not_assessed":
            adjustments.append("cash_flow_quality_not_assessed")
            penalty += 4
    capex_payload = fundamentals.metrics.get(capex_key, {})
    selected_capex_coverage = (
        capex_coverage
        if capex_coverage is not None
        else capex_payload.get("coverage", {})
        if isinstance(capex_payload, dict)
        else {}
    )
    if isinstance(selected_capex_coverage, dict):
        if selected_capex_coverage.get("cash_normalization", {}).get("status") == (
            "normalization_required"
        ):
            review = selected_capex_coverage["cash_normalization"]
            reason = str(
                review.get("reason", "nonrecurring_operating_cash_receipt_reconciliation_required")
            )
            missing_core.append(
                "Source-linked operating customer-deposit refund reconciliation"
                if reason == "operating_customer_deposit_refund_reconciliation_required"
                else "Source-linked nonrecurring operating cash reconciliation"
            )
            adjustments.append(reason)
            cash_bridge_unreconciled = True
        capex_status = selected_capex_coverage.get("status")
        if capex_status == "partial":
            adjustments.append("economic_capex_coverage_partial")
            cash_bridge_unreconciled = True
        if not complete_economic_capex(selected_capex_coverage):
            if (
                accepted_ppe_only_capex_reserve(
                    selected_capex_coverage,
                    capex_payload.get("value") if isinstance(capex_payload, dict) else None,
                )
                is not None
            ):
                # The assumed reserve is deducted from owner cash flow instead of holding.
                adjustments.append("assumed_ppe_only_capex_reserve_deducted")
            else:
                missing_core.append("Complete economic-capex bridge")
                adjustments.append("economic_capex_completeness_unverified")
                refusal = refused_capex_reserve_reason(selected_capex_coverage)
                if refusal is not None:
                    adjustments.append(refusal)
                penalty += 4
    if common_equity_claims_review_required:
        missing_core.append(
            "Pro-forma acquisitions, commitments and other mandatory common-equity claims review"
        )
        adjustments.append("pro_forma_common_equity_claims_event_detected")
        penalty += 4
    if not has_source_bounded_sbc_treatment:
        missing_core.append(
            "Sourced forward dilution schedule or sourced SBC economic-cost deduction"
        )
        adjustments.append("source_bounded_sbc_treatment_unavailable")
        penalty += 4
    suffix = "_ltm" if flows.selected_keys[0].endswith("_ltm") else ""
    if (
        has_economic_sbc_signal(fundamentals.metrics, suffix)
        and not has_source_bounded_sbc_treatment
    ):
        cash_bridge_unreconciled = True
    return _ReverseQuality(
        missing_core=tuple(dict.fromkeys(missing_core)),
        adjustments=tuple(adjustments),
        penalty=penalty,
        material_transition_cash_unreconciled=(
            flows.restructuring_value not in (None, Decimal("0"))
            or flows.tra_value not in (None, Decimal("0"))
        ),
        cash_flow_quality=cash_flow_quality,
        capex_coverage=selected_capex_coverage,
        cash_bridge_unreconciled=cash_bridge_unreconciled,
        treasury_income_assessment=treasury_income_assessment,
        cash_interest_assessment=cash_interest_assessment,
    )


def _cash_assumption_text(flows: CashFlowSelection) -> tuple[list[str], str]:
    absent = [
        label
        for label, value in (
            ("restructuring", flows.restructuring_value),
            ("TRA", flows.tra_value),
        )
        if value is None
    ]
    assumption = (
        f" No addback is made for untagged {', '.join(absent)} cash payments; any such cash "
        "remains conservatively captured in reported operating cash flow."
        if absent
        else ""
    )
    if flows.tra_value not in (None, Decimal("0")):
        assumption += (
            " Tagged TRA cash is not deducted again from operating cash flow until its "
            "cash-flow-statement incidence and common-equity treatment are verified."
        )
    return absent, assumption


def _reverse_evidence(
    *,
    security: Security,
    fundamentals: FundamentalSnapshot,
    capital: CapitalStructureSnapshot,
    current_capital: CurrentCapitalBridge,
    flows: CashFlowSelection,
    quality: _ReverseQuality,
    price_as_of: datetime,
    price_bar_id: str | None,
    as_of: datetime,
    share_quality: object,
    common_equity_claims_screen: dict[str, object],
) -> tuple[EvidenceFinding, EvidenceFinding]:
    source_url = (
        f"https://data.sec.gov/api/xbrl/companyfacts/CIK{security.cik.zfill(10)}.json"
        if security.cik
        else None
    )
    absent, assumption = _cash_assumption_text(flows)
    treasury = quality.treasury_income_assessment
    if (
        isinstance(treasury, dict)
        and treasury.get("status") == "assumed"
        and not quality.cash_bridge_unreconciled
        and not quality.material_transition_cash_unreconciled
    ):
        assumption += (
            f" An assumed recurring treasury-income forecast of {treasury['value']} "
            f"({treasury['method']}) is deducted from operating cash flow; paid interest is "
            "retained with no after-tax add-back."
        )
    untagged_interest = quality.untagged_cash_interest
    if (
        untagged_interest is not None
        and not quality.cash_bridge_unreconciled
        and not quality.material_transition_cash_unreconciled
    ):
        assumption += (
            " No cash-interest-paid fact is tagged although reported debt is outstanding; "
            "interest paid stays inside US-GAAP operating cash flow and no after-tax interest "
            "is added back."
        )
    capex_reserve = quality.ppe_only_capex_reserve
    if (
        capex_reserve is not None
        and not quality.cash_bridge_unreconciled
        and not quality.material_transition_cash_unreconciled
    ):
        assumption += (
            " Capex coverage is PP&E only; an assumed capex reserve of "
            f"{capex_reserve['reserve_amount']} (the larger of LTM unspecified net investing "
            f"receipts and {Decimal(capex_reserve['reserve_rate']):.0%} of LTM PP&E capex) is "
            "deducted from operating cash flow."
        )
    interest_text = (
        str(flows.interest_paid_value) if flows.interest_paid_value is not None else "unavailable"
    )
    cash_evidence = EvidenceFinding(
        role=EvidenceRole.CORE,
        evidence_type="sec_xbrl_cash_flow_bridge",
        statement=(
            f"SEC XBRL-derived cash-flow bridge uses operating cash flow {flows.operating_cash}, "
            f"economic capex {flows.capex}, cash interest "
            f"{interest_text}, "
            f"restructuring "
            f"cash {flows.restructuring}, and TRA payments {flows.tra_payments}.{assumption}"
        ),
        source_url=source_url,
        evidence_text=None,
        confidence=0.95,
        provenance={
            "fundamental_snapshot_id": str(fundamentals.id),
            "source_document_ids": fundamentals.source_document_ids,
            "selected_metric_keys": list(flows.selected_keys),
            "metrics": {name: fundamentals.metrics.get(name) for name in flows.selected_keys},
            "cash_flow_quality": quality.cash_flow_quality,
            "customer_cash_advance_funding": flows.customer_funding,
            "nonrecurring_operating_cash_receipts_ltm": fundamentals.metrics.get(
                "nonrecurring_operating_cash_receipts_ltm"
            ),
            "nonrecurring_operating_cash_receipts_coverage": fundamentals.metrics.get(
                "nonrecurring_operating_cash_receipts_coverage"
            ),
            "capital_expenditure_coverage": quality.capex_coverage,
            "treasury_income_assessment": quality.treasury_income_assessment,
            "cash_interest_assessment": quality.cash_interest_assessment,
            "untagged_transition_cash_treatment": {
                "categories": absent,
                "reported_cash_flow_metric": flows.selected_keys[0],
                "treatment": "no_addback_retained_in_reported_ocf",
            },
            "economic_capex_bridge": (
                {
                    "metric": flows.selected_keys[1],
                    "unit": metric_unit(fundamentals.metrics, flows.selected_keys[1]),
                    "metric_payload": fundamentals.metrics.get(flows.selected_keys[1]),
                    "source_document_ids": fundamentals.source_document_ids,
                    "coverage": quality.capex_coverage,
                }
                if complete_economic_capex(quality.capex_coverage)
                else None
            ),
            "supports_case_pillars": ["variant_wedge", "economic_mechanism"],
        },
    )
    debt_assumption = capital_debt_assumption(fundamentals)
    debt_label = "assumed liability upper bound" if debt_assumption else "debt"
    capital_evidence = EvidenceFinding(
        role=EvidenceRole.CORE,
        evidence_type="common_equity_bridge",
        statement=(
            f"At {price_as_of}, market cap is {current_capital.market_cap}, cash is "
            f"{capital.cash}, {debt_label} "
            f"is {capital.debt}, and enterprise value is "
            f"{current_capital.enterprise_value}."
        ),
        source_url=source_url,
        evidence_text=None,
        confidence=0.95,
        provenance={
            "capital_structure_snapshot_id": str(capital.id),
            "debt_assumption": debt_assumption,
            "fundamental_snapshot_id": str(fundamentals.id),
            "price_bar_id": price_bar_id,
            "price_as_of": aware_datetime(price_as_of).isoformat(),
            "scan_as_of": aware_datetime(as_of).isoformat(),
            "input_contract": POINT_IN_TIME_INPUT_CONTRACT,
            "source_document_ids": capital.source_document_ids,
            "share_count_quality": share_quality,
            "common_equity_claims_screen": common_equity_claims_screen,
            "pro_forma_common_equity_bridge": (
                {
                    "status": "clear",
                    "coverage_contract": common_equity_claims_screen.get("coverage_contract"),
                    "latest_periodic_accession": common_equity_claims_screen.get(
                        "latest_periodic_accession"
                    ),
                    "listed_accessions": common_equity_claims_screen.get("listed_accessions"),
                    "manifest_hash": common_equity_claims_screen.get("manifest_hash"),
                }
                if common_equity_claims_screen.get("status") == "clear"
                else None
            ),
            "calculation_version": capital.calculation_version,
            "supports_case_pillars": ["market_implied_assumption", "economic_mechanism"],
        },
    )
    return cash_evidence, capital_evidence


def _blocked_transition_cash_finding(
    security: Security,
    as_of: datetime,
    inputs: ReverseExpectationsInputs,
    flows: CashFlowSelection,
    quality: _ReverseQuality,
    evidence: tuple[EvidenceFinding, ...],
) -> DetectorFinding:
    cash_bridge = (
        quality.cash_bridge_unreconciled and not quality.material_transition_cash_unreconciled
    )
    return DetectorFinding(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        security_id=security.id,
        as_of=as_of,
        origin_type=OpportunityOrigin.UNIVERSE_SCAN,
        variant_wedge=(
            "Reported cash generation warrants further research, but the current cash-flow "
            "bridge requires source reconciliation before normalized valuation."
            if cash_bridge
            else "Reported cash generation may screen as inexpensive, but tagged transition cash "
            "requires source reconciliation before normalized valuation."
        ),
        market_implied_assumption=(
            "Not calculated: the current economically comparable cash-flow bridge is unresolved."
            if cash_bridge
            else "Not calculated: material restructuring/TRA cash incidence is unresolved."
        ),
        economic_mechanism=(
            "Operating cash generation may support common equity after required reinvestment "
            "and senior claims; reconcile current periods, business scope and cash interest."
            if cash_bridge
            else "The tagged cash payment may be non-recurring, but its statement location, "
            "recurrence, and common-equity incidence must be reconciled first."
        ),
        preliminary_valuation={
            "status": (
                "blocked_unreconciled_cash_bridge"
                if cash_bridge
                else "blocked_unreconciled_transition_cash"
            ),
            "operating_cash_flow": str(flows.operating_cash),
            "capital_expenditure": str(flows.capex),
            "restructuring_cash": str(flows.restructuring),
            "tra_payments": str(flows.tra_payments),
            "quality_adjustments": list(quality.adjustments),
            "treasury_income_assessment": quality.treasury_income_assessment,
        },
        downside_mechanism=(
            "The apparent cash generation may include disposed businesses or omit recurring "
            "investment and senior cash claims."
            if cash_bridge
            else "The tagged payment may recur, accelerate, or sit outside reported operating cash."
        ),
        falsifiers=(
            "Primary-source reconciliation shows the payment is recurring.",
            "The payment or senior claim materially reduces normalized common-equity cash.",
        ),
        evidence=evidence,
        missing_core_evidence=quality.missing_core,
        missing_confirmatory_evidence=("Evidence that operating retention is stabilizing",),
        maturity_status=inputs.maturity,
        research_priority_score=max(35 - quality.penalty, 0),
        calculation_version=REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    )


def assumed_treasury_forecast_metric(forecast: dict[str, Any], as_of: datetime) -> FinancialMetric:
    """Typed source metric for the once-only assumed treasury-income deduction."""
    return FinancialMetric(
        metric_id=f"treasury-forecast:{forecast['source']['accession']}",
        metric_name="assumed_nonoperating_income_forecast_deduction",
        value=Decimal(str(forecast["value"])),
        unit=MetricUnit.CURRENCY,
        currency="USD",
        fiscal_period="recurring_forecast",
        period_type=PeriodType.FORECAST,
        as_of=as_of,
        status=MetricStatus.ASSUMED,
        source=SourceReference(document=",".join(forecast["document_ids"])),
        gaap_status=GAAPStatus.NOT_APPLICABLE,
        capital_claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.NOT_APPLICABLE,
        cash_status=CashStatus.CASH,
        sbc_treatment=SBCTreatment.NOT_APPLICABLE,
        treatments=CashFlowTreatments(),
        confidence=0.82,
        assumption_label=forecast["assumption_label"],
    )


def assumed_capex_reserve_metric(
    reserve: dict[str, Any], fundamentals_id: object, as_of: datetime
) -> FinancialMetric:
    """Typed source metric for the once-only PP&E-only capex reserve deduction."""
    return FinancialMetric(
        metric_id=f"combined-capex-forecast:{fundamentals_id}",
        metric_name="assumed_ppe_only_capex_reserve",
        value=Decimal(str(reserve["reserve_amount"])),
        unit=MetricUnit.CURRENCY,
        currency="USD",
        fiscal_period="recurring_forecast",
        period_type=PeriodType.FORECAST,
        as_of=as_of,
        status=MetricStatus.ASSUMED,
        source=SourceReference(document=",".join(reserve["document_ids"])),
        gaap_status=GAAPStatus.NOT_APPLICABLE,
        capital_claim=CapitalClaim.ENTERPRISE,
        leverage=LeverageStatus.NOT_APPLICABLE,
        cash_status=CashStatus.CASH,
        sbc_treatment=SBCTreatment.NOT_APPLICABLE,
        treatments=CashFlowTreatments(),
        confidence=0.82,
        assumption_label=reserve["assumption_label"],
    )


def _calculated_reverse_finding(
    security: Security,
    as_of: datetime,
    inputs: ReverseExpectationsInputs,
    capital: CapitalStructureSnapshot,
    current_capital: CurrentCapitalBridge,
    flows: CashFlowSelection,
    quality: _ReverseQuality,
    evidence: tuple[EvidenceFinding, ...],
    forward_dilution_schedule: FinancialMetric | None,
) -> DetectorFinding:
    funding = flows.customer_funding
    funding_metric = (
        FinancialMetric(
            metric_id=f"{security.id}:customer-cash-advance-funding",
            metric_name="net_customer_cash_advance_funding_in_investing",
            value=Decimal(str(funding["value"])),
            unit=MetricUnit.CURRENCY,
            currency="USD",
            fiscal_period=f"{funding.get('start')}/{funding.get('end')}",
            period_type=PeriodType.LTM,
            as_of=as_of,
            status=MetricStatus.REPORTED,
            source=SourceReference(
                document=str(funding.get("accession") or funding.get("source_document_id") or ""),
                location=json.dumps(funding, sort_keys=True),
            ),
            gaap_status=GAAPStatus.GAAP,
            capital_claim=CapitalClaim.EQUITY,
            leverage=LeverageStatus.LEVERED,
            cash_status=CashStatus.CASH,
            sbc_treatment=SBCTreatment.NOT_APPLICABLE,
            treatments=CashFlowTreatments(),
            confidence=0.95,
        )
        if funding
        else None
    )
    economic_sbc_payload = (
        inputs.fundamentals.metrics.get(flows.selected_keys[-1])
        if inputs.fundamentals is not None
        and flows.selected_keys[-1].startswith("stock_based_compensation_economic")
        else None
    )
    economic_sbc_metric = (
        financial_source_metric(economic_sbc_payload)
        if isinstance(economic_sbc_payload, dict)
        else None
    )
    assert inputs.fundamentals is not None
    capex_payload = inputs.fundamentals.metrics[flows.selected_keys[1]]
    treasury = quality.treasury_income_assessment
    treasury_forecast = (
        treasury if isinstance(treasury, dict) and treasury.get("status") == "assumed" else None
    )
    treasury_metric = (
        assumed_treasury_forecast_metric(treasury_forecast, as_of)
        if treasury_forecast is not None
        else None
    )
    untagged_interest = quality.untagged_cash_interest
    capex_reserve = quality.ppe_only_capex_reserve
    finding = reverse_expectations_finding(
        security_id=security.id,
        as_of=as_of,
        reference_price=current_capital.price,
        selected_shares=capital.current_shares,
        forward_dilution_schedule=forward_dilution_schedule,
        market_cap=current_capital.market_cap,
        enterprise_value=current_capital.enterprise_value,
        cash=capital.cash,
        debt=capital.debt,
        other_senior_claims=capital.other_senior_claims,
        operating_cash_flow=flows.operating_cash,
        capital_expenditure=flows.capex,
        capital_expenditure_source=financial_source_metric(capex_payload),
        capital_expenditure_source_metrics=financial_component_source_metrics(capex_payload, as_of),
        treasury_income_forecast=treasury_metric,
        untagged_interest_label=(
            str(untagged_interest["assumption_label"]) if untagged_interest is not None else None
        ),
        capital_expenditure_reserve=(
            assumed_capex_reserve_metric(capex_reserve, inputs.fundamentals.id, as_of)
            if capex_reserve is not None
            else None
        ),
        customer_cash_advance_funding=funding_metric,
        nonrecurring_operating_cash_receipts=nonrecurring_operating_receipt_metric(
            inputs.fundamentals.metrics if inputs.fundamentals else {}, as_of
        ),
        interest_paid=flows.interest_paid,
        restructuring_cash=flows.restructuring,
        tra_payments=flows.tra_payments,
        stock_based_compensation=flows.sbc_value,
        stock_based_compensation_source=economic_sbc_metric,
        stock_based_compensation_source_metrics=(
            financial_component_source_metrics(economic_sbc_payload, as_of)
            if isinstance(economic_sbc_payload, dict)
            else ()
        ),
        restructuring_in_cfo=True,
        # Tagged TRA cash has unresolved statement incidence. Treat it as reflected
        # in reported OCF so screening cannot double deduct it.
        tra_in_cfo=True,
        evidence=evidence,
        missing_core_evidence=quality.missing_core,
        quality_penalty=quality.penalty,
        quality_adjustments=quality.adjustments,
        maturity=inputs.maturity,
        noncontrolling_ownership=(
            inputs.fundamentals.metrics.get("noncontrolling_ownership")
            if inputs.fundamentals
            else None
        ),
        current_financing_claim_review=(
            inputs.fundamentals.metrics.get("current_financing_claim_review")
            if inputs.fundamentals
            else None
        ),
        noncontrolling_reserve_basis=noncontrolling_reserve_basis(inputs.fundamentals.metrics),
    )
    ledger = inputs.fundamentals.metrics.get("current_capital_reconciliation")
    if isinstance(ledger, dict) and isinstance(
        finding.preliminary_valuation.get("valuation_contract"), dict
    ):
        preliminary = dict(finding.preliminary_valuation)
        scenario = dict(preliminary["valuation_contract"])
        structure = dict(scenario["capital_structure"])
        for field, key in (("cash", "cash"), ("gross_debt", "debt_total")):
            payload = selected_capital_metric(inputs.fundamentals.metrics, key)
            if payload and Decimal(str(payload["value"])) == Decimal(
                str(structure[field]["value"])
            ):
                structure[field] = financial_source_metric(payload).model_dump(mode="json")
        scenario["capital_structure"] = structure
        if "proforma_current_shares" in inputs.fundamentals.metrics:
            shares = dict(scenario["share_schedule"]["current_shares"])
            typed = financial_source_metric(
                selected_capital_metric(inputs.fundamentals.metrics, "current_shares")
            ).model_dump(mode="json")
            scenario["share_schedule"]["current_shares"] = typed | {
                key: shares[key] for key in ("capital_claim", "sbc_treatment")
            }
        scenario["source_assumption_snapshot"] = dict(scenario["source_assumption_snapshot"]) | {
            "current_capital_reconciliation": json.dumps(ledger, sort_keys=True)
        }
        preliminary["valuation_contract"] = scenario
        finding = finding.model_copy(update={"preliminary_valuation": preliminary})
    if isinstance(finding.preliminary_valuation.get("valuation_contract"), dict):
        preliminary = dict(finding.preliminary_valuation)
        scenario = dict(preliminary["valuation_contract"])
        scenario["source_assumption_snapshot"] = dict(scenario["source_assumption_snapshot"]) | {
            "treasury_income_assessment": json.dumps(
                quality.treasury_income_assessment, sort_keys=True
            ),
            **(
                {"treasury_income_forecast": json.dumps(treasury_forecast, sort_keys=True)}
                if treasury_forecast is not None
                else {}
            ),
            **(
                {"cash_interest_assessment": json.dumps(untagged_interest, sort_keys=True)}
                if untagged_interest is not None
                else {}
            ),
            **(
                {"combined_capex_forecast": json.dumps(capex_reserve, sort_keys=True)}
                if capex_reserve is not None
                else {}
            ),
        }
        preliminary["valuation_contract"] = scenario
        finding = finding.model_copy(update={"preliminary_valuation": preliminary})
    return finding.model_copy(
        update={
            "calculation_version": REVERSE_EXPECTATIONS_CALCULATION_VERSION,
            "preliminary_valuation": dict(finding.preliminary_valuation)
            | {
                "common_equity_claims_resolution": evidence[1].provenance[
                    "common_equity_claims_screen"
                ]["obligation_resolution"],
            },
        }
    )


def _parent_earnings_screen(
    security: Security,
    as_of: datetime,
    selected: ReverseExpectationsInputs,
    unavailable_input_reasons: list[str] | None,
    *,
    object_store: Any = None,
) -> DetectorFinding | None:
    fundamentals, capital = selected.fundamentals, selected.capital
    assert fundamentals is not None and selected.price is not None
    if capital is None or not capital_inputs_are_compatible(
        capital, fundamentals, require_cash=False
    ):
        unavailable_input(unavailable_input_reasons, "capital_source_lineage_unreconciled")
        return None
    if has_unreconciled_current_financing_claims(fundamentals) or any(
        "redeemable" in key and Decimal(str(value.get("value", "0"))) != 0
        for key, value in fundamentals.metrics.get("noncontrolling_ownership", {})
        .get("observations", {})
        .items()
    ):
        unavailable_input(
            unavailable_input_reasons, "unreconciled_current_financing_or_redemption_claims"
        )
        return None
    price, price_as_of, price_bar_id = selected.price
    basis = reconcile_share_basis(
        selected_capital_metric(fundamentals.metrics, "current_shares"),
        fundamentals.metrics.get("share_actions_coverage"),
        price_as_of=price_as_of,
        as_of=as_of,
    )
    if (
        fundamentals.metrics.get("share_count_quality", {}).get("status") != "ok"
        or basis["status"] != "ok"
        or listed_share_count(security, Decimal(basis["shares"])) != capital.current_shares
    ):
        unavailable_input(unavailable_input_reasons, "current_share_action_basis_unreconciled")
        return None
    proof = json.loads(
        fundamentals.metrics["parent_common_earnings"]["model"]["source_proof"]["location"]
    )
    entries = fundamentals.metrics.get("sec_filing_evidence_manifest", {}).get("documents", [])
    supplementary = fundamentals.metrics.get("supplementary_source_documents", {}).get(
        "documents", []
    )
    if any(
        not any(
            entry.get("accession") == period["primary_proof"]["accession"]
            and entry.get("status") == "persisted"
            and str(entry.get("document_id")) in selected.filing_documents_by_id
            for entry in entries
        )
        and not any(
            entry.get("provider_id") == period["primary_proof"]["accession"]
            and str(entry.get("document_id")) in selected.filing_documents_by_id
            for entry in supplementary
        )
        for period in proof["periods"]
    ):
        unavailable_input(unavailable_input_reasons, "parent_earnings_original_source_incomplete")
        return None
    try:
        model = authenticated_parent_earnings_model(
            fundamentals,
            selected.filing_documents_by_id,
            security.cik or "",
            as_of,
            object_store=object_store,
        )
    except ResearchReadinessError as error:
        unavailable_input(unavailable_input_reasons, str(error))
        return None
    except ValueError:
        unavailable_input(
            unavailable_input_reasons, "parent_earnings_source_reproduction_unreconciled"
        )
        return None
    claims_screen, claims_review = claims_coverage_screen(
        security,
        fundamentals,
        as_of,
        selected.filing_documents_by_id,
        parent_earnings=model,
        coverage_rule=CoverageFreshness.DISCOVERY,
    )
    gaps = (
        ("Pro-forma acquisitions, commitments and other mandatory common-equity claims review",)
        if claims_review
        else ()
    )
    evidence = (
        EvidenceFinding(
            role=EvidenceRole.CORE,
            evidence_type="sec_parent_common_earnings",
            statement=(
                f"Authenticated source common earnings normalized to "
                f"{model.earnings_bridge.output_metric.value} "
                f"{model.earnings_bridge.output_metric.currency}; recognized interest, "
                f"tax, D&A and SBC retained. No subsidiary cash allocation."
            ),
            source_url=(
                "https://data.sec.gov/api/xbrl/companyfacts/"
                f"CIK{(security.cik or '').zfill(10)}.json"
            ),
            confidence=0.95,
            provenance={
                "fundamental_snapshot_id": str(fundamentals.id),
                "source_document_ids": fundamentals.source_document_ids,
                "parent_earnings_source_hash": sha256(
                    (model.source_proof.location or "").encode()
                ).hexdigest(),
                "normalized_common_earnings": str(model.earnings_bridge.output_metric.value),
                "supports_case_pillars": ["variant_wedge", "economic_mechanism"],
            },
        ),
        EvidenceFinding(
            role=EvidenceRole.CORE,
            evidence_type="common_equity_bridge",
            statement=(
                f"Current common shares {capital.current_shares} at source price "
                f"{price}; actual capital and subsequent obligation coverage retained."
            ),
            source_url=(
                "https://data.sec.gov/api/xbrl/companyfacts/"
                f"CIK{(security.cik or '').zfill(10)}.json"
            ),
            confidence=0.95,
            provenance={
                "capital_structure_snapshot_id": str(capital.id),
                "fundamental_snapshot_id": str(fundamentals.id),
                "price_bar_id": price_bar_id,
                "price_as_of": aware_datetime(price_as_of).isoformat(),
                "scan_as_of": aware_datetime(as_of).isoformat(),
                "input_contract": POINT_IN_TIME_INPUT_CONTRACT,
                "source_document_ids": capital.source_document_ids,
                "share_count_quality": fundamentals.metrics.get("share_count_quality"),
                "common_equity_claims_screen": claims_screen,
                "pro_forma_common_equity_bridge": (
                    {
                        "status": "clear",
                        "coverage_contract": claims_screen.get("coverage_contract"),
                        "latest_periodic_accession": claims_screen.get("latest_periodic_accession"),
                        "listed_accessions": claims_screen.get("listed_accessions"),
                        "manifest_hash": claims_screen.get("manifest_hash"),
                    }
                    if claims_screen.get("status") == "clear"
                    else None
                ),
                "calculation_version": capital.calculation_version,
                "supports_case_pillars": ["market_implied_assumption", "economic_mechanism"],
            },
        ),
    )
    finding = parent_earnings_finding(
        security_id=security.id,
        as_of=as_of,
        reference_price=price,
        selected_shares=capital.current_shares,
        selected_share_metric=(
            financial_source_metric(
                selected_capital_metric(fundamentals.metrics, "current_shares")
            ).model_copy(update={"value": capital.current_shares})
            if "share_precision" in selected_capital_metric(fundamentals.metrics, "current_shares")
            else None
        ),
        cash=capital.cash,
        debt=capital.debt,
        other_senior_claims=capital.other_senior_claims,
        model=model,
        equity_currency_translation=fundamentals.metrics.get("equity_currency_translation"),
        evidence=evidence,
        missing_core_evidence=gaps,
        maturity=selected.maturity,
    )
    ledger = fundamentals.metrics.get("current_capital_reconciliation")
    if isinstance(ledger, dict):
        scenario = finding.preliminary_valuation["valuation_contract"]
        for field, key in (("cash", "cash"), ("gross_debt", "debt_total")):
            source = selected_capital_metric(fundamentals.metrics, key)
            if source and Decimal(str(source["value"])) == Decimal(
                scenario["capital_structure"][field]["value"]
            ):
                scenario["capital_structure"][field] = financial_source_metric(source).model_dump(
                    mode="json"
                )
        scenario["source_assumption_snapshot"]["current_capital_reconciliation"] = json.dumps(
            ledger, sort_keys=True
        )
        if "proforma_current_shares" in fundamentals.metrics:
            shares = scenario["share_schedule"]["current_shares"]
            scenario["share_schedule"]["current_shares"] = financial_source_metric(
                selected_capital_metric(fundamentals.metrics, "current_shares")
            ).model_dump(mode="json") | {
                key: shares[key] for key in ("capital_claim", "sbc_treatment")
            }
    resolution = claims_screen["obligation_resolution"]
    if isinstance(resolution, dict) and resolution.get("recognized_expense_claim_documents"):
        scenario = finding.preliminary_valuation["valuation_contract"]
        scenario["source_assumption_snapshot"]["receivables_program_incidence"] = json.dumps(
            resolution, sort_keys=True
        )
    return finding.model_copy(
        update={
            "calculation_version": REVERSE_EXPECTATIONS_CALCULATION_VERSION,
            "preliminary_valuation": finding.preliminary_valuation
            | {"common_equity_claims_resolution": claims_screen["obligation_resolution"]},
        }
    )


def _sec_native_parent_hold(
    security: Security,
    as_of: datetime,
    inputs: ReverseExpectationsInputs,
    unavailable: list[str] | None,
    *,
    object_store: Any = None,
) -> DetectorFinding | None:
    from quant_research.services.issuer_financial_evidence import (
        authenticated_sec_native_parent_metrics,
    )

    fundamentals = inputs.fundamentals
    assert fundamentals is not None
    try:
        reproduced = authenticated_sec_native_parent_metrics(
            fundamentals,
            inputs.filing_documents_by_id,
            security.cik or "",
            as_of,
            object_store=object_store,
        )
    except ResearchReadinessError as error:
        unavailable_input(unavailable, str(error))
        return None
    except (KeyError, TypeError, ValueError):
        unavailable_input(unavailable, "sec_native_parent_source_reproduction_unreconciled")
        return None
    coverage = reproduced["parent_common_earnings"]
    reason = reproduced["current_capital_reconciliation"]["reason"]
    nonpositive = coverage.get("reason") == "nonpositive_normalized_common_earnings"
    explanation = (
        "The source-reproduced reported parent earnings bridge is nonpositive under the "
        "selected forecast method. Impairment and nonrecurring costs remain visible; "
        "this is not a zero intrinsic-value conclusion."
        if nonpositive
        else "The selected source-calibrated common-earnings method is unsupported; "
        "the authenticated source ledger and current funding limitations remain visible."
    )
    return DetectorFinding(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        security_id=security.id,
        as_of=as_of,
        origin_type=OpportunityOrigin.UNIVERSE_SCAN,
        variant_wedge=explanation,
        market_implied_assumption="Not calculated: " + reason,
        economic_mechanism=(
            "Parent-common earnings retain financing, preferred service, tax and SBC; "
            "balance-sheet liabilities are not deducted again."
        ),
        preliminary_valuation={
            "status": "blocked_" + reason,
            "sec_native_parent_sources": reproduced["sec_native_parent_sources"],
            "parent_common_earnings": coverage,
            "current_capital_reconciliation": reproduced["current_capital_reconciliation"],
            "equity_currency_translation": reproduced.get("equity_currency_translation"),
            "limitation_type": "financial_method" if nonpositive else "financial_evidence",
        },
        downside_mechanism=(
            "Future funding, financing or operating losses may exceed the forecast assumptions."
        ),
        falsifiers=(
            "Source-supported recurring common earnings differ from the selected forecast.",
            "Current mandatory funding changes common-equity support.",
        ),
        evidence=(
            EvidenceFinding(
                role=EvidenceRole.CORE,
                evidence_type="sec_native_parent_ledger",
                statement=explanation,
                source_url=coverage["source_documents"][0]["source_url"],
                confidence=0.95,
                provenance={
                    "fundamental_snapshot_id": str(fundamentals.id),
                    "source_document_ids": fundamentals.source_document_ids,
                    "sec_native_parent_sources": reproduced["sec_native_parent_sources"],
                    "supports_case_pillars": ["economic_mechanism"],
                },
            ),
        ),
        missing_core_evidence=(reason, reproduced["ifrs_funding_review"]["reason"]),
        missing_confirmatory_evidence=(),
        maturity_status=inputs.maturity,
        research_priority_score=0,
        calculation_version=REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    )


def build_reverse_expectations_finding(
    session: Session,
    security: Security,
    as_of: datetime,
    *,
    inputs: ReverseExpectationsInputs | None = None,
    unavailable_input_reasons: list[str] | None = None,
    object_store: Any = None,
) -> DetectorFinding | None:
    selected = inputs or preload_reverse_expectations_inputs(session, [(security, as_of)])[0]
    fundamentals, capital = selected.fundamentals, selected.capital
    if fundamentals is None:
        unavailable_input(unavailable_input_reasons, "missing_fundamentals")
        return None
    if is_stale_normalizer(fundamentals.calculation_version):
        # Eligible on a re-proven share count, but economics wait for current normalization.
        unavailable_input(unavailable_input_reasons, "fundamentals_pending_current_normalization")
        return None
    if selected.price is None:
        unavailable_input(unavailable_input_reasons, "missing_price")
        return None
    if (
        fundamentals.metrics.get("sec_native_parent_sources", {}).get("contract")
        == "sec-native-parent-forecast.v1"
        and fundamentals.metrics.get("parent_common_earnings", {}).get("status") != "supported"
    ):
        return _sec_native_parent_hold(
            security, as_of, selected, unavailable_input_reasons, object_store=object_store
        )
    if fundamentals.metrics.get("parent_common_earnings", {}).get("status") == "supported":
        return _parent_earnings_screen(
            security, as_of, selected, unavailable_input_reasons, object_store=object_store
        )
    lease_coverage = fundamentals.metrics.get("finance_lease_claim_coverage")
    if (
        isinstance(lease_coverage, dict)
        and lease_coverage.get("status") == "primary_reconciliation_required"
    ):
        flows = select_cash_flows(
            fundamentals.metrics, unavailable_input_reasons=unavailable_input_reasons
        )
        if flows is None:
            return None
        reason = (
            "Primary reconciliation of finance leases and reported debt without double counting"
        )
        lease_evidence = EvidenceFinding(
            role=EvidenceRole.CORE,
            evidence_type="sec_finance_lease_reconciliation",
            statement=(
                f"Reported operating cash flow {flows.operating_cash} and economic capex "
                f"{flows.capex} support further diligence. Known finance leases require "
                "reconciliation with reported debt before common-equity value is calculated."
            ),
            source_url=(
                f"https://data.sec.gov/api/xbrl/companyfacts/CIK{security.cik.zfill(10)}.json"
                if security.cik
                else None
            ),
            confidence=0.95,
            provenance={
                "fundamental_snapshot_id": str(fundamentals.id),
                "source_document_ids": list(fundamentals.source_document_ids),
                "finance_lease_claim_coverage": lease_coverage,
                "cash_flow_metrics": {
                    key: fundamentals.metrics.get(key) for key in flows.selected_keys
                },
                "supports_case_pillars": ["economic_mechanism"],
            },
        )
        lease_quality = _ReverseQuality(
            missing_core=(reason,),
            adjustments=(reason,),
            penalty=4,
            material_transition_cash_unreconciled=False,
            cash_flow_quality=fundamentals.metrics.get("cash_flow_quality"),
            capex_coverage=fundamentals.metrics.get("economic_capex_coverage"),
            cash_bridge_unreconciled=True,
        )
        finding = _blocked_transition_cash_finding(
            security, as_of, selected, flows, lease_quality, (lease_evidence,)
        )
        return finding.model_copy(
            update={
                "market_implied_assumption": (
                    "Not calculated: finance-lease inclusion in the common-equity claims "
                    "bridge is unresolved."
                ),
                "falsifiers": (
                    "Reconciled debt and finance leases eliminate the apparent support "
                    "for common-equity value.",
                    "Current continuing-operation cash generation does not cover required "
                    "reinvestment and financing claims.",
                ),
                "preliminary_valuation": finding.preliminary_valuation
                | {
                    "status": "blocked_unreconciled_finance_lease_claims",
                    "finance_lease_claim_coverage": lease_coverage,
                },
            }
        )
    if capital is None:
        unavailable_input(unavailable_input_reasons, "missing_capital_snapshot")
        return None
    if not capital_inputs_are_compatible(capital, fundamentals):
        unavailable_input(unavailable_input_reasons, "capital_source_lineage_unreconciled")
        return None
    share_quality = fundamentals.metrics.get("share_count_quality", {})
    if isinstance(share_quality, dict) and share_quality.get("status") != "ok":
        unavailable_input(unavailable_input_reasons, "share_count_quality_unreconciled")
        return None
    price, price_as_of, price_bar_id = selected.price
    basis = reconcile_share_basis(
        selected_capital_metric(fundamentals.metrics, "current_shares"),
        fundamentals.metrics.get("share_actions_coverage"),
        price_as_of=price_as_of,
        as_of=as_of,
    )
    if (
        basis["status"] != "ok"
        or listed_share_count(security, Decimal(basis["shares"])) != capital.current_shares
    ):
        unavailable_input(unavailable_input_reasons, "current_share_action_basis_unreconciled")
        return None
    current_capital = capital_bridge_at_price(capital, price)
    flows = select_cash_flows(
        fundamentals.metrics, unavailable_input_reasons=unavailable_input_reasons
    )
    if flows is None or current_capital.enterprise_value <= 0:
        return None
    if flows.interest_paid > 0 and capital.debt <= 0:
        unavailable_input(unavailable_input_reasons, "cash_interest_debt_incidence_unreconciled")
        return None
    forward_dilution_payload = fundamentals.metrics.get("forward_diluted_shares")
    forward_basis = reconcile_share_basis(
        {
            "value": forward_dilution_payload.get("value"),
            "end": forward_dilution_payload.get("share_basis_date"),
            "source_published_at": forward_dilution_payload.get("source_published_at"),
            "accession": forward_dilution_payload.get("source_document_id"),
        }
        if isinstance(forward_dilution_payload, dict)
        else {},
        fundamentals.metrics.get("share_actions_coverage"),
        price_as_of=price_as_of,
        as_of=as_of,
    )
    forward_diluted_shares = (
        listed_share_count(security, Decimal(forward_basis["shares"]))
        if forward_basis["status"] == "ok"
        else None
    )
    claims_screen, common_equity_claims_review_required = claims_coverage_screen(
        security,
        fundamentals,
        as_of,
        selected.filing_documents_by_id,
        coverage_rule=CoverageFreshness.DISCOVERY,
    )
    raw_periodic_accessions = claims_screen.get("listed_accessions")
    periodic_accessions = (
        {str(value) for value in raw_periodic_accessions}
        if isinstance(raw_periodic_accessions, list)
        else set()
    )
    sbc_payload = fundamentals.metrics.get(flows.selected_keys[-1])
    sbc_accession = sbc_payload.get("accession") if isinstance(sbc_payload, dict) else None
    sourced_sbc = bool(
        isinstance(sbc_payload, dict)
        and flows.sbc_value is not None
        and flows.sbc_value >= 0
        and isinstance(sbc_accession, str)
        and sbc_accession in periodic_accessions
        and economic_sbc_is_authenticated(
            security, fundamentals, selected.filing_documents_by_id, as_of
        )
    )
    forward_source_id = (
        forward_dilution_payload.get("source_document_id")
        if isinstance(forward_dilution_payload, dict)
        else None
    )
    sourced_forward_dilution = bool(
        isinstance(forward_dilution_payload, dict)
        and forward_diluted_shares is not None
        and isinstance(forward_source_id, str)
        and forward_source_id in periodic_accessions
        and forward_dilution_payload.get("basis") == "forward_award_and_issuance_schedule"
    )
    forward_dilution_schedule = (
        FinancialMetric(
            metric_id=f"{security.id}:source-forward-diluted-shares",
            metric_name="source_forward_diluted_shares",
            value=forward_diluted_shares,
            unit=MetricUnit.SHARES,
            fiscal_period="forward_award_and_issuance_schedule",
            period_type=PeriodType.FORECAST,
            as_of=fundamentals.as_of,
            status=MetricStatus.REPORTED,
            source=SourceReference(
                document=str(forward_source_id),
                location="forward award and issuance schedule; share basis="
                + json.dumps(forward_basis, sort_keys=True),
            ),
            gaap_status=GAAPStatus.NON_GAAP,
            capital_claim=CapitalClaim.EQUITY,
            leverage=LeverageStatus.NOT_APPLICABLE,
            cash_status=CashStatus.NON_CASH,
            sbc_treatment=SBCTreatment.DILUTION,
            treatments=CashFlowTreatments(),
            confidence=0.90,
            share_count_definition=ShareCountDefinition.PROJECTED_DILUTED,
        )
        if sourced_forward_dilution and forward_diluted_shares is not None
        else None
    )
    try:
        capex_coverage = resolved_capex_coverage(
            security,
            fundamentals,
            flows,
            claims_screen,
            selected.filing_documents_by_id,
            as_of,
            object_store=object_store,
            review_cash=True,
        )
    except (ValueError, ResearchReadinessError) as error:
        capex_coverage = {
            "status": "source_unreconciled",
            "reason": str(error)
            if isinstance(error, ResearchReadinessError)
            else "economic_capex_original_source_unreconciled",
        }
    treasury_assessment = resolved_treasury_income_assessment(
        fundamentals,
        selected.filing_documents_by_id,
        security.cik or "",
        as_of,
        object_store=object_store,
    )
    quality = _assess_reverse_quality(
        fundamentals,
        capital,
        flows,
        has_source_bounded_sbc_treatment=(sourced_forward_dilution or sourced_sbc)
        and economic_sbc_is_authenticated(
            security, fundamentals, selected.filing_documents_by_id, as_of
        ),
        common_equity_claims_review_required=common_equity_claims_review_required,
        capex_coverage=capex_coverage,
        treasury_income_assessment=treasury_assessment,
        cash_interest_assessment=untagged_cash_interest_assessment(
            fundamentals, flows.selected_keys[0]
        ),
    )
    if quality is None:
        return None
    evidence = _reverse_evidence(
        security=security,
        fundamentals=fundamentals,
        capital=capital,
        current_capital=current_capital,
        flows=flows,
        quality=quality,
        price_as_of=price_as_of,
        price_bar_id=price_bar_id,
        as_of=as_of,
        share_quality=share_quality,
        common_equity_claims_screen=claims_screen,
    )
    if quality.material_transition_cash_unreconciled or quality.cash_bridge_unreconciled:
        finding = _blocked_transition_cash_finding(
            security, as_of, selected, flows, quality, evidence
        )
        if has_unreconciled_current_financing_claims(fundamentals):
            finding = finding.model_copy(
                update={
                    "variant_wedge": (
                        "Cash generation supports further research; current financing claims "
                        "within combined lease liabilities require reconciliation."
                    ),
                    "market_implied_assumption": (
                        "Not calculated: the historical finance lease split does not establish "
                        "current common-equity claims."
                    ),
                    "preliminary_valuation": finding.preliminary_valuation
                    | {
                        "status": "blocked_unreconciled_current_financing_claims",
                        "current_financing_claim_review": fundamentals.metrics[
                            "current_financing_claim_review"
                        ],
                        "limitation_type": "automatic_model_coverage",
                    },
                }
            )
        if (
            has_reported_noncontrolling_interests(fundamentals)
            and noncontrolling_reserve_basis(fundamentals.metrics) is None
        ):
            earnings_limit = fundamentals.metrics.get("parent_common_earnings", {}).get("reason")
            return finding.model_copy(
                update={
                    "variant_wedge": (
                        "Consolidated cash generation supports further research; outside "
                        "subsidiary ownership requires a parent common-equity valuation."
                    ),
                    "market_implied_assumption": (
                        f"Not calculated: source common-earnings model requires {earnings_limit}."
                        if earnings_limit
                        else (
                            "Not calculated: source-attributed parent common earnings are "
                            "unavailable."
                        )
                    ),
                    "falsifiers": (
                        "Outside investors own the apparent cash-generation advantage.",
                        "Parent-attributable value does not support the current share price.",
                    ),
                    "preliminary_valuation": finding.preliminary_valuation
                    | {
                        "status": "blocked_unreconciled_common_equity_ownership",
                        "noncontrolling_ownership": fundamentals.metrics[
                            "noncontrolling_ownership"
                        ],
                        "parent_earnings_source_limitation": earnings_limit,
                        "limitation_type": "automatic_model_coverage",
                    },
                }
            )
        return finding
    treasury_haircut = (
        Decimal(str(treasury_assessment["value"]))
        if treasury_assessment.get("status") == "assumed"
        else Decimal("0")
    )
    if (
        forward_dilution_schedule is None
        and flows.sbc_value is not None
        and flows.operating_cash - flows.capex - flows.sbc_value - treasury_haircut <= 0
    ) or (treasury_haircut > 0 and flows.operating_cash - flows.capex - treasury_haircut <= 0):
        # The assumed treasury deduction can itself leave negative economics.
        return None
    return _calculated_reverse_finding(
        security,
        as_of,
        selected,
        capital,
        current_capital,
        flows,
        quality,
        evidence,
        forward_dilution_schedule,
    )


def _reverse_scan_securities(as_of: datetime) -> Select[tuple[Security]]:
    as_of = aware_datetime(as_of)
    return (
        select(Security)
        .where(
            or_(
                and_(
                    Security.active_from <= as_of.date(),
                    or_(Security.active_to.is_(None), Security.active_to >= as_of.date()),
                ),
                select(Candidate.id)
                .where(
                    Candidate.security_id == Security.id,
                    Candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS,
                    Candidate.status.in_(_PREPARATION_CANDIDATE_STATUSES),
                    Candidate.as_of <= as_of,
                    Candidate.expires_at > as_of,
                )
                .exists(),
            )
        )
        .order_by(Security.id)
    )


def reverse_scan_security_ids(session: Session, as_of: datetime) -> list[UUID]:
    return list(session.scalars(_reverse_scan_securities(as_of).with_only_columns(Security.id)))


def run_reverse_expectations_scan(
    session: Session,
    as_of: datetime,
    detector_run: DetectorRun | None = None,
    *,
    workflow_run_id: str | None = None,
    object_store: Any = None,
    security_ids: Sequence[UUID] | None = None,
    commit: bool = True,
) -> list[Candidate]:
    """Scan the selected scope; ``commit=False`` leaves durability to the caller."""
    as_of = aware_datetime(as_of)
    workflow = ResearchWorkflow(session)
    candidates: list[Candidate] = []
    calculation_version = (
        detector_run.detector_version if detector_run else REVERSE_EXPECTATIONS_CALCULATION_VERSION
    )
    statement = _reverse_scan_securities(as_of)
    if security_ids is not None:
        statement = statement.where(Security.id.in_(security_ids))
    securities = list(session.scalars(statement))
    out_of_bounds_security_ids: list[str] = []
    out_of_bounds_count = 0
    eligibility_snapshot_ids: set[str] = set()
    unavailable_eligibility: list[dict[str, object]] = []
    unavailable_eligibility_count = 0
    unavailable_reverse_inputs: list[dict[str, object]] = []
    unavailable_reverse_input_count = 0
    financial_method_refusal_count = 0
    financial_method_refusals: list[dict[str, str]] = []
    exact_retry_skips = 0
    negative_retry_skips = 0
    changed_input_rescans = 0
    changed_input_replacements = 0
    changed_input_no_longer_qualifies = 0
    superseded_preparation_candidates = 0
    no_longer_qualifying_preparation_candidates = 0
    no_longer_qualifying_security_ids: set[UUID] = set()
    replacement_deltas: list[dict[str, object]] = []
    # Every discovery coverage check in this scan reads one point-in-time SEC feed proof.
    with session.begin_nested(), sec_feed_evidence_scope(session, as_of):
        for offset in range(0, len(securities), REVERSE_SCAN_BATCH_SIZE):
            batch = securities[offset : offset + REVERSE_SCAN_BATCH_SIZE]
            batch_ids = [security.id for security in batch]
            active_research: dict[UUID, Candidate] = {}
            for existing in session.scalars(
                select(Candidate)
                .where(
                    Candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS,
                    Candidate.security_id.in_(batch_ids),
                    Candidate.as_of <= as_of,
                    Candidate.status.in_(_PREPARATION_CANDIDATE_STATUSES),
                    Candidate.expires_at > as_of,
                )
                .order_by(Candidate.as_of.desc(), Candidate.created_at.desc())
            ):
                if existing.security_id is not None:
                    active_research.setdefault(existing.security_id, existing)
            context = load_detector_scan_context(
                session,
                DetectorType.REVERSE_EXPECTATIONS,
                batch_ids,
                as_of,
                calculation_version,
            )
            negative_fingerprints = negative_screen_fingerprints(
                session, batch_ids, as_of, calculation_version
            )
            eligibility_snapshot_ids.update(
                str(snapshot.id) for snapshot in context.eligibility_by_security.values()
            )
            assessments = {
                security.id: assess_security_eligibility_at(
                    security, context.eligibility_by_security.get(security.id), as_of
                )
                for security in batch
            }
            eligible_securities = [
                security for security in batch if assessments[security.id].eligible
            ]
            inputs_by_security = dict(
                zip(
                    (security.id for security in eligible_securities),
                    preload_reverse_expectations_inputs(
                        session,
                        [(security, as_of) for security in eligible_securities],
                        maturity=context.maturity,
                    ),
                    strict=True,
                )
            )
            from quant_research.services.filing_coverage import preload_filing_coverage

            preload_filing_coverage(
                session,
                [
                    item.fundamentals
                    for item in inputs_by_security.values()
                    if item.fundamentals is not None
                ],
                as_of,
            )
            inputs = None
            for security in batch:
                eligibility = context.eligibility_by_security.get(security.id)
                assessment = assessments[security.id]
                if assessment.status == EligibilityStatus.DATA_UNAVAILABLE:
                    unavailable_eligibility_count += 1
                    if len(unavailable_eligibility) < DISCOVERY_RESCAN_DELTA_LIMIT:
                        unavailable_eligibility.append(
                            {"security_id": str(security.id), **assessment.as_payload()}
                        )
                    continue
                inputs = inputs_by_security.get(security.id)
                fingerprint = (
                    _reverse_input_fingerprint(security, eligibility, inputs, as_of)
                    if inputs is not None
                    else None
                )
                prior = context.prior_candidates_by_security.get(security.id)
                negative_fingerprint = (
                    _negative_screen_fingerprint(fingerprint, inputs, as_of)
                    if assessment.eligible and prior is None and security.id not in active_research
                    else None
                )
                if (
                    negative_fingerprint is not None
                    and negative_fingerprints.get(security.id) == negative_fingerprint
                ):
                    negative_retry_skips += 1
                    continue
                if (
                    assessment.eligible
                    and prior is not None
                    and context.prior_fingerprints_by_security.get(security.id) == fingerprint
                ):
                    exact_retry_skips += 1
                    continue
                if prior is not None:
                    changed_input_rescans += 1
                finding: DetectorFinding | None = None
                unavailable_input_reasons: list[str] = []
                if assessment.eligible:
                    try:
                        finding = build_reverse_expectations_finding(
                            session,
                            security,
                            as_of,
                            inputs=inputs,
                            unavailable_input_reasons=unavailable_input_reasons,
                            object_store=object_store,
                        )
                    except ReverseDCFOutOfBoundsError:
                        out_of_bounds_count += 1
                        if len(out_of_bounds_security_ids) < 25:
                            out_of_bounds_security_ids.append(str(security.id))
                    except ValueError as error:
                        # One issuer's invalid typed input must not abort the whole round.
                        finding = None
                        unavailable_input_reasons.append(f"reverse_input_invalid: {error}")
                if finding is None and unavailable_input_reasons:
                    unavailable_reverse_input_count += 1
                    if len(unavailable_reverse_inputs) < DISCOVERY_RESCAN_DELTA_LIMIT:
                        unavailable_reverse_inputs.append(
                            {
                                "security_id": str(security.id),
                                "reasons": unavailable_input_reasons,
                            }
                        )
                    continue
                if (
                    finding is not None
                    and finding.preliminary_valuation.get("limitation_type") == "financial_method"
                    and inputs is not None
                    and inputs.fundamentals is not None
                ):
                    financial_method_refusal_count += 1
                    if len(financial_method_refusals) < DISCOVERY_RESCAN_DELTA_LIMIT:
                        financial_method_refusals.append(
                            {
                                "security_id": str(security.id),
                                "fundamental_snapshot_id": str(inputs.fundamentals.id),
                                "reason": str(finding.preliminary_valuation["status"]),
                                "source_contract": str(
                                    finding.preliminary_valuation["sec_native_parent_sources"][
                                        "contract"
                                    ]
                                ),
                            }
                        )
                # Preserve a previously surfaced idea when a source correction leaves
                # diligence work. Its successor has no target or quantified expectations;
                # genuinely failed economics and ineligible securities still expire.
                retain_diligence = bool(
                    finding is not None
                    and security.id in active_research
                    and str(finding.preliminary_valuation.get("status", "")).startswith(
                        "blocked_unreconciled_"
                    )
                )
                if finding is None or (
                    not finding_qualifies_for_candidate(finding) and not retain_diligence
                ):
                    if (
                        finding is not None
                        and not unavailable_input_reasons
                        and negative_fingerprint is not None
                        and finding.preliminary_valuation.get("status") == "source_supported"
                    ):
                        session.add(
                            FeatureSnapshot(
                                security_id=security.id,
                                detector_run_id=detector_run.id if detector_run else None,
                                as_of=as_of,
                                features={"screen_cache": COMPLETE_NEGATIVE_SCREEN},
                                source_timestamps={
                                    "negative_input_fingerprint": negative_fingerprint
                                },
                                calculation_version=calculation_version,
                            )
                        )
                    if prior is not None or security.id in active_research:
                        changed_input_no_longer_qualifies += 1
                        no_longer_qualifying_security_ids.add(security.id)
                    continue
                replacement = workflow.record_finding(
                    finding,
                    detector_run,
                    commit=False,
                    input_fingerprint=fingerprint,
                )
                candidates.append(replacement)
                if prior is None:
                    continue
                changed_input_replacements += 1
                if len(replacement_deltas) < DISCOVERY_RESCAN_DELTA_LIMIT:
                    replacement_deltas.append(candidate_replacement_delta(prior, replacement))
            # Do not retain the previous cohort's full filing bodies during the next preload.
            inputs = None
            inputs_by_security.clear()
        if no_longer_qualifying_security_ids:
            no_longer_qualifying: list[Candidate] = []
            for security_id in sorted(no_longer_qualifying_security_ids):
                locked = lock_security_candidates(session, security_id)
                eligible_ids = research_only_candidate_ids(session, locked, as_of)
                for candidate in locked:
                    candidate_as_of = candidate.as_of
                    expires_at = candidate.expires_at
                    if (
                        candidate.id in eligible_ids
                        and candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS
                        and candidate_as_of is not None
                        and aware_datetime(candidate_as_of) <= as_of
                        and expires_at is not None
                        and aware_datetime(expires_at) > as_of
                        and candidate.status in _PREPARATION_CANDIDATE_STATUSES
                    ):
                        no_longer_qualifying.append(candidate)
            ReviewService(session).transition_candidates(
                [
                    CandidateStatusChange(
                        candidate=candidate,
                        new_status=CandidateStatus.EXPIRED,
                        reason="discovery_inputs_no_longer_qualify",
                        expiry_cutoff=as_of,
                    )
                    for candidate in no_longer_qualifying
                ],
                actor="detector-scan",
                workflow_name="after_close_universe_scans",
                workflow_run_id=workflow_run_id,
                effective_at=as_of,
            )
            no_longer_qualifying_preparation_candidates = len(no_longer_qualifying)
        replacement_security_ids = {
            candidate.security_id for candidate in candidates if candidate.security_id is not None
        }
        replacement_candidate_ids = {candidate.id for candidate in candidates}
        if replacement_security_ids:
            superseded = list(
                session.scalars(
                    select(Candidate)
                    .where(
                        Candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS,
                        Candidate.security_id.in_(replacement_security_ids),
                        Candidate.status.in_(_PREPARATION_CANDIDATE_STATUSES),
                        ~Candidate.id.in_(replacement_candidate_ids),
                    )
                    .order_by(Candidate.id)
                    .with_for_update()
                )
            )
            ReviewService(session).transition_candidates(
                [
                    CandidateStatusChange(
                        candidate=candidate,
                        new_status=CandidateStatus.EXPIRED,
                        reason="evidence_input_superseded",
                        expiry_cutoff=as_of,
                    )
                    for candidate in superseded
                ],
                actor="detector-scan",
                workflow_name="after_close_universe_scans",
                workflow_run_id=workflow_run_id,
                effective_at=as_of,
            )
            superseded_preparation_candidates = len(superseded)
        expire_superseded_screen_candidates(
            session,
            DetectorType.REVERSE_EXPECTATIONS,
            as_of,
            calculation_version,
            workflow_run_id,
            security_ids=[security.id for security in securities]
            if security_ids is not None
            else None,
        )
        if detector_run is not None:
            detector_run.input_manifest = detector_run.input_manifest | {
                "eligibility_snapshot_ids": sorted(eligibility_snapshot_ids),
                "reverse_inputs_unavailable_count": unavailable_reverse_input_count,
                "reverse_inputs_unavailable": unavailable_reverse_inputs,
                "financial_method_refusal_count": financial_method_refusal_count,
                "financial_method_refusals": financial_method_refusals,
                "financial_method_refusals_truncated": financial_method_refusal_count
                > len(financial_method_refusals),
                "eligibility_data_unavailable_count": unavailable_eligibility_count,
                "eligibility_data_unavailable": unavailable_eligibility,
                "reverse_dcf_out_of_bounds_count": out_of_bounds_count,
                "reverse_dcf_out_of_bounds_security_ids": out_of_bounds_security_ids,
                "exact_retry_skip_count": exact_retry_skips,
                "negative_retry_skip_count": negative_retry_skips,
                "changed_input_rescan_count": changed_input_rescans,
                "changed_input_replacement_count": changed_input_replacements,
                "changed_input_no_longer_qualifies_count": (changed_input_no_longer_qualifies),
                "no_longer_qualifying_preparation_candidate_count": (
                    no_longer_qualifying_preparation_candidates
                ),
                "superseded_preparation_candidate_count": superseded_preparation_candidates,
                "changed_input_rescan_deltas": replacement_deltas,
                "changed_input_rescan_deltas_truncated": (
                    changed_input_replacements > len(replacement_deltas)
                ),
            }
            session.flush()
    if commit:
        session.commit()
    return candidates
