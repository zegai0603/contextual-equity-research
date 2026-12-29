from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from quant_research.db.models import DetectorRun, FundamentalSnapshot, Security, WorkflowRun
from quant_research.domain.enums import DetectorType
from quant_research.orchestration import research_cycle_assets
from quant_research.services import research_recovery
from quant_research.services.research_recovery import DAILY_RESEARCH_STAGES, daily_research_recovery
from tests.test_partial_research_entry_gate import (
    _overlapping_refresh,
)
from tests.test_partial_research_entry_gate import (
    partial_research as partial_research,
)

NOW = datetime(2026, 10, 14, 21, 0, tzinfo=UTC)
SCAN = "after_close_universe_scans"
SOURCE = "daily_fundamental_refresh"


def _workflow(session, name, finished, *, status="succeeded", metrics=None):
    run = WorkflowRun(
        workflow_name=name,
        started_at=finished - timedelta(seconds=1),
        finished_at=finished,
        status=status,
        metrics={"research_session": finished.date().isoformat()} | (metrics or {}),
    )
    session.add(run)
    session.commit()
    return run


def _chain(session, *, backlog=False):
    runs = {}
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        runs[stage] = _workflow(
            session,
            stage,
            NOW - timedelta(minutes=20 - index),
            status="blocked" if backlog and stage == SOURCE else "succeeded",
            metrics=(
                {
                    "status": "blocked_fundamental_backlog",
                    "backlog_remaining": True,
                    "inputs_changed": False,
                }
                if backlog and stage == SOURCE
                else None
            ),
        )
    return runs


def _pending(session, as_of=NOW - timedelta(minutes=10)):
    run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version="fixture",
        as_of=as_of,
        universe_as_of=as_of,
        status="running",
        input_manifest={
            "checkpoint_contract": "daily-universe-scan.v1",
            "scan_round_id": str(uuid4()),
            "cohort_security_ids": [str(session.scalar(select(Security.id)))],
            "cursor": 0,
        },
    )
    session.add(run)
    session.commit()
    return run


@pytest.mark.parametrize("source_changed", [False, True])
def test_pending_scan_continues_despite_source_backlog_and_renewal(session, source_changed):
    _chain(session)
    checkpoint = _pending(session)
    manifest = checkpoint.input_manifest.copy()
    _workflow(session, SCAN, NOW - timedelta(minutes=8), status="blocked")
    _workflow(
        session,
        SOURCE,
        NOW - timedelta(minutes=1),
        status="blocked",
        metrics={"backlog_remaining": True, "inputs_changed": source_changed},
    )

    result = daily_research_recovery(session, NOW)

    assert result.remaining_stages == DAILY_RESEARCH_STAGES[3:]
    assert result.priority_security_ids == ()
    assert checkpoint.input_manifest == manifest


def test_pending_scan_alternates_with_held_source_priority(session, monkeypatch):
    _chain(session, backlog=True)
    _pending(session)
    identity = session.scalar(select(Security.id))
    monkeypatch.setattr(research_recovery, "held_action_coverage_due_ids", lambda *_: {identity})
    monkeypatch.setattr(research_recovery, "new_primary_filing_due_ids", lambda *_: set())
    monkeypatch.setattr(research_recovery, "research_filing_coverage_due_ids", lambda *_: set())
    _workflow(session, SCAN, NOW - timedelta(minutes=8), status="blocked")

    source_turn = daily_research_recovery(session, NOW)
    assert source_turn.remaining_stages == (SOURCE,)
    assert source_turn.priority_security_ids == (str(identity),)
    _workflow(
        session,
        SOURCE,
        NOW - timedelta(minutes=1),
        status="blocked",
        metrics={
            "backlog_remaining": True,
            "requested_retry_security_ids": [str(identity)],
            "inputs_changed": False,
        },
    )
    assert daily_research_recovery(session, NOW).remaining_stages == DAILY_RESEARCH_STAGES[3:]


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_old_success_does_not_hide_partial_scan_or_failure_retry_delay(session, status):
    _chain(session)
    _pending(session)
    _workflow(
        session,
        SCAN,
        NOW - timedelta(minutes=1),
        status=status,
        metrics={"status": "blocked_scan_backlog", "scan_backlog_remaining": True},
    )

    result = daily_research_recovery(session, NOW)

    assert result.remaining_stages == DAILY_RESEARCH_STAGES[3:]
    assert result.retry_at == NOW + timedelta(minutes=4)


