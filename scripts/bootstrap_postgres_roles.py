from __future__ import annotations

import os
import re
from typing import Any

import psycopg
from psycopg import sql

ROLE_PASSWORDS = {
    "contextual_owner": "POSTGRES_MIGRATION_PASSWORD",
    "contextual_api": "POSTGRES_API_PASSWORD",
    "contextual_worker": "POSTGRES_WORKER_PASSWORD",
    "contextual_dagster": "POSTGRES_DAGSTER_PASSWORD",
}
DEV_PASSWORDS = {
    "contextual-dev-owner",
    "contextual-dev-api",
    "contextual-dev-worker",
    "contextual-dev-dagster",
    "quant",
}
SAFE_PASSWORD = re.compile(r"^[A-Za-z0-9._~-]{12,128}$")

APPLICATION_TABLES = (
    "account_activities",
    "account_equity_sessions",
    "approved_trade_intents",
    "candidate_publications",
    "candidate_status_transitions",
    "candidates",
    "capital_structure_snapshots",
    "claims",
    "dead_letters",
    "decisions",
    "detector_evaluations",
    "detector_runs",
    "documents",
    "earnings_calendar_snapshots",
    "event_clusters",
    "event_documents",
    "evidence_items",
    "feature_snapshots",
    "fundamental_snapshots",
    "filing_coverage_observations",
    "market_events",
    "model_runs",
    "paper_entry_queue_publications",
    "paper_execution_challenge_uses",
    "paper_execution_challenges",
    "paper_execution_control_events",
    "paper_execution_events",
    "paper_executions",
    "paper_path_kill_events",
    "portfolio_positions",
    "portfolio_snapshots",
    "price_bars",
    "research_approvals",
    "research_case_revisions",
    "research_cases",
    "research_snapshots",
    "risk_proposals",
    "securities",
    "security_eligibility_snapshots",
    "source_cursors",
    "sources",
    "strategy_positions",
    "trade_intent_invalidations",
    "valuation_runs",
    "workflow_runs",
)
# The API serves only GET routes. Its one write is the kill switch (paper_control disable/enable
# run in the API container so they work while the worker is down). Portfolio sync, cancel and
# position review run in dagster-code under the worker role.
API_INSERT_TABLES = ("paper_execution_control_events",)
API_UPDATE_TABLES: tuple[str, ...] = ()
API_DELETE_TABLES: tuple[str, ...] = ()
RUNTIME_READ_TABLES = (*APPLICATION_TABLES, "alembic_version")
ROLE_TABLE_PRIVILEGES: dict[str, dict[str, tuple[str, ...]]] = {
    "contextual_api": {
        "SELECT": RUNTIME_READ_TABLES,
        "INSERT": API_INSERT_TABLES,
        "UPDATE": API_UPDATE_TABLES,
        "DELETE": API_DELETE_TABLES,
    },
    "contextual_worker": {
        "SELECT": RUNTIME_READ_TABLES,
        "INSERT": APPLICATION_TABLES,
        "UPDATE": APPLICATION_TABLES,
        "DELETE": APPLICATION_TABLES,
    },
}


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"missing required environment variable: {name}")
    return value


def _validated_password(name: str, *, app_env: str) -> str:
    value = _required(name)
    if not SAFE_PASSWORD.fullmatch(value):
        raise RuntimeError(
            f"{name} must be 12-128 URI-safe characters: letters, digits, '.', '_', '~', '-'"
        )
    if app_env != "development" and value in DEV_PASSWORDS:
        raise RuntimeError(f"{name} uses a development-only credential outside development")
    return value


def _ensure_login_role(cursor: psycopg.Cursor[Any], role: str, password: str) -> None:
    exists = cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    if exists is None:
        cursor.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role),
                sql.Literal(password),
            )
        )
    else:
        cursor.execute(
            sql.SQL(
                "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOREPLICATION PASSWORD {}"
            ).format(sql.Identifier(role), sql.Literal(password))
        )


