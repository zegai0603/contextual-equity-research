from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from quant_research.db.models import WorkflowRun
from quant_research.orchestration import scheduling
from quant_research.orchestration.research_cycle_assets import nightly_reconciliation
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.services.research_recovery import (
    DAILY_RESEARCH_STAGES,
    daily_research_recovery,
    latest_research_session_due,
    research_session_from_context,
)


def _workflow(
    session: Session,
    name: str,
    research_session: date,
    *,
    status: str = "succeeded",
    finished_at: datetime,
    metrics: dict[str, object] | None = None,
) -> None:
    session.add(
        WorkflowRun(
            workflow_name=name,
            started_at=finished_at - timedelta(minutes=1),
            finished_at=finished_at,
            status=status,
            metrics={"research_session": research_session.isoformat()} | (metrics or {}),
        )
    )
    session.commit()


def test_recovery_becomes_due_after_the_new_york_grace_time() -> None:
    before = datetime(2026, 8, 11, 20, 29, tzinfo=UTC)
    after = datetime(2026, 8, 11, 20, 31, tzinfo=UTC)

    assert latest_research_session_due(before)[0] == date(2026, 8, 10)
    assert latest_research_session_due(after)[0] == date(2026, 8, 11)


def test_scheduled_run_at_420_marks_the_just_completed_session() -> None:
    scheduled = datetime(2026, 8, 11, 20, 21, tzinfo=UTC)

    assert research_session_from_context(object(), scheduled) == date(2026, 8, 11)


def test_recovery_skips_completed_stages_after_an_interruption(session: Session) -> None:
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    _workflow(session, DAILY_RESEARCH_STAGES[0], target, finished_at=now - timedelta(minutes=20))
    _workflow(session, DAILY_RESEARCH_STAGES[1], target, finished_at=now - timedelta(minutes=15))
    _workflow(
        session,
        DAILY_RESEARCH_STAGES[2],
        target,
        status="failed",
        finished_at=now - timedelta(minutes=10),
    )

    recovery = daily_research_recovery(session, now)

    assert recovery.remaining_stages == DAILY_RESEARCH_STAGES[2:]
    assert recovery.retry_at == now - timedelta(minutes=5)


def test_recovery_waits_five_minutes_after_a_connectivity_failure(session: Session) -> None:
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    _workflow(
        session,
        DAILY_RESEARCH_STAGES[0],
        target,
        status="failed",
        finished_at=now - timedelta(minutes=2),
    )

    recovery = daily_research_recovery(session, now)

    assert recovery.remaining_stages == DAILY_RESEARCH_STAGES
    assert recovery.retry_at == now + timedelta(minutes=3)


def test_coherent_success_chain_completes_the_session(session: Session) -> None:
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(
            session,
            stage,
            target,
            finished_at=now - timedelta(minutes=12 - index),
        )

    assert daily_research_recovery(session, now).complete


@pytest.mark.parametrize(
    "cached_status", ["degraded_cached_alpaca_reference", "degraded_cached_sec_reference"]
)
@pytest.mark.parametrize("retry_status", ["succeeded", "failed"])
def test_cached_reference_remains_pending_without_repeating_market_history(
    session, cached_status, retry_status
):
    now = datetime(2026, 10, 6, 10, 45, tzinfo=UTC)
    target = date(2026, 10, 5)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(
            session,
            stage,
            target,
            finished_at=now - timedelta(minutes=20 - index),
            metrics={"status": cached_status} if index == 0 else None,
        )
    first = daily_research_recovery(session, now)
    assert first.remaining_stages == ("daily_reference_refresh",)
    assert first.complete is False
    _workflow(
        session,
        "daily_reference_refresh",
        target,
        status=retry_status,
        finished_at=now - timedelta(minutes=2),
        metrics={"status": cached_status, "identity_changes": 0},
    )
    retry = daily_research_recovery(session, now)
    assert retry.remaining_stages == ("daily_reference_refresh",)
    assert retry.retry_at == now + timedelta(minutes=3)


@pytest.mark.parametrize("previous_priority_attempt", [False, True])
def test_cached_reference_gives_due_held_fundamentals_fair_turns(
    session, monkeypatch, previous_priority_attempt
):
    from sqlalchemy import select

    from quant_research.db.models import Security
    from quant_research.services import research_recovery

    now = datetime(2026, 10, 6, 10, 45, tzinfo=UTC)
    target = date(2026, 10, 5)
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    monkeypatch.setattr(research_recovery, "held_action_coverage_due_ids", lambda *_: {security.id})
    monkeypatch.setattr(research_recovery, "new_primary_filing_due_ids", lambda *_: set())
    monkeypatch.setattr(research_recovery, "research_filing_coverage_due_ids", lambda *_: set())
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[:2]):
        _workflow(
            session,
            stage,
            target,
            finished_at=now - timedelta(minutes=20 - index),
            metrics={"status": "degraded_cached_alpaca_reference"} if index == 0 else None,
        )
    # A reference retry must not preempt the first necessary fundamental attempt.
    initial = daily_research_recovery(session, now)
    assert initial.remaining_stages == ("daily_fundamental_refresh",)
    assert initial.priority_security_ids == (str(security.id),)
    _workflow(
        session,
        "daily_fundamental_refresh",
        target,
        status="blocked",
        finished_at=now - timedelta(minutes=10),
        metrics={
            "status": "blocked_fundamental_backlog",
            "backlog_remaining": True,
            "remaining_security_ids": [str(security.id)],
            "inputs_changed": False,
            "requested_retry_security_ids": [str(security.id)] if previous_priority_attempt else [],
        },
    )
    assert daily_research_recovery(session, now).remaining_stages == ("daily_reference_refresh",)
    _workflow(
        session,
        "daily_reference_refresh",
        target,
        finished_at=now,
        metrics={"status": "degraded_cached_alpaca_reference", "identity_changes": 0},
    )
    next_fundamental = daily_research_recovery(session, now + timedelta(minutes=1))
    assert next_fundamental.remaining_stages == (
        DAILY_RESEARCH_STAGES[2:] if previous_priority_attempt else ("daily_fundamental_refresh",)
    )
    assert next_fundamental.priority_security_ids == (
        () if previous_priority_attempt else (str(security.id),)
    )
    assert next_fundamental.retry_at is None


