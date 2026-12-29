from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    Document,
    EventCluster,
    MarketEvent,
    ModelRun,
    PaperExecutionEvent,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
    ResearchApproval,
    ResearchCase,
    ResearchSnapshot,
    RiskProposal,
    Security,
    Source,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import DetectorType, EvidenceTier
from quant_research.services.paper_case_checks import (
    CASE_CHECK_EVENT_TYPE,
    POSITION_REVIEW_EVENT_TYPE,
    TERMINAL_SETTLEMENT_EVENT_TYPE,
    build_paper_case_check,
)
from quant_research.services.price_basis import (
    is_reconciled_position_closed,
    latest_share_actions_coverage,
)


@dataclass(frozen=True, slots=True)
class PaperCaseCheckContext:
    intents: dict[UUID, ApprovedTradeIntentRecord]
    approvals: dict[UUID, ResearchApproval]
    candidates: dict[UUID, Candidate]
    research: dict[UUID, ResearchSnapshot]
    risks: dict[UUID, RiskProposal]
    cases: dict[UUID, ResearchCase]
    securities: dict[UUID, Security]
    latest_same_security: dict[UUID, tuple[Candidate, ResearchSnapshot]]
    portfolio: PortfolioSnapshot | None
    positions: dict[UUID, PortfolioPosition]
    diagnostics: dict[str, dict[str, Any]]
    observations: dict[UUID, PaperExecutionEvent]
    reviews: dict[UUID, PaperExecutionEvent]
    invalidations: dict[UUID, list[TradeIntentInvalidation]]
    event_source_status: dict[UUID, tuple[bool | None, bool | None]]
    share_actions_coverage: dict[UUID, dict[str, Any] | None]
    closed_execution_ids: set[UUID]


@dataclass(frozen=True, slots=True)
class _ResearchCaseInputs:
    intents: dict[UUID, ApprovedTradeIntentRecord]
    approvals: dict[UUID, ResearchApproval]
    candidates: dict[UUID, Candidate]
    research: dict[UUID, ResearchSnapshot]
    risks: dict[UUID, RiskProposal]
    cases: dict[UUID, ResearchCase]
    securities: dict[UUID, Security]
    latest_same_security: dict[UUID, tuple[Candidate, ResearchSnapshot]]


@dataclass(frozen=True, slots=True)
class _ExecutionMonitoringInputs:
    portfolio: PortfolioSnapshot | None
    positions: dict[UUID, PortfolioPosition]
    diagnostics: dict[str, dict[str, Any]]
    observations: dict[UUID, PaperExecutionEvent]
    reviews: dict[UUID, PaperExecutionEvent]


def load_paper_case_check_context(
    session: Session,
    executions: list[PaperExecutionRecord],
) -> PaperCaseCheckContext:
    """Bulk-load the immutable and current inputs needed for execution case checks."""

    research_inputs = _load_research_case_inputs(session, executions)
    monitoring_inputs = _load_execution_monitoring_inputs(
        session,
        executions,
        set(research_inputs.securities),
    )
    invalidations_by_execution: dict[UUID, list[TradeIntentInvalidation]] = {
        execution.id: [] for execution in executions
    }
    executions_by_intent: dict[UUID, list[PaperExecutionRecord]] = {}
    for execution in executions:
        executions_by_intent.setdefault(execution.trade_intent_id, []).append(execution)
    for invalidation in session.scalars(
        select(TradeIntentInvalidation)
        .where(TradeIntentInvalidation.trade_intent_id.in_(set(executions_by_intent)))
        .order_by(TradeIntentInvalidation.created_at, TradeIntentInvalidation.id)
    ):
        for execution in executions_by_intent.get(invalidation.trade_intent_id, []):
            if aware_datetime(invalidation.created_at) > aware_datetime(execution.created_at):
                invalidations_by_execution[execution.id].append(invalidation)
    return PaperCaseCheckContext(
        intents=research_inputs.intents,
        approvals=research_inputs.approvals,
        candidates=research_inputs.candidates,
        research=research_inputs.research,
        risks=research_inputs.risks,
        cases=research_inputs.cases,
        securities=research_inputs.securities,
        latest_same_security=research_inputs.latest_same_security,
        portfolio=monitoring_inputs.portfolio,
        positions=monitoring_inputs.positions,
        diagnostics=monitoring_inputs.diagnostics,
        observations=monitoring_inputs.observations,
        reviews=monitoring_inputs.reviews,
        invalidations=invalidations_by_execution,
        event_source_status=_load_event_source_status(session, research_inputs.candidates),
        share_actions_coverage=_load_share_actions_coverage(
            session,
            {
                research_inputs.intents[execution.trade_intent_id].security_id
                for execution in executions
                if execution.side == "buy" and execution.trade_intent_id in research_inputs.intents
            },
        ),
        closed_execution_ids=_load_closed_execution_ids(
            session, executions, research_inputs.intents
        ),
    )