def _transfer_schema_objects(cursor: psycopg.Cursor[Any], *, schema: str, owner: str) -> None:
    relations = cursor.execute(
        """
        SELECT c.relkind, c.relname
          FROM pg_class AS c
          JOIN pg_namespace AS n ON n.oid = c.relnamespace
         WHERE n.nspname = %s
           AND c.relkind IN ('r', 'p', 'S', 'v', 'm')
           AND NOT (
               c.relkind = 'S'
               AND EXISTS (
                   SELECT 1
                     FROM pg_depend AS d
                    WHERE d.classid = 'pg_class'::regclass
                      AND d.objid = c.oid
                      AND d.refclassid = 'pg_class'::regclass
                      AND d.deptype IN ('a', 'i')
               )
           )
         ORDER BY CASE WHEN c.relkind = 'S' THEN 1 ELSE 0 END, c.relname
        """,
        (schema,),
    ).fetchall()
    kinds = {"r": "TABLE", "p": "TABLE", "S": "SEQUENCE", "v": "VIEW", "m": "MATERIALIZED VIEW"}
    for kind, name in relations:
        cursor.execute(
            sql.SQL("ALTER {} {}.{} OWNER TO {}").format(
                sql.SQL(kinds[str(kind)]),
                sql.Identifier(schema),
                sql.Identifier(str(name)),
                sql.Identifier(owner),
            )
        )

    routines = cursor.execute(
        """
        SELECT p.proname, pg_get_function_identity_arguments(p.oid)
          FROM pg_proc AS p
          JOIN pg_namespace AS n ON n.oid = p.pronamespace
         WHERE n.nspname = %s
           AND NOT EXISTS (
               SELECT 1 FROM pg_depend AS d
                WHERE d.objid = p.oid AND d.deptype = 'e'
           )
        """,
        (schema,),
    ).fetchall()
    for name, arguments in routines:
        cursor.execute(
            sql.SQL("ALTER FUNCTION {}.{}({}) OWNER TO {}").format(
                sql.Identifier(schema),
                sql.Identifier(str(name)),
                sql.SQL(str(arguments)),
                sql.Identifier(owner),
            )
        )


def _ensure_price_partition_functions(cursor: psycopg.Cursor[Any]) -> None:
    cursor.execute(
        """
        CREATE OR REPLACE FUNCTION public.contextual_create_price_partition(
            partition_name text,
            range_start timestamptz,
            range_end timestamptz
        ) RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        BEGIN
            IF partition_name !~ '^price_bars_y[0-9]{4}m(0[1-9]|1[0-2])$'
               OR range_end <= range_start THEN
                RAISE EXCEPTION 'invalid price partition request';
            END IF;
            IF to_regclass(format('public.%I', partition_name)) IS NOT NULL THEN
                RETURN false;
            END IF;
            EXECUTE format(
                'CREATE TABLE public.%I PARTITION OF public.price_bars '
                'FOR VALUES FROM (%L) TO (%L)',
                partition_name,
                range_start,
                range_end
            );
            RETURN true;
        END;
        $$
        """
    )
    cursor.execute(
        """
        CREATE OR REPLACE FUNCTION public.contextual_drop_price_partition(
            partition_name text
        ) RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            attached boolean;
        BEGIN
            IF partition_name !~ '^price_bars_y[0-9]{4}m(0[1-9]|1[0-2])$' THEN
                RAISE EXCEPTION 'invalid price partition request';
            END IF;
            SELECT EXISTS (
                SELECT 1
                  FROM pg_inherits inheritance
                  JOIN pg_class child ON child.oid = inheritance.inhrelid
                  JOIN pg_class parent ON parent.oid = inheritance.inhparent
                  JOIN pg_namespace namespace ON namespace.oid = child.relnamespace
                 WHERE namespace.nspname = 'public'
                   AND child.relname = partition_name
                   AND parent.relname = 'price_bars'
            ) INTO attached;
            IF NOT attached THEN
                RETURN false;
            END IF;
            EXECUTE format('DROP TABLE public.%I', partition_name);
            RETURN true;
        END;
        $$
        """
    )


def _ensure_dagster_health_function(cursor: psycopg.Cursor[Any]) -> None:
    cursor.execute(
        """
        CREATE OR REPLACE FUNCTION dagster.contextual_scheduler_heartbeat()
        RETURNS timestamp with time zone
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $$
        DECLARE
            heartbeat timestamp with time zone;
        BEGIN
            IF to_regclass('dagster.daemon_heartbeats') IS NULL THEN
                RETURN NULL;
            END IF;
            EXECUTE
                'SELECT max(timestamp) FROM dagster.daemon_heartbeats '
                'WHERE daemon_type = ''SCHEDULER'''
                INTO heartbeat;
            RETURN heartbeat;
        END;
        $$
        """
    )
    cursor.execute(
        "ALTER FUNCTION dagster.contextual_scheduler_heartbeat() OWNER TO contextual_dagster"
    )
    cursor.execute("REVOKE ALL ON FUNCTION dagster.contextual_scheduler_heartbeat() FROM PUBLIC")
    cursor.execute("GRANT USAGE ON SCHEMA dagster TO contextual_api")
    cursor.execute(
        "GRANT EXECUTE ON FUNCTION dagster.contextual_scheduler_heartbeat() TO contextual_api"
    )