def test_other_session_cached_reference_cannot_reopen_current_recovery(session):
    now = datetime(2026, 10, 6, 10, 45, tzinfo=UTC)
    target = date(2026, 10, 5)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(session, stage, target, finished_at=now - timedelta(minutes=20 - index))
    _workflow(
        session,
        "daily_reference_refresh",
        date(2026, 10, 2),
        finished_at=now,
        metrics={"status": "degraded_cached_alpaca_reference"},
    )
    assert daily_research_recovery(session, now).complete


def test_cached_reference_recovery_sensor_dispatches_only_metadata_retry(session, monkeypatch):
    now = datetime(2026, 10, 6, 10, 45, tzinfo=UTC)
    target = date(2026, 10, 5)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(
            session,
            stage,
            target,
            finished_at=now - timedelta(minutes=20 - index),
            metrics={"status": "degraded_cached_alpaca_reference"} if index == 0 else None,
        )

    class FrozenDatetime:
        @classmethod
        def now(cls, _):
            return now

    monkeypatch.setattr(scheduling, "datetime", FrozenDatetime)
    monkeypatch.setattr(scheduling, "assert_database_schema_current", lambda: None)
    monkeypatch.setattr(scheduling, "SessionLocal", lambda: nullcontext(session))
    context = SimpleNamespace(instance=SimpleNamespace(get_run_records=lambda **_: []))
    first = scheduling.daily_research_recovery_sensor._raw_fn(context)
    second = scheduling.daily_research_recovery_sensor._raw_fn(context)
    assert first.run_key == second.run_key
    assert first.asset_selection == [scheduling.AssetKey("daily_reference_refresh")]
    assert first.tags["contextual/research_session"] == target.isoformat()


def test_native_reference_success_reopens_dependents_even_with_no_inserted_identities(session):
    now = datetime(2026, 10, 6, 10, 45, tzinfo=UTC)
    target = date(2026, 10, 5)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(
            session,
            stage,
            target,
            finished_at=now - timedelta(minutes=20 - index),
            metrics={"status": "degraded_cached_alpaca_reference"} if index == 0 else None,
        )
    _workflow(
        session,
        "daily_reference_refresh",
        target,
        finished_at=now - timedelta(minutes=2),
        metrics={"status": "ok", "identity_changes": 0},
    )
    assert daily_research_recovery(session, now).remaining_stages == DAILY_RESEARCH_STAGES[1:]
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[1:]):
        _workflow(session, stage, target, finished_at=now + timedelta(minutes=index))
    assert daily_research_recovery(session, now + timedelta(minutes=5)).complete


def test_reconciliation_without_its_dependencies_does_not_complete_session(
    session: Session,
) -> None:
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    _workflow(session, DAILY_RESEARCH_STAGES[-1], target, finished_at=now - timedelta(minutes=1))

    assert daily_research_recovery(session, now).remaining_stages == DAILY_RESEARCH_STAGES


def test_later_upstream_success_reopens_stale_downstream_chain(session: Session) -> None:
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(
            session,
            stage,
            target,
            finished_at=now - timedelta(minutes=20 - index),
        )

    _workflow(
        session,
        DAILY_RESEARCH_STAGES[1],
        target,
        finished_at=now - timedelta(minutes=5),
    )

    assert daily_research_recovery(session, now).remaining_stages == DAILY_RESEARCH_STAGES[2:]


def test_later_downstream_reruns_restore_a_complete_chain(session: Session) -> None:
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(
            session,
            stage,
            target,
            finished_at=now - timedelta(minutes=20 - index),
        )
    _workflow(
        session,
        DAILY_RESEARCH_STAGES[1],
        target,
        finished_at=now - timedelta(minutes=10),
    )
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[2:]):
        _workflow(
            session,
            stage,
            target,
            finished_at=now - timedelta(minutes=9 - index),
        )

    assert daily_research_recovery(session, now).complete


def test_duplicate_successes_use_latest_completion_for_dependency_order(session: Session) -> None:
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(
            session,
            stage,
            target,
            finished_at=now - timedelta(minutes=20 - index),
        )
    _workflow(
        session,
        DAILY_RESEARCH_STAGES[0],
        target,
        finished_at=now - timedelta(minutes=2),
    )

    assert daily_research_recovery(session, now).remaining_stages == DAILY_RESEARCH_STAGES[1:]


def test_repeated_recovery_sensor_evaluations_select_the_same_stale_chain(
    session: Session,
    monkeypatch,
) -> None:
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    _workflow(session, DAILY_RESEARCH_STAGES[0], target, finished_at=now - timedelta(minutes=20))
    _workflow(session, DAILY_RESEARCH_STAGES[1], target, finished_at=now - timedelta(minutes=15))

    class FrozenDateTime:
        @classmethod
        def now(cls, _: object) -> datetime:
            return now

    instance = SimpleNamespace(get_run_records=lambda **_: [])
    context = SimpleNamespace(instance=instance)
    monkeypatch.setattr(scheduling, "datetime", FrozenDateTime)
    monkeypatch.setattr(scheduling, "assert_database_schema_current", lambda: None)
    monkeypatch.setattr(scheduling, "SessionLocal", lambda: nullcontext(session))

    first = scheduling.daily_research_recovery_sensor._raw_fn(context)
    second = scheduling.daily_research_recovery_sensor._raw_fn(context)

    assert first.run_key == second.run_key
    assert first.asset_selection == second.asset_selection


def test_weekend_recovery_targets_the_latest_market_session() -> None:
    saturday = datetime(2026, 8, 15, 15, 0, tzinfo=UTC)

    assert latest_research_session_due(saturday)[0] == date(2026, 8, 14)


def test_nightly_reconciliation_accepts_session_metadata_in_output_contract() -> None:
    assert nightly_reconciliation.op.output_defs[0].dagster_type.display_name == "Dict[String,Any]"


