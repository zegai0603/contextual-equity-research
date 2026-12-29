from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from math import ceil
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    Candidate,
    Claim,
    Document,
    EventCluster,
    EvidenceItem,
    FeatureSnapshot,
    MarketEvent,
    ResearchSnapshot,
    RiskProposal,
    Security,
    Source,
)
from quant_research.domain.enums import CandidateStatus, EvidenceTier
from quant_research.domain.falsifiers import executable_falsifiers
from quant_research.domain.financials import TargetPriceContract
from quant_research.processing.entities import sec_archive_cik
from quant_research.processing.extract import METRIC_ALIASES
from quant_research.processing.validate import claim_numeric_attribution_issue
from quant_research.services.market_calendar import market_data_is_current
from quant_research.services.research_policy import POLICY_WAIVABLE_FAILURES

NUMBER = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


def _underwritten_downside_present(candidate: Candidate, snapshot: ResearchSnapshot | None) -> bool:
    if snapshot is None or snapshot.candidate_id != candidate.id:
        return False
    payload = snapshot.payload
    valuation = payload.get("valuation") if isinstance(payload, dict) else None
    mechanism = payload.get("downside_mechanism") if isinstance(payload, dict) else None
    if (
        not isinstance(valuation, dict)
        or not isinstance(valuation.get("inputs"), dict)
        or not isinstance(mechanism, str)
        or not mechanism.strip()
    ):
        return False
    try:
        contract = TargetPriceContract.model_validate(payload["assumptions"]["valuation_contract"])
        shares = contract.scenario.share_schedule.projected_shares.value
        return bool(
            payload.get("valuation_role") == "underwritten_target"
            and len(executable_falsifiers(payload.get("falsifiers"))) >= 2
            and snapshot.valuation_run_id is not None
            and payload.get("valuation_run_id") == str(snapshot.valuation_run_id)
            and valuation["valid"] is True
            and all(
                valuation["inputs"].get(key) == value
                for key, value in contract.model_dump(mode="json").items()
            )
            and Decimal(valuation["outputs"]["base_value_per_share"])
            == contract.base_equity_value.value / shares
            and Decimal(valuation["outputs"]["downside_value_per_share"])
            == contract.downside_equity_value.value / shares
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False


def research_underwriting_resolution(
    snapshot: ResearchSnapshot | None,
) -> dict[str, Any] | None:
    """Read explicit producer failures; legacy packets keep their original diagnostics."""

    assumptions = snapshot.payload.get("assumptions", {}) if snapshot else {}
    resolution = (
        assumptions.get("underwriting_resolution") if isinstance(assumptions, dict) else None
    )
    if not isinstance(resolution, dict) or resolution.get("status") != "blocked":
        return None
    rows = resolution.get("blockers")
    if not isinstance(rows, list) or not rows:
        return None
    if not all(
        isinstance(row, dict)
        and isinstance(row.get("code"), str)
        and row["code"].strip()
        and row.get("category")
        in {"source_evidence", "unsupported_processing", "financial_eligibility"}
        and isinstance(row.get("reason"), str)
        and row["reason"].strip()
        for row in rows
    ):
        return None
    return resolution


def consolidate_execution_blockers(
    blockers: list[str], *, underwriting_resolution: dict[str, Any] | None = None
) -> list[str]:
    """Show each financial root cause once while stage records retain full lineage."""

    unique = list(
        dict.fromkeys(
            blocker.removeprefix("research_readiness:").removeprefix("risk_readiness:")
            for blocker in blockers
        )
    )
    if underwriting_resolution is None:
        return unique
    roots = underwriting_resolution["blockers"]
    covered_gaps = {row["gap"] for row in roots if isinstance(row.get("gap"), str)}
    # Only the display loses dependent artifacts. Immutable readiness still controls approval.
    dependent = {
        "missing_two_executable_falsifiers",
        "screen_diagnostic_not_underwritten_target",
        "automated_case:missing_case_falsifier_thresholds",
        "automated_case:missing_case_underwritten_valuation_lineage",
    }
    dependent.update(
        f"{prefix}:{gap}"
        for gap in covered_gaps
        for prefix in ("unresolved_core_evidence", "missing_bounded_decision_sensitivity")
    )
    return list(
        dict.fromkeys(
            [f"{row['category']}: {row['reason']}" for row in roots]
            + [blocker for blocker in unique if blocker not in dependent]
        )
    )


def _numbers(text: str) -> list[Decimal]:
    output: list[Decimal] = []
    for match in NUMBER.finditer(text):
        try:
            value = Decimal(match.group().replace(",", ""))
            before = text[max(0, match.start() - 3) : match.start()]
            after = text[match.end() : match.end() + 3]
            if "(" in before and ")" in after:
                value = -abs(value)
            output.append(value)
        except InvalidOperation:
            continue
    return output


def _claim_quality(claim: Claim, source_text: str) -> dict[str, Any]:
    actual = source_text[claim.evidence_start : claim.evidence_end]
    exact_span = actual == claim.evidence_text
    metric_present = claim.metric is None or any(
        alias.casefold() in " ".join(claim.evidence_text.casefold().split())
        for alias in METRIC_ALIASES.get(claim.metric, (claim.metric,))
    )
    numeric_values = _numbers(claim.evidence_text)
    numeric_value_found = claim.value is None or claim.value in numeric_values
    ambiguous_table_span = claim.value is not None and (
        len(claim.evidence_text) > 600 or len(numeric_values) > 8
    )
    attribution_issue = (
        (
            claim_numeric_attribution_issue(claim.evidence_text, claim.actor, claim.metric)
            if claim.metric is not None
            else "numeric_metric_missing"
        )
        if claim.value is not None
        else None
    )
    reliable = (
        exact_span
        and metric_present
        and numeric_value_found
        and not ambiguous_table_span
        and attribution_issue in (None, "numeric_metric_missing")
        and claim.confidence >= 0.70
    )
    valuation_unit = claim.value is None or (claim.unit or "").casefold() in {
        "%",
        "percent",
        "usd_million",
        "usd_billion",
        "usd_absolute",
        "usd_per_share",
    }
    return {
        "claim_id": str(claim.id),
        "metric": claim.metric,
        "value": str(claim.value) if claim.value is not None else None,
        "unit": claim.unit,
        "exact_span": exact_span,
        "metric_present": metric_present,
        "numeric_value_found": numeric_value_found,
        "ambiguous_table_span": ambiguous_table_span,
        "attribution_issue": attribution_issue,
        "confidence": claim.confidence,
        "reliable_for_scoring": reliable,
        "reliable_for_valuation": reliable and valuation_unit and attribution_issue is None,
    }


def resolved_core_evidence_gaps(evidence_items: list[EvidenceItem]) -> set[str]:
    """Return exact detector gaps explicitly resolved by active, source-linked evidence."""

    resolved: set[str] = set()
    for item in evidence_items:
        if (
            item.status != "active"
            or item.confidence < 0.70
            or not (item.source_url or item.document_id is not None or item.claim_id is not None)
        ):
            continue
        values = (item.provenance or {}).get("resolves_core_evidence", [])
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list):
            for value in values:
                gap = str(value).strip()
                if not gap:
                    continue
                lowered = gap.casefold()
                provenance = item.provenance or {}
                required_bridge = (
                    "normalized_cash_flow_bridge"
                    if "normalized owner cash flow" in lowered
                    else "economic_capex_bridge"
                    if "economic-capex" in lowered
                    else "pro_forma_common_equity_bridge"
                    if "pro-forma acquisitions" in lowered
                    else None
                )
                if required_bridge and not isinstance(provenance.get(required_bridge), dict):
                    continue
                resolved.add(gap)
    return resolved