def test_previous_session_scan_keeps_progress_and_retry_delay(session):
    checkpoint = _pending(session, NOW - timedelta(days=1))
    checkpoint_manifest = checkpoint.input_manifest.copy()
    scan = _workflow(session, SCAN, NOW - timedelta(minutes=1), status="failed")
    scan.metrics = {"research_session": (NOW - timedelta(days=1)).date().isoformat()}
    _workflow(session, "daily_reference_refresh", NOW, status="failed")

    result = daily_research_recovery(session, NOW)

    assert result.remaining_stages == DAILY_RESEARCH_STAGES[3:]
    assert result.retry_at == NOW + timedelta(minutes=4)
    assert checkpoint.input_manifest == checkpoint_manifest
    _workflow(session, SCAN, NOW + timedelta(minutes=5), status="blocked")
    assert daily_research_recovery(session, NOW + timedelta(minutes=6)).remaining_stages == (
        DAILY_RESEARCH_STAGES
    )


def test_source_change_midround_requires_new_scan_after_completion(session):
    _chain(session)
    started = NOW - timedelta(minutes=10)
    _workflow(session, SOURCE, NOW - timedelta(minutes=8))
    _workflow(
        session, SCAN, NOW - timedelta(minutes=5), metrics={"scan_started_at": started.isoformat()}
    )
    _workflow(session, "publish_daily_queue", NOW - timedelta(minutes=4))
    _workflow(session, "nightly_reconciliation", NOW - timedelta(minutes=3))

    assert daily_research_recovery(session, NOW).remaining_stages == DAILY_RESEARCH_STAGES[3:]


@pytest.mark.parametrize("changed", [False, True, None, 0, "false", {}, []])
def test_only_literal_unchanged_renewal_preserves_completed_scan(session, changed):
    _chain(session)
    _workflow(
        session,
        SOURCE,
        NOW - timedelta(minutes=8),
        metrics={"inputs_changed": changed},
    )
    _workflow(
        session,
        SCAN,
        NOW - timedelta(minutes=5),
        metrics={"scan_started_at": (NOW - timedelta(minutes=10)).isoformat()},
    )
    _workflow(session, "publish_daily_queue", NOW - timedelta(minutes=4))
    _workflow(session, "nightly_reconciliation", NOW - timedelta(minutes=3))

    assert daily_research_recovery(session, NOW).complete is (changed is False)


@pytest.mark.parametrize("change_minutes", [12, 9])
@pytest.mark.parametrize("earlier_change", [True, None, 0, "false"])
def test_unchanged_success_retains_actual_change_time(session, change_minutes, earlier_change):
    _chain(session)
    _workflow(
        session,
        SOURCE,
        NOW - timedelta(minutes=change_minutes),
        metrics={"inputs_changed": earlier_change},
    )
    _workflow(
        session,
        SOURCE,
        NOW - timedelta(minutes=8),
        metrics={"inputs_changed": False},
    )
    _workflow(
        session,
        SCAN,
        NOW - timedelta(minutes=5),
        metrics={"scan_started_at": (NOW - timedelta(minutes=10)).isoformat()},
    )
    _workflow(session, "publish_daily_queue", NOW - timedelta(minutes=4))
    _workflow(session, "nightly_reconciliation", NOW - timedelta(minutes=3))

    assert daily_research_recovery(session, NOW).complete is (change_minutes == 12)


def test_unchanged_success_cannot_hide_new_market_inputs(session):
    _chain(session)
    _workflow(session, "after_close_market_refresh", NOW - timedelta(minutes=9))
    _workflow(
        session,
        SOURCE,
        NOW - timedelta(minutes=8),
        metrics={"inputs_changed": False},
    )
    _workflow(
        session,
        SCAN,
        NOW - timedelta(minutes=5),
        metrics={"scan_started_at": (NOW - timedelta(minutes=10)).isoformat()},
    )
    _workflow(session, "publish_daily_queue", NOW - timedelta(minutes=4))
    _workflow(session, "nightly_reconciliation", NOW - timedelta(minutes=3))

    assert daily_research_recovery(session, NOW).remaining_stages == DAILY_RESEARCH_STAGES[3:]


def test_unchanged_backlog_does_not_hide_unprocessed_midround_change(session):
    _chain(session)
    _workflow(
        session,
        SOURCE,
        NOW - timedelta(minutes=8),
        status="blocked",
        metrics={"backlog_remaining": True, "inputs_changed": True},
    )
    _workflow(
        session,
        SCAN,
        NOW - timedelta(minutes=5),
        metrics={"scan_started_at": (NOW - timedelta(minutes=10)).isoformat()},
    )
    _workflow(session, "publish_daily_queue", NOW - timedelta(minutes=4))
    _workflow(session, "nightly_reconciliation", NOW - timedelta(minutes=3))
    _workflow(
        session,
        SOURCE,
        NOW - timedelta(minutes=1),
        status="blocked",
        metrics={"backlog_remaining": True, "inputs_changed": False},
    )

    assert daily_research_recovery(session, NOW).remaining_stages == DAILY_RESEARCH_STAGES[2:]