def _active_record(*, updated_at: datetime, grpc_info: str | None = None) -> SimpleNamespace:
    tags = {".dagster/grpc_info": grpc_info} if grpc_info is not None else {}
    run = SimpleNamespace(run_id="active-daily-run", tags=tags)
    return SimpleNamespace(dagster_run=run, update_timestamp=updated_at)


@pytest.mark.parametrize(
    "job,runtime",
    [(scheduling.daily_research_job, "2400"), (scheduling.preopen_fundamental_job, "1800")],
)
def test_research_jobs_share_bounded_refresh_and_queue_singleton_tags(job, runtime) -> None:
    assert job.tags == {
        scheduling.DAILY_RESEARCH_CONCURRENCY_TAG: scheduling.DAILY_RESEARCH_CONCURRENCY_VALUE,
        "contextual/bounded_fundamental_refresh": "true",
        "dagster/max_runtime_seconds": runtime,
    }


def test_recovery_recognizes_preopen_as_the_same_active_writer():
    seen = []

    def active(**kwargs):
        seen.append(kwargs["filters"])
        return [_active_record(updated_at=datetime.now(UTC))]

    context = SimpleNamespace(instance=SimpleNamespace(get_run_records=active))
    assert isinstance(
        scheduling.daily_research_recovery_sensor._raw_fn(context), scheduling.SkipReason
    )
    assert seen[0].job_name is None
    assert seen[0].tags == {
        scheduling.DAILY_RESEARCH_CONCURRENCY_TAG: scheduling.DAILY_RESEARCH_CONCURRENCY_VALUE
    }


def test_priority_renewal_is_bounded_rotates_attempts_and_preserves_background(
    session, monkeypatch
):
    from quant_research.db.models import FundamentalSnapshot, Security
    from quant_research.services import research_recovery

    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    securities = [
        Security(
            ticker=f"P{index}", name=f"Priority {index}", exchange="NASDAQ", active_from=target
        )
        for index in range(81)
    ]
    session.add_all(securities)
    session.flush()
    for index, security in enumerate(securities):
        cutoff = now - timedelta(minutes=120 - index)
        session.add(
            FundamentalSnapshot(
                security_id=security.id,
                as_of=cutoff,
                fiscal_period="latest_available",
                calculation_version=COMPANYFACTS_CALCULATION_VERSION,
                source_document_ids=[],
                metrics={
                    "sec_filing_evidence_manifest": {"complete": True, "cutoff": cutoff.isoformat()}
                },
            )
        )
    session.commit()
    identities = {security.id for security in securities}
    monkeypatch.setattr(research_recovery, "held_action_coverage_due_ids", lambda *_: set())
    monkeypatch.setattr(research_recovery, "new_primary_filing_due_ids", lambda *_: set())
    monkeypatch.setattr(
        research_recovery, "research_filing_coverage_due_ids", lambda *_: identities
    )
    assert daily_research_recovery(session, now).priority_security_ids == ()
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[:2]):
        _workflow(session, stage, target, finished_at=now - timedelta(minutes=20 - index))

    first = daily_research_recovery(session, now)
    assert first.remaining_stages == ("daily_fundamental_refresh",)
    assert first.priority_security_ids == tuple(str(security.id) for security in securities[:40])
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=now - timedelta(minutes=2),
            finished_at=now - timedelta(minutes=1),
            status="blocked",
            metrics={
                "research_session": target.isoformat(),
                "backlog_remaining": True,
                "remaining_security_ids": ["background"],
                "requested_retry_security_ids": list(first.priority_security_ids),
                "status": "blocked_fundamental_backlog",
                "inputs_changed": True,
            },
        )
    )
    session.commit()
    background = daily_research_recovery(session, now)
    assert background.priority_security_ids == ()
    assert background.remaining_stages == DAILY_RESEARCH_STAGES[2:]
    assert background.retry_at is None
    _workflow(session, "daily_fundamental_refresh", target, finished_at=now)
    next_priority = daily_research_recovery(session, now)
    assert next_priority.priority_security_ids == tuple(
        str(security.id) for security in securities[40:80]
    )
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=now + timedelta(seconds=1),
            finished_at=now + timedelta(seconds=2),
            status="blocked",
            metrics={
                "research_session": target.isoformat(),
                "backlog_remaining": True,
                "remaining_security_ids": ["background"],
                "requested_retry_security_ids": list(next_priority.priority_security_ids),
            },
        )
    )
    _workflow(session, "daily_fundamental_refresh", target, finished_at=now + timedelta(minutes=2))
    third = daily_research_recovery(session, now + timedelta(minutes=2, seconds=1))
    assert third.priority_security_ids[0] == str(securities[80].id)


@pytest.mark.parametrize("new_filing", [False, True])
@pytest.mark.parametrize("unfinished", [False, True])
@pytest.mark.parametrize(
    "limitation", ["filing_text_extraction_unavailable", "filing_supplementary_size_limit"]
)
def test_priority_respects_terminal_sources_but_new_accession_reopens(
    session, monkeypatch, new_filing, unfinished, limitation
):
    from sqlalchemy import select

    from quant_research.db.models import DeadLetter, Security
    from quant_research.services import research_recovery

    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    monkeypatch.setattr(research_recovery, "held_action_coverage_due_ids", lambda *_: set())
    monkeypatch.setattr(
        research_recovery,
        "new_primary_filing_due_ids",
        lambda *_: {security.id} if new_filing else set(),
    )
    monkeypatch.setattr(
        research_recovery, "research_filing_coverage_due_ids", lambda *_: {security.id}
    )
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(session, stage, target, finished_at=now - timedelta(minutes=20 - index))
    last_fundamental = session.scalar(
        select(WorkflowRun).where(WorkflowRun.workflow_name == "daily_fundamental_refresh")
    )
    last_fundamental.metrics = {
        **last_fundamental.metrics,
        "completed_security_ids": [str(security.id)],
        "checkpoint_as_of": last_fundamental.finished_at.isoformat(),
    }
    if unfinished:
        last_fundamental.status = "running"
        last_fundamental.finished_at = None
    session.add(
        DeadLetter(
            job_name="daily_companyfacts_filing_manifest",
            external_id=str(security.id),
            payload={},
            attempt_count=1,
            exception_type="SecCurrentFilingsError",
            exception_message=f"{limitation}:unsupported filing",
            created_at=now - timedelta(minutes=21),
        )
    )
    session.commit()
    recovery = daily_research_recovery(session, now)
    assert recovery.priority_security_ids == ((str(security.id),) if new_filing else ())
    assert recovery.complete is (not new_filing and not unfinished)


