from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from quant_research.db.models import WorkflowRun
from quant_research.services.research_recovery import (
    DAILY_RESEARCH_STAGES,
    daily_research_recovery,
)

NOW = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
TARGET = date(2026, 8, 11).isoformat()


def test_recovery_excludes_history_and_large_diagnostics_at_database_boundary(session: Session):
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        session.add(
            WorkflowRun(
                workflow_name=stage,
                started_at=NOW - timedelta(minutes=20 - index),
                finished_at=NOW - timedelta(minutes=19 - index),
                status="succeeded",
                metrics={"research_session": TARGET, "diagnostics": "x" * 100_000},
            )
        )
    for metrics in ({"research_session": "2026-08-10"}, {}, None, [], "bad"):
        session.add(
            WorkflowRun(
                workflow_name="daily_fundamental_refresh",
                started_at=NOW,
                finished_at=NOW,
                status="failed",
                metrics=metrics,
            )
        )
    session.commit()
    session.expunge_all()
    selected = []

    def observe(orm_execute_state):
        statement = orm_execute_state.statement
        if "workflow_runs" not in str(statement):
            return None
        result = orm_execute_state.invoke_statement().freeze()
        selected.extend(result.data)
        return result()

    event.listen(session, "do_orm_execute", observe, retval=True)
    try:
        assert daily_research_recovery(session, NOW).complete
    finally:
        event.remove(session, "do_orm_execute", observe)
    # Reference aggregation and latest policy deferral each add one narrow row.
    assert len(selected) == len(DAILY_RESEARCH_STAGES) + 2
    assert len(repr(selected)) < 2_000
    assert not any(isinstance(item, WorkflowRun) for item in session.identity_map.values())


@pytest.mark.parametrize("remaining", [None, [], {}, "", 0, False, ["issuer"], {"bad": 1}, "bad"])
def test_projected_remaining_ids_preserve_backlog_truthiness(session: Session, remaining):
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[:2]):
        session.add(
            WorkflowRun(
                workflow_name=stage,
                started_at=NOW - timedelta(minutes=10 - index),
                finished_at=NOW - timedelta(minutes=9 - index),
                status="succeeded",
                metrics={"research_session": TARGET},
            )
        )
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=NOW - timedelta(minutes=1),
            finished_at=NOW,
            status="blocked",
            metrics={
                "research_session": TARGET,
                "remaining_security_ids": remaining,
                "status": "blocked_fundamental_backlog",
            },
        )
    )
    session.commit()
    expected = None if remaining else NOW + timedelta(minutes=5)
    assert daily_research_recovery(session, NOW).retry_at == expected


@pytest.mark.parametrize("changed", [False, None, 0, "false", {}, []])
def test_projected_inputs_changed_preserves_false_identity(session: Session, changed):
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        session.add(
            WorkflowRun(
                workflow_name=stage,
                started_at=NOW - timedelta(minutes=20 - index),
                finished_at=NOW - timedelta(minutes=19 - index),
                status="succeeded",
                metrics={"research_session": TARGET},
            )
        )
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=NOW - timedelta(minutes=2),
            finished_at=NOW - timedelta(minutes=1),
            status="blocked",
            metrics={
                "research_session": TARGET,
                "backlog_remaining": True,
                "inputs_changed": changed,
            },
        )
    )
    session.commit()
    expected = ("daily_fundamental_refresh",) if changed is False else DAILY_RESEARCH_STAGES[2:]
    assert daily_research_recovery(session, NOW).remaining_stages == expected
