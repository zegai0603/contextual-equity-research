from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import case, false, func, or_, select
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import ColumnElement

from quant_research.adapters.sec import authenticated_complete_event_identity
from quant_research.clock import aware_datetime, utc_now
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    DeadLetter,
    Document,
    FundamentalSnapshot,
    MarketEvent,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
    Security,
    Source,
    TradeIntentInvalidation,
    WorkflowRun,
)
from quant_research.domain.enums import CandidateStatus, EvidenceTier, SourceType
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.scoring import execution_quality_score
from quant_research.services.autonomous_policy_contract import PREPARATION_STATUSES
from quant_research.services.evaluation import audit_candidate_evidence
from quant_research.services.filing_coverage import coverage_cutoff, preload_filing_coverage
from quant_research.services.fundamentals import SHARE_ACTIONS_RENEWAL
from quant_research.services.market_calendar import (
    NEW_YORK,
    is_us_equity_session,
    latest_completed_us_equity_session,
)
from quant_research.services.paper_execution import TERMINAL_STATUSES
from quant_research.services.universe import EXCLUDED_SECTORS, sector_from_sic
from quant_research.storage import _object_digest

SOURCE_POLICY_SCOPE_CONTRACT = "sec-policy-source-scope.v1"


def valid_policy_deferrals(
    session: Session, receipts: object, observed_at: datetime
) -> dict[str, dict[str, Any]]:
    """Recheck scope only; these receipts never establish financial coverage."""
    now = aware_datetime(observed_at).astimezone(UTC)
    if not isinstance(receipts, dict) or len(receipts) > 10_000:
        return {}
    valid: dict[str, dict[str, Any]] = {}
    for identity, receipt in receipts.items():
        try:
            if not isinstance(receipt, dict) or str(UUID(identity)) != identity:
                continue
            clock = datetime.fromisoformat(receipt["observed_at"])
            sic = receipt["sic"]
            cik, key, digest = receipt["issuer_cik"], receipt["object_key"], receipt["sha256"]
            sector = sector_from_sic(sic, receipt["sic_description"])
            if (
                receipt["contract"] != SOURCE_POLICY_SCOPE_CONTRACT
                or receipt["calculation_version"] != COMPANYFACTS_CALCULATION_VERSION
                or receipt["security_id"] != identity
                or receipt["reason"] != "excluded_sector"
                or not isinstance(sic, (str, int))
                or isinstance(sic, bool)
                or re.fullmatch(r"[0-9]{1,4}", str(sic)) is None
                or int(sic) == 0
                or not isinstance(receipt["sic_description"], str)
                or not isinstance(cik, str)
                or re.fullmatch(r"[0-9]{10}", cik) is None
                or not isinstance(digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or not isinstance(key, str)
                or not key.startswith("sec_submissions/")
                or not key.endswith("-" + cik)
                or _object_digest(key) != digest
                or receipt["source_url"] != f"https://data.sec.gov/submissions/CIK{cik}.json"
                or sector is None
                or sector.lower() not in EXCLUDED_SECTORS
                or receipt["sector"] != sector
                or clock.utcoffset() is None
                or clock.astimezone(UTC).date() != now.date()
                or clock > now
            ):
                continue
            valid[identity] = receipt
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    if not valid:
        return {}
    rows = session.execute(
        select(
            Security.id, Security.cik, Security.sector, Security.security_type, Security.exchange
        ).where(
            Security.id.in_(UUID(identity) for identity in valid),
            Security.active_to.is_(None),
            Security.active_from <= now.date(),
            issuer_without_current_consumers(
                Security, now, dialect_name=session.get_bind().dialect.name
            ),
        )
    )
    return {
        str(identity): valid[str(identity)]
        for identity, cik, sector, security_type, exchange in rows
        if all(
            valid[str(identity)].get(key) == value
            for key, value in (
                ("issuer_cik", cik),
                ("sector", sector),
                ("security_type", security_type),
                ("exchange", exchange),
            )
        )
    }


def policy_deferred_receipts(
    session: Session, observed_at: datetime, *, exclude_run_id: str | None = None
) -> dict[str, dict[str, Any]]:
    """Use only the latest ordinary checkpoint, with its actual day and current consumers."""
    row = session.execute(
        select(
            WorkflowRun.started_at,
            WorkflowRun.finished_at,
            WorkflowRun.metrics["checkpoint_as_of"],
            WorkflowRun.metrics["policy_deferred_receipts"],
        )
        .where(
            WorkflowRun.workflow_name == "daily_fundamental_refresh",
            *(
                [
                    or_(
                        WorkflowRun.orchestrator_run_id.is_(None),
                        WorkflowRun.orchestrator_run_id != exclude_run_id,
                    )
                ]
                if exclude_run_id
                else []
            ),
        )
        .order_by(WorkflowRun.started_at.desc(), WorkflowRun.id.desc())
        .limit(1)
    ).first()
    if row is None or aware_datetime(row.started_at) > aware_datetime(observed_at):
        return {}
    try:
        checkpoint = (
            aware_datetime(row.finished_at) if row.finished_at else datetime.fromisoformat(row[2])
        )
        if checkpoint.utcoffset() is None or not aware_datetime(
            row.started_at
        ) <= checkpoint <= aware_datetime(observed_at):
            return {}
    except (TypeError, ValueError):
        return {}
    receipts = valid_policy_deferrals(session, row[3], observed_at)
    return {
        key: receipt
        for key, receipt in receipts.items()
        if datetime.fromisoformat(receipt["observed_at"]) <= checkpoint
    }


DAILY_RESEARCH_STAGES = (
    "daily_reference_refresh",
    "after_close_market_refresh",
    "daily_fundamental_refresh",
    "after_close_universe_scans",
    "publish_daily_queue",
    "nightly_reconciliation",
)
RESEARCH_RECOVERY_GRACE_TIME = time(16, 30)
RESEARCH_RECOVERY_RETRY_DELAY = timedelta(minutes=5)
CACHED_REFERENCE_STATUSES = (
    "degraded_cached_alpaca_reference",
    "degraded_cached_sec_reference",
)


@dataclass(frozen=True)
class DailyResearchRecovery:
    target_session: date
    due_at: datetime
    remaining_stages: tuple[str, ...]
    retry_at: datetime | None = None
    priority_security_ids: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.remaining_stages


def scan_input_baseline(started_at: object, finished_at: datetime) -> datetime:
    """A resumed scan cannot make its earlier batches fresh at its completion time."""
    finished_at = aware_datetime(finished_at)
    if started_at is None:
        return finished_at
    try:
        baseline = datetime.fromisoformat(str(started_at))
        if baseline.utcoffset() is not None and baseline <= finished_at:
            return baseline
    except ValueError:
        pass
    return datetime.min.replace(tzinfo=UTC)


def _fundamental_inputs_unchanged(session: Session) -> ColumnElement[bool]:
    # SQLite extracts JSON false as zero; only the literal boolean is authoritative.
    return (
        func.json_type(WorkflowRun.metrics, "$.inputs_changed") == "false"
        if session.get_bind().dialect.name == "sqlite"
        else (func.json_typeof(WorkflowRun.metrics["inputs_changed"]) == "boolean")
        & (WorkflowRun.metrics["inputs_changed"].as_string() == "false")
    )


def fundamental_input_baseline(
    session: Session, research_session: str, *, finished_through: datetime
) -> datetime | None:
    """Unchanged renewals retain earlier changes, bounded by what was known then."""
    changed, first = session.execute(
        select(
            func.max(
                case((_fundamental_inputs_unchanged(session).is_not(True), WorkflowRun.finished_at))
            ),
            func.min(WorkflowRun.finished_at),
        ).where(
            WorkflowRun.workflow_name == "daily_fundamental_refresh",
            WorkflowRun.metrics["research_session"].as_string() == research_session,
            WorkflowRun.started_at <= WorkflowRun.finished_at,
            WorkflowRun.finished_at <= finished_through,
        )
    ).one()
    baseline = changed or first
    return aware_datetime(baseline) if baseline is not None else None


def reference_workflow_baseline(
    session: Session, research_session: str, *, finished_through: datetime | None = None
) -> tuple[datetime | None, bool]:
    """Keep cache retries on their original receipt, with native coverage still pending."""
    outcome = WorkflowRun.metrics["status"].as_string()
    cached = outcome.in_(CACHED_REFERENCE_STATUSES)
    first_cached, native, last_cached = session.execute(
        select(
            func.min(case((cached, WorkflowRun.finished_at))),
            func.max(case((or_(~cached, outcome.is_(None)), WorkflowRun.finished_at))),
            func.max(case((cached, WorkflowRun.finished_at))),
        ).where(
            WorkflowRun.workflow_name == "daily_reference_refresh",
            WorkflowRun.metrics["research_session"].as_string() == research_session,
            WorkflowRun.status == "succeeded",
            WorkflowRun.finished_at.is_not(None),
            *(
                [
                    WorkflowRun.finished_at <= finished_through,
                    WorkflowRun.started_at <= WorkflowRun.finished_at,
                ]
                if finished_through is not None
                else []
            ),
        )
    ).one()
    native = aware_datetime(native) if native is not None else None
    baseline = native or (aware_datetime(first_cached) if first_cached is not None else None)
    pending = last_cached is not None and (native is None or aware_datetime(last_cached) >= native)
    return baseline, pending


def latest_research_session_due(now: datetime | None = None) -> tuple[date, datetime]:
    observed_at = now or utc_now()
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=UTC)
    local = observed_at.astimezone(NEW_YORK)
    target = local.date()
    if local.time().replace(tzinfo=None) < RESEARCH_RECOVERY_GRACE_TIME or not is_us_equity_session(
        target
    ):
        target -= timedelta(days=1)
    while not is_us_equity_session(target):
        target -= timedelta(days=1)
    due_at = datetime.combine(target, RESEARCH_RECOVERY_GRACE_TIME, NEW_YORK).astimezone(UTC)
    return target, due_at