def _load_closed_execution_ids(
    session: Session,
    executions: list[PaperExecutionRecord],
    intents: dict[UUID, ApprovedTradeIntentRecord],
) -> set[UUID]:
    entries = [execution for execution in executions if execution.side == "buy"]
    sells: dict[UUID, list[PaperExecutionRecord]] = {}
    if entries:
        for sell in session.scalars(
            select(PaperExecutionRecord).where(
                PaperExecutionRecord.trade_intent_id.in_(
                    {entry.trade_intent_id for entry in entries}
                ),
                PaperExecutionRecord.side == "sell",
            )
        ):
            sells.setdefault(sell.trade_intent_id, []).append(sell)
    cutoff = utc_now()
    return {
        entry.id
        for entry in entries
        if entry.trade_intent_id in intents
        and is_reconciled_position_closed(
            session,
            intents[entry.trade_intent_id],
            entry,
            sells.get(entry.trade_intent_id, []),
            basis_cutoff=cutoff,
        )
    }


def _load_share_actions_coverage(
    session: Session, security_ids: set[UUID]
) -> dict[UUID, dict[str, Any] | None]:
    """Load source-known corporate-action coverage at the current decision cutoff."""

    cutoff = utc_now()
    return {
        security_id: latest_share_actions_coverage(session, security_id, cutoff)
        for security_id in security_ids
    }


def _load_event_source_status(
    session: Session, candidates: dict[UUID, Candidate]
) -> dict[UUID, tuple[bool | None, bool | None]]:
    """Read later, primary, same-security event documents without inferring status."""

    status: dict[UUID, tuple[bool | None, bool | None]] = {}
    failure_suffixes = {
        DetectorType.EARNINGS_GUIDANCE: (
            r"(?:it\s+)?(?:has\s+)?withdrawn\s+(?:its\s+)?guidance\b",
        ),
        DetectorType.RESTRUCTURING: (
            r"(?:the\s+)?(?:savings|restructuring)\s+(?:plan\s+)?(?:has\s+been\s+)?cancelled\b",
        ),
        DetectorType.CAPITAL_ALLOCATION: (
            r"(?:the\s+)?repurchase\s+(?:has\s+been\s+)?cancelled\b",
            r"(?:the\s+)?repurchase\s+will\s+not\s+be\s+completed\b",
        ),
        DetectorType.FINANCING: (
            r"(?:the\s+)?refinancing\s+(?:has\s+been\s+)?terminated\b",
            r"(?:the\s+)?refinancing\s+will\s+not\s+be\s+completed\b",
        ),
        DetectorType.CORPORATE_ACTION: (
            r"(?:the\s+)?(?:merger\s+agreement|transaction)\s+(?:has\s+been|is)\s+terminated\b",
            r"(?:the\s+)?transaction\s+will\s+not\s+be\s+completed\b",
        ),
    }
    for candidate in candidates.values():
        if candidate.detector_type not in failure_suffixes or candidate.market_event_id is None:
            continue
        original = session.get(MarketEvent, candidate.market_event_id)
        if original is None:
            status[candidate.id] = (None, None)
            continue
        later = list(
            session.execute(
                select(MarketEvent, Document, ModelRun)
                .join(EventCluster, EventCluster.id == MarketEvent.event_cluster_id)
                .join(Document, Document.id == EventCluster.canonical_document_id)
                .join(Source, Source.id == Document.source_id)
                .join(ModelRun, ModelRun.id == MarketEvent.model_run_id)
                .where(
                    MarketEvent.security_id == candidate.security_id,
                    MarketEvent.published_at > original.published_at,
                    MarketEvent.published_at <= utc_now(),
                    Source.evidence_tier == EvidenceTier.PRIMARY,
                    ModelRun.success.is_(True),
                )
            ).tuples()
        )
        later = [
            row
            for row in later
            if str((row[2].request_payload or {}).get("document_id") or "") == str(row[1].id)
        ]
        if not later:
            status[candidate.id] = (None, None)
            continue
        security = session.get(Security, candidate.security_id)
        if security is None:
            status[candidate.id] = (None, None)
            continue
        affirmative_subject = (
            rf"^\s*{re.escape(security.name)}(?:\s*\([^)]*\))?\s+"
            r"(?:announced|confirmed)\s+(?:that\s+)?"
        )
        patterns = tuple(
            affirmative_subject + suffix for suffix in failure_suffixes[candidate.detector_type]
        )
        failed = any(
            any(re.search(pattern, document.normalized_text, re.IGNORECASE) for pattern in patterns)
            for _, document, _ in later
        )
        status[candidate.id] = (True, failed)
    return status


