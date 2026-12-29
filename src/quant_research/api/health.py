"""One small operator health summary. Trading has its own gates in the services."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime
from quant_research.config import Settings
from quant_research.db.models import (
    Candidate,
    DeadLetter,
    PaperExecutionRecord,
    PaperPathKillEvent,
    Security,
    StrategyPosition,
    WorkflowRun,
)
from quant_research.domain.operations_schemas import HealthResponse
from quant_research.services.funnel_watch import funnel_attention
from quant_research.services.paper_execution import (
    ACTIVE_STATUSES,
    PaperExecutionService,
    connectivity_only_lock,
)

# Every WorkflowRun name written by a scheduled Dagster job (orchestration/definitions.py).
SCHEDULED_WORKFLOWS = (
    "hourly_primary_ingestion",
    "earnings_calendar_capture",
    "daily_reference_refresh",
    "after_close_market_refresh",
    "daily_fundamental_refresh",
    "after_close_universe_scans",
    "publish_daily_queue",
    "nightly_reconciliation",
    "candidate_expiry_sweep",
    "paper_lifecycle",
    "strategy_layers",
    "overlay_close",
    "account_equity",
    "operational_retention",
)
STRATEGY_WORKFLOWS = frozenset({"strategy_layers", "overlay_close"})
ERROR_PREVIEW_CHARS = 300
FUNDAMENTAL_BACKLOG_REASON = "blocked_fundamental_backlog"


def read_scheduler_heartbeat(session: Session) -> tuple[bool, datetime | None]:
    """Read the Dagster scheduler heartbeat through the narrow function granted to the API.

    Returns whether the read succeeded and the heartbeat, which is None before the first beat.
    """

    if session.get_bind().dialect.name != "postgresql":
        return False, None
    try:
        with session.begin_nested():
            heartbeat = session.scalar(text("SELECT dagster.contextual_scheduler_heartbeat()"))
    except SQLAlchemyError:
        return False, None
    return True, aware_datetime(heartbeat) if heartbeat is not None else None


def scheduler_health(
    readable: bool, heartbeat: datetime | None, *, now: datetime, max_age_seconds: int
) -> tuple[dict[str, Any], str | None]:
    age = max((now - heartbeat).total_seconds(), 0.0) if heartbeat is not None else None
    status = (
        "unavailable"
        if not readable
        else "missing"
        if age is None
        else "ok"
        if age <= max_age_seconds
        else "stale"
    )
    return {
        "status": status,
        "scheduler_heartbeat_at": heartbeat,
        "scheduler_heartbeat_age_seconds": age,
        "scheduler_heartbeat_max_age_seconds": max_age_seconds,
    }, (None if status == "ok" else f"scheduler_heartbeat_{status}")


def _run_reason(metrics: dict[str, Any] | None) -> tuple[str | None, dict[str, int] | None]:
    """The run's metrics status and, for a fundamental backlog, how many issuers remain."""

    metrics = metrics or {}
    reason = metrics.get("status")
    if not isinstance(reason, str):
        return None, None
    if reason != FUNDAMENTAL_BACKLOG_REASON:
        return reason, None
    # Keys written by checkpoint_metrics() in orchestration/fundamental_assets.py.
    remaining = metrics.get("remaining_security_ids")
    retrying = metrics.get("retry_security_ids")
    if not isinstance(remaining, list) or not isinstance(retrying, list):
        return reason, None
    return reason, {"queued": len(remaining), "failing": len(retrying)}


def _latest_workflows(session: Session) -> dict[str, dict[str, Any] | None]:
    workflows: dict[str, dict[str, Any] | None] = {}
    for name in SCHEDULED_WORKFLOWS:
        run = session.scalar(
            select(WorkflowRun)
            .where(WorkflowRun.workflow_name == name)
            .order_by(WorkflowRun.started_at.desc())
            .limit(1)
        )
        if run is None:
            workflows[name] = None
            continue
        reason, backlog = _run_reason(run.metrics)
        workflows[name] = {
            "status": run.status,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "error": (run.error_message or run.error_type or "")[:ERROR_PREVIEW_CHARS] or None,
            "reason": reason,
            "backlog": backlog,
        }
    return workflows


