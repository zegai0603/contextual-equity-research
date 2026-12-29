from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    Candidate,
    FeatureSnapshot,
    Security,
    SecurityEligibilitySnapshot,
)
from quant_research.domain.enums import CandidateStatus, DetectorMaturity, DetectorType
from quant_research.payload_hash import hash_payload
from quant_research.services.autonomous_policy_contract import PREPARATION_STATUSES
from quant_research.services.evaluation_gates import detector_maturity
from quant_research.services.review import ReviewService
from quant_research.services.universe import (
    EligibilityAssessment,
    EligibilityStatus,
    assess_security_eligibility,
    eligibility_snapshots_at,
)

DISCOVERY_INPUT_FINGERPRINT_KEY = "discovery_input_fingerprint"
DISCOVERY_RESCAN_DELTA_LIMIT = 25
COMPLETE_NEGATIVE_SCREEN = "reverse-negative-screen.v1"


@dataclass(frozen=True)
class DetectorScanContext:
    maturity: DetectorMaturity
    eligibility_by_security: dict[object, SecurityEligibilitySnapshot]
    prior_candidates_by_security: dict[UUID, Candidate]
    prior_fingerprints_by_security: dict[UUID, str | None]


def discovery_input_fingerprint(payload: object) -> str:
    """Hash an explicit immutable discovery-input lineage payload."""

    return hash_payload(payload)


def negative_screen_fingerprints(
    session: Session, security_ids: Sequence[UUID], as_of: datetime, calculation_version: str
) -> dict[UUID, str]:
    cutoff = aware_datetime(as_of).astimezone(UTC)
    fingerprints: dict[UUID, str] = {}
    for security_id, timestamps in session.execute(
        select(FeatureSnapshot.security_id, FeatureSnapshot.source_timestamps)
        .where(
            FeatureSnapshot.security_id.in_(security_ids),
            FeatureSnapshot.calculation_version == calculation_version,
            FeatureSnapshot.features["screen_cache"].as_string() == COMPLETE_NEGATIVE_SCREEN,
            FeatureSnapshot.as_of >= cutoff.replace(hour=0, minute=0, second=0, microsecond=0),
            FeatureSnapshot.as_of <= cutoff,
            FeatureSnapshot.created_at >= FeatureSnapshot.as_of,
            FeatureSnapshot.created_at <= cutoff,
            ~select(Candidate.id)
            .where(Candidate.feature_snapshot_id == FeatureSnapshot.id)
            .exists(),
        )
        .order_by(FeatureSnapshot.as_of.desc(), FeatureSnapshot.created_at.desc())
    ):
        if isinstance(timestamps, dict) and isinstance(
            timestamps.get("negative_input_fingerprint"), str
        ):
            fingerprints.setdefault(security_id, timestamps["negative_input_fingerprint"])
    return fingerprints


def eligibility_input_lineage(
    snapshot: SecurityEligibilitySnapshot | None,
) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    return {
        "id": str(snapshot.id),
        "security_id": str(snapshot.security_id),
        "captured_at": aware_datetime(snapshot.captured_at).isoformat(),
        "exchange": snapshot.exchange,
        "sector": snapshot.sector,
        "security_type": snapshot.security_type,
        "adr_ratio": str(snapshot.adr_ratio) if snapshot.adr_ratio is not None else None,
        "adr_ratio_as_of": (
            aware_datetime(snapshot.adr_ratio_as_of).isoformat()
            if snapshot.adr_ratio_as_of is not None
            else None
        ),
        "adr_ratio_source": snapshot.adr_ratio_source,
        "market_cap": str(snapshot.market_cap) if snapshot.market_cap is not None else None,
        "market_cap_as_of": (
            aware_datetime(snapshot.market_cap_as_of).isoformat()
            if snapshot.market_cap_as_of is not None
            else None
        ),
        "market_cap_source": snapshot.market_cap_source,
        "average_daily_dollar_volume": (
            str(snapshot.avg_daily_dollar_volume)
            if snapshot.avg_daily_dollar_volume is not None
            else None
        ),
        "liquidity_as_of": (
            aware_datetime(snapshot.liquidity_as_of).isoformat()
            if snapshot.liquidity_as_of is not None
            else None
        ),
        "liquidity_feed": snapshot.liquidity_feed,
        "liquidity_observation_count": snapshot.liquidity_observation_count,
        "eligibility_price": (
            str(snapshot.eligibility_price) if snapshot.eligibility_price is not None else None
        ),
        "eligibility_price_as_of": (
            aware_datetime(snapshot.eligibility_price_as_of).isoformat()
            if snapshot.eligibility_price_as_of is not None
            else None
        ),
    }


def candidate_replacement_delta(prior: Candidate, replacement: Candidate) -> dict[str, Any]:
    """Return a bounded-manifest-ready comparison without mutating either candidate."""

    return {
        "security_id": str(replacement.security_id),
        "prior_candidate_id": str(prior.id),
        "replacement_candidate_id": str(replacement.id),
        "prior_status": prior.status.value,
        "prior_score": prior.final_score,
        "replacement_score": replacement.final_score,
        "score_delta": round(replacement.final_score - prior.final_score, 8),
    }


