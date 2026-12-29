from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    PaperExecutionEvent,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
    ResearchApproval,
    ResearchCase,
    ResearchSnapshot,
    RiskProposal,
    Security,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import CaseStatus
from quant_research.domain.falsifiers import ExecutableFalsifier, executable_falsifiers
from quant_research.payload_hash import hash_payload
from quant_research.services.paper_monitoring_controls import (
    approved_monitoring_controls,
    effective_monitoring_controls,
)
from quant_research.services.price_basis import (
    FrozenPriceBasis,
    approved_market_price_timestamp,
    frozen_price_basis,
    unavailable_price_basis,
    valuation_price_from_current_unit,
)
from quant_research.services.research_intents import (
    approved_position_review_waivers,
    authenticated_exit_policy,
)

CASE_CHECK_EVENT_TYPE = "case_check_observation"
TERMINAL_SETTLEMENT_EVENT_TYPE = "isolated_historical_terminal_settlement"
CASE_CHECK_DECISIONS = {"keep", "review", "break"}
POSITION_REVIEW_EVENT_TYPE = "position_review_decision"
POSITION_REVIEW_OUTCOMES = {"keep", "watch", "break"}


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _iso(value: datetime | None) -> str | None:
    return aware_datetime(value).isoformat() if value is not None else None


