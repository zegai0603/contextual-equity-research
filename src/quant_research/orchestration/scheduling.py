import socket
from datetime import UTC, datetime, timedelta
from typing import Any

from dagster import (
    AssetKey,
    DagsterRunStatus,
    DefaultSensorStatus,
    RunRequest,
    RunsFilter,
    SkipReason,
    define_asset_job,
    sensor,
)
from quant_research.config import get_settings
from quant_research.db.session import SessionLocal, assert_database_schema_current
from quant_research.orchestration.fundamental_assets import daily_fundamental_refresh
from quant_research.orchestration.maintenance_assets import (
    account_equity,
    operational_retention,
    overlay_close,
    paper_lifecycle,
    strategy_layers,
)
from quant_research.orchestration.market_refresh_assets import (
    after_close_market_refresh,
    daily_reference_refresh,
)
from quant_research.orchestration.research_cycle_assets import (
    after_close_universe_scans,
    candidate_expiry_sweep,
    nightly_reconciliation,
    publish_daily_queue,
)
from quant_research.orchestration.source_assets import (
    earnings_calendar_capture,
    hourly_primary_ingestion,
)
from quant_research.services.operations import reconcile_stale_workflow_runs
from quant_research.services.research_recovery import daily_research_recovery

DAILY_RESEARCH_CONCURRENCY_TAG = "contextual/concurrency"
DAILY_RESEARCH_CONCURRENCY_VALUE = "daily_research"
BOUNDED_RESEARCH_TAGS = {
    DAILY_RESEARCH_CONCURRENCY_TAG: DAILY_RESEARCH_CONCURRENCY_VALUE,
    "contextual/bounded_fundamental_refresh": "true",
    # Normal 40-issuer passes took 741–962s; leave recovery time inside the
    # one-hour renewal reserve using the existing native run monitor.
    "dagster/max_runtime_seconds": "1800",
}

hourly_job = define_asset_job("hourly_ingestion_job", selection=[hourly_primary_ingestion])
earnings_calendar_job = define_asset_job(
    "earnings_calendar_job", selection=[earnings_calendar_capture]
)
daily_research_job = define_asset_job(
    "daily_research_job",
    selection=[
        daily_reference_refresh,
        after_close_market_refresh,
        daily_fundamental_refresh,
        after_close_universe_scans,
        publish_daily_queue,
        nightly_reconciliation,
    ],
    # Measured bounded source + full scan took 1818s; keep finite room for publication.
    tags=BOUNDED_RESEARCH_TAGS | {"dagster/max_runtime_seconds": "2400"},
)
preopen_fundamental_job = define_asset_job(
    "preopen_fundamental_job",
    selection=[daily_fundamental_refresh],
    tags=BOUNDED_RESEARCH_TAGS,
)
operational_retention_job = define_asset_job(
    "operational_retention_job",
    selection=[operational_retention],
    tags={DAILY_RESEARCH_CONCURRENCY_TAG: DAILY_RESEARCH_CONCURRENCY_VALUE},
)
paper_lifecycle_job = define_asset_job("paper_lifecycle_job", selection=[paper_lifecycle])
strategy_layers_job = define_asset_job("strategy_layers_job", selection=[strategy_layers])
overlay_close_job = define_asset_job("overlay_close_job", selection=[overlay_close])
account_equity_job = define_asset_job("account_equity_job", selection=[account_equity])
candidate_expiry_job = define_asset_job("candidate_expiry_job", selection=[candidate_expiry_sweep])


def provider_network_unavailable(host: str) -> str | None:
    """Why provider requests cannot start now, or None when the host resolves."""

    if not host:
        return None
    try:
        socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as error:
        return f"{host} does not resolve ({type(error).__name__})"
    return None


@sensor(
    job=daily_research_job,
    minimum_interval_seconds=60,
    default_status=DefaultSensorStatus.RUNNING,
)
def daily_research_recovery_sensor(context: Any) -> RunRequest | SkipReason:
    active_statuses = [
        DagsterRunStatus.QUEUED,
        DagsterRunStatus.NOT_STARTED,
        DagsterRunStatus.MANAGED,
        DagsterRunStatus.STARTING,
        DagsterRunStatus.STARTED,
        DagsterRunStatus.CANCELING,
    ]
    now = datetime.now(UTC)
    active_records = context.instance.get_run_records(
        filters=RunsFilter(
            tags={DAILY_RESEARCH_CONCURRENCY_TAG: DAILY_RESEARCH_CONCURRENCY_VALUE},
            statuses=active_statuses,
        ),
        limit=1,
    )
    if active_records:
        # The native run monitor owns worker liveness for every job type.
        return SkipReason(
            f"Daily research run {active_records[0].dagster_run.run_id} is already active"
        )

    assert_database_schema_current()
    with SessionLocal() as session:
        # Hard-killed workers cannot finish their rows; close them here, not only nightly.
        reconcile_stale_workflow_runs(
            session,
            now=now,
            stale_after=timedelta(hours=get_settings().stale_workflow_reconciliation_hours),
        )
        session.commit()
        recovery = daily_research_recovery(session, now)
    if recovery.complete:
        return SkipReason(
            f"Research for US session {recovery.target_session.isoformat()} is complete"
        )
    if recovery.retry_at is not None and now < recovery.retry_at:
        return SkipReason(f"Waiting to retry daily research at {recovery.retry_at.isoformat()}")
    # During an outage every pass fails and dead-letters each issuer it touches; one skip per
    # evaluation records the outage once and the pass starts as soon as the network returns.
    network_problem = provider_network_unavailable(get_settings().network_preflight_host)
    if network_problem is not None:
        return SkipReason(f"Waiting for the network: {network_problem}")

    retry_bucket = int(now.timestamp() // 300)
    first_stage = recovery.remaining_stages[0]
    return RunRequest(
        run_key=(
            f"daily-research-recovery-{recovery.target_session.isoformat()}-"
            f"{first_stage}-{retry_bucket}"
        ),
        tags={
            "contextual/recovery": "true",
            "contextual/research_session": recovery.target_session.isoformat(),
            **(
                {
                    "contextual/retry_fundamental_security_ids": ",".join(
                        recovery.priority_security_ids
                    ),
                    "dagster/priority": "1",
                }
                if recovery.priority_security_ids
                else {}
            ),
        },
        asset_selection=[AssetKey(stage) for stage in recovery.remaining_stages],
    )
