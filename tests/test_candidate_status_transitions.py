from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    Candidate,
    CandidateStatusTransition,
    FeatureSnapshot,
    ImmutableRecordError,
    Security,
)
from quant_research.domain.enums import CandidateStatus, OpportunityOrigin
from quant_research.services.review import (
    CANDIDATE_EXPIRY_BATCH_LIMIT,
    STALE_CANDIDATE_REASON,
    CandidateStatusChange,
    ReviewService,
    candidate_status_batch_id,
)


def _security(session: Session) -> Security:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    return security


@pytest.fixture
def feature_snapshot(session: Session) -> FeatureSnapshot:
    snapshot = FeatureSnapshot(
        security_id=_security(session).id,
        as_of=datetime(2026, 8, 13, 12, tzinfo=UTC),
        features={},
        source_timestamps={},
        calculation_version="expiry-ledger-test.v1",
    )
    session.add(snapshot)
    session.commit()
    return snapshot


def _candidate(
    session: Session,
    feature_snapshot: FeatureSnapshot,
    *,
    status: CandidateStatus,
    expires_at: datetime,
) -> Candidate:
    candidate = Candidate(
        security_id=feature_snapshot.security_id,
        feature_snapshot_id=feature_snapshot.id,
        status=status,
        origin_type=OpportunityOrigin.UNIVERSE_SCAN,
        as_of=expires_at - timedelta(days=1),
        gross_score=80,
        penalty_score=0,
        final_score=80,
        bucket="event",
        score_components={},
        why_surfaced="Expiry ledger fixture",
        first_rejection="Fixture only",
        expires_at=expires_at,
    )
    session.add(candidate)
    session.flush()
    return candidate


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def test_expiry_ledger_preserves_exact_eligibility_and_batch_identity(
    session: Session, feature_snapshot: FeatureSnapshot
) -> None:
    cutoff = datetime(2026, 8, 13, 20, tzinfo=UTC)
    eligible = {
        status: _candidate(
            session,
            feature_snapshot,
            status=status,
            expires_at=cutoff - timedelta(microseconds=1),
        )
        for status in (
            CandidateStatus.EXTRACTED,
            CandidateStatus.SCORED,
            CandidateStatus.DAILY_QUEUE,
            CandidateStatus.EVIDENCE_GATHERING,
            CandidateStatus.VALUATION_READY,
            CandidateStatus.READY_FOR_REVIEW,
            CandidateStatus.DEFERRED,
        )
    }
    protected = {
        status: _candidate(
            session,
            feature_snapshot,
            status=status,
            expires_at=cutoff - timedelta(days=1),
        )
        for status in (
            CandidateStatus.APPROVED_TRADE_INTENT,
            CandidateStatus.REJECTED,
            CandidateStatus.EXPIRED,
        )
    }
    at_boundary = _candidate(
        session,
        feature_snapshot,
        status=CandidateStatus.EXTRACTED,
        expires_at=cutoff,
    )
    future = _candidate(
        session,
        feature_snapshot,
        status=CandidateStatus.EXTRACTED,
        expires_at=cutoff + timedelta(microseconds=1),
    )
    without_expiry = _candidate(
        session,
        feature_snapshot,
        status=CandidateStatus.EXTRACTED,
        expires_at=cutoff,
    )
    without_expiry.expires_at = None
    session.commit()

    count = ReviewService(session).expire_stale(
        cutoff,
        actor="dagster",
        workflow_name="nightly_reconciliation",
        workflow_run_id="dagster-run-123",
    )

    expected_batch_id = candidate_status_batch_id(
        workflow_name="nightly_reconciliation",
        workflow_run_id="dagster-run-123",
        effective_at=cutoff,
    )
    transitions = list(
        session.scalars(
            select(CandidateStatusTransition).order_by(CandidateStatusTransition.previous_status)
        )
    )
    assert count == len(eligible) == len(transitions) == 7
    assert {row.candidate_id for row in transitions} == {
        candidate.id for candidate in eligible.values()
    }
    assert {row.previous_status for row in transitions} == set(eligible)
    assert {row.new_status for row in transitions} == {CandidateStatus.EXPIRED}
    assert {row.reason for row in transitions} == {STALE_CANDIDATE_REASON}
    assert {row.actor for row in transitions} == {"dagster"}
    assert {row.workflow_name for row in transitions} == {"nightly_reconciliation"}
    assert {row.workflow_run_id for row in transitions} == {"dagster-run-123"}
    assert {row.batch_id for row in transitions} == {expected_batch_id}
    assert len({row.transition_key for row in transitions}) == len(transitions)
    assert {_as_utc(row.expiry_cutoff) for row in transitions} == {cutoff}
    assert {_as_utc(row.effective_at) for row in transitions} == {cutoff}
    assert all(row.created_at is not None for row in transitions)
    assert all(candidate.status == CandidateStatus.EXPIRED for candidate in eligible.values())
    assert all(candidate.status == status for status, candidate in protected.items())
    assert at_boundary.status == CandidateStatus.EXTRACTED
    assert future.status == CandidateStatus.EXTRACTED
    assert without_expiry.status == CandidateStatus.EXTRACTED


