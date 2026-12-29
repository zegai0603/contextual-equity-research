from __future__ import annotations

from datetime import date, datetime, timedelta
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime, utc_now
from quant_research.config import get_settings
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    DetectorRun,
    FilingCoverageObservation,
    FundamentalSnapshot,
    MarketEvent,
    PriceBar,
    SecurityEligibilitySnapshot,
)
from quant_research.domain.enums import DetectorType
from quant_research.services.evaluation_gates import detector_maturity
from quant_research.services.operations import workflow_singleton
from quant_research.services.reverse_expectations_scan import (
    POINT_IN_TIME_INPUT_CONTRACT,
    REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    reverse_scan_security_ids,
    run_reverse_expectations_scan,
)

SCAN_CHECKPOINT_CONTRACT = "daily-universe-scan.v1"
SCAN_BATCH_SIZE = 25
SCAN_ATTEMPT_SECONDS = 600
# Delta rounds only follow a recent full round, so a transient read failure (which records a
# weaker finding without changing any input row) is retried within this bound.
FULL_RESCAN_INTERVAL = timedelta(hours=6)
# Per-issuer tables behind the reverse scan's inputs (see _reverse_input_fingerprint); market
# events are included so new event-driven claims also trigger a rescan.
SCAN_INPUT_MODELS = (
    FundamentalSnapshot,
    CapitalStructureSnapshot,
    SecurityEligibilitySnapshot,
    FilingCoverageObservation,
    MarketEvent,
)


def changed_scan_security_ids(session: Session, since: datetime) -> set[str]:
    """Issuers whose scan inputs changed after ``since``; the rest would rescan identically."""
    changed = {
        str(identity)
        for model in SCAN_INPUT_MODELS
        for identity in session.scalars(
            select(model.security_id).where(model.created_at > since).distinct()
        )
        if identity is not None
    }
    changed.update(
        str(identity)
        for identity in session.scalars(
            # The timestamp bound lets PostgreSQL prune old monthly partitions.
            select(PriceBar.security_id)
            .where(PriceBar.timestamp >= since - timedelta(days=7), PriceBar.created_at > since)
            .distinct()
        )
    )
    # Candidates live or expiring since the last round are re-checked, so time-based expiry
    # and a sweep-expired idea can surface again within the session.
    changed.update(
        str(identity)
        for identity in session.scalars(
            select(Candidate.security_id).where(
                Candidate.detector_type == DetectorType.REVERSE_EXPECTATIONS,
                Candidate.expires_at > since,
            )
        )
        if identity is not None
    )
    return changed


def has_pending_universe_scan(session: Session, as_of: datetime) -> bool:
    return (
        session.scalar(
            select(DetectorRun.id)
            .where(
                DetectorRun.input_manifest["checkpoint_contract"].as_string()
                == SCAN_CHECKPOINT_CONTRACT,
                DetectorRun.status == "running",
                DetectorRun.as_of <= as_of,
            )
            .limit(1)
        )
        is not None
    )


