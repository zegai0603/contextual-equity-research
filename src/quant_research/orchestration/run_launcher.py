"""Native Dagster monitoring for workers launched on the persistent code server."""

import logging
from time import time

from dagster._core.launcher.base import CheckRunHealthResult, WorkerStatus
from dagster._core.launcher.default_run_launcher import DefaultRunLauncher
from dagster._daemon.monitoring.run_monitoring import check_run_timeout
from dagster._grpc.types import GetCurrentRunsResult
from dagster._serdes import deserialize_value

from dagster import DagsterRun, DagsterRunStatus


class MonitoredDefaultRunLauncher(DefaultRunLauncher):
    @property
    def supports_check_run_worker_health(self) -> bool:
        return True

    def check_run_worker_health(self, run: DagsterRun) -> CheckRunHealthResult:
        # Native monitoring separately owns starting/canceling timeouts. A launch
        # can race registration in the server's execution registry.
        if run.status != DagsterRunStatus.STARTED:
            return CheckRunHealthResult(WorkerStatus.RUNNING)
        record = self._instance.get_run_record_by_id(run.run_id)
        if record is None or record.start_time is None:
            raise RuntimeError("Run start evidence is unavailable; retry worker monitoring")
        if record.dagster_run.status != DagsterRunStatus.STARTED:
            return CheckRunHealthResult(WorkerStatus.UNKNOWN, "Recorded run status changed")
        # Enforce the native deadline before a probe can fail. Reuse its tag
        # overrides, cancellation attempt and audit events instead of inventing
        # a timeout policy or treating an unreachable worker as dead.
        check_run_timeout(
            self._instance,
            record,
            logging.getLogger(__name__),
            float(self._instance.run_monitoring_max_runtime_seconds),
        )
        current = self._instance.get_run_by_id(run.run_id)
        if current is None or current.status != DagsterRunStatus.STARTED:
            # Native monitor rereads changed status before acting on non-running
            # health, so timeout enforcement cannot be repeated by its outer loop.
            return CheckRunHealthResult(WorkerStatus.UNKNOWN, "Recorded run status changed")
        if time() - record.start_time < self._instance.run_monitoring_start_timeout_seconds:
            return CheckRunHealthResult(WorkerStatus.RUNNING, "Within worker startup grace")
        client = self._get_grpc_client_for_termination(run.run_id)  # type: ignore[no-untyped-call]
        if client is None:
            raise RuntimeError("Run endpoint is unavailable; retry worker monitoring")
        # Exceptions deliberately reach the native per-run monitor handler. Its
        # UNKNOWN status would fail the run, even for a transient probe outage.
        result = deserialize_value(client.get_current_runs(), GetCurrentRunsResult)
        if result.serializable_error_info is not None:
            raise RuntimeError("Code server could not report current run workers")
        if run.run_id in result.current_runs:
            return CheckRunHealthResult(WorkerStatus.RUNNING)
        return CheckRunHealthResult(
            WorkerStatus.NOT_FOUND,
            "Run worker is absent from the responding code server's execution registry",
        )