@pytest.mark.parametrize("status", [CandidateStatus.SCORED, CandidateStatus.EXTRACTED])
def test_expiry_retry_is_idempotent(
    session: Session, feature_snapshot: FeatureSnapshot, status: CandidateStatus
) -> None:
    cutoff = datetime(2026, 8, 13, 20, tzinfo=UTC)
    candidate = _candidate(
        session,
        feature_snapshot,
        status=status,
        expires_at=cutoff - timedelta(seconds=1),
    )
    session.commit()
    service = ReviewService(session)
    arguments = {
        "actor": "dagster",
        "workflow_name": "nightly_reconciliation",
        "workflow_run_id": "retryable-run",
    }

    assert service.expire_stale(cutoff, **arguments) == 1
    first = session.scalar(
        select(CandidateStatusTransition).where(
            CandidateStatusTransition.candidate_id == candidate.id
        )
    )
    assert first is not None
    assert service.expire_stale(cutoff, **arguments) == 0
    assert session.scalar(select(func.count()).select_from(CandidateStatusTransition)) == 1
    assert session.get(CandidateStatusTransition, first.id).transition_key == first.transition_key


def test_batch_transitions_match_single_contract_with_constant_selects(
    session: Session, feature_snapshot: FeatureSnapshot
) -> None:
    effective_at = datetime(2026, 8, 13, 21, tzinfo=UTC)
    candidates = [
        _candidate(
            session,
            feature_snapshot,
            status=CandidateStatus.SCORED,
            expires_at=effective_at + timedelta(days=1),
        )
        for _ in range(4)
    ]
    service = ReviewService(session)
    predecessors = [
        service.transition_candidate(
            candidate,
            CandidateStatus.DAILY_QUEUE,
            reason="initial_queue",
            actor="test",
            workflow_name="batch-equivalence",
            workflow_run_id=f"initial-{index}",
            effective_at=effective_at - timedelta(hours=1),
        )
        for index, candidate in enumerate(candidates)
    ]
    session.commit()
    assert all(predecessor is not None for predecessor in predecessors)

    select_count = 0

    def count_selects(*statement: object) -> None:
        nonlocal select_count
        if str(statement[2]).lstrip().upper().startswith("SELECT"):
            select_count += 1

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", count_selects)
    try:
        single = service.transition_candidate(
            candidates[0],
            CandidateStatus.EVIDENCE_GATHERING,
            reason="underwriting_resumed",
            actor="test",
            workflow_name="batch-equivalence",
            workflow_run_id="recovery-run",
            effective_at=effective_at,
        )
    finally:
        event.remove(bind, "before_cursor_execute", count_selects)
    single_selects = select_count

    select_count = 0
    event.listen(bind, "before_cursor_execute", count_selects)
    try:
        batch = service.transition_candidates(
            [
                CandidateStatusChange(
                    candidate=candidate,
                    new_status=CandidateStatus.EVIDENCE_GATHERING,
                    reason="underwriting_resumed",
                )
                for candidate in candidates[1:]
            ],
            actor="test",
            workflow_name="batch-equivalence",
            workflow_run_id="recovery-run",
            effective_at=effective_at,
        )
    finally:
        event.remove(bind, "before_cursor_execute", count_selects)

    assert single is not None
    assert all(transition is not None for transition in batch)
    assert single_selects == select_count == 2
    expected_fields = {
        "previous_status": single.previous_status,
        "new_status": single.new_status,
        "reason": single.reason,
        "actor": single.actor,
        "workflow_name": single.workflow_name,
        "workflow_run_id": single.workflow_run_id,
        "batch_id": single.batch_id,
        "expiry_cutoff": single.expiry_cutoff,
        "effective_at": single.effective_at,
    }
    for index, transition in enumerate(batch, start=1):
        assert transition is not None
        assert {
            "previous_status": transition.previous_status,
            "new_status": transition.new_status,
            "reason": transition.reason,
            "actor": transition.actor,
            "workflow_name": transition.workflow_name,
            "workflow_run_id": transition.workflow_run_id,
            "batch_id": transition.batch_id,
            "expiry_cutoff": transition.expiry_cutoff,
            "effective_at": transition.effective_at,
        } == expected_fields
        assert transition.predecessor_transition_id == predecessors[index].id  # type: ignore[union-attr]
        assert transition.transition_key