def _data_counts(session: Session) -> dict[str, int]:
    queries = {
        "active_securities": select(func.count())
        .select_from(Security)
        .where(Security.active_to.is_(None)),
        "candidates": select(func.count()).select_from(Candidate),
        "paper_executions": select(func.count()).select_from(PaperExecutionRecord),
        "active_paper_orders": select(func.count())
        .select_from(PaperExecutionRecord)
        .where(PaperExecutionRecord.status.in_(ACTIVE_STATUSES)),
    }
    row = session.execute(
        select(*(query.scalar_subquery().label(name) for name, query in queries.items()))
    ).one()
    return {name: int(getattr(row, name) or 0) for name in queries}


def build_health_response(
    session: Session, settings: Settings, *, now: datetime | None = None
) -> HealthResponse:
    now = now or datetime.now(UTC)
    attention: list[str] = []

    readable, heartbeat = read_scheduler_heartbeat(session)
    orchestrator, heartbeat_problem = scheduler_health(
        readable,
        heartbeat,
        now=now,
        max_age_seconds=settings.dagster_scheduler_heartbeat_max_age_seconds,
    )
    workflows = _latest_workflows(session)
    # The strategy server runs its jobs from cron: no scheduler has ever beaten there and the
    # research cycle has never run. Only that pair is not a fault.
    cron_host = orchestrator["status"] == "missing" and workflows["paper_lifecycle"] is None
    if heartbeat_problem and not cron_host:
        attention.append(heartbeat_problem)

    # The strategy jobs run only on the cron host; where the research cycle runs, their latest
    # rows date from before the move and can never be superseded.
    ignored = set() if cron_host else STRATEGY_WORKFLOWS
    attention.extend(
        f"workflow_failed:{name}"
        for name, run in workflows.items()
        if run is not None and run["status"] == "failed" and name not in ignored
    )
    # Blocked is an outage too, except bounded fundamental catch-up (the web's runResult rule).
    # strategy_layers keeps its own item below.
    attention.extend(
        f"workflow_blocked:{name}"
        for name, run in workflows.items()
        if run is not None
        and run["status"].startswith("blocked")
        and run["reason"] != FUNDAMENTAL_BACKLOG_REASON
        and name not in ignored | {"strategy_layers"}
    )
    # A strategy run that lost its keys or has a failing position ends "blocked", not failed.
    strategy_run = workflows["strategy_layers"]
    if cron_host and strategy_run is not None and strategy_run["status"] == "blocked":
        attention.append("strategy_layers_blocked")
    # Silent stalls: every run succeeds while a stage has stopped producing anything.
    attention.extend(funnel_attention(session, now))

    # Control reads never contact the broker, so no clients are needed.
    control = PaperExecutionService(session, settings, None, None).control_state()  # type: ignore[arg-type]
    last_event = control["last_control_event"]
    if (
        last_event is not None
        and last_event["action"] == "disable"
        and last_event["reviewer"] == "system"
    ):
        # Human stops are deliberate; only automatic locks need attention.
        attention.append(
            "paper_connectivity_lock"
            if connectivity_only_lock(last_event["reason"])
            else "paper_automatic_lock"
        )
    if "unresolved_execution_reconciliation" in control["blocking_failures"]:
        attention.append("paper_reconciliation_blocked")
    # A position in error (an exit that ended short after its retry) holds shares with no exit;
    # one whose replacement stop Alpaca refused holds shares with no stop until a retry lands.
    if session.scalar(
        select(StrategyPosition.id)
        .where(
            (StrategyPosition.status == "error")
            | (
                (StrategyPosition.status == "open")
                & StrategyPosition.details["stop_refused"].as_string().is_not(None)
            )
        )
        .limit(1)
    ):
        attention.append("strategy_position_error")
    # A killed layer takes no new entries and never releases itself.
    attention.extend(
        f"strategy_layer_killed:{layer}"
        for layer in session.scalars(
            select(PaperPathKillEvent.path)
            .where(PaperPathKillEvent.path.in_(select(StrategyPosition.layer)))
            .order_by(PaperPathKillEvent.path)
        )
    )

    dead_letters = (
        session.scalar(
            select(func.count()).select_from(DeadLetter).where(DeadLetter.resolved_at.is_(None))
        )
        or 0
    )
    return HealthResponse.model_validate(
        {
            "status": "degraded" if attention else "ok",
            "attention": attention,
            "source_revision": settings.source_revision,
            "generated_at": now,
            "orchestrator": orchestrator,
            "workflows": workflows,
            "paper_control": control,
            "unresolved_dead_letters": int(dead_letters),
            "data_counts": _data_counts(session),
        }
    )
