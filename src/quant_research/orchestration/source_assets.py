import asyncio
import gc
import re
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from time import perf_counter
from typing import Any
from uuid import UUID

from sqlalchemy import String, func, or_, select, update
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import Session

from dagster import (
    AssetExecutionContext,
    asset,
)
from quant_research.adapters.alpha_vantage import AlphaVantageEarningsCalendarSource
from quant_research.adapters.sec import (
    SecCurrentFilingsError,
    SecCurrentFilingsPollResult,
    SecCurrentFilingsSource,
    authenticated_complete_event_identity,
)
from quant_research.config import get_settings
from quant_research.db.models import (
    DeadLetter,
    Document,
    FundamentalSnapshot,
    ModelRun,
    Security,
    Source,
    SourceCursor,
)
from quant_research.db.session import SessionLocal, engine
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.orchestration.support import (
    ensure_infrastructure,
    ensure_source,
    retry_attempts,
)
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.capital import selected_capital_metric
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.processing.share_basis import reconcile_share_basis
from quant_research.services.earnings_calendar import record_earnings_calendar
from quant_research.services.fundamentals import SHARE_ACTIONS_RENEWAL
from quant_research.services.operations import (
    tracked_workflow,
    workflow_singleton,
)
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.pipeline_documents import has_current_normalization_proof
from quant_research.services.sec_filing_evidence import ImmutableObjectStore
from quant_research.services.source_polling import next_source_poll_at
from quant_research.services.source_registry import ConfiguredSource, load_source_registry

# The Alpha Vantage key's free daily quota, now spent only by the earnings calendar. It is
# persisted on the `alpha_vantage_news` source row, which no longer polls news.
_ALPHA_DAILY_REQUEST_LIMIT = 20
_ALPHA_INITIAL_ASSUMED_REQUESTS = 3
_ALPHA_BUDGET_KEY = "alpha_vantage_news_request_budget"


def _set_alpha_budget_state(
    source: Source,
    *,
    utc_day: str,
    used: int,
    reserved: int,
    initialized_assumed_requests: int,
    now: datetime,
) -> None:
    policy = dict(source.retrieval_policy or {})
    coverage = dict(policy.get("coverage") or {})
    coverage[_ALPHA_BUDGET_KEY] = {
        "contract": "utc_day_physical_requests.v1",
        "utc_day": utc_day,
        "used": used,
        "reserved": reserved,
        "limit": _ALPHA_DAILY_REQUEST_LIMIT,
        "initialized_assumed_requests": initialized_assumed_requests,
        "updated_at": now.isoformat(),
    }
    policy["coverage"] = coverage
    source.retrieval_policy = policy


def _alpha_budget_state(source: Source, *, now: datetime) -> tuple[int, int, int]:
    """Return used, reserved, and assumed requests for the current UTC day."""

    now = now.astimezone(UTC)
    today = now.date().isoformat()
    policy = source.retrieval_policy or {}
    coverage = policy.get("coverage")
    raw = coverage.get(_ALPHA_BUDGET_KEY) if isinstance(coverage, dict) else None
    if raw is None:
        used = _ALPHA_INITIAL_ASSUMED_REQUESTS
        reserved = 0
        assumed = _ALPHA_INITIAL_ASSUMED_REQUESTS
    elif not isinstance(raw, dict):
        # An unreadable current state cannot safely establish remaining quota.
        used = _ALPHA_DAILY_REQUEST_LIMIT
        reserved = 0
        assumed = _ALPHA_DAILY_REQUEST_LIMIT
    elif raw.get("utc_day") != today:
        used = 0
        reserved = 0
        assumed = 0
    else:
        raw_used = raw.get("used")
        raw_reserved = raw.get("reserved")
        if not isinstance(raw_used, int) or not isinstance(raw_reserved, int):
            used = _ALPHA_DAILY_REQUEST_LIMIT
            reserved = 0
        else:
            used = min(_ALPHA_DAILY_REQUEST_LIMIT, max(0, raw_used))
            reserved = min(_ALPHA_DAILY_REQUEST_LIMIT - used, max(0, raw_reserved))
        raw_assumed = raw.get("initialized_assumed_requests", 0)
        assumed = raw_assumed if isinstance(raw_assumed, int) else 0
    _set_alpha_budget_state(
        source,
        utc_day=today,
        used=used,
        reserved=reserved,
        initialized_assumed_requests=assumed,
        now=now,
    )
    return used, reserved, assumed