def test_repeated_status_cycle_with_same_workflow_identity_is_cycle_safe(
    session: Session, feature_snapshot: FeatureSnapshot
) -> None:
    candidate = _candidate(
        session,
        feature_snapshot,
        status=CandidateStatus.SCORED,
        expires_at=datetime(2026, 8, 14, tzinfo=UTC),
    )
    session.commit()
    service = ReviewService(session)
    arguments = {
        "reason": "cycle_fixture",
        "actor": "test",
        "workflow_name": "cycle_test",
        "workflow_run_id": "stable-workflow-run",
        "effective_at": datetime(2026, 8, 13, tzinfo=UTC),
    }

    first = service.transition_candidate(
        candidate,
        CandidateStatus.DAILY_QUEUE,
        **arguments,
    )
    second = service.transition_candidate(
        candidate,
        CandidateStatus.SCORED,
        **arguments,
    )
    third = service.transition_candidate(
        candidate,
        CandidateStatus.DAILY_QUEUE,
        **arguments,
    )
    session.commit()

    assert first is not None and second is not None and third is not None
    assert first.predecessor_transition_id is None
    assert second.predecessor_transition_id == first.id
    assert third.predecessor_transition_id == second.id
    assert len({first.transition_key, second.transition_key, third.transition_key}) == 3
    assert candidate.status == CandidateStatus.DAILY_QUEUE
    assert (
        service.transition_candidate(
            candidate,
            CandidateStatus.DAILY_QUEUE,
            **arguments,
        )
        is None
    )
    session.commit()
    assert session.query(CandidateStatusTransition).count() == 3


def test_expiry_batch_is_bounded(session: Session, feature_snapshot: FeatureSnapshot) -> None:
    cutoff = datetime(2026, 8, 13, 20, tzinfo=UTC)
    candidates = [
        _candidate(
            session,
            feature_snapshot,
            status=CandidateStatus.SCORED,
            expires_at=cutoff - timedelta(seconds=index + 1),
        )
        for index in range(3)
    ]
    session.commit()

    assert ReviewService(session).expire_stale(cutoff, limit=2) == 2
    assert sum(candidate.status == CandidateStatus.EXPIRED for candidate in candidates) == 2
    assert ReviewService(session).expire_stale(cutoff, limit=2) == 1
    assert all(candidate.status == CandidateStatus.EXPIRED for candidate in candidates)
    assert CANDIDATE_EXPIRY_BATCH_LIMIT >= 3


def test_candidate_status_transition_is_immutable(
    session: Session, feature_snapshot: FeatureSnapshot
) -> None:
    cutoff = datetime(2026, 8, 13, 20, tzinfo=UTC)
    _candidate(
        session,
        feature_snapshot,
        status=CandidateStatus.SCORED,
        expires_at=cutoff - timedelta(seconds=1),
    )
    session.commit()
    ReviewService(session).expire_stale(cutoff, workflow_run_id="immutable-run")
    transition = session.scalar(select(CandidateStatusTransition))
    assert transition is not None

    transition.reason = "tampered"
    with pytest.raises(ImmutableRecordError, match="candidate status transitions"):
        session.commit()
    session.rollback()

    transition = session.get(CandidateStatusTransition, transition.id)
    assert transition is not None
    session.delete(transition)
    with pytest.raises(ImmutableRecordError, match="candidate status transitions"):
        session.commit()
    session.rollback()


def test_expiry_rolls_back_candidate_when_ledger_write_fails(
    session: Session, feature_snapshot: FeatureSnapshot
) -> None:
    cutoff = datetime(2026, 8, 13, 20, tzinfo=UTC)
    candidate = _candidate(
        session,
        feature_snapshot,
        status=CandidateStatus.SCORED,
        expires_at=cutoff - timedelta(seconds=1),
    )
    session.commit()

    def reject_ledger_write(*_: Any) -> None:
        raise RuntimeError("controlled ledger failure")

    event.listen(CandidateStatusTransition, "before_insert", reject_ledger_write)
    try:
        with pytest.raises(RuntimeError, match="controlled ledger failure"):
            ReviewService(session).expire_stale(cutoff, workflow_run_id="failed-run")
    finally:
        event.remove(CandidateStatusTransition, "before_insert", reject_ledger_write)

    assert session.get(Candidate, candidate.id).status == CandidateStatus.SCORED
    assert session.scalar(select(func.count()).select_from(CandidateStatusTransition)) == 0