def research_session_from_context(context: object, now: datetime | None = None) -> date:
    run = getattr(context, "run", None)
    tags = getattr(run, "tags", {})
    tagged = tags.get("contextual/research_session") if isinstance(tags, dict) else None
    if tagged:
        return date.fromisoformat(str(tagged))
    return latest_completed_us_equity_session(now)


def preparation_candidates(
    session: Session,
    *,
    observed_at: datetime | None = None,
    allowed_security_ids: set[UUID] | None = None,
) -> list[Candidate]:
    """Use the same admitted pool for source acquisition and automatic preparation."""
    now = observed_at or utc_now()
    newer = aliased(Candidate)
    superseded = (
        select(newer.id)
        .where(
            newer.security_id.is_not_distinct_from(Candidate.security_id),
            newer.detector_type.is_not_distinct_from(Candidate.detector_type),
            or_(
                newer.created_at > Candidate.created_at,
                (newer.created_at == Candidate.created_at) & (newer.id > Candidate.id),
            ),
        )
        .exists()
    )
    candidates = list(
        session.scalars(
            select(Candidate)
            .where(
                Candidate.status.in_(PREPARATION_STATUSES | {CandidateStatus.SCORED}),
                or_(Candidate.expires_at.is_(None), Candidate.expires_at > now),
                or_(Candidate.status != CandidateStatus.SCORED, ~superseded),
                *(
                    [Candidate.security_id.in_(allowed_security_ids)]
                    if allowed_security_ids is not None
                    else []
                ),
            )
            .order_by(Candidate.created_at)
        )
    )
    # Existing research keeps its lifecycle; newly admitted findings must pass
    # the display queue's source-evidence gate without acquiring a display slot.
    return sorted(
        (
            candidate
            for candidate in candidates
            if candidate.status != CandidateStatus.SCORED
            or (
                audit_candidate_evidence(session, candidate)["audit"]["research_action"]
                == "advance_to_diligence"
            )
        ),
        key=lambda candidate: (
            -execution_quality_score(candidate.final_score, candidate.score_components),
            aware_datetime(candidate.created_at),
            str(candidate.id),
        ),
    )


