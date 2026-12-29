from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from quant_research.clock import utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
    ResearchApproval,
    ResearchSnapshot,
    RiskProposal,
    TradeIntentInvalidation,
    ValuationRun,
)
from quant_research.domain.enums import ApprovalMode, CandidateStatus, DecisionType, DetectorType
from quant_research.domain.falsifiers import automatic_monitoring_policy, intrinsic_value_monitoring
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.processing.valuation import MODERATE_RISK_POLICY
from quant_research.services.research_policy import (
    policy_waiver_rationale,
    portfolio_transaction_state_hash,
)


def portfolio_input_state_hash(data: PortfolioSnapshotInput) -> str:
    """Hash transaction-sensitive state, excluding normal mark-to-market movement."""

    return portfolio_transaction_state_hash(data)


def lock_candidate(session: Session, candidate_id: UUID) -> Candidate:
    """Serialize every decision-input mutation for one candidate.

    PostgreSQL holds this row lock until the surrounding transaction ends. SQLite ignores
    ``FOR UPDATE``, which keeps the unit-test contract portable while the production database
    provides the required cross-process serialization.
    """

    candidate = session.scalar(
        select(Candidate)
        .where(Candidate.id == candidate_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if candidate is None:
        raise LookupError(str(candidate_id))
    return candidate


def lock_security_candidates(session: Session, security_id: UUID) -> list[Candidate]:
    """Lock same-security candidates in a deterministic order before invalidation."""

    return list(
        session.scalars(
            select(Candidate)
            .where(Candidate.security_id == security_id)
            .order_by(Candidate.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


def research_only_candidate_ids(
    session: Session, candidates: list[Candidate], now: datetime
) -> set[UUID]:
    """Re-read research-only authority while same-security candidate locks are held."""
    from quant_research.services.paper_case_checks import is_terminally_settled
    from quant_research.services.paper_execution import TERMINAL_STATUSES
    from quant_research.services.price_basis import current_open_position_quantity

    if not candidates:
        return set()
    if candidates[0].security_id is None or any(
        item.security_id != candidates[0].security_id for item in candidates
    ):
        raise ValueError("research authority requires one identified security")
    security_id = candidates[0].security_id
    approved = set(
        session.scalars(
            select(ResearchApproval.candidate_id).where(
                ResearchApproval.candidate_id.in_(item.id for item in candidates)
            )
        )
    )
    pending = session.scalar(
        select(ApprovedTradeIntentRecord.id)
        .where(
            ApprovedTradeIntentRecord.security_id == security_id,
            (
                (
                    (ApprovedTradeIntentRecord.expires_at > now)
                    & ~select(TradeIntentInvalidation.id)
                    .where(TradeIntentInvalidation.trade_intent_id == ApprovedTradeIntentRecord.id)
                    .exists()
                    & ~select(PaperExecutionRecord.id)
                    .where(
                        PaperExecutionRecord.trade_intent_id == ApprovedTradeIntentRecord.id,
                        PaperExecutionRecord.side == "buy",
                    )
                    .exists()
                )
                | select(PaperExecutionRecord.id)
                .where(
                    PaperExecutionRecord.trade_intent_id == ApprovedTradeIntentRecord.id,
                    PaperExecutionRecord.side == "buy",
                    PaperExecutionRecord.status.not_in(TERMINAL_STATUSES),
                )
                .exists()
            ),
        )
        .limit(1)
    )
    portfolio_id = session.scalar(
        select(PortfolioSnapshot.id)
        .where(PortfolioSnapshot.as_of <= now)
        .order_by(PortfolioSnapshot.as_of.desc(), PortfolioSnapshot.id.desc())
        .limit(1)
    )
    held = session.scalar(
        select(PortfolioPosition.id)
        .where(
            PortfolioPosition.portfolio_snapshot_id == portfolio_id,
            PortfolioPosition.security_id == security_id,
            PortfolioPosition.quantity != 0,
        )
        .limit(1)
    )
    entries = session.execute(
        select(PaperExecutionRecord, ApprovedTradeIntentRecord)
        .join(
            ApprovedTradeIntentRecord,
            ApprovedTradeIntentRecord.id == PaperExecutionRecord.trade_intent_id,
        )
        .where(
            ApprovedTradeIntentRecord.security_id == security_id,
            PaperExecutionRecord.side == "buy",
            PaperExecutionRecord.filled_quantity > 0,
        )
    )
    if pending or held:
        return set()
    for entry, intent in entries:
        if is_terminally_settled(session, entry):
            continue
        sells = list(
            session.scalars(
                select(PaperExecutionRecord).where(
                    PaperExecutionRecord.trade_intent_id == intent.id,
                    PaperExecutionRecord.side == "sell",
                )
            )
        )
        quantity = current_open_position_quantity(session, intent, entry, sells, basis_cutoff=now)
        if quantity is None or quantity > 0:
            return set()
    return {
        item.id
        for item in candidates
        if item.id not in approved
        and item.status
        in {
            CandidateStatus.SCORED,
            CandidateStatus.DAILY_QUEUE,
            CandidateStatus.EVIDENCE_GATHERING,
            CandidateStatus.VALUATION_READY,
            CandidateStatus.READY_FOR_REVIEW,
        }
        and item.expires_at is not None
        and (item.expires_at if item.expires_at.tzinfo else item.expires_at.replace(tzinfo=UTC))
        > now
    }


def five_trading_days(start: datetime) -> datetime:
    value = start
    remaining = 5
    while remaining:
        value += timedelta(days=1)
        if value.weekday() < 5:
            remaining -= 1
    return value


def trade_strategy(
    research: ResearchSnapshot,
    risk: RiskProposal,
) -> dict[str, Any]:
    """Build the version-linked entry and exit policy for an approved intent."""

    return trade_strategy_payload(
        research.payload or {},
        maximum_notional=risk.proposed_max_notional,
        entry_ceiling=risk.entry_ceiling,
        expires_at=risk.expires_at,
    )


def trade_strategy_payload(
    payload: dict[str, Any],
    *,
    maximum_notional: Decimal,
    entry_ceiling: Decimal,
    expires_at: datetime,
) -> dict[str, Any]:
    """Build the canonical policy contract without requiring persistence-bound records."""

    assumptions = payload.get("assumptions", {})
    if not isinstance(assumptions, dict):
        assumptions = {}
    falsifiers = payload.get("falsifiers", [])
    if not isinstance(falsifiers, list):
        falsifiers = []
    frozen_falsifiers = [dict(item) if isinstance(item, dict) else str(item) for item in falsifiers]
    catalyst_window = payload.get("catalyst_or_evidence_window")
    evidence_deadline_at = assumptions.get("evidence_deadline_at")
    valuation = payload.get("valuation", {})
    outputs = valuation.get("outputs", {}) if isinstance(valuation, dict) else {}
    if not isinstance(outputs, dict):
        outputs = {}
    underwritten = payload.get("valuation_role") == "underwritten_target"
    base_value = outputs.get("base_value_per_share") if underwritten else None
    downside_value = outputs.get("downside_value_per_share") if underwritten else None
    maximum_holding_days = assumptions.get("maximum_holding_days", 252)
    monitoring_policy = automatic_monitoring_policy(assumptions)
    return {
        "entry": {
            "valuation_role": payload.get("valuation_role"),
            "order_type": "limit",
            "side": "buy",
            "time_in_force": "day",
            "regular_market_only": True,
            "maximum_notional": str(maximum_notional),
            "limit_price": str(entry_ceiling),
            "minimum_base_reward_to_downside": str(MODERATE_RISK_POLICY.required_reward_risk),
            "chase_policy": "never_buy_above_entry_ceiling",
            "intent_expiry": expires_at.isoformat(),
        },
        "exit": {
            **({"monitoring_policy": monitoring_policy} if monitoring_policy else {}),
            "valuation_role": payload.get("valuation_role"),
            "automation": "broker_resident_target_with_policy_fallbacks",
            "base_value_review_price": str(base_value) if base_value is not None else None,
            "downside_review_price": (str(downside_value) if downside_value is not None else None),
            "profit_action": "resting_gtc_limit_sell_at_base_value",
            "downside_action": (
                "intrinsic_scenario_for_sizing_and_review_no_automatic_price_stop"
                if monitoring_policy
                else "sell_paper_position_at_or_below_downside_value"
            ),
            **(
                {
                    "scenario_risk_note": (
                        "Intrinsic downside is a valuation scenario, not a stop price or "
                        "a guaranteed maximum loss. Source reviews and approved "
                        "position/portfolio limits remain active."
                    )
                }
                if monitoring_policy
                else {}
            ),
            "falsifier_action": "sell_paper_position_on_versioned_thesis_invalidation",
            "falsifiers": frozen_falsifiers,
            "next_evidence_window": str(catalyst_window) if catalyst_window else None,
            "evidence_deadline_at": (str(evidence_deadline_at) if evidence_deadline_at else None),
            "maximum_holding_days": int(maximum_holding_days),
            "monitoring": [
                "hourly_primary_disclosure_scan",
                "daily_price_and_portfolio_reconciliation",
                "review_on_material_filing_event_or_falsifier",
            ],
        },
    }


def authenticated_exit_policy(intent: ApprovedTradeIntentRecord) -> dict[str, Any]:
    """A new stop policy must reproduce from the frozen approved target and controls."""
    strategy = (intent.risk_constraints or {}).get("strategy", {})
    policy = strategy.get("exit", {}) if isinstance(strategy, dict) else {}
    if not isinstance(policy, dict):
        return {}
    if not intrinsic_value_monitoring(policy):
        return policy  # No reinterpretation of legacy/unknown policy versions.
    session = object_session(intent)
    approval = session.get(ResearchApproval, intent.approval_id) if session else None
    research = (
        session.get(ResearchSnapshot, approval.research_snapshot_id)
        if session and approval
        else None
    )
    valuation = (
        session.get(ValuationRun, research.valuation_run_id) if session and research else None
    )
    scenario = (valuation.inputs or {}).get("scenario") if valuation is not None else None
    source = scenario.get("source_assumption_snapshot") if isinstance(scenario, dict) else None
    lineage = (intent.risk_constraints or {}).get("approval_lineage", {})
    if (
        research is None
        or approval is None
        or valuation is None
        or not isinstance(lineage, dict)
        or lineage.get("status") != "frozen"
        or lineage.get("research_snapshot_id") != str(research.id)
        or lineage.get("approval_id") != str(approval.id)
        or lineage.get("approval_input_hash") != approval.input_hash
        or lineage.get("research_evidence_hash") != research.evidence_hash
        or not isinstance(source, dict)
        or source.get("monitoring_policy") != policy["monitoring_policy"]
    ):
        raise ValueError("automatic monitoring policy lacks its frozen approval source")
    expected = trade_strategy_payload(
        research.payload,
        maximum_notional=intent.maximum_notional,
        entry_ceiling=intent.entry_ceiling,
        expires_at=intent.expires_at,
    )["exit"]
    if policy != expected:
        raise ValueError("automatic monitoring controls differ from the approved source snapshot")
    return policy


def approved_position_review_waivers(
    entry: PaperExecutionRecord, intent: ApprovedTradeIntentRecord | None
) -> list[dict[str, str]]:
    """Carry only the frozen paper detector-maturity waiver into held review."""
    if entry.environment != "paper" or intent is None:
        return []
    session = object_session(intent)
    approval = session.get(ResearchApproval, intent.approval_id) if session else None
    research = (
        session.get(ResearchSnapshot, approval.research_snapshot_id)
        if session and approval
        else None
    )
    constraints = intent.risk_constraints or {}
    lineage = constraints.get("approval_lineage", {})
    gate = "experimental_detector_below_historical_gate"
    rationale = policy_waiver_rationale(gate)
    if (
        approval is None
        or research is None
        or entry.trade_intent_id != intent.id
        or approval.approval_mode != ApprovalMode.POLICY
        or approval.decision != DecisionType.APPROVE
        or constraints.get("approval_mode") != ApprovalMode.POLICY.value
        or gate not in constraints.get("waived_gates", [])
        or not isinstance(lineage, dict)
        or lineage.get("status") != "frozen"
        or lineage.get("approval_id") != str(approval.id)
        or lineage.get("research_snapshot_id") != str(research.id)
        or lineage.get("approval_input_hash") != approval.input_hash
        or lineage.get("research_evidence_hash") != research.evidence_hash
        or not rationale
        or {"gate": gate, "rationale": rationale} not in (approval.waived_gates or [])
    ):
        return []
    return [{"gate": gate, "rationale": rationale, "approval_id": str(approval.id)}]


def invalidate_trade_intents(
    session: Session,
    *,
    reason: str,
    observed_hash: str,
    candidate_id: UUID | None = None,
    security_id: UUID | None = None,
    detector_type: DetectorType | None = None,
    unfilled_only: bool = False,
    details: dict[str, Any] | None = None,
) -> int:
    statement = (
        select(ApprovedTradeIntentRecord)
        .join(ResearchApproval, ResearchApproval.id == ApprovedTradeIntentRecord.approval_id)
        .where(ApprovedTradeIntentRecord.expires_at > utc_now())
    )
    if candidate_id is not None:
        statement = statement.where(ResearchApproval.candidate_id == candidate_id)
    if security_id is not None or detector_type is not None:
        statement = statement.join(Candidate, Candidate.id == ResearchApproval.candidate_id)
    if security_id is not None:
        statement = statement.where(Candidate.security_id == security_id)
    if detector_type is not None:
        statement = statement.where(Candidate.detector_type == detector_type)
    if unfilled_only:
        statement = statement.where(
            ~select(PaperExecutionRecord.id)
            .where(
                PaperExecutionRecord.trade_intent_id == ApprovedTradeIntentRecord.id,
                PaperExecutionRecord.side == "buy",
            )
            .exists()
        )
    intents = list(
        session.scalars(statement.order_by(ApprovedTradeIntentRecord.id).with_for_update())
    )
    if not intents:
        return 0
    intent_ids = [intent.id for intent in intents]
    invalidated_keys = set(
        session.execute(
            select(
                TradeIntentInvalidation.trade_intent_id,
                TradeIntentInvalidation.observed_hash,
            ).where(
                TradeIntentInvalidation.trade_intent_id.in_(intent_ids),
                TradeIntentInvalidation.reason == reason,
            )
        ).tuples()
    )
    inserted = 0
    for intent in intents:
        duplicate = (
            (intent.id, observed_hash) in invalidated_keys
            if reason == "new_material_filing_or_event"
            else any(existing_id == intent.id for existing_id, _ in invalidated_keys)
        )
        if duplicate:
            continue
        session.add(
            TradeIntentInvalidation(
                trade_intent_id=intent.id,
                reason=reason,
                observed_hash=observed_hash,
                details=details or {},
            )
        )
        inserted += 1
    return inserted


def observe_held_security_change(
    session: Session,
    *,
    security_id: UUID,
    trigger: str,
    observed: dict[str, Any],
    event_at: datetime,
    decision: str = "review",
) -> int:
    """Append a paper-position review for a decision-input change, without placing orders."""

    # Keep execution-ledger dependencies at the boundary so research policy remains
    # independent of the paper-case read model during module import.
    from quant_research.services.paper_case_checks import (
        append_case_monitoring_observation,
        is_terminally_settled,
    )
    from quant_research.services.price_basis import current_open_position_quantity

    entries = list(
        session.scalars(
            select(PaperExecutionRecord)
            .join(
                ApprovedTradeIntentRecord,
                ApprovedTradeIntentRecord.id == PaperExecutionRecord.trade_intent_id,
            )
            .where(
                ApprovedTradeIntentRecord.security_id == security_id,
                PaperExecutionRecord.side == "buy",
                PaperExecutionRecord.filled_quantity > 0,
            )
        )
    )
    if not entries:
        return 0
    intent_ids = {entry.trade_intent_id for entry in entries}
    intents = {
        intent.id: intent
        for intent in session.scalars(
            select(ApprovedTradeIntentRecord).where(ApprovedTradeIntentRecord.id.in_(intent_ids))
        )
    }
    sells_by_intent: dict[UUID, list[PaperExecutionRecord]] = {}
    for sell in session.scalars(
        select(PaperExecutionRecord)
        .where(
            PaperExecutionRecord.trade_intent_id.in_(intent_ids),
            PaperExecutionRecord.side == "sell",
            PaperExecutionRecord.filled_quantity > 0,
        )
        .order_by(PaperExecutionRecord.created_at, PaperExecutionRecord.attempt_number)
    ):
        sells_by_intent.setdefault(sell.trade_intent_id, []).append(sell)
    appended = 0
    for entry in entries:
        if is_terminally_settled(session, entry):
            continue
        intent = intents.get(entry.trade_intent_id)
        remaining = (
            current_open_position_quantity(
                session,
                intent,
                entry,
                sells_by_intent.get(entry.trade_intent_id, []),
                basis_cutoff=event_at,
            )
            if intent is not None
            else None
        )
        if remaining is not None and remaining <= 0:
            continue
        observed_for_entry = observed
        if remaining is None:
            # An absent/ambiguous action ledger cannot prove an exit. Retain the
            # monitoring obligation and record the exclusion rather than treating
            # raw broker quantities as comparable across a split.
            observed_for_entry = {
                **observed,
                "position_quantity_coverage": {
                    "status": "unavailable",
                    "reason": "share_action_basis_unproven",
                },
            }
        append_case_monitoring_observation(
            session,
            entry,
            trigger=trigger,
            observed=observed_for_entry,
            decision=decision,
            event_at=event_at,
        )
        appended += 1
    return appended
