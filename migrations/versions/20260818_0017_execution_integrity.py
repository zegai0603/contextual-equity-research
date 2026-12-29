"""Add canonical first-fill time and database-enforced immutable ledgers.

Revision ID: 20260818_0017
Revises: 20260817_0016

Historical fill clocks are populated only from persisted partial/full-fill events. Rows
without that evidence intentionally remain unassessable. Automated research snapshots
and transitions retain DELETE support for the existing archive-then-delete policy, but
the database rejects in-place updates. Permanent financial ledgers reject both UPDATE
and DELETE.
"""

import sqlalchemy as sa
from alembic import op

revision = "20260818_0017"
down_revision = "20260817_0016"
branch_labels = None
depends_on = None


_ARCHIVE_DELETE_TABLES = (
    "candidate_publications",
    "candidate_status_transitions",
    "evidence_items",
    "research_snapshots",
    "risk_proposals",
    "valuation_runs",
)

_PERMANENT_APPEND_ONLY_TABLES = (
    "approved_trade_intents",
    "capital_structure_snapshots",
    "decisions",
    "detector_evaluations",
    "fundamental_snapshots",
    "paper_entry_queue_publications",
    "paper_execution_challenge_uses",
    "paper_execution_control_events",
    "paper_execution_events",
    "portfolio_positions",
    "portfolio_snapshots",
    "research_approvals",
    "research_case_revisions",
    "trade_intent_invalidations",
)


def _backfill_first_fill() -> None:
    op.execute(
        sa.text(
            """
            UPDATE paper_executions
            SET first_filled_at = (
                SELECT MIN(paper_execution_events.event_at)
                FROM paper_execution_events
                WHERE paper_execution_events.execution_id = paper_executions.id
                  AND paper_execution_events.broker_status IN ('partially_filled', 'filled')
            )
            WHERE paper_executions.filled_quantity > 0
              AND paper_executions.first_filled_at IS NULL
              AND EXISTS (
                  SELECT 1
                  FROM paper_execution_events
                  WHERE paper_execution_events.execution_id = paper_executions.id
                    AND paper_execution_events.broker_status IN ('partially_filled', 'filled')
              )
            """
        )
    )


def _create_sqlite_triggers(tables: set[str]) -> None:
    for table in _ARCHIVE_DELETE_TABLES:
        if table not in tables:
            continue
        op.execute(
            sa.text(
                f"""
                CREATE TRIGGER IF NOT EXISTS contextual_{table}_immutable_update
                BEFORE UPDATE ON {table}
                BEGIN
                    SELECT RAISE(ABORT, '{table} is immutable');
                END
                """
            )
        )
    for table in _PERMANENT_APPEND_ONLY_TABLES:
        if table not in tables:
            continue
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                sa.text(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS
                        contextual_{table}_immutable_{operation.lower()}
                    BEFORE {operation} ON {table}
                    BEGIN
                        SELECT RAISE(ABORT, '{table} is append-only');
                    END
                    """
                )
            )
    if "paper_executions" in tables:
        op.execute(
            sa.text(
                """
                CREATE TRIGGER IF NOT EXISTS contextual_paper_first_fill_insert
                BEFORE INSERT ON paper_executions
                WHEN NEW.filled_quantity > 0 AND NEW.first_filled_at IS NULL
                BEGIN
                    SELECT RAISE(ABORT, 'positive fill requires first_filled_at');
                END
                """
            )
        )
        op.execute(
            sa.text(
                """
                CREATE TRIGGER IF NOT EXISTS contextual_paper_first_fill_update
                BEFORE UPDATE ON paper_executions
                WHEN (OLD.first_filled_at IS NOT NULL
                      AND NEW.first_filled_at IS NOT OLD.first_filled_at)
                   OR (OLD.filled_quantity = 0 AND NEW.filled_quantity > 0
                      AND NEW.first_filled_at IS NULL)
                BEGIN
                    SELECT RAISE(ABORT, 'first_filled_at is required and immutable');
                END
                """
            )
        )


def _create_postgresql_triggers(tables: set[str]) -> None:
    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION contextual_reject_immutable_mutation()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
            END;
            $$ LANGUAGE plpgsql
            """
        )
    )
    for table in (*_ARCHIVE_DELETE_TABLES, *_PERMANENT_APPEND_ONLY_TABLES):
        if table not in tables:
            continue
        operations = "UPDATE" if table in _ARCHIVE_DELETE_TABLES else "UPDATE OR DELETE"
        trigger = f"contextual_{table}_immutable"
        op.execute(sa.text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
        op.execute(
            sa.text(
                f"""
                CREATE TRIGGER {trigger}
                BEFORE {operations} ON {table}
                FOR EACH ROW EXECUTE FUNCTION contextual_reject_immutable_mutation()
                """
            )
        )
    if "paper_executions" in tables:
        op.execute(
            sa.text(
                """
                CREATE OR REPLACE FUNCTION contextual_enforce_first_fill_clock()
                RETURNS trigger AS $$
                BEGIN
                    IF TG_OP = 'INSERT' AND NEW.filled_quantity > 0
                       AND NEW.first_filled_at IS NULL THEN
                        RAISE EXCEPTION 'positive fill requires first_filled_at';
                    END IF;
                    IF TG_OP = 'UPDATE' AND OLD.first_filled_at IS NOT NULL
                       AND NEW.first_filled_at IS DISTINCT FROM OLD.first_filled_at THEN
                        RAISE EXCEPTION 'first_filled_at is immutable';
                    END IF;
                    IF TG_OP = 'UPDATE' AND OLD.filled_quantity = 0
                       AND NEW.filled_quantity > 0 AND NEW.first_filled_at IS NULL THEN
                        RAISE EXCEPTION 'positive fill requires first_filled_at';
                    END IF;
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql
                """
            )
        )
        op.execute(
            sa.text("DROP TRIGGER IF EXISTS contextual_paper_first_fill ON paper_executions")
        )
        op.execute(
            sa.text(
                """
                CREATE TRIGGER contextual_paper_first_fill
                BEFORE INSERT OR UPDATE ON paper_executions
                FOR EACH ROW EXECUTE FUNCTION contextual_enforce_first_fill_clock()
                """
            )
        )


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    tables = set(inspector.get_table_names())
    if "paper_executions" in tables:
        columns = {column["name"] for column in inspector.get_columns("paper_executions")}
        if "first_filled_at" not in columns:
            op.add_column(
                "paper_executions",
                sa.Column("first_filled_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "paper_execution_events" in tables:
            _backfill_first_fill()

    if connection.dialect.name == "postgresql":
        _create_postgresql_triggers(tables)
    elif connection.dialect.name == "sqlite":
        _create_sqlite_triggers(tables)
    else:
        raise RuntimeError(
            f"immutable-ledger triggers are unsupported for {connection.dialect.name}"
        )


def downgrade() -> None:
    raise RuntimeError("Execution clocks and immutable financial ledgers cannot be downgraded")