def test_backoff_belongs_to_selected_stage_and_priority_request_uses_existing_tag(
    session, monkeypatch
):
    from quant_research.services import research_recovery

    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[:2]):
        _workflow(session, stage, target, finished_at=now - timedelta(minutes=20 - index))
    _workflow(session, "nightly_reconciliation", target, status="failed", finished_at=now)
    assert daily_research_recovery(session, now).retry_at is None
    _workflow(session, "daily_fundamental_refresh", target, status="failed", finished_at=now)
    assert daily_research_recovery(session, now).retry_at == now + timedelta(minutes=5)
    _workflow(session, "daily_fundamental_refresh", target, finished_at=now + timedelta(seconds=1))
    assert daily_research_recovery(session, now + timedelta(seconds=1)).retry_at is None
    priority = "00000000-0000-0000-0000-000000000001"
    monkeypatch.setattr(scheduling, "assert_database_schema_current", lambda: None)
    monkeypatch.setattr(scheduling, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(
        scheduling,
        "daily_research_recovery",
        lambda *_: research_recovery.DailyResearchRecovery(
            target, now, ("daily_fundamental_refresh",), priority_security_ids=(priority,)
        ),
    )
    result = scheduling.daily_research_recovery_sensor._raw_fn(
        SimpleNamespace(instance=SimpleNamespace(get_run_records=lambda **_: []))
    )
    assert result.tags["contextual/retry_fundamental_security_ids"] == priority
    assert result.tags["dagster/priority"] == "1"
    assert result.asset_selection == [scheduling.AssetKey("daily_fundamental_refresh")]


def test_partial_publication_does_not_complete_backlog_or_repeat_market_fetch(session: Session):
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(session, stage, target, finished_at=now - timedelta(minutes=20 - index))
    session.add(
        WorkflowRun(
            workflow_name="daily_fundamental_refresh",
            started_at=now - timedelta(minutes=2),
            finished_at=now - timedelta(minutes=1),
            status="blocked",
            metrics={
                "research_session": target.isoformat(),
                "status": "blocked_fundamental_backlog",
                "backlog_remaining": True,
                "remaining_security_ids": ["next-issuer"],
            },
        )
    )
    session.commit()
    recovery = daily_research_recovery(session, now)
    assert recovery.remaining_stages == DAILY_RESEARCH_STAGES[2:]
    assert recovery.retry_at is None

    _workflow(session, DAILY_RESEARCH_STAGES[2], target, finished_at=now)
    assert daily_research_recovery(session, now).remaining_stages == DAILY_RESEARCH_STAGES[3:]
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[3:]):
        _workflow(session, stage, target, finished_at=now + timedelta(minutes=index + 2))
    assert daily_research_recovery(session, now + timedelta(minutes=5)).complete


def test_recovery_sensor_defers_active_run_liveness_to_native_monitor() -> None:
    record = _active_record(updated_at=datetime.now(UTC) - timedelta(hours=7))
    context = SimpleNamespace(instance=SimpleNamespace(get_run_records=lambda **_: [record]))
    result = scheduling.daily_research_recovery_sensor._raw_fn(context)
    assert result.skip_message == "Daily research run active-daily-run is already active"


def test_unchanged_fundamental_retry_skips_current_downstream_until_inputs_change(session):
    now = datetime(2026, 8, 11, 21, 0, tzinfo=UTC)
    target = date(2026, 8, 11)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(session, stage, target, finished_at=now - timedelta(minutes=20 - index))

    def retry(changed, minutes):
        session.add(
            WorkflowRun(
                workflow_name="daily_fundamental_refresh",
                started_at=now + timedelta(minutes=minutes),
                finished_at=now + timedelta(minutes=minutes, seconds=30),
                status="blocked",
                metrics={
                    "research_session": target.isoformat(),
                    "backlog_remaining": True,
                    "retry_security_ids": ["issuer"],
                    "inputs_changed": changed,
                },
            )
        )
        session.commit()

    retry(False, 0)
    assert daily_research_recovery(session, now).remaining_stages == ("daily_fundamental_refresh",)
    retry(False, 5)
    assert daily_research_recovery(session, now).remaining_stages == ("daily_fundamental_refresh",)
    retry(True, 10)
    assert daily_research_recovery(session, now).remaining_stages == DAILY_RESEARCH_STAGES[2:]
    # A subsequent unchanged failure must not hide the still-unprocessed change.
    retry(False, 15)
    assert daily_research_recovery(session, now).remaining_stages == DAILY_RESEARCH_STAGES[2:]
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[3:]):
        _workflow(session, stage, target, finished_at=now + timedelta(minutes=16 + index))
    assert daily_research_recovery(session, now).remaining_stages == ("daily_fundamental_refresh",)
    _workflow(
        session, "after_close_market_refresh", target, finished_at=now + timedelta(minutes=20)
    )
    assert daily_research_recovery(session, now).remaining_stages == DAILY_RESEARCH_STAGES[2:]
    # Completion belongs to the tagged session, not merely a recent timestamp.
    next_session = now + timedelta(days=1)
    assert daily_research_recovery(session, next_session).remaining_stages == DAILY_RESEARCH_STAGES


