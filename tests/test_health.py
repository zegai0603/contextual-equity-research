import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from quant_research.api import health
from quant_research.api.main import app
from quant_research.db.models import (
    DeadLetter,
    PaperExecutionControlEvent,
    PaperPathKillEvent,
    StrategyPosition,
    WorkflowRun,
)
from quant_research.db.session import get_session
from quant_research.services.paper_execution import AUTOMATIC_LOCK_PREFIX

ORCHESTRATION = Path(health.__file__).parents[1] / "orchestration"


@pytest.fixture
def client(session: Session) -> Iterator[TestClient]:
    app.dependency_overrides[get_session] = lambda: session
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


def _healthy_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "read_scheduler_heartbeat", lambda _: (True, datetime.now(UTC)))


def test_startup_needs_no_dependencies() -> None:
    with TestClient(app) as test_client:
        assert test_client.get("/startup").json() == {"status": "alive"}


def test_scheduled_workflows_match_every_tracked_dagster_workflow() -> None:
    tracked = {
        name
        for path in ORCHESTRATION.glob("*.py")
        for name in re.findall(r'tracked_workflow\(\s*"(\w+)"', path.read_text())
    }
    assert set(health.SCHEDULED_WORKFLOWS) == tracked


def test_the_server_crontab_runs_real_jobs_and_alone_schedules_the_strategy_layers() -> None:
    from quant_research.orchestration.definitions import defs

    crontab = (ORCHESTRATION.parents[2] / "deploy/strategy-server/crontab").read_text()
    cron_jobs = set(re.findall(r"run-job\.sh (\w+)", crontab))

    assert "strategy_layers_job" in cron_jobs
    assert cron_jobs <= {job.name for job in defs.jobs or []}
    # A Dagster schedule for it would be a second runner on the same account.
    assert "strategy_layers_job" not in {item.job_name for item in defs.schedules or []}