def _reserve_alpha_request_budget(source: Source, *, now: datetime) -> int:
    """Reserve all remaining requests before external I/O; return the poll allowance."""

    used, reserved, assumed = _alpha_budget_state(source, now=now)
    allowance = max(0, _ALPHA_DAILY_REQUEST_LIMIT - used - reserved)
    _set_alpha_budget_state(
        source,
        utc_day=now.astimezone(UTC).date().isoformat(),
        used=used,
        reserved=reserved + allowance,
        initialized_assumed_requests=assumed,
        now=now.astimezone(UTC),
    )
    return allowance


def _reconcile_alpha_request_budget(
    source: Source,
    *,
    now: datetime,
    request_count: int,
) -> None:
    """Replace the conservative reservation with the observed physical count."""

    # Without a request, there is no durable proof that this process owns the
    # reservation. It may be a later process observing a reservation stranded
    # by a crash, so releasing it would reopen spent provider quota.
    if request_count <= 0:
        return
    used, reserved, assumed = _alpha_budget_state(source, now=now)
    available = reserved or (_ALPHA_DAILY_REQUEST_LIMIT - used)
    observed = min(available, max(0, request_count))
    _set_alpha_budget_state(
        source,
        utc_day=now.astimezone(UTC).date().isoformat(),
        used=min(_ALPHA_DAILY_REQUEST_LIMIT, used + observed),
        reserved=0,
        initialized_assumed_requests=assumed,
        now=now.astimezone(UTC),
    )


def source_poll_due(
    configured: ConfiguredSource,
    cursor: SourceCursor | None,
    *,
    now: datetime,
    source_error: str | None = None,
) -> bool:
    """Return whether a source may spend requests in this ingestion cycle."""

    if cursor is None:
        return True
    interval_minutes = max(1, int(configured.configuration.get("poll_interval_minutes", 60)))
    next_poll = next_source_poll_at(
        configured.name,
        cursor.last_polled_at,
        configured_interval_minutes=interval_minutes,
        source_error=source_error,
        jitter_tolerance_minutes=int(
            configured.configuration.get("poll_jitter_tolerance_minutes", 5)
        ),
    )
    return now >= next_poll


def _record_source_poll_attempt(
    session: Session,
    *,
    source: Source,
    cursor_row: SourceCursor | None,
    cursor_value: str,
    attempted_at: datetime,
) -> SourceCursor:
    """Persist request spacing without claiming cursor or coverage progress."""

    if cursor_row is None:
        cursor_row = SourceCursor(
            source_id=source.id,
            cursor_value=cursor_value,
            last_polled_at=attempted_at,
        )
        session.add(cursor_row)
    else:
        cursor_row.last_polled_at = attempted_at
    session.commit()
    return cursor_row


def pending_fundamental_securities(
    session: Session, active: list[Security], *, today: date, force: bool = False
) -> list[Security]:
    """Read only the latest share/action coverage needed to select refresh work."""

    eligible = [
        security
        for security in active
        if security.cik and security.last_price and security.last_price >= 2
    ]
    if force:
        return eligible
    eligible_ids = {security.id for security in eligible}
    latest: dict[UUID, Any] = {}
    now = datetime.now(UTC)
    if eligible_ids:
        latest_id = (
            select(FundamentalSnapshot.id)
            .where(
                FundamentalSnapshot.security_id == Security.id,
                FundamentalSnapshot.as_of <= now,
            )
            .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
            .limit(1)
            .correlate(Security)
            .scalar_subquery()
        )
        for stored_snapshot in session.execute(
            select(
                FundamentalSnapshot.security_id,
                FundamentalSnapshot.as_of,
                FundamentalSnapshot.calculation_version,
                FundamentalSnapshot.metrics["current_shares"].label("current_shares"),
                FundamentalSnapshot.metrics["proforma_current_shares"].label("proforma_shares"),
                FundamentalSnapshot.metrics["current_capital_reconciliation"][
                    "component_status"
                ].label("component_status"),
                FundamentalSnapshot.metrics["share_actions_coverage"].label("coverage"),
                FundamentalSnapshot.metrics["share_basis"].label("basis"),
                FundamentalSnapshot.metrics[SHARE_ACTIONS_RENEWAL].label("renewal"),
            )
            .select_from(Security)
            .join(FundamentalSnapshot, FundamentalSnapshot.id == latest_id)
            .where(
                Security.id.in_(eligible_ids),
                FundamentalSnapshot.as_of
                >= datetime.combine(today, datetime.min.time(), tzinfo=UTC),
                ~select(DeadLetter.id)
                .where(
                    DeadLetter.job_name == "daily_companyfacts_filing_manifest",
                    # SQLite stores UUIDs without hyphens; PostgreSQL retains them.
                    func.replace(DeadLetter.external_id, "-", "")
                    == func.replace(sql_cast(FundamentalSnapshot.security_id, String), "-", ""),
                    DeadLetter.resolved_at.is_(None),
                )
                .exists(),
            )
        ):
            latest[stored_snapshot.security_id] = stored_snapshot
    refreshed_ids = set()
    for security in eligible:
        snapshot = latest.get(security.id)
        if (
            snapshot is None
            or snapshot.calculation_version != COMPANYFACTS_CALCULATION_VERSION
            or snapshot.as_of.date() < today
            or security.eligibility_price_as_of is None
            # A share-action renewal carries earlier SEC facts; the issuer stays queued.
            or snapshot.renewal is not None
        ):
            continue
        coverage = snapshot.coverage
        basis = reconcile_share_basis(
            selected_capital_metric(
                {
                    "current_shares": snapshot.current_shares,
                    "proforma_current_shares": snapshot.proforma_shares,
                    "current_capital_reconciliation": {
                        "component_status": snapshot.component_status
                    },
                },
                "current_shares",
            ),
            coverage,
            price_as_of=security.eligibility_price_as_of,
            as_of=now,
        )
        recorded_basis = snapshot.basis or {}
        if (
            basis["status"] == "ok"
            and isinstance(coverage, dict)
            and str(coverage.get("end", "")) >= today.isoformat()
            and recorded_basis.get("price_as_of") == security.eligibility_price_as_of.isoformat()
        ):
            refreshed_ids.add(security.id)
    return [security for security in eligible if security.id not in refreshed_ids]


