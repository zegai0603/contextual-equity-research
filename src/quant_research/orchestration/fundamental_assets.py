import asyncio
import gc
import json
import re
from collections.abc import Awaitable, Iterable, Iterator, MutableMapping
from contextvars import copy_context
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from itertools import zip_longest
from tempfile import TemporaryFile
from time import monotonic
from typing import Any, BinaryIO, cast
from uuid import UUID

from httpx import HTTPError, HTTPStatusError
from pypdf.errors import PyPdfError
from sqlalchemy import String, false, or_, select, true, update
from sqlalchemy.orm import Session

from dagster import (
    AssetExecutionContext,
    asset,
)
from quant_research.adapters.alpaca import (
    MAX_ALPACA_CORPORATE_ACTIONS,
    AlpacaCorporateAction,
    AlpacaMarketDataSource,
)
from quant_research.adapters.http import ProviderHostResolutionError, ProviderResponseTooLargeError
from quant_research.adapters.issuer_financials import (
    ISSUER_DISTRIBUTORS,
    IssuerFinancialSource,
    issuer_font_dependency,
    issuer_font_profile,
    issuer_report_identity,
)
from quant_research.adapters.sec import (
    SEC_ISSUER_MANIFEST_MAX_FILINGS,
    SEC_PUBLIC_OBSERVED_BASIS,
    SecCompanyFactsSource,
    SecCurrentFilingsError,
    SecIssuerFiling,
    SecIssuerFilingManifest,
    indexed_submission_filing,
    issuer_filing_manifest,
    reconciled_sec_acceptance_clock,
    sec_acceptance_header_source_failure,
    sec_submission_header,
)
from quant_research.config import Settings, get_settings
from quant_research.db.models import (
    DeadLetter,
    Document,
    FundamentalSnapshot,
    PortfolioPosition,
    PortfolioSnapshot,
    Security,
    WorkflowRun,
)
from quant_research.db.session import SessionLocal
from quant_research.domain.source_schemas import NormalizedDocument, RawDocument
from quant_research.orchestration.market_refresh_assets import eligibility_security_map
from quant_research.orchestration.source_assets import pending_fundamental_securities
from quant_research.orchestration.support import (
    daily_research_result,
    ensure_infrastructure,
    ensure_source,
    retry_attempts,
)
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.companyfacts.cash_presentation import (
    primary_cash_reconciliation_accession,
    primary_cash_reconciliation_candidate,
)
from quant_research.processing.companyfacts.debt import primary_debt_reconciliation_candidate
from quant_research.processing.companyfacts.normalization import (
    primary_financial_reconciliation_accessions,
)
from quant_research.processing.normalization_memo import normalization_memo, normalize_once
from quant_research.processing.normalize import PdfFontDependency, normalize_document
from quant_research.processing.reviewed_images import (
    ReviewedImageDependency,
    reviewed_image_profile,
)
from quant_research.processing.share_basis import SHARE_ACTIONS_CONTRACT, share_action_symbols
from quant_research.services.filing_inventory_renewal import (
    persist_inventory_renewal,
    unchanged_filing_inventory,
)
from quant_research.services.fundamentals import (
    build_capital_structure,
    fundamental_decision_metrics,
    latest_fundamental_snapshot,
    liquid_fundamental_securities,
    persist_fundamentals,
    reconcile_stale_capital_structures,
    refresh_cached_market_caps,
    roll_forward_share_action_coverage,
)
from quant_research.services.issuer_financial_sources import (
    retained_font_dependency,
    retained_issuer_report,
    retained_source_raw,
)
from quant_research.services.market_calendar import (
    AFTER_CLOSE_REFRESH_TIME,
    NEW_YORK,
    REGULAR_SESSION_OPEN_TIME,
    is_us_equity_session,
    latest_completed_us_equity_session,
)
from quant_research.services.market_data import _canonical_prices_for_ids
from quant_research.services.operations import tracked_workflow
from quant_research.services.research_recovery import (
    SOURCE_POLICY_SCOPE_CONTRACT,
    held_action_coverage_due_ids,
    new_primary_filing_due_ids,
    policy_deferred_receipts,
    research_filing_coverage_due_ids,
    research_session_from_context,
    research_source_security_ids,
    valid_policy_deferrals,
)
from quant_research.services.reviewed_image_sources import retained_image_dependency
from quant_research.services.sec_event_terms import (
    associated_earnings_filing,
    associated_earnings_source,
    financial_supplement_filings,
    referenced_event_filings,
)
from quant_research.services.sec_filing_components import retained_component_filings
from quant_research.services.sec_filing_evidence import (
    FilingDocuments,
    issuer_filing_manifest_hash,
    persist_issuer_filing_manifest,
    persist_supplementary_filing,
    retained_indexed_filing,
    retained_issuer_filing_evidence,
)
from quant_research.services.source_registry import ConfiguredSource, load_source_registry
from quant_research.services.universe import (
    EligibilityUniverseSummary,
    capture_security_eligibility,
    eligibility_snapshots_at,
    sector_from_sic,
    summarize_security_eligibility,
)
from quant_research.storage import _object_digest


def _action_clock(value: Any) -> datetime:
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("unknown_action_clock")
    return stamp.astimezone(UTC)


def _share_action_row(row: dict[str, Any], reference: str, retrieved: datetime) -> dict[str, Any]:
    return {
        "id": row["action_id"],
        "type": row["action_type"],
        **{key: row[key] for key in ("initiating_symbol", "target_symbol", "currency")},
        **{key: str(row[key]) for key in ("effective_date", "process_date", "cash")},
        **{
            key: str(row[key]) if row[key] is not None else None
            for key in ("payable_date", "new_rate", "old_rate", "rate")
        },
        **({"record_date": str(row["record_date"])} if row["record_date"] else {}),
        "retrieved_at": retrieved.isoformat(),
        "source_reference": f"{reference}#{row['action_id']}",
    }


