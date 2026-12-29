from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.db.models import (
    Candidate,
    CandidatePublication,
    CapitalStructureSnapshot,
    PortfolioPosition,
    PortfolioSnapshot,
    Security,
)
from quant_research.domain.enums import CandidateStatus, DetectorType
from quant_research.services.audit_trail import AuditTrailService
from quant_research.services.market_calendar import (
    latest_completed_us_equity_session,
    market_data_is_current,
)
from quant_research.services.research_attention import (
    ATTENTION_POLICY_VERSION,
    attention_reason,
    publication_attention_state,
)
from quant_research.services.review import ReviewService

DAILY_QUEUE_EXCLUSION_LIMIT = 25


def select_bounded_daily_queue[QueueItem](
    candidates: Sequence[QueueItem],
    *,
    limit: int,
    final_score: Callable[[QueueItem], float],
    urgent: Callable[[QueueItem], bool],
    research_action: Callable[[QueueItem], str],
    identity: Callable[[QueueItem], object] | None = None,
) -> tuple[list[QueueItem], list[tuple[QueueItem, str]], Counter[str]]:
    """Apply the production evidence gate, ordering, and bounded queue capacity."""

    scored = sorted(
        candidates,
        key=lambda candidate: (final_score(candidate), urgent(candidate)),
        reverse=True,
    )
    audited: list[QueueItem] = []
    excluded: list[tuple[QueueItem, str]] = []
    action_counts: Counter[str] = Counter()
    seen: set[object] = set()
    for candidate in scored:
        action = research_action(candidate)
        action_counts[action] += 1
        if action == "advance_to_diligence":
            key = identity(candidate) if identity else len(audited)
            if key not in seen:
                audited.append(candidate)
                seen.add(key)
        else:
            excluded.append((candidate, action))
    return audited[:limit], excluded, action_counts