def _record_source_poll_outcome(
    session: Session,
    *,
    source: Source,
    adapter_name: str,
    completed_at: datetime,
) -> None:
    """Record a clean poll and resolve the source's earlier poll failures."""

    source.last_success_at = completed_at
    session.execute(
        update(DeadLetter)
        .where(
            DeadLetter.source_id == source.id,
            DeadLetter.job_name == f"hourly_source_ingestion:{adapter_name}",
            DeadLetter.resolved_at.is_(None),
        )
        .values(resolved_at=completed_at)
    )
    source.last_error = None


def _sec_hourly_adapter(
    session: Session,
    context: AssetExecutionContext,
    configured: ConfiguredSource | None,
    settings: Any,
) -> tuple[Any | None, dict[str, Any] | None]:
    if configured is None or not configured.enabled:
        return None, None
    source = ensure_source(session, configured)
    cursor = session.scalar(select(SourceCursor).where(SourceCursor.source_id == source.id))
    if not settings.sec_user_agent:
        context.log.error("SEC_USER_AGENT must identify the app and a real contact")
        return None, None
    if source_poll_due(
        configured,
        cursor,
        now=datetime.now(UTC),
        source_error=source.last_error,
    ):
        return (
            SecCurrentFilingsSource(
                settings.sec_user_agent,
                requests_per_second=settings.sec_requests_per_second,
                retry_attempts=retry_attempts(configured),
            ),
            None,
        )
    return None, {
        "source": configured.name,
        "status": "skipped",
        "request_count": 0,
        "documents": 0,
        "market_events": 0,
        "empty_reason": "not_due",
        "last_polled_at": cursor.last_polled_at.isoformat() if cursor else None,
    }


def _configured_hourly_adapters(
    session: Session,
    context: AssetExecutionContext,
    registry: dict[str, ConfiguredSource],
    settings: Any,
) -> tuple[list[Any], list[dict[str, Any]]]:
    sec_adapter, sec_metric = _sec_hourly_adapter(
        session, context, registry.get("sec_edgar"), settings
    )
    session.commit()
    return (
        [sec_adapter] if sec_adapter is not None else [],
        [sec_metric] if sec_metric is not None else [],
    )


