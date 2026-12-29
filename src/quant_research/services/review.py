from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.clock import utc_datetime, utc_now
from quant_research.db.models import (
    Candidate,
    CandidateStatusTransition,
    Claim,
    Document,
    MarketEvent,
    ResearchCase,
    ResearchSnapshot,
    Source,
)
from quant_research.domain.enums import CandidateStatus, CaseStatus, ClaimKind, EvidenceTier
from quant_research.domain.falsifiers import executable_falsifiers

STALE_CANDIDATE_STATUSES = (
    CandidateStatus.EXTRACTED,
    CandidateStatus.SCORED,
    CandidateStatus.DAILY_QUEUE,
    CandidateStatus.EVIDENCE_GATHERING,
    CandidateStatus.VALUATION_READY,
    CandidateStatus.READY_FOR_REVIEW,
    CandidateStatus.DEFERRED,
)
STALE_CANDIDATE_REASON = "candidate_expired_after_cutoff"
CANDIDATE_EXPIRY_BATCH_LIMIT = 500


def candidate_status_batch_id(
    *, workflow_name: str, workflow_run_id: str | None, effective_at: datetime
) -> str:
    """Return a stable identity for retries of one status-transition invocation."""

    run_identity = workflow_run_id or utc_datetime(effective_at).isoformat()
    material = f"candidate-status-batch.v1\0{workflow_name}\0{run_identity}".encode()
    return sha256(material).hexdigest()


def _transition_key(
    *,
    batch_id: str,
    candidate_id: UUID,
    previous_status: CandidateStatus,
    new_status: CandidateStatus,
    reason: str,
    predecessor_transition_id: UUID | None,
) -> str:
    material = (
        f"candidate-expiry-transition.v1\0{batch_id}\0{candidate_id}\0"
        f"{previous_status.value}\0{new_status.value}\0{reason}\0"
        f"{predecessor_transition_id or 'initial'}"
    ).encode()
    return sha256(material).hexdigest()


@dataclass(frozen=True)
class CandidateStatusChange:
    candidate: Candidate
    new_status: CandidateStatus
    reason: str
    expiry_cutoff: datetime | None = None


