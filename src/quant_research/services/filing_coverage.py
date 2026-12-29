"""Acquisition freshness without creating another financial decision input."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, object_session

from quant_research.clock import aware_datetime
from quant_research.db.models import FilingCoverageObservation, FundamentalSnapshot
from quant_research.payload_hash import hash_payload
from quant_research.services.market_calendar import (
    latest_completed_us_equity_session,
    previous_us_equity_session,
    us_equity_session_close,
)
from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

CONTRACT = "sec-filing-coverage-observation.v1"

# Approval, entry and preparation for approval: coverage no older than two hours. An equivalent
# hourly renewal of an admitted or held issuer restores it (docs/architecture.md).
APPROVAL_COVERAGE_MAX_AGE = timedelta(hours=2)
APPROVAL_MAX_AGE_BOUND = "approval-max-age.v1"
# Discovery and pre-admission screening: coverage cut off at or after the close of the session
# before the latest completed one (the previous daily refresh cycle), with the hourly SEC feed
# proven read from the cutoff to within SEC_FEED_MAX_LAG of the screen and no newer primary
# filing retained for the issuer. Anything the approval bound accepts is also accepted.
SESSION_SEC_FEED_BOUND = "session-close-sec-feed.v1"
# The hourly poll's interval, jitter tolerance and 15-minute publication lag fit inside it.
SEC_FEED_MAX_LAG = timedelta(hours=2)
SEC_FEED_WORKFLOW = "hourly_primary_ingestion"
SEC_FEED_DOCUMENT_FAILURES = "hourly_source_ingestion:sec_edgar:document"
_SEC_FEED_LOOKBACK = timedelta(days=1)
_SEC_ARCHIVE_CIK = re.compile(r"https://www\.sec\.gov/Archives/edgar/data/(\d{1,10})/")


class CoverageFreshness(StrEnum):
    """Which freshness rule a filing-coverage reader applies."""

    APPROVAL = "approval"
    DISCOVERY = "discovery"


class StaleFilingCoverageError(ValueError):
    """Authentic coverage is older than the approval bound; an equivalent renewal restores it."""


def approval_coverage_is_fresh(cutoff: datetime | None, as_of: datetime) -> bool:
    if cutoff is None or cutoff.tzinfo is None:
        return False
    return timedelta(0) <= aware_datetime(as_of) - cutoff <= APPROVAL_COVERAGE_MAX_AGE


def discovery_coverage_floor(as_of: datetime) -> datetime:
    """The regular close before the latest completed session: the previous refresh cycle."""
    day = previous_us_equity_session(latest_completed_us_equity_session(aware_datetime(as_of)))
    close = us_equity_session_close(day)
    assert close is not None
    return close


@dataclass(frozen=True)
class SecFeedEvidence:
    """Point-in-time hourly SEC feed proof: nothing first seen or finished after ``as_of``."""

    as_of: datetime
    published_from: datetime
    covered: tuple[tuple[datetime, datetime], ...]
    filings: dict[str, tuple[tuple[str, datetime], ...]]
    # Unresolved feed-document failures by issuer CIK; ``None`` when no CIK is attributable.
    failures: dict[str | None, tuple[datetime, ...]]

    def through(self, cutoff: datetime) -> datetime | None:
        """End of a contiguous successful read that spans ``cutoff`` and is current."""
        return next(
            (
                end
                for start, end in self.covered
                if start <= cutoff and end >= self.as_of - SEC_FEED_MAX_LAG
            ),
            None,
        )


def load_sec_feed_evidence(session: Session, as_of: datetime) -> SecFeedEvidence:
    from quant_research.db.models import DeadLetter, WorkflowRun
    from quant_research.services.research_recovery import retained_primary_filing_identities

    as_of = aware_datetime(as_of)
    published_from = discovery_coverage_floor(as_of)
    intervals: list[tuple[datetime, datetime]] = []
    for metrics, finished_at in session.execute(
        select(WorkflowRun.metrics, WorkflowRun.finished_at).where(
            WorkflowRun.workflow_name == SEC_FEED_WORKFLOW,
            WorkflowRun.status == "succeeded",
            WorkflowRun.finished_at.is_not(None),
            WorkflowRun.finished_at <= as_of,
            WorkflowRun.started_at >= published_from - _SEC_FEED_LOOKBACK,
        )
    ):
        source_metrics = metrics.get("source_metrics") if isinstance(metrics, dict) else None
        for metric in source_metrics if isinstance(source_metrics, list) else []:
            # A degraded poll stopped at a complete published-at boundary with backlog left;
            # its cursor still advances, so its read interval links the chain. Failed polls do not.
            if (
                not isinstance(metric, dict)
                or metric.get("source") != "sec_edgar"
                or metric.get("status") not in {"succeeded", "degraded"}
            ):
                continue
            try:
                start = datetime.fromisoformat(str(metric["cursor_before"]))
                end = datetime.fromisoformat(str(metric["cursor_after"]))
            except (KeyError, ValueError):
                continue
            if start.tzinfo and end.tzinfo and start <= end <= aware_datetime(finished_at):
                intervals.append((start, end))
    covered: list[tuple[datetime, datetime]] = []
    for start, end in sorted(intervals):
        if covered and start <= covered[-1][1]:
            covered[-1] = (covered[-1][0], max(covered[-1][1], end))
        else:
            covered.append((start, end))
    filings: dict[str, list[tuple[str, datetime]]] = {}
    for cik, accession, published in retained_primary_filing_identities(
        session, published_from=published_from, observed_at=as_of
    ):
        filings.setdefault(cik, []).append((accession, published))
    failures: dict[str | None, list[datetime]] = {}
    for (payload,) in session.execute(
        select(DeadLetter.payload).where(
            DeadLetter.job_name == SEC_FEED_DOCUMENT_FAILURES,
            DeadLetter.created_at <= as_of,
            or_(DeadLetter.resolved_at.is_(None), DeadLetter.resolved_at > as_of),
        )
    ):
        payload = payload if isinstance(payload, dict) else {}
        try:
            published = aware_datetime(datetime.fromisoformat(str(payload["published_at"])))
        except (KeyError, ValueError):
            published = as_of  # An unreadable clock may be after any cutoff.
        if published < published_from:
            continue
        match = _SEC_ARCHIVE_CIK.match(str(payload.get("canonical_url", "")))
        failures.setdefault(match[1].zfill(10) if match else None, []).append(published)
    return SecFeedEvidence(
        as_of=as_of,
        published_from=published_from,
        covered=tuple(covered),
        filings={cik: tuple(rows) for cik, rows in filings.items()},
        failures={cik: tuple(rows) for cik, rows in failures.items()},
    )


@contextmanager
def sec_feed_evidence_scope(session: Session, as_of: datetime) -> Iterator[None]:
    """One feed proof for a whole discovery scan at one clock, dropped when the scan ends."""
    session.info["sec_feed_evidence"] = load_sec_feed_evidence(session, as_of)
    try:
        yield
    finally:
        session.info.pop("sec_feed_evidence", None)


def _sec_feed_evidence(session: Session, as_of: datetime) -> SecFeedEvidence:
    cached = session.info.get("sec_feed_evidence")
    if isinstance(cached, SecFeedEvidence) and cached.as_of == aware_datetime(as_of):
        return cached
    return load_sec_feed_evidence(session, as_of)


def coverage_freshness(
    fundamentals: Any,
    cutoff: datetime | None,
    as_of: datetime,
    *,
    rule: CoverageFreshness,
) -> dict[str, Any]:
    """The single freshness rule for filing coverage, as an auditable record."""
    as_of = aware_datetime(as_of)
    record: dict[str, Any] = {
        "rule": rule.value,
        "applied_bound": APPROVAL_MAX_AGE_BOUND,
        "fresh": approval_coverage_is_fresh(cutoff, as_of),
        "max_age_seconds": int(APPROVAL_COVERAGE_MAX_AGE.total_seconds()),
    }
    if record["fresh"]:
        return record
    if cutoff is None or cutoff.tzinfo is None or cutoff > as_of:
        return record | {"blocker": "coverage_cutoff_unavailable"}
    if rule is CoverageFreshness.APPROVAL:
        return record | {"blocker": "coverage_older_than_approval_bound"}
    floor = discovery_coverage_floor(as_of)
    record |= {"applied_bound": SESSION_SEC_FEED_BOUND, "session_floor": floor.isoformat()}
    session = (
        object_session(fundamentals) if isinstance(fundamentals, FundamentalSnapshot) else None
    )
    manifest = fundamentals.metrics.get("sec_filing_evidence_manifest")
    through = None
    blocker = None
    if cutoff < floor:
        blocker = "coverage_cutoff_before_session_floor"
    elif session is None or not isinstance(manifest, dict):
        blocker = "sec_feed_freshness_unproven"
    else:
        evidence = _sec_feed_evidence(session, as_of)
        issuer_cik = str(manifest.get("issuer_cik") or "")
        listed = manifest.get("listed_accessions")
        try:
            window_start = aware_datetime(datetime.fromisoformat(str(manifest["window_start"])))
        except (KeyError, ValueError):
            window_start = None
        through = evidence.through(cutoff)
        if through is None:
            blocker = "sec_feed_freshness_unproven"
        elif window_start is None or not isinstance(listed, list):
            blocker = "coverage_manifest_unreadable"
        elif any(
            published > cutoff
            for key in (issuer_cik, None)
            for published in evidence.failures.get(key, ())
        ):
            blocker = "sec_feed_document_failure_unresolved"
        elif any(
            accession not in listed and published >= window_start
            for accession, published in evidence.filings.get(issuer_cik, ())
        ):
            blocker = "newer_primary_filing_retained"
    return record | {
        "fresh": blocker is None,
        "sec_feed_through": through.isoformat() if through is not None else None,
        **({"blocker": blocker} if blocker else {}),
    }


def discovery_coverage_is_fresh(fundamentals: Any, as_of: datetime) -> bool:
    """Discovery fingerprints and negative-screen reuse share the screen's rule."""
    try:
        cutoff = coverage_cutoff(fundamentals, as_of)
    except ValueError:
        return False
    return bool(
        coverage_freshness(fundamentals, cutoff, as_of, rule=CoverageFreshness.DISCOVERY)["fresh"]
    )