@pytest.fixture
def held_coverage(session):
    from decimal import Decimal
    from uuid import uuid4

    from sqlalchemy import select

    from quant_research.db.models import (
        FundamentalSnapshot,
        PortfolioPosition,
        PortfolioSnapshot,
        Security,
    )

    now = datetime(2026, 9, 17, 1, tzinfo=UTC)
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    portfolio = PortfolioSnapshot(
        id=uuid4(),
        as_of=now - timedelta(hours=3),
        nav=Decimal("100"),
        cash=Decimal("90"),
        source_hash="a" * 64,
        source_metadata={"source": "alpaca_paper", "authoritative": True},
    )
    position = PortfolioPosition(
        portfolio_snapshot_id=portfolio.id,
        security_id=security.id,
        quantity=Decimal("1"),
        market_value=Decimal("10"),
    )
    snapshot = FundamentalSnapshot(
        security_id=security.id,
        as_of=now - timedelta(hours=3),
        fiscal_period="Q2",
        metrics={
            "share_actions_coverage": {"end": "2026-09-16", "observed_at": "2026-09-16T22:00:00Z"}
        },
        source_document_ids=[],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    return SimpleNamespace(
        now=now, security=security, portfolio=portfolio, position=position, snapshot=snapshot
    )


@pytest.mark.parametrize(
    "mode",
    [
        "stale_end",
        "stale_observed",
        "missing",
        "malformed",
        "fresh",
        "future_observed",
        "future_snapshot",
        "future_portfolio",
        "non_authoritative",
        "nonheld",
        "inactive",
        "no_snapshot",
    ],
)
def test_held_coverage_selector_uses_current_authoritative_refreshable_inputs(
    session, held_coverage, mode
):
    from quant_research.services.research_recovery import held_action_coverage_due_ids

    state = held_coverage
    coverage = {"end": state.now.date().isoformat(), "observed_at": state.now.isoformat()}
    if mode == "stale_end":
        coverage["end"] = "2026-09-16"
    elif mode == "stale_observed":
        coverage["observed_at"] = "2026-09-16T22:00:00Z"
    elif mode == "missing":
        coverage.pop("observed_at")
    elif mode == "malformed":
        coverage["end"] = "invalid"
    elif mode == "future_observed":
        coverage["observed_at"] = (state.now + timedelta(minutes=1)).isoformat()
    elif mode == "future_snapshot":
        state.snapshot.as_of = state.now + timedelta(minutes=1)
    elif mode == "future_portfolio":
        state.portfolio.as_of = state.now + timedelta(minutes=1)
    elif mode == "non_authoritative":
        state.portfolio.source_metadata = {"source": "alpaca_paper", "authoritative": False}
    elif mode == "nonheld":
        state.position.quantity = 0
    elif mode == "inactive":
        state.security.active_to = state.now
    state.snapshot.metrics = {"share_actions_coverage": coverage}
    session.add_all([state.portfolio, state.position])
    if mode != "no_snapshot":
        session.add(state.snapshot)
    session.commit()
    expected = mode in {"stale_end", "stale_observed", "missing", "malformed", "future_observed"}
    assert held_action_coverage_due_ids(session, state.now) == (
        {state.security.id} if expected else set()
    )


def test_completed_research_reopens_only_held_rollover_then_honors_downstream_order(
    session, held_coverage
):
    state = held_coverage
    from quant_research.db.models import FundamentalSnapshot

    state.snapshot.as_of = state.now - timedelta(hours=2, minutes=10)
    state.snapshot.metrics = state.snapshot.metrics | {
        "sec_filing_evidence_manifest": {
            "complete": True,
            "cutoff": state.snapshot.as_of.isoformat(),
        }
    }
    session.add_all([state.portfolio, state.position, state.snapshot])
    session.commit()
    target = date(2026, 9, 16)
    before_rollover = state.now - timedelta(hours=2)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(
            session, stage, target, finished_at=before_rollover - timedelta(minutes=10 - index)
        )
    assert daily_research_recovery(session, before_rollover).complete
    recovery = daily_research_recovery(session, state.now)
    assert recovery.target_session == target
    assert recovery.remaining_stages == ("daily_fundamental_refresh",)
    session.add(
        FundamentalSnapshot(
            security_id=state.security.id,
            as_of=state.now - timedelta(minutes=2),
            fiscal_period="Q2",
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
            metrics={
                "sec_filing_evidence_manifest": {
                    "complete": True,
                    "cutoff": (state.now - timedelta(minutes=2)).isoformat(),
                },
                "share_actions_coverage": {
                    "end": "2026-09-17",
                    "observed_at": (state.now - timedelta(minutes=2)).isoformat(),
                },
            },
        )
    )
    session.commit()
    _workflow(
        session, "daily_fundamental_refresh", target, finished_at=state.now - timedelta(minutes=1)
    )
    assert daily_research_recovery(session, state.now).remaining_stages == DAILY_RESEARCH_STAGES[3:]
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[3:]):
        _workflow(session, stage, target, finished_at=state.now + timedelta(minutes=index))
    assert daily_research_recovery(session, state.now + timedelta(minutes=3)).complete


