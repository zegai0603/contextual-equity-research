from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    DetectorRun,
    EvidenceItem,
    PortfolioSnapshot,
    ResearchApproval,
    ResearchSnapshot,
    RiskProposal,
)
from quant_research.domain.research_schemas import (
    EvidenceItemInput,
    PortfolioSnapshotInput,
    ResearchDecisionRequest,
)
from quant_research.domain.source_schemas import DetectorFinding
from quant_research.services.portfolio_risk import PortfolioRiskService
from quant_research.services.research_candidates import ResearchCandidateService
from quant_research.services.research_decisions import ResearchDecisionService
from quant_research.services.research_snapshots import ResearchSnapshotService

__all__ = ["ResearchWorkflow"]


class ResearchWorkflow:
    """Canonical facade for the research-to-approved-intent workflow."""

    calculation_version = "research-workflow.v1"

    def __init__(self, session: Session, *, object_store: Any = None) -> None:
        self.session = session
        self.object_store = object_store
        self.candidates = ResearchCandidateService(session)
        self.research = ResearchSnapshotService(session, object_store=object_store)
        self.portfolio_risk = PortfolioRiskService(session)
        self.decisions = ResearchDecisionService(session, object_store=object_store)

    def record_finding(
        self,
        finding: DetectorFinding,
        detector_run: DetectorRun | None = None,
        *,
        commit: bool = True,
        input_fingerprint: str | None = None,
    ) -> Candidate:
        return self.candidates.record_finding(
            finding,
            detector_run,
            commit=commit,
            input_fingerprint=input_fingerprint,
        )

    def create_research_snapshot(
        self,
        candidate_id: UUID,
        assumptions: dict[str, Any] | None = None,
        *,
        held_review_entry_id: UUID | None = None,
    ) -> ResearchSnapshot:
        return self.research.create_research_snapshot(
            candidate_id, assumptions, held_review_entry_id=held_review_entry_id
        )

    def add_evidence(
        self, candidate_id: UUID, item: EvidenceItemInput
    ) -> tuple[EvidenceItem, ResearchSnapshot]:
        return self.research.add_evidence(candidate_id, item)

    def ingest_portfolio(self, data: PortfolioSnapshotInput) -> PortfolioSnapshot:
        return self.portfolio_risk.ingest_portfolio(data)

    def create_risk_proposal(
        self,
        candidate_id: UUID,
        research_snapshot_id: UUID | None = None,
        portfolio_snapshot_id: UUID | None = None,
    ) -> RiskProposal:
        return self.portfolio_risk.create_risk_proposal(
            candidate_id,
            research_snapshot_id,
            portfolio_snapshot_id,
        )

    def decide(
        self,
        candidate_id: UUID,
        request: ResearchDecisionRequest,
        *,
        policy: bool = False,
    ) -> tuple[ResearchApproval, ApprovedTradeIntentRecord]:
        return self.decisions.decide(candidate_id, request, policy=policy)