def _fingerprint(fundamentals: FundamentalSnapshot) -> str:
    return hash_payload(
        {
            "security_id": str(fundamentals.security_id),
            "calculation_version": fundamentals.calculation_version,
            "metrics": fundamentals.metrics,
            "source_document_ids": fundamentals.source_document_ids,
        }
    )


def _proof(
    fundamentals: FundamentalSnapshot, cutoff: datetime, observed_at: datetime
) -> dict[str, Any]:
    manifest = fundamentals.metrics["sec_filing_evidence_manifest"]
    renewed = manifest | {"cutoff": cutoff.isoformat()}
    return {
        "contract": CONTRACT,
        "fundamental_snapshot_id": str(fundamentals.id),
        "security_id": str(fundamentals.security_id),
        "issuer_cik": manifest["issuer_cik"],
        "fundamental_fingerprint": _fingerprint(fundamentals),
        "base_manifest_hash": manifest["manifest_hash"],
        "manifest_hash": issuer_filing_manifest_hash(renewed),
        "cutoff": cutoff.isoformat(),
        "observed_at": observed_at.isoformat(),
    }


def persist_filing_coverage(
    session: Session,
    fundamentals: FundamentalSnapshot,
    manifest: dict[str, Any],
    observed_at: datetime,
) -> bool:
    """Retain only an exact inventory reacquisition; all other differences stay revisions."""
    original = fundamentals.metrics.get("sec_filing_evidence_manifest")
    if not isinstance(original, dict):
        return False
    try:
        cutoff = datetime.fromisoformat(manifest["cutoff"])
        previous = datetime.fromisoformat(original["cutoff"])
        if (
            original.get("schema_version") != "sec-issuer-filing-manifest.v2"
            or original.get("issuer_security_id") != str(fundamentals.security_id)
            or original.get("complete") is not True
            or not cutoff.tzinfo
            or not previous.tzinfo
            or not observed_at.tzinfo
            or aware_datetime(fundamentals.as_of) > observed_at
            or not previous <= cutoff <= observed_at
            or manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
            or original.get("manifest_hash") != issuer_filing_manifest_hash(original)
            or {k: v for k, v in original.items() if k not in {"cutoff", "manifest_hash"}}
            != {k: v for k, v in manifest.items() if k not in {"cutoff", "manifest_hash"}}
        ):
            return False
        proof = _proof(fundamentals, cutoff, observed_at)
    except (KeyError, TypeError, ValueError):
        return False
    existing = session.scalar(
        select(FilingCoverageObservation).where(
            FilingCoverageObservation.fundamental_snapshot_id == fundamentals.id,
            FilingCoverageObservation.as_of == observed_at,
        )
    )
    if existing is not None:
        if existing.proof != proof:
            raise ValueError("contradictory filing coverage observation")
        return True
    session.add(
        FilingCoverageObservation(
            security_id=fundamentals.security_id,
            fundamental_snapshot_id=fundamentals.id,
            as_of=observed_at,
            proof=proof,
        )
    )
    session.flush()
    session.info.pop("filing_coverage_lookup", None)
    return True