def _known_sec_provider_ids(
    session: Session,
    *,
    adapter: Any,
    source: Source,
    cursor: datetime,
) -> frozenset[str]:
    if not isinstance(adapter, SecCurrentFilingsSource):
        return frozenset()
    known_since = min(
        cursor,
        datetime.now(UTC) - adapter.publication_lag - adapter.replay_window,
    ) - timedelta(minutes=1)
    known: set[str] = set()
    cap_fallbacks = (source.retrieval_policy or {}).get("coverage", {}).get("cap_fallbacks", {})
    for document in session.scalars(
        select(Document)
        .where(Document.source_id == source.id, Document.published_at >= known_since)
        .execution_options(yield_per=1)
    ):
        if not has_current_normalization_proof(document, document.sha256, document.content_type):
            continue
        metadata = document.provider_metadata
        if str(metadata.get("form", "")).upper().removesuffix("/A") not in {"8-K", "6-K"}:
            known.add(document.provider_id)
            continue
        receipt = (
            cap_fallbacks.get(document.provider_id) if isinstance(cap_fallbacks, dict) else None
        )
        published_at = document.published_at
        if published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=UTC)
        fallback_metadata = metadata
        if (
            isinstance(receipt, dict)
            and receipt.get("sha256") == document.sha256
            and receipt.get("canonical_url") == document.canonical_url
            and receipt.get("published_at") == published_at.isoformat()
        ):
            fallback_metadata = metadata | {
                "complete_submission": False,
                "complete_submission_limitation": "provider_response_too_large",
                "primary_document_resolved": True,
                "filing_index_url": receipt.get("filing_index_url"),
            }
        fallback_index = re.fullmatch(
            r"https://www\.sec\.gov/Archives/edgar/data/\d{1,10}/(?P<directory>\d{18})/"
            r"(?P<accession>\d{10}-\d{2}-\d{6})-index\.html?",
            str(fallback_metadata.get("filing_index_url", "")),
        )
        if (
            fallback_metadata.get("complete_submission") is False
            and fallback_metadata.get("complete_submission_limitation")
            == "provider_response_too_large"
            and fallback_metadata.get("primary_document_resolved") is True
            and metadata.get("authenticated_origin") == adapter.allowed_origin
            and fallback_index is not None
            and fallback_index["directory"] == fallback_index["accession"].replace("-", "")
            and document.provider_id
            in {
                f"{fallback_index['accession']}-index.htm",
                f"{fallback_index['accession']}-index.html",
            }
            and re.fullmatch(
                re.escape(fallback_index.group().rsplit("/", 1)[0])
                + r"/[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*",
                document.canonical_url,
            )
        ):
            known.add(document.provider_id)
            continue
        identity = authenticated_complete_event_identity(
            document.provider_id, document.canonical_url, document.published_at, metadata
        )
        if (
            identity
            and session.scalar(
                select(ModelRun.id)
                .where(
                    ModelRun.success.is_(True),
                    ModelRun.prompt_version == "atomic-claims.v1",
                    ModelRun.request_payload["document_id"].as_string() == str(document.id),
                )
                .limit(1)
            )
            is not None
        ):
            accession = identity[1]
            known.update({f"{accession}-index.htm", f"{accession}-index.html"})
    return frozenset(known)