def held_action_coverage_due_ids(session: Session, observed_at: datetime) -> set[UUID]:
    """Refresh held snapshots across UTC days without reopening missing-facts incidents."""
    observed_at = aware_datetime(observed_at).astimezone(UTC)
    portfolio_id = session.scalar(
        select(PortfolioSnapshot.id)
        .where(
            PortfolioSnapshot.source_metadata["source"].as_string() == "alpaca_paper",
            PortfolioSnapshot.source_metadata["authoritative"].as_boolean().is_(True),
            PortfolioSnapshot.as_of <= observed_at,
        )
        .order_by(PortfolioSnapshot.as_of.desc())
        .limit(1)
    )
    if portfolio_id is None:
        return set()
    latest_snapshot = (
        select(FundamentalSnapshot.id)
        .where(
            FundamentalSnapshot.security_id == Security.id,
            FundamentalSnapshot.as_of <= observed_at,
        )
        .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
        .limit(1)
        .correlate(Security)
        .scalar_subquery()
    )
    rows = session.execute(
        select(
            Security.id,
            FundamentalSnapshot.metrics["share_actions_coverage"],
            FundamentalSnapshot.metrics[SHARE_ACTIONS_RENEWAL],
        )
        .join(PortfolioPosition, PortfolioPosition.security_id == Security.id)
        .join(FundamentalSnapshot, FundamentalSnapshot.id == latest_snapshot)
        .where(
            PortfolioPosition.portfolio_snapshot_id == portfolio_id,
            PortfolioPosition.quantity != 0,
            Security.active_to.is_(None),
            Security.security_type.in_(["common_stock", "adr"]),
            Security.eligibility_price >= 2,
            Security.avg_daily_dollar_volume >= 5_000_000,
        )
    )
    due: set[UUID] = set()
    for identity, coverage, renewal in rows:
        if renewal is not None:
            # Renewed action coverage is not the held issuer's daily SEC refresh.
            due.add(identity)
            continue
        try:
            end = date.fromisoformat(str(coverage["end"]))
            observed = aware_datetime(
                datetime.fromisoformat(str(coverage["observed_at"]))
            ).astimezone(UTC)
            if (
                end >= observed_at.date()
                and observed_at.date() <= observed.date()
                and observed <= observed_at
            ):
                continue
        except (KeyError, TypeError, ValueError):
            pass
        due.add(identity)
    return due


def research_source_security_ids(
    session: Session, *, observed_at: datetime | None = None
) -> set[UUID]:
    """Keep inputs current throughout preparation and the life of entry authority."""
    now = observed_at or utc_now()
    identities = {
        candidate.security_id
        for candidate in preparation_candidates(session, observed_at=now)
        if candidate.security_id is not None
    }
    identities.update(
        session.scalars(
            select(ApprovedTradeIntentRecord.security_id).where(
                ApprovedTradeIntentRecord.status == "approved",
                ApprovedTradeIntentRecord.side == "buy",
                ApprovedTradeIntentRecord.created_at <= now,
                ApprovedTradeIntentRecord.expires_at > now,
                ~select(TradeIntentInvalidation.id)
                .where(TradeIntentInvalidation.trade_intent_id == ApprovedTradeIntentRecord.id)
                .exists(),
            )
        )
    )
    return identities