def _load_research_case_inputs(
    session: Session,
    executions: list[PaperExecutionRecord],
) -> _ResearchCaseInputs:
    intent_ids = {row.trade_intent_id for row in executions}
    intents = {
        intent.id: intent
        for intent in session.scalars(
            select(ApprovedTradeIntentRecord).where(ApprovedTradeIntentRecord.id.in_(intent_ids))
        )
    }
    approval_ids = {intent.approval_id for intent in intents.values()}
    approvals = {
        approval.id: approval
        for approval in session.scalars(
            select(ResearchApproval).where(ResearchApproval.id.in_(approval_ids))
        )
    }
    candidate_ids = {approval.candidate_id for approval in approvals.values()}
    candidates = {
        candidate.id: candidate
        for candidate in session.scalars(select(Candidate).where(Candidate.id.in_(candidate_ids)))
    }
    research_ids = {approval.research_snapshot_id for approval in approvals.values()}
    research = {
        snapshot.id: snapshot
        for snapshot in session.scalars(
            select(ResearchSnapshot).where(ResearchSnapshot.id.in_(research_ids))
        )
    }
    risk_ids = {approval.risk_proposal_id for approval in approvals.values()}
    risks = {
        risk.id: risk
        for risk in session.scalars(select(RiskProposal).where(RiskProposal.id.in_(risk_ids)))
    }
    cases = {
        research_case.candidate_id: research_case
        for research_case in session.scalars(
            select(ResearchCase).where(ResearchCase.candidate_id.in_(candidate_ids))
        )
    }
    security_ids = {intent.security_id for intent in intents.values()}
    securities = {
        security.id: security
        for security in session.scalars(select(Security).where(Security.id.in_(security_ids)))
    }
    # Rank in the database so only each security's newest snapshot is loaded, not its history.
    ranked = (
        select(
            ResearchSnapshot.id,
            func.row_number()
            .over(
                partition_by=Candidate.security_id,
                order_by=(ResearchSnapshot.as_of.desc(), ResearchSnapshot.version.desc()),
            )
            .label("rank"),
        )
        .join(Candidate, Candidate.id == ResearchSnapshot.candidate_id)
        .where(Candidate.security_id.in_(security_ids))
        .subquery()
    )
    latest_same_security: dict[UUID, tuple[Candidate, ResearchSnapshot]] = {}
    for snapshot, candidate in session.execute(
        select(ResearchSnapshot, Candidate)
        .join(Candidate, Candidate.id == ResearchSnapshot.candidate_id)
        .join(ranked, ranked.c.id == ResearchSnapshot.id)
        .where(ranked.c.rank == 1)
    ).tuples():
        if candidate.security_id is not None:
            latest_same_security.setdefault(candidate.security_id, (candidate, snapshot))
    return _ResearchCaseInputs(
        intents=intents,
        approvals=approvals,
        candidates=candidates,
        research=research,
        risks=risks,
        cases=cases,
        securities=securities,
        latest_same_security=latest_same_security,
    )