async def _process_retained_sec_events(
    adapter: Any,
    cursor: datetime,
    pipeline: ResearchPipeline,
    *,
    object_store: ImmutableObjectStore,
) -> dict[str, Any]:
    """Process stored SEC bodies without claiming a provider poll or renewing its clocks."""
    receipt: dict[str, Any] = {
        "processed": 0,
        "extracted": 0,
        "market_events": 0,
        "failed_document_ids": [],
        "deadline_exhausted": False,
    }
    attempted_ids: list[str] = []
    try:
        async with asyncio.timeout(adapter.total_deadline_seconds):
            started = perf_counter()
            now = datetime.now(UTC)
            since = min(cursor, now - adapter.publication_lag - adapter.replay_window)
            document_id = func.replace(sql_cast(Document.id, String), "-", "")
            # An uncorrelated IN lets Postgres hash the extracted ids once; a correlated
            # EXISTS nested-looped every retained filing against every model run
            # (over 4 minutes at 21k filings x 37k runs) and starved the poll deadline.
            extracted = document_id.in_(
                select(
                    func.replace(ModelRun.request_payload["document_id"].as_string(), "-", "")
                ).where(
                    ModelRun.prompt_version == "atomic-claims.v1",
                    ModelRun.success.is_(True),
                    # NOT IN over a NULL would exclude every filing.
                    ModelRun.request_payload["document_id"].as_string().is_not(None),
                )
            )
            last_failure = (
                select(func.max(DeadLetter.created_at))
                .where(
                    DeadLetter.job_name == "hourly_retained_sec_event",
                    func.replace(DeadLetter.external_id, "-", "") == document_id,
                )
                .scalar_subquery()
            )
            pending = list(
                pipeline.session.scalars(
                    select(Document.id)
                    .join(Source, Source.id == Document.source_id)
                    .where(
                        Source.name == adapter.name,
                        Source.source_type == SourceType.SEC,
                        Source.evidence_tier == EvidenceTier.PRIMARY,
                        or_(
                            Document.first_seen_at >= since,
                            last_failure.is_not(None),
                            Document.provider_metadata["complete_submission"]
                            .as_boolean()
                            .is_(True),
                        ),
                        Document.first_seen_at <= now,
                        Document.published_at <= now,
                        Document.retrieved_at <= now,
                        Document.effective_at <= now,
                        Document.canonical_url.endswith(".txt"),
                        Document.provider_metadata["form"]
                        .as_string()
                        .in_(["8-K", "8-K/A", "6-K", "6-K/A"]),
                        ~extracted,
                    )
                    .order_by(last_failure.asc().nullsfirst(), Document.first_seen_at, Document.id)
                    .limit(adapter.max_documents)
                )
            )
            for retained_id in pending:
                if receipt["processed"] >= adapter.max_documents or (
                    perf_counter() - started >= adapter.total_deadline_seconds
                ):
                    receipt["deadline_exhausted"] = True
                    break
                retained = pipeline.session.get(Document, retained_id)
                if retained is None:
                    continue
                receipt["processed"] += 1
                attempted_ids.append(str(retained.id))
                identity, source_id = str(retained.id), retained.source_id
                raw = None
                try:
                    if authenticated_complete_event_identity(
                        retained.provider_id,
                        retained.canonical_url,
                        retained.published_at,
                        retained.provider_metadata,
                    ) is None or not has_current_normalization_proof(
                        retained, retained.sha256, retained.content_type
                    ):
                        raise ValueError("unauthenticated_retained_sec_event")
                    raw = RawDocument(
                        provider_id=retained.provider_id,
                        source_name=adapter.name,
                        source_type=SourceType.SEC,
                        evidence_tier=EvidenceTier.PRIMARY,
                        canonical_url=retained.canonical_url,
                        title=retained.title,
                        raw_bytes=object_store.get_immutable(retained.object_key),
                        content_type=retained.content_type,
                        provider_metadata=retained.provider_metadata,
                        **{
                            name: value if value.tzinfo else value.replace(tzinfo=UTC)
                            for name in (
                                "published_at",
                                "first_seen_at",
                                "retrieved_at",
                                "effective_at",
                            )
                            for value in (getattr(retained, name),)
                        },
                    )
                    if sha256(raw.raw_bytes).hexdigest() != retained.sha256:
                        raise ValueError("retained_sec_event_raw_hash_mismatch")
                    receipt["market_events"] += await pipeline.process_document(raw) is not None
                    pipeline.session.execute(
                        update(DeadLetter)
                        .where(
                            DeadLetter.job_name == "hourly_retained_sec_event",
                            DeadLetter.external_id == identity,
                            DeadLetter.resolved_at.is_(None),
                        )
                        .values(resolved_at=datetime.now(UTC))
                    )
                    pipeline.session.commit()
                except (Exception, asyncio.CancelledError) as error:
                    pipeline.session.rollback()
                    pipeline.session.add(
                        DeadLetter(
                            job_name="hourly_retained_sec_event",
                            source_id=source_id,
                            external_id=identity,
                            exception_type=type(error).__name__,
                            exception_message=str(error) or "retained SEC processing cancelled",
                            payload={"document_id": identity},
                        )
                    )
                    pipeline.session.commit()
                    receipt["failed_document_ids"].append(identity)
                    if isinstance(error, asyncio.CancelledError):
                        raise
                finally:
                    raw = None
                    gc.collect()
    except TimeoutError:
        receipt["deadline_exhausted"] = True
    except asyncio.CancelledError:
        receipt["interrupted"] = True
        raise
    except Exception as error:
        pipeline.session.rollback()
        receipt["error_type"] = type(error).__name__
        raise
    finally:
        receipt["observed_at"] = datetime.now(UTC).isoformat()
        if attempted_ids:
            completed_ids = pipeline.session.scalars(
                select(ModelRun.request_payload["document_id"].as_string()).where(
                    ModelRun.prompt_version == "atomic-claims.v1",
                    ModelRun.success.is_(True),
                    ModelRun.request_payload["document_id"]
                    .as_string()
                    .in_(attempted_ids + [value.replace("-", "") for value in attempted_ids]),
                )
            )
            receipt["extracted"] = len({value.replace("-", "") for value in completed_ids})
        source = pipeline.session.scalar(select(Source).where(Source.name == adapter.name))
        if source is not None:
            source.retrieval_policy = dict(source.retrieval_policy or {}) | {
                "retained_event_processing": receipt
            }
            pipeline.session.commit()
    return receipt


