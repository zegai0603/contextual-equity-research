from __future__ import annotations

import logging
from pathlib import Path
from time import time
from types import SimpleNamespace

import pytest
import yaml
from dagster._core.launcher.base import WorkerStatus
from dagster._daemon.monitoring.run_monitoring import (
    execute_run_monitoring_iteration,
    monitor_started_run,
)
from dagster._grpc.types import GetCurrentRunsResult
from dagster._serdes import serialize_value
from dagster._utils.error import SerializableErrorInfo

from dagster import DagsterEvent, DagsterInstance, DagsterRunStatus, job
from quant_research.orchestration.run_launcher import MonitoredDefaultRunLauncher


@pytest.fixture
def instance(tmp_path):
    configuration = yaml.safe_load(Path("dagster/dagster.yaml").read_text())
    # Exercise the real production launcher/monitor configuration using isolated SQLite.
    configuration["storage"] = {"sqlite": {"base_dir": str(tmp_path / "storage")}}
    (tmp_path / "dagster.yaml").write_text(yaml.safe_dump(configuration))
    with DagsterInstance.from_config(str(tmp_path)) as value:
        assert type(value.run_launcher) is MonitoredDefaultRunLauncher
        assert value.run_launcher.supports_check_run_worker_health
        yield value


def _started(instance, name="paper_lifecycle_job", age=301):
    @job(name=name)
    def definition():
        pass

    run = instance.create_run_for_job(definition)
    instance.report_dagster_event(
        DagsterEvent(event_type_value="PIPELINE_START", job_name=name),
        run.run_id,
        timestamp=time() - age,
    )
    return instance.get_run_by_id(run.run_id)


def _client(monkeypatch, instance, current_runs=(), error=None):
    response = serialize_value(
        GetCurrentRunsResult(current_runs=list(current_runs), serializable_error_info=error)
    )
    client = SimpleNamespace(get_current_runs=lambda: response)
    monkeypatch.setattr(instance.run_launcher, "_get_grpc_client_for_termination", lambda _: client)
    return client


@pytest.mark.parametrize(
    "name",
    [
        "daily_research_job",
        "preopen_fundamental_job",
        "paper_lifecycle_job",
        "hourly_ingestion_job",
        "operational_retention_job",
        "candidate_expiry_job",
    ],
)
def test_native_monitor_fails_absent_worker_for_every_job(instance, monkeypatch, name):
    run = _started(instance, name)
    _client(monkeypatch, instance)
    monitor_started_run(
        instance, None, instance.get_run_record_by_id(run.run_id), logging.getLogger("test")
    )
    assert instance.get_run_by_id(run.run_id).status == DagsterRunStatus.FAILURE


def test_healthy_worker_then_same_endpoint_restart_is_detected(instance, monkeypatch):
    run = _started(instance)
    client = _client(monkeypatch, instance, [run.run_id])
    assert instance.run_launcher.check_run_worker_health(run).status == WorkerStatus.RUNNING
    client.get_current_runs = lambda: serialize_value(
        GetCurrentRunsResult(current_runs=[], serializable_error_info=None)
    )
    assert instance.run_launcher.check_run_worker_health(run).status == WorkerStatus.NOT_FOUND


def test_recent_started_worker_is_not_failed_before_registry_registration(instance, monkeypatch):
    run = _started(instance, age=10)
    _client(monkeypatch, instance)
    monitor_started_run(
        instance, None, instance.get_run_record_by_id(run.run_id), logging.getLogger("test")
    )
    assert instance.get_run_by_id(run.run_id).status == DagsterRunStatus.STARTED
    assert (
        instance.run_launcher.check_run_worker_health(
            run.with_status(DagsterRunStatus.STARTING)
        ).status
        == WorkerStatus.RUNNING
    )