def test_publication_still_depends_on_actual_scan_finish(session):
    _chain(session)
    _workflow(
        session,
        SCAN,
        NOW - timedelta(minutes=5),
        metrics={"scan_started_at": (NOW - timedelta(minutes=17)).isoformat()},
    )
    _workflow(session, "publish_daily_queue", NOW - timedelta(minutes=6))

    assert daily_research_recovery(session, NOW).remaining_stages == DAILY_RESEARCH_STAGES[4:]
    _workflow(session, "publish_daily_queue", NOW - timedelta(minutes=3))
    _workflow(session, "nightly_reconciliation", NOW - timedelta(minutes=2))
    assert daily_research_recovery(session, NOW).complete


@pytest.mark.parametrize("baseline", ["bad", "2026-10-14T20:40:00", "2026-10-15T21:00:00+00:00"])
def test_invalid_scan_baseline_fails_closed_in_recovery(session, baseline):
    runs = _chain(session)
    runs[SCAN].metrics = runs[SCAN].metrics | {"scan_started_at": baseline}
    session.commit()

    assert daily_research_recovery(session, NOW).remaining_stages == DAILY_RESEARCH_STAGES[3:]


@pytest.mark.parametrize("acquired,pending", [(False, False), (True, True), (True, False)])
def test_publication_waits_for_scan_round_and_lease(session, monkeypatch, acquired, pending):
    if pending:
        _pending(session, datetime.now(UTC) - timedelta(minutes=1))
    calls = []
    monkeypatch.setattr(research_cycle_assets, "assert_database_schema_current", lambda: None)
    monkeypatch.setattr(research_cycle_assets, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(
        research_cycle_assets, "workflow_singleton", lambda *_: nullcontext(acquired)
    )
    monkeypatch.setattr(
        research_cycle_assets,
        "ResearchPipeline",
        lambda *_, **__: SimpleNamespace(
            publish_daily_queue=lambda **_: calls.append("published") or []
        ),
    )
    monkeypatch.setattr(research_cycle_assets, "ObjectStore", lambda *_: None)
    monkeypatch.setattr(research_cycle_assets, "DeterministicModelProvider", lambda: None)
    context = SimpleNamespace(
        run=SimpleNamespace(
            run_id="publication-fixture",
            tags={"contextual/research_session": NOW.date().isoformat()},
        ),
        add_output_metadata=lambda _: None,
    )
    compute = research_cycle_assets.publish_daily_queue.node_def.compute_fn.decorated_fn.__wrapped__

    result = compute(context)

    if acquired and not pending:
        assert calls == ["published"]
        assert result["candidate_ids"] == []
    else:
        assert calls == []
        assert result["status"] == "blocked_scan_backlog"


def test_pending_round_cannot_fall_back_to_old_partial_entry_gate(partial_research, session):
    service, security, _, _, runs, now = partial_research
    target = runs[SOURCE].metrics["research_session"]
    assert service.research._partially_ready_security_ids(target) == {security.id}
    _pending(session, now - timedelta(minutes=1))

    assert service.research._partially_ready_security_ids(target) is None
    assert service.research.daily_research_gate()["status"] == "blocked"


@pytest.mark.parametrize("overlap", [False, True])
def test_partial_entry_gate_rejects_invalid_selected_scan_baseline(
    partial_research, session, overlap
):
    service, _, _, _, runs, now = partial_research
    if overlap:
        _overlapping_refresh(session, runs, now)
    runs[SCAN].metrics = runs[SCAN].metrics | {"scan_started_at": "bad"}
    session.commit()

    assert (
        service.research._partially_ready_security_ids(runs[SOURCE].metrics["research_session"])
        is None
    )


def test_partial_entry_gate_does_not_treat_post_scan_inputs_as_already_scanned(
    partial_research, session
):
    service, security, _, _, runs, now = partial_research
    original = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    runs[SCAN].metrics = runs[SCAN].metrics | {
        "scan_started_at": (now - timedelta(seconds=29)).isoformat()
    }
    runs[SOURCE].finished_at = now - timedelta(seconds=20)
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=now - timedelta(seconds=27),
            fiscal_period=original.fiscal_period,
            metrics=original.metrics,
            source_document_ids=original.source_document_ids,
            calculation_version=original.calculation_version,
        )
    )
    session.commit()

    assert (
        service.research._partially_ready_security_ids(runs[SOURCE].metrics["research_session"])
        == set()
    )
