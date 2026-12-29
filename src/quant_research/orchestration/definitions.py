from dagster import DefaultScheduleStatus, Definitions, ScheduleDefinition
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
from quant_research.orchestration.scheduling import (
    account_equity_job,
    candidate_expiry_job,
    daily_research_job,
    daily_research_recovery_sensor,
    earnings_calendar_job,
    hourly_job,
    operational_retention_job,
    overlay_close_job,
    paper_lifecycle_job,
    preopen_fundamental_job,
    strategy_layers_job,
)
from quant_research.orchestration.source_assets import (
    earnings_calendar_capture,
    hourly_primary_ingestion,
)

defs = Definitions(
    assets=[
        hourly_primary_ingestion,
        earnings_calendar_capture,
        daily_reference_refresh,
        after_close_market_refresh,
        daily_fundamental_refresh,
        after_close_universe_scans,
        publish_daily_queue,
        nightly_reconciliation,
        candidate_expiry_sweep,
        operational_retention,
        paper_lifecycle,
        strategy_layers,
        overlay_close,
        account_equity,
    ],
    jobs=[
        hourly_job,
        earnings_calendar_job,
        daily_research_job,
        preopen_fundamental_job,
        paper_lifecycle_job,
        strategy_layers_job,
        overlay_close_job,
        account_equity_job,
        candidate_expiry_job,
        operational_retention_job,
    ],
    schedules=[
        ScheduleDefinition(
            job=hourly_job,
            cron_schedule="*/15 * * * *",
            default_status=DefaultScheduleStatus.RUNNING,
        ),
        ScheduleDefinition(
            job=daily_research_job,
            cron_schedule="20 16 * * 1-5",
            execution_timezone="America/New_York",
            default_status=DefaultScheduleStatus.RUNNING,
        ),
        ScheduleDefinition(
            job=earnings_calendar_job,
            cron_schedule="5 9,17 * * 1-5",
            execution_timezone="America/New_York",
            default_status=DefaultScheduleStatus.RUNNING,
        ),
        ScheduleDefinition(
            job=preopen_fundamental_job,
            cron_schedule="15 9 * * 1-5",
            execution_timezone="America/New_York",
            default_status=DefaultScheduleStatus.RUNNING,
        ),
        ScheduleDefinition(
            job=operational_retention_job,
            cron_schedule="30 3 * * *",
            execution_timezone="America/New_York",
            default_status=DefaultScheduleStatus.RUNNING,
        ),
        # strategy_layers_job has no schedule here: the strategy server's crontab runs it
        # (deploy/strategy-server/crontab), and a second runner would trade the same account.
        # Nor has overlay_close_job, which trades that account in the session's last minutes.
        # Through the session for today's equity so far. Alpaca marks an account at after-hours
        # trades in the evening (its documents say until 22:00), so 22:15 reads the close again.
        ScheduleDefinition(
            job=account_equity_job,
            cron_schedule=["0,30 9-15 * * 1-5", "0 16 * * 1-5", "15 22 * * 1-5"],
            execution_timezone="America/New_York",
            default_status=DefaultScheduleStatus.RUNNING,
        ),
        ScheduleDefinition(
            job=paper_lifecycle_job,
            cron_schedule="*/5 * * * *",
            default_status=DefaultScheduleStatus.RUNNING,
        ),
        ScheduleDefinition(
            name="candidate_expiry_schedule",
            job=candidate_expiry_job,
            cron_schedule="*/5 * * * *",
            default_status=DefaultScheduleStatus.RUNNING,
        ),
    ],
    sensors=[daily_research_recovery_sensor],
)