def _retained_action_rows(
    raw: bytes, coverage: dict[str, Any], *, deadline: float | None
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    reference = coverage["source_reference"]
    if len(raw) > 100_000_000 or sha256(raw).hexdigest() != _object_digest(reference):
        raise ValueError("action_source_corruption")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or set(payload) != {"start", "end", "actions"}:
        raise ValueError("malformed_action_envelope")
    if any(payload[key] != coverage[key] for key in ("start", "end")):
        raise ValueError("wrong_action_window")
    start, end = date.fromisoformat(payload["start"]), date.fromisoformat(payload["end"])
    rows = payload["actions"]
    if not isinstance(rows, list) or len(rows) > MAX_ALPACA_CORPORATE_ACTIONS:
        raise ValueError("malformed_action_ledger")
    observed = _action_clock(coverage["observed_at"])
    basis = coverage.get("action_retrieved_at_basis")
    allowed = coverage.get("action_original_retrieval_ids")
    if (basis is None and allowed is not None) or (
        basis is not None
        and (
            basis != "original_receipt_or_complete_ledger_observation_upper_bound"
            or not isinstance(allowed, list)
            or any(not isinstance(identity, str) or not identity for identity in allowed)
            or len(set(allowed)) != len(allowed)
        )
    ):
        raise ValueError("invalid_action_clock_basis")
    original_ids = set(cast(list[str], allowed)) if basis is not None else None
    known = coverage.get("actions", [])
    if not isinstance(known, list):
        raise ValueError("malformed_action_receipt")
    known_times: dict[str, datetime] = {}
    receipt_ids: set[str] = set()
    for item in known:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise ValueError("malformed_action_receipt")
        identity = item["id"]
        retrieved = _action_clock(item["retrieved_at"])
        if (
            identity in receipt_ids
            or retrieved > observed
            or item.get("source_reference") != f"{reference}#{identity}"
        ):
            raise ValueError("invalid_action_receipt_clock")
        receipt_ids.add(identity)
        if original_ids is None or identity in original_ids:
            known_times[identity] = retrieved
        elif retrieved != observed:
            raise ValueError("changed_action_availability_bound")
    expected = {field.name for field in fields(AlpacaCorporateAction)} - {"retrieved_at"}
    seen: set[str] = set()
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for position, row in enumerate(rows):
        if deadline is not None and position % 1024 == 0 and monotonic() >= deadline:
            raise TimeoutError("action_reconstruction_deadline")
        if not isinstance(row, dict) or set(row) != expected:
            raise ValueError("malformed_action_row")
        for key in ("action_id", "action_type", "initiating_symbol"):
            if not isinstance(row[key], str) or not row[key].strip():
                raise ValueError("missing_action_identity")
        identity = row["action_id"]
        if identity in seen:
            raise ValueError("duplicate_action_identity")
        seen.add(identity)
        for key in ("target_symbol", "initiating_cusip", "target_cusip", "currency"):
            if row[key] is not None and (not isinstance(row[key], str) or not row[key].strip()):
                raise ValueError("malformed_action_string")
        for key in (
            "process_date",
            "effective_date",
            "declaration_date",
            "payable_date",
            "record_date",
        ):
            if row[key] is not None:
                date.fromisoformat(row[key])
            elif key in {"process_date", "effective_date"}:
                raise ValueError("missing_action_date")
        if not start <= date.fromisoformat(row["process_date"]) <= end:
            raise ValueError("outside_action_process_window")
        for key in ("cash", "rate", "old_rate", "new_rate"):
            if row[key] is None and key != "cash":
                continue
            if not isinstance(row[key], str) or not Decimal(row[key]).is_finite():
                raise ValueError("invalid_action_amount")
        action = _share_action_row(row, reference, known_times.get(identity, observed))
        for symbol in share_action_symbols(
            row["action_type"], row["initiating_symbol"], row["target_symbol"]
        ):
            by_symbol.setdefault(symbol, []).append(action)
    if receipt_ids - seen or (original_ids or set()) - seen:
        raise ValueError("incomplete_action_reconstruction")
    if deadline is not None and monotonic() >= deadline:
        raise TimeoutError("action_reconstruction_deadline")
    return {key: value for key, value in coverage.items() if key != "actions"} | {
        "action_retrieved_at_basis": "original_receipt_or_complete_ledger_observation_upper_bound",
        "action_original_retrieval_ids": sorted(known_times),
    }, by_symbol


def retained_share_action_coverage(
    session: Session,
    store: Any,
    securities: list[Security],
    *,
    start: date,
    end: date,
    as_of: datetime,
    deadline: float | None = None,
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]] | None:
    """Reuse one authenticated original in an unchanged, known off-session price context."""
    try:
        cutoff = _action_clock(as_of)
        if (
            not securities
            or end != cutoff.date()
            or start > end
            or (deadline is not None and monotonic() >= deadline)
        ):
            return None
        receipt = FundamentalSnapshot.metrics["share_actions_coverage"]
        row = session.execute(
            select(receipt, FundamentalSnapshot.as_of, FundamentalSnapshot.created_at)
            .where(
                FundamentalSnapshot.as_of >= datetime.combine(end, time.min, tzinfo=UTC),
                FundamentalSnapshot.as_of <= cutoff,
                receipt["complete"].as_string().cast(String).in_(("true", "1")),
            )
            .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
            .limit(1)
        ).first()
        if row is None or not isinstance(row[0], dict):
            return None
        coverage = {key: value for key, value in row[0].items() if key != "actions"}
        observed = _action_clock(coverage["observed_at"])
        if not observed <= _action_clock(row[1]) <= _action_clock(row[2]) <= cutoff:
            return None
        exact = {
            "contract": SHARE_ACTIONS_CONTRACT,
            "complete": True,
            "query_date_basis": "provider_process_date",
            "coverage_scope": "complete_provider_pagination_snapshot",
            "source": "alpaca_corporate_actions",
            "availability_basis": "observed",
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
        reference = coverage.get("source_reference")
        if (
            observed.date() != end
            or any(coverage.get(key) != value for key, value in exact.items())
            or row[0].get("complete") is not True
            or not isinstance(reference, str)
            or not reference.startswith("alpaca_corporate_actions/")
            or not _object_digest(reference)
            or reference.rsplit("/", 1)[-1].partition("-")[2] != f"{start}:{end}"
            or latest_completed_us_equity_session(observed)
            != latest_completed_us_equity_session(cutoff)
        ):
            return None
        for stamp in (observed, cutoff):
            local = stamp.astimezone(NEW_YORK)
            if (
                is_us_equity_session(local.date())
                and REGULAR_SESSION_OPEN_TIME <= local.time() < AFTER_CLOSE_REFRESH_TIME
            ):
                return None
        originals = eligibility_snapshots_at(
            session, [item.id for item in securities], as_of=observed
        )
        for security in securities:
            prior = originals.get(security.id)
            if (
                prior is None
                or not _action_clock(prior.captured_at)
                <= _action_clock(prior.created_at)
                <= observed
                or prior.eligibility_price is None
                or not prior.eligibility_price.is_finite()
                or prior.eligibility_price <= 0
                or not prior.liquidity_feed
                or security.eligibility_price != prior.eligibility_price
                or security.liquidity_feed != prior.liquidity_feed
                or _action_clock(security.eligibility_price_as_of)
                != _action_clock(prior.eligibility_price_as_of)
                or _action_clock(prior.eligibility_price_as_of) > observed
            ):
                return None
        canonical = _canonical_prices_for_ids(
            session,
            [item.id for item in securities],
            minimum_timestamp=min(
                _action_clock(prior.eligibility_price_as_of) for prior in originals.values()
            ),
        )
        for security in securities:
            prior = originals[security.id]
            price = canonical.get(security.id)
            if (
                price is None
                or price.timestamp > observed
                or price.close != prior.eligibility_price
                or price.feed != prior.liquidity_feed
                or price.timestamp != _action_clock(prior.eligibility_price_as_of)
                or security.last_price != price.close
                or _action_clock(security.market_data_as_of) != price.timestamp
            ):
                return None
        remaining = 10.0 if deadline is None else min(10.0, deadline - monotonic())
        if remaining <= 0:
            return None
        raw = store.get_immutable_for_decision(
            reference, maximum_bytes=100_000_000, timeout_seconds=remaining
        )
        return _retained_action_rows(raw, row[0], deadline=deadline)
    except (KeyError, TypeError, ValueError, InvalidOperation, OSError):
        return None


def _filing_failure_priority(error: BaseException) -> int:
    """Keep genuine failures actionable and unfinished work ahead of known evidence gaps."""
    return (
        {
            "filing_public_availability_unresolved": 3,
            "filing_text_extraction_unavailable": 2,
            "filing_supplementary_size_limit": 2,
            "filing_acquisition_pending": 1,
            "filing_public_observation_after_cutoff": 1,
        }.get(error.code, 0)
        if isinstance(error, SecCurrentFilingsError)
        else 0
    )


def _deferred_filing_reason(reason: object) -> bool:
    return isinstance(reason, str) and all(
        part.strip().startswith(
            (
                "filing_public_availability_unresolved:",
                "filing_text_extraction_unavailable:",
                "filing_supplementary_size_limit:",
            )
        )
        for part in reason.split(";")
    )


def _record_fundamental_failure(
    session: Session,
    security: Security,
    error: BaseException,
    *,
    job_name: str = "daily_companyfacts_filing_manifest",
) -> None:
    external_id = str(security.id) if job_name.endswith("_filing_manifest") else security.cik
    failure = session.scalar(
        select(DeadLetter).where(
            DeadLetter.job_name == job_name,
            DeadLetter.external_id == external_id,
            DeadLetter.resolved_at.is_(None),
        )
    )
    if failure is None:
        failure = DeadLetter(
            job_name=job_name,
            external_id=external_id,
            payload={"ticker": security.ticker, "cik": security.cik},
            attempt_count=1,
        )
        session.add(failure)
    else:
        failure.attempt_count += 1
    failure.exception_type = type(error).__name__
    failure.exception_message = str(error)[:2000]


async def fetch_share_action_coverage(
    source: AlpacaMarketDataSource, store: Any, *, start: date, end: date
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """Fetch one complete bounded ledger for every issuer, retaining its immutable source."""

    actions = await source.get_corporate_actions(start, end)
    observed_at = datetime.now(UTC)
    raw = json.dumps(
        {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "actions": [
                {key: value for key, value in asdict(item).items() if key != "retrieved_at"}
                for item in actions
            ],
        },
        default=str,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    reference = store.put_immutable("alpaca_corporate_actions", f"{start}:{end}", raw)
    coverage = {
        "contract": SHARE_ACTIONS_CONTRACT,
        "complete": True,
        "query_date_basis": "provider_process_date",
        "coverage_scope": "complete_provider_pagination_snapshot",
        "source": "alpaca_corporate_actions",
        "source_reference": reference,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "observed_at": observed_at.isoformat(),
        "availability_basis": "observed",
    }
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for item in actions:
        action = _share_action_row(vars(item), reference, item.retrieved_at)
        for symbol in share_action_symbols(
            item.action_type, item.initiating_symbol, item.target_symbol
        ):
            by_symbol.setdefault(symbol, []).append(action)
    return coverage, by_symbol


_Documents = MutableMapping[str, RawDocument | BaseException]
_IssuerFetchResult = tuple[
    dict[str, object] | BaseException,
    SecIssuerFilingManifest | BaseException | None,
    _Documents,
    _Documents,
    _Documents,
]


def _requested_retry_ids(context: AssetExecutionContext) -> list[str]:
    """Parse a targeted retry: at most 40 unique security IDs, in bounded non-force runs only."""
    retry_tag = context.run.tags.get("contextual/retry_fundamental_security_ids")
    requested_retry_ids: list[str] = []
    if retry_tag is not None:
        if (
            context.run.tags.get("contextual/bounded_fundamental_refresh") != "true"
            or context.run.tags.get("contextual/force_fundamental_refresh") == "true"
        ):
            raise ValueError("targeted fundamental retry requires bounded non-force mode")
        try:
            requested_retry_ids = list(
                dict.fromkeys(str(UUID(value.strip())) for value in retry_tag.split(","))
            )
        except (ValueError, AttributeError) as invalid_tag:
            raise ValueError(
                "targeted fundamental retry requires comma-separated UUIDs"
            ) from invalid_tag
    if len(requested_retry_ids) > 40:
        raise ValueError("targeted fundamental retry exceeds the 40-security batch limit")
    return requested_retry_ids


@dataclass(eq=False)
class _RefreshPass:
    """One refresh pass: its sources, backlog queues, checkpoint and counters."""

    context: AssetExecutionContext
    session: Session
    store: Any
    settings: Settings
    registry: dict[str, ConfiguredSource]
    facts_source: SecCompanyFactsSource
    active: list[Security]
    active_ids: set[str]
    requested_retry_ids: list[str]
    pass_started: float
    bounded: bool
    force_refresh: bool
    context_run_id: str | None
    source_fetch_failures: list[str] = field(default_factory=list)
    incomplete_filing_evidence: list[str] = field(default_factory=list)
    earnings_discovery_receipts: list[dict[str, Any]] = field(default_factory=list)
    bootstrap_submissions: dict[UUID, tuple[str, datetime]] = field(default_factory=dict)
    classified: int = 0
    data_host_unavailable: bool = False
    # Backlog selection.
    policy_receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending: list[Security] = field(default_factory=list)
    manifest_retry_security_ids: set[str | None] = field(default_factory=set)
    evidence_security_ids: set[UUID] = field(default_factory=set)
    new_filing_ids: set[UUID] = field(default_factory=set)
    held_security_ids: set[UUID] = field(default_factory=set)
    coverage_due_ids: set[UUID] = field(default_factory=set)
    refresh_targets: list[Security] = field(default_factory=list)
    pending_selected: list[str] = field(default_factory=list)
    remaining_ids: list[str] = field(default_factory=list)
    failed_ids: set[str] = field(default_factory=set)
    completed_ids: set[str] = field(default_factory=set)
    retry_order: list[str] = field(default_factory=list)
    retry_set: set[str] = field(default_factory=set)
    fresh_priority_ids: set[str] = field(default_factory=set)
    deferred_clock_ids: set[str] = field(default_factory=set)
    deferred_text_ids: set[str] = field(default_factory=set)
    deferred_size_ids: set[str] = field(default_factory=set)
    text_limitation_ids: set[str] = field(default_factory=set)
    size_limitation_ids: set[str] = field(default_factory=set)
    unavailable_companyfacts_ids: set[str] = field(default_factory=set)
    retry_first_next: bool = False
    priority_first_next: bool = True
    # Per-issuer fetch outcomes, consumed by the persist step.
    renewed_inventories: dict[UUID, tuple[FundamentalSnapshot, dict[str, Any], dict[str, Any]]] = (
        field(default_factory=dict)
    )
    # Why an unchanged inventory could not renew across sessions (full path taken).
    inventory_renewal_refusals: dict[str, int] = field(default_factory=dict)
    proposed_deferrals: dict[UUID, dict[str, Any]] = field(default_factory=dict)
    classification_changes: set[UUID] = field(default_factory=set)
    # Market inputs.
    action_coverage: dict[str, Any] = field(default_factory=dict)
    actions_by_symbol: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    market_caps_refreshed: int = 0
    eligibility_after_market_caps: EligibilityUniverseSummary | None = None
    share_action_rollforward: dict[str, Any] = field(default_factory=dict)
    capital_reconciliation: dict[str, Any] = field(default_factory=dict)
    # Counters. Phase timings make per-issuer cost observable; they never affect selection.
    facts_count: int = 0
    phase_seconds: dict[str, float] = field(
        default_factory=lambda: {"fetch": 0.0, "persist": 0.0, "loop": 0.0}
    )
    inventory_renewals: int = 0
    # Of those, renewals that appended a cross-session successor row.
    inventory_successors: int = 0
    changed_facts_count: int = 0

    @property
    def requested_retry_set(self) -> set[str]:
        return set(self.requested_retry_ids)

    @property
    def deadline(self) -> float | None:
        return self.pass_started + 750 if self.bounded else None

    def budget_spent(self) -> bool:
        """A bounded pass starts no new work after 750 seconds."""
        return self.bounded and monotonic() - self.pass_started >= 750

    @property
    def backlog_remaining(self) -> bool:
        return bool(
            self.pending_selected
            or self.remaining_ids
            or self.failed_ids
            or self.source_fetch_failures
        )

    def checkpoint_metrics(self) -> dict[str, Any]:
        scope: dict[str, Any] = {
            "policy_deferred_receipts": self.policy_receipts,
            "policy_deferred": len(self.policy_receipts),
        }
        if not self.bounded:
            return scope
        return {
            **scope,
            "retry_first_next": self.retry_first_next,
            "priority_first_next": self.priority_first_next,
            "remaining_security_ids": list(
                dict.fromkeys(self.pending_selected + self.remaining_ids)
            ),
            "completed_security_ids": sorted(self.completed_ids),
            "retry_security_ids": [
                identity for identity in self.retry_order if identity in self.failed_ids
            ]
            + sorted(self.failed_ids - set(self.retry_order)),
            "backlog_remaining": self.backlog_remaining,
        }

    def save_checkpoint(self) -> None:
        if not self.bounded or self.context_run_id is None:
            return
        self.session.execute(
            update(WorkflowRun)
            .where(
                WorkflowRun.workflow_name == "daily_fundamental_refresh",
                WorkflowRun.orchestrator_run_id == self.context_run_id,
                WorkflowRun.status == "running",
            )
            .values(
                metrics=daily_research_result(
                    self.context,
                    {
                        "status": "blocked_fundamental_backlog",
                        "checkpoint_as_of": datetime.now(UTC).isoformat(),
                        "requested_retry_security_ids": self.requested_retry_ids,
                        "unavailable_companyfacts_security_ids": sorted(
                            self.unavailable_companyfacts_ids
                        ),
                        **self.checkpoint_metrics(),
                    },
                )
            )
        )

    async def fetch_filing(self, fetch: Awaitable[RawDocument], accession: str) -> RawDocument:
        try:
            async with asyncio.timeout(
                max(0, self.pass_started + 750 - monotonic()) if self.bounded else None
            ) as deadline:
                return await fetch
        except TimeoutError:
            if deadline.expired():
                raise SecCurrentFilingsError("filing_acquisition_pending", accession) from None
            raise


@asset(
    group_name="reference",
    deps=["after_close_market_refresh"],
    description="Refresh SEC Companyfacts and common-equity bridges for liquid securities.",
)
@tracked_workflow("daily_fundamental_refresh")
def daily_fundamental_refresh(context: AssetExecutionContext) -> dict[str, Any]:
    pass_started = monotonic()
    requested_retry_ids = _requested_retry_ids(context)
    settings = get_settings()
    if not settings.sec_user_agent:
        return daily_research_result(
            context, {"status": "blocked_missing_sec_user_agent", "facts": 0}
        )
    keys = settings.market_data_keys
    if keys is None:
        return daily_research_result(
            context, {"status": "blocked_missing_alpaca_credentials", "facts": 0}
        )
    registry = load_source_registry(settings.sources_config_path)
    sec_config = registry.get("sec_edgar")
    facts_source = SecCompanyFactsSource(
        settings.sec_user_agent,
        settings.sec_requests_per_second,
        retry_attempts=retry_attempts(sec_config),
        filing_body_maximum_response_bytes=100_000_000,
        complete_submission_maximum_response_bytes=200_000_000,
    )
    classification_source = SecCompanyFactsSource(
        settings.sec_user_agent,
        settings.sec_requests_per_second,
        retry_attempts=retry_attempts(sec_config),
    )
    today = datetime.now(UTC).date()
    with SessionLocal() as session:
        active = liquid_fundamental_securities(session)
        active_ids = {str(security.id) for security in active}
        if set(requested_retry_ids) - active_ids:
            raise ValueError(
                "targeted fundamental retry contains unknown or ineligible security IDs"
            )
        store = ensure_infrastructure()
        if not active:
            return daily_research_result(
                context, {"status": "blocked_no_liquid_securities", "facts": 0}
            )
        refresh = _RefreshPass(
            context=context,
            session=session,
            store=store,
            settings=settings,
            registry=registry,
            facts_source=facts_source,
            active=active,
            active_ids=active_ids,
            requested_retry_ids=requested_retry_ids,
            pass_started=pass_started,
            bounded=context.run.tags.get("contextual/bounded_fundamental_refresh") == "true",
            force_refresh=context.run.tags.get("contextual/force_fundamental_refresh") == "true",
            context_run_id=getattr(context.run, "run_id", None),
        )
        _classify_sectors(refresh, classification_source)
        _select_refresh_targets(refresh, today)
        market_source = AlpacaMarketDataSource(
            *keys,
            retry_attempts=retry_attempts(registry.get("alpaca_basic")),
        )
        with asyncio.Runner() as runner:
            _refresh_market_inputs(refresh, runner, market_source, today)
            refresh.pending_selected = [str(security.id) for security in refresh.refresh_targets]
            refresh.save_checkpoint()
            session.commit()
            loop_started = monotonic()
            for security in refresh.refresh_targets:
                refresh.phase_seconds["loop"] = monotonic() - loop_started
                if refresh.data_host_unavailable or refresh.budget_spent():
                    break
                if not _refresh_issuer(refresh, runner, security):
                    break
            runner.run(facts_source.client.close())
        if refresh.source_fetch_failures and not refresh.bounded:
            sample = ", ".join(refresh.source_fetch_failures[:5])
            raise RuntimeError(
                "SEC fundamental refresh is incomplete; successful batches were checkpointed "
                f"and the recovery sensor will retry {len(refresh.source_fetch_failures)} failed "
                f"fetches ({sample})"
            )
        output = _pass_output(refresh)
        context.add_output_metadata(output)
        return output


def _classify_sectors(refresh: _RefreshPass, classification_source: SecCompanyFactsSource) -> None:
    """Classify unsectored issuers from SEC submissions, keeping each receipt for reuse."""
    session, store = refresh.session, refresh.store
    requested_retry_set = refresh.requested_retry_set
    classification_pending = [
        security
        for security in refresh.active
        if security.sector is None
        and (not requested_retry_set or str(security.id) in requested_retry_set)
    ]

    async def fetch_classifications(
        batch: list[Security],
    ) -> list[tuple[Security, dict[str, object] | BaseException]]:
        results = await asyncio.gather(
            *(classification_source.get_submissions(security.cik or "") for security in batch),
            return_exceptions=True,
        )
        return list(zip(batch, results, strict=True))

    with asyncio.Runner() as runner:
        for offset in range(0, len(classification_pending), 40):
            classification_results = runner.run(
                fetch_classifications(classification_pending[offset : offset + 40])
            )
            for security, fetched in classification_results:
                if isinstance(fetched, BaseException):
                    refresh.source_fetch_failures.append(
                        f"classification:{security.ticker}:{type(fetched).__name__}"
                    )
                    continue
                sic = fetched.get("sic")
                security.sector = sector_from_sic(
                    sic if isinstance(sic, (str, int)) else None,
                    str(fetched.get("sicDescription") or ""),
                )
                if security.sector:
                    refresh.classified += 1
                capture_security_eligibility(
                    session,
                    security,
                    captured_at=datetime.now(UTC),
                    reuse_identical=True,
                )
                if security.cik:
                    key = store.put_immutable(
                        "sec_submissions",
                        security.cik,
                        json.dumps(fetched, separators=(",", ":")).encode(),
                    )
                    refresh.bootstrap_submissions[security.id] = (key, datetime.now(UTC))
            session.commit()
            if refresh.bounded and all(
                isinstance(result, ProviderHostResolutionError)
                for _, result in classification_results
            ):
                refresh.data_host_unavailable = True
                break
        runner.run(classification_source.client.close())


def _held_security_ids(session: Session) -> set[UUID]:
    """Securities held in the latest authoritative Alpaca paper snapshot."""
    portfolio_id = session.scalar(
        select(PortfolioSnapshot.id)
        .where(
            PortfolioSnapshot.source_metadata["source"].as_string() == "alpaca_paper",
            PortfolioSnapshot.source_metadata["authoritative"].as_boolean().is_(True),
        )
        .order_by(PortfolioSnapshot.as_of.desc())
        .limit(1)
    )
    return (
        set(
            session.scalars(
                select(PortfolioPosition.security_id).where(
                    PortfolioPosition.portfolio_snapshot_id == portfolio_id,
                    PortfolioPosition.quantity != 0,
                )
            )
        )
        if portfolio_id is not None
        else set()
    )


def _select_refresh_targets(refresh: _RefreshPass, today: date) -> None:
    """Pick due issuers, research evidence, holdings and manifest retries; bound the batch."""
    session = refresh.session
    requested_retry_set = refresh.requested_retry_set
    policy_receipts = (
        {}
        if refresh.force_refresh
        else policy_deferred_receipts(
            session, datetime.now(UTC), exclude_run_id=refresh.context_run_id
        )
    )
    refresh.policy_receipts = {
        identity: receipt
        for identity, receipt in policy_receipts.items()
        if identity in refresh.active_ids and identity not in requested_retry_set
    }
    source_active = [
        security for security in refresh.active if str(security.id) not in refresh.policy_receipts
    ]
    refresh.pending = pending_fundamental_securities(
        session, source_active, today=today, force=refresh.force_refresh
    )
    refresh.manifest_retry_security_ids = set(
        session.scalars(
            select(DeadLetter.external_id).where(
                DeadLetter.job_name == "daily_companyfacts_filing_manifest",
                DeadLetter.resolved_at.is_(None),
            )
        )
    )
    evidence_security_ids = research_source_security_ids(session)
    evidence_security_ids.update(UUID(identity) for identity in refresh.requested_retry_ids)
    refresh.new_filing_ids = new_primary_filing_due_ids(session, datetime.now(UTC)) - {
        UUID(identity) for identity in refresh.policy_receipts
    }
    evidence_security_ids |= refresh.new_filing_ids
    refresh.evidence_security_ids = evidence_security_ids
    refresh.held_security_ids = _held_security_ids(session)
    refresh.coverage_due_ids = research_filing_coverage_due_ids(
        session,
        datetime.now(UTC),
        security_ids=refresh.evidence_security_ids | refresh.held_security_ids,
    )
    pending_ids = {security.id for security in refresh.pending}
    refresh.refresh_targets = refresh.pending + [
        security
        for security in source_active
        if (
            security.id in refresh.evidence_security_ids | refresh.held_security_ids
            or str(security.id) in refresh.manifest_retry_security_ids
        )
        and security.id not in pending_ids
    ]
    if refresh.bounded:
        _select_bounded_batch(refresh)


def _previous_checkpoint_run(refresh: _RefreshPass) -> WorkflowRun | None:
    """The latest earlier run of this research session that finished or checkpointed."""
    context_run_id = refresh.context_run_id
    return refresh.session.scalar(
        select(WorkflowRun)
        .where(
            WorkflowRun.workflow_name == "daily_fundamental_refresh",
            or_(
                WorkflowRun.finished_at.is_not(None),
                WorkflowRun.metrics["checkpoint_as_of"].as_string().is_not(None),
            ),
            or_(
                WorkflowRun.orchestrator_run_id.is_(None),
                WorkflowRun.orchestrator_run_id != context_run_id,
            )
            if context_run_id
            else true(),
            WorkflowRun.metrics["research_session"].as_string()
            == research_session_from_context(refresh.context).isoformat(),
        )
        .order_by(WorkflowRun.started_at.desc())
        .limit(1)
    )


def _current_version_proofs(
    refresh: _RefreshPass, version_check_ids: set[str], checkpoint_at: datetime | None
) -> tuple[set[str], dict[str, tuple[object, bool]]]:
    """Issuers whose latest snapshot is at the current calculation version, and incomplete ones.

    Each incomplete proof carries its manifest's reason and whether it predates the checkpoint.
    """
    latest_snapshot = (
        select(FundamentalSnapshot.id)
        .where(FundamentalSnapshot.security_id == Security.id)
        .order_by(FundamentalSnapshot.as_of.desc(), FundamentalSnapshot.id.desc())
        .limit(1)
        .correlate(Security)
        .scalar_subquery()
    )
    current_rows = refresh.session.execute(
        select(
            Security.id,
            FundamentalSnapshot.metrics["sec_filing_evidence_manifest"]["complete"].as_boolean(),
            FundamentalSnapshot.metrics["sec_filing_evidence_manifest"][
                "incomplete_reason"
            ].as_string(),
            (FundamentalSnapshot.as_of <= checkpoint_at)
            & (FundamentalSnapshot.created_at <= checkpoint_at)
            if checkpoint_at is not None
            else false(),
        )
        .join(FundamentalSnapshot, FundamentalSnapshot.id == latest_snapshot)
        .where(
            Security.id.in_(UUID(value) for value in version_check_ids & refresh.active_ids),
            FundamentalSnapshot.calculation_version == COMPANYFACTS_CALCULATION_VERSION,
            FundamentalSnapshot.as_of <= datetime.now(UTC),
        )
    ).all()
    current_version_ids = {str(identity) for identity, _, _, _ in current_rows}
    incomplete_proofs = {
        str(identity): (reason, predates_checkpoint)
        for identity, complete, reason, predates_checkpoint in current_rows
        if complete is False
    }
    return current_version_ids, incomplete_proofs


def _defer_known_filing_limitations(
    refresh: _RefreshPass,
    incomplete_ids: set[str],
    incomplete_proofs: dict[str, tuple[object, bool]],
    checkpoint_at: datetime | None,
) -> None:
    """Defer completed issuers whose open incident is a known evidence gap, not a failure."""
    for identity, message in refresh.session.execute(
        select(DeadLetter.external_id, DeadLetter.exception_message).where(
            DeadLetter.job_name == "daily_companyfacts_filing_manifest",
            DeadLetter.external_id.in_(refresh.completed_ids),
            DeadLetter.resolved_at.is_(None),
            DeadLetter.exception_type == "SecCurrentFilingsError",
            or_(
                DeadLetter.exception_message.startswith("filing_public_availability_unresolved:"),
                DeadLetter.exception_message.startswith("filing_text_extraction_unavailable:"),
                DeadLetter.exception_message.startswith("filing_supplementary_size_limit:"),
            ),
            DeadLetter.created_at <= checkpoint_at,
        )
    ):
        if identity in incomplete_ids:
            reason, predates_checkpoint = incomplete_proofs[identity]
            accession = r"[0-9]{10}-[0-9]{2}-[0-9]{6}"
            # Empty-text manifests retain their typed incident's exact source scope.
            if (
                not message.startswith("filing_text_extraction_unavailable:")
                or not isinstance(reason, str)
                or re.fullmatch(rf"unresolved_filings:{accession}(?:,{accession})*", reason) is None
                or set(reason.removeprefix("unresolved_filings:").split(","))
                != set(re.findall(accession, message))
                or not predates_checkpoint
            ):
                continue
        if message.startswith("filing_text_extraction_unavailable:"):
            if not refresh.force_refresh:
                refresh.deferred_text_ids.add(identity)
        elif message.startswith("filing_supplementary_size_limit:"):
            if not refresh.force_refresh:
                refresh.deferred_size_ids.add(identity)
        else:
            refresh.deferred_clock_ids.add(identity)


def _select_bounded_batch(refresh: _RefreshPass) -> None:
    """Resume this session's checkpoint: drop completed and deferred work, then queue a batch."""
    session, force_refresh = refresh.session, refresh.force_refresh
    previous = _previous_checkpoint_run(refresh)
    checkpoint = previous.metrics if previous else {}
    refresh.retry_first_next = checkpoint.get("retry_first_next") is True
    refresh.priority_first_next = checkpoint.get("priority_first_next") is not False
    checkpoint_at = (
        previous.finished_at or datetime.fromisoformat(checkpoint["checkpoint_as_of"])
        if previous is not None
        else None
    )
    active_by_id = {str(security.id): security for security in refresh.active}
    if not force_refresh:
        unavailable_companyfacts_ids = (
            set(checkpoint.get("unavailable_companyfacts_security_ids", [])) & active_by_id.keys()
        )
        if unavailable_companyfacts_ids:
            unavailable_companyfacts_ids -= {
                str(identity)
                for identity in session.scalars(
                    select(FundamentalSnapshot.security_id).where(
                        FundamentalSnapshot.security_id.in_(
                            UUID(identity) for identity in unavailable_companyfacts_ids
                        )
                    )
                )
            }
        refresh.unavailable_companyfacts_ids = unavailable_companyfacts_ids
    completed_ids = refresh.completed_ids
    completed_ids.update(checkpoint.get("completed_security_ids", []))
    priority_ids = refresh.evidence_security_ids | refresh.held_security_ids
    version_check_ids = completed_ids | {str(identity) for identity in priority_ids}
    current_version_ids: set[str] = set()
    incomplete_proofs: dict[str, tuple[object, bool]] = {}
    if version_check_ids:
        current_version_ids, incomplete_proofs = _current_version_proofs(
            refresh, version_check_ids, checkpoint_at
        )
    incomplete_ids = {
        identity
        for identity, (reason, _) in incomplete_proofs.items()
        if not _deferred_filing_reason(reason)
    }
    policy_receipts = refresh.policy_receipts
    completed_ids.update(policy_receipts)
    completed_ids.intersection_update(current_version_ids | policy_receipts.keys())
    completed_ids.difference_update(refresh.requested_retry_ids)
    refresh.unavailable_companyfacts_ids.difference_update(refresh.requested_retry_ids)
    held_coverage_due = held_action_coverage_due_ids(session, datetime.now(UTC))
    completed_ids.difference_update(
        str(identity)
        for identity in held_coverage_due | refresh.new_filing_ids | refresh.coverage_due_ids
    )
    if force_refresh and not checkpoint.get("backlog_remaining"):
        completed_ids.clear()
    if previous is not None and completed_ids:
        _defer_known_filing_limitations(refresh, incomplete_ids, incomplete_proofs, checkpoint_at)
    incomplete_ids.difference_update(
        refresh.deferred_clock_ids
        | refresh.deferred_text_ids
        | refresh.deferred_size_ids
        | policy_receipts.keys()
    )
    refresh.manifest_retry_security_ids.update(incomplete_ids)
    completed_ids.difference_update(incomplete_ids)
    refresh.refresh_targets.sort(key=lambda security: security.id not in priority_ids)
    carryover_ids: list[str] = []
    if not force_refresh and previous is None:
        carryover_ids = _carryover_ids(refresh)
    _queue_bounded_batch(
        refresh,
        checkpoint,
        active_by_id,
        carryover_ids=carryover_ids,
        priority_ids=priority_ids,
        current_version_ids=current_version_ids,
        held_coverage_due=held_coverage_due,
    )


def _carryover_ids(refresh: _RefreshPass) -> list[str]:
    """Unfinished due work from an earlier session's last checkpoint, in its order.

    Old unfinished work keeps its place; old completions confer no freshness.
    """
    prior_checkpoint = refresh.session.scalar(
        select(WorkflowRun.metrics)
        .where(
            WorkflowRun.workflow_name == "daily_fundamental_refresh",
            WorkflowRun.finished_at.is_not(None),
            WorkflowRun.metrics["research_session"].as_string()
            < research_session_from_context(refresh.context).isoformat(),
            WorkflowRun.metrics["remaining_security_ids"].as_string().is_not(None),
        )
        .order_by(WorkflowRun.started_at.desc())
        .limit(1)
    )
    if not prior_checkpoint:
        return []
    refresh.retry_first_next = prior_checkpoint.get("retry_first_next") is True
    refresh.priority_first_next = prior_checkpoint.get("priority_first_next") is not False
    due_ids = {str(security.id) for security in refresh.refresh_targets}
    return [
        identity
        for identity in prior_checkpoint.get("remaining_security_ids", [])
        if identity in due_ids
    ]


def _queue_bounded_batch(
    refresh: _RefreshPass,
    checkpoint: dict[str, Any],
    active_by_id: dict[str, Security],
    *,
    carryover_ids: list[str],
    priority_ids: set[UUID],
    current_version_ids: set[str],
    held_coverage_due: set[UUID],
) -> None:
    """Interleave retries and fresh work into a batch of at most 40, rotating which leads."""
    requested_retry_ids, force_refresh = refresh.requested_retry_ids, refresh.force_refresh
    policy_receipts = refresh.policy_receipts
    excluded = (
        refresh.deferred_clock_ids
        | refresh.deferred_text_ids
        | refresh.deferred_size_ids
        | refresh.unavailable_companyfacts_ids
        | policy_receipts.keys()
    )
    retry_ids = list(
        dict.fromkeys(
            [
                *requested_retry_ids,
                *checkpoint.get("retry_security_ids", []),
                *(
                    checkpoint.get("unavailable_companyfacts_security_ids", [])
                    if force_refresh
                    else []
                ),
                *sorted(
                    identity
                    for identity in refresh.manifest_retry_security_ids
                    if identity is not None
                ),
            ]
        )
    )
    retry_ids = [
        identity for identity in retry_ids if identity in active_by_id and identity not in excluded
    ]
    refresh.retry_set = set(retry_ids)
    # Checkpoint continuation, new due work and active source incidents each
    # retain ownership. Change-only snapshots must not replay completed work.
    fresh_ids = list(
        dict.fromkeys(
            [
                *(
                    str(security.id)
                    for security in refresh.refresh_targets
                    if security.id in held_coverage_due | refresh.new_filing_ids
                ),
                *carryover_ids,
                *checkpoint.get("remaining_security_ids", []),
                *(str(security.id) for security in refresh.refresh_targets),
            ]
        )
    )
    fresh_ids = [
        identity
        for identity in fresh_ids
        if identity in active_by_id
        and identity not in refresh.retry_set
        and identity not in refresh.completed_ids
        and identity not in refresh.unavailable_companyfacts_ids
        and identity not in policy_receipts
    ]
    # Version renewals regain priority; routine coverage renewals keep their place.
    refresh.fresh_priority_ids = (
        {str(identity) for identity in priority_ids} - current_version_ids
    ) | {str(identity) for identity in held_coverage_due | refresh.new_filing_ids}
    priority_fresh = [identity for identity in fresh_ids if identity in refresh.fresh_priority_ids]
    ordinary_fresh = [
        identity for identity in fresh_ids if identity not in refresh.fresh_priority_ids
    ]
    fresh_queues = (
        (priority_fresh, ordinary_fresh)
        if refresh.priority_first_next
        else (ordinary_fresh, priority_fresh)
    )
    fresh_ids = [identity for pair in zip_longest(*fresh_queues) for identity in pair if identity]
    retry_capacity = 8 if fresh_ids else 40
    due_retry_ids = {
        str(identity) for identity in held_coverage_due | refresh.evidence_security_ids
    }
    # Due holdings/research evidence may already be in the retry queue. Reserve
    # half its slots without starving ordinary retries or fresh issuers.
    urgent_retries = [identity for identity in retry_ids if identity in due_retry_ids][
        : retry_capacity // 2
    ]
    urgent_retry_set = set(urgent_retries)
    retry_ids = urgent_retries + [
        identity for identity in retry_ids if identity not in urgent_retry_set
    ]
    retry_batch = requested_retry_ids or retry_ids[:retry_capacity]
    fresh_batch = [] if requested_retry_ids else fresh_ids[: 40 - len(retry_batch)]
    refresh.remaining_ids = fresh_ids[len(fresh_batch) :]
    # Keep unattempted retries first, rotating recurring failures to the end.
    unattempted_retries = [identity for identity in retry_ids if identity not in retry_batch]
    refresh.retry_order = unattempted_retries + retry_batch
    refresh.failed_ids.update(unattempted_retries)
    # A slow issuer can consume the pass budget. Rotate the leading class
    # durably, so slot reservations also give each queue execution time.
    queues = (retry_batch, fresh_batch) if refresh.retry_first_next else (fresh_batch, retry_batch)
    selected_ids = requested_retry_ids or [
        identity for pair in zip_longest(*queues) for identity in pair if identity
    ]
    refresh.refresh_targets = [active_by_id[identity] for identity in selected_ids]


def _refresh_market_inputs(
    refresh: _RefreshPass,
    runner: asyncio.Runner,
    market_source: AlpacaMarketDataSource,
    today: date,
) -> None:
    """Load one share-action ledger, then reprice market caps and renew share and capital rows."""
    session, store, active = refresh.session, refresh.store, refresh.active
    try:
        retained_actions = (
            retained_share_action_coverage(
                session,
                store,
                active,
                start=today - timedelta(days=730),
                end=today,
                as_of=datetime.now(UTC),
                deadline=refresh.deadline,
            )
            if active and not refresh.force_refresh
            else None
        )
        refresh.action_coverage, refresh.actions_by_symbol = retained_actions or (
            runner.run(
                fetch_share_action_coverage(
                    market_source,
                    store,
                    start=today - timedelta(days=730),
                    end=today,
                )
            )
            if active
            else ({}, {})
        )
    finally:
        runner.run(market_source.client.close())
    requested_retry_set = refresh.requested_retry_set
    market_cap_targets = (
        [security for security in active if str(security.id) in requested_retry_set]
        if requested_retry_set
        else active
    )
    refresh.market_caps_refreshed = refresh_cached_market_caps(
        session,
        market_cap_targets,
        as_of=datetime.now(UTC),
        action_coverage=refresh.action_coverage,
        actions_by_symbol=refresh.actions_by_symbol,
    )
    session.commit()
    # Eligibility is only final once market caps are repriced at the new close; the
    # market refresh counts it earlier and sees the prior close's caps as stale.
    refresh.eligibility_after_market_caps = summarize_security_eligibility(
        list(
            eligibility_security_map(
                list(session.scalars(select(Security).where(Security.active_to.is_(None))))
            ).values()
        )
    )
    # The same complete ledger renews unchanged issuers' coverage past the new close,
    # so the share basis is not refused until each issuer's SEC refresh comes round.
    refresh.share_action_rollforward = roll_forward_share_action_coverage(
        session,
        market_cap_targets,
        as_of=datetime.now(UTC),
        action_coverage=refresh.action_coverage,
        actions_by_symbol=refresh.actions_by_symbol,
        deadline=refresh.deadline,
    )
    session.commit()
    # A persist whose capital build declined (e.g. no priced share basis then) left
    # an older ledger on the capital row; rebuild it like the per-issuer path does.
    refresh.capital_reconciliation = reconcile_stale_capital_structures(
        session, market_cap_targets, as_of=datetime.now(UTC)
    )
    session.commit()


def _refresh_issuer(refresh: _RefreshPass, runner: asyncio.Runner, security: Security) -> bool:
    """Fetch and persist one issuer, checkpointing around it. False stops the pass."""
    session, identity = refresh.session, str(security.id)
    # A hard death must rotate the attempted issuer, not replay it forever.
    if refresh.bounded and not refresh.requested_retry_ids:
        refresh.retry_first_next = identity not in refresh.retry_set
        if identity not in refresh.retry_set:
            refresh.priority_first_next = identity not in refresh.fresh_priority_ids
    refresh.pending_selected.remove(identity)
    refresh.failed_ids.add(identity)
    refresh.save_checkpoint()
    session.commit()
    refresh.failed_ids.discard(identity)
    # One issuer's fetch and persist share each document's normalization.
    with TemporaryFile() as filing_file, normalization_memo():
        issuer = _IssuerRefresh(refresh, security, filing_file)
        fetch_started = monotonic()
        # The runner's own context predates this issuer's normalization memo.
        fetched = runner.run(issuer.fetch(), context=copy_context())
        refresh.phase_seconds["fetch"] += monotonic() - fetch_started
        if security.id in refresh.proposed_deferrals:
            receipt = refresh.proposed_deferrals.pop(security.id)
            if valid_policy_deferrals(session, {identity: receipt}, datetime.now(UTC)):
                refresh.policy_receipts[identity] = receipt
                refresh.completed_ids.add(identity)
                refresh.failed_ids.discard(identity)
                refresh.save_checkpoint()
                session.commit()
                return True
            # A newly visible current consumer reopens the complete source path.
            fetched = runner.run(issuer.fetch(allow_policy_deferral=False), context=copy_context())
        companyfacts, manifest, filings, supplementary_filings, clock_headers = fetched
        if isinstance(companyfacts, BaseException):
            return issuer.record_companyfacts_failure(companyfacts)
        if security.id in refresh.renewed_inventories:
            issuer.persist_inventory_renewal()
            return True
        issuer.persist(companyfacts, manifest, filings, supplementary_filings, clock_headers)
    gc.collect()
    return True


def _authenticate_header_clock(
    security: Security,
    filing: SecIssuerFiling,
    header: RawDocument | BaseException,
    cutoff: datetime,
    *,
    overrides: dict[str, datetime],
    availability: dict[str, datetime],
    clock_headers: FilingDocuments,
    unavailable_clocks: FilingDocuments,
) -> None:
    """Reconcile one filing's API acceptance clock with its authenticated index header."""
    if (
        isinstance(header, SecCurrentFilingsError)
        and header.code == "filing_public_availability_unresolved"
    ):
        unavailable_clocks[filing.accession] = header
        return
    if not isinstance(header, RawDocument):
        if isinstance(header, BaseException):
            unavailable_clocks[filing.accession] = header
            return
        raise RuntimeError(f"SEC index header clock unresolved: {filing.accession}")
    if filing.api_accepted_at is None:
        raise RuntimeError(f"SEC manifest API clock unavailable: {filing.accession}")
    try:
        api_accepted_at = datetime.fromisoformat(filing.api_accepted_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise RuntimeError(f"SEC manifest API clock malformed: {filing.accession}") from error
    if (
        sec_acceptance_header_source_failure(header, accession=filing.accession, form=filing.form)
        is not None
    ):
        raise RuntimeError(f"SEC index header source unauthenticated: {filing.accession}")
    clock = reconciled_sec_acceptance_clock(
        api_accepted_at,
        sec_submission_header(header.raw_bytes),
        accession=filing.accession,
        cik=security.cik or "",
        form=filing.form,
        public_release_index=header.provider_metadata.get("public_release_index"),
        public_observation=header,
    )
    if clock is None or header.published_at != clock.public_available_at:
        raise RuntimeError(f"SEC index header clock unresolved: {filing.accession}")
    overrides[filing.accession] = clock.accepted_at
    availability[filing.accession] = clock.public_available_at
    clock_headers[filing.accession] = header
    if (
        clock.public_availability_basis == SEC_PUBLIC_OBSERVED_BASIS
        and clock.public_available_at > cutoff
    ):
        unavailable_clocks[filing.accession] = SecCurrentFilingsError(
            "filing_public_observation_after_cutoff", filing.accession
        )


def _mark_unresolved_filings(
    manifest: SecIssuerFilingManifest,
    selected_filings: list[SecIssuerFiling],
    primary_results: _Documents,
    clock_headers: FilingDocuments,
    unavailable_clocks: FilingDocuments,
) -> SecIssuerFilingManifest:
    """Mark the manifest incomplete for unresolved clocks or unacquired bodies.

    Drops bodies of filings the manifest did not select, and records each pending
    acquisition in ``unavailable_clocks``.
    """
    private_clock_gaps = {
        accession
        for accession, error in unavailable_clocks.items()
        if isinstance(error, SecCurrentFilingsError)
        and error.code == "filing_public_availability_unresolved"
    }
    if unavailable_clocks:
        manifest = replace(
            manifest,
            metadata_complete=False,
            incomplete_reason=(
                "filing_public_availability_unresolved:"
                if private_clock_gaps == set(unavailable_clocks)
                else "filing_public_observation_after_cutoff:"
                if all(
                    isinstance(error, SecCurrentFilingsError)
                    and error.code == "filing_public_observation_after_cutoff"
                    for error in unavailable_clocks.values()
                )
                else "unresolved_filings:"
            )
            + ",".join(
                f"{filing.accession}:{filing.form}"
                for filing in (manifest.clock_candidates or manifest.filings)
                if filing.accession in unavailable_clocks
            ),
        )
    selected_accessions = {filing.accession for filing in selected_filings}
    for accession in list(primary_results):
        if accession not in selected_accessions:
            del primary_results[accession]
    pending = {
        filing.accession
        for filing in (manifest.clock_candidates or manifest.filings)
        if filing.accession not in clock_headers and filing.accession not in unavailable_clocks
    } | {filing.accession for filing in selected_filings if filing.accession not in primary_results}
    if pending:
        manifest = replace(
            manifest,
            metadata_complete=False,
            incomplete_reason=f"filing_acquisition_pending:{len(pending)}",
        )
        unavailable_clocks.update(
            {
                accession: SecCurrentFilingsError("filing_acquisition_pending", accession)
                for accession in pending
            }
        )
    return manifest


@dataclass(eq=False)
class _IssuerRefresh:
    """One issuer's fetch and persist. Its documents spool to one file and share decodings."""

    refresh: _RefreshPass
    security: Security
    filing_file: BinaryIO
    pdf_normalizations: dict[str, tuple[PdfFontDependency, NormalizedDocument]] = field(
        default_factory=dict
    )
    image_dependencies: dict[str, ReviewedImageDependency] = field(default_factory=dict)

    async def fetch(self, *, allow_policy_deferral: bool = True) -> _IssuerFetchResult:
        """Companyfacts and, when the issuer needs primary evidence, its filing sources."""
        refresh, security = self.refresh, self.security
        self.pdf_normalizations.clear()
        self.image_dependencies.clear()
        try:
            companyfacts = await refresh.facts_source.get_companyfacts(security.cik or "")
        except Exception as error:
            return error, None, {}, {}, {}
        cutoff = datetime.now(UTC)
        financial_accessions = primary_financial_reconciliation_accessions(companyfacts, cutoff)
        needs_primary_evidence = (
            security.id in refresh.evidence_security_ids | refresh.held_security_ids
            or str(security.id) in refresh.manifest_retry_security_ids
            or primary_debt_reconciliation_candidate(companyfacts, cutoff)
            or primary_cash_reconciliation_candidate(companyfacts, cutoff)
            or bool(financial_accessions)
        )
        if not needs_primary_evidence:
            return companyfacts, None, {}, {}, {}
        try:
            submissions, submissions_observed = await self._submissions()
            if self._propose_policy_deferral(
                submissions, submissions_observed, allow_policy_deferral
            ):
                return companyfacts, None, {}, {}, {}
            if not refresh.force_refresh and await self._renew_unchanged_inventory(
                companyfacts, submissions, cutoff
            ):
                return companyfacts, None, {}, {}, {}
            (
                manifest,
                selected_filings,
                primary_results,
                clock_headers,
                unavailable_clocks,
            ) = await self._resolve_filing_clocks(submissions, cutoff, financial_accessions)
            if not manifest.metadata_complete:
                return companyfacts, manifest, {}, {}, clock_headers
            manifest = _mark_unresolved_filings(
                manifest, selected_filings, primary_results, clock_headers, unavailable_clocks
            )
            cash_accession = primary_cash_reconciliation_accession(companyfacts, cutoff)
            interpretation_sources: list[RawDocument] = []
            interpretation_errors: dict[str, BaseException] = {}
            await self._font_dependencies(
                primary_results, interpretation_sources, interpretation_errors
            )
            await self._image_dependencies(
                selected_filings, primary_results, interpretation_sources, interpretation_errors
            )
            supplementary_results, references_pending = await self._supplementary_filings(
                submissions,
                cutoff,
                manifest,
                selected_filings,
                primary_results,
                cash_accession=cash_accession,
                interpretation_sources=interpretation_sources,
                interpretation_errors=interpretation_errors,
            )
            if references_pending:
                manifest = replace(
                    manifest,
                    metadata_complete=False,
                    incomplete_reason="filing_acquisition_pending:referenced_event_scan",
                )
                supplementary_results["referenced_event_scan"] = SecCurrentFilingsError(
                    "filing_acquisition_pending", "referenced_event_scan"
                )
            primary_results.update(unavailable_clocks)
            await self._issuer_financial_sources(primary_results, supplementary_results)
            return companyfacts, manifest, primary_results, supplementary_results, clock_headers
        except Exception as error:
            return companyfacts, error, {}, {}, {}

    async def _submissions(self) -> tuple[dict[str, Any], datetime]:
        """The issuer's SEC submissions, reusing this pass's classification receipt if any."""
        refresh, security = self.refresh, self.security
        bootstrap = refresh.bootstrap_submissions.pop(security.id, None)
        if bootstrap is None:
            submissions = await refresh.facts_source.get_submissions(security.cik or "")
            submissions_observed = datetime.now(UTC)
        else:
            # Keep only receipt keys across bootstrap batches, not every issuer's JSON.
            key, submissions_observed = bootstrap
            submissions = json.loads(
                refresh.store.get_immutable_for_decision(
                    key,
                    maximum_bytes=50_000_000,
                    timeout_seconds=min(10, max(0.001, refresh.pass_started + 750 - monotonic()))
                    if refresh.bounded
                    else 10,
                )
            )
        return submissions, submissions_observed

    def _propose_policy_deferral(
        self,
        submissions: dict[str, Any],
        submissions_observed: datetime,
        allow_policy_deferral: bool,
    ) -> bool:
        """Reclassify from fresh submissions; True when the issuer's sector proposes deferral.

        Fresh source classification can change in either direction. Stored sector alone
        never permits deferral, and no financial coverage is produced here.
        """
        refresh, security, session = self.refresh, self.security, self.refresh.session
        cik, sic = submissions.get("cik"), submissions.get("sic")
        description = submissions.get("sicDescription")
        if not (
            isinstance(cik, (str, int))
            and not isinstance(cik, bool)
            and re.fullmatch(r"[0-9]{1,10}", str(cik))
            and str(cik).zfill(10) == security.cik
            and isinstance(sic, (str, int))
            and not isinstance(sic, bool)
            and re.fullmatch(r"[0-9]{1,4}", str(sic))
            and int(sic) > 0
            and isinstance(description, str)
        ):
            return False
        sector = sector_from_sic(sic, description)
        if security.sector != sector:
            refresh.classification_changes.add(security.id)
        security.sector = sector
        observed = datetime.now(UTC)
        capture_security_eligibility(session, security, captured_at=observed, reuse_identical=True)
        body = json.dumps(submissions, separators=(",", ":")).encode()
        key = refresh.store.put_immutable("sec_submissions", security.cik, body)
        receipt = {
            "contract": SOURCE_POLICY_SCOPE_CONTRACT,
            "calculation_version": COMPANYFACTS_CALCULATION_VERSION,
            "security_id": str(security.id),
            "issuer_cik": security.cik,
            "security_type": security.security_type,
            "exchange": security.exchange,
            "observed_at": submissions_observed.isoformat(),
            "sic": sic,
            "sic_description": description,
            "sector": sector,
            "source_url": f"https://data.sec.gov/submissions/CIK{security.cik}.json",
            "object_key": key,
            "sha256": sha256(body).hexdigest(),
            "reason": "excluded_sector",
        }
        if (
            allow_policy_deferral
            and not refresh.force_refresh
            and str(security.id) not in refresh.requested_retry_set
            and valid_policy_deferrals(session, {str(security.id): receipt}, observed)
        ):
            refresh.proposed_deferrals[security.id] = receipt
            return True
        return False

    async def _renew_unchanged_inventory(
        self, companyfacts: dict[str, object], submissions: dict[str, Any], cutoff: datetime
    ) -> bool:
        """Renew an unchanged filing inventory without reacquiring it; True when it renewed."""
        refresh, security, session = self.refresh, self.security, self.refresh.session
        base = latest_fundamental_snapshot(session, security.id)
        renewal_deadline = (
            min(monotonic() + 30, refresh.pass_started + 750)
            if refresh.bounded
            else monotonic() + 30
        )
        issuer_actions = refresh.action_coverage | {
            "actions": refresh.actions_by_symbol.get(security.ticker, [])
        }
        refusal: list[str] = []
        renewal = unchanged_filing_inventory(
            session,
            refresh.store,
            security,
            base,
            companyfacts,
            submissions,
            issuer_actions,
            cutoff,
            deadline=renewal_deadline,
            refusal=refusal,
        )
        for reason in refusal:
            refresh.inventory_renewal_refusals[reason] = (
                refresh.inventory_renewal_refusals.get(reason, 0) + 1
            )
        if renewal is None or base is None:
            return False
        renewed, periodic, optional, selection = renewal
        if optional is not None:
            try:
                async with asyncio.timeout(max(0, renewal_deadline - monotonic())):
                    optional_raw = await refresh.fetch_filing(
                        refresh.facts_source.get_indexed_filing(
                            indexed_submission_filing(security.cik or "", optional)
                        ),
                        optional.accession,
                    )
                selection = associated_earnings_source(
                    optional_raw,
                    periodic,
                    security.name,
                    security.cik or "",
                    datetime.now(UTC),
                    selection,
                )
            except Exception:
                renewal = None
            else:
                if (
                    selection.get("reason") != "announcement_current_report_period_unresolved"
                    or selection.get("status") != "uncertain"
                ):
                    renewal = None
                else:
                    selection |= {
                        "event_sha256": sha256(optional_raw.raw_bytes).hexdigest(),
                        "published_at": optional_raw.published_at.isoformat(),
                        "first_seen_at": optional_raw.first_seen_at.isoformat(),
                        "retrieved_at": optional_raw.retrieved_at.isoformat(),
                    }
        if monotonic() >= renewal_deadline or datetime.now(UTC).date() != cutoff.date():
            renewal = None
        if renewal is None:
            return False
        if optional is not None:
            refresh.earnings_discovery_receipts.append(
                selection | {"ticker": security.ticker, "issuer_cik": security.cik}
            )
        refresh.renewed_inventories[security.id] = (base, renewed, issuer_actions)
        return True

    async def _resolve_filing_clocks(
        self, submissions: dict[str, Any], cutoff: datetime, financial_accessions: set[str]
    ) -> tuple[
        SecIssuerFilingManifest,
        list[SecIssuerFiling],
        _Documents,
        FilingDocuments,
        FilingDocuments,
    ]:
        """Build the filing manifest, authenticating each candidate's acceptance clock.

        Returns the manifest, its selected filings, their primary bodies, the authenticated
        clock headers and the filings whose clocks stay unresolved.
        """
        refresh, security, filing_file = self.refresh, self.security, self.filing_file
        session, store = refresh.session, refresh.store
        overrides: dict[str, datetime] = {}
        availability: dict[str, datetime] = {}
        clock_headers = FilingDocuments(filing_file)
        unavailable_clocks = FilingDocuments(filing_file)
        initial_manifest = issuer_filing_manifest(
            submissions,
            security.cik or "",
            cutoff,
            max_filings=None,
            required_accessions=frozenset(financial_accessions),
        )
        resumable = (
            len(initial_manifest.clock_candidates or initial_manifest.filings)
            > SEC_ISSUER_MANIFEST_MAX_FILINGS
        )
        retained_headers, retained_bodies = (
            retained_issuer_filing_evidence(
                session,
                store,
                security,
                initial_manifest,
                headers=FilingDocuments(filing_file),
                bodies=FilingDocuments(filing_file),
                deadline=refresh.deadline,
            )
            if initial_manifest.metadata_complete and (resumable or not refresh.force_refresh)
            else (FilingDocuments(filing_file), FilingDocuments(filing_file))
        )
        acquired: set[str] = set()
        primary_results = retained_bodies
        rights_accession: str | None = None
        rights_checked: str | None = None
        required_since: datetime | None = None
        selected_filings: list[SecIssuerFiling] = []
        for _ in range(SEC_ISSUER_MANIFEST_MAX_FILINGS):
            manifest = issuer_filing_manifest(
                submissions,
                security.cik or "",
                cutoff,
                max_filings=None,
                acceptance_overrides=overrides,
                public_availability_overrides=availability,
                required_accessions=frozenset(financial_accessions),
                required_since=required_since,
            )
            if not manifest.metadata_complete:
                break
            # Persist current authenticated evidence before historical clock recovery.
            selected_filings = [
                filing
                for filing in manifest.filings
                if filing.accession in clock_headers
                and filing.accepted_at == overrides.get(filing.accession)
                and filing.available_at == availability.get(filing.accession)
                and filing.available_at <= cutoff
            ]
            await self._acquire_primary_bodies(selected_filings, primary_results, acquired)
            current = primary_results.get(manifest.latest_periodic_accession or "")
            if isinstance(current, RawDocument) and rights_checked != current.provider_id:
                annuals = [
                    filing
                    for filing in financial_supplement_filings(
                        submissions, security.cik or "", cutoff, current
                    )
                    if filing.form == "10-K"
                ]
                rights_accession = annuals[0].accession if len(annuals) == 1 else None
                rights_checked = current.provider_id
            if rights_accession and rights_accession not in financial_accessions:
                financial_accessions.add(rights_accession)
                continue
            rights_start = availability.get(rights_accession or "")
            if rights_start is not None and (
                required_since is None or rights_start < required_since
            ):
                required_since = rights_start
                extended = issuer_filing_manifest(
                    submissions,
                    security.cik or "",
                    cutoff,
                    max_filings=None,
                    acceptance_overrides=overrides,
                    public_availability_overrides=availability,
                    required_accessions=frozenset(financial_accessions),
                    required_since=required_since,
                )
                if not refresh.force_refresh and extended.metadata_complete:
                    prior_headers, prior_bodies = retained_issuer_filing_evidence(
                        session,
                        store,
                        security,
                        extended,
                        headers=FilingDocuments(filing_file),
                        bodies=FilingDocuments(filing_file),
                        deadline=refresh.deadline,
                    )
                    retained_headers.update(prior_headers)
                    primary_results.update(prior_bodies)
                continue
            pending_headers = [
                filing
                for filing in (manifest.clock_candidates or manifest.filings)
                if filing.accession not in overrides and filing.accession not in unavailable_clocks
            ]
            if not pending_headers:
                break
            selected_accessions = {filing.accession for filing in manifest.filings}
            pending_headers = [
                filing for filing in pending_headers if filing.accession in selected_accessions
            ] or pending_headers
            new_headers = [
                filing for filing in pending_headers if filing.accession not in retained_headers
            ][: SEC_ISSUER_MANIFEST_MAX_FILINGS - len(acquired)]
            acquired.update(filing.accession for filing in new_headers)
            available_headers = retained_headers
            await self._acquire_index_headers(new_headers, available_headers)
            pending_headers = [
                filing for filing in pending_headers if filing.accession in available_headers
            ]
            if not pending_headers:
                break
            for filing in pending_headers:
                _authenticate_header_clock(
                    security,
                    filing,
                    available_headers[filing.accession],
                    cutoff,
                    overrides=overrides,
                    availability=availability,
                    clock_headers=clock_headers,
                    unavailable_clocks=unavailable_clocks,
                )
        else:
            raise RuntimeError("SEC manifest clock resolution did not converge")
        return manifest, selected_filings, primary_results, clock_headers, unavailable_clocks

    async def _acquire_primary_bodies(
        self,
        selected_filings: list[SecIssuerFiling],
        primary_results: _Documents,
        acquired: set[str],
    ) -> None:
        refresh, security = self.refresh, self.security
        for filing in selected_filings:
            if filing.accession in primary_results:
                continue
            if refresh.budget_spent():
                break
            if (
                filing.accession not in acquired
                and len(acquired) >= SEC_ISSUER_MANIFEST_MAX_FILINGS
            ):
                continue
            acquired.add(filing.accession)
            try:
                primary_results[filing.accession] = await refresh.fetch_filing(
                    refresh.facts_source.get_primary_filing(security.cik or "", filing),
                    filing.accession,
                )
            except Exception as error:
                primary_results[filing.accession] = error

    async def _acquire_index_headers(
        self, filings: list[SecIssuerFiling], headers: _Documents
    ) -> None:
        refresh, security = self.refresh, self.security
        for filing in filings:
            if refresh.budget_spent():
                break
            try:
                headers[filing.accession] = await refresh.fetch_filing(
                    refresh.facts_source.get_filing_index_header(security.cik or "", filing),
                    filing.accession,
                )
            except Exception as error:
                headers[filing.accession] = error

    async def _font_dependencies(
        self,
        primary_results: _Documents,
        interpretation_sources: list[RawDocument],
        interpretation_errors: dict[str, BaseException],
    ) -> None:
        """Decode text-less issuer PDFs with their original fonts from the issuer's site."""
        refresh, security, session = self.refresh, self.security, self.refresh.session
        for raw in primary_results.values():
            if not isinstance(raw, RawDocument) or issuer_font_profile(raw) is None:
                continue
            issuer_source = IssuerFinancialSource(refresh.settings.sec_user_agent or "")
            try:
                # Ordinary readable PDFs keep their existing representation.
                if normalize_once(raw, normalizer=normalize_document).text.strip():
                    continue
                configured = refresh.registry.get("issuer_ir")
                if configured is None or not configured.enabled:
                    raise ValueError("financial source disabled: issuer_ir")
                ensure_source(session, configured)
                async with asyncio.timeout(
                    max(0, refresh.pass_started + 750 - monotonic()) if refresh.bounded else 40
                ):
                    dependency = (
                        None
                        if refresh.force_refresh
                        else retained_font_dependency(
                            session,
                            refresh.store,
                            latest_fundamental_snapshot(session, security.id),
                            raw,
                        )
                    )
                    dependency = dependency or await issuer_source.font_report(raw)
                    if dependency is None:
                        raise ValueError("original-font dependency unavailable")
                    # Canonical IDs/clocks precede decoding; never relabel its result.
                    index = persist_supplementary_filing(session, refresh.store, dependency.index)
                    font = persist_supplementary_filing(session, refresh.store, dependency.font)
                    dependency = issuer_font_dependency(raw, index, font)
                    normalized = normalize_document(
                        raw,
                        pdf_font_dependency=dependency,
                        timeout_seconds=min(30, max(0, refresh.pass_started + 750 - monotonic()))
                        if refresh.bounded
                        else 30,
                    )
                    self.pdf_normalizations[raw.provider_id] = dependency, normalized
                    interpretation_sources.extend((index, font))
            except (PyPdfError, ValueError, OSError, HTTPError) as error:
                primary_results[raw.provider_id] = error
                interpretation_errors[raw.provider_id + ":font-source"] = error
            finally:
                await issuer_source.client.close()

    async def _image_dependencies(
        self,
        selected_filings: list[SecIssuerFiling],
        primary_results: _Documents,
        interpretation_sources: list[RawDocument],
        interpretation_errors: dict[str, BaseException],
    ) -> None:
        """Bind reviewed-image filings to their complete submission original."""
        refresh, session, store = self.refresh, self.refresh.session, self.refresh.store
        for filing in selected_filings:
            image_raw = primary_results.get(filing.accession)
            if not isinstance(image_raw, RawDocument):
                continue
            image_profile = reviewed_image_profile(image_raw)
            if image_profile is None:
                continue
            try:
                dependency_image = (
                    None
                    if refresh.force_refresh
                    else retained_image_dependency(
                        session,
                        store,
                        latest_fundamental_snapshot(session, self.security.id),
                        image_raw,
                    )
                )
                if dependency_image is None:
                    indexed = indexed_submission_filing(image_profile["issuer_cik"], filing)
                    complete = (
                        None
                        if refresh.force_refresh
                        else retained_indexed_filing(session, store, indexed)
                    )
                    if complete is None:
                        complete = await refresh.fetch_filing(
                            refresh.facts_source.get_indexed_filing(indexed), filing.accession
                        )
                    ReviewedImageDependency(complete).text_and_sections(image_raw)
                    complete = persist_supplementary_filing(session, store, complete)
                    record = session.get(
                        Document,
                        UUID(complete.provider_metadata["supplementary_document_id"]),
                    )
                    if record is None:
                        raise ValueError("reviewed image complete original not persisted")
                    dependency_image = ReviewedImageDependency(
                        retained_source_raw(record, complete.raw_bytes)
                    )
                dependency_image.text_and_sections(image_raw)
                self.image_dependencies[filing.accession] = dependency_image
                interpretation_sources.append(dependency_image.submission)
            except (ValueError, OSError, HTTPError) as error:
                primary_results[filing.accession] = error
                interpretation_errors[filing.accession + ":image-source"] = error

    async def _supplementary_filings(
        self,
        submissions: dict[str, Any],
        cutoff: datetime,
        manifest: SecIssuerFilingManifest,
        selected_filings: list[SecIssuerFiling],
        primary_results: _Documents,
        *,
        cash_accession: str | None,
        interpretation_sources: list[RawDocument],
        interpretation_errors: dict[str, BaseException],
    ) -> tuple[FilingDocuments, bool]:
        """Acquire current reports, referenced events and the associated earnings release.

        Returns the supplementary documents and whether the referenced-event scan ran out
        of pass budget.
        """
        refresh, security = self.refresh, self.security
        references_pending = False

        def primary_texts() -> Iterator[str]:
            nonlocal references_pending
            for raw in primary_results.values():
                if refresh.budget_spent():
                    references_pending = True
                    return
                if isinstance(raw, RawDocument):
                    try:
                        decoded = self.pdf_normalizations.get(raw.provider_id)
                        yield (
                            decoded[1].text
                            if decoded
                            else normalize_once(
                                raw,
                                normalizer=normalize_document,
                                image_dependency=self.image_dependencies.get(raw.provider_id),
                            ).text
                        )
                    except PyPdfError:
                        # The canonical writer records this exact unresolved filing;
                        # a preliminary reference scan must not discard its siblings.
                        continue

        current_primary = primary_results.get(manifest.latest_periodic_accession or "")
        current_primary = current_primary if isinstance(current_primary, RawDocument) else None
        earnings, earnings_discovery = associated_earnings_filing(
            submissions, security.cik or "", cutoff, current_primary
        )
        supplementary_filings = list(
            {
                filing.accession: filing
                for filing in (
                    *[
                        filing
                        for filing in selected_filings
                        if (filing.accession == cash_accession and filing.form.upper() == "10-K")
                        or filing.form.removesuffix("/A") in {"8-K", "6-K"}
                    ],
                    *referenced_event_filings(
                        submissions,
                        security.cik or "",
                        cutoff,
                        primary_texts(),
                    ),
                    *financial_supplement_filings(
                        submissions, security.cik or "", cutoff, current_primary
                    ),
                )
            }.values()
        )
        optional_earnings = earnings is not None and earnings.accession not in {
            filing.accession for filing in supplementary_filings
        }
        if optional_earnings:
            assert earnings is not None
            supplementary_filings.append(earnings)
        supplementary_results = FilingDocuments(self.filing_file)
        supplementary_results.update(interpretation_errors)
        supplementary_results.update({raw.provider_id: raw for raw in interpretation_sources})
        for filing in supplementary_filings:
            if filing.accession in self.image_dependencies:
                continue  # Its complete original is already retained above.
            earnings_discovery = await self._acquire_supplementary_filing(
                filing,
                supplementary_results,
                earnings=earnings,
                earnings_discovery=earnings_discovery,
                current_primary=current_primary,
                is_optional_earnings=optional_earnings
                and earnings is not None
                and filing.accession == earnings.accession,
            )
        refresh.earnings_discovery_receipts.append(
            earnings_discovery | {"ticker": security.ticker, "issuer_cik": security.cik}
        )
        if current_primary is not None:
            primary_results[current_primary.provider_id] = current_primary.model_copy(
                update={
                    "provider_metadata": current_primary.provider_metadata
                    | {
                        "associated_earnings_discovery": earnings_discovery,
                    }
                }
            )
        return supplementary_results, references_pending

    async def _acquire_supplementary_filing(
        self,
        filing: SecIssuerFiling,
        supplementary_results: FilingDocuments,
        *,
        earnings: SecIssuerFiling | None,
        earnings_discovery: dict[str, Any],
        current_primary: RawDocument | None,
        is_optional_earnings: bool,
    ) -> dict[str, Any]:
        """Acquire one supplementary filing; returns the updated earnings discovery.

        An optional earnings release only updates the discovery receipt on failure.
        """
        refresh, security, session = self.refresh, self.security, self.refresh.session
        if refresh.budget_spent():
            if is_optional_earnings:
                earnings_discovery |= {
                    "status": "unavailable",
                    "reason": "filing_acquisition_pending",
                }
                return earnings_discovery
            supplementary_results[filing.accession] = SecCurrentFilingsError(
                "filing_acquisition_pending", filing.accession
            )
            return earnings_discovery
        supplement_started = monotonic()
        try:
            if not refresh.force_refresh and retained_component_filings(
                session,
                refresh.store,
                security.cik or "",
                filing,
                supplementary_results,
                deadline=min(supplement_started + 60, refresh.pass_started + 750)
                if refresh.bounded
                else supplement_started + 60,
            ):
                return earnings_discovery
            indexed = indexed_submission_filing(security.cik or "", filing)
            retained = (
                None
                if refresh.force_refresh
                else retained_indexed_filing(session, refresh.store, indexed)
            )
            supplementary = (
                retained
                if retained is not None
                else await refresh.fetch_filing(
                    refresh.facts_source.get_indexed_filing(indexed), filing.accession
                )
            )
            if earnings is not None and filing.accession == earnings.accession:
                assert current_primary is not None
                earnings_discovery = associated_earnings_source(
                    supplementary,
                    current_primary,
                    security.name,
                    security.cik or "",
                    datetime.now(UTC),
                    earnings_discovery,
                )
                if earnings_discovery["status"] != "verified" and is_optional_earnings:
                    return earnings_discovery
                supplementary = supplementary.model_copy(
                    update={
                        "provider_metadata": supplementary.provider_metadata
                        | {
                            "associated_current_report": earnings_discovery,
                        }
                    }
                )
            supplementary_results[filing.accession] = supplementary
        except ProviderResponseTooLargeError:
            if is_optional_earnings:
                earnings_discovery |= {
                    "status": "unavailable",
                    "reason": "filing_supplementary_size_limit",
                }
                return earnings_discovery
            try:
                async with asyncio.timeout(
                    max(
                        0,
                        min(
                            supplement_started + 60 - monotonic(),
                            refresh.pass_started + 750 - monotonic() if refresh.bounded else 60,
                        ),
                    )
                ):
                    await refresh.facts_source.get_filing_components(
                        security.cik or "", filing, supplementary_results
                    )
            except ProviderResponseTooLargeError:
                supplementary_results[filing.accession] = SecCurrentFilingsError(
                    "filing_supplementary_size_limit", filing.accession
                )
            except Exception as error:
                supplementary_results[filing.accession] = SecCurrentFilingsError(
                    "filing_component_acquisition",
                    f"{filing.accession}:{type(error).__name__}",
                )
        except Exception as error:
            if is_optional_earnings:
                earnings_discovery |= {
                    "status": "unavailable",
                    "reason": str(error)[:200],
                }
                return earnings_discovery
            supplementary_results[filing.accession] = error
        return earnings_discovery

    async def _issuer_financial_sources(
        self, primary_results: _Documents, supplementary_results: FilingDocuments
    ) -> None:
        """Add the issuer's own report and ECB FX for distributors and SEC-native currencies."""
        refresh, security, session = self.refresh, self.security, self.refresh.session
        if str(security.cik).zfill(10) in ISSUER_DISTRIBUTORS:
            reports = [
                (identity[1], raw.published_at, raw)
                for raw in primary_results.values()
                if isinstance(raw, RawDocument)
                and (identity := issuer_report_identity(raw)) is not None
            ]
            if reports:
                anchor = max(reports, key=lambda row: row[:2])[2]
                issuer_source = IssuerFinancialSource(refresh.settings.sec_user_agent or "")
                try:
                    for name in ("issuer_ir", "ecb_fx"):
                        configured = refresh.registry.get(name)
                        if configured is None or not configured.enabled:
                            raise ValueError(f"financial source disabled: {name}")
                        ensure_source(session, configured)
                    async with asyncio.timeout(
                        max(0, refresh.pass_started + 750 - monotonic()) if refresh.bounded else 75
                    ):
                        retained_report = (
                            None
                            if refresh.force_refresh
                            else retained_issuer_report(
                                session,
                                refresh.store,
                                latest_fundamental_snapshot(session, security.id),
                                anchor,
                            )
                        )
                        external = retained_report or await issuer_source.report(anchor)
                        external.append(await issuer_source.fx())
                        for raw in external:
                            supplementary_results[raw.provider_id] = raw
                except Exception as error:
                    supplementary_results["issuer_financial_report"] = SecCurrentFilingsError(
                        "issuer_financial_source_unavailable", str(error)[:200]
                    )
                finally:
                    await issuer_source.client.close()
            return
        from quant_research.processing.sec_native_parent import sec_native_currency

        if (
            sec_native_currency(
                str(security.cik).zfill(10),
                datetime.now(UTC),
                (raw for raw in primary_results.values() if isinstance(raw, RawDocument)),
            )
            is not None
        ):
            issuer_source = IssuerFinancialSource(refresh.settings.sec_user_agent or "")
            try:
                configured = refresh.registry.get("ecb_fx")
                if configured is None or not configured.enabled:
                    raise ValueError("ECB reference source is unavailable")
                ensure_source(session, configured)
                async with asyncio.timeout(
                    max(0, refresh.pass_started + 750 - monotonic()) if refresh.bounded else 30
                ):
                    fx = await issuer_source.fx()
                    supplementary_results[fx.provider_id] = fx
            except Exception as error:
                supplementary_results["native_equity_fx"] = SecCurrentFilingsError(
                    "issuer_financial_source_unavailable", str(error)[:200]
                )
            finally:
                await issuer_source.client.close()

    def record_companyfacts_failure(self, fetched: BaseException) -> bool:
        """Dead-letter a Companyfacts fetch failure. False when the SEC host is unreachable."""
        refresh, security, session = self.refresh, self.security, self.refresh.session
        if (
            isinstance(fetched, HTTPStatusError)
            and fetched.response.status_code == 404
            and fetched.request.method == "GET"
            and str(fetched.request.url)
            == "https://data.sec.gov/api/xbrl/companyfacts/"
            f"CIK{(security.cik or '').zfill(10)}.json"
            and latest_fundamental_snapshot(session, security.id) is None
        ):
            refresh.unavailable_companyfacts_ids.add(str(security.id))
        else:
            refresh.source_fetch_failures.append(
                f"companyfacts:{security.ticker}:{type(fetched).__name__}"
            )
            refresh.failed_ids.add(str(security.id))
        _record_fundamental_failure(session, security, fetched, job_name="daily_companyfacts")
        refresh.save_checkpoint()
        session.commit()
        if refresh.bounded and isinstance(fetched, ProviderHostResolutionError):
            refresh.data_host_unavailable = True
            return False
        return True

    def persist_inventory_renewal(self) -> None:
        """Persist an unchanged filing inventory renewed during fetch."""
        refresh, security, session = self.refresh, self.security, self.refresh.session
        base, renewed, issuer_actions = refresh.renewed_inventories[security.id]
        try:
            renewed_snapshot = persist_inventory_renewal(
                session,
                security,
                base,
                renewed,
                issuer_actions,
                datetime.fromisoformat(renewed["cutoff"]),
            )
            build_capital_structure(session, security, renewed_snapshot, datetime.now(UTC))
            refresh.facts_count += 1
            refresh.inventory_renewals += 1
            refresh.inventory_successors += int(renewed_snapshot is not base)
            refresh.changed_facts_count += int(security.id in refresh.coverage_due_ids)
            refresh.completed_ids.add(str(security.id))
        except Exception as renewal_error:
            session.rollback()
            refresh.failed_ids.add(str(security.id))
            _record_fundamental_failure(
                session,
                security,
                renewal_error,
                job_name="daily_companyfacts_processing",
            )
        refresh.save_checkpoint()
        session.commit()

    def persist(
        self,
        companyfacts: dict[str, object],
        manifest: SecIssuerFilingManifest | BaseException | None,
        filings: _Documents,
        supplementary_filings: _Documents,
        clock_headers: _Documents,
    ) -> None:
        """Persist the issuer's facts and filing evidence, then resolve cleared incidents."""
        refresh, security, session = self.refresh, self.security, self.refresh.session
        manifest_error, supplementary_errors, size_accessions = self._record_source_errors(
            manifest, filings, supplementary_filings
        )
        if isinstance(manifest, BaseException):
            manifest = None
        try:
            assert security.cik is not None
            raw = json.dumps(companyfacts, sort_keys=True, separators=(",", ":")).encode()
            key = refresh.store.put_immutable("sec_companyfacts", security.cik, raw)
            (
                supplementary_documents,
                canonical_filings,
                filing_evidence_manifest,
                manifest_error,
            ) = self._persist_filing_evidence(
                manifest,
                filings,
                supplementary_filings,
                clock_headers,
                manifest_error=manifest_error,
                supplementary_errors=supplementary_errors,
                size_accessions=size_accessions,
            )
            previous_fundamental = latest_fundamental_snapshot(session, security.id)
            persist_started = monotonic()
            fundamental = persist_fundamentals(
                session,
                security,
                companyfacts,
                datetime.now(UTC),
                raw_object_key=key,
                filing_evidence_manifest=filing_evidence_manifest,
                share_actions_coverage=refresh.action_coverage
                | {
                    "actions": refresh.actions_by_symbol.get(security.ticker, []),
                },
                primary_filing_documents=cast(Iterable[RawDocument], canonical_filings.values()),
                supplementary_filing_documents=cast(
                    Iterable[RawDocument], supplementary_documents.values()
                ),
            )
            build_capital_structure(session, security, fundamental, datetime.now(UTC))
            refresh.phase_seconds["persist"] += monotonic() - persist_started
            if (
                filing_evidence_manifest is not None
                and bool(filing_evidence_manifest["complete"])
                and not supplementary_errors
            ):
                session.execute(
                    update(DeadLetter)
                    .where(
                        DeadLetter.job_name == "daily_companyfacts_filing_manifest",
                        DeadLetter.external_id == str(security.id),
                        DeadLetter.resolved_at.is_(None),
                    )
                    .values(resolved_at=datetime.now(UTC))
                )
            completed_stages = ["daily_companyfacts"]
            if (
                manifest_error is None
                and not supplementary_errors
                and (
                    str(security.id) not in refresh.manifest_retry_security_ids
                    or (filing_evidence_manifest and filing_evidence_manifest["complete"])
                )
            ):
                completed_stages.append("daily_companyfacts_processing")
            session.execute(
                update(DeadLetter)
                .where(
                    DeadLetter.job_name.in_(completed_stages),
                    DeadLetter.external_id == security.cik,
                    DeadLetter.resolved_at.is_(None),
                )
                .values(resolved_at=datetime.now(UTC))
            )
            refresh.facts_count += 1
            refresh.changed_facts_count += int(
                security.id in refresh.coverage_due_ids
                or previous_fundamental is None
                or fundamental.calculation_version != previous_fundamental.calculation_version
                or fundamental_decision_metrics(fundamental.metrics)
                != fundamental_decision_metrics(previous_fundamental.metrics)
            )
            if str(security.id) not in refresh.failed_ids:
                refresh.completed_ids.add(str(security.id))
        except Exception as error:
            session.rollback()
            refresh.text_limitation_ids.discard(str(security.id))
            refresh.size_limitation_ids.discard(str(security.id))
            if manifest is not None:
                _record_fundamental_failure(session, security, error)
                refresh.source_fetch_failures.append(
                    f"filing_manifest:{security.ticker}:{type(error).__name__}"
                )
            refresh.failed_ids.add(str(security.id))
            _record_fundamental_failure(
                session, security, error, job_name="daily_companyfacts_processing"
            )
        refresh.save_checkpoint()
        session.commit()

    def _record_source_errors(
        self,
        manifest: SecIssuerFilingManifest | BaseException | None,
        filings: _Documents,
        supplementary_filings: _Documents,
    ) -> tuple[BaseException | None, list[BaseException], list[str]]:
        """Dead-letter the manifest's and supplementary filings' most actionable error.

        Returns that error, the supplementary errors and the filings over the size limit.
        """
        refresh, security, session = self.refresh, self.security, self.refresh.session
        manifest_error = (
            manifest
            if isinstance(manifest, BaseException)
            else min(
                (value for value in filings.values() if isinstance(value, BaseException)),
                key=_filing_failure_priority,
                default=None,
            )
        )
        if (
            manifest_error is None
            and isinstance(manifest, SecIssuerFilingManifest)
            and not manifest.metadata_complete
        ):
            reason = manifest.incomplete_reason or "incomplete_filing_manifest"
            code, _, detail = reason.partition(":")
            if ";" in reason and not _deferred_filing_reason(reason):
                code, detail = "incomplete_filing_manifest", reason
            manifest_error = SecCurrentFilingsError(code, detail.strip())
        if manifest_error is not None:
            unavailable_public_clock = (
                isinstance(manifest, SecIssuerFilingManifest)
                and not manifest.metadata_complete
                and isinstance(manifest_error, SecCurrentFilingsError)
                and manifest_error.code == "filing_public_availability_unresolved"
            )
            if unavailable_public_clock:
                assert isinstance(manifest, SecIssuerFilingManifest)
                manifest_error = SecCurrentFilingsError(
                    "filing_public_availability_unresolved",
                    (manifest.incomplete_reason or "").removeprefix(
                        "filing_public_availability_unresolved:"
                    ),
                )
            if not unavailable_public_clock:
                refresh.failed_ids.add(str(security.id))
                if _filing_failure_priority(manifest_error) != 1:
                    refresh.source_fetch_failures.append(
                        f"filing_manifest:{security.ticker}:{type(manifest_error).__name__}:"
                        f"{str(manifest_error)[:500]}"
                    )
            _record_fundamental_failure(session, security, manifest_error)
            session.commit()
        supplementary_errors = [
            result for result in supplementary_filings.values() if isinstance(result, BaseException)
        ]
        size_accessions = [
            accession
            for accession, error in supplementary_filings.items()
            if isinstance(error, SecCurrentFilingsError)
            and error.code == "filing_supplementary_size_limit"
        ]
        terminal_size_limit = (
            bool(size_accessions)
            and len(size_accessions) == len(supplementary_errors)
            and (manifest_error is None or _filing_failure_priority(manifest_error) >= 2)
        )
        if size_accessions:
            refresh.size_limitation_ids.add(str(security.id))
        for error in supplementary_errors:
            if not terminal_size_limit:
                refresh.failed_ids.add(str(security.id))
            if _filing_failure_priority(error) != 1 and not (
                isinstance(error, SecCurrentFilingsError)
                and error.code == "filing_supplementary_size_limit"
            ):
                refresh.source_fetch_failures.append(
                    f"supplementary_filing:{security.ticker}:{type(error).__name__}"
                )
            manifest_error = min(
                (manifest_error, error) if manifest_error is not None else (error,),
                key=_filing_failure_priority,
            )
        if supplementary_errors:
            assert manifest_error is not None
            _record_fundamental_failure(session, security, manifest_error)
            session.commit()
        return manifest_error, supplementary_errors, size_accessions

    def _persist_filing_evidence(
        self,
        manifest: SecIssuerFilingManifest | None,
        filings: _Documents,
        supplementary_filings: _Documents,
        clock_headers: _Documents,
        *,
        manifest_error: BaseException | None,
        supplementary_errors: list[BaseException],
        size_accessions: list[str],
    ) -> tuple[FilingDocuments, FilingDocuments, dict[str, Any] | None, BaseException | None]:
        """Persist supplementary documents and the filing evidence manifest.

        Returns the persisted supplementary and canonical primary documents, the manifest
        and the most actionable error after body authentication.
        """
        refresh, security, session = self.refresh, self.security, self.refresh.session
        supplementary_documents = FilingDocuments(self.filing_file)
        for accession, document in supplementary_filings.items():
            if not isinstance(document, RawDocument):
                continue
            try:
                document = persist_supplementary_filing(session, refresh.store, document)
            except (PyPdfError, ValueError) as error:
                if "sec_component" not in document.provider_metadata:
                    raise
                component_error = SecCurrentFilingsError(
                    "filing_component_source_unavailable",
                    f"{accession}:{type(error).__name__}",
                )
                supplementary_errors.append(component_error)
                refresh.failed_ids.add(str(security.id))
                refresh.source_fetch_failures.append(
                    f"supplementary_filing:{security.ticker}:{component_error}"
                )
                _record_fundamental_failure(session, security, component_error)
                continue
            supplementary_documents[accession] = document
            if document.source_name in {"issuer_ir", "ecb_fx"}:
                source = ensure_source(session, refresh.registry[document.source_name])
                source.last_success_at = datetime.now(UTC)
                source.last_error = None
        canonical_filings = FilingDocuments(self.filing_file)
        filing_evidence_manifest = (
            persist_issuer_filing_manifest(
                session,
                refresh.store,
                security,
                manifest,
                filings,
                clock_headers=clock_headers,
                canonical_filings=canonical_filings,
                pdf_normalizations=self.pdf_normalizations,
                image_dependencies=self.image_dependencies,
            )
            if manifest is not None
            else None
        )
        if filing_evidence_manifest is not None and size_accessions:
            # Primary receipts remain intact; missing full submissions cannot
            # certify an empty common-equity claims screen.
            filing_evidence_manifest["complete"] = False
            filing_evidence_manifest["incomplete_reason"] = ";".join(
                filter(
                    None,
                    [
                        str(filing_evidence_manifest.get("incomplete_reason") or ""),
                        "filing_supplementary_size_limit:" + ",".join(size_accessions),
                    ],
                )
            )
        component_accessions = sorted(
            {
                str(raw.provider_metadata["sec_component"]["accession"])
                for raw in supplementary_filings.values()
                if isinstance(raw, RawDocument) and "sec_component" in raw.provider_metadata
            }
        )
        component_accessions = sorted(
            set(component_accessions)
            | {
                accession
                for accession, error in supplementary_filings.items()
                if isinstance(error, SecCurrentFilingsError)
                and error.code == "filing_component_acquisition"
            }
        )
        if filing_evidence_manifest is not None and component_accessions:
            filing_evidence_manifest["component_accessions"] = component_accessions
            if supplementary_errors:
                filing_evidence_manifest["complete"] = False
                filing_evidence_manifest["incomplete_reason"] = (
                    "filing_component_sources_incomplete"
                )
            filing_evidence_manifest["manifest_hash"] = issuer_filing_manifest_hash(
                filing_evidence_manifest
            )
        if filing_evidence_manifest is not None and not bool(filing_evidence_manifest["complete"]):
            incomplete_reason = filing_evidence_manifest.get("incomplete_reason")
            refresh.incomplete_filing_evidence.append(
                f"{security.ticker}:{incomplete_reason or 'incomplete_manifest'}"
            )
        manifest_error = self._record_body_failures(
            filing_evidence_manifest, filings, manifest_error, supplementary_errors
        )
        return supplementary_documents, canonical_filings, filing_evidence_manifest, manifest_error

    def _record_body_failures(
        self,
        filing_evidence_manifest: dict[str, Any] | None,
        filings: _Documents,
        manifest_error: BaseException | None,
        supplementary_errors: list[BaseException],
    ) -> BaseException | None:
        """Dead-letter acquired filings whose bodies did not authenticate.

        Text that cannot be extracted is a known limitation, not a retryable failure.
        Returns the most actionable error.
        """
        refresh, security = self.refresh, self.security
        manifest_documents = (filing_evidence_manifest or {}).get("documents", [])
        body_failures = [
            entry
            for entry in (manifest_documents if isinstance(manifest_documents, list) else [])
            if isinstance(entry, dict)
            and entry.get("status") == "unresolved"
            and isinstance(filings.get(str(entry.get("accession"))), RawDocument)
        ]
        if not body_failures:
            return manifest_error
        text_limitation = (
            manifest_error is None or _filing_failure_priority(manifest_error) > 0
        ) and all(
            (
                entry.get("failure", {}).get("message")
                == "filing_authentication_failed:empty_normalized_text"
                or (
                    entry.get("failure", {}).get("type") == "LimitReachedError"
                    and entry.get("failure", {}).get("message")
                    in {"bounded_pdf_input_limit", "bounded_pdf_output_limit"}
                )
            )
            and isinstance(entry.get("rejected_receipt"), dict)
            and entry["rejected_receipt"].get("object_key")
            for entry in body_failures
        )
        body_error = SecCurrentFilingsError(
            "filing_text_extraction_unavailable"
            if text_limitation
            else "filing_body_authentication",
            "; ".join(
                f"{entry.get('accession')}:{entry.get('form')}:{entry.get('failure')}"
                for entry in body_failures
            ),
        )
        if text_limitation:
            refresh.text_limitation_ids.add(str(security.id))
        else:
            refresh.failed_ids.add(str(security.id))
            refresh.source_fetch_failures.append(
                f"filing_manifest:{security.ticker}:{str(body_error)[:500]}"
            )
        manifest_error = min(
            (
                error
                for error in (manifest_error, *supplementary_errors, body_error)
                if error is not None
            ),
            key=_filing_failure_priority,
        )
        _record_fundamental_failure(self.refresh.session, security, manifest_error)
        return manifest_error


def _pass_output(refresh: _RefreshPass) -> dict[str, Any]:
    """The pass's WorkflowRun metrics and Dagster output metadata."""
    assert refresh.eligibility_after_market_caps is not None
    receipts = refresh.earnings_discovery_receipts
    changed = bool(
        refresh.changed_facts_count
        or refresh.market_caps_refreshed
        or refresh.share_action_rollforward["written"]
        or refresh.capital_reconciliation["rebuilt"]
        or refresh.classified
        or refresh.classification_changes
    )
    return daily_research_result(
        refresh.context,
        {
            "status": (
                "blocked_fundamental_backlog"
                if refresh.bounded and refresh.backlog_remaining
                else "ok"
            ),
            **refresh.checkpoint_metrics(),
            "forced_fundamental_refresh": refresh.force_refresh,
            "requested_retry_security_ids": refresh.requested_retry_ids,
            "filing_manifest_retries_at_start": len(refresh.manifest_retry_security_ids),
            "filing_public_clock_limitations_deferred": len(refresh.deferred_clock_ids),
            "filing_text_extraction_limitations_deferred": len(refresh.deferred_text_ids),
            "filing_text_extraction_limitations": len(refresh.text_limitation_ids),
            "filing_supplementary_size_limitations_deferred": len(refresh.deferred_size_ids),
            "filing_supplementary_size_limitations": len(refresh.size_limitation_ids),
            "associated_earnings_discovery_counts": {
                status: sum(receipt["status"] == status for receipt in receipts)
                for status in {receipt["status"] for receipt in receipts}
            },
            "associated_earnings_discovery_samples": sorted(
                receipts,
                key=lambda receipt: receipt["status"] == "verified",
            )[:25],
            "companyfacts_unavailable": len(refresh.unavailable_companyfacts_ids),
            "unavailable_companyfacts_security_ids": sorted(refresh.unavailable_companyfacts_ids),
            "source_fetch_failures": len(refresh.source_fetch_failures),
            "source_fetch_failure_samples": refresh.source_fetch_failures[:25],
            "source_host_unavailable": "data.sec.gov" if refresh.data_host_unavailable else None,
            "source_candidate_count": len(refresh.active),
            "eligible_for_fundamentals": len(refresh.active) - len(refresh.policy_receipts),
            "pending_at_start": len(refresh.pending),
            "filing_evidence_targets": len(refresh.evidence_security_ids),
            "filing_coverage_renewals_due": len(refresh.coverage_due_ids),
            "filing_evidence_incomplete": len(refresh.incomplete_filing_evidence),
            "filing_evidence_incomplete_samples": refresh.incomplete_filing_evidence[:25],
            "classified_sectors": refresh.classified + len(refresh.classification_changes),
            "facts": refresh.facts_count,
            "unchanged_filing_inventory_renewals": refresh.inventory_renewals,
            "unchanged_filing_inventory_successors": refresh.inventory_successors,
            # Only the cross-session checks; other inventory differences are not counted.
            "cross_session_renewal_refusals": dict(
                sorted(refresh.inventory_renewal_refusals.items())
            ),
            "changed_fundamental_snapshots": refresh.changed_facts_count,
            "inputs_changed": changed,
            "cached_market_caps_refreshed": refresh.market_caps_refreshed,
            "eligibility_status": refresh.eligibility_after_market_caps.status,
            "eligibility_postcondition": refresh.eligibility_after_market_caps.as_payload(),
            "share_action_rollforward": refresh.share_action_rollforward,
            "stale_capital_reconciliation": refresh.capital_reconciliation,
            "phase_seconds": {key: round(value, 1) for key, value in refresh.phase_seconds.items()},
            "market_cap_share_actions_source": refresh.action_coverage.get("source_reference"),
        },
    )
