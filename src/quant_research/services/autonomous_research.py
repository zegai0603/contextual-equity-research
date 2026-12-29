from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    CapitalStructureSnapshot,
    Document,
    FundamentalSnapshot,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
    ResearchApproval,
    ResearchSnapshot,
    RiskProposal,
    Security,
    TradeIntentInvalidation,
    WorkflowRun,
)
from quant_research.domain.enums import EVENT_DETECTOR_TYPES, CandidateStatus, DecisionType
from quant_research.domain.research_schemas import ResearchDecisionRequest
from quant_research.processing.scoring import execution_quality_score
from quant_research.services.autonomous_assumptions import (
    lineage_aware_research_assumptions,
)
from quant_research.services.autonomous_policy_contract import (
    POLICY_REVIEWER,
    PREPARATION_CATEGORY_ELIGIBILITY,
    PREPARATION_CATEGORY_TECHNICAL,
    PREPARATION_STATUSES,
)
from quant_research.services.autonomous_recovery import AutonomousCandidateRecovery
from quant_research.services.coverage_authentication import claims_coverage_screen
from quant_research.services.paper_case_checks import is_terminally_settled
from quant_research.services.paper_execution import (
    TERMINAL_STATUSES,
    PaperExecutionError,
    PortfolioSource,
)
from quant_research.services.paper_position_reviews import PaperPositionReviewService
from quant_research.services.paper_strategy import candidate_path, tripped_paths
from quant_research.services.price_basis import current_open_position_quantity
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.services.research_policy import policy_waiver_rationale
from quant_research.services.research_recovery import (
    CACHED_REFERENCE_STATUSES,
    DAILY_RESEARCH_STAGES,
    daily_research_recovery,
    held_action_coverage_due_ids,
    new_primary_filing_due_ids,
    preparation_candidates,
    reference_workflow_baseline,
    scan_input_baseline,
)
from quant_research.services.research_workflow import ResearchWorkflow
from quant_research.services.reverse_expectations_inputs import _manifest_document_ids
from quant_research.services.review import ReviewService

PREPARATION_BATCH_LIMIT = 10
PREPARATION_WORKFLOW = "paper_preparation_selection"


@dataclass(frozen=True)
class _PreparationInputs:
    identity: list[str | None]
    observed_at: datetime
    changed: bool


