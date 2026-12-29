from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from dagster import AssetExecutionContext, asset
from quant_research.config import get_settings
from quant_research.db.models import DeadLetter, Security
from quant_research.db.session import SessionLocal, assert_database_schema_current
from quant_research.orchestration.support import daily_research_result
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.daily_universe_scans import (
    has_pending_universe_scan,
    run_resumable_universe_scans,
)
from quant_research.services.operations import (
    run_id_from_context,
    tracked_workflow,
    workflow_singleton,
)
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.research_recovery import research_session_from_context
from quant_research.services.review import ReviewService
from quant_research.storage import ObjectStore


@asset(
    group_name="detectors",
    deps=["daily_fundamental_refresh"],
    description="Run the reverse-expectations universe scan.",
)
@tracked_workflow("after_close_universe_scans")
def after_close_universe_scans(context: AssetExecutionContext) -> dict[str, Any]:
    with SessionLocal() as session:
        progress = run_resumable_universe_scans(
            session,
            datetime.now(UTC),
            research_session=research_session_from_context(context),
            workflow_run_id=run_id_from_context(context),
        )
        result = daily_research_result(context, progress)
        context.add_output_metadata(result)
        return result


@asset(
    group_name="publication",
    deps=[after_close_universe_scans],
    description="Publish at most five scored research candidates after market data refresh.",
)
@tracked_workflow("publish_daily_queue")
def publish_daily_queue(context: AssetExecutionContext) -> dict[str, Any]:
    assert_database_schema_current()
    with (
        SessionLocal() as session,
        workflow_singleton(session.get_bind().engine, "daily_universe_scans") as acquired,
    ):
        if not acquired or has_pending_universe_scan(session, datetime.now(UTC)):
            result = daily_research_result(context, {"status": "blocked_scan_backlog"})
            context.add_output_metadata(result)
            return result
        diagnostics: dict[str, Any] = {}
        candidates = ResearchPipeline(
            session,
            object_store=ObjectStore(get_settings()),
            model_provider=DeterministicModelProvider(),
        ).publish_daily_queue(
            limit=get_settings().daily_queue_limit,
            workflow_run_id=run_id_from_context(context),
            diagnostics=diagnostics,
        )
        ids = [str(candidate.id) for candidate in candidates]
        context.add_output_metadata(
            {"candidate_count": len(ids), "candidate_ids": ids, **diagnostics}
        )
        return daily_research_result(
            context,
            {
                "candidate_ids": ids,
                "limit": get_settings().daily_queue_limit,
                **diagnostics,
            },
        )


@asset(
    group_name="maintenance",
    deps=[publish_daily_queue],
    description="Expire stale candidates and audit universe coverage.",
)
@tracked_workflow("nightly_reconciliation")
def nightly_reconciliation(context: AssetExecutionContext) -> dict[str, Any]:
    assert_database_schema_current()
    with SessionLocal() as session:
        expired = ReviewService(session).expire_stale(
            actor="dagster",
            workflow_name="nightly_reconciliation",
            workflow_run_id=run_id_from_context(context),
        )
        missing_reference_data = (
            session.scalar(
                select(func.count())
                .select_from(Security)
                .where(
                    Security.active_to.is_(None),
                    Security.security_type.in_(["common_stock", "adr"]),
                    Security.last_price >= 2,
                    Security.avg_daily_dollar_volume >= 5_000_000,
                    Security.market_cap.is_(None),
                )
            )
            or 0
        )
        unresolved_failures = (
            session.scalar(
                select(func.count()).select_from(DeadLetter).where(DeadLetter.resolved_at.is_(None))
            )
            or 0
        )
        result = daily_research_result(
            context,
            {
                "expired_candidates": expired,
                "missing_reference_data": missing_reference_data,
                "unresolved_failures": unresolved_failures,
            },
        )
        context.add_output_metadata(result)
        return result


@asset(
    group_name="maintenance",
    description=(
        "Expire only overdue scored, daily-queue, or deferred candidates on a bounded cadence."
    ),
)
@tracked_workflow("candidate_expiry_sweep")
def candidate_expiry_sweep(context: AssetExecutionContext) -> dict[str, int]:
    assert_database_schema_current()
    with SessionLocal() as session:
        expired = ReviewService(session).expire_stale(
            actor="dagster",
            workflow_name="candidate_expiry_sweep",
            workflow_run_id=run_id_from_context(context),
        )
    result = {"expired_candidates": expired}
    context.add_output_metadata(result)
    return result
