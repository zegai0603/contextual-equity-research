from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    ResearchApproval,
    ResearchSnapshot,
    RiskProposal,
    Security,
    TradeIntentInvalidation,
)
from quant_research.services.research_intents import trade_strategy


def approved_intent_payloads(
    session: Session,
    intents: Sequence[ApprovedTradeIntentRecord],
    *,
    now: datetime,
) -> list[dict[str, Any]]:
    """Serialize approved intents after loading every related row in bounded bulk queries."""

    if not intents:
        return []
    approvals = {
        approval.id: approval
        for approval in session.scalars(
            select(ResearchApproval).where(
                ResearchApproval.id.in_({intent.approval_id for intent in intents})
            )
        )
    }
    candidates = {
        candidate.id: candidate
        for candidate in session.scalars(
            select(Candidate).where(
                Candidate.id.in_({approval.candidate_id for approval in approvals.values()})
            )
        )
    }
    securities = {
        security.id: security
        for security in session.scalars(
            select(Security).where(Security.id.in_({intent.security_id for intent in intents}))
        )
    }
    invalidated_intent_ids = set(
        session.scalars(
            select(TradeIntentInvalidation.trade_intent_id)
            .where(TradeIntentInvalidation.trade_intent_id.in_({intent.id for intent in intents}))
            .distinct()
        )
    )
    # Intents approved before the strategy was frozen derive it from their research and risk.
    missing_strategy_approvals = [
        approval
        for intent in intents
        if "strategy" not in (intent.risk_constraints or {})
        if (approval := approvals.get(intent.approval_id)) is not None
    ]
    research_ids = {approval.research_snapshot_id for approval in missing_strategy_approvals}
    risk_ids = {approval.risk_proposal_id for approval in missing_strategy_approvals}
    research_snapshots = (
        {
            research.id: research
            for research in session.scalars(
                select(ResearchSnapshot).where(ResearchSnapshot.id.in_(research_ids))
            )
        }
        if research_ids
        else {}
    )
    risk_proposals = (
        {
            risk.id: risk
            for risk in session.scalars(select(RiskProposal).where(RiskProposal.id.in_(risk_ids)))
        }
        if risk_ids
        else {}
    )
    payloads: list[dict[str, Any]] = []
    for intent in intents:
        approval = approvals.get(intent.approval_id)
        candidate = candidates.get(approval.candidate_id) if approval else None
        security = securities.get(intent.security_id)
        effective_status = (
            "invalidated"
            if intent.id in invalidated_intent_ids
            else "expired"
            if aware_datetime(intent.expires_at) <= now
            else "approved"
        )
        constraints = dict(intent.risk_constraints or {})
        if "strategy" not in constraints and approval is not None:
            research = research_snapshots.get(approval.research_snapshot_id)
            risk = risk_proposals.get(approval.risk_proposal_id)
            if research is not None and risk is not None:
                constraints["strategy"] = trade_strategy(research, risk)
        payloads.append(
            {
                "id": intent.id,
                "approval_id": intent.approval_id,
                "candidate_id": candidate.id if candidate else None,
                "security_id": intent.security_id,
                "ticker": security.ticker if security else None,
                "company_name": security.name if security else None,
                "side": intent.side,
                "maximum_notional": intent.maximum_notional,
                "entry_ceiling": intent.entry_ceiling,
                "expires_at": intent.expires_at,
                "price_timestamp": intent.price_timestamp,
                "risk_constraints": (
                    {"strategy": constraints["strategy"]} if "strategy" in constraints else {}
                ),
                "approval_mode": approval.approval_mode if approval else None,
                "reviewer": approval.reviewer if approval else None,
                "rationale": approval.rationale if approval else None,
                "research_snapshot_id": approval.research_snapshot_id if approval else None,
                "risk_proposal_id": approval.risk_proposal_id if approval else None,
                "input_hash": approval.input_hash if approval else None,
                "effective_status": effective_status,
                "created_at": intent.created_at,
                "executable": False,
                "invalidations": [],
            }
        )
    return payloads


def load_approved_intent_views(
    session: Session, *, limit: int, offset: int, include_active: bool = False
) -> list[dict[str, Any]]:
    intents = list(
        session.scalars(
            select(ApprovedTradeIntentRecord)
            .order_by(
                ApprovedTradeIntentRecord.created_at.desc(), ApprovedTradeIntentRecord.id.desc()
            )
            .offset(offset)
            .limit(limit)
        )
    )
    now = datetime.now(UTC)
    if include_active:
        invalidated = (
            select(TradeIntentInvalidation.id)
            .where(TradeIntentInvalidation.trade_intent_id == ApprovedTradeIntentRecord.id)
            .exists()
        )
        active = session.scalars(
            select(ApprovedTradeIntentRecord).where(
                ApprovedTradeIntentRecord.expires_at > now, ~invalidated
            )
        )
        intents = list({intent.id: intent for intent in [*intents, *active]}.values())
        intents.sort(
            key=lambda intent: (aware_datetime(intent.created_at), intent.id), reverse=True
        )
    return approved_intent_payloads(session, intents, now=now)