async def _poll_and_process_source(
    adapter: SecCurrentFilingsSource,
    cursor: datetime,
    pipeline: ResearchPipeline,
    *,
    known_provider_ids: frozenset[str],
    object_store: ImmutableObjectStore,
) -> tuple[list[RawDocument], int, int, SecCurrentFilingsPollResult]:
    try:
        async with asyncio.timeout(adapter.total_deadline_seconds):
            retained = await _process_retained_sec_events(
                adapter, cursor, pipeline, object_store=object_store
            )
            sec_result = await adapter.poll(cursor, known_provider_ids=known_provider_ids)
            documents = list(sec_result.documents)
            processed_events = retained["market_events"]
            for document in documents:
                try:
                    market_event = await pipeline.process_document(document)
                except ValueError as error:
                    # One malformed disclosure must not stall the source and pin its cursor:
                    # record it by provider identity and continue with the rest.
                    pipeline.session.rollback()
                    source = pipeline.session.scalar(
                        select(Source).where(Source.name == adapter.name)
                    )
                    pipeline.session.add(
                        DeadLetter(
                            job_name=f"hourly_source_ingestion:{adapter.name}:document",
                            source_id=source.id if source is not None else None,
                            external_id=document.provider_id,
                            exception_type=type(error).__name__,
                            exception_message=str(error),
                            payload={
                                "provider_id": document.provider_id,
                                "canonical_url": str(document.canonical_url),
                                "published_at": document.published_at.isoformat(),
                            },
                        )
                    )
                    pipeline.session.commit()
                    continue
                processed_events += market_event is not None
            return (
                documents,
                processed_events,
                len(documents) + retained["processed"],
                sec_result,
            )
    finally:
        await adapter.client.close()


def _successful_source_metric(
    *,
    adapter_name: str,
    documents: list[RawDocument],
    documents_stored: int,
    market_events: int,
    sec_result: SecCurrentFilingsPollResult,
    cursor_before: str,
    cursor_after: str,
    duration_seconds: float,
) -> dict[str, Any]:
    return {
        "source": adapter_name,
        "status": "degraded" if sec_result.backlog_remaining else "succeeded",
        "request_count": sec_result.metadata_pages + sec_result.followup_requests,
        "documents": len(documents),
        "documents_stored": documents_stored,
        "documents_deduplicated": len(documents) - documents_stored,
        "market_events": market_events,
        "provider_items": sec_result.metadata_item_count,
        "metadata_pages": sec_result.metadata_pages,
        "eligible_items": sec_result.eligible_item_count,
        "known_replay_items": sec_result.known_replay_item_count,
        "pending_items": sec_result.pending_item_count,
        "backlog_remaining": sec_result.backlog_remaining,
        "empty_reason": None,
        "error_code": None,
        "cursor_before": cursor_before,
        "cursor_after": cursor_after,
        "duration_seconds": duration_seconds,
    }


def _record_success_cursor(
    session: Session,
    *,
    source: Source,
    cursor_row: SourceCursor | None,
    cursor_value: str,
    cursor_before: str,
    adapter: Any,
    sec_result: SecCurrentFilingsPollResult | None,
) -> None:
    now = datetime.now(UTC)
    if isinstance(adapter, SecCurrentFilingsSource):
        policy = dict(source.retrieval_policy or {})
        fallback_floor = min(
            datetime.fromisoformat(cursor_value),
            now - adapter.publication_lag - adapter.replay_window,
        ) - timedelta(minutes=1)
        cap_fallbacks = {}
        for provider_id, receipt in policy.get("coverage", {}).get("cap_fallbacks", {}).items():
            if not isinstance(receipt, dict):
                continue
            try:
                published_at = datetime.fromisoformat(str(receipt.get("published_at", "")))
            except ValueError:
                continue
            if published_at.tzinfo is not None and published_at >= fallback_floor:
                cap_fallbacks[provider_id] = receipt
        if sec_result is not None:
            for document in sec_result.documents:
                if (
                    document.provider_metadata.get("complete_submission") is False
                    and document.provider_metadata.get("complete_submission_limitation")
                    == "provider_response_too_large"
                    and document.provider_metadata.get("primary_document_resolved") is True
                ):
                    cap_fallbacks[document.provider_id] = {
                        "sha256": sha256(document.raw_bytes).hexdigest(),
                        "canonical_url": str(document.canonical_url),
                        "published_at": document.published_at.isoformat(),
                        "filing_index_url": document.provider_metadata.get("filing_index_url"),
                    }
        policy["coverage"] = {
            "contract": "bounded_replay_sec_cursor.v1",
            "gap_free": False,
            "replayed_since": (
                sec_result.replay_started_at.isoformat()
                if sec_result is not None
                else cursor_before
            ),
            "through": (
                sec_result.coverage_through.isoformat() if sec_result is not None else cursor_value
            ),
            "boundary_contract": "complete_published_at_group.v1",
            "publication_lag_seconds": int(adapter.publication_lag.total_seconds()),
            "replay_window_seconds": int(adapter.replay_window.total_seconds()),
            "backlog_remaining": sec_result.backlog_remaining if sec_result is not None else False,
            "verified_at": now.isoformat(),
            "cap_fallbacks": cap_fallbacks,
        }
        source.retrieval_policy = policy
    if cursor_row is not None:
        cursor_row.cursor_value = cursor_value
        cursor_row.last_polled_at = now
    else:
        session.add(
            SourceCursor(
                source_id=source.id,
                cursor_value=cursor_value,
                last_polled_at=now,
            )
        )