def _load_execution_monitoring_inputs(
    session: Session,
    executions: list[PaperExecutionRecord],
    security_ids: set[UUID],
) -> _ExecutionMonitoringInputs:
    latest_portfolio = session.scalar(
        select(PortfolioSnapshot)
        .where(
            PortfolioSnapshot.source_metadata["source"].as_string() == "alpaca_paper",
            PortfolioSnapshot.source_metadata["environment"].as_string() == "paper",
            PortfolioSnapshot.source_metadata["authoritative"].as_boolean().is_(True),
        )
        .order_by(PortfolioSnapshot.as_of.desc())
        .limit(1)
    )
    execution_ids = {execution.id for execution in executions}
    observations: dict[UUID, PaperExecutionEvent] = {}
    break_observations: dict[UUID, PaperExecutionEvent] = {}
    terminal_observations: dict[UUID, PaperExecutionEvent] = {}
    reviews: dict[UUID, PaperExecutionEvent] = {}
    for event in session.scalars(
        select(PaperExecutionEvent)
        .where(
            PaperExecutionEvent.execution_id.in_(execution_ids),
            PaperExecutionEvent.event_type.in_(
                {CASE_CHECK_EVENT_TYPE, POSITION_REVIEW_EVENT_TYPE, TERMINAL_SETTLEMENT_EVENT_TYPE}
            ),
        )
        .order_by(PaperExecutionEvent.created_at.desc(), PaperExecutionEvent.id.desc())
    ):
        if (
            event.event_type in {CASE_CHECK_EVENT_TYPE, TERMINAL_SETTLEMENT_EVENT_TYPE}
            and event.payload.get("decision") == "break"
        ):
            break_observations.setdefault(event.execution_id, event)
        if event.event_type == TERMINAL_SETTLEMENT_EVENT_TYPE and event.payload.get(
            "source_state"
        ) in {"closed_settled", "closed_converted"}:
            terminal_observations.setdefault(event.execution_id, event)
        target = observations if event.event_type != POSITION_REVIEW_EVENT_TYPE else reviews
        target.setdefault(event.execution_id, event)
    observations.update(break_observations)
    observations.update(terminal_observations)
    positions = {
        position.security_id: position
        for position in (
            session.scalars(
                select(PortfolioPosition).where(
                    PortfolioPosition.portfolio_snapshot_id == latest_portfolio.id,
                    PortfolioPosition.security_id.in_(security_ids),
                )
            )
            if latest_portfolio is not None
            else []
        )
    }
    diagnostics = (
        latest_portfolio.source_metadata.get("position_diagnostics", []) if latest_portfolio else []
    )
    diagnostics_by_symbol: dict[str, dict[str, Any]] = {}
    for item in diagnostics:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").upper()
        if symbol:
            diagnostics_by_symbol.setdefault(symbol, item)
    return _ExecutionMonitoringInputs(
        portfolio=latest_portfolio,
        positions=positions,
        diagnostics=diagnostics_by_symbol,
        observations=observations,
        reviews=reviews,
    )


def build_execution_case_check(
    execution: PaperExecutionRecord,
    context: PaperCaseCheckContext,
) -> dict[str, Any] | None:
    intent = context.intents.get(execution.trade_intent_id)
    approval = context.approvals.get(intent.approval_id) if intent else None
    candidate = context.candidates.get(approval.candidate_id) if approval else None
    research = context.research.get(approval.research_snapshot_id) if approval else None
    risk = context.risks.get(approval.risk_proposal_id) if approval else None
    security_id = intent.security_id if intent else None
    return build_paper_case_check(
        execution,
        intent=intent,
        approval=approval,
        candidate=candidate,
        research=research,
        risk=risk,
        research_case=context.cases.get(candidate.id) if candidate else None,
        security=context.securities.get(security_id) if security_id else None,
        latest_same_security=(
            context.latest_same_security.get(security_id) if security_id else None
        ),
        portfolio=context.portfolio,
        position=context.positions.get(security_id) if security_id else None,
        position_diagnostics=context.diagnostics.get(execution.symbol.upper()),
        monitoring_observation=context.observations.get(execution.id),
        position_review=context.reviews.get(execution.id),
        pending_invalidations=context.invalidations.get(execution.id, []),
        event_source_status=context.event_source_status.get(candidate.id, (None, None))
        if candidate
        else (None, None),
        share_actions_coverage=context.share_actions_coverage.get(security_id)
        if security_id
        else None,
        position_closed=execution.id in context.closed_execution_ids,
    )