@dataclass(frozen=True)
class CandidateEvidenceContext:
    event: MarketEvent | None
    security: Security
    snapshot: FeatureSnapshot
    document: Document | None
    source: Source | None
    claims: list[Claim]
    evidence_items: list[EvidenceItem]
    research_snapshot: ResearchSnapshot | None
    risk_proposal: RiskProposal | None


def audit_candidate_evidence(session: Session, candidate: Candidate) -> dict[str, Any]:
    """Audit automated evaluation inputs without making early-stage evidence a purity test."""

    event = (
        session.get(MarketEvent, candidate.market_event_id) if candidate.market_event_id else None
    )
    security_id = candidate.security_id or (event.security_id if event else None)
    security = session.get(Security, security_id) if security_id else None
    snapshot = session.get(FeatureSnapshot, candidate.feature_snapshot_id)
    assert security is not None and snapshot is not None
    cluster = session.get(EventCluster, event.event_cluster_id) if event else None
    document = session.get(Document, cluster.canonical_document_id) if cluster else None
    source = session.get(Source, document.source_id) if document else None
    claims = (
        list(session.scalars(select(Claim).where(Claim.market_event_id == event.id)))
        if event
        else []
    )
    evidence_items = list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )
    research_snapshot = session.scalar(
        select(ResearchSnapshot)
        .where(ResearchSnapshot.candidate_id == candidate.id)
        .order_by(ResearchSnapshot.version.desc())
    )
    risk_proposal = session.scalar(
        select(RiskProposal)
        .where(RiskProposal.candidate_id == candidate.id)
        .order_by(RiskProposal.as_of.desc())
    )
    return audit_candidate_evidence_context(
        candidate,
        CandidateEvidenceContext(
            event=event,
            security=security,
            snapshot=snapshot,
            document=document,
            source=source,
            claims=claims,
            evidence_items=evidence_items,
            research_snapshot=research_snapshot,
            risk_proposal=risk_proposal,
        ),
    )