def _new_sec_filing(session, *, now, variant="new"):
    from sqlalchemy import select

    from quant_research.db.models import Document, FundamentalSnapshot, Security, Source
    from quant_research.domain.enums import EvidenceTier, SourceType

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    cutoff = now - timedelta(hours=3)
    accession = "0000123456-26-000002"
    window = cutoff - timedelta(days=30)
    manifest = {
        "cutoff": cutoff.isoformat(),
        "window_start": window.isoformat(),
        "listed_accessions": [accession] if variant == "listed" else [],
    }
    if variant == "malformed_cutoff":
        manifest["cutoff"] = {"invalid": True}
    elif variant == "malformed_list":
        manifest["listed_accessions"] = [{"invalid": True}]
    snapshot = FundamentalSnapshot(
        security_id=security.id,
        as_of=cutoff,
        metrics={"sec_filing_evidence_manifest": manifest},
        source_document_ids=[],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        fiscal_period="Q2",
    )
    source = Source(
        name="other" if variant == "wrong_source" else "sec_edgar",
        source_type=SourceType.SEC,
        evidence_tier=EvidenceTier.PRIMARY,
        enabled=True,
    )
    session.add_all([snapshot, source])
    session.flush()
    published = cutoff + timedelta(hours=1)
    if variant in {"late_old", "old_seen"}:
        published = cutoff - timedelta(days=1)
    elif variant == "outside_window":
        published = window - timedelta(days=1)
    elif variant == "future":
        published = now + timedelta(hours=1)
    cik = "999999" if variant == "other_issuer" else "123456"
    index = (
        f"https://www.sec.gov/Archives/edgar/data/{cik}/"
        f"{accession.replace('-', '')}/{accession}-index.htm"
    )
    metadata = {
        "filing_index_url": index,
        "primary_document_resolved": True,
        "authenticated_origin": "https://www.sec.gov",
        "form": "10-Q/A" if variant == "amendment" else "10-Q",
        "entry_id": f"urn:tag:sec.gov,2008:accession-number={accession}",
    }
    provider_id = f"{accession}-index.htm"
    canonical_url = index
    if variant.startswith("complete"):
        chosen = "0000999999" if variant == "complete_cofiling" else security.cik
        provider_id = f"{accession}:complete-submission"
        canonical_url = f"https://www.sec.gov/Archives/edgar/data/{int(chosen)}/{accession}.txt"
        metadata |= {
            "form": "8-K",
            "primary_document_resolved": False,
            "complete_submission": True,
            "accession": accession,
            "issuer_cik": chosen,
            "filer_ciks": list({chosen, security.cik}),
            "header_accepted_at": published.isoformat(),
            "public_available_at": published.isoformat(),
            "acceptance_source": "submission_header",
        }
        if variant == "complete_legacy":
            metadata.pop("complete_submission")
            metadata.pop("filer_ciks")
            metadata.pop("filing_index_url")
            metadata.pop("entry_id")
            provider_id = accession
            metadata["archive_path"] = f"edgar/data/{int(chosen)}/{accession}.txt"
        elif variant == "complete_cofiling":
            metadata["filing_index_url"] = index.replace("/123456/", "/999999/")
            metadata["cofiling_index_urls"] = [index]
        elif variant == "complete_false":
            metadata["complete_submission"] = False
        elif variant == "complete_wrong_header_clock":
            metadata["header_accepted_at"] = (published - timedelta(seconds=1)).isoformat()
        elif variant == "complete_wrong_url":
            canonical_url = canonical_url.replace("/123456/", "/999999/")
        elif variant == "complete_wrong_accession":
            metadata["accession"] = accession.replace("000002", "000003")
        elif variant == "complete_wrong_filers":
            metadata["filer_ciks"] = ["0000999999"]
        elif variant == "complete_malformed_filers":
            metadata["filer_ciks"] = {security.cik: True}
    if variant in {"explicit_clock", "mismatched_clock"}:
        metadata.pop("entry_id")
        metadata["public_available_at"] = (
            published if variant == "explicit_clock" else published + timedelta(minutes=1)
        ).isoformat()
        metadata["issuer_cik"] = security.cik
    elif variant == "cofiling":
        metadata["cofiling_index_urls"] = [index]
        metadata["filing_index_url"] = index.replace("/123456/", "/999999/")
    elif variant == "unknown_clock":
        metadata.pop("entry_id")
    elif variant == "wrong_origin":
        metadata["authenticated_origin"] = "https://example.org"
    elif variant == "wrong_accession":
        metadata["filing_index_url"] = index.replace("000002-index", "000003-index")
    elif variant == "wrong_cik":
        metadata["issuer_cik"] = "0000999999"
    document = Document(
        source_id=source.id,
        provider_id=provider_id,
        canonical_url=canonical_url,
        title="New filing",
        content_type="text/html",
        object_key="fixture/new-filing",
        normalized_text="test",
        sha256="a" * 64,
        simhash=1,
        market_session="regular",
        published_at=published,
        first_seen_at=cutoff - timedelta(minutes=1)
        if variant == "old_seen"
        else now - timedelta(minutes=1),
        retrieved_at=now - timedelta(minutes=1),
        effective_at=published,
        provider_metadata=metadata,
    )
    session.add(document)
    session.commit()
    return security, snapshot, accession


@pytest.mark.parametrize(
    "variant",
    [
        "new",
        "late_old",
        "amendment",
        "listed",
        "outside_window",
        "future",
        "other_issuer",
        "wrong_source",
        "unknown_clock",
        "wrong_origin",
        "wrong_accession",
        "wrong_cik",
        "old_seen",
        "malformed_cutoff",
        "malformed_list",
        "explicit_clock",
        "mismatched_clock",
        "cofiling",
        "complete",
        "complete_legacy",
        "complete_cofiling",
        "complete_false",
        "complete_wrong_header_clock",
        "complete_wrong_url",
        "complete_wrong_accession",
        "complete_wrong_filers",
        "complete_malformed_filers",
    ],
)
def test_new_primary_filing_due_selector_preserves_identity_and_window(session, variant):
    from quant_research.services.research_recovery import new_primary_filing_due_ids

    now = datetime.now(UTC)
    security, snapshot, accession = _new_sec_filing(session, now=now, variant=variant)
    expected = (
        {security.id}
        if variant
        in {
            "new",
            "late_old",
            "amendment",
            "old_seen",
            "malformed_list",
            "explicit_clock",
            "cofiling",
            "complete",
            "complete_legacy",
            "complete_cofiling",
        }
        else set()
    )
    assert new_primary_filing_due_ids(session, now) == expected
    from quant_research.db.models import FundamentalSnapshot

    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=now,
            fiscal_period="Q2",
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
            source_document_ids=[],
            metrics={
                "sec_filing_evidence_manifest": {
                    "cutoff": now.isoformat(),
                    "window_start": (now - timedelta(days=30)).isoformat(),
                    "listed_accessions": [accession],
                }
            },
        )
    )
    session.commit()
    assert new_primary_filing_due_ids(session, now) == set()