@pytest.mark.parametrize(
    "failure", ["rpc", "server_error", "missing_endpoint", "malformed_response"]
)
def test_native_monitor_retries_probe_errors_without_failing_run(instance, monkeypatch, failure):
    run = _started(instance)
    client = _client(monkeypatch, instance)
    if failure == "rpc":

        def unavailable():
            raise ConnectionError("transient RPC outage")

        client.get_current_runs = unavailable
    elif failure == "server_error":
        _client(
            monkeypatch,
            instance,
            error=SerializableErrorInfo(message="server busy", stack=[], cls_name="RuntimeError"),
        )
    elif failure == "malformed_response":
        client.get_current_runs = lambda: "invalid serialized payload"
    else:
        monkeypatch.setattr(
            instance.run_launcher, "_get_grpc_client_for_termination", lambda _: None
        )
    workspace = SimpleNamespace(instance=instance, create_request_context=lambda: None)
    results = list(execute_run_monitoring_iteration(workspace, logging.getLogger("test")))
    assert len(results) == 1 and results[0] is not None
    assert instance.get_run_by_id(run.run_id).status == DagsterRunStatus.STARTED


def test_native_monitor_rechecks_terminal_state_after_worker_registry_response(
    instance, monkeypatch
):
    run = _started(instance)
    client = _client(monkeypatch, instance)
    record = instance.get_run_record_by_id(run.run_id)

    def finished():
        instance.report_dagster_event(
            DagsterEvent(event_type_value="PIPELINE_SUCCESS", job_name=run.job_name), run.run_id
        )
        return serialize_value(GetCurrentRunsResult(current_runs=[], serializable_error_info=None))

    client.get_current_runs = finished
    monitor_started_run(instance, None, record, logging.getLogger("test"))
    assert instance.get_run_by_id(run.run_id).status == DagsterRunStatus.SUCCESS


@pytest.mark.parametrize(
    "runtime_tag,age,expired",
    [
        (None, 21601, True),
        ("100", 301, True),
        ("1000", 301, False),
        ("2400", 1819, False),
        ("2400", 2401, True),
        ("0", 21601, False),
    ],
)
@pytest.mark.parametrize("tag_name", ["dagster/max_runtime", "dagster/max_runtime_seconds"])
def test_native_runtime_deadline_survives_rpc_outage_with_tag_overrides(
    instance, monkeypatch, runtime_tag, age, expired, tag_name
):
    run = _started(instance, age=age)
    if runtime_tag is not None:
        instance.add_run_tags(run.run_id, {tag_name: runtime_tag})
        run = instance.get_run_by_id(run.run_id)
    client = _client(monkeypatch, instance)
    probes = []
    cancellations = []

    def unavailable():
        probes.append(run.run_id)
        raise ConnectionError("persistent RPC outage")

    def cancel_unavailable(run_id):
        cancellations.append(run_id)
        raise ConnectionError("cancellation endpoint unavailable")

    client.get_current_runs = unavailable
    monkeypatch.setattr(instance.run_launcher, "terminate", cancel_unavailable)
    workspace = SimpleNamespace(instance=instance, create_request_context=lambda: None)
    list(execute_run_monitoring_iteration(workspace, logging.getLogger("test")))
    current = instance.get_run_by_id(run.run_id)
    assert current.status == (DagsterRunStatus.FAILURE if expired else DagsterRunStatus.STARTED)
    assert cancellations == ([run.run_id] if expired else [])
    assert probes == ([] if expired else [run.run_id])
    # A second native iteration cannot repeat termination for a completed run.
    if expired:
        list(execute_run_monitoring_iteration(workspace, logging.getLogger("test")))
        assert cancellations == [run.run_id]


def test_completed_run_is_not_timed_out_from_stale_monitor_snapshot(instance, monkeypatch):
    run = _started(instance, age=21601)
    record = instance.get_run_record_by_id(run.run_id)
    instance.report_dagster_event(
        DagsterEvent(event_type_value="PIPELINE_SUCCESS", job_name=run.job_name), run.run_id
    )
    cancellations = []
    monkeypatch.setattr(
        instance.run_launcher, "terminate", lambda run_id: cancellations.append(run_id)
    )
    monitor_started_run(instance, None, record, logging.getLogger("test"))
    assert instance.get_run_by_id(run.run_id).status == DagsterRunStatus.SUCCESS
    assert cancellations == []