def _run_hourly_primary_ingestion(context: AssetExecutionContext) -> dict[str, Any]:
    settings = get_settings()
    registry = load_source_registry(settings.sources_config_path)
    store = ensure_infrastructure()
    with SessionLocal() as session:
        for configured in registry.values():
            ensure_source(session, configured)
        session.commit()
        adapters, source_metrics = _configured_hourly_adapters(session, context, registry, settings)

        total_documents = 0
        total_documents_stored = 0
        total_events = 0
        pipeline = ResearchPipeline(session, store, DeterministicModelProvider())
        for metric in source_metrics:
            if metric.get("source") != "sec_edgar" or metric.get("empty_reason") != "not_due":
                continue
            source = session.scalar(select(Source).where(Source.name == "sec_edgar"))
            assert source is not None
            cursor_row = session.scalar(
                select(SourceCursor).where(SourceCursor.source_id == source.id)
            )
            assert cursor_row is not None
            # Class constants supply existing local limits; no network client is constructed.
            retained = asyncio.run(
                _process_retained_sec_events(
                    SecCurrentFilingsSource,
                    datetime.fromisoformat(cursor_row.cursor_value),
                    pipeline,
                    object_store=store,
                )
            )
            metric["retained_event_processing"] = retained
            metric["market_events"] = retained.get("market_events", 0)
            total_events += retained.get("market_events", 0)
        for adapter in adapters:
            source_started = perf_counter()
            configured = registry[adapter.name]
            source = ensure_source(session, configured)
            cursor_row = session.scalar(
                select(SourceCursor).where(SourceCursor.source_id == source.id)
            )
            cursor = (
                datetime.fromisoformat(cursor_row.cursor_value)
                if cursor_row
                else datetime.now(UTC) - timedelta(hours=2)
            )
            cursor_before = cursor.isoformat()
            if isinstance(adapter, SecCurrentFilingsSource):
                cursor_row = _record_source_poll_attempt(
                    session,
                    source=source,
                    cursor_row=cursor_row,
                    cursor_value=cursor_before,
                    attempted_at=datetime.now(UTC),
                )
            documents_before = session.scalar(
                select(func.count(Document.id)).where(Document.source_id == source.id)
            )
            received_documents = 0
            processed_documents = 0
            processed_events = 0
            sec_known_provider_ids = _known_sec_provider_ids(
                session,
                adapter=adapter,
                source=source,
                cursor=cursor,
            )
            try:
                (
                    documents,
                    new_events,
                    processed_documents,
                    sec_result,
                ) = asyncio.run(
                    _poll_and_process_source(
                        adapter,
                        cursor,
                        pipeline,
                        known_provider_ids=sec_known_provider_ids,
                        object_store=store,
                    )
                )
                received_documents = len(documents)
                processed_events = new_events
                session.flush()
                documents_after = session.scalar(
                    select(func.count(Document.id)).where(Document.source_id == source.id)
                )
                documents_stored = int(documents_after or 0) - int(documents_before or 0)
                total_events += new_events
                total_documents += len(documents)
                total_documents_stored += documents_stored
                _record_source_poll_outcome(
                    session,
                    source=source,
                    adapter_name=adapter.name,
                    completed_at=datetime.now(UTC),
                )
                if sec_result.backlog_remaining:
                    source.last_error = "degraded: bounded_sec_catchup_backlog_remaining"
                if (
                    (source.retrieval_policy or {})
                    .get("retained_event_processing", {})
                    .get("failed_document_ids")
                ):
                    source.last_error = "degraded: retained_sec_event_processing_failure"
                cursor_value = sec_result.next_cursor.isoformat()
                _record_success_cursor(
                    session,
                    source=source,
                    cursor_row=cursor_row,
                    cursor_value=cursor_value,
                    cursor_before=cursor_before,
                    adapter=adapter,
                    sec_result=sec_result,
                )
                session.commit()
                source_metrics.append(
                    _successful_source_metric(
                        adapter_name=adapter.name,
                        documents=documents,
                        documents_stored=documents_stored,
                        market_events=new_events,
                        sec_result=sec_result,
                        cursor_before=cursor_before,
                        cursor_after=cursor_value,
                        duration_seconds=round(perf_counter() - source_started, 3),
                    )
                )
                if isinstance(adapter, SecCurrentFilingsSource):
                    source_metrics[-1]["retained_event_processing"] = source.retrieval_policy.get(
                        "retained_event_processing"
                    )
            except Exception as error:
                session.rollback()
                documents_after = session.scalar(
                    select(func.count(Document.id)).where(Document.source_id == source.id)
                )
                documents_stored = int(documents_after or 0) - int(documents_before or 0)
                total_documents += received_documents
                total_documents_stored += documents_stored
                total_events += processed_events
                session.add(
                    DeadLetter(
                        job_name=f"hourly_source_ingestion:{adapter.name}",
                        source_id=source.id,
                        exception_type=type(error).__name__,
                        exception_message=str(error),
                        payload={"cursor": cursor.isoformat()},
                    )
                )
                # A bare TimeoutError has no message; keep the failure visible to retry spacing.
                source.last_error = str(error) or type(error).__name__
                session.commit()
                error_code = error.code if isinstance(error, SecCurrentFilingsError) else None
                source_metrics.append(
                    {
                        "source": adapter.name,
                        "status": "failed",
                        "request_count": 1,
                        "documents": received_documents,
                        "documents_processed": processed_documents,
                        "documents_stored": documents_stored,
                        "market_events": processed_events,
                        "cursor_before": cursor_before,
                        "cursor_after": cursor_before,
                        "duration_seconds": round(perf_counter() - source_started, 3),
                        "error_type": type(error).__name__,
                        "error_code": error_code,
                    }
                )
                context.log.exception("Source %s failed independently", adapter.name)
        context.add_output_metadata(
            {
                "documents": total_documents,
                "documents_stored": total_documents_stored,
                "new_market_events": total_events,
            }
        )
        return {
            "documents": total_documents,
            "documents_stored": total_documents_stored,
            "market_events": total_events,
            "source_metrics": source_metrics,
        }