def research_filing_coverage_due_ids(
    session: Session, observed_at: datetime, *, security_ids: set[UUID] | None = None
) -> set[UUID]:
    """Renew admitted/held coverage after one hour or an obsolete normalization.

    Incomplete manifests retain their existing incident/retry ownership. Newly
    admitted issuers also need acquisition if their snapshot has no coverage.
    This never reopens the full completed universe.
    """
    observed_at = aware_datetime(observed_at)
    if security_ids is None:
        security_ids = research_source_security_ids(session, observed_at=observed_at)
        portfolio_id = session.scalar(
            select(PortfolioSnapshot.id)
            .where(
                PortfolioSnapshot.source_metadata["source"].as_string() == "alpaca_paper",
                PortfolioSnapshot.source_metadata["authoritative"].as_boolean().is_(True),
                PortfolioSnapshot.as_of <= observed_at,
            )
            .order_by(PortfolioSnapshot.as_of.desc())
            .limit(1)
        )
        if portfolio_id is not None:
            security_ids.update(
                session.scalars(
                    select(PortfolioPosition.security_id).where(
                        PortfolioPosition.portfolio_snapshot_id == portfolio_id,
                        PortfolioPosition.quantity != 0,
                    )
                )
            )
    if not security_ids:
        return set()
    incidents = list(
        session.execute(
            select(DeadLetter.job_name, DeadLetter.external_id).where(
                DeadLetter.resolved_at.is_(None),
                or_(
                    (DeadLetter.job_name == "daily_companyfacts_filing_manifest")
                    & DeadLetter.external_id.in_(str(identity) for identity in security_ids),
                    (DeadLetter.job_name == "daily_companyfacts")
                    & DeadLetter.external_id.in_(
                        select(Security.cik).where(Security.id.in_(security_ids))
                    ),
                ),
            )
        )
    )
    manifest_incidents = {
        identity for job, identity in incidents if job == "daily_companyfacts_filing_manifest"
    }
    facts_incidents = {identity for job, identity in incidents if job == "daily_companyfacts"}
    latest = (
        select(FundamentalSnapshot.id)
        .where(FundamentalSnapshot.security_id == Security.id)
        .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
        .limit(1)
        .correlate(Security)
        .scalar_subquery()
    )
    due = set()
    rows = list(
        session.execute(
            select(
                Security.id,
                Security.cik,
                FundamentalSnapshot.calculation_version,
                FundamentalSnapshot.as_of,
                FundamentalSnapshot.metrics["sec_filing_evidence_manifest"],
                FundamentalSnapshot,
            )
            .outerjoin(FundamentalSnapshot, FundamentalSnapshot.id == latest)
            .where(
                Security.id.in_(security_ids),
                Security.cik.is_not(None),
                Security.active_to.is_(None),
                Security.security_type.in_(["common_stock", "adr"]),
                Security.eligibility_price >= 2,
                Security.avg_daily_dollar_volume >= 5_000_000,
            )
        )
    )
    preload_filing_coverage(session, [row[-1] for row in rows if row[-1] is not None], observed_at)
    for identity, cik, version, as_of, manifest, fundamental in rows:
        if not isinstance(manifest, dict) or manifest.get("complete") is not True:
            if str(identity) not in manifest_incidents and cik not in facts_incidents:
                due.add(identity)
            continue
        if version != COMPANYFACTS_CALCULATION_VERSION or aware_datetime(as_of) > observed_at:
            due.add(identity)
            continue
        try:
            cutoff = coverage_cutoff(fundamental, observed_at)
            if cutoff is not None and cutoff <= observed_at < cutoff + timedelta(hours=1):
                continue
        except (KeyError, TypeError, ValueError):
            pass
        due.add(identity)
    return due


def new_primary_filing_due_ids(session: Session, observed_at: datetime) -> set[UUID]:
    """Reopen acquisition for retained SEC filings, without treating them as claim proof."""
    observed_at = aware_datetime(observed_at)
    latest = (
        select(FundamentalSnapshot.id)
        .where(
            FundamentalSnapshot.security_id == Security.id, FundamentalSnapshot.as_of <= observed_at
        )
        .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
        .limit(1)
        .correlate(Security)
        .scalar_subquery()
    )
    manifest = FundamentalSnapshot.metrics["sec_filing_evidence_manifest"]
    deferred_ids = {UUID(value) for value in policy_deferred_receipts(session, observed_at)}
    issuers: dict[str, list[tuple[UUID, datetime, set[str]]]] = {}
    for identity, cik, as_of, cutoff, window, accessions in session.execute(
        select(
            Security.id,
            Security.cik,
            FundamentalSnapshot.as_of,
            manifest["cutoff"],
            manifest["window_start"],
            manifest["listed_accessions"],
        )
        .join(FundamentalSnapshot, FundamentalSnapshot.id == latest)
        .where(
            Security.active_to.is_(None),
            Security.security_type.in_(["common_stock", "adr"]),
            Security.eligibility_price >= 2,
            Security.avg_daily_dollar_volume >= 5_000_000,
        )
        .execution_options(yield_per=100)
    ):
        if identity in deferred_ids or not cik or not cik.isdigit():
            continue
        try:
            cutoff_at = (
                aware_datetime(datetime.fromisoformat(cutoff)) if cutoff else aware_datetime(as_of)
            )
            window_at = aware_datetime(datetime.fromisoformat(window)) if window else cutoff_at
        except (TypeError, ValueError):
            continue
        if window_at > cutoff_at or cutoff_at > observed_at:
            continue
        listed = (
            set(accessions)
            if isinstance(accessions, list) and all(isinstance(value, str) for value in accessions)
            else set()
        )
        issuers.setdefault(cik.zfill(10), []).append((identity, window_at, listed))
    if not issuers:
        return set()
    earliest_window = min(row[1] for rows in issuers.values() for row in rows)
    due = set()
    for cik, accession, published in retained_primary_filing_identities(
        session, published_from=earliest_window, observed_at=observed_at
    ):
        for identity, window_at, listed in issuers.get(cik, []):
            if accession not in listed and published >= window_at:
                due.add(identity)
    return due