def filing_coverage_observation(
    fundamentals: Any,
    as_of: datetime,
    *,
    receipt: dict[str, Any] | None = None,
    current: bool = True,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Select current authority or reproduce one exact frozen historical observation."""
    session = (
        object_session(fundamentals) if isinstance(fundamentals, FundamentalSnapshot) else None
    )
    if aware_datetime(fundamentals.as_of) > aware_datetime(as_of):
        raise ValueError("filing coverage fundamental authority is future-dated")
    if receipt is not None:
        if session is None:
            raise ValueError("filing coverage observation requires its durable authority")
        try:
            row = session.get(FilingCoverageObservation, UUID(receipt["observation_id"]))
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("filing coverage observation identity is malformed") from error
        if row is None:
            raise ValueError("filing coverage observation authority is missing")
    elif session is not None and current:
        cached_at, cached = session.info.get("filing_coverage_lookup", (None, {}))
        if use_cache and cached_at == as_of and fundamentals.id in cached:
            row = cached[fundamentals.id]
        else:
            row = session.scalar(
                select(FilingCoverageObservation)
                .where(
                    FilingCoverageObservation.fundamental_snapshot_id == fundamentals.id,
                    FilingCoverageObservation.as_of <= as_of,
                )
                .order_by(FilingCoverageObservation.as_of.desc())
                .limit(1)
            )
    else:
        return None
    if row is None:
        return None
    try:
        proof = row.proof
        cutoff = datetime.fromisoformat(proof["cutoff"])
        observed = datetime.fromisoformat(proof["observed_at"])
        original = fundamentals.metrics["sec_filing_evidence_manifest"]
        previous = datetime.fromisoformat(original["cutoff"])
        expected = _proof(fundamentals, cutoff, observed)
        if (
            row.security_id != fundamentals.security_id
            or row.fundamental_snapshot_id != fundamentals.id
            or not cutoff.tzinfo
            or not observed.tzinfo
            or not previous.tzinfo
            or not previous <= cutoff <= observed <= aware_datetime(as_of)
            or aware_datetime(fundamentals.as_of) > observed
            or aware_datetime(row.as_of) != observed
            or original.get("complete") is not True
            or original.get("issuer_security_id") != str(fundamentals.security_id)
            or original.get("manifest_hash") != issuer_filing_manifest_hash(original)
            or proof != expected
        ):
            raise ValueError("filing coverage observation differs from financial authority")
        selected = {"observation_id": str(row.id), "proof_hash": hash_payload(proof), **proof}
        if receipt is not None and receipt != selected:
            raise ValueError("frozen filing coverage observation differs")
        return selected
    except (KeyError, TypeError) as error:
        raise ValueError("filing coverage observation is malformed") from error


def preload_filing_coverage(
    session: Session,
    fundamentals: list[FundamentalSnapshot],
    as_of: datetime,
) -> None:
    """One cutoff-scoped batch lookup; approval authentication always bypasses it."""
    identities = [item.id for item in fundamentals]
    latest = (
        select(
            FilingCoverageObservation.fundamental_snapshot_id,
            func.max(FilingCoverageObservation.as_of).label("as_of"),
        )
        .where(
            FilingCoverageObservation.fundamental_snapshot_id.in_(identities),
            FilingCoverageObservation.as_of <= as_of,
        )
        .group_by(FilingCoverageObservation.fundamental_snapshot_id)
        .subquery()
    )
    rows: Any = (
        session.scalars(
            select(FilingCoverageObservation).join(
                latest,
                (
                    FilingCoverageObservation.fundamental_snapshot_id
                    == latest.c.fundamental_snapshot_id
                )
                & (FilingCoverageObservation.as_of == latest.c.as_of),
            )
        )
        if identities
        else []
    )
    cached: dict[UUID, FilingCoverageObservation | None] = {
        identity: None for identity in identities
    }
    cached.update({row.fundamental_snapshot_id: row for row in rows})
    session.info["filing_coverage_lookup"] = (as_of, cached)


def coverage_cutoff(fundamentals: Any, as_of: datetime) -> datetime | None:
    observation = filing_coverage_observation(fundamentals, as_of)
    manifest = fundamentals.metrics.get("sec_filing_evidence_manifest", {})
    raw = observation.get("cutoff") if observation else manifest.get("cutoff")
    try:
        cutoff = datetime.fromisoformat(str(raw))
        return cutoff if cutoff.tzinfo and cutoff <= aware_datetime(as_of) else None
    except (TypeError, ValueError):
        return None


def approval_source_observations(
    session: Session,
    *,
    candidate: Any,
    research: Any,
    risk_id: UUID,
    input_hash: str,
    checked_at: datetime,
    frozen: dict[str, Any] | None = None,
    equivalent_successor: bool = False,
) -> dict[str, Any] | None:
    """Bind acquisition authority independently of the economic approval reuse key.

    ``equivalent_successor`` (entry re-checks only) lets a newer snapshot of the same issuer
    supply current coverage when it changes no decision input: renewals append successors,
    and only the latest snapshot is ever renewed again.
    """
    lineage = research.payload.get("input_lineage", {})
    identity = lineage.get("fundamental_snapshot_id") if isinstance(lineage, dict) else None
    fundamental = session.get(FundamentalSnapshot, UUID(identity)) if identity else None
    if fundamental is None:
        if frozen is not None:
            raise ValueError("approval filing coverage financial authority is missing")
        return None
    translation = fundamental.metrics.get("equity_currency_translation")
    if translation is not None:
        from quant_research.domain.financials import EquityCurrencyTranslation

        EquityCurrencyTranslation.model_validate(translation).require_current(checked_at)
    manifest = fundamental.metrics.get("sec_filing_evidence_manifest")
    if manifest is None and frozen is None:
        return None  # Non-SEC/legacy workflows retain their existing source contract.
    from quant_research.db.models import Security

    security = session.get(Security, candidate.security_id)
    if (
        not isinstance(manifest, dict)
        or fundamental.security_id != candidate.security_id
        or security is None
        or manifest.get("issuer_security_id") != str(security.id)
        or str(manifest.get("issuer_cik", "")).lstrip("0") != str(security.cik).lstrip("0")
        or manifest.get("complete") is not True
        or manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
    ):
        raise ValueError("approval filing coverage issuer or inventory is unreconciled")
    observation = filing_coverage_observation(
        fundamental,
        checked_at,
        receipt=frozen.get("coverage_observation") if frozen else None,
        current=frozen is None,
        use_cache=False,
    )
    cutoff = datetime.fromisoformat(observation["cutoff"] if observation else manifest["cutoff"])
    if (
        equivalent_successor
        and frozen is None
        and not approval_coverage_is_fresh(cutoff, checked_at)
        and (successor := _equivalent_successor(session, fundamental, security, checked_at))
    ):
        successor_observation = filing_coverage_observation(
            successor, checked_at, current=True, use_cache=False
        )
        cutoff = datetime.fromisoformat(
            successor_observation["cutoff"]
            if successor_observation
            else successor.metrics["sec_filing_evidence_manifest"]["cutoff"]
        )
    if not approval_coverage_is_fresh(cutoff, checked_at):
        raise StaleFilingCoverageError("approval filing coverage is stale or future")
    receipt = {
        "contract": "approval-source-observations.v1",
        "candidate_id": str(candidate.id),
        "research_snapshot_id": str(research.id),
        "risk_proposal_id": str(risk_id),
        "approval_input_hash": input_hash,
        "fundamental_snapshot_id": str(fundamental.id),
        "fundamental_fingerprint": _fingerprint(fundamental),
        "base_manifest_hash": manifest["manifest_hash"],
        "checked_at": aware_datetime(checked_at).isoformat(),
        "coverage_observation": observation,
    }
    receipt["receipt_hash"] = hash_payload(receipt)
    if frozen is not None and frozen != receipt:
        raise ValueError("approval filing coverage frozen receipt differs")
    return receipt


def _equivalent_successor(
    session: Session, bound: FundamentalSnapshot, security: Any, checked_at: datetime
) -> FundamentalSnapshot | None:
    """The issuer's latest snapshot when it carries the bound snapshot's decision inputs."""
    from quant_research.services.fundamentals import (
        fundamental_decision_metrics,
        latest_fundamental_snapshot,
    )

    latest = latest_fundamental_snapshot(session, bound.security_id, as_of=checked_at)
    if latest is None or latest.id == bound.id:
        return None
    manifest = latest.metrics.get("sec_filing_evidence_manifest")
    if (
        aware_datetime(latest.as_of) <= aware_datetime(bound.as_of)
        or latest.calculation_version != bound.calculation_version
        or latest.source_document_ids != bound.source_document_ids
        or not isinstance(manifest, dict)
        or manifest.get("issuer_security_id") != str(security.id)
        or str(manifest.get("issuer_cik", "")).lstrip("0") != str(security.cik).lstrip("0")
        or manifest.get("complete") is not True
        or manifest.get("manifest_hash") != issuer_filing_manifest_hash(manifest)
        # Excludes only coverage and renewal markers; a new primary filing still differs.
        or fundamental_decision_metrics(latest.metrics)
        != fundamental_decision_metrics(bound.metrics)
    ):
        return None
    return latest


def authenticate_approval_source_observations(
    approval: Any,
    intent: Any,
    *,
    current_as_of: datetime | None = None,
) -> None:
    """Read only the authority frozen at approval, never today's latest observation."""
    from quant_research.db.models import Candidate, ResearchSnapshot

    frozen = approval.source_observation_proofs
    lineage = (intent.risk_constraints or {}).get("approval_lineage", {})
    mirrored = lineage.get("source_observation_proof_hash") if isinstance(lineage, dict) else None
    session = object_session(approval)
    if frozen is None and mirrored is None:
        research = session.get(ResearchSnapshot, approval.research_snapshot_id) if session else None
        inputs = research.payload.get("input_lineage", {}) if research else {}
        identity = inputs.get("fundamental_snapshot_id") if isinstance(inputs, dict) else None
        fundamental = (
            session.get(FundamentalSnapshot, UUID(identity)) if session and identity else None
        )
        if identity and fundamental is None:
            raise ValueError("approval financial authority is unavailable")
        version = fundamental.calculation_version if fundamental else ""
        if version.startswith("sec-companyfacts.v") and (
            not version.removeprefix("sec-companyfacts.v").isdigit()
            or int(version.removeprefix("sec-companyfacts.v")) >= 22
        ):
            raise ValueError("current financial authority requires approval coverage proof")
        return  # Immutable pre-migration authority is not retroactively reinterpreted.
    if (
        session is None
        or not isinstance(frozen, dict)
        or mirrored != frozen.get("receipt_hash")
        or intent.approval_id != approval.id
    ):
        raise ValueError("approval filing coverage lineage is missing or malformed")
    try:
        checked_at = datetime.fromisoformat(frozen["checked_at"])
        candidate = session.get(Candidate, approval.candidate_id)
        research = session.get(ResearchSnapshot, approval.research_snapshot_id)
        if (
            candidate is None
            or research is None
            or not checked_at.tzinfo
            or checked_at > aware_datetime(approval.created_at)
            or candidate.security_id != intent.security_id
        ):
            raise ValueError("approval filing coverage authority or clock differs")
        approval_source_observations(
            session,
            candidate=candidate,
            research=research,
            risk_id=approval.risk_proposal_id,
            input_hash=approval.input_hash,
            checked_at=checked_at,
            frozen=frozen,
        )
        if current_as_of is not None:
            approval_source_observations(
                session,
                candidate=candidate,
                research=research,
                risk_id=approval.risk_proposal_id,
                input_hash=approval.input_hash,
                checked_at=current_as_of,
                equivalent_successor=True,
            )
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("approval filing coverage proof cannot be reproduced") from error


def filing_coverage_references(value: object) -> set[UUID]:
    """Find exact nested receipt references; malformed IDs are never silently discarded."""
    found: set[UUID] = set()
    if isinstance(value, dict):
        if "observation_id" in value:
            found.add(UUID(str(value["observation_id"])))
        for child in value.values():
            found.update(filing_coverage_references(child))
    elif isinstance(value, list):
        for child in value:
            found.update(filing_coverage_references(child))
    return found