def audit_candidate_evidence_context(
    candidate: Candidate, context: CandidateEvidenceContext
) -> dict[str, Any]:
    """Evaluate one candidate from caller-provided rows for exact batched list semantics."""

    event = context.event
    security = context.security
    snapshot = context.snapshot
    document = context.document
    source = context.source
    claims = context.claims
    evidence_items = context.evidence_items
    research_snapshot = context.research_snapshot
    risk_proposal = context.risk_proposal
    claim_audits = (
        [_claim_quality(claim, document.normalized_text) for claim in claims] if document else []
    )
    resolved_core_gaps = resolved_core_evidence_gaps(evidence_items)
    structured_core_evidence = any(
        item.role.value == "core"
        and item.status == "active"
        and item.source_url is not None
        and "sec.gov" in item.source_url.casefold()
        and bool(item.provenance.get("source_document_ids"))
        for item in evidence_items
    )
    reliable_claims = [item for item in claim_audits if item["reliable_for_scoring"]]
    corrupted_claims = [
        item
        for item in claim_audits
        if not item["exact_span"] or not item["numeric_value_found"] or item["ambiguous_table_span"]
    ]

    observed = security.market_data_as_of
    current_price = bool(security.last_price is not None and market_data_is_current(observed))
    primary_source = bool(source and source.evidence_tier == EvidenceTier.PRIMARY) or (
        structured_core_evidence
    )
    core_evidence = any(
        item.role.value == "core" and item.status == "active" for item in evidence_items
    )
    source_cik = sec_archive_cik(document.canonical_url) if document else None
    entity_source_match = bool(
        source_cik is None or (security.cik and security.cik.zfill(10) == source_cik)
    )
    entity_resolved = (event.entity_confidence >= 0.90 if event else True) and entity_source_match
    classified_event = (
        event.subtype != "unclassified" if event else candidate.detector_type is not None
    )
    priority = candidate.research_priority or {}
    preliminary = priority.get("preliminary_valuation", {})
    quality_adjustments = (
        preliminary.get("quality_adjustments", []) if isinstance(preliminary, dict) else []
    )
    financial_drivers = event.financial_drivers if event else priority.get("economic_mechanism", "")
    core_logic = bool(financial_drivers) and (
        bool(reliable_claims) or classified_event or core_evidence
    )
    diagnostic_only = isinstance(preliminary, dict) and str(
        preliminary.get("status", "")
    ).startswith("blocked_")
    valuation_present = not diagnostic_only and (
        candidate.score_components.get("valuation_support", 0) > 0 or bool(preliminary)
    )
    expectations_present = not diagnostic_only and (
        candidate.score_components.get("expectations_gap", 0) > 0
        or bool(
            preliminary.get("expectations_gap_present") if isinstance(preliminary, dict) else False
        )
    )
    underwritten_expectations_present = bool(
        not diagnostic_only and priority.get("market_implied_assumption") and preliminary
    )
    downside_missing = any(
        "downside" in gap.casefold() or "kill criteria" in gap.casefold()
        for gap in candidate.missing_evidence
    ) and not _underwritten_downside_present(candidate, research_snapshot)

    # A single peripheral extraction defect should create a repair task, not
    # veto an otherwise coherent case. Block only when no claim is reliable or
    # at least half of the extracted claims are structurally unsafe.
    corrupted_majority = bool(claims) and len(corrupted_claims) >= ceil(len(claims) / 2)
    attribution_errors = [item for item in claim_audits if item["attribution_issue"]]
    attributed_narrative = (
        primary_source
        and entity_resolved
        and classified_event
        and core_logic
        and bool(attribution_errors)
        and all(item["confidence"] >= 0.70 for item in claim_audits)
    )
    extraction_invalid = bool(claims) and (
        corrupted_majority or (not reliable_claims and not attributed_narrative)
    )
    if not entity_source_match:
        research_action = "reject_entity_mismatch"
    elif extraction_invalid:
        research_action = "automatic_reextract_required"
    elif (
        (primary_source or core_evidence or candidate.market_event_id is None)
        and entity_resolved
        and current_price
        and core_logic
    ):
        research_action = "advance_to_diligence"
    elif (primary_source or candidate.market_event_id is None) and entity_resolved:
        research_action = "await_automatic_evidence_refresh"
    else:
        research_action = "pass_until_core_source_resolves"

    # Missing corroboration, a full model, or perfect catalyst evidence should
    # create diligence tasks, not automatically kill a coherent early-stage idea.
    core_execution_blockers: list[str] = []
    if not entity_source_match:
        core_execution_blockers.append("source_cik_does_not_match_security")
    if extraction_invalid:
        core_execution_blockers.append("unreliable_core_extraction")
    if not current_price:
        core_execution_blockers.append("missing_current_price_or_capital_snapshot")
    if not core_logic:
        core_execution_blockers.append("missing_traceable_economic_mechanism")
    if not (valuation_present or underwritten_expectations_present):
        core_execution_blockers.append("missing_valuation_or_market_implied_expectations")
    if downside_missing:
        core_execution_blockers.append("missing_bounded_downside_and_falsifiers")

    priority_missing_core = priority.get("missing_core_evidence", [])
    if isinstance(priority_missing_core, list):
        core_execution_blockers.extend(
            f"unresolved_core_evidence:{gap}"
            for gap in priority_missing_core
            if str(gap) not in resolved_core_gaps
        )
    if not (reliable_claims or structured_core_evidence):
        core_execution_blockers.append("missing_exact_span_or_structured_fact_provenance")

    if research_snapshot is None:
        core_execution_blockers.append("missing_versioned_research_snapshot")
    else:
        core_execution_blockers.extend(
            f"research_readiness:{failure}" for failure in research_snapshot.readiness_failures
        )
    if risk_proposal is None:
        core_execution_blockers.append("missing_portfolio_relative_risk_proposal")
    else:
        core_execution_blockers.extend(
            f"risk_readiness:{failure}" for failure in risk_proposal.readiness_failures
        )
    core_execution_blockers = consolidate_execution_blockers(
        core_execution_blockers,
        underwriting_resolution=research_underwriting_resolution(research_snapshot),
    )

    if not core_execution_blockers:
        judgment_readiness = "ready_for_policy_decision"
    elif extraction_invalid:
        judgment_readiness = "not_reliable_until_reextracted"
    elif all(blocker in POLICY_WAIVABLE_FAILURES for blocker in core_execution_blockers):
        judgment_readiness = "conditional_policy_review"
    else:
        judgment_readiness = "diligence_required"

    promoted = candidate.status in {
        CandidateStatus.DAILY_QUEUE,
        CandidateStatus.EVIDENCE_GATHERING,
        CandidateStatus.VALUATION_READY,
        CandidateStatus.READY_FOR_REVIEW,
        CandidateStatus.APPROVED_TRADE_INTENT,
        CandidateStatus.DEFERRED,
    }
    valuation_inputs_invalid = any(
        str(item)
        in {
            "reported_ocf_requires_normalization",
            "economic_capex_coverage_partial",
        }
        for item in quality_adjustments
    )
    if (
        (extraction_invalid or not entity_source_match)
        and candidate.status not in {CandidateStatus.REJECTED, CandidateStatus.EXPIRED}
    ) or (valuation_inputs_invalid and promoted and not diagnostic_only):
        calibration = "too_lenient_invalid_inputs"
    elif (
        research_action == "advance_to_diligence"
        and candidate.status == CandidateStatus.REJECTED
        and not candidate.hard_gate_failures
    ):
        calibration = "too_harsh_for_research_stage"
    elif research_action.startswith("pass") and promoted:
        calibration = "too_lenient_for_research_stage"
    else:
        calibration = "stage_calibrated"

    explicit_confirmatory = priority.get("missing_confirmatory_evidence", [])
    if not isinstance(explicit_confirmatory, list):
        explicit_confirmatory = []
    confirmatory_gaps = list(
        dict.fromkeys(
            [str(gap) for gap in explicit_confirmatory if str(gap) not in priority_missing_core]
            + [
                gap
                for gap in candidate.missing_evidence
                if "independent evidence" in gap.casefold() and gap not in priority_missing_core
            ]
        )
    )
    return {
        "candidate_id": str(candidate.id),
        "ticker": security.ticker,
        "automated_evaluation": {
            "status": candidate.status.value,
            "score": candidate.final_score,
            "bucket": candidate.bucket,
            "urgent": candidate.urgent,
            "calculation_version": snapshot.calculation_version,
        },
        "audit": {
            "calibration": calibration,
            "research_action": research_action,
            "judgment_readiness": judgment_readiness,
            "core_execution_blockers": core_execution_blockers,
            "confirmatory_gaps_not_automatic_blockers": confirmatory_gaps,
            "principle": (
                "Advance coherent, source-traceable asymmetry to diligence even when corroboration "
                "or a full model is incomplete; block reliance on inaccurate core inputs."
            ),
        },
        "evidence": {
            "primary_source": primary_source,
            "entity_resolved": entity_resolved,
            "source_cik": source_cik,
            "source_cik_matches_security": entity_source_match,
            "current_price_snapshot": current_price,
            "classified_event": classified_event,
            "financial_drivers": financial_drivers,
            "valuation_present": valuation_present,
            "expectations_gap_present": expectations_present,
            "claims_total": len(claims),
            "claims_reliable_for_scoring": len(reliable_claims),
            "claims_requiring_recheck": len(
                {item["claim_id"] for item in corrupted_claims + attribution_errors}
            ),
            "claim_audits": claim_audits,
            "valuation_input_warnings": list(quality_adjustments),
        },
    }