class ReviewService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def ensure_case(self, candidate: Candidate) -> ResearchCase:
        existing = self.session.scalar(
            select(ResearchCase).where(ResearchCase.candidate_id == candidate.id)
        )
        if existing:
            return existing
        event = (
            self.session.get(MarketEvent, candidate.market_event_id)
            if candidate.market_event_id
            else None
        )
        claims = (
            list(
                self.session.scalars(
                    select(Claim)
                    .join(Document, Document.id == Claim.document_id)
                    .join(Source, Source.id == Document.source_id)
                    .where(
                        Claim.market_event_id == event.id,
                        Claim.kind == ClaimKind.FACT,
                        Source.evidence_tier == EvidenceTier.PRIMARY,
                    )
                )
            )
            if event
            else []
        )
        facts = [claim.evidence_text for claim in claims[:5]]
        priority = candidate.research_priority or {}
        event_subtype = event.subtype if event else str(candidate.detector_type or "screen")
        case = ResearchCase(
            candidate_id=candidate.id,
            status=CaseStatus.UNTESTED,
            variant_wedge=(
                priority.get("variant_wedge")
                or f"The market may be over- or under-capitalizing the {event_subtype}; "
                "prove the cash-flow and expectations gap before recommending action."
            ),
            facts=facts,
            inferences=[candidate.why_surfaced],
            thesis_pillars=[
                {
                    "pillar_id": "operating_impact",
                    "claim": "The event changes normalized operating cash flow materially.",
                    "status": "untested",
                    "threshold_origin": "draft_for_reviewer_confirmation",
                },
                {
                    "pillar_id": "expectations_gap",
                    "claim": "The market reaction exceeds or ignores the fundamental change.",
                    "status": "untested",
                    "threshold_origin": "draft_for_reviewer_confirmation",
                },
            ],
            valuation_tasks=[
                "Reconstruct common-owner cash flow and capital structure",
                "Run reverse valuation and base/bull/bear scenarios",
            ],
            evidence_gaps=candidate.missing_evidence,
            thresholds=[
                {
                    "metric": "security_thesis_readiness",
                    "confirm": "current price, valuation, downside, and source gaps resolved",
                    "break": "material accounting or source error",
                    "approval_status": "draft_for_reviewer_confirmation",
                }
            ],
            catalysts=[
                {
                    "event": "next reported financial update",
                    "status": "date_required",
                    "source": "issuer_calendar_required",
                }
            ],
            downside_checklist=[
                "Revenue and margin deterioration",
                "Interest, refinancing, dilution and mandatory cash claims",
                "Terminal value and zero-equity tail",
            ],
            red_team_questions=[
                candidate.first_rejection,
                "What evidence proves this is mispricing rather than a justified revaluation?",
                "Which missing input could reverse the recommendation?",
            ],
        )
        self.session.add(case)
        self.session.flush()
        return case

    def materialize_case(self, candidate: Candidate, research: ResearchSnapshot) -> ResearchCase:
        """Materialize the autonomous case from one immutable research lineage.

        ``untested`` records maturity only.  It is deliberately not a reviewer gate:
        approval is governed by the deterministic completeness check below.
        """

        payload = research.payload if isinstance(research.payload, dict) else {}
        evidence = payload.get("evidence", [])
        sourced_evidence = [
            item
            for item in evidence
            if isinstance(item, dict)
            and item.get("role") == "core"
            and item.get("status") == "active"
            and float(item.get("confidence") or 0) >= 0.70
            and (item.get("source_url") or item.get("document_id") or item.get("claim_id"))
        ]
        facts = [
            (
                f"{str(item.get('statement', '')).strip()} "
                "[source: "
                f"{item.get('source_url') or item.get('document_id') or item.get('claim_id')}; "
                f"evidence_id: {item.get('id')}]"
            )
            for item in sourced_evidence
            if str(item.get("statement", "")).strip()
        ]
        falsifier_items = [
            item.model_dump(mode="json")
            for item in executable_falsifiers(payload.get("falsifiers"))
        ]
        priorities = (
            ("variant_wedge", "variant perception"),
            ("market_implied_assumption", "market-implied expectation"),
            ("economic_mechanism", "economic mechanism"),
        )
        pillars = [
            {
                "pillar_id": key,
                "claim": payload.get(key),
                "status": "untested",
                "source_evidence_ids": [
                    str(item["id"])
                    for item in sourced_evidence
                    if item.get("id")
                    and key
                    in (
                        (item.get("provenance") or {}).get("supports_case_pillars", [])
                        if isinstance(item.get("provenance"), dict)
                        else []
                    )
                ],
                "source_basis": "research_snapshot",
                "label": label,
            }
            for key, label in priorities
            if payload.get(key)
        ]
        thresholds = [
            {
                "threshold_id": f"falsifier_{index + 1}",
                "falsifier": item,
                "breach_action": item["action"],
                "source_basis": "research_snapshot",
            }
            for index, item in enumerate(falsifier_items)
            if str(item).strip()
        ]
        assumptions = payload.get("assumptions", {})
        assumptions = assumptions if isinstance(assumptions, dict) else {}
        catalyst_window = payload.get("catalyst_or_evidence_window")
        catalysts = (
            [
                {
                    "event_or_evidence_window": str(catalyst_window),
                    "evidence_deadline_at": assumptions.get("evidence_deadline_at"),
                    "source_basis": "research_snapshot",
                }
            ]
            if catalyst_window
            else []
        )
        valuation = payload.get("valuation", {})
        valuation = valuation if isinstance(valuation, dict) else {}
        outputs = valuation.get("outputs", {})
        outputs = outputs if isinstance(outputs, dict) else {}
        materialized = {
            "variant_wedge": payload.get("variant_wedge") or candidate.why_surfaced,
            "facts": facts,
            "inferences": [
                value
                for value in (
                    payload.get("variant_wedge"),
                    payload.get("market_implied_assumption"),
                    payload.get("economic_mechanism"),
                )
                if value
            ],
            "thesis_pillars": pillars,
            "valuation_tasks": [
                f"valuation_run_id={research.valuation_run_id}",
                f"valuation_role={payload.get('valuation_role')}",
                f"base_value_per_share={outputs.get('base_value_per_share')}",
                f"downside_value_per_share={outputs.get('downside_value_per_share')}",
            ],
            "evidence_gaps": list(payload.get("decision_sensitivity", {}).get("missing_gaps", []))
            if isinstance(payload.get("decision_sensitivity"), dict)
            else [],
            "thresholds": thresholds,
            "catalysts": catalysts,
            "downside_checklist": [
                value
                for value in (
                    payload.get("downside_mechanism"),
                    outputs.get("downside_value_per_share"),
                )
                if value is not None and str(value).strip()
            ],
            "red_team_questions": [
                payload.get("downside_mechanism") or "No red-team downside mechanism was supplied."
            ],
        }
        case = self.session.scalar(
            select(ResearchCase).where(ResearchCase.candidate_id == candidate.id)
        )
        if case is None:
            case = ResearchCase(
                candidate_id=candidate.id,
                status=CaseStatus.UNTESTED,
                **materialized,
            )
            self.session.add(case)
        elif case.status == CaseStatus.UNTESTED:
            for field, value in materialized.items():
                setattr(case, field, value)
        self.session.flush()
        return case

    @staticmethod
    def case_completeness_failures(case: ResearchCase, research: ResearchSnapshot) -> list[str]:
        """Return deterministic approval blockers without treating maturity as readiness."""

        payload = research.payload if isinstance(research.payload, dict) else {}
        failures: list[str] = []
        if not case.variant_wedge or not case.facts:
            failures.append("missing_source_backed_case_facts")
        if any("[source:" not in fact for fact in case.facts):
            failures.append("case_fact_missing_source_lineage")
        reliable_evidence = {
            str(item.get("id")): item
            for item in payload.get("evidence", [])
            if isinstance(item, dict)
            and item.get("id")
            and item.get("role") == "core"
            and item.get("status") == "active"
            and float(item.get("confidence") or 0) >= 0.70
            and (item.get("source_url") or item.get("document_id") or item.get("claim_id"))
        }

        def pillar_is_supported(pillar: object) -> bool:
            if not isinstance(pillar, dict) or not pillar.get("claim"):
                return False
            pillar_id = str(pillar.get("pillar_id") or "")
            evidence_ids = pillar.get("source_evidence_ids", [])
            if not pillar_id or not isinstance(evidence_ids, list) or not evidence_ids:
                return False
            return all(
                evidence_id in reliable_evidence
                and pillar_id
                in (
                    (reliable_evidence[evidence_id].get("provenance") or {}).get(
                        "supports_case_pillars", []
                    )
                    if isinstance(reliable_evidence[evidence_id].get("provenance"), dict)
                    else []
                )
                for evidence_id in map(str, evidence_ids)
            )

        if len(case.thesis_pillars) < 3 or any(
            not pillar_is_supported(pillar) for pillar in case.thesis_pillars
        ):
            failures.append("missing_source_backed_case_pillars")
        falsifiers = executable_falsifiers(payload.get("falsifiers"))
        if (
            len(falsifiers) < 2
            or len(case.thresholds) < len(falsifiers)
            or any(
                not isinstance(threshold, dict)
                or not threshold.get("falsifier")
                or not threshold.get("breach_action")
                for threshold in case.thresholds
            )
        ):
            failures.append("missing_case_falsifier_thresholds")
        if not case.catalysts or not payload.get("catalyst_or_evidence_window"):
            failures.append("missing_case_catalyst_or_evidence_window")
        if not any(
            isinstance(item, dict) and item.get("evidence_deadline_at") for item in case.catalysts
        ):
            failures.append("missing_case_evidence_deadline")
        valuation = payload.get("valuation")
        outputs = valuation.get("outputs", {}) if isinstance(valuation, dict) else {}
        if (
            payload.get("valuation_role") != "underwritten_target"
            or research.valuation_run_id is None
            or not isinstance(outputs, dict)
            or outputs.get("base_value_per_share") is None
            or outputs.get("downside_value_per_share") is None
        ):
            failures.append("missing_case_underwritten_valuation_lineage")
        if not payload.get("downside_mechanism") or not case.downside_checklist:
            failures.append("missing_case_downside_mechanism")
        fields = (
            case.variant_wedge,
            *case.facts,
            *case.inferences,
            *(str(item) for item in case.thesis_pillars),
            *(str(item) for item in case.thresholds),
            *(str(item) for item in case.catalysts),
        )
        placeholder_markers = ("draft", "reviewer_confirmation", "date_required", "_required")
        if any(marker in value.lower() for value in fields for marker in placeholder_markers):
            failures.append("case_contains_draft_placeholder")
        return sorted(set(failures))

    def transition_candidate(
        self,
        candidate: Candidate,
        new_status: CandidateStatus,
        *,
        reason: str,
        actor: str,
        workflow_name: str,
        workflow_run_id: str | None = None,
        effective_at: datetime | None = None,
        expiry_cutoff: datetime | None = None,
        batch_id: str | None = None,
    ) -> CandidateStatusTransition | None:
        """Flush one audited status change without committing the caller's transaction."""

        return self.transition_candidates(
            [
                CandidateStatusChange(
                    candidate=candidate,
                    new_status=new_status,
                    reason=reason,
                    expiry_cutoff=expiry_cutoff,
                )
            ],
            actor=actor,
            workflow_name=workflow_name,
            workflow_run_id=workflow_run_id,
            effective_at=effective_at,
            batch_id=batch_id,
        )[0]

    def transition_candidates(
        self,
        changes: list[CandidateStatusChange],
        *,
        actor: str,
        workflow_name: str,
        workflow_run_id: str | None = None,
        effective_at: datetime | None = None,
        batch_id: str | None = None,
    ) -> list[CandidateStatusTransition | None]:
        """Flush ordered, row-locked status changes with two bounded reads."""

        if not changes:
            return []
        candidate_ids = list(dict.fromkeys(change.candidate.id for change in changes))
        if len(candidate_ids) != len(changes):
            raise ValueError("a transition batch may change each candidate at most once")
        locked_statuses = {
            candidate_id: CandidateStatus(status)
            for candidate_id, status in self.session.execute(
                select(Candidate.id, Candidate.status)
                .where(Candidate.id.in_(candidate_ids))
                .order_by(Candidate.id)
                .with_for_update()
            )
        }
        for candidate_id in candidate_ids:
            if candidate_id not in locked_statuses:
                raise LookupError(str(candidate_id))
        changing_candidate_ids = {
            change.candidate.id
            for change in changes
            if locked_statuses[change.candidate.id] != change.new_status
        }
        if not changing_candidate_ids:
            return [None for _ in changes]

        ranked_predecessors = (
            select(
                CandidateStatusTransition.id.label("transition_id"),
                CandidateStatusTransition.candidate_id,
                func.row_number()
                .over(
                    partition_by=CandidateStatusTransition.candidate_id,
                    order_by=(
                        CandidateStatusTransition.created_at.desc(),
                        CandidateStatusTransition.id.desc(),
                    ),
                )
                .label("position"),
            )
            .where(CandidateStatusTransition.candidate_id.in_(changing_candidate_ids))
            .subquery()
        )
        predecessors = {
            candidate_id: transition_id
            for candidate_id, transition_id in self.session.execute(
                select(
                    ranked_predecessors.c.candidate_id,
                    ranked_predecessors.c.transition_id,
                ).where(ranked_predecessors.c.position == 1)
            )
        }
        effective = utc_datetime(effective_at or utc_now())
        resolved_batch_id = batch_id or candidate_status_batch_id(
            workflow_name=workflow_name,
            workflow_run_id=workflow_run_id,
            effective_at=effective,
        )
        results: list[CandidateStatusTransition | None] = []
        pending: list[CandidateStatusTransition] = []
        for change in changes:
            candidate_id = change.candidate.id
            previous_status = locked_statuses[candidate_id]
            if previous_status == change.new_status:
                results.append(None)
                continue
            normalized_expiry_cutoff = (
                utc_datetime(change.expiry_cutoff) if change.expiry_cutoff else None
            )
            if change.new_status == CandidateStatus.EXPIRED and normalized_expiry_cutoff is None:
                raise ValueError("an EXPIRED transition requires an explicit expiry cutoff")
            predecessor_transition_id = predecessors.get(candidate_id)
            transition = CandidateStatusTransition(
                candidate_id=candidate_id,
                previous_status=previous_status,
                new_status=change.new_status,
                reason=change.reason,
                actor=actor,
                workflow_name=workflow_name,
                workflow_run_id=workflow_run_id,
                batch_id=resolved_batch_id,
                predecessor_transition_id=predecessor_transition_id,
                transition_key=_transition_key(
                    batch_id=resolved_batch_id,
                    candidate_id=candidate_id,
                    previous_status=previous_status,
                    new_status=change.new_status,
                    reason=change.reason,
                    predecessor_transition_id=predecessor_transition_id,
                ),
                expiry_cutoff=normalized_expiry_cutoff,
                effective_at=effective,
            )
            self.session.add(transition)
            change.candidate.status = change.new_status
            locked_statuses[candidate_id] = change.new_status
            predecessors[candidate_id] = transition.id
            pending.append(transition)
            results.append(transition)
        if pending:
            self.session.flush([*(change.candidate for change in changes), *pending])
        return results

    def expire_stale(
        self,
        now: datetime | None = None,
        *,
        actor: str = "review-service",
        workflow_name: str = "candidate_expiry",
        workflow_run_id: str | None = None,
        limit: int = CANDIDATE_EXPIRY_BATCH_LIMIT,
    ) -> int:
        if limit < 1:
            raise ValueError("candidate expiry limit must be positive")
        expiry_cutoff = utc_datetime(now or utc_now())
        batch_id = candidate_status_batch_id(
            workflow_name=workflow_name,
            workflow_run_id=workflow_run_id,
            effective_at=expiry_cutoff,
        )
        try:
            candidates = list(
                self.session.scalars(
                    select(Candidate)
                    .where(
                        Candidate.expires_at < expiry_cutoff,
                        Candidate.status.in_(STALE_CANDIDATE_STATUSES),
                    )
                    .order_by(Candidate.expires_at, Candidate.id)
                    .limit(limit)
                    .with_for_update()
                )
            )
            for candidate in candidates:
                self.transition_candidate(
                    candidate,
                    CandidateStatus.EXPIRED,
                    reason=STALE_CANDIDATE_REASON,
                    actor=actor,
                    workflow_name=workflow_name,
                    workflow_run_id=workflow_run_id,
                    batch_id=batch_id,
                    expiry_cutoff=expiry_cutoff,
                    effective_at=expiry_cutoff,
                )
            self.session.commit()
        except BaseException:
            self.session.rollback()
            raise
        return len(candidates)