def test_new_primary_filing_reopens_completed_research(session):
    now = datetime(2026, 9, 18, 15, tzinfo=UTC)
    target = latest_research_session_due(now)[0]
    _new_sec_filing(session, now=now)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(session, stage, target, finished_at=now - timedelta(minutes=60 - index))
    assert daily_research_recovery(session, now).remaining_stages == ("daily_fundamental_refresh",)


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("fresh", False),
        ("old_normalizer", True),
        ("one_hour", True),
        ("expired", True),
        ("future_cutoff", True),
        ("missing", True),
        ("incident", False),
        ("inactive", False),
        ("future_snapshot", True),
    ],
)
@pytest.mark.parametrize("older_current", [False, True])
def test_targeted_filing_renewal_preserves_freshness_and_incident_ownership(
    session, mode, expected, older_current
):
    from sqlalchemy import select

    from quant_research.db.models import DeadLetter, FundamentalSnapshot, Security
    from quant_research.services.research_recovery import research_filing_coverage_due_ids

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    now = datetime.now(UTC)
    cutoff = now - timedelta(minutes=30)
    if older_current:
        session.add(
            FundamentalSnapshot(
                security_id=security.id,
                as_of=now - timedelta(minutes=1),
                fiscal_period="latest_available",
                calculation_version=COMPANYFACTS_CALCULATION_VERSION,
                source_document_ids=[],
                metrics={
                    "sec_filing_evidence_manifest": {
                        "complete": True,
                        "cutoff": cutoff.isoformat(),
                    }
                },
            )
        )
    if mode == "one_hour":
        cutoff = now - timedelta(hours=1)
    elif mode == "expired":
        cutoff = now - timedelta(hours=3)
    elif mode == "future_cutoff":
        cutoff = now + timedelta(seconds=1)
    manifest = {"complete": True, "cutoff": cutoff.isoformat()}
    if mode in {"missing", "incident"}:
        manifest = {}
    if mode == "incident":
        session.add(
            DeadLetter(
                job_name="daily_companyfacts_filing_manifest",
                external_id=str(security.id),
                payload={},
                attempt_count=1,
                exception_type="SecCurrentFilingsError",
                exception_message="external filing clock unresolved",
            )
        )
    if mode == "inactive":
        security.active_to = now
    snapshot = FundamentalSnapshot(
        security_id=security.id,
        as_of=now + timedelta(seconds=1) if mode == "future_snapshot" else now,
        fiscal_period="latest_available",
        calculation_version="sec-companyfacts.previous"
        if mode == "old_normalizer"
        else COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=[],
        metrics={"sec_filing_evidence_manifest": manifest},
    )
    session.add(snapshot)
    session.commit()
    assert research_filing_coverage_due_ids(session, now, security_ids={security.id}) == (
        {security.id} if expected else set()
    )
    assert research_filing_coverage_due_ids(session, now, security_ids=set()) == set()


def test_complete_daily_chain_reopens_expiring_admitted_source_then_returns_to_idle(session):
    from quant_research.db.models import FundamentalSnapshot
    from tests.paper_execution_support import _daily_queue_candidate

    candidate = _daily_queue_candidate(session)
    from sqlalchemy import delete

    # Replace the shared fixture's fresh financial input with this explicit stale case.
    session.execute(
        delete(FundamentalSnapshot).where(FundamentalSnapshot.security_id == candidate.security_id)
    )
    now = datetime.now(UTC)
    target, _ = latest_research_session_due(now)
    candidate.expires_at = now + timedelta(days=1)
    candidate.created_at = now - timedelta(hours=2)
    snapshot = FundamentalSnapshot(
        security_id=candidate.security_id,
        as_of=now - timedelta(hours=2),
        fiscal_period="latest_available",
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        source_document_ids=[],
        metrics={
            "sec_filing_evidence_manifest": {
                "complete": True,
                "cutoff": (now - timedelta(hours=2)).isoformat(),
            }
        },
    )
    session.add(snapshot)
    session.commit()
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(session, stage, target, finished_at=now - timedelta(minutes=20 - index))
    assert daily_research_recovery(session, now).remaining_stages == ("daily_fundamental_refresh",)
    session.add(
        FundamentalSnapshot(
            security_id=candidate.security_id,
            as_of=now,
            fiscal_period="latest_available",
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
            source_document_ids=[],
            metrics={"sec_filing_evidence_manifest": {"complete": True, "cutoff": now.isoformat()}},
        )
    )
    session.commit()
    assert daily_research_recovery(session, now).complete


@pytest.mark.parametrize("mode", ["active", "expired", "invalidated"])
async def test_source_renewal_keeps_live_approval_without_preparing_or_renewing_dead_authority(
    session, mode
):
    from quant_research.db.models import FundamentalSnapshot, TradeIntentInvalidation
    from quant_research.services.research_recovery import (
        preparation_candidates,
        research_filing_coverage_due_ids,
        research_source_security_ids,
    )
    from tests.paper_execution_support import FakePortfolioSource, _approved_intent

    intent = _approved_intent(session, await FakePortfolioSource().get_snapshot(), policy=True)
    now = datetime.now(UTC)
    if mode == "expired":
        now = intent.expires_at + timedelta(seconds=1)
    elif mode == "invalidated":
        session.add(
            TradeIntentInvalidation(
                trade_intent_id=intent.id, reason="new_input", observed_hash="a" * 64, details={}
            )
        )
    session.add(
        FundamentalSnapshot(
            security_id=intent.security_id,
            as_of=now,
            fiscal_period="Q2",
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
            source_document_ids=[],
            metrics={
                "sec_filing_evidence_manifest": {
                    "complete": True,
                    "cutoff": (now - timedelta(minutes=61)).isoformat(),
                }
            },
        )
    )
    session.commit()
    expected = {intent.security_id} if mode == "active" else set()
    assert preparation_candidates(session, observed_at=now) == []
    assert research_source_security_ids(session, observed_at=now) == expected
    assert research_filing_coverage_due_ids(session, now) == expected


