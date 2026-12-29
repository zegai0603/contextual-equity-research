from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import DBAPIError


def test_execution_integrity_migration_backfills_and_enforces_database_boundaries() -> None:
    migration = importlib.import_module("migrations.versions.20260818_0017_execution_integrity")
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    metadata = sa.MetaData()
    executions = sa.Table(
        "paper_executions",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("filled_quantity", sa.Numeric, nullable=False),
        sa.Column("first_filled_at", sa.DateTime(timezone=True)),
    )
    events = sa.Table(
        "paper_execution_events",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("execution_id", sa.String, nullable=False),
        sa.Column("broker_status", sa.String),
        sa.Column("event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON, nullable=False),
    )
    snapshots = sa.Table(
        "research_snapshots",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("payload", sa.JSON, nullable=False),
    )
    approvals = sa.Table(
        "research_approvals",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("rationale", sa.String, nullable=False),
    )
    transitions = sa.Table(
        "candidate_status_transitions",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("reason", sa.String, nullable=False),
    )
    metadata.create_all(engine)
    first_fill = datetime(2026, 8, 18, 1, tzinfo=UTC)

    with engine.begin() as connection:
        connection.execute(
            executions.insert(),
            {"id": "filled", "filled_quantity": 1, "first_filled_at": None},
        )
        connection.execute(
            events.insert(),
            {
                "id": "fill-event",
                "execution_id": "filled",
                "broker_status": "partially_filled",
                "event_at": first_fill,
                "payload": {},
            },
        )
        connection.execute(snapshots.insert(), {"id": "snapshot", "payload": {}})
        connection.execute(approvals.insert(), {"id": "approval", "rationale": "valid"})
        connection.execute(transitions.insert(), {"id": "transition", "reason": "valid"})

        original_op = migration.op
        migration.op = Operations(MigrationContext.configure(connection))
        try:
            migration.upgrade()
            migration.upgrade()
        finally:
            migration.op = original_op

        assert connection.scalar(
            sa.select(executions.c.first_filled_at).where(executions.c.id == "filled")
        ) == first_fill.replace(tzinfo=None)

        connection.execute(
            events.insert(),
            {
                "id": "legitimate-insert",
                "execution_id": "filled",
                "broker_status": "filled",
                "event_at": first_fill + timedelta(seconds=1),
                "payload": {},
            },
        )
        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(
                events.update().where(events.c.id == "fill-event").values(payload={"x": 1})
            )
        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(events.delete().where(events.c.id == "fill-event"))
        with pytest.raises(DBAPIError, match="immutable"):
            connection.execute(
                snapshots.update().where(snapshots.c.id == "snapshot").values(payload={"x": 1})
            )
        connection.execute(snapshots.delete().where(snapshots.c.id == "snapshot"))
        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(
                approvals.update().where(approvals.c.id == "approval").values(rationale="changed")
            )
        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(approvals.delete().where(approvals.c.id == "approval"))
        with pytest.raises(DBAPIError, match="immutable"):
            connection.execute(
                transitions.update()
                .where(transitions.c.id == "transition")
                .values(reason="changed")
            )
        connection.execute(transitions.delete().where(transitions.c.id == "transition"))

        connection.execute(
            executions.insert(),
            {"id": "new", "filled_quantity": 0, "first_filled_at": None},
        )
        with pytest.raises(DBAPIError, match="first_filled_at is required"):
            connection.execute(
                executions.update().where(executions.c.id == "new").values(filled_quantity=1)
            )
        connection.execute(
            executions.update()
            .where(executions.c.id == "new")
            .values(filled_quantity=1, first_filled_at=first_fill)
        )
        with pytest.raises(DBAPIError, match="immutable"):
            connection.execute(
                executions.update()
                .where(executions.c.id == "new")
                .values(first_filled_at=first_fill + timedelta(seconds=1))
            )

    engine.dispose()
