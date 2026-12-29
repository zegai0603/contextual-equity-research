from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, ParamSpec, TypeVar, cast
from uuid import UUID

from sqlalchemy import delete, or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.db.models import DeadLetter, WorkflowRun
from quant_research.db.session import SessionLocal

P = ParamSpec("P")
R = TypeVar("R")
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()
_RETRYABLE_TRANSACTION_SQLSTATES = frozenset({"40001", "40P01"})


def _advisory_lock_key(workflow_name: str) -> int:
    raw = hashlib.sha256(f"contextual:{workflow_name}".encode()).digest()[:8]
    return int.from_bytes(raw, byteorder="big", signed=True)


@contextmanager
def workflow_singleton(engine: Engine, workflow_name: str) -> Iterator[bool]:
    """Try a non-blocking singleton lock without holding a business transaction."""

    if engine.dialect.name == "postgresql":
        connection = engine.connect()
        key = _advisory_lock_key(workflow_name)
        acquired = bool(connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key}))
        try:
            yield acquired
        finally:
            if acquired:
                connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
            connection.close()
        return

    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.setdefault(workflow_name, threading.Lock())
    acquired = lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


def _transaction_sqlstate(error: OperationalError) -> str | None:
    original = error.orig
    code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    if code is None:
        code = getattr(getattr(original, "diag", None), "sqlstate", None)
    return str(code) if code is not None else None


def run_transaction_with_retry[T](
    session: Session,
    operation: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay_seconds: float = 0.1,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Commit one idempotent transaction with bounded PostgreSQL conflict retries."""

    if max_attempts < 1:
        raise ValueError("max_attempts must be at least one")
    if base_delay_seconds < 0:
        raise ValueError("base_delay_seconds cannot be negative")

    for attempt in range(1, max_attempts + 1):
        try:
            result = operation()
            session.commit()
            return result
        except OperationalError as error:
            session.rollback()
            retryable = _transaction_sqlstate(error) in _RETRYABLE_TRANSACTION_SQLSTATES
            if not retryable or attempt == max_attempts:
                raise
            sleep(base_delay_seconds * (2 ** (attempt - 1)))
    raise RuntimeError("transaction retry loop ended without a result")


class WorkflowRunTracker:
    """Persist workflow health independently from the business-data transaction."""

    def __init__(self, workflow_name: str, orchestrator_run_id: str | None = None) -> None:
        with SessionLocal() as session:
            row = WorkflowRun(
                workflow_name=workflow_name,
                orchestrator_run_id=orchestrator_run_id,
                started_at=utc_now(),
            )
            session.add(row)
            session.commit()
            self.run_id: UUID = row.id

    def finish(
        self,
        status: str,
        *,
        metrics: dict[str, Any] | None = None,
        error: BaseException | None = None,
    ) -> None:
        with SessionLocal() as session:
            row = session.get(WorkflowRun, self.run_id)
            if row is None:
                return
            row.status = status
            row.finished_at = utc_now()
            if metrics is not None:
                row.metrics = metrics
            if error is not None:
                row.error_type = type(error).__name__
                row.error_message = str(error)
            session.commit()


def run_id_from_context(context: Any) -> str | None:
    value = context.run.run_id
    return str(value) if value else None


def reconcile_stale_workflow_runs(
    session: Session,
    *,
    now: datetime | None = None,
    stale_after: timedelta = timedelta(hours=6),
    dry_run: bool = False,
) -> dict[str, int]:
    """Close application workflow rows that exceeded the operational run limit."""

    now = now or utc_now()
    cutoff = now - stale_after
    stale_runs = list(
        session.scalars(
            select(WorkflowRun).where(
                WorkflowRun.status == "running",
                WorkflowRun.started_at < cutoff,
            )
        )
    )
    if not dry_run:
        for run in stale_runs:
            run.status = "failed"
            run.finished_at = now
            run.error_type = "StaleWorkflowRun"
            run.error_message = (
                "workflow exceeded the operational run limit and was reconciled automatically"
            )
            run.metrics = {
                **(run.metrics or {}),
                # Not "reconciliation": paper lifecycle rows keep their broker result there.
                "stale_reconciliation": {
                    "reason": "stale_running_workflow",
                    "reconciled_at": now.isoformat(),
                    "stale_after_seconds": int(stale_after.total_seconds()),
                },
            }
    return {
        "stale_workflow_runs_reconciled": 0 if dry_run else len(stale_runs),
        "stale_workflow_runs_would_reconcile": len(stale_runs) if dry_run else 0,
    }


def prune_operational_rows(
    session: Session,
    *,
    now: datetime,
    workflow_days: int,
    failed_workflow_days: int | None = None,
    dead_letter_days: int,
    limit: int = 5_000,
) -> dict[str, int]:
    """Delete one bounded batch of finished workflow rows and resolved dead letters."""

    failed_days = workflow_days if failed_workflow_days is None else failed_workflow_days
    workflow_ids = list(
        session.scalars(
            select(WorkflowRun.id)
            .where(
                WorkflowRun.finished_at.is_not(None),
                or_(
                    (WorkflowRun.status != "failed")
                    & (WorkflowRun.finished_at < now - timedelta(days=workflow_days)),
                    (WorkflowRun.status == "failed")
                    & (WorkflowRun.finished_at < now - timedelta(days=failed_days)),
                ),
            )
            .order_by(WorkflowRun.finished_at, WorkflowRun.id)
            .limit(limit)
        )
    )
    dead_letter_ids = list(
        session.scalars(
            select(DeadLetter.id)
            .where(DeadLetter.resolved_at < now - timedelta(days=dead_letter_days))
            .order_by(DeadLetter.resolved_at, DeadLetter.id)
            .limit(limit)
        )
    )
    if workflow_ids:
        session.execute(delete(WorkflowRun).where(WorkflowRun.id.in_(workflow_ids)))
    if dead_letter_ids:
        session.execute(delete(DeadLetter).where(DeadLetter.id.in_(dead_letter_ids)))
    session.flush()
    return {
        "workflow_runs_deleted": len(workflow_ids),
        "resolved_dead_letters_deleted": len(dead_letter_ids),
    }


def tracked_workflow(workflow_name: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Record success, blocking, and uncaught failures for a Dagster asset."""

    def decorate(function: Callable[P, R]) -> Callable[P, R]:
        @wraps(function)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            context = args[0] if args else kwargs.get("context")
            tracker = WorkflowRunTracker(workflow_name, run_id_from_context(context))
            try:
                result = function(*args, **kwargs)
            except BaseException as error:
                tracker.finish("failed", error=error)
                raise
            metrics = (
                cast(dict[str, Any], result)
                if isinstance(result, dict)
                else {"result": str(result)}
            )
            status = (
                "blocked" if str(metrics.get("status", "")).startswith("blocked_") else "succeeded"
            )
            tracker.finish(status, metrics=metrics)
            return result

        return wrapped

    return decorate