@asset(
    group_name="ingestion",
    description="Poll SEC current filings and process retained SEC events.",
)
def hourly_primary_ingestion(context: AssetExecutionContext) -> dict[str, Any]:
    """Coalesce overlaps before creating a workflow-health record or advancing a cursor."""

    with workflow_singleton(engine, "hourly_primary_ingestion") as acquired:
        if not acquired:
            return {
                "status": "coalesced_overlap",
                "documents": 0,
                "market_events": 0,
                "source_metrics": [],
                "duration_seconds": 0.0,
                "duration_status": "degraded",
                "coverage": "cursor_unchanged_next_run_catches_up",
            }
        return _tracked_hourly_primary_ingestion(context)


@tracked_workflow("hourly_primary_ingestion")
def _tracked_hourly_primary_ingestion(context: AssetExecutionContext) -> dict[str, Any]:
    started = perf_counter()
    settings = get_settings()
    result = _run_hourly_primary_ingestion(context)
    duration = round(perf_counter() - started, 3)
    result.update(
        {
            "status": "completed",
            "duration_seconds": duration,
            "duration_status": (
                "degraded" if duration > settings.hourly_ingestion_degraded_after_seconds else "ok"
            ),
        }
    )
    return result


# Three months is the provider's shortest horizon and covers every report the block needs.
_EARNINGS_CALENDAR_HORIZON = "3month"


@asset(
    group_name="ingestion",
    description="Capture the earnings calendar that gates autonomous paper entries.",
)
@tracked_workflow("earnings_calendar_capture")
def earnings_calendar_capture(context: AssetExecutionContext) -> dict[str, Any]:
    settings = get_settings()
    if not settings.alpha_vantage_api_key:
        return {"status": "blocked_missing_alpha_vantage_credentials"}
    configured = load_source_registry(settings.sources_config_path).get("alpha_vantage_news")
    # The budget lives on the `alpha_vantage_news` row, which now only holds this quota.
    with SessionLocal() as session:
        budget = ensure_source(session, configured) if configured is not None else None
        if budget is not None and _reserve_alpha_request_budget(budget, now=datetime.now(UTC)) < 1:
            session.commit()
            return {"status": "blocked_alpha_vantage_daily_request_budget_exhausted"}
        session.commit()
    source = AlphaVantageEarningsCalendarSource(settings.alpha_vantage_api_key)

    async def fetch() -> bytes:
        try:
            return await source.fetch(_EARNINGS_CALENDAR_HORIZON)
        finally:
            await source.client.close()

    try:
        raw = asyncio.run(fetch())
    finally:
        with SessionLocal() as session:
            if configured is not None:
                _reconcile_alpha_request_budget(
                    ensure_source(session, configured), now=datetime.now(UTC), request_count=1
                )
                session.commit()
    with SessionLocal() as session:
        snapshot = record_earnings_calendar(session, raw, captured_at=datetime.now(UTC))
        return {
            "status": "captured",
            "snapshot_id": str(snapshot.id),
            "provider_rows": snapshot.provider_row_count,
            "tickers_reporting_soon": len(snapshot.next_report_dates),
        }