def retained_primary_filing_identities(
    session: Session, *, published_from: datetime, observed_at: datetime
) -> Iterator[tuple[str, str, datetime]]:
    """Yield ``(issuer CIK, accession, published)`` for authenticated retained SEC filings.

    The hourly current-filings ingestion retains these; both acquisition reopening and
    discovery coverage freshness read the same identities.
    """
    rows = session.execute(
        select(
            Document.provider_id,
            Document.canonical_url,
            Document.published_at,
            Document.provider_metadata,
        )
        .join(Source, Source.id == Document.source_id)
        .where(
            Source.name == "sec_edgar",
            Source.source_type == SourceType.SEC,
            Source.evidence_tier == EvidenceTier.PRIMARY,
            Document.published_at >= published_from,
            Document.published_at <= observed_at,
            Document.first_seen_at <= observed_at,
            Document.provider_metadata["authenticated_origin"].as_string() == "https://www.sec.gov",
            or_(
                Document.provider_metadata["primary_document_resolved"].as_boolean().is_(True),
                Document.provider_metadata["complete_submission"].as_boolean().is_(True),
                Document.provider_metadata["archive_path"].as_string().is_not(None),
            ),
        )
        .execution_options(yield_per=100)
    )
    for provider, canonical_url, published, metadata in rows:
        published = aware_datetime(published)
        complete = authenticated_complete_event_identity(
            provider, canonical_url, published, metadata
        )
        if metadata.get("primary_document_resolved") is not True and complete is None:
            continue
        # Private-acceptance forms need separate public-release authentication.
        if str(metadata.get("form", "")).removesuffix("/A") not in {
            "10-K",
            "10-Q",
            "8-K",
            "6-K",
            "20-F",
            "40-F",
        }:
            continue
        public_at = metadata.get("public_available_at")
        if public_at is not None:
            try:
                parsed = datetime.fromisoformat(public_at)
                if parsed.tzinfo is None or parsed != published:
                    continue
            except (TypeError, ValueError):
                continue
        elif not str(metadata.get("entry_id", "")).startswith(
            "urn:tag:sec.gov,2008:accession-number="
        ):
            continue
        if complete is not None:
            for cik in metadata.get("filer_ciks", [complete[0]]):
                yield cik, complete[1], published
            continue
        aliases = metadata.get("cofiling_index_urls")
        urls = [metadata.get("filing_index_url"), *(aliases if isinstance(aliases, list) else [])]
        for url in urls:
            match = re.fullmatch(
                r"https://www\.sec\.gov/Archives/edgar/data/(\d{1,10})/(\d{18})/"
                r"(\d{10}-\d{2}-\d{6})-index\.html?",
                str(url),
            )
            if not match:
                continue
            cik, compact, accession = match.groups()
            if public_at is None and metadata.get("entry_id") != (
                f"urn:tag:sec.gov,2008:accession-number={accession}"
            ):
                continue
            if metadata.get("issuer_cik") is not None and (
                str(metadata["issuer_cik"]).zfill(10) != cik.zfill(10)
            ):
                continue
            if compact != accession.replace("-", "") or provider not in {
                accession,
                f"{accession}-index.htm",
                f"{accession}-index.html",
            }:
                continue
            yield cik.zfill(10), accession, published