def _grant_runtime_table_privileges(cursor: psycopg.Cursor[Any]) -> None:
    existing = {
        str(row[0])
        for row in cursor.execute(
            """
            SELECT tablename
              FROM pg_tables
             WHERE schemaname = 'public'
            """
        ).fetchall()
    }
    partitions = {
        str(row[0])
        for row in cursor.execute(
            """
            SELECT child.relname
              FROM pg_inherits inheritance
              JOIN pg_class child ON child.oid = inheritance.inhrelid
              JOIN pg_namespace namespace ON namespace.oid = child.relnamespace
             WHERE namespace.nspname = 'public'
            """
        ).fetchall()
    }
    unknown = existing - set(APPLICATION_TABLES) - {"alembic_version"} - partitions
    if unknown:
        raise RuntimeError(
            "PostgreSQL grant matrix is missing application tables: " + ", ".join(sorted(unknown))
        )
    for role, grants in ROLE_TABLE_PRIVILEGES.items():
        cursor.execute(
            sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(
                sql.Identifier(role)
            )
        )
        cursor.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE contextual_owner IN SCHEMA public "
                "REVOKE ALL ON TABLES FROM {}"
            ).format(sql.Identifier(role))
        )
        for privilege, allowed in grants.items():
            tables = sorted(existing.intersection(allowed))
            if not tables:
                continue
            cursor.execute(
                sql.SQL("GRANT {} ON TABLE {} TO {}").format(
                    sql.SQL(privilege),
                    sql.SQL(", ").join(sql.Identifier("public", table) for table in tables),
                    sql.Identifier(role),
                )
            )


def _grant_runtime_function_privileges(cursor: psycopg.Cursor[Any]) -> None:
    for role in ("contextual_api", "contextual_worker"):
        cursor.execute(
            sql.SQL("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO {}").format(
                sql.Identifier(role)
            )
        )
        cursor.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE contextual_owner IN SCHEMA public "
                "REVOKE ALL ON FUNCTIONS FROM {}"
            ).format(sql.Identifier(role))
        )
    for signature in (
        "contextual_create_price_partition(text,timestamp with time zone,timestamp with time zone)",
        "contextual_drop_price_partition(text)",
    ):
        cursor.execute(
            sql.SQL("REVOKE EXECUTE ON FUNCTION public.{} FROM contextual_api").format(
                sql.SQL(signature)
            )
        )


def bootstrap() -> None:
    app_env = os.environ.get("APP_ENV", "development")
    passwords = {
        role: _validated_password(variable, app_env=app_env)
        for role, variable in ROLE_PASSWORDS.items()
    }

    with psycopg.connect(  # noqa: SIM117
        host=_required("POSTGRES_ADMIN_HOST"),
        port=int(_required("POSTGRES_ADMIN_PORT")),
        dbname=_required("POSTGRES_ADMIN_DATABASE"),
        user=_required("POSTGRES_ADMIN_USER"),
        password=_required("POSTGRES_ADMIN_PASSWORD"),
        autocommit=True,
    ) as connection:
        with connection.cursor() as cursor:
            for role, password in passwords.items():
                _ensure_login_role(cursor, role, password)

            _ensure_price_partition_functions(cursor)
            cursor.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            cursor.execute("GRANT USAGE, CREATE ON SCHEMA public TO contextual_owner")
            cursor.execute(
                sql.SQL("GRANT CONNECT, CREATE ON DATABASE {} TO contextual_owner").format(
                    sql.Identifier(connection.info.dbname)
                )
            )
            cursor.execute("CREATE SCHEMA IF NOT EXISTS dagster AUTHORIZATION contextual_dagster")
            cursor.execute("ALTER SCHEMA dagster OWNER TO contextual_dagster")

            _transfer_schema_objects(cursor, schema="public", owner="contextual_owner")
            _transfer_schema_objects(cursor, schema="dagster", owner="contextual_dagster")
            _ensure_dagster_health_function(cursor)

            cursor.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC")
            cursor.execute("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC")
            cursor.execute("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC")
            _grant_runtime_table_privileges(cursor)
            _grant_runtime_function_privileges(cursor)
            for role in ("contextual_api", "contextual_worker"):
                cursor.execute(
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        sql.Identifier(connection.info.dbname), sql.Identifier(role)
                    )
                )
                cursor.execute(
                    sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role))
                )
                cursor.execute(
                    sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}").format(
                        sql.Identifier(role)
                    )
                )
                cursor.execute(
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE contextual_owner IN SCHEMA public "
                        "GRANT USAGE, SELECT ON SEQUENCES TO {}"
                    ).format(sql.Identifier(role))
                )

            cursor.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO contextual_dagster").format(
                    sql.Identifier(connection.info.dbname)
                )
            )
            cursor.execute("GRANT USAGE, CREATE ON SCHEMA dagster TO contextual_dagster")

    print("postgres_role_bootstrap_complete")


if __name__ == "__main__":
    bootstrap()