def test_health_reports_an_empty_installation(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    # SQLite has no Dagster schema, so the scheduler heartbeat cannot be read.
    assert body["status"] == "degraded"
    assert body["attention"] == ["scheduler_heartbeat_unavailable"]
    assert body["orchestrator"]["status"] == "unavailable"
    assert body["workflows"] == dict.fromkeys(health.SCHEDULED_WORKFLOWS)
    assert body["paper_control"]["kill_switch"] == "locked"
    assert body["unresolved_dead_letters"] == 0
    assert body["data_counts"] == {
        "active_securities": 1,
        "candidates": 0,
        "paper_executions": 0,
        "active_paper_orders": 0,
    }


def test_a_host_that_runs_its_jobs_from_cron_is_not_degraded_for_having_no_scheduler(
    session: Session, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "read_scheduler_heartbeat", lambda _: (True, None))

    body = client.get("/health").json()

    assert (body["status"], body["orchestrator"]["status"]) == ("ok", "missing")

    # A strategy run that ends blocked exits cleanly, so health is what reports it.
    session.add(
        WorkflowRun(
            workflow_name="strategy_layers",
            status="blocked",
            started_at=datetime.now(UTC),
            metrics={"status": "blocked_position_errors"},
        )
    )
    session.commit()
    assert client.get("/health").json()["attention"] == ["strategy_layers_blocked"]

    # Where the research cycle has run, a scheduler that never beat is a fault, and the strategy
    # rows left from before the move to the server are not this host's to report.
    session.add_all(
        [
            WorkflowRun(
                workflow_name="paper_lifecycle", status="succeeded", started_at=datetime.now(UTC)
            ),
            WorkflowRun(
                workflow_name="overlay_close", status="failed", started_at=datetime.now(UTC)
            ),
        ]
    )
    session.commit()

    assert client.get("/health").json()["attention"] == ["scheduler_heartbeat_missing"]


def test_a_killed_layer_needs_attention_and_a_killed_research_path_does_not(
    session: Session, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _healthy_scheduler(monkeypatch)
    now = datetime.now(UTC)
    session.add(
        StrategyPosition(
            layer="drift_long",
            ticker="TEST",
            sector_ticker="XLK",
            accession="a-1",
            status="open",
            signal_date=now.date(),
            entry_date=now.date(),
            weight=0.05,
            details={},
        )
    )
    session.add_all(
        PaperPathKillEvent(path=path, reason="drawdown_above_limit", tripped_at=now, evidence={})
        for path in ("drift_long", "reverse_expectations")
    )
    session.commit()

    assert client.get("/health").json()["attention"] == ["strategy_layer_killed:drift_long"]


def test_health_is_ok_when_nothing_needs_attention(
    session: Session, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _healthy_scheduler(monkeypatch)
    now = datetime.now(UTC)
    session.add_all(
        [
            WorkflowRun(
                workflow_name="paper_lifecycle",
                status="failed",
                started_at=now - timedelta(minutes=10),
                finished_at=now - timedelta(minutes=9),
                error_message="broker timeout",
            ),
            # The latest run decides the workflow's status.
            WorkflowRun(
                workflow_name="paper_lifecycle",
                status="succeeded",
                started_at=now - timedelta(minutes=5),
                finished_at=now - timedelta(minutes=4),
            ),
            DeadLetter(job_name="j", exception_type="E", exception_message="m"),
            DeadLetter(job_name="j", exception_type="E", exception_message="m", resolved_at=now),
            PaperExecutionControlEvent(
                action="disable", reason="operator stop", reviewer="cli:me", confirmation_hash="0"
            ),
        ]
    )
    session.commit()

    body = client.get("/health").json()

    assert body["status"] == "ok"
    assert body["attention"] == []
    assert body["orchestrator"]["status"] == "ok"
    assert body["workflows"]["paper_lifecycle"]["status"] == "succeeded"
    assert body["workflows"]["paper_lifecycle"]["error"] is None
    # A human stop is deliberate and does not degrade health.
    assert body["paper_control"]["last_control_event"]["reviewer"] == "cli:me"
    assert body["unresolved_dead_letters"] == 1


def test_health_flags_failed_workflows_and_automatic_paper_locks(
    session: Session, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _healthy_scheduler(monkeypatch)
    session.add_all(
        [
            WorkflowRun(
                workflow_name="publish_daily_queue",
                status="failed",
                finished_at=datetime.now(UTC),
                error_type="RuntimeError",
                error_message="x" * 1000,
            ),
            PaperExecutionControlEvent(
                action="disable",
                reason=f"{AUTOMATIC_LOCK_PREFIX}portfolio_sync:ConnectError",
                reviewer="system",
                confirmation_hash="0",
            ),
        ]
    )
    session.commit()

    body = client.get("/health").json()

    assert body["status"] == "degraded"
    assert body["attention"] == ["workflow_failed:publish_daily_queue", "paper_connectivity_lock"]
    assert body["workflows"]["publish_daily_queue"]["error"] == "x" * health.ERROR_PREVIEW_CHARS


def test_health_flags_blocked_runs_except_a_fundamental_backlog(
    session: Session, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _healthy_scheduler(monkeypatch)
    now = datetime.now(UTC)
    session.add_all(
        [
            WorkflowRun(
                workflow_name="daily_fundamental_refresh",
                status="blocked",
                started_at=now,
                finished_at=now,
                metrics={
                    "status": "blocked_fundamental_backlog",
                    "remaining_security_ids": ["a", "b", "c"],
                    "completed_security_ids": ["d"],
                    "retry_security_ids": ["e"],
                },
            ),
            WorkflowRun(
                workflow_name="publish_daily_queue",
                status="blocked",
                started_at=now,
                finished_at=now,
                metrics={"status": "blocked_research_inputs"},
            ),
            WorkflowRun(
                workflow_name="paper_lifecycle",
                status="succeeded",
                started_at=now,
                finished_at=now,
                metrics={"result": "None"},
            ),
        ]
    )
    session.commit()

    body = client.get("/health").json()

    # A fundamental backlog is catch-up, not attention; any other blocked run is.
    assert body["status"] == "degraded"
    assert body["attention"] == ["workflow_blocked:publish_daily_queue"]
    fundamental = body["workflows"]["daily_fundamental_refresh"]
    assert fundamental["status"] == "blocked"
    assert fundamental["reason"] == "blocked_fundamental_backlog"
    assert fundamental["backlog"] == {"queued": 3, "failing": 1}
    queue = body["workflows"]["publish_daily_queue"]
    assert (queue["reason"], queue["backlog"]) == ("blocked_research_inputs", None)
    lifecycle = body["workflows"]["paper_lifecycle"]
    assert (lifecycle["reason"], lifecycle["backlog"]) == (None, None)


def test_fundamental_backlog_without_queue_lists_has_no_counts() -> None:
    assert health._run_reason({"status": "blocked_fundamental_backlog"}) == (
        "blocked_fundamental_backlog",
        None,
    )
    assert health._run_reason(None) == (None, None)


@pytest.mark.parametrize(
    ("readable", "age_seconds", "status"),
    [(True, 30, "ok"), (True, 600, "stale"), (True, None, "missing"), (False, None, "unavailable")],
)
def test_scheduler_heartbeat_classification(
    readable: bool, age_seconds: int | None, status: str
) -> None:
    now = datetime.now(UTC)
    heartbeat = now - timedelta(seconds=age_seconds) if age_seconds is not None else None

    component, problem = health.scheduler_health(readable, heartbeat, now=now, max_age_seconds=180)

    assert component["status"] == status
    assert problem == (None if status == "ok" else f"scheduler_heartbeat_{status}")


def test_heartbeat_failure_rolls_back_only_its_savepoint() -> None:
    rolled_back = []

    class FailingPostgresSession:
        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        @contextmanager
        def begin_nested(self):
            try:
                yield
            except SQLAlchemyError:
                rolled_back.append(True)
                raise

        def scalar(self, _statement):
            raise SQLAlchemyError("permission denied")

    assert health.read_scheduler_heartbeat(FailingPostgresSession()) == (False, None)  # type: ignore[arg-type]
    assert rolled_back == [True]


def test_health_is_unavailable_without_a_database() -> None:
    class UnavailableSession:
        def execute(self, _statement):
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    app.dependency_overrides[get_session] = UnavailableSession
    try:
        with TestClient(app) as test_client:
            response = test_client.get("/health")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 503
    assert response.json() == {"detail": "database_unavailable"}