def run_resumable_universe_scans(
    session: Session,
    as_of: datetime,
    *,
    research_session: date,
    workflow_run_id: str | None = None,
) -> dict[str, Any]:
    """Finish a finite pass at recorded batch cutoffs, never a blanket freshness claim."""
    as_of = aware_datetime(as_of)
    deadline = monotonic() + SCAN_ATTEMPT_SECONDS
    scans = (
        (
            DetectorType.REVERSE_EXPECTATIONS,
            REVERSE_EXPECTATIONS_CALCULATION_VERSION,
            reverse_scan_security_ids,
            run_reverse_expectations_scan,
        ),
    )
    with workflow_singleton(session.get_bind().engine, "daily_universe_scans") as acquired:
        if not acquired:
            return {"status": "blocked_concurrent_scan", "scan_backlog_remaining": True}
        latest = session.scalar(
            select(DetectorRun)
            .where(
                DetectorRun.detector_type == DetectorType.REVERSE_EXPECTATIONS,
                DetectorRun.input_manifest["checkpoint_contract"].as_string()
                == SCAN_CHECKPOINT_CONTRACT,
                DetectorRun.as_of <= as_of,
            )
            .order_by(
                DetectorRun.as_of.desc(), DetectorRun.created_at.desc(), DetectorRun.id.desc()
            )
            .limit(1)
        )
        runs = (
            {
                row.detector_type: row
                for row in session.scalars(
                    select(DetectorRun).where(
                        DetectorRun.input_manifest["scan_round_id"].as_string()
                        == latest.input_manifest["scan_round_id"]
                    )
                )
            }
            if latest is not None
            else {}
        )
        pending = any(run.status == "running" for run in runs.values())
        revision = get_settings().source_revision
        compatible = len(runs) == len(scans) and all(
            runs[detector].detector_version == version
            and runs[detector].input_manifest["source_revision"] == revision
            for detector, version, _, _ in scans
        )
        if not pending or not compatible:
            # A finished compatible round for this session only needs issuers that changed.
            full_started = (
                aware_datetime(
                    datetime.fromisoformat(
                        latest.input_manifest.get("full_round_started_at")
                        or latest.input_manifest["scan_started_at"]
                    )
                )
                if latest is not None
                else None
            )
            delta_since = (
                aware_datetime(datetime.fromisoformat(latest.input_manifest["scan_started_at"]))
                if latest is not None
                and full_started is not None
                and not pending
                and compatible
                and latest.input_manifest.get("research_session") == research_session.isoformat()
                and as_of - full_started < FULL_RESCAN_INTERVAL
                else None
            )
            changed = (
                changed_scan_security_ids(session, delta_since) if delta_since is not None else None
            )
            round_id = str(uuid4())
            previous_runs = runs
            runs = {}
            for detector, version, cohort, _ in scans:
                identities = [str(identity) for identity in cohort(session, as_of)]
                previous = previous_runs.get(detector)
                if (
                    changed is not None
                    and detector == DetectorType.REVERSE_EXPECTATIONS
                    and previous is not None
                    and previous.maturity_status == detector_maturity(session, detector)
                ):
                    identities = [identity for identity in identities if identity in changed]
                elif pending and previous is not None:
                    checkpoint = previous.input_manifest
                    unfinished = checkpoint["security_ids"][checkpoint["next_offset"] :]
                    current_ids = set(identities)
                    identities = list(
                        dict.fromkeys(
                            [key for key in unfinished if key in current_ids] + identities
                        )
                    )
                    previous.status = "superseded"
                run = DetectorRun(
                    detector_type=detector,
                    detector_version=version,
                    as_of=as_of,
                    universe_as_of=as_of,
                    status="running" if identities else "completed",
                    maturity_status=detector_maturity(session, detector),
                    input_manifest={
                        "scope": "active_eligible_universe",
                        "point_in_time_input_contract": POINT_IN_TIME_INPUT_CONTRACT,
                        "checkpoint_contract": SCAN_CHECKPOINT_CONTRACT,
                        "source_revision": revision,
                        "scan_round_id": round_id,
                        "scan_started_at": as_of.isoformat(),
                        "delta_since": delta_since.isoformat() if delta_since else None,
                        "full_round_started_at": (
                            full_started if delta_since and full_started else as_of
                        ).isoformat(),
                        "research_session": research_session.isoformat(),
                        "security_ids": identities,
                        "next_offset": 0,
                        "batch_cutoffs": [],
                        "candidate_count": 0,
                        "totals": {},
                    },
                )
                session.add(run)
                runs[detector] = run
            for detector, previous in previous_runs.items():
                # A retired detector's unfinished run would otherwise stay pending forever.
                if detector not in runs and previous.status == "running":
                    previous.status = "superseded"
            session.commit()
        for detector, _, _, runner in scans:
            run = runs[detector]
            while run.status == "running" and monotonic() < deadline:
                checkpoint = run.input_manifest
                start = checkpoint["next_offset"]
                batch = checkpoint["security_ids"][start : start + SCAN_BATCH_SIZE]
                cutoff = aware_datetime(utc_now())
                try:
                    # Begin the outer write transaction before the runner's savepoint.
                    run.input_manifest = checkpoint | {"last_batch_as_of": cutoff.isoformat()}
                    session.flush()
                    candidates = runner(
                        session,
                        cutoff,
                        run,
                        security_ids=[UUID(identity) for identity in batch],
                        commit=False,
                        workflow_run_id=workflow_run_id,
                    )
                    diagnostics = {
                        key: value
                        for key, value in run.input_manifest.items()
                        if key not in checkpoint and key != "last_batch_as_of"
                    }
                    totals = checkpoint["totals"].copy()
                    for key, value in diagnostics.items():
                        if type(value) is int:
                            totals[key] = totals.get(key, 0) + value
                    offset = start + len(batch)
                    run.input_manifest = checkpoint | {
                        "next_offset": offset,
                        "candidate_count": checkpoint["candidate_count"] + len(candidates),
                        "last_batch_as_of": cutoff.isoformat(),
                        "batch_cutoffs": checkpoint["batch_cutoffs"]
                        + [{"through": offset, "as_of": cutoff.isoformat()}],
                        "totals": totals,
                        "last_batch_diagnostics": diagnostics,
                    }
                    if offset == len(checkpoint["security_ids"]):
                        run.status = "completed"
                    session.commit()
                except BaseException:
                    session.rollback()
                    raise
        first = runs[DetectorType.REVERSE_EXPECTATIONS].input_manifest
        progress = {
            detector.value: {
                "detector_run_id": str(run.id),
                "visited": run.input_manifest["next_offset"],
                "remaining": len(run.input_manifest["security_ids"])
                - run.input_manifest["next_offset"],
                "candidate_count": run.input_manifest["candidate_count"],
            }
            for detector, run in runs.items()
        }
        pending = any(run.status == "running" for run in runs.values())
        return {
            "status": "blocked_scan_backlog" if pending else "completed",
            "scan_backlog_remaining": pending,
            "scan_round_id": first["scan_round_id"],
            "scan_started_at": first["scan_started_at"],
            "scan_research_session": first["research_session"],
            "scan_progress": progress,
            **{name: item["candidate_count"] for name, item in progress.items()},
        }