def assess_security_eligibility_at(
    security: Security,
    snapshot: SecurityEligibilitySnapshot | None,
    as_of: datetime,
) -> EligibilityAssessment:
    """Classify immutable eligibility without confusing missing data with invalidity."""

    cutoff = aware_datetime(as_of)
    if security.active_from > cutoff.date() or (
        security.active_to is not None and security.active_to < cutoff.date()
    ):
        return EligibilityAssessment(
            EligibilityStatus.POLICY_INELIGIBLE, ("security_inactive_at_cutoff",), ()
        )
    if snapshot is None:
        return EligibilityAssessment(
            EligibilityStatus.DATA_UNAVAILABLE, (), ("missing_eligibility_snapshot",)
        )
    observed_at = (
        snapshot.market_cap_as_of,
        snapshot.liquidity_as_of,
        snapshot.eligibility_price_as_of,
    )
    if any(
        value is not None and aware_datetime(value) > cutoff
        for value in (*observed_at, snapshot.adr_ratio_as_of, snapshot.captured_at)
    ):
        return EligibilityAssessment(
            EligibilityStatus.DATA_UNAVAILABLE, (), ("future_eligibility_provenance",)
        )
    return assess_security_eligibility(snapshot, now=cutoff)


def load_detector_scan_context(
    session: Session,
    detector: DetectorType,
    security_ids: Sequence[object],
    as_of: datetime,
    calculation_version: str,
) -> DetectorScanContext:
    resolved_security_ids: list[object] = list(
        dict.fromkeys(security_id for security_id in security_ids if isinstance(security_id, UUID))
    )
    prior_candidates: dict[UUID, Candidate] = {}
    prior_fingerprints: dict[UUID, str | None] = {}
    if resolved_security_ids:
        rows = session.execute(
            select(Candidate, FeatureSnapshot.source_timestamps)
            .join(FeatureSnapshot, FeatureSnapshot.id == Candidate.feature_snapshot_id)
            .where(
                Candidate.detector_type == detector,
                Candidate.as_of <= as_of,
                or_(
                    Candidate.as_of >= as_of.replace(hour=0, minute=0, second=0, microsecond=0),
                    and_(
                        Candidate.status.in_(PREPARATION_STATUSES | {CandidateStatus.SCORED}),
                        Candidate.expires_at > as_of,
                    ),
                ),
                FeatureSnapshot.calculation_version == calculation_version,
                Candidate.security_id.in_(resolved_security_ids),
            )
            .order_by(Candidate.security_id, Candidate.as_of.desc(), Candidate.created_at.desc())
        )
        for candidate, source_timestamps in rows:
            security_id = candidate.security_id
            if security_id is None or security_id in prior_candidates:
                continue
            prior_candidates[security_id] = candidate
            fingerprint = (
                source_timestamps.get(DISCOVERY_INPUT_FINGERPRINT_KEY)
                if isinstance(source_timestamps, dict)
                else None
            )
            prior_fingerprints[security_id] = (
                str(fingerprint) if isinstance(fingerprint, str) else None
            )
    return DetectorScanContext(
        maturity=detector_maturity(session, detector),
        eligibility_by_security=eligibility_snapshots_at(
            session,
            resolved_security_ids,
            as_of=as_of,
        ),
        prior_candidates_by_security=prior_candidates,
        prior_fingerprints_by_security=prior_fingerprints,
    )


def expire_superseded_screen_candidates(
    session: Session,
    detector: DetectorType,
    as_of: datetime,
    calculation_version: str,
    workflow_run_id: str | None = None,
    *,
    all_active_history: bool = False,
    security_ids: Sequence[UUID] | None = None,
) -> None:
    statement = (
        select(Candidate)
        .join(FeatureSnapshot, FeatureSnapshot.id == Candidate.feature_snapshot_id)
        .where(
            Candidate.detector_type == detector,
            FeatureSnapshot.calculation_version != calculation_version,
            Candidate.status.in_((CandidateStatus.SCORED, CandidateStatus.DAILY_QUEUE)),
        )
    )
    if not all_active_history:
        statement = statement.where(
            Candidate.as_of >= as_of.replace(hour=0, minute=0, second=0, microsecond=0)
        )
    if security_ids is not None:
        statement = statement.where(Candidate.security_id.in_(security_ids))
    candidates = session.scalars(statement)
    review_service = ReviewService(session)
    for candidate in candidates:
        review_service.transition_candidate(
            candidate,
            CandidateStatus.EXPIRED,
            reason="detector_calculation_version_superseded",
            actor="detector-scan",
            workflow_name="after_close_universe_scans",
            workflow_run_id=workflow_run_id,
            effective_at=as_of,
            expiry_cutoff=as_of,
        )
    session.flush()
