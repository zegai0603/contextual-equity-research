from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from quant_research.db.models import Candidate, DetectorRun, EvidenceItem, FeatureSnapshot, Security
from quant_research.domain.enums import CandidateStatus, DetectorType
from quant_research.domain.source_schemas import DetectorFinding
from quant_research.payload_hash import hash_payload
from quant_research.services.detector_scan_context import DISCOVERY_INPUT_FINGERPRINT_KEY

REVERSE_EXPECTATIONS_MINIMUM_SCORE = 55.0


def finding_qualifies_for_candidate(finding: DetectorFinding) -> bool:
    """Apply the production detector-specific candidate publication threshold."""

    return (
        finding.detector_type != DetectorType.REVERSE_EXPECTATIONS
        or finding.research_priority_score >= REVERSE_EXPECTATIONS_MINIMUM_SCORE
    )


def finding_candidate_projection(finding: DetectorFinding) -> tuple[float, str, dict[str, float]]:
    """Project a detector finding through the production candidate scoring contract."""

    score = finding.research_priority_score
    bucket = (
        "A - immediate research candidate"
        if score >= 75
        else "B - watchlist / needs trigger"
        if score >= 65
        else "C - screen flag only"
    )
    return score, bucket, {"research_priority": score}


class ResearchCandidateService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def record_finding(
        self,
        finding: DetectorFinding,
        detector_run: DetectorRun | None = None,
        *,
        commit: bool = True,
        input_fingerprint: str | None = None,
    ) -> Candidate:
        run = detector_run
        if run is None:
            run = DetectorRun(
                detector_type=finding.detector_type,
                detector_version=finding.calculation_version,
                as_of=finding.as_of,
                universe_as_of=finding.as_of,
                input_manifest={"finding_hash": hash_payload(finding.model_dump(mode="json"))},
                status="completed",
                maturity_status=finding.maturity_status,
            )
            self.session.add(run)
            self.session.flush()
        snapshot = FeatureSnapshot(
            market_event_id=finding.origin_event_id,
            detector_run_id=run.id,
            security_id=finding.security_id,
            as_of=finding.as_of,
            features={"research_priority_score": finding.research_priority_score},
            source_timestamps={"as_of": finding.as_of.isoformat()}
            | (
                {DISCOVERY_INPUT_FINGERPRINT_KEY: input_fingerprint}
                if input_fingerprint is not None
                else {}
            ),
            calculation_version=finding.calculation_version,
        )
        self.session.add(snapshot)
        self.session.flush()
        score, bucket, score_components = finding_candidate_projection(finding)
        security = self.session.get(Security, finding.security_id)
        assert security is not None
        candidate = Candidate(
            market_event_id=finding.origin_event_id,
            security_id=finding.security_id,
            detector_run_id=run.id,
            detector_type=finding.detector_type,
            origin_type=finding.origin_type,
            as_of=finding.as_of,
            feature_snapshot_id=snapshot.id,
            status=CandidateStatus.SCORED,
            gross_score=score,
            penalty_score=0,
            final_score=score,
            bucket=bucket,
            urgent=False,
            detector_status=finding.maturity_status.value,
            score_components=score_components,
            hard_gate_failures=[],
            why_surfaced=finding.variant_wedge,
            first_rejection=finding.downside_mechanism,
            missing_evidence=list(finding.missing_core_evidence)
            + list(finding.missing_confirmatory_evidence),
            research_priority=finding.model_dump(mode="json"),
            current_review_price=security.last_price,
            expires_at=finding.as_of + timedelta(days=7),
        )
        self.session.add(candidate)
        self.session.flush()
        for item in finding.evidence:
            self.session.add(
                EvidenceItem(
                    candidate_id=candidate.id,
                    role=item.role,
                    evidence_type=item.evidence_type,
                    statement=item.statement,
                    source_url=item.source_url,
                    evidence_text=item.evidence_text,
                    confidence=item.confidence,
                    provenance=item.provenance,
                )
            )
        if commit:
            self.session.commit()
            self.session.refresh(candidate)
        else:
            self.session.flush()
        return candidate