def _deadline(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return aware_datetime(parsed)


def case_resolution_decision(research_case: ResearchCase | None) -> str:
    """Map the current case outcome to a monitoring decision without a reviewer gate."""

    if research_case is None:
        return "review"
    if research_case.status == CaseStatus.REJECTED:
        return "break"
    if research_case.status in {CaseStatus.UNTESTED, CaseStatus.ACCEPTED, CaseStatus.WATCH}:
        return "keep"
    return "review"


def is_terminally_settled(session: Session, execution: PaperExecutionRecord) -> bool:
    """Whether a sourced terminal accounting event has closed this exposure."""

    return (
        session.scalar(
            select(PaperExecutionEvent.id).where(
                PaperExecutionEvent.execution_id == execution.id,
                PaperExecutionEvent.event_type == TERMINAL_SETTLEMENT_EVENT_TYPE,
                PaperExecutionEvent.payload["source_state"]
                .as_string()
                .in_({"closed_settled", "closed_converted"}),
            )
        )
        is not None
    )


def evaluate_falsifiers(
    raw_falsifiers: object,
    *,
    current_review_price: Decimal | None,
    paper_mark: Decimal | None,
    evaluated_at: datetime,
    fundamental_snapshot_changed: bool | None = None,
    research_case_rejected: bool | None = None,
    event_source_status_updated: bool | None = None,
    event_source_status_failed: bool | None = None,
    price_threshold_factors: dict[str, Decimal | None] | None = None,
    price_threshold_cash_offsets: dict[str, Decimal | None] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate canonical rules while preserving narrative and malformed uncertainty."""

    if not isinstance(raw_falsifiers, list):
        return []
    values = {
        "current_review_price": current_review_price,
        "paper_mark_price": paper_mark,
        "fundamental_snapshot_changed": fundamental_snapshot_changed,
        "research_case_rejected": research_case_rejected,
        "event_source_status_updated": event_source_status_updated,
        "event_source_status_failed": event_source_status_failed,
    }
    evaluated: list[dict[str, Any]] = []
    for index, item in enumerate(raw_falsifiers):
        if not isinstance(item, dict):
            statement = str(item).strip()
            if statement:
                evaluated.append(
                    {
                        "statement": statement,
                        "status": "not_evaluated",
                        "evaluated_at": None,
                    }
                )
            continue
        try:
            rule = ExecutableFalsifier.model_validate(item)
        except ValueError:
            statement = str(item.get("statement") or item.get("falsifier") or "").strip()
            evaluated.append(
                {
                    "id": str(
                        item.get("id") or item.get("falsifier_id") or f"falsifier_{index + 1}"
                    ),
                    "statement": statement or None,
                    "status": "not_evaluated",
                    "evaluated_at": None,
                }
            )
            continue
        threshold: Decimal | bool = (
            rule.threshold if isinstance(rule.threshold, bool) else Decimal(rule.threshold)
        )
        frozen_threshold = threshold
        price_metric = rule.metric in {"current_review_price", "paper_mark_price"}
        factor = (
            price_threshold_factors.get(rule.metric, Decimal("1"))
            if price_threshold_factors is not None
            else Decimal("1")
        )
        cash_offset = (
            price_threshold_cash_offsets.get(rule.metric)
            if price_threshold_cash_offsets is not None
            else Decimal("0")
        )
        if price_metric and (factor is None or not factor.is_finite() or factor <= 0):
            factor = None
        elif price_metric:
            assert isinstance(threshold, Decimal)
            assert factor is not None
            adjusted = valuation_price_from_current_unit(threshold / factor, cash_offset)
            if adjusted is None:
                factor = None
            else:
                threshold = adjusted
        result: dict[str, Any] = {
            "id": rule.id,
            "statement": rule.statement,
            "source": rule.source,
            "metric": rule.metric,
            "operator": rule.operator,
            "threshold": (
                str(threshold).lower() if isinstance(threshold, bool) else str(threshold)
            ),
            "frozen_threshold": (
                str(frozen_threshold).lower()
                if isinstance(frozen_threshold, bool)
                else str(frozen_threshold)
            ),
            "price_basis_factor": str(factor) if price_metric and factor is not None else None,
            "action": rule.action,
            "status": "not_evaluated",
            "evaluated_at": None,
        }
        observed = None if price_metric and factor is None else values[rule.metric]
        result["observed_value"] = (
            str(observed).lower()
            if isinstance(observed, bool)
            else str(observed)
            if observed is not None
            else None
        )
        if observed is None:
            result["status"] = "unknown"
            evaluated.append(result)
            continue
        if rule.operator == "eq":
            triggered = observed == threshold
        else:
            assert isinstance(observed, Decimal) and isinstance(threshold, Decimal)
            triggered = {
                "lt": observed < threshold,
                "lte": observed <= threshold,
                "gt": observed > threshold,
                "gte": observed >= threshold,
            }[rule.operator]
        result["status"] = "triggered" if triggered else "not_triggered"
        result["evaluated_at"] = _iso(evaluated_at)
        evaluated.append(result)
    return evaluated


def price_break_trigger(
    exit_policy: dict[str, Any],
    *,
    price: Decimal,
    evaluated_at: datetime,
    factor: Decimal | None = Decimal("1"),
    cash_offset: Decimal | None = Decimal("0"),
) -> str | None:
    """Explicit price controls apply to entry as well as held-position monitoring."""
    return next(
        (
            str(item["id"])
            for item in evaluate_falsifiers(
                exit_policy.get("falsifiers", []),
                current_review_price=price,
                paper_mark=price,
                evaluated_at=evaluated_at,
                price_threshold_factors={
                    "current_review_price": factor,
                    "paper_mark_price": factor,
                },
                price_threshold_cash_offsets={
                    "current_review_price": cash_offset,
                    "paper_mark_price": cash_offset,
                },
            )
            if item.get("metric") in {"current_review_price", "paper_mark_price"}
            and item.get("status") in {"triggered", "unknown"}
            and item.get("action") == "break"
        ),
        None,
    )


def is_pre_lineage_legacy_intent(intent: ApprovedTradeIntentRecord | None) -> bool:
    """Identify paper intents created before approval-lineage.v1 existed."""

    if intent is None or not isinstance(intent.risk_constraints, dict):
        return False
    if intent.risk_constraints.get("approval_lineage"):
        return False
    strategy = intent.risk_constraints.get("strategy", {})
    entry = strategy.get("entry", {}) if isinstance(strategy, dict) else {}
    return isinstance(entry, dict) and "valuation_role" not in entry


def _legacy_reconstructed_lineage(
    *,
    intent: ApprovedTradeIntentRecord,
    approval: ResearchApproval,
    candidate: Candidate,
    research: ResearchSnapshot,
    risk: RiskProposal | None,
    research_case: ResearchCase | None,
) -> dict[str, Any]:
    """Build a labeled compatibility view without changing historical records."""

    research_payload = research.payload if isinstance(research.payload, dict) else {}
    return {
        "schema_version": "approval-lineage.v1",
        "status": "legacy_reconstructed",
        "frozen_at_approval": False,
        "candidate_id": str(candidate.id),
        "security_id": str(intent.security_id),
        "research_snapshot_id": str(research.id),
        "research_snapshot_version": research.version,
        "research_as_of": _iso(research.as_of),
        "research_evidence_hash": research.evidence_hash,
        "valuation_run_id": str(research.valuation_run_id) if research.valuation_run_id else None,
        "valuation_role": research_payload.get("valuation_role"),
        "risk_proposal_id": str(risk.id) if risk is not None else None,
        "risk_portfolio_snapshot_id": (
            str(risk.portfolio_snapshot_id) if risk is not None else None
        ),
        "approval_id": str(approval.id),
        "approval_input_hash": approval.input_hash,
        "case_id": str(research_case.id) if research_case is not None else None,
        "case_status": (research_case.status.value if research_case is not None else "unknown"),
        "case_hash": None,
    }


def _observation_lineage(
    session: Session,
    intent: ApprovedTradeIntentRecord | None,
) -> dict[str, Any]:
    if intent is None or not isinstance(intent.risk_constraints, dict):
        return {}
    raw = intent.risk_constraints.get("approval_lineage")
    if isinstance(raw, dict) and raw:
        return dict(raw)
    if not is_pre_lineage_legacy_intent(intent):
        return {}
    approval = session.get(ResearchApproval, intent.approval_id)
    if approval is None:
        return {}
    candidate = session.get(Candidate, approval.candidate_id)
    research = session.get(ResearchSnapshot, approval.research_snapshot_id)
    if candidate is None or research is None:
        return {}
    return _legacy_reconstructed_lineage(
        intent=intent,
        approval=approval,
        candidate=candidate,
        research=research,
        risk=session.get(RiskProposal, approval.risk_proposal_id),
        research_case=session.scalar(
            select(ResearchCase).where(ResearchCase.candidate_id == candidate.id)
        ),
    )


def _unassessable_case_check(
    *,
    now: datetime,
    portfolio: PortfolioSnapshot | None,
    reason: str,
    missing_fields: list[str],
    lineage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "paper-case-check.v1",
        "status": "unassessable",
        "unavailable_reason": reason,
        "review_required": True,
        "reasons": [reason],
        "paper_mark": {
            "price": None,
            "as_of": _iso(portfolio.as_of) if portfolio else None,
            "portfolio_snapshot_id": str(portfolio.id) if portfolio else None,
            "source": "portfolio_snapshot" if portfolio else "unknown",
        },
        "current_review": {"price": None, "as_of": None, "source": "unknown"},
        "lineage": lineage or {"status": "missing", "frozen_at_approval": False},
        "case_id": (lineage or {}).get("case_id"),
        "case_status": (lineage or {}).get("case_status", "unknown"),
        "case_readiness": [reason],
        "paper_mark_price": None,
        "paper_mark_source": "unknown",
        "paper_mark_as_of": _iso(portfolio.as_of) if portfolio else None,
        "paper_portfolio_snapshot_id": str(portfolio.id) if portfolio else None,
        "current_review_price": None,
        "current_review_as_of": None,
        "entry_price": None,
        "entered_at": None,
        "base_value_per_share": None,
        "downside_value_per_share": None,
        "valuation_horizon": None,
        "maximum_holding_days": None,
        "server_now": _iso(now),
        "next_evidence_window": None,
        "evidence_deadline_at": None,
        "evidence_deadline_source": "unknown",
        "evidence_overdue": None,
        "falsifiers": [],
        "entry_expectations": None,
        "evidence_window": {"deadline_at": None, "overdue": None},
        "same_security_research": None,
        "data_quality": {"missing_fields": sorted(set(missing_fields))},
    }


def append_case_monitoring_observation(
    session: Session,
    entry: PaperExecutionRecord,
    *,
    trigger: str,
    observed: dict[str, Any],
    decision: str | None = None,
    event_at: datetime | None = None,
) -> PaperExecutionEvent:
    """Append one deduplicated monitoring decision to the paper execution ledger."""

    intent = session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
    if decision is None:
        approval = session.get(ResearchApproval, intent.approval_id) if intent is not None else None
        research_case = (
            session.scalar(
                select(ResearchCase).where(ResearchCase.candidate_id == approval.candidate_id)
            )
            if approval is not None
            else None
        )
        decision = case_resolution_decision(research_case)
    if decision not in CASE_CHECK_DECISIONS:
        raise ValueError("case-check decision must be keep, review, or break")
    lineage = _observation_lineage(session, intent)
    lineage_status = str(lineage.get("status") or "missing")
    payload = {
        "schema_version": "case-check-observation.v1",
        "environment": "paper",
        "trade_intent_id": str(entry.trade_intent_id),
        "entry_execution_id": str(entry.id),
        "held_candidate_id": lineage.get("candidate_id"),
        "held_case_id": lineage.get("case_id"),
        "held_research_snapshot_id": lineage.get("research_snapshot_id"),
        "lineage_status": lineage_status,
        "lineage_frozen_at_approval": lineage_status == "frozen",
        "trigger": trigger,
        "decision": decision,
        "observed": observed,
    }
    event_hash = hash_payload(payload)
    existing = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.execution_id == entry.id,
            PaperExecutionEvent.event_hash == event_hash,
        )
    )
    if existing is not None:
        return existing
    event = PaperExecutionEvent(
        execution_id=entry.id,
        event_hash=event_hash,
        event_type=CASE_CHECK_EVENT_TYPE,
        broker_status=entry.status,
        event_at=aware_datetime(event_at or utc_now()),
        payload=payload,
    )
    session.add(event)
    session.flush()
    return event


def build_paper_case_check(
    execution: PaperExecutionRecord,
    *,
    intent: ApprovedTradeIntentRecord | None,
    approval: ResearchApproval | None,
    candidate: Candidate | None,
    research: ResearchSnapshot | None,
    risk: RiskProposal | None,
    research_case: ResearchCase | None,
    security: Security | None,
    latest_same_security: tuple[Candidate, ResearchSnapshot] | None,
    portfolio: PortfolioSnapshot | None,
    position: PortfolioPosition | None,
    position_diagnostics: dict[str, Any] | None,
    monitoring_observation: PaperExecutionEvent | None = None,
    position_review: PaperExecutionEvent | None = None,
    pending_invalidations: list[TradeIntentInvalidation] | None = None,
    event_source_status: tuple[bool | None, bool | None] = (None, None),
    share_actions_coverage: dict[str, Any] | None = None,
    now: datetime | None = None,
    position_closed: bool = False,
) -> dict[str, Any] | None:
    """Build one position review without mutating the execution or research workflow."""

    if execution.side != "buy" or execution.filled_quantity <= 0:
        return None
    now = aware_datetime(now or utc_now())
    missing: list[str] = []
    if intent is None or approval is None or candidate is None or research is None:
        return _unassessable_case_check(
            now=now,
            portfolio=portfolio,
            reason="missing_approval_lineage",
            missing_fields=["approval_lineage"],
        )

    raw_lineage = intent.risk_constraints.get("approval_lineage")
    lineage = dict(raw_lineage) if isinstance(raw_lineage, dict) else {}
    legacy_reconstructed = is_pre_lineage_legacy_intent(intent)
    if legacy_reconstructed:
        lineage = _legacy_reconstructed_lineage(
            intent=intent,
            approval=approval,
            candidate=candidate,
            research=research,
            risk=risk,
            research_case=research_case,
        )
        missing.extend(["frozen_approval_lineage", "case_hash"])
    elif lineage.get("status") != "frozen" or not lineage.get("case_hash"):
        return _unassessable_case_check(
            now=now,
            portfolio=portfolio,
            reason="approval_lineage_not_frozen",
            missing_fields=["frozen_approval_lineage", "case_hash"],
            lineage=lineage,
        )
    from quant_research.services.filing_coverage import authenticate_approval_source_observations

    try:
        authenticate_approval_source_observations(approval, intent)
    except ValueError:
        return _unassessable_case_check(
            now=now,
            portfolio=portfolio,
            reason="approval_source_observation_unreconciled",
            missing_fields=["source_observation_proofs"],
            lineage=lineage,
        )
    if execution.first_filled_at is None:
        return _unassessable_case_check(
            now=now,
            portfolio=portfolio,
            reason="first_fill_time_unavailable",
            missing_fields=["first_filled_at"],
            lineage=lineage,
        )

    if research_case is None:
        missing.append("current_research_case")

    try:
        exit_policy = authenticated_exit_policy(intent)
    except ValueError:
        return _unassessable_case_check(
            now=now,
            portfolio=portfolio,
            reason="automatic_monitoring_policy_mismatch",
            missing_fields=["frozen_monitoring_policy"],
            lineage=lineage,
        )
    research_payload = research.payload if isinstance(research.payload, dict) else {}
    valuation = research_payload.get("valuation", {})
    valuation = valuation if isinstance(valuation, dict) else {}
    outputs = valuation.get("outputs", {})
    outputs = outputs if isinstance(outputs, dict) else {}
    base_value = exit_policy.get("base_value_review_price")
    downside_value = exit_policy.get("downside_review_price")
    maximum_holding_days = exit_policy.get("maximum_holding_days")
    evidence_window = exit_policy.get("next_evidence_window")
    deadline_value = exit_policy.get("evidence_deadline_at")
    deadline_source = "approved_strategy"
    evidence_deadline = _deadline(deadline_value)
    approved_evidence_deadline = evidence_deadline
    latest_review_payload = (
        position_review.payload
        if position_review is not None and isinstance(position_review.payload, dict)
        else {}
    )
    review_outcome = str(latest_review_payload.get("outcome") or "")
    review_deadline = _deadline(latest_review_payload.get("next_evidence_deadline_at"))
    completed_review = latest_review_payload.get(
        "schema_version"
    ) == "position-review.v1" and review_outcome in {"keep", "watch"}
    if completed_review:
        # New evidence supersedes the acknowledgement, not its promised review deadline.
        evidence_deadline = review_deadline
        deadline_source = "position_review"
    if maximum_holding_days is None:
        unavailable = ["maximum_holding_days"]
        return _unassessable_case_check(
            now=now,
            portfolio=portfolio,
            reason="approved_exit_policy_incomplete",
            missing_fields=unavailable,
            lineage=lineage,
        )
    if evidence_deadline is None:
        missing.append("evidence_deadline_at")
    overdue = now >= evidence_deadline if evidence_deadline is not None else None

    diagnostic_mark = _decimal((position_diagnostics or {}).get("current_price"))
    position_mark = (
        position.market_value / position.quantity
        if position is not None and position.quantity > 0
        else None
    )
    paper_mark = diagnostic_mark or position_mark
    if paper_mark is None:
        missing.append("paper_mark_price")
    if portfolio is None:
        missing.append("paper_mark_as_of")
    paper_mark_source = (
        str(portfolio.source_metadata.get("source") or "unknown")
        if portfolio is not None
        else "unknown"
    )

    current_review_price = security.last_price if security is not None else None
    current_review_as_of = security.market_data_as_of if security is not None else None
    if current_review_price is None:
        missing.append("current_review_price")
    if current_review_as_of is None:
        missing.append("current_review_as_of")

    current_price_basis: FrozenPriceBasis | None = None
    paper_price_basis: FrozenPriceBasis | None = None
    entry_price_basis: FrozenPriceBasis | None = None
    approved_marker = approved_market_price_timestamp(research)
    if current_review_as_of is not None:
        current_price_basis = (
            frozen_price_basis(
                intent,
                share_actions_coverage,
                price_as_of=current_review_as_of,
                source_cutoff=now,
                frozen_price_timestamp=approved_marker,
            )
            if approved_marker is not None
            else unavailable_price_basis(
                intent,
                price_as_of=current_review_as_of,
                source_cutoff=now,
                reason="missing_approved_market_price_marker",
            )
        )
        if not current_price_basis.valuation_available:
            missing.append("current_review_price_basis")
    if portfolio is not None:
        paper_price_basis = (
            frozen_price_basis(
                intent,
                share_actions_coverage,
                price_as_of=portfolio.as_of,
                source_cutoff=now,
                frozen_price_timestamp=approved_marker,
            )
            if approved_marker is not None
            else unavailable_price_basis(
                intent,
                price_as_of=portfolio.as_of,
                source_cutoff=now,
                reason="missing_approved_market_price_marker",
            )
        )
        if not paper_price_basis.valuation_available:
            missing.append("paper_mark_price_basis")
        entry_price_basis = frozen_price_basis(
            intent,
            share_actions_coverage,
            price_as_of=portfolio.as_of,
            source_cutoff=now,
            frozen_price_timestamp=execution.first_filled_at,
        )
        if not entry_price_basis.available:
            missing.append("entry_fill_price_basis")

    base_decimal = _decimal(base_value)
    downside_decimal = _decimal(downside_value)
    current_base = (
        current_price_basis.valuation_price(base_decimal) if current_price_basis else None
    )
    current_downside = (
        current_price_basis.valuation_price(downside_decimal) if current_price_basis else None
    )
    paper_base = paper_price_basis.valuation_price(base_decimal) if paper_price_basis else None
    paper_downside = (
        paper_price_basis.valuation_price(downside_decimal) if paper_price_basis else None
    )
    if current_price_basis and (current_base is None or current_downside is None):
        missing.append("current_review_price_basis")
    if paper_price_basis and (paper_base is None or paper_downside is None):
        missing.append("paper_mark_price_basis")

    newer = False
    same_security_payload: dict[str, Any] | None = None
    if latest_same_security is not None:
        latest_candidate, latest_research = latest_same_security
        newer = latest_research.id != research.id and aware_datetime(
            latest_research.as_of
        ) > aware_datetime(research.as_of)
        same_security_payload = {
            "newer_than_approved": newer,
            "candidate_id": str(latest_candidate.id),
            "research_snapshot_id": str(latest_research.id),
            "research_snapshot_version": latest_research.version,
            "research_as_of": _iso(latest_research.as_of),
            "research_evidence_hash": latest_research.evidence_hash,
            "valuation_run_id": (
                str(latest_research.valuation_run_id) if latest_research.valuation_run_id else None
            ),
            "readiness_failures": list(latest_research.readiness_failures),
            "input_lineage": (
                latest_research.payload.get("input_lineage", {})
                if isinstance(latest_research.payload, dict)
                else {}
            ),
        }

    raw_falsifiers, monitoring_controls = effective_monitoring_controls(
        intent, latest_review_payload
    )
    monitoring_controls_proposal = approved_monitoring_controls(intent)
    proposal_failures = []
    if monitoring_controls_proposal is None:
        proposal_failures.append("approved_downside_unavailable_or_existing_executable_controls")
    if any("price_basis" in field or field == "price_falsifier_valuation" for field in missing):
        proposal_failures.append("approved_price_basis_unavailable")
        monitoring_controls_proposal = None
    falsifiers = evaluate_falsifiers(
        raw_falsifiers,
        current_review_price=current_review_price,
        paper_mark=paper_mark,
        evaluated_at=now,
        fundamental_snapshot_changed=newer,
        research_case_rejected=(
            research_case.status == CaseStatus.REJECTED if research_case is not None else None
        ),
        event_source_status_updated=event_source_status[0],
        event_source_status_failed=event_source_status[1],
        price_threshold_factors={
            "current_review_price": (
                current_price_basis.factor
                if current_price_basis is not None and current_price_basis.valuation_available
                else None
            ),
            "paper_mark_price": paper_price_basis.factor
            if paper_price_basis is not None and paper_price_basis.valuation_available
            else None,
        },
        price_threshold_cash_offsets={
            "current_review_price": current_price_basis.cash_offset
            if current_price_basis
            else None,
            "paper_mark_price": paper_price_basis.cash_offset if paper_price_basis else None,
        },
    )
    if not executable_falsifiers(raw_falsifiers):
        missing.append("executable_falsifiers")
    if any(
        item.get("status") == "unknown"
        and item.get("metric") in {"current_review_price", "paper_mark_price"}
        and item.get("price_basis_factor") is None
        for item in falsifiers
    ):
        missing.append("price_falsifier_valuation")

    reasons: list[str] = []
    if research_case is None:
        reasons.append("current_research_case_unavailable")
    if evidence_deadline is None or not executable_falsifiers(raw_falsifiers):
        reasons.append("current_monitoring_controls_incomplete")
    if any(
        item in missing
        for item in {
            "current_review_price_basis",
            "paper_mark_price_basis",
            "entry_fill_price_basis",
            "price_falsifier_valuation",
        }
    ):
        reasons.append("price_basis_unavailable")
    triggered_breaks = [
        item.get("id") or item.get("statement")
        for item in falsifiers
        if item.get("status") == "triggered" and item.get("action") == "break"
    ]
    triggered_reviews = [
        item.get("id") or item.get("statement")
        for item in falsifiers
        if item.get("status") == "triggered" and item.get("action") == "review"
    ]
    triggered_falsifiers = triggered_breaks + triggered_reviews
    if triggered_breaks:
        reasons.append("structured_falsifier_triggered")
    if triggered_reviews:
        reasons.append("structured_falsifier_review")
    if any(
        item.get("status") == "unknown" and item.get("id", "").startswith("event_source_")
        for item in falsifiers
    ):
        reasons.append("event_source_status_unobserved")
    monitoring_decision = (
        str(monitoring_observation.payload.get("decision"))
        if monitoring_observation is not None
        else None
    )
    monitoring_trigger = (
        str(monitoring_observation.payload.get("trigger"))
        if monitoring_observation is not None
        else None
    )
    terminal_settled = bool(
        monitoring_observation is not None
        and monitoring_observation.payload.get("source_state")
        in {"closed_settled", "closed_converted"}
    )
    closed_position = terminal_settled or position_closed
    closure_source = "terminal_settlement" if terminal_settled else "reconciled_broker_fills"
    if monitoring_decision == "review" and monitoring_trigger:
        reasons.append(monitoring_trigger)
    if monitoring_decision == "break" and monitoring_trigger:
        reasons.append(monitoring_trigger)
    invalidations = list(pending_invalidations or [])
    persistent_exit_invalidations = [
        item
        for item in invalidations
        if item.reason == "research_case_revision_changed"
        and str((item.details or {}).get("status")) == "rejected"
    ]
    case_decision = case_resolution_decision(research_case)
    if case_decision == "break":
        reasons.append("case_rejected")
    recommended_decision: str | None = (
        "break"
        if case_decision == "break"
        or triggered_breaks
        or monitoring_decision == "break"
        or persistent_exit_invalidations
        else "keep"
        if case_decision == "keep" and not reasons and not triggered_reviews
        else "review"
    )
    current_readiness = list(
        latest_same_security[1].readiness_failures
        if latest_same_security is not None and newer
        else research.readiness_failures
    )
    review_waivers = [
        waiver
        for waiver in approved_position_review_waivers(execution, intent)
        if waiver["gate"] in current_readiness
    ]
    review_waived_gates = {waiver["gate"] for waiver in review_waivers}
    review_evidence = {
        "schema_version": "position-review-input.v1",
        "environment": "paper",
        "entry_execution_id": str(execution.id),
        "trade_intent_id": str(execution.trade_intent_id),
        "symbol": execution.symbol.upper(),
        "lineage_status": lineage.get("status", "missing"),
        "case_id": lineage.get("case_id"),
        "case_status": lineage.get("case_status", "unknown"),
        "case_hash": lineage.get("case_hash"),
        "case_readiness": current_readiness,
        "approved_review_waivers": review_waivers,
        "latest_research": same_security_payload,
        "monitoring_observation_id": (
            str(monitoring_observation.id) if monitoring_observation is not None else None
        ),
        "monitoring_observation_decision": monitoring_decision,
        "triggered_falsifiers": [str(item) for item in triggered_falsifiers],
        "falsifier_rules_hash": hash_payload({"rules": raw_falsifiers}),
        "falsifier_states": [
            {
                "id": item.get("id"),
                "action": item.get("action"),
                "status": item.get("status"),
            }
            for item in falsifiers
        ],
        "pending_invalidations": [
            {
                "id": str(item.id),
                "reason": item.reason,
                "observed_hash": item.observed_hash,
                "created_at": _iso(item.created_at),
            }
            for item in invalidations
        ],
    }
    review_evidence_hash = hash_payload(review_evidence)
    review_input = {
        "schema_version": "position-review-input.v1",
        "review_evidence_hash": review_evidence_hash,
        "monitoring_controls_proposal_hash": (
            monitoring_controls_proposal["hash"] if monitoring_controls_proposal else None
        ),
        "paper_portfolio_snapshot_id": str(portfolio.id) if portfolio else None,
        "paper_portfolio_as_of": _iso(portfolio.as_of) if portfolio else None,
        "paper_position_quantity": str(position.quantity) if position is not None else None,
        "paper_position_market_value": (
            str(position.market_value) if position is not None else None
        ),
        "current_review_price": (
            str(current_review_price) if current_review_price is not None else None
        ),
        "current_review_as_of": _iso(current_review_as_of),
        "prior_position_review_id": (
            str(position_review.id) if position_review is not None else None
        ),
    }
    review_input_hash = hash_payload(review_input)
    review_superseded = bool(
        position_review is not None
        and review_outcome != "break"
        and monitoring_observation is not None
        and monitoring_observation.created_at > position_review.created_at
    )
    review_matches = bool(
        position_review is not None
        and review_outcome in POSITION_REVIEW_OUTCOMES
        and (
            review_outcome == "break"
            or (
                latest_review_payload.get("review_evidence_hash") == review_evidence_hash
                and not review_superseded
            )
        )
    )
    if review_matches and review_outcome in {"keep", "watch"} and recommended_decision != "break":
        evidence_deadline = review_deadline
        deadline_source = "position_review"
        overdue = now >= evidence_deadline if evidence_deadline is not None else True
        if not overdue:
            reasons = [
                reason
                for reason in reasons
                if reason in {"price_basis_unavailable", "current_research_case_unavailable"}
            ]
            if not executable_falsifiers(raw_falsifiers):
                reasons.append("current_monitoring_controls_incomplete")
            recommended_decision = "review" if reasons else review_outcome
            if "evidence_deadline_at" in missing:
                missing.remove("evidence_deadline_at")
    elif review_matches and review_outcome == "break":
        recommended_decision = "break"
        reasons = ["authenticated_position_review_break"]
    if completed_review and overdue and recommended_decision != "break":
        recommended_decision = "review"
    review_required = recommended_decision == "review" or bool(
        review_matches and review_outcome in {"keep", "watch"} and overdue
    )
    if review_required and completed_review and overdue:
        reasons.append("position_review_evidence_deadline_overdue")

    if closed_position:
        # Proven closure has no current investment decision.
        recommended_decision = None
        review_required = False
        reasons = (
            [monitoring_trigger or "isolated_terminal_settlement"]
            if terminal_settled
            else [closure_source]
        )

    review_eligibility_failures = sorted(
        set(
            [
                *(item for item in missing if item not in {"frozen_approval_lineage", "case_hash"}),
                *(item for item in current_readiness if item not in review_waived_gates),
            ]
            + (["structured_falsifier_triggered"] if triggered_breaks else [])
            + (["case_rejected"] if case_decision == "break" else [])
            + [f"nonwaivable_invalidation:{item.reason}" for item in persistent_exit_invalidations]
        )
    )
    entry_price = execution.filled_avg_price
    quantity = execution.filled_quantity
    paper_entry_price = entry_price_basis.price(entry_price) if entry_price_basis else None
    paper_quantity = entry_price_basis.quantity(quantity) if entry_price_basis else None
    unrealized_pnl = (
        (paper_mark - paper_entry_price) * paper_quantity
        if paper_mark is not None and paper_entry_price is not None and paper_quantity is not None
        else None
    )
    if closed_position:
        # Fills and settlement terms remain in history; current exposure is closed.
        missing = []
        current_review_price = None
        current_review_as_of = None
        paper_mark = None
        paper_mark_source = closure_source
        position = None
        entry_price = None
        paper_entry_price = None
        paper_quantity = None
        current_base = None
        current_downside = None
        paper_base = None
        paper_downside = None
        unrealized_pnl = None
        falsifiers = []
        monitoring_decision = None
        evidence_deadline = None
        overdue = False
    return {
        "schema_version": "paper-case-check.v1",
        "status": (
            "closed"
            if closed_position
            else "break"
            if recommended_decision == "break"
            else "unassessable"
            if legacy_reconstructed and not review_matches
            else "review_required"
            if review_required
            else "watch"
            if recommended_decision == "watch"
            else "current"
        ),
        "unavailable_reason": (
            "legacy_approval_lineage_unassessable"
            if legacy_reconstructed and not closed_position
            else None
        ),
        "review_required": review_required,
        "reasons": reasons,
        "monitoring_decision": monitoring_decision,
        "case_resolution_decision": case_decision,
        "recommended_monitoring_decision": recommended_decision,
        "review_input_hash": review_input_hash,
        "review_evidence_hash": review_evidence_hash,
        "review_eligibility_failures": [] if closed_position else review_eligibility_failures,
        "approved_review_waivers": [] if closed_position else review_waivers,
        "monitoring_controls": monitoring_controls,
        "monitoring_controls_proposal": monitoring_controls_proposal,
        "monitoring_controls_proposal_failures": proposal_failures,
        "latest_position_review": (
            {
                "event_id": str(position_review.id),
                "event_at": _iso(position_review.event_at),
                "outcome": review_outcome,
                "reviewer": latest_review_payload.get("reviewer"),
                "rationale": latest_review_payload.get("rationale"),
                "next_evidence_deadline_at": latest_review_payload.get("next_evidence_deadline_at"),
                "review_input_hash": latest_review_payload.get("review_input_hash"),
                "current": review_matches,
                "superseded": review_superseded,
            }
            if position_review is not None
            else None
        ),
        "triggered_falsifiers": (
            [] if closed_position else [str(item) for item in triggered_falsifiers]
        ),
        "monitoring_observation": (
            {
                "event_id": str(monitoring_observation.id),
                "event_at": _iso(monitoring_observation.event_at),
                "trigger": monitoring_trigger,
                "decision": monitoring_decision,
                "observed": monitoring_observation.payload.get("observed", {}),
            }
            if monitoring_observation is not None
            else None
        ),
        "case_id": lineage.get("case_id"),
        "case_status": lineage.get("case_status", "unknown"),
        "case_readiness": current_readiness,
        "paper_mark_price": str(paper_mark) if paper_mark is not None else None,
        "paper_mark_source": paper_mark_source,
        "paper_mark_as_of": (_iso(portfolio.as_of) if portfolio and not closed_position else None),
        "paper_portfolio_snapshot_id": (
            str(portfolio.id) if portfolio and not closed_position else None
        ),
        "current_review_price": (
            str(current_review_price) if current_review_price is not None else None
        ),
        "current_review_as_of": _iso(current_review_as_of),
        "entry_price": str(entry_price) if entry_price is not None else None,
        "entered_at": _iso(execution.first_filled_at) if not closed_position else None,
        "base_value_per_share": str(current_base) if current_base is not None else None,
        "downside_value_per_share": (
            str(current_downside) if current_downside is not None else None
        ),
        "frozen_base_value_per_share": (
            str(base_value) if base_value is not None and not closed_position else None
        ),
        "frozen_downside_value_per_share": (
            str(downside_value) if downside_value is not None and not closed_position else None
        ),
        "price_basis": (
            None
            if closed_position
            else {
                "current_review": current_price_basis.metadata() if current_price_basis else None,
                "paper_mark": paper_price_basis.metadata() if paper_price_basis else None,
                "entry_fill": entry_price_basis.metadata() if entry_price_basis else None,
            }
        ),
        "valuation_horizon": outputs.get("time_horizon"),
        "maximum_holding_days": maximum_holding_days,
        "server_now": _iso(now),
        "next_evidence_window": str(evidence_window) if evidence_window else None,
        "evidence_deadline_at": _iso(evidence_deadline),
        "evidence_deadline_source": deadline_source if evidence_deadline else "unknown",
        "evidence_overdue": overdue,
        "falsifiers": falsifiers,
        "paper_mark": {
            "price": str(paper_mark) if paper_mark is not None else None,
            "as_of": _iso(portfolio.as_of) if portfolio and not closed_position else None,
            "portfolio_snapshot_id": (
                str(portfolio.id) if portfolio and not closed_position else None
            ),
            "source": paper_mark_source,
            "market_value": str(position.market_value) if position is not None else None,
            "quantity": str(position.quantity) if position is not None else None,
        },
        "current_review": {
            "price": str(current_review_price) if current_review_price is not None else None,
            "as_of": _iso(current_review_as_of),
            "source": closure_source
            if closed_position
            else ("security_market_data" if security is not None else "unknown"),
        },
        "lineage": lineage,
        "entry_expectations": None
        if closed_position
        else {
            "entry_price": str(paper_entry_price) if paper_entry_price is not None else None,
            "filled_quantity": str(paper_quantity) if paper_quantity is not None else None,
            "frozen_entry_price": str(entry_price) if entry_price is not None else None,
            "frozen_filled_quantity": str(quantity),
            "filled_at": _iso(execution.first_filled_at),
            "base_value_per_share": str(current_base) if current_base is not None else None,
            "downside_value_per_share": (
                str(current_downside) if current_downside is not None else None
            ),
            "frozen_base_value_per_share": str(base_value) if base_value is not None else None,
            "frozen_downside_value_per_share": (
                str(downside_value) if downside_value is not None else None
            ),
            "valuation_horizon": outputs.get("time_horizon"),
            "maximum_holding_days": maximum_holding_days,
            "evidence_window": str(evidence_window) if evidence_window else None,
            "evidence_deadline_at": _iso(approved_evidence_deadline),
            "evidence_deadline_source": (
                "approved_strategy" if approved_evidence_deadline else "unknown"
            ),
            "falsifiers": falsifiers
            if monitoring_controls is None
            else evaluate_falsifiers(
                exit_policy.get("falsifiers", []),
                current_review_price=current_review_price,
                paper_mark=paper_mark,
                evaluated_at=now,
            ),
        },
        "outcome": None
        if closed_position
        else {
            "unrealized_pnl": str(unrealized_pnl) if unrealized_pnl is not None else None,
            "base_distance_per_share": (
                str(paper_base - paper_mark)
                if paper_base is not None and paper_mark is not None
                else None
            ),
            "downside_distance_per_share": (
                str(paper_mark - paper_downside)
                if paper_downside is not None and paper_mark is not None
                else None
            ),
        },
        "evidence_window": {
            "deadline_at": _iso(evidence_deadline),
            "overdue": overdue,
            "checked_at": _iso(now),
        },
        "same_security_research": same_security_payload,
        "data_quality": {
            "missing_fields": sorted(set(missing)),
            "executable_falsifiers": sum(
                item.get("status") != "not_evaluated" for item in falsifiers
            ),
            "unevaluated_falsifiers": sum(
                item.get("status") == "not_evaluated" for item in falsifiers
            ),
        },
    }