def daily_research_recovery(
    session: Session,
    now: datetime | None = None,
) -> DailyResearchRecovery:
    from quant_research.services.daily_universe_scans import has_pending_universe_scan

    observed_at = now or utc_now()
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=UTC)
    target, due_at = latest_research_session_due(observed_at)
    # Sensor checks need decision fields, not historical diagnostic payloads.
    matching = session.execute(
        select(
            WorkflowRun.workflow_name,
            WorkflowRun.status,
            WorkflowRun.finished_at,
            WorkflowRun.metrics["backlog_remaining"].label("backlog_remaining"),
            _fundamental_inputs_unchanged(session).label("inputs_unchanged"),
            WorkflowRun.metrics["remaining_security_ids"].label("remaining_security_ids"),
            WorkflowRun.metrics["status"].label("recovery_status"),
            WorkflowRun.metrics["requested_retry_security_ids"].label("requested_retry_ids"),
            WorkflowRun.metrics["checkpoint_as_of"].label("checkpoint_as_of"),
            WorkflowRun.metrics["scan_started_at"].label("scan_started_at"),
        )
        .where(
            WorkflowRun.workflow_name.in_(DAILY_RESEARCH_STAGES),
            WorkflowRun.metrics["research_session"].as_string() == target.isoformat(),
        )
        .order_by(WorkflowRun.started_at.desc())
    ).all()

    latest_success: dict[str, datetime] = {}
    scan_baseline: datetime | None = None
    resumed_scan = False
    for row in matching:
        if row.status != "succeeded" or row.finished_at is None:
            continue
        successful_finished_at = aware_datetime(row.finished_at)
        previous = latest_success.get(row.workflow_name)
        if previous is None or successful_finished_at > previous:
            latest_success[row.workflow_name] = successful_finished_at
            if row.workflow_name == "after_close_universe_scans":
                scan_baseline = scan_input_baseline(row.scan_started_at, successful_finished_at)
                resumed_scan = row.scan_started_at is not None

    fundamental_baseline = (
        fundamental_input_baseline(session, target.isoformat(), finished_through=observed_at)
        if resumed_scan
        else None
    )

    reference_at, reference_pending = reference_workflow_baseline(session, target.isoformat())
    if reference_at is not None:
        latest_success["daily_reference_refresh"] = reference_at

    latest_fundamentals = next(
        (row for row in matching if row.workflow_name == "daily_fundamental_refresh"), None
    )
    if latest_fundamentals and latest_fundamentals.backlog_remaining:
        latest_success.pop("daily_fundamental_refresh", None)

    scan_pending = has_pending_universe_scan(session, observed_at)
    if scan_pending:
        latest_success.pop("after_close_universe_scans", None)

    first_incomplete = len(DAILY_RESEARCH_STAGES)
    upstream_finished_at: datetime | None = None
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        stage_finished_at = latest_success.get(stage)
        input_baseline = (
            scan_baseline if stage == "after_close_universe_scans" else stage_finished_at
        )
        if stage_finished_at is None or (
            upstream_finished_at is not None
            and input_baseline is not None
            and input_baseline < upstream_finished_at
        ):
            first_incomplete = index
            break
        upstream_finished_at = (
            max(fundamental_baseline, upstream_finished_at or fundamental_baseline)
            if stage == "daily_fundamental_refresh" and fundamental_baseline is not None
            else stage_finished_at
        )

    remaining = DAILY_RESEARCH_STAGES[first_incomplete:]
    priority_ids: tuple[str, ...] = ()
    if first_incomplete >= 2:
        held_due = held_action_coverage_due_ids(session, observed_at)
        new_filings = new_primary_filing_due_ids(session, observed_at)
        due_ids = held_due | new_filings | research_filing_coverage_due_ids(session, observed_at)
        if due_ids:
            # Match the asset's same-session terminal-source deferrals. A targeted
            # renewal must not turn a known unavailable source into a retry loop.
            checkpoint_at = latest_fundamentals.finished_at if latest_fundamentals else None
            if checkpoint_at is None and latest_fundamentals is not None:
                with suppress(ValueError):
                    checkpoint_at = aware_datetime(
                        datetime.fromisoformat(str(latest_fundamentals.checkpoint_as_of))
                    )
            if checkpoint_at is not None:
                completed = session.scalar(
                    select(WorkflowRun.metrics["completed_security_ids"])
                    .where(
                        WorkflowRun.workflow_name == "daily_fundamental_refresh",
                        WorkflowRun.metrics["research_session"].as_string() == target.isoformat(),
                    )
                    .order_by(WorkflowRun.started_at.desc())
                    .limit(1)
                )
                completed_ids = set(completed or [])
                deferred = set(
                    session.scalars(
                        select(DeadLetter.external_id).where(
                            DeadLetter.job_name == "daily_companyfacts_filing_manifest",
                            DeadLetter.external_id.in_(
                                str(identity)
                                for identity in due_ids
                                if str(identity) in completed_ids
                            ),
                            DeadLetter.resolved_at.is_(None),
                            DeadLetter.exception_type == "SecCurrentFilingsError",
                            or_(
                                DeadLetter.exception_message.startswith(
                                    "filing_public_availability_unresolved:"
                                ),
                                DeadLetter.exception_message.startswith(
                                    "filing_text_extraction_unavailable:"
                                ),
                                DeadLetter.exception_message.startswith(
                                    "filing_supplementary_size_limit:"
                                ),
                            ),
                            DeadLetter.created_at <= checkpoint_at,
                        )
                    )
                )
                # New authenticated accessions and action-ledger rollover reopen
                # completion in the asset; an older source incident cannot mask them.
                due_ids = {
                    identity
                    for identity in due_ids
                    if str(identity) not in deferred or identity in held_due | new_filings
                }
            if due_ids:
                latest_snapshot = (
                    select(FundamentalSnapshot.id)
                    .where(
                        FundamentalSnapshot.security_id == Security.id,
                        FundamentalSnapshot.as_of <= observed_at,
                    )
                    .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
                    .limit(1)
                    .correlate(Security)
                    .scalar_subquery()
                )
                deadlines: list[tuple[datetime, str]] = []
                deadline_rows = list(
                    session.execute(
                        select(
                            Security.id,
                            FundamentalSnapshot,
                        )
                        .outerjoin(FundamentalSnapshot, FundamentalSnapshot.id == latest_snapshot)
                        .where(Security.id.in_(due_ids))
                    )
                )
                preload_filing_coverage(
                    session, [fund for _, fund in deadline_rows if fund], observed_at
                )
                for identity, fundamental in deadline_rows:
                    try:
                        deadline = (
                            coverage_cutoff(fundamental, observed_at) if fundamental else None
                        )
                        deadline = deadline or datetime.min.replace(tzinfo=UTC)
                    except (TypeError, ValueError):
                        deadline = datetime.min.replace(tzinfo=UTC)
                    deadlines.append((deadline, str(identity)))
                last_attempts: dict[str, int] = {}
                for age, row in enumerate(matching):
                    for identity in set(row.requested_retry_ids or []) - set(
                        row.remaining_security_ids or []
                    ):
                        last_attempts.setdefault(identity, age)
                deadlines.sort(key=lambda item: (-last_attempts.get(item[1], len(matching)), *item))
                priority_ids = tuple(identity for _, identity in deadlines[:40])
                # The ordinary asset selector keeps its existing fresh/retry fairness.
                # Alternate while backlog remains instead of adding a second writer.
                if not (
                    latest_fundamentals is not None
                    and latest_fundamentals.requested_retry_ids
                    and latest_fundamentals.backlog_remaining
                ):
                    remaining = ("daily_fundamental_refresh",)
                else:
                    priority_ids = ()
    if (
        not priority_ids
        and first_incomplete == 2
        and latest_fundamentals is not None
        and latest_fundamentals.inputs_unchanged
    ):
        # A retry can recover new inputs, so revisit downstream selection on the
        # next sensor tick. Repeated unchanged failures need only their own stage.
        changed_at = max(
            (
                aware_datetime(row.finished_at)
                for row in matching
                if row.workflow_name == "daily_fundamental_refresh"
                and row.finished_at is not None
                and not row.inputs_unchanged
            ),
            default=latest_success.get("after_close_market_refresh", due_at),
        )
        changed_at = max(changed_at, latest_success.get("after_close_market_refresh", due_at))
        downstream_current = True
        for stage in DAILY_RESEARCH_STAGES[3:]:
            finished_at = latest_success.get(stage)
            input_baseline = scan_baseline if stage == "after_close_universe_scans" else finished_at
            if finished_at is None or input_baseline is None or input_baseline < changed_at:
                downstream_current = False
                break
            changed_at = finished_at
        if downstream_current:
            remaining = ("daily_fundamental_refresh",)
    if reference_pending:
        reference_attempt = next(
            row for row in matching if row.workflow_name == "daily_reference_refresh"
        )
        reference_finished_at = (
            aware_datetime(reference_attempt.finished_at) if reference_attempt.finished_at else None
        )
        if not remaining or (
            first_incomplete >= 2
            and reference_finished_at is not None
            and observed_at >= reference_finished_at + RESEARCH_RECOVERY_RETRY_DELAY
            and latest_fundamentals is not None
            and latest_fundamentals.finished_at is not None
            and aware_datetime(latest_fundamentals.finished_at) > reference_finished_at
        ):
            # Interleave one metadata retry between fundamental attempts. Cached
            # or failed retries leave its next due source/action turn available.
            remaining = ("daily_reference_refresh",)
            priority_ids = ()
    if scan_pending:
        latest_source_or_scan = session.scalar(
            select(WorkflowRun.workflow_name)
            .where(
                WorkflowRun.workflow_name.in_(DAILY_RESEARCH_STAGES[:4]),
                WorkflowRun.started_at <= observed_at,
            )
            .order_by(WorkflowRun.started_at.desc(), WorkflowRun.id.desc())
            .limit(1)
        )
        # A finite round keeps its turn across source renewals and session rollover.
        # Between scan attempts, ordinary recovery retains one due-source turn.
        if latest_source_or_scan != "after_close_universe_scans":
            remaining = DAILY_RESEARCH_STAGES[3:]
            priority_ids = ()
    latest_attempt = next(
        (row for row in matching if remaining and row.workflow_name == remaining[0]), None
    )
    if scan_pending and remaining[0] == "after_close_universe_scans":
        latest_attempt = session.execute(
            select(
                WorkflowRun.status,
                WorkflowRun.finished_at,
                WorkflowRun.metrics["remaining_security_ids"].label("remaining_security_ids"),
                WorkflowRun.metrics["status"].label("recovery_status"),
            )
            .where(
                WorkflowRun.workflow_name == "after_close_universe_scans",
                WorkflowRun.started_at <= observed_at,
            )
            .order_by(WorkflowRun.started_at.desc(), WorkflowRun.id.desc())
            .limit(1)
        ).first()
    retry_at = None
    if (
        latest_attempt is not None
        and (
            latest_attempt.status in {"blocked", "failed"}
            or (reference_pending and remaining == ("daily_reference_refresh",))
        )
        and latest_attempt.finished_at is not None
        and not (
            latest_attempt.remaining_security_ids
            and latest_attempt.recovery_status == "blocked_fundamental_backlog"
        )
    ):
        retry_at = aware_datetime(latest_attempt.finished_at) + RESEARCH_RECOVERY_RETRY_DELAY
    return DailyResearchRecovery(target, due_at, remaining, retry_at, priority_ids)


