import asyncio
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dagster import (
    AssetExecutionContext,
    Backoff,
    DagsterRunStatus,
    RetryPolicy,
    RunsFilter,
    asset,
)
from quant_research.adapters.alpaca import (
    AlpacaPaperExecutionClient,
    AlpacaPaperPortfolioSource,
)
from quant_research.config import get_settings
from quant_research.db.session import SessionLocal, assert_database_schema_current, engine
from quant_research.services.account_equity import run_account_equity
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.operations import (
    prune_operational_rows,
    reconcile_stale_workflow_runs,
    run_id_from_context,
    tracked_workflow,
    workflow_singleton,
)
from quant_research.services.overlay_layer import run_overlay
from quant_research.services.paper_execution import PaperExecutionService
from quant_research.services.strategy_layers import run_strategy_layers


@asset(
    group_name="maintenance",
    description="Purge old workflow rows, resolved dead letters and finished Dagster runs.",
    retry_policy=RetryPolicy(max_retries=3, delay=30, backoff=Backoff.EXPONENTIAL),
)
def operational_retention(context: AssetExecutionContext) -> dict[str, Any]:
    with workflow_singleton(engine, "operational_retention") as acquired:
        result = (
            _tracked_operational_retention(context) if acquired else {"status": "coalesced_overlap"}
        )
    context.add_output_metadata(result)
    return result


@tracked_workflow("operational_retention")
def _tracked_operational_retention(context: AssetExecutionContext) -> dict[str, Any]:
    assert_database_schema_current(engine)
    settings = get_settings()
    now = datetime.now(UTC)
    with SessionLocal() as session:
        result: dict[str, Any] = reconcile_stale_workflow_runs(
            session,
            now=now,
            stale_after=timedelta(hours=settings.stale_workflow_reconciliation_hours),
        )
        result |= prune_operational_rows(
            session,
            now=now,
            workflow_days=settings.workflow_run_retention_days,
            failed_workflow_days=settings.failed_workflow_run_retention_days,
            dead_letter_days=settings.resolved_dead_letter_retention_days,
            limit=settings.retention_batch_size,
        )
        session.commit()
    old_runs = context.instance.get_runs(
        filters=RunsFilter(
            updated_before=now - timedelta(days=settings.dagster_run_retention_days),
            statuses=[
                DagsterRunStatus.SUCCESS,
                DagsterRunStatus.FAILURE,
                DagsterRunStatus.CANCELED,
            ],
        ),
        limit=settings.retention_batch_size,
        ascending=True,
    )
    compute_logs = Path(settings.feature_store_path).parent / "dagster" / "storage"
    result["dagster_runs_deleted"] = result["dagster_compute_log_directories_deleted"] = 0
    for run in old_runs:
        if run.run_id == context.run.run_id:
            continue
        context.instance.delete_run(run.run_id)
        result["dagster_runs_deleted"] += 1
        if (compute_logs / run.run_id).is_dir():
            shutil.rmtree(compute_logs / run.run_id)
            result["dagster_compute_log_directories_deleted"] += 1
    return result


@asset(
    group_name="execution",
    description="Run the autonomous Alpaca paper lifecycle and lock on ambiguity.",
)
def paper_lifecycle(context: AssetExecutionContext) -> dict[str, Any]:
    """Coalesce overlaps before recording workflow health or creating broker clients."""

    with workflow_singleton(engine, "paper_lifecycle") as acquired:
        if not acquired:
            result = {
                "environment": "paper",
                "status": "coalesced_overlap",
                "checked": 0,
            }
        else:
            result = _tracked_paper_lifecycle(context)
    context.add_output_metadata(result)
    return result


@tracked_workflow("paper_lifecycle")
def _tracked_paper_lifecycle(context: AssetExecutionContext) -> dict[str, Any]:
    return _run_paper_lifecycle_once(context)


