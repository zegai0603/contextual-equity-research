from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from dagster import DagsterInstance, DagsterRunStatus, build_asset_context, job, materialize
from quant_research.db.models import DeadLetter, WorkflowRun
from quant_research.orchestration import maintenance_assets, scheduling
from quant_research.orchestration.definitions import defs
from quant_research.services import operations
from quant_research.services.operations import prune_operational_rows

NOW = datetime(2026, 10, 19, 12, tzinfo=UTC)


def _run(name: str, status: str, finished_days_ago: float | None) -> WorkflowRun:
    finished = None if finished_days_ago is None else NOW - timedelta(days=finished_days_ago)
    return WorkflowRun(
        workflow_name=name,
        status=status,
        started_at=(finished or NOW) - timedelta(minutes=5),
        finished_at=finished,
    )


def _dead_letter(name: str, resolved_days_ago: float | None) -> DeadLetter:
    resolved = None if resolved_days_ago is None else NOW - timedelta(days=resolved_days_ago)
    return DeadLetter(
        job_name=name, exception_type="Error", exception_message="x", resolved_at=resolved
    )


def test_row_purge_honours_finished_failed_and_dead_letter_cutoffs(session) -> None:
    session.add_all(
        [
            _run("old-success", "succeeded", 31),
            _run("recent-success", "succeeded", 29),
            _run("old-blocked", "blocked", 31),
            _run("recent-failure", "failed", 89),
            _run("old-failure", "failed", 91),
            _run("unfinished", "running", None),
            _dead_letter("old-resolved", 31),
            _dead_letter("recent-resolved", 29),
            _dead_letter("unresolved", None),
        ]
    )
    session.flush()

    result = prune_operational_rows(
        session, now=NOW, workflow_days=30, failed_workflow_days=90, dead_letter_days=30
    )

    assert result == {"workflow_runs_deleted": 3, "resolved_dead_letters_deleted": 1}
    assert set(session.scalars(select(WorkflowRun.workflow_name))) == {
        "recent-success",
        "recent-failure",
        "unfinished",
    }
    assert set(session.scalars(select(DeadLetter.job_name))) == {"recent-resolved", "unresolved"}


def test_row_purge_is_bounded_oldest_first(session) -> None:
    session.add_all([_run(f"old-{age}", "succeeded", age) for age in (40, 50, 60)])
    session.add_all([_dead_letter(f"old-{age}", age) for age in (40, 50, 60)])
    session.flush()

    first = prune_operational_rows(session, now=NOW, workflow_days=30, dead_letter_days=30, limit=2)

    assert first == {"workflow_runs_deleted": 2, "resolved_dead_letters_deleted": 2}
    assert list(session.scalars(select(WorkflowRun.workflow_name))) == ["old-40"]
    assert list(session.scalars(select(DeadLetter.job_name))) == ["old-40"]


def test_schedule_and_job_keep_the_daily_research_queue_limit() -> None:
    assert scheduling.operational_retention_job.tags == {
        scheduling.DAILY_RESEARCH_CONCURRENCY_TAG: scheduling.DAILY_RESEARCH_CONCURRENCY_VALUE
    }
    (schedule,) = [
        item for item in defs.schedules or [] if item.job_name == "operational_retention_job"
    ]
    assert (schedule.cron_schedule, schedule.execution_timezone) == (
        "30 3 * * *",
        "America/New_York",
    )
    assert maintenance_assets.paper_lifecycle.op.retry_policy is None


def test_overlap_coalesces_without_a_workflow_row(monkeypatch) -> None:
    monkeypatch.setattr(maintenance_assets, "workflow_singleton", lambda *_: nullcontext(False))
    monkeypatch.setattr(operations, "WorkflowRunTracker", lambda *_: pytest.fail("no row"))
    with build_asset_context() as context:
        assert maintenance_assets.operational_retention(context) == {"status": "coalesced_overlap"}


def test_asset_purges_rows_and_only_old_finished_dagster_runs(session, monkeypatch, tmp_path):
    finished: list[tuple[str, dict]] = []

    class Tracker:
        def __init__(self, workflow_name, _orchestrator_run_id):
            assert workflow_name == "operational_retention"

        def finish(self, status, **kwargs):
            finished.append((status, kwargs.get("metrics") or {}))

    now = datetime.now(UTC)
    session.add_all(
        [
            WorkflowRun(
                workflow_name="old-success",
                status="succeeded",
                started_at=now - timedelta(days=40),
                finished_at=now - timedelta(days=40),
            ),
            WorkflowRun(
                workflow_name="stale", status="running", started_at=now - timedelta(days=1)
            ),
            DeadLetter(
                job_name="old",
                exception_type="Error",
                exception_message="x",
                resolved_at=now - timedelta(days=40),
            ),
        ]
    )
    session.commit()
    monkeypatch.setattr(operations, "WorkflowRunTracker", Tracker)
    monkeypatch.setattr(maintenance_assets, "workflow_singleton", lambda *_: nullcontext(True))
    monkeypatch.setattr(maintenance_assets, "assert_database_schema_current", lambda _: None)
    monkeypatch.setattr(maintenance_assets, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(
        maintenance_assets,
        "get_settings",
        lambda: SimpleNamespace(
            stale_workflow_reconciliation_hours=6,
            workflow_run_retention_days=30,
            failed_workflow_run_retention_days=90,
            resolved_dead_letter_retention_days=30,
            dagster_run_retention_days=30,
            retention_batch_size=2,
            feature_store_path=str(tmp_path / "data"),
        ),
    )

    @job
    def retention_probe():
        pass

    old = (now - timedelta(days=31)).replace(tzinfo=None)
    with DagsterInstance.ephemeral() as instance:
        stale = [
            instance.create_run_for_job(retention_probe, status=status)
            for status in (
                DagsterRunStatus.SUCCESS,
                DagsterRunStatus.FAILURE,
                DagsterRunStatus.STARTED,
            )
        ]
        recent = instance.create_run_for_job(retention_probe, status=DagsterRunStatus.SUCCESS)
        with instance.run_storage.connect() as connection:
            for run in stale:
                connection.execute(
                    text("UPDATE runs SET update_timestamp = :old WHERE run_id = :id"),
                    {"old": old, "id": run.run_id},
                )
        for run in [*stale, recent]:
            (tmp_path / "dagster" / "storage" / run.run_id).mkdir(parents=True)

        result = materialize([maintenance_assets.operational_retention], instance=instance)

        assert result.success
        output = result.output_for_node("operational_retention")
        assert output["workflow_runs_deleted"] == 1
        assert output["resolved_dead_letters_deleted"] == 1
        assert output["stale_workflow_runs_reconciled"] == 1
        assert output["dagster_runs_deleted"] == 2
        assert output["dagster_compute_log_directories_deleted"] == 2
        kept = {run.run_id for run in (stale[2], recent)}
        for run in [*stale, recent]:
            assert (instance.get_run_by_id(run.run_id) is not None) is (run.run_id in kept)
            assert (tmp_path / "dagster" / "storage" / run.run_id).exists() is (run.run_id in kept)
    assert finished == [("succeeded", output)]
    assert list(session.scalars(select(WorkflowRun.status))) == ["failed"]
