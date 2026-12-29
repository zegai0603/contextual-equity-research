from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from quant_research.config import Settings
from quant_research.services.autonomous_recovery import AutonomousCandidateRecovery
from quant_research.services.autonomous_research import AutonomousResearchPolicy
from quant_research.services.autonomous_trading import AutonomousPaperTrading
from quant_research.services.entry_priority import PaperEntryQueueService
from quant_research.services.paper_execution import (
    ExecutionClient,
    PaperExecutionService,
    PortfolioSource,
)
from quant_research.services.paper_strategy import PaperStrategyScorecardService
from quant_research.services.pipeline_documents import ImmutableObjectStore
from quant_research.storage import ObjectStore

logger = logging.getLogger(__name__)


class AutonomousPaperService:
    """Coordinate policy research, reconciliation, and paper-only trading."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        client: ExecutionClient,
        portfolio_source: PortfolioSource,
        *,
        workflow_run_id: str | None = None,
        object_store: ImmutableObjectStore | None = None,
    ) -> None:
        self.settings = settings
        store = object_store if object_store is not None else ObjectStore(settings)
        self.execution = PaperExecutionService(session, settings, client, portfolio_source)
        self.recovery = AutonomousCandidateRecovery(
            session,
            workflow_run_id=workflow_run_id,
        )
        self.research = AutonomousResearchPolicy(
            session,
            portfolio_source,
            self.recovery,
            object_store=store,
        )
        self.trading = AutonomousPaperTrading(
            session,
            settings,
            client,
            self.execution,
        )
        self.entry_queue = PaperEntryQueueService(session, settings, client)
        self.scorecard = PaperStrategyScorecardService(session, settings)

    async def run_cycle(self) -> dict[str, Any]:
        if not self.settings.autonomous_paper_enabled:
            return {"status": "disabled", "environment": "paper"}

        research_gate = self.research.daily_research_gate()
        research_ready = research_gate["status"] in {"complete", "not_applicable", "partial"}
        allowed_security_ids = (
            {UUID(value) for value in research_gate["eligible_security_ids"]}
            if research_gate["status"] == "partial"
            else None
        )
        preparation = (
            await self.research.prepare_candidates(allowed_security_ids=allowed_security_ids)
            if research_ready
            else self._blocked_preparation(research_gate)
        )
        reconciliation, blocked_cycle = await self._reconcile_cycle(
            preparation,
            research_gate,
        )
        if blocked_cycle is not None:
            return blocked_cycle
        path_kill_trips = self._record_path_kill_trips()

        if research_ready:
            position_reviews, position_review_blocks = self.research.review_prepared_positions(
                preparation.get("review_prepared", []),
                allowed_security_ids=allowed_security_ids,
            )
            approved, approval_blocks = self.research.approve_ready_candidates(
                allowed_security_ids=allowed_security_ids
            )
        else:
            position_reviews, position_review_blocks = [], []
            approved = []
            approval_blocks = [{"stage": "daily_research", "reason": str(research_gate["reason"])}]
        exits = await self.trading.process_exits()
        entry_queue = (
            await self.entry_queue.publish(allowed_security_ids=allowed_security_ids)
            if research_ready
            else None
        )
        entries = await self.trading.process_entries(entry_queue) if entry_queue else []
        connectivity_deferred = any(
            item.get("status") == "deferred_connectivity" for item in [*exits, *entries]
        )
        return {
            "status": "deferred_connectivity" if connectivity_deferred else "completed",
            "environment": "paper",
            "preparation": preparation,
            "approved": approved,
            "approval_blocks": approval_blocks,
            "position_reviews": position_reviews,
            "position_review_blocks": position_review_blocks,
            "entries": entries,
            "exits": exits,
            "reconciliation": reconciliation,
            "research_gate": research_gate,
            "path_kill_trips": path_kill_trips,
            "entry_queue_publication_id": (entry_queue["publication_id"] if entry_queue else None),
            "entry_queue": entry_queue,
        }

    def _record_path_kill_trips(self) -> list[str]:
        # Recorded trips keep blocking either way; a scorecard fault must not stop exits.
        try:
            return self.scorecard.record_path_kill_trips()
        except Exception:
            self.scorecard.session.rollback()
            logger.exception("paper path kill-rule evaluation failed; recorded trips still apply")
            return []

    @staticmethod
    def _blocked_preparation(research_gate: dict[str, Any]) -> dict[str, Any]:
        return {
            "prepared": [],
            "blocked": [
                {
                    "stage": "daily_research",
                    "reason": str(research_gate["reason"]),
                }
            ],
            "skipped": [],
            "recovered": [],
            "portfolio_snapshot_id": None,
        }

    async def _reconcile_cycle(
        self,
        preparation: dict[str, Any],
        research_gate: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        control = self.execution.control_state()
        if not control["transmission_ready"]:
            reconciliation = await self.execution.reconcile(allow_recovery_submission=False)
            # Trading resumes next cycle, after one more full reconciliation.
            released = self.execution.release_connectivity_lock(reconciliation)
            return reconciliation, {
                "status": "emergency_stopped",
                "environment": "paper",
                "connectivity_lock_released": released,
                "blocking_failures": control["blocking_failures"],
                "preparation": preparation,
                "research_gate": research_gate,
                "reconciliation": reconciliation,
                "entry_queue_publication_id": None,
                "entry_queue": None,
            }

        reconciliation = await self.execution.reconcile()
        status = (
            "deferred_connectivity"
            if reconciliation["connectivity_failures"]
            else "locked_after_reconciliation_failure"
            if reconciliation["failures"]
            else None
        )
        if status is None:
            return reconciliation, None
        return reconciliation, {
            "status": status,
            "environment": "paper",
            "preparation": preparation,
            "reconciliation": reconciliation,
            "entry_queue_publication_id": None,
            "entry_queue": None,
        }