def issuer_without_current_consumers(
    issuer: Any, now: datetime, *, dialect_name: str
) -> ColumnElement[bool]:
    """Share the conservative issuer/portfolio boundary across health and source scheduling."""
    alias = aliased(Security)
    cik_pattern = r"^[0-9]{1,10}$"
    issuer_cik = func.ltrim(issuer.cik, "0")
    alias_cik = func.ltrim(alias.cik, "0")
    metadata = PortfolioSnapshot.source_metadata
    # A JSON number/string is not authority, and PostgreSQL boolean casts can raise.
    authoritative = (
        (func.json_typeof(metadata["authoritative"]) == "boolean")
        & (metadata["authoritative"].as_string() == "true")
        if dialect_name == "postgresql"
        else func.json_type(metadata, "$.authoritative") == "true"
        if dialect_name == "sqlite"
        else false()
    )
    portfolio_id = (
        select(PortfolioSnapshot.id)
        .where(
            metadata["source"].as_string() == "alpaca_paper",
            metadata["environment"].as_string() == "paper",
            authoritative,
        )
        .order_by(PortfolioSnapshot.as_of.desc(), PortfolioSnapshot.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    known_portfolio = (
        select(PortfolioSnapshot.id)
        .where(
            PortfolioSnapshot.id == portfolio_id,
            PortfolioSnapshot.as_of.between(now - timedelta(minutes=5), now),
            PortfolioSnapshot.created_at <= now,
        )
        .exists()
    )
    current_candidate = (
        select(Candidate.id)
        .where(
            or_(
                Candidate.security_id == alias.id,
                Candidate.security_id.is_(None)
                & select(MarketEvent.id)
                .where(
                    MarketEvent.id == Candidate.market_event_id,
                    MarketEvent.security_id == alias.id,
                )
                .correlate(Candidate, alias)
                .exists(),
            ),
            or_(
                Candidate.created_at > now,
                Candidate.as_of > now,
                Candidate.expires_at < Candidate.created_at,
                Candidate.status.not_in((CandidateStatus.REJECTED, CandidateStatus.EXPIRED))
                & or_(Candidate.expires_at.is_(None), Candidate.expires_at > now),
            ),
        )
        .exists()
    )
    current_authority = (
        select(ApprovedTradeIntentRecord.id)
        .where(
            ApprovedTradeIntentRecord.security_id == alias.id,
            or_(
                ApprovedTradeIntentRecord.created_at > now,
                ApprovedTradeIntentRecord.price_timestamp > now,
                ApprovedTradeIntentRecord.expires_at < ApprovedTradeIntentRecord.created_at,
                ApprovedTradeIntentRecord.status != "approved",
                (ApprovedTradeIntentRecord.expires_at > now)
                & ~select(TradeIntentInvalidation.id)
                .where(
                    TradeIntentInvalidation.trade_intent_id == ApprovedTradeIntentRecord.id,
                    TradeIntentInvalidation.created_at <= now,
                )
                .exists(),
                select(PaperExecutionRecord.id)
                .where(
                    PaperExecutionRecord.trade_intent_id == ApprovedTradeIntentRecord.id,
                    or_(
                        PaperExecutionRecord.status.not_in(TERMINAL_STATUSES),
                        PaperExecutionRecord.created_at > now,
                        PaperExecutionRecord.last_broker_event_at > now,
                        select(PortfolioSnapshot.id)
                        .where(
                            PortfolioSnapshot.id == portfolio_id,
                            or_(
                                PaperExecutionRecord.first_filled_at > PortfolioSnapshot.as_of,
                                PaperExecutionRecord.last_broker_event_at > PortfolioSnapshot.as_of,
                                PaperExecutionRecord.created_at > PortfolioSnapshot.as_of,
                            ),
                        )
                        .exists(),
                    ),
                )
                .exists(),
            ),
        )
        .exists()
    )
    held = (
        select(PortfolioPosition.id)
        .where(
            PortfolioPosition.portfolio_snapshot_id == portfolio_id,
            PortfolioPosition.security_id == alias.id,
            PortfolioPosition.quantity != 0,
        )
        .exists()
    )
    relevant_alias = (
        select(alias.id)
        .where(
            or_(alias_cik == issuer_cik, alias.ticker == issuer.ticker),
            or_(
                alias.cik.is_(None),
                ~alias.cik.regexp_match(cik_pattern),
                alias_cik != issuer_cik,
                alias.active_from > now.date(),
                alias.active_from > alias.active_to,
                alias.created_at > now,
                current_candidate,
                current_authority,
                held,
            ),
        )
        .exists()
    )
    return cast(
        ColumnElement[bool],
        (
            issuer.cik.regexp_match(cik_pattern)
            & (issuer_cik != "")
            & (issuer.created_at <= now)
            & known_portfolio
            & ~relevant_alias
        ),
    )