def test_migration_creates_empty_ledger_without_historical_backfill() -> None:
    migration = importlib.import_module(
        "migrations.versions.20260813_0012_candidate_status_transitions"
    )
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    metadata = sa.MetaData()
    candidates = sa.Table(
        "candidates",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("status", sa.String(length=32), nullable=False),
    )
    metadata.create_all(engine)
    historical_id = UUID("00000000-0000-0000-0000-000000000048")

    with engine.begin() as connection:
        connection.execute(
            candidates.insert(),
            {"id": historical_id, "status": CandidateStatus.EXPIRED.value},
        )
        original_op = migration.op
        migration.op = Operations(MigrationContext.configure(connection))
        try:
            migration.upgrade()
            migration.upgrade()
        finally:
            migration.op = original_op

        inspector = sa.inspect(connection)
        assert inspector.has_table("candidate_status_transitions")
        ledger = sa.Table(
            "candidate_status_transitions",
            sa.MetaData(),
            autoload_with=connection,
        )
        assert connection.scalar(select(func.count()).select_from(ledger)) == 0
        assert connection.scalar(select(func.count()).select_from(candidates)) == 1
        with pytest.raises(RuntimeError, match="cannot be safely downgraded"):
            migration.downgrade()

    engine.dispose()


def test_general_transition_migration_preserves_ledger_and_requires_expiry_cutoff() -> None:
    initial = importlib.import_module(
        "migrations.versions.20260813_0012_candidate_status_transitions"
    )
    general = importlib.import_module(
        "migrations.versions.20260813_0013_general_candidate_transitions"
    )
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    metadata = sa.MetaData()
    candidates = sa.Table(
        "candidates",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("status", sa.String(length=32), nullable=False),
    )
    metadata.create_all(engine)
    candidate_id = UUID("00000000-0000-0000-0000-000000000013")

    with engine.begin() as connection:
        connection.execute(
            candidates.insert(),
            {"id": candidate_id, "status": CandidateStatus.SCORED.value},
        )
        original_initial_op = initial.op
        original_general_op = general.op
        operations = Operations(MigrationContext.configure(connection))
        initial.op = operations
        general.op = operations
        try:
            initial.upgrade()
            general.upgrade()
        finally:
            initial.op = original_initial_op
            general.op = original_general_op

        ledger = sa.Table(
            "candidate_status_transitions",
            sa.MetaData(),
            autoload_with=connection,
        )
        row = {
            "id": UUID("00000000-0000-0000-0000-000000000130").hex,
            "candidate_id": candidate_id.hex,
            "previous_status": CandidateStatus.SCORED.value,
            "new_status": CandidateStatus.DAILY_QUEUE.value,
            "reason": "selected_for_daily_queue",
            "actor": "migration-test",
            "workflow_name": "publish_daily_queue",
            "workflow_run_id": "migration-test-run",
            "batch_id": "b" * 64,
            "transition_key": "t" * 64,
            "expiry_cutoff": None,
            "effective_at": datetime(2026, 8, 13, tzinfo=UTC),
            "created_at": datetime(2026, 8, 13, tzinfo=UTC),
        }
        connection.execute(ledger.insert(), row)
        with pytest.raises(sa.exc.IntegrityError):
            connection.execute(
                ledger.insert(),
                row
                | {
                    "id": UUID("00000000-0000-0000-0000-000000000131").hex,
                    "new_status": CandidateStatus.EXPIRED.value,
                    "transition_key": "e" * 64,
                },
            )

    engine.dispose()


def test_predecessor_migration_is_safe_and_idempotent() -> None:
    initial = importlib.import_module(
        "migrations.versions.20260813_0012_candidate_status_transitions"
    )
    general = importlib.import_module(
        "migrations.versions.20260813_0013_general_candidate_transitions"
    )
    predecessor = importlib.import_module(
        "migrations.versions.20260813_0014_transition_predecessors"
    )
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    metadata = sa.MetaData()
    sa.Table(
        "candidates",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("status", sa.String(length=32), nullable=False),
    )
    metadata.create_all(engine)

    with engine.begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        originals = (initial.op, general.op, predecessor.op)
        initial.op = general.op = predecessor.op = operations
        try:
            initial.upgrade()
            general.upgrade()
            predecessor.upgrade()
            predecessor.upgrade()
        finally:
            initial.op, general.op, predecessor.op = originals

        inspector = sa.inspect(connection)
        columns = {
            column["name"] for column in inspector.get_columns("candidate_status_transitions")
        }
        indexes = {index["name"] for index in inspector.get_indexes("candidate_status_transitions")}
        assert "predecessor_transition_id" in columns
        assert "ix_candidate_status_transition_predecessor" in indexes
        with pytest.raises(RuntimeError, match="cannot be safely downgraded"):
            predecessor.downgrade()

    engine.dispose()