class AutonomousResearchPolicy:
    """Prepare and approve candidates under the autonomous paper policy."""

    def __init__(
        self,
        session: Session,
        portfolio_source: PortfolioSource,
        recovery: AutonomousCandidateRecovery,
        *,
        object_store: Any = None,
    ) -> None:
        self.session = session
        self.portfolio_source = portfolio_source
        self.recovery = recovery
        self.object_store = object_store

    def daily_research_gate(self) -> dict[str, Any]:
        has_history = self.session.scalar(
            select(WorkflowRun.id)
            .where(WorkflowRun.workflow_name.in_(DAILY_RESEARCH_STAGES))
            .limit(1)
        )
        if has_history is None:
            return {"status": "not_applicable"}
        recovery = daily_research_recovery(self.session)
        if recovery.complete:
            return {
                "status": "complete",
                "research_session": recovery.target_session.isoformat(),
            }
        eligible = self._partially_ready_security_ids(recovery.target_session.isoformat())
        if eligible is not None:
            return {
                "status": "partial",
                "research_session": recovery.target_session.isoformat(),
                "eligible_security_ids": sorted(str(identity) for identity in eligible),
                "reason": (
                    "issuer recovery remains incomplete; "
                    "only current authenticated issuers may advance"
                ),
            }
        return {
            "status": "blocked",
            "research_session": recovery.target_session.isoformat(),
            "reason": (
                "latest completed US session has not finished deterministic research; "
                f"next stage is {recovery.remaining_stages[0]}"
            ),
        }

    def _partially_ready_security_ids(self, research_session: str) -> set[UUID] | None:
        """Scope an issuer backlog without treating a partial universe as complete."""
        from quant_research.services.daily_universe_scans import has_pending_universe_scan

        now = utc_now()
        if has_pending_universe_scan(self.session, now):
            return None
        ranked = (
            select(
                WorkflowRun.id,
                func.row_number()
                .over(
                    partition_by=WorkflowRun.workflow_name,
                    order_by=(WorkflowRun.started_at.desc(), WorkflowRun.id.desc()),
                )
                .label("rank"),
            )
            .where(
                WorkflowRun.workflow_name.in_(DAILY_RESEARCH_STAGES),
                WorkflowRun.metrics["research_session"].as_string() == research_session,
                or_(WorkflowRun.finished_at.is_not(None), WorkflowRun.status != "running"),
            )
            .subquery()
        )
        checkpoint_keys = (
            "backlog_remaining",
            "completed_security_ids",
            "retry_security_ids",
            "remaining_security_ids",
            "unavailable_companyfacts_security_ids",
        )
        unavailable_type = (
            func.json_type(WorkflowRun.metrics, "$.unavailable_companyfacts_security_ids")
            if self.session.get_bind().dialect.name == "sqlite"
            else func.json_typeof(WorkflowRun.metrics["unavailable_companyfacts_security_ids"])
        )
        # Retry history and diagnostic JSON stay in the database, not the paper cycle.
        latest = {
            row.workflow_name: row
            for row in self.session.execute(
                select(
                    WorkflowRun.workflow_name,
                    WorkflowRun.status,
                    WorkflowRun.started_at,
                    WorkflowRun.finished_at,
                    WorkflowRun.metrics["status"].label("recovery_status"),
                    WorkflowRun.metrics["scan_started_at"].label("scan_started_at"),
                    *(WorkflowRun.metrics[key].label(key) for key in checkpoint_keys),
                    unavailable_type.label("unavailable_type"),
                ).where(WorkflowRun.id.in_(select(ranked.c.id).where(ranked.c.rank == 1)))
            )
        }
        checkpoint = latest.get("daily_fundamental_refresh")
        if (
            checkpoint is None
            or checkpoint.status not in {"succeeded", "blocked"}
            or not checkpoint.backlog_remaining
            or checkpoint.finished_at is None
            or not aware_datetime(checkpoint.started_at)
            <= aware_datetime(checkpoint.finished_at)
            <= now
        ):
            return None
        for stage in DAILY_RESEARCH_STAGES:
            if stage == "daily_fundamental_refresh":
                continue
            stage_run = latest.get(stage)
            if (
                stage_run is None
                or stage_run.status != "succeeded"
                or stage_run.finished_at is None
                or not aware_datetime(stage_run.started_at)
                <= aware_datetime(stage_run.finished_at)
                <= now
            ):
                return None
        # A newer scan/publication must not erase the prior reconciled cohort mid-refresh.
        downstream_started = latest["nightly_reconciliation"].started_at
        for stage in reversed(DAILY_RESEARCH_STAGES[3:-1]):
            if aware_datetime(latest[stage].finished_at) > aware_datetime(downstream_started):
                previous = self.session.execute(
                    select(
                        WorkflowRun.workflow_name,
                        WorkflowRun.status,
                        WorkflowRun.started_at,
                        WorkflowRun.finished_at,
                        WorkflowRun.metrics["scan_started_at"].label("scan_started_at"),
                    )
                    .where(
                        WorkflowRun.workflow_name == stage,
                        WorkflowRun.metrics["research_session"].as_string() == research_session,
                        WorkflowRun.started_at <= downstream_started,
                    )
                    .order_by(WorkflowRun.started_at.desc(), WorkflowRun.id.desc())
                    .limit(1)
                ).first()
                if (
                    previous is None
                    or previous.status != "succeeded"
                    or previous.finished_at is None
                    or not aware_datetime(previous.started_at)
                    <= aware_datetime(previous.finished_at)
                    <= aware_datetime(downstream_started)
                ):
                    return None
                latest[stage] = previous
            downstream_started = latest[stage].started_at
        prior = None
        for stage in DAILY_RESEARCH_STAGES:
            if stage == "daily_fundamental_refresh":
                continue
            stage_run = latest[stage]
            finished = aware_datetime(stage_run.finished_at)
            if (
                stage == "daily_reference_refresh"
                and stage_run.recovery_status in CACHED_REFERENCE_STATUSES
            ):
                baseline, _ = reference_workflow_baseline(self.session, research_session)
                if baseline is None or baseline > now:
                    return None
                finished = baseline
            input_baseline = (
                scan_input_baseline(stage_run.scan_started_at, finished)
                if stage == "after_close_universe_scans"
                else finished
            )
            if prior is not None and input_baseline < prior:
                return None
            prior = finished
        scan = latest["after_close_universe_scans"]
        cutoff = min(
            aware_datetime(checkpoint.finished_at),
            scan_input_baseline(scan.scan_started_at, scan.finished_at),
        )
        metrics = {key: getattr(checkpoint, key) for key in checkpoint_keys}
        if checkpoint.unavailable_type is None:
            metrics.pop("unavailable_companyfacts_security_ids")
        for key in checkpoint_keys[1:]:
            if key not in metrics:
                continue
            values = metrics[key]
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                return set()
        try:
            eligible = {UUID(value) for value in metrics["completed_security_ids"]}
            for key in (
                "retry_security_ids",
                "remaining_security_ids",
                "unavailable_companyfacts_security_ids",
            ):
                eligible.difference_update(UUID(value) for value in metrics.get(key, []))
        except (KeyError, TypeError, ValueError):
            return set()
        relevant = set(
            self.session.scalars(
                select(Candidate.security_id).where(
                    Candidate.status.in_(PREPARATION_STATUSES | {CandidateStatus.SCORED}),
                    or_(Candidate.expires_at.is_(None), Candidate.expires_at > now),
                )
            )
        )
        relevant.update(
            self.session.scalars(
                select(ApprovedTradeIntentRecord.security_id).where(
                    or_(
                        ApprovedTradeIntentRecord.expires_at > now,
                        select(PaperExecutionRecord.id)
                        .where(
                            PaperExecutionRecord.trade_intent_id == ApprovedTradeIntentRecord.id,
                            PaperExecutionRecord.side == "buy",
                            PaperExecutionRecord.filled_quantity > 0,
                        )
                        .exists(),
                    )
                )
            )
        )
        eligible &= relevant
        if not eligible:
            return set()
        eligible -= held_action_coverage_due_ids(self.session, now)
        eligible -= new_primary_filing_due_ids(self.session, now)
        latest_fundamental = (
            select(FundamentalSnapshot.id)
            .where(FundamentalSnapshot.security_id == Security.id)
            .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
            .limit(1)
            .correlate(Security)
            .scalar_subquery()
        )
        rows = list(
            self.session.execute(
                select(Security, FundamentalSnapshot)
                .join(FundamentalSnapshot, FundamentalSnapshot.id == latest_fundamental)
                .where(Security.id.in_(eligible), FundamentalSnapshot.as_of <= cutoff)
            )
        )
        from quant_research.services.filing_coverage import preload_filing_coverage

        preload_filing_coverage(self.session, [fundamental for _, fundamental in rows], now)
        document_ids: set[UUID] = set().union(
            *(_manifest_document_ids(fundamental) for _, fundamental in rows)
        )
        documents = {
            str(document.id): document
            for document in self.session.scalars(
                select(Document).where(Document.id.in_(document_ids))
            )
        }
        return {
            security.id
            for security, fundamental in rows
            if claims_coverage_screen(security, fundamental, now, documents)[0]["coverage_status"]
            == "complete"
        }

    async def prepare_candidates(
        self, *, allowed_security_ids: set[UUID] | None = None
    ) -> dict[str, Any]:
        now = utc_now()
        recovered = self.recovery.recover_policy_candidates(now)
        candidates = self._preparation_candidates(allowed_security_ids=allowed_security_ids)
        open_entries = []
        for entry, intent in self.session.execute(
            select(PaperExecutionRecord, ApprovedTradeIntentRecord)
            .join(
                ApprovedTradeIntentRecord,
                ApprovedTradeIntentRecord.id == PaperExecutionRecord.trade_intent_id,
            )
            .where(
                PaperExecutionRecord.environment == "paper",
                PaperExecutionRecord.side == "buy",
                PaperExecutionRecord.filled_quantity > 0,
            )
            .order_by(PaperExecutionRecord.created_at.desc(), PaperExecutionRecord.id.desc())
        ):
            if allowed_security_ids is not None and intent.security_id not in allowed_security_ids:
                continue
            if is_terminally_settled(self.session, entry):
                continue
            sells = list(
                self.session.scalars(
                    select(PaperExecutionRecord).where(
                        PaperExecutionRecord.trade_intent_id == intent.id,
                        PaperExecutionRecord.side == "sell",
                    )
                )
            )
            quantity = current_open_position_quantity(
                self.session, intent, entry, sells, basis_cutoff=now
            )
            if quantity is None or quantity > 0:
                open_entries.append((entry, intent.security_id))
        if not candidates and not self._has_pending_policy_entries(now) and not open_entries:
            return {
                "prepared": [],
                "blocked": [],
                "review_prepared": [],
                "review_blocked": [],
                "skipped": [],
                "recovered": recovered,
                "portfolio_snapshot_id": None,
            }

        workflow = ResearchWorkflow(self.session, object_store=self.object_store)
        try:
            portfolio = workflow.ingest_portfolio(await self.portfolio_source.get_snapshot())
        except Exception as error:
            self.session.rollback()
            cached_portfolio = self._fresh_cached_paper_portfolio()
            if cached_portfolio is None:
                return {
                    "prepared": [],
                    "blocked": [
                        {
                            "stage": "portfolio_snapshot",
                            "category": PREPARATION_CATEGORY_TECHNICAL,
                            "reason": f"{type(error).__name__}: {error}"[:300],
                        }
                    ],
                    "review_prepared": [],
                    "review_blocked": [],
                    "skipped": [],
                    "recovered": recovered,
                    "portfolio_snapshot_id": None,
                }
            portfolio = cached_portfolio

        recovered.extend(self.recovery.recover_policy_candidates(now))
        held_security_ids = set(
            self.session.scalars(
                select(PortfolioPosition.security_id).where(
                    PortfolioPosition.portfolio_snapshot_id == portfolio.id,
                    PortfolioPosition.quantity != 0,
                )
            )
        )
        preparation_candidates = self._preparation_candidates(
            allowed_security_ids=allowed_security_ids
        )
        skipped_by_security: dict[Any, list[Candidate]] = {}
        for candidate in preparation_candidates:
            if candidate.security_id in held_security_ids:
                skipped_by_security.setdefault(candidate.security_id, []).append(candidate)
        skipped = []
        for security_id, held_candidates in skipped_by_security.items():
            security = self.session.get(Security, security_id)
            skipped.append(
                {
                    "security_id": str(security_id),
                    "ticker": security.ticker if security is not None else "unknown",
                    "candidate_count": len(held_candidates),
                    "reason": "existing_position_in_security",
                }
            )
        prepared: list[dict[str, str]] = []
        blocked: list[dict[str, str]] = []
        review_prepared: list[dict[str, str]] = []
        review_blocked: list[dict[str, str]] = []
        held_entries: dict[UUID, PaperExecutionRecord] = {}
        for entry, security_id in open_entries:
            if security_id in held_security_ids:
                held_entries.setdefault(security_id, entry)
        for security_id, entry in held_entries.items():
            held_candidates = skipped_by_security.get(security_id, [])
            newest = (
                max(
                    held_candidates,
                    key=lambda candidate: (aware_datetime(candidate.created_at), str(candidate.id)),
                )
                if held_candidates
                else self.session.scalar(
                    select(Candidate)
                    .join(ResearchSnapshot, ResearchSnapshot.candidate_id == Candidate.id)
                    .where(Candidate.security_id == security_id)
                    .order_by(
                        ResearchSnapshot.as_of.desc(),
                        ResearchSnapshot.version.desc(),
                        ResearchSnapshot.id.desc(),
                    )
                    .limit(1)
                )
            )
            if newest is None:
                review_blocked.append(
                    {
                        "entry_execution_id": str(entry.id),
                        "reason": "held research lineage unavailable",
                    }
                )
                continue
            self._prepare_candidate(
                newest,
                portfolio,
                workflow,
                review_prepared,
                review_blocked,
                held_review_entry_id=entry.id,
            )
        pending_security_ids = self._pending_policy_authority_security_ids(now)
        # Retired event detectors' candidates are never prepared for entry. A held event
        # position is still re-underwritten through the held review above.
        entry_pool = [
            candidate
            for candidate in preparation_candidates
            if candidate.security_id not in held_security_ids | pending_security_ids
            and candidate.detector_type not in EVENT_DETECTOR_TYPES
        ]
        input_observations = self._preparation_input_observations(
            [
                candidate
                for candidate in entry_pool
                if candidate.status == CandidateStatus.READY_FOR_REVIEW
            ]
        )
        entry_candidates = self._fair_preparation_batch(entry_pool, input_observations)
        if entry_candidates:
            input_observations.update(
                self._preparation_input_observations(
                    [
                        candidate
                        for candidate in entry_candidates
                        if str(candidate.id) not in input_observations
                    ]
                )
            )
            # Record the bounded selection, including work that may fail before
            # publishing a snapshot. This is scheduling history, not approval evidence.
            attempt = WorkflowRun(
                workflow_name=PREPARATION_WORKFLOW,
                orchestrator_run_id=self.recovery.workflow_run_id,
                started_at=now,
                finished_at=now,
                status="succeeded",
                metrics={
                    "selected_candidate_ids": [str(candidate.id) for candidate in entry_candidates],
                    # These are selection observations. Writers re-read their inputs.
                    "selected_input_observations": {
                        str(candidate.id): input_observations[str(candidate.id)].identity
                        for candidate in entry_candidates
                        if str(candidate.id) in input_observations
                    },
                },
            )
            self.session.add(attempt)
            self.session.commit()
            for candidate in entry_candidates:
                if candidate.status == CandidateStatus.SCORED:
                    ReviewService(self.session).transition_candidate(
                        candidate,
                        CandidateStatus.EVIDENCE_GATHERING,
                        reason="selected_for_automatic_preparation",
                        actor=POLICY_REVIEWER,
                        workflow_name=PREPARATION_WORKFLOW,
                        workflow_run_id=str(attempt.id),
                        effective_at=now,
                    )
                    self.session.commit()
                self._prepare_candidate(candidate, portfolio, workflow, prepared, blocked)
        return {
            "prepared": prepared,
            "blocked": blocked,
            "review_prepared": review_prepared,
            "review_blocked": review_blocked,
            "skipped": skipped,
            "recovered": recovered,
            "portfolio_snapshot_id": str(portfolio.id),
        }

    def _preparation_candidates(
        self, *, allowed_security_ids: set[UUID] | None = None
    ) -> list[Candidate]:
        return preparation_candidates(
            self.session, observed_at=utc_now(), allowed_security_ids=allowed_security_ids
        )

    def _preparation_input_observations(
        self, candidates: list[Candidate]
    ) -> dict[str, _PreparationInputs]:
        if not candidates:
            return {}
        latest_fundamental = (
            select(FundamentalSnapshot.id)
            .where(FundamentalSnapshot.security_id == Candidate.security_id)
            .order_by(FundamentalSnapshot.as_of.desc())
            .limit(1)
            .correlate(Candidate)
            .scalar_subquery()
        )
        latest_capital = (
            select(CapitalStructureSnapshot.id)
            .where(CapitalStructureSnapshot.security_id == Candidate.security_id)
            .order_by(CapitalStructureSnapshot.as_of.desc())
            .limit(1)
            .correlate(Candidate)
            .scalar_subquery()
        )
        latest_research = (
            select(ResearchSnapshot.id)
            .where(ResearchSnapshot.candidate_id == Candidate.id)
            .order_by(ResearchSnapshot.version.desc())
            .limit(1)
            .correlate(Candidate)
            .scalar_subquery()
        )
        rows = self.session.execute(
            select(
                Candidate.id,
                Security.market_data_as_of,
                FundamentalSnapshot.id,
                FundamentalSnapshot.as_of,
                FundamentalSnapshot.created_at,
                CapitalStructureSnapshot.id,
                CapitalStructureSnapshot.as_of,
                CapitalStructureSnapshot.created_at,
                ResearchSnapshot.id,
                ResearchSnapshot.payload["input_lineage"],
            )
            .join(Security, Security.id == Candidate.security_id)
            .outerjoin(FundamentalSnapshot, FundamentalSnapshot.id == latest_fundamental)
            .outerjoin(CapitalStructureSnapshot, CapitalStructureSnapshot.id == latest_capital)
            .outerjoin(ResearchSnapshot, ResearchSnapshot.id == latest_research)
            .where(Candidate.id.in_(candidate.id for candidate in candidates))
        )
        result = {}
        for (
            candidate_id,
            market_at,
            fundamental_id,
            fundamental_at,
            fundamental_created,
            capital_id,
            capital_at,
            capital_created,
            research_id,
            lineage,
        ) in rows:
            identity = [
                str(fundamental_id) if fundamental_id else None,
                str(capital_id) if capital_id else None,
                aware_datetime(market_at).isoformat() if market_at else None,
            ]
            lineage = lineage if isinstance(lineage, dict) else {}
            prior = [
                lineage.get(key)
                for key in (
                    "fundamental_snapshot_id",
                    "capital_structure_snapshot_id",
                    "market_data_as_of",
                )
            ]
            result[str(candidate_id)] = _PreparationInputs(
                identity=identity,
                observed_at=max(
                    (
                        aware_datetime(value)
                        for value in (
                            market_at,
                            fundamental_at,
                            fundamental_created,
                            capital_at,
                            capital_created,
                        )
                        if value
                    ),
                    default=datetime.min.replace(tzinfo=UTC),
                ),
                changed=research_id is not None and prior != identity,
            )
        return result

    def _fair_preparation_batch(
        self,
        candidates: list[Candidate],
        input_observations: dict[str, _PreparationInputs] | None = None,
    ) -> list[Candidate]:
        if not candidates:
            return []
        candidate_ids = {str(candidate.id) for candidate in candidates}
        last_attempt: dict[str, datetime] = {}
        last_inputs: dict[str, list[str | None] | None] = {}
        attempt_count: Counter[str] = Counter()
        # Only a current candidate's lifetime can contain relevant attempts.
        for run in self.session.scalars(
            select(WorkflowRun)
            .where(
                WorkflowRun.workflow_name == PREPARATION_WORKFLOW,
                WorkflowRun.started_at
                >= min(aware_datetime(candidate.created_at) for candidate in candidates),
            )
            .order_by(WorkflowRun.started_at)
            .execution_options(yield_per=100)
        ):
            for candidate_id in (run.metrics or {}).get("selected_candidate_ids", []):
                if candidate_id in candidate_ids:
                    last_attempt[candidate_id] = aware_datetime(run.started_at)
                    last_inputs[candidate_id] = (
                        (run.metrics or {}).get("selected_input_observations", {}).get(candidate_id)
                    )
                    attempt_count[candidate_id] += 1
        never_attempted = datetime.min.replace(tzinfo=UTC)
        # Stable sort preserves execution quality within an attempt cohort. New
        # candidates go first; unchanged failures rotate instead of occupying every slot.
        ordered = sorted(
            candidates,
            key=lambda candidate: (
                last_attempt.get(str(candidate.id), never_attempted),
                attempt_count[str(candidate.id)],
            ),
        )
        if input_observations is None:
            input_observations = self._preparation_input_observations(
                [
                    candidate
                    for candidate in candidates
                    if candidate.status == CandidateStatus.READY_FOR_REVIEW
                ]
            )
        renewals = []
        renewal_security_ids = set()
        now = utc_now()
        for candidate in ordered:
            candidate_id = str(candidate.id)
            inputs = input_observations.get(candidate_id)
            if (
                candidate.status != CandidateStatus.READY_FOR_REVIEW
                or inputs is None
                or not inputs.changed
                or inputs.observed_at > now
            ):
                continue
            previous = last_inputs.get(candidate_id)
            if previous == inputs.identity or (
                previous is None
                and last_attempt.get(candidate_id, never_attempted) >= inputs.observed_at
            ):
                continue
            if candidate.security_id in renewal_security_ids:
                continue
            renewals.append(candidate)
            renewal_security_ids.add(candidate.security_id)
            if len(renewals) == PREPARATION_BATCH_LIMIT // 2:
                break
        renewal_ids = {candidate.id for candidate in renewals}
        # Half the batch remains in ordinary candidate-level rotation, including
        # siblings. A failed selected input receives no repeated privilege.
        return (
            renewals
            + [candidate for candidate in ordered if candidate.id not in renewal_ids][
                : PREPARATION_BATCH_LIMIT - len(renewals)
            ]
        )

    def _prepare_candidate(
        self,
        candidate: Candidate,
        portfolio: PortfolioSnapshot,
        workflow: ResearchWorkflow,
        prepared: list[dict[str, str]],
        blocked: list[dict[str, str]],
        *,
        held_review_entry_id: UUID | None = None,
    ) -> None:
        security = self.session.get(Security, candidate.security_id)
        if security is None:
            blocked.append(
                {
                    "candidate_id": str(candidate.id),
                    "category": PREPARATION_CATEGORY_TECHNICAL,
                    "reason": "security not found",
                }
            )
            return
        try:
            assumptions = lineage_aware_research_assumptions(
                self.session, candidate, security, object_store=self.object_store
            )
            research = workflow.create_research_snapshot(
                candidate.id, assumptions, held_review_entry_id=held_review_entry_id
            )
            risk = (
                workflow.create_risk_proposal(
                    candidate.id,
                    research_snapshot_id=research.id,
                    portfolio_snapshot_id=portfolio.id,
                )
                if held_review_entry_id is None
                else None
            )
        except ResearchReadinessError as error:
            self.session.rollback()
            blocked.append(
                {
                    "candidate_id": str(candidate.id),
                    "ticker": security.ticker,
                    "category": PREPARATION_CATEGORY_ELIGIBILITY,
                    "reason": str(error)[:300],
                }
            )
            return
        except (ArithmeticError, ValueError) as error:
            self.session.rollback()
            blocked.append(
                {
                    "candidate_id": str(candidate.id),
                    "ticker": security.ticker,
                    "category": PREPARATION_CATEGORY_TECHNICAL,
                    "reason": str(error)[:300],
                }
            )
            return
        prepared.append(
            {
                "candidate_id": str(candidate.id),
                "ticker": security.ticker,
                "research_snapshot_id": str(research.id),
                **(
                    {"entry_execution_id": str(held_review_entry_id)}
                    if held_review_entry_id is not None
                    else {}
                ),
                **({"risk_proposal_id": str(risk.id)} if risk is not None else {}),
            }
        )

    def review_prepared_positions(
        self,
        prepared: list[dict[str, str]],
        *,
        allowed_security_ids: set[UUID] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        reviewed: list[dict[str, Any]] = []
        blocked: list[dict[str, str]] = []
        writer = PaperPositionReviewService(self.session)
        for item in prepared:
            try:
                entry_id = UUID(item["entry_execution_id"])
                if allowed_security_ids is not None:
                    security_id = self.session.scalar(
                        select(ApprovedTradeIntentRecord.security_id)
                        .join(
                            PaperExecutionRecord,
                            PaperExecutionRecord.trade_intent_id == ApprovedTradeIntentRecord.id,
                        )
                        .where(PaperExecutionRecord.id == entry_id)
                    )
                    if security_id not in allowed_security_ids:
                        raise PaperExecutionError("issuer research is not currently eligible")
                result = writer.review_automatically(
                    entry_id, research_snapshot_id=UUID(item["research_snapshot_id"])
                )
            except PaperExecutionError as error:
                self.session.rollback()
                blocked.append({**item, "reason": str(error)[:300]})
                continue
            reviewed.append(
                {**item, "review": (result.get("case_check") or {}).get("latest_position_review")}
            )
        return reviewed, blocked

    def _has_pending_policy_entries(self, now: datetime) -> bool:
        return bool(self._pending_policy_authority_security_ids(now))

    def _pending_policy_authority_security_ids(self, now: datetime) -> set[Any]:
        """Return securities whose active policy intent already owns entry authority."""

        return set(
            self.session.scalars(
                select(ApprovedTradeIntentRecord.security_id)
                .join(
                    ResearchApproval,
                    ResearchApproval.id == ApprovedTradeIntentRecord.approval_id,
                )
                .where(
                    ResearchApproval.reviewer == POLICY_REVIEWER,
                    (
                        (
                            (ApprovedTradeIntentRecord.expires_at > now)
                            & ~select(TradeIntentInvalidation.id)
                            .where(
                                TradeIntentInvalidation.trade_intent_id
                                == ApprovedTradeIntentRecord.id
                            )
                            .exists()
                            & ~select(PaperExecutionRecord.id)
                            .where(
                                PaperExecutionRecord.trade_intent_id
                                == ApprovedTradeIntentRecord.id,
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
                .distinct()
            )
        )

    def _fresh_cached_paper_portfolio(self) -> PortfolioSnapshot | None:
        snapshot = self.session.scalar(
            select(PortfolioSnapshot)
            .where(PortfolioSnapshot.source_metadata["source"].as_string() == "alpaca_paper")
            .order_by(PortfolioSnapshot.as_of.desc())
        )
        if (
            snapshot is None
            or snapshot.source_metadata.get("authoritative") is not True
            or utc_now() - aware_datetime(snapshot.as_of) > timedelta(minutes=5)
        ):
            return None
        return snapshot

    def approve_ready_candidates(
        self,
        *,
        allowed_security_ids: set[UUID] | None = None,
    ) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        approved: list[dict[str, str]] = []
        blocked: list[dict[str, str]] = []
        now = utc_now()
        latest_portfolio = self._fresh_cached_paper_portfolio()
        held_security_ids = (
            set(
                self.session.scalars(
                    select(PortfolioPosition.security_id).where(
                        PortfolioPosition.portfolio_snapshot_id == latest_portfolio.id,
                        PortfolioPosition.quantity != 0,
                    )
                )
            )
            if latest_portfolio is not None
            else set()
        )
        unavailable_security_ids = held_security_ids | self._pending_policy_authority_security_ids(
            now
        )
        candidates = list(
            self.session.scalars(
                select(Candidate)
                .where(
                    Candidate.status == CandidateStatus.READY_FOR_REVIEW,
                    Candidate.security_id.not_in(unavailable_security_ids),
                    or_(Candidate.expires_at.is_(None), Candidate.expires_at > now),
                    *(
                        [Candidate.security_id.in_(allowed_security_ids)]
                        if allowed_security_ids is not None
                        else []
                    ),
                )
                .order_by(Candidate.created_at)
            )
        )
        candidates.sort(
            key=lambda candidate: (
                -execution_quality_score(candidate.final_score, candidate.score_components),
                aware_datetime(candidate.created_at),
            )
        )
        workflow = ResearchWorkflow(self.session, object_store=self.object_store)
        killed_paths = tripped_paths(self.session)
        selected_security_ids: set[Any] = set()
        for candidate in candidates:
            if candidate.security_id in selected_security_ids:
                continue
            security = self.session.get(Security, candidate.security_id)
            if security is None:
                continue
            path = candidate_path(candidate.detector_type)
            if path in killed_paths:
                # A same-security candidate on a healthy path may still be selected.
                blocked.append(
                    {
                        "candidate_id": str(candidate.id),
                        "ticker": security.ticker,
                        "reason": f"paper_profit_kill_rule_tripped:{path}",
                    }
                )
                continue
            selected_security_ids.add(candidate.security_id)
            risk = self.session.scalar(
                select(RiskProposal)
                .where(RiskProposal.candidate_id == candidate.id)
                .order_by(RiskProposal.as_of.desc())
            )
            if risk is None:
                blocked.append(
                    {"candidate_id": str(candidate.id), "reason": "risk proposal not found"}
                )
                continue
            waived = {
                failure: rationale
                for failure in risk.readiness_failures
                if (
                    rationale := policy_waiver_rationale(
                        failure,
                        risk.constraints.get("decision_sensitivity", {}),
                    )
                )
                is not None
            }
            try:
                approval, intent = workflow.decide(
                    candidate.id,
                    ResearchDecisionRequest(
                        decision=DecisionType.APPROVE,
                        rationale=(
                            "Version-locked evidence, valuation, liquidity, portfolio, and "
                            "risk inputs passed the autonomous paper policy."
                        ),
                        reviewer=POLICY_REVIEWER,
                        typed_ticker=security.ticker,
                        waived_gates=waived,
                    ),
                    policy=True,
                )
            except ResearchReadinessError as error:
                blocked.append(
                    {
                        "candidate_id": str(candidate.id),
                        "ticker": security.ticker,
                        "reason": str(error)[:300],
                    }
                )
                continue
            if intent:
                approved.append({"approval_id": str(approval.id), "intent_id": str(intent.id)})
        return approved, blocked