def _run_paper_lifecycle_once(context: AssetExecutionContext) -> dict[str, Any]:
    """Run one paper lifecycle after its caller has acquired the singleton."""

    assert_database_schema_current(engine)
    settings = get_settings()
    if (
        not settings.paper_execution_enabled
        or not settings.alpaca_api_key
        or not settings.alpaca_api_secret
    ):
        return {"environment": "paper", "status": "disabled", "checked": 0}
    client = AlpacaPaperExecutionClient(settings.alpaca_api_key, settings.alpaca_api_secret)
    portfolio = AlpacaPaperPortfolioSource(settings.alpaca_api_key, settings.alpaca_api_secret)

    async def run() -> dict[str, Any]:
        try:
            with SessionLocal() as session:
                if settings.autonomous_paper_enabled:
                    return await AutonomousPaperService(
                        session,
                        settings,
                        client,
                        portfolio,
                        workflow_run_id=run_id_from_context(context),
                    ).run_cycle()
                return await PaperExecutionService(session, settings, client, portfolio).reconcile()
        finally:
            await client.close()
            await portfolio.client.close()

    return asyncio.run(run())


@asset(
    group_name="execution",
    description="Trade the drift layer and the overlay on the mix Alpaca Paper account.",
)
def strategy_layers(context: AssetExecutionContext) -> dict[str, Any]:
    with workflow_singleton(engine, "strategy_layers") as acquired:
        result = _tracked_strategy_layers(context) if acquired else {"status": "coalesced_overlap"}
    context.add_output_metadata(result)
    return result


@tracked_workflow("strategy_layers")
def _tracked_strategy_layers(context: AssetExecutionContext) -> dict[str, Any]:
    assert_database_schema_current(engine)
    settings = get_settings()
    if not settings.sec_user_agent or settings.market_data_keys is None:
        return {"status": "blocked_missing_sec_or_alpaca_credentials"}

    async def run() -> dict[str, Any]:
        # The overlay runs even when the drift pass fails; either failure fails the job, so
        # the server alerts.
        try:
            result = await run_strategy_layers(settings)
        finally:
            overlay = await run_overlay(settings)
        return result | {"overlay": overlay}

    return asyncio.run(run())


@asset(
    group_name="execution",
    description="Set or undo the overlay's month-end tilt in the session's last 15 minutes.",
)
def overlay_close(context: AssetExecutionContext) -> dict[str, Any]:
    with workflow_singleton(engine, "overlay_close") as acquired:
        result = _tracked_overlay_close(context) if acquired else {"status": "coalesced_overlap"}
    context.add_output_metadata(result)
    return result


@tracked_workflow("overlay_close")
def _tracked_overlay_close(context: AssetExecutionContext) -> dict[str, Any]:
    assert_database_schema_current(engine)
    settings = get_settings()
    if not settings.sec_user_agent or settings.market_data_keys is None:
        return {"status": "blocked_missing_sec_or_alpaca_credentials"}

    async def run() -> dict[str, Any]:
        result = await run_overlay(settings, closing=True)
        # The buys need the sale's cash, so pass again once a sale has had time to fill; the
        # later cron runs are the retry if it has not.
        if any(order["side"] == "sell" for order in result.get("orders", {}).values()):
            await asyncio.sleep(20)
            second = await run_overlay(settings, closing=True)
            # Past the closing minutes the second pass is only a status; keep the orders.
            result = second if "orders" in second else result
        return result

    return asyncio.run(run())


@asset(
    group_name="execution",
    description="Record each paper account's daily equity for the console's performance chart.",
)
def account_equity(context: AssetExecutionContext) -> dict[str, Any]:
    with workflow_singleton(engine, "account_equity") as acquired:
        result = _tracked_account_equity(context) if acquired else {"status": "coalesced_overlap"}
    context.add_output_metadata(result)
    return result


@tracked_workflow("account_equity")
def _tracked_account_equity(context: AssetExecutionContext) -> dict[str, Any]:
    assert_database_schema_current(engine)
    return asyncio.run(run_account_equity(get_settings()))