class DailyQueuePublisher:
    """Publish fresh research attention while preserving ongoing diligence."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def publish(
        self,
        limit: int = 5,
        *,
        workflow_run_id: str | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> list[Candidate]:
        transition_at = utc_now()
        eligible = list(
            self.session.scalars(
                select(Candidate)
                .where(
                    or_(Candidate.expires_at.is_(None), Candidate.expires_at > transition_at),
                    or_(Candidate.as_of.is_(None), Candidate.as_of <= transition_at),
                    Candidate.status.in_(
                        (
                            CandidateStatus.SCORED,
                            CandidateStatus.DAILY_QUEUE,
                            CandidateStatus.EVIDENCE_GATHERING,
                            CandidateStatus.VALUATION_READY,
                            CandidateStatus.READY_FOR_REVIEW,
                        )
                    ),
                )
                .order_by(Candidate.as_of.desc(), Candidate.created_at.desc())
            )
        )
        if not eligible:
            if diagnostics is not None:
                diagnostics.update(self._empty_diagnostics())
            return []

        queue_day = latest_completed_us_equity_session(transition_at)
        queue_cutoff = datetime(queue_day.year, queue_day.month, queue_day.day, tzinfo=UTC)
        review_service = ReviewService(self.session)
        current = eligible
        latest = self._latest_findings(
            current,
            review_service,
            transition_at=transition_at,
            queue_cutoff=queue_cutoff,
            workflow_run_id=workflow_run_id,
        )
        audit_service = AuditTrailService(self.session)
        latest_publications: dict[
            tuple[UUID | None, DetectorType | None], CandidatePublication
        ] = {}
        security_ids = {candidate.security_id for candidate in current}
        for publication, security_id, detector in self.session.execute(
            select(CandidatePublication, Candidate.security_id, Candidate.detector_type)
            .join(Candidate, Candidate.id == CandidatePublication.candidate_id)
            .where(Candidate.security_id.in_(security_ids))
            .order_by(CandidatePublication.published_at.desc(), CandidatePublication.version.desc())
        ):
            latest_publications.setdefault((security_id, detector), publication)
        portfolio_id = self.session.scalar(
            select(PortfolioSnapshot.id)
            .where(
                PortfolioSnapshot.source_metadata["authoritative"].as_boolean().is_(True),
                PortfolioSnapshot.as_of <= transition_at,
            )
            .order_by(PortfolioSnapshot.as_of.desc())
            .limit(1)
        )
        held_ids = (
            set(
                self.session.scalars(
                    select(PortfolioPosition.security_id).where(
                        PortfolioPosition.portfolio_snapshot_id == portfolio_id,
                        PortfolioPosition.quantity != 0,
                    )
                )
            )
            if portfolio_id
            else set()
        )
        capital_ranks = (
            select(
                CapitalStructureSnapshot.id,
                func.row_number()
                .over(
                    partition_by=CapitalStructureSnapshot.security_id,
                    order_by=CapitalStructureSnapshot.as_of.desc(),
                )
                .label("rank"),
            )
            .where(
                CapitalStructureSnapshot.security_id.in_(security_ids),
                CapitalStructureSnapshot.as_of <= transition_at,
            )
            .subquery()
        )
        capitals = {
            c.security_id: c
            for c in self.session.scalars(
                select(CapitalStructureSnapshot)
                .join(capital_ranks, capital_ranks.c.id == CapitalStructureSnapshot.id)
                .where(capital_ranks.c.rank == 1)
            )
        }
        payloads: dict[UUID, dict[str, Any]] = {}
        attention_candidates: list[Candidate] = []
        attention_reasons: dict[str, str] = {}
        suppressed: Counter[str] = Counter()
        for key, candidate in latest.items():
            payload = audit_service.build_payload(candidate)
            state = publication_attention_state(payload)
            security = self.session.get(Security, candidate.security_id)
            capital = capitals.get(candidate.security_id) if candidate.security_id else None
            if (
                security is not None
                and security.last_price is not None
                and market_data_is_current(security.market_data_as_of, transition_at)
                and security.market_data_as_of is not None
                and security.market_data_as_of.date() <= transition_at.date()
            ):
                state["price"] = str(security.last_price)
            else:
                state["price"] = None
            if capital is not None:
                state["share_basis"] = str(Decimal(capital.current_shares).normalize())

            previous = latest_publications.get(key)
            previous_attention = (previous.payload.get("attention") or {}) if previous else {}
            baseline = (
                (previous_attention.get("state") or publication_attention_state(previous.payload))
                if previous
                else None
            )
            if previous and baseline is not None and "methodology" not in baseline:
                # States stored before methodology tracking carry it only in the payload.
                baseline = baseline | {
                    "methodology": publication_attention_state(previous.payload)["methodology"]
                }
            held = candidate.security_id in held_ids
            reason = attention_reason(state, baseline, held=held)
            if (
                reason is None
                and previous_attention.get("policy") == ATTENTION_POLICY_VERSION
                and previous_attention.get("session_date") == queue_day.isoformat()
                and previous_attention.get("queue_selected") is True
                and previous_attention.get("held") == held
            ):
                reason = str(previous_attention["reason"])
            if reason is None:
                suppressed["held_without_update" if held else "unchanged_research"] += 1
                # First observation of an unqueued holding establishes an immutable
                # comparison baseline, without manufacturing a discovery/approval.
                if previous is None and held:
                    payload["attention"] = {
                        "policy": ATTENTION_POLICY_VERSION,
                        "state": state,
                        "session_date": queue_day.isoformat(),
                        "held": True,
                        "queue_selected": False,
                        "reason": "monitoring_baseline",
                    }
                    review_service.ensure_case(candidate)
                    audit_service.publish(candidate, payload=payload)
                continue
            payload["attention"] = {
                "policy": ATTENTION_POLICY_VERSION,
                "state": state,
                "session_date": queue_day.isoformat(),
                "held": held,
                "queue_selected": True,
                "reason": reason,
            }
            payloads[candidate.id] = payload
            attention_candidates.append(candidate)
            attention_reasons[str(candidate.id)] = reason
        daily_top, excluded, action_counts = select_bounded_daily_queue(
            attention_candidates,
            limit=limit,
            final_score=lambda candidate: candidate.final_score,
            urgent=lambda candidate: candidate.urgent,
            research_action=lambda candidate: str(
                payloads[candidate.id]["automated_evaluation"]["audit"]["research_action"]
            ),
            identity=lambda candidate: candidate.security_id,
        )
        audited_ids = {candidate.id for candidate in daily_top}
        excluded_ids = {candidate.id for candidate, _ in excluded}
        urgent_extras = [
            candidate
            for candidate in latest.values()
            if candidate.urgent
            and candidate.id not in audited_ids
            and candidate.id not in excluded_ids
        ]
        self._retire_unselected(
            current,
            latest,
            daily_top,
            review_service,
            transition_at=transition_at,
            queue_cutoff=queue_cutoff,
            workflow_run_id=workflow_run_id,
        )
        for candidate in daily_top:
            if candidate.status in (CandidateStatus.SCORED, CandidateStatus.DAILY_QUEUE):
                review_service.transition_candidate(
                    candidate,
                    CandidateStatus.DAILY_QUEUE,
                    reason="selected_for_daily_queue",
                    actor="research-pipeline",
                    workflow_name="publish_daily_queue",
                    workflow_run_id=workflow_run_id,
                    effective_at=transition_at,
                )
            review_service.ensure_case(candidate)
            payload = payloads[candidate.id]
            payload["candidate"]["status"] = candidate.status.value
            payload["automated_evaluation"]["automated_evaluation"]["status"] = (
                candidate.status.value
            )
            audit_service.publish(candidate, payload=payload)
        for candidate in urgent_extras:
            review_service.ensure_case(candidate)
        diagnostic_payload = (
            self._diagnostics(
                eligible_count=len(eligible),
                queue_day=queue_day.isoformat(),
                current_count=len(current),
                latest_count=len(latest),
                action_counts=action_counts,
                selected_count=len(daily_top),
                excluded=excluded,
            )
            if diagnostics is not None
            else None
        )
        self.session.commit()
        if diagnostics is not None and diagnostic_payload is not None:
            diagnostics.update(diagnostic_payload)
            diagnostics.update(
                attention_policy=ATTENTION_POLICY_VERSION,
                attention_suppressed_counts=dict(suppressed),
                attention_selected_reasons={
                    str(c.id): attention_reasons[str(c.id)] for c in daily_top
                },
            )
        return daily_top

    @staticmethod
    def _empty_diagnostics() -> dict[str, Any]:
        return {
            "eligible_candidate_count": 0,
            "queue_day": None,
            "current_candidate_count": 0,
            "latest_finding_count": 0,
            "audit_action_counts": {},
            "selected_candidate_count": 0,
            "audit_excluded_candidate_count": 0,
            "audit_excluded_candidates": [],
            "audit_excluded_candidates_truncated": False,
        }

    def _diagnostics(
        self,
        *,
        eligible_count: int,
        queue_day: str,
        current_count: int,
        latest_count: int,
        action_counts: Counter[str],
        selected_count: int,
        excluded: list[tuple[Candidate, str]],
    ) -> dict[str, Any]:
        bounded = excluded[:DAILY_QUEUE_EXCLUSION_LIMIT]
        security_ids = {
            candidate.security_id for candidate, _ in bounded if candidate.security_id is not None
        }
        tickers = (
            {
                security_id: ticker
                for security_id, ticker in self.session.execute(
                    select(Security.id, Security.ticker).where(Security.id.in_(security_ids))
                )
            }
            if security_ids
            else {}
        )
        return {
            "eligible_candidate_count": eligible_count,
            "queue_day": queue_day,
            "current_candidate_count": current_count,
            "latest_finding_count": latest_count,
            "audit_action_counts": dict(sorted(action_counts.items())),
            "selected_candidate_count": selected_count,
            "audit_excluded_candidate_count": len(excluded),
            "audit_excluded_candidates": [
                {
                    "candidate_id": str(candidate.id),
                    "ticker": tickers.get(candidate.security_id, "unknown"),
                    "action": action,
                }
                for candidate, action in bounded
            ],
            "audit_excluded_candidates_truncated": len(excluded) > len(bounded),
        }

    @staticmethod
    def _latest_findings(
        current: list[Candidate],
        review_service: ReviewService,
        *,
        transition_at: datetime,
        queue_cutoff: datetime,
        workflow_run_id: str | None,
    ) -> dict[tuple[UUID | None, DetectorType | None], Candidate]:
        latest: dict[tuple[UUID | None, DetectorType | None], Candidate] = {}
        for candidate in current:
            key = (candidate.security_id, candidate.detector_type)
            if key not in latest:
                latest[key] = candidate
            elif candidate.status == CandidateStatus.DAILY_QUEUE:
                review_service.transition_candidate(
                    candidate,
                    CandidateStatus.EXPIRED,
                    reason="superseded_detector_security_candidate",
                    actor="research-pipeline",
                    workflow_name="publish_daily_queue",
                    workflow_run_id=workflow_run_id,
                    effective_at=transition_at,
                    expiry_cutoff=queue_cutoff,
                )
        return latest

    @staticmethod
    def _retire_unselected(
        current: list[Candidate],
        latest: dict[tuple[UUID | None, DetectorType | None], Candidate],
        selected: list[Candidate],
        review_service: ReviewService,
        *,
        transition_at: datetime,
        queue_cutoff: datetime,
        workflow_run_id: str | None,
    ) -> None:
        selected_ids = {candidate.id for candidate in selected}
        latest_ids = {candidate.id for candidate in latest.values()}
        for candidate in current:
            if candidate.status != CandidateStatus.DAILY_QUEUE or candidate.id in selected_ids:
                continue
            next_status = (
                CandidateStatus.SCORED if candidate.id in latest_ids else CandidateStatus.EXPIRED
            )
            review_service.transition_candidate(
                candidate,
                next_status,
                reason=(
                    "daily_queue_slot_not_selected"
                    if next_status == CandidateStatus.SCORED
                    else "superseded_detector_security_candidate"
                ),
                actor="research-pipeline",
                workflow_name="publish_daily_queue",
                workflow_run_id=workflow_run_id,
                effective_at=transition_at,
                expiry_cutoff=(queue_cutoff if next_status == CandidateStatus.EXPIRED else None),
            )
