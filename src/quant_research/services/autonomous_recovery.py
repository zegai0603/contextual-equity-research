from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    PaperExecutionRecord,
    ResearchApproval,
    ResearchSnapshot,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import CandidateStatus
from quant_research.services.autonomous_policy_contract import POLICY_REVIEWER
from quant_research.services.paper_execution import TERMINAL_STATUSES
from quant_research.services.review import CandidateStatusChange, ReviewService


class AutonomousCandidateRecovery:
    """Return stranded autonomous policy candidates to deterministic underwriting."""

    def __init__(
        self,
        session: Session,
        *,
        workflow_run_id: str | None = None,
    ) -> None:
        self.session = session
        self.workflow_run_id = workflow_run_id

    def recover_policy_candidates(self, now: datetime) -> list[dict[str, str]]:
        candidates = list(
            self.session.scalars(
                select(Candidate)
                .where(Candidate.status == CandidateStatus.APPROVED_TRADE_INTENT)
                .order_by(Candidate.created_at)
            )
        )
        if not candidates:
            return []
        candidate_ids = [candidate.id for candidate in candidates]
        intents_by_candidate, intents = self._policy_intents(candidate_ids)
        buys_by_intent, invalidated_intent_ids = self._execution_state(intents)
        recovery_rows = self._recovery_rows(
            candidates,
            intents_by_candidate,
            buys_by_intent,
            invalidated_intent_ids,
            now,
        )
        latest_research_by_candidate = self._latest_research(recovery_rows, now)
        recovered: list[dict[str, str]] = []
        changes: list[CandidateStatusChange] = []
        for candidate, buys in recovery_rows:
            self._invalidate_terminal_entries(buys, invalidated_intent_ids)
            if candidate.expires_at and aware_datetime(candidate.expires_at) <= now:
                reason = "candidate_expired"
                next_status = CandidateStatus.EXPIRED
            else:
                next_status = (
                    CandidateStatus.VALUATION_READY
                    if latest_research_by_candidate.get(candidate.id)
                    else CandidateStatus.EVIDENCE_GATHERING
                )
                reason = "policy_intent_no_longer_executable"
            changes.append(
                CandidateStatusChange(
                    candidate=candidate,
                    new_status=next_status,
                    reason=reason,
                    expiry_cutoff=(now if next_status == CandidateStatus.EXPIRED else None),
                )
            )
            recovered.append(
                {
                    "candidate_id": str(candidate.id),
                    "status": next_status.value,
                    "reason": reason,
                }
            )
        if changes:
            ReviewService(self.session).transition_candidates(
                changes,
                actor="autonomous-paper",
                workflow_name="paper_lifecycle",
                workflow_run_id=self.workflow_run_id,
                effective_at=now,
            )
            self.session.commit()
        return recovered

    def _policy_intents(
        self, candidate_ids: list[UUID]
    ) -> tuple[
        dict[UUID, list[ApprovedTradeIntentRecord]],
        list[ApprovedTradeIntentRecord],
    ]:
        intents_by_candidate: dict[UUID, list[ApprovedTradeIntentRecord]] = {}
        intents: list[ApprovedTradeIntentRecord] = []
        for intent, candidate_id in self.session.execute(
            select(ApprovedTradeIntentRecord, ResearchApproval.candidate_id)
            .join(
                ResearchApproval,
                ResearchApproval.id == ApprovedTradeIntentRecord.approval_id,
            )
            .where(
                ResearchApproval.candidate_id.in_(candidate_ids),
                ResearchApproval.reviewer == POLICY_REVIEWER,
            )
            .order_by(ApprovedTradeIntentRecord.created_at)
        ):
            intents_by_candidate.setdefault(candidate_id, []).append(intent)
            intents.append(intent)
        return intents_by_candidate, intents

    def _execution_state(
        self, intents: list[ApprovedTradeIntentRecord]
    ) -> tuple[dict[UUID, list[PaperExecutionRecord]], set[UUID]]:
        intent_ids = [intent.id for intent in intents]
        buys_by_intent: dict[UUID, list[PaperExecutionRecord]] = {}
        invalidated_intent_ids: set[UUID] = set()
        if not intent_ids:
            return buys_by_intent, invalidated_intent_ids
        for execution in self.session.scalars(
            select(PaperExecutionRecord).where(
                PaperExecutionRecord.trade_intent_id.in_(intent_ids),
                PaperExecutionRecord.side == "buy",
            )
        ):
            buys_by_intent.setdefault(execution.trade_intent_id, []).append(execution)
        invalidated_intent_ids.update(
            self.session.scalars(
                select(TradeIntentInvalidation.trade_intent_id).where(
                    TradeIntentInvalidation.trade_intent_id.in_(intent_ids)
                )
            )
        )
        return buys_by_intent, invalidated_intent_ids

    @staticmethod
    def _recovery_rows(
        candidates: list[Candidate],
        intents_by_candidate: dict[UUID, list[ApprovedTradeIntentRecord]],
        buys_by_intent: dict[UUID, list[PaperExecutionRecord]],
        invalidated_intent_ids: set[UUID],
        now: datetime,
    ) -> list[tuple[Candidate, list[PaperExecutionRecord]]]:
        rows: list[tuple[Candidate, list[PaperExecutionRecord]]] = []
        for candidate in candidates:
            candidate_intents = intents_by_candidate.get(candidate.id, [])
            if not candidate_intents:
                continue
            buys = [
                execution
                for intent in candidate_intents
                for execution in buys_by_intent.get(intent.id, [])
            ]
            if any(execution.filled_quantity > 0 for execution in buys):
                continue
            if any(execution.status not in TERMINAL_STATUSES for execution in buys):
                continue
            executed_intent_ids = {execution.trade_intent_id for execution in buys}
            if any(
                intent.id not in executed_intent_ids
                and aware_datetime(intent.expires_at) > now
                and intent.id not in invalidated_intent_ids
                for intent in candidate_intents
            ):
                continue
            rows.append((candidate, buys))
        return rows

    def _latest_research(
        self,
        recovery_rows: list[tuple[Candidate, list[PaperExecutionRecord]]],
        now: datetime,
    ) -> dict[UUID, UUID | None]:
        candidate_ids = [
            candidate.id
            for candidate, _ in recovery_rows
            if not candidate.expires_at or aware_datetime(candidate.expires_at) > now
        ]
        latest: dict[UUID, UUID | None] = {}
        if not candidate_ids:
            return latest
        for candidate_id, valuation_run_id in self.session.execute(
            select(ResearchSnapshot.candidate_id, ResearchSnapshot.valuation_run_id)
            .where(ResearchSnapshot.candidate_id.in_(candidate_ids))
            .order_by(ResearchSnapshot.candidate_id, ResearchSnapshot.version.desc())
        ):
            latest.setdefault(candidate_id, valuation_run_id)
        return latest

    def _invalidate_terminal_entries(
        self,
        buys: list[PaperExecutionRecord],
        invalidated_intent_ids: set[UUID],
    ) -> None:
        for execution in buys:
            if (
                execution.status in TERMINAL_STATUSES
                and execution.filled_quantity == 0
                and execution.trade_intent_id not in invalidated_intent_ids
            ):
                self.session.add(
                    TradeIntentInvalidation(
                        trade_intent_id=execution.trade_intent_id,
                        reason="paper_entry_terminal_without_fill",
                        observed_hash=execution.request_hash,
                        details={
                            "execution_id": str(execution.id),
                            "terminal_status": execution.status,
                        },
                    )
                )
                invalidated_intent_ids.add(execution.trade_intent_id)