@pytest.mark.parametrize("unavailable", [False, True])
def test_newly_admitted_issuer_without_snapshot_is_acquired_unless_provider_incident_owns_retry(
    session, unavailable
):
    from quant_research.db.models import DeadLetter, Security
    from quant_research.services.research_recovery import research_filing_coverage_due_ids
    from tests.paper_execution_support import _daily_queue_candidate

    candidate = _daily_queue_candidate(session)
    from sqlalchemy import delete

    from quant_research.db.models import FundamentalSnapshot

    # This control requires an issuer without the shared fixture's financial input.
    session.execute(
        delete(FundamentalSnapshot).where(FundamentalSnapshot.security_id == candidate.security_id)
    )
    security = session.get(Security, candidate.security_id)
    now = datetime.now(UTC)
    if unavailable:
        session.add(
            DeadLetter(
                job_name="daily_companyfacts",
                external_id=security.cik,
                payload={"ticker": security.ticker},
                attempt_count=1,
                exception_type="HTTPStatusError",
                exception_message="404 Not Found",
            )
        )
        session.commit()
    target, _ = latest_research_session_due(now)
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        _workflow(session, stage, target, finished_at=now - timedelta(minutes=20 - index))
    assert research_filing_coverage_due_ids(session, now) == (
        set() if unavailable else {security.id}
    )
    assert daily_research_recovery(session, now).complete is unavailable


@pytest.mark.parametrize(
    "remaining",
    [
        ("daily_fundamental_refresh",),
        ("daily_fundamental_refresh", "after_close_universe_scans", "publish_daily_queue"),
    ],
)
def test_recovery_run_request_inherits_resolved_full_job_deadline(monkeypatch, remaining):
    from dagster._daemon import sensor as native_sensor

    from quant_research.orchestration.definitions import defs

    recovery = SimpleNamespace(
        complete=False,
        retry_at=None,
        remaining_stages=remaining,
        target_session=date(2026, 10, 12),
        priority_security_ids=(),
    )
    monkeypatch.setattr(scheduling, "assert_database_schema_current", lambda: None)
    monkeypatch.setattr(
        scheduling, "SessionLocal", lambda: nullcontext(SimpleNamespace(commit=lambda: None))
    )
    monkeypatch.setattr(scheduling, "reconcile_stale_workflow_runs", lambda *_, **__: {})
    monkeypatch.setattr(scheduling, "daily_research_recovery", lambda *_: recovery)
    context = SimpleNamespace(instance=SimpleNamespace(get_run_records=lambda **_: []))
    request = scheduling.daily_research_recovery_sensor._raw_fn(context)
    assert "dagster/max_runtime_seconds" not in request.tags
    assert request.asset_selection == [scheduling.AssetKey(stage) for stage in remaining]
    job = defs.resolve_job_def("daily_research_job").get_subset(
        asset_selection=set(request.asset_selection)
    )
    remote_job = SimpleNamespace(
        name=job.name,
        run_tags=job.run_tags,
        resolved_op_selection=None,
        job_snapshot=None,
        parent_job_snapshot=None,
        get_remote_origin=lambda: None,
        get_python_origin=lambda: None,
        repository_handle=SimpleNamespace(repository_name="fixture"),
    )
    location = SimpleNamespace(
        name="fixture",
        get_execution_plan=lambda *_args, **_kwargs: SimpleNamespace(execution_plan_snapshot=None),
        get_repository=lambda _: SimpleNamespace(asset_graph=None),
    )
    # Exercise installed Dagster's actual sensor tag merge; capture creation without launching.
    monkeypatch.setattr(native_sensor, "log_action", lambda *_args, **_kwargs: None)
    created = native_sensor._create_sensor_run(
        SimpleNamespace(create_run=lambda **kwargs: kwargs),
        location,
        SimpleNamespace(name="daily_research_recovery_sensor"),
        remote_job,
        "fixture-run",
        request,
        SimpleNamespace(job_name=job.name, op_selection=None),
    )
    assert created["tags"]["dagster/max_runtime_seconds"] == "2400"
    assert created["tags"]["contextual/bounded_fundamental_refresh"] == "true"
    assert created["tags"][scheduling.DAILY_RESEARCH_CONCURRENCY_TAG] == "daily_research"
    assert created["tags"]["contextual/research_session"] == "2026-10-12"
    assert created["asset_selection"] == frozenset(request.asset_selection)
    assert (
        defs.resolve_job_def("preopen_fundamental_job").run_tags["dagster/max_runtime_seconds"]
        == "1800"
    )


def test_recovery_sensor_waits_for_the_network_instead_of_launching(session, monkeypatch):
    now = datetime(2026, 10, 6, 10, 45, tzinfo=UTC)

    class FrozenDatetime:
        @classmethod
        def now(cls, _):
            return now

    def unresolvable(host, *_args, **_kwargs):
        raise OSError(8, "nodename nor servname provided")

    monkeypatch.setattr(scheduling, "datetime", FrozenDatetime)
    monkeypatch.setattr(scheduling, "assert_database_schema_current", lambda: None)
    monkeypatch.setattr(scheduling, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(
        scheduling,
        "get_settings",
        lambda: SimpleNamespace(
            network_preflight_host="www.sec.gov", stale_workflow_reconciliation_hours=6
        ),
    )
    context = SimpleNamespace(instance=SimpleNamespace(get_run_records=lambda **_: []))

    monkeypatch.setattr(scheduling.socket, "getaddrinfo", unresolvable)
    offline = scheduling.daily_research_recovery_sensor._raw_fn(context)
    assert offline.skip_message == "Waiting for the network: www.sec.gov does not resolve (OSError)"

    monkeypatch.setattr(scheduling.socket, "getaddrinfo", lambda *_args, **_kwargs: [object()])
    online = scheduling.daily_research_recovery_sensor._raw_fn(context)
    assert isinstance(online, scheduling.RunRequest)
    assert online.asset_selection[0] == scheduling.AssetKey("daily_reference_refresh")


def test_network_preflight_is_off_when_no_host_is_configured() -> None:
    assert scheduling.provider_network_unavailable("") is None
