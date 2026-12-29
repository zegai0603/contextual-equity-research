from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _compose() -> dict[str, object]:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text())


def test_python_runtime_is_non_root_and_legacy_volumes_have_narrow_migration() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "USER 10001:10001" in dockerfile
    assert "chown contextual:contextual /app/data /app/dagster/storage" in dockerfile
    assert "chown -R contextual:contextual /app" not in dockerfile

    services = _compose()["services"]  # type: ignore[index]
    permissions = services["volume-permissions"]  # type: ignore[index]
    assert permissions["user"] == "0:0"
    assert permissions["command"][-1] == ("chown -R 10001:10001 /app/data /app/dagster/storage")
    for service in ("api", "dagster-code", "dagster-daemon", "dagster-webserver"):
        assert "user" not in services[service]  # type: ignore[index]


def test_api_container_health_uses_liveness_not_operational_readiness() -> None:
    services = _compose()["services"]  # type: ignore[index]
    healthcheck = services["api"]["healthcheck"]["test"]  # type: ignore[index]

    assert "/startup" in healthcheck[-1]


def test_dagster_services_use_restartable_process_and_deep_liveness_checks() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    services = _compose()["services"]  # type: ignore[index]

    assert 'CMD ["dagster", "api", "grpc"' in dockerfile
    assert 'CMD ["dagster", "code-server", "start"' not in dockerfile

    code_healthcheck = services["dagster-code"]["healthcheck"]["test"]  # type: ignore[index]
    assert "DagsterGrpcClient" in code_healthcheck[-1]
    assert ".list_repositories()" in code_healthcheck[-1]

    daemon_healthcheck = services["dagster-daemon"]["healthcheck"]["test"]  # type: ignore[index]
    assert daemon_healthcheck == ["CMD", "dagster-daemon", "liveness-check"]


def test_daily_research_has_a_dedicated_singleton_queue_limit() -> None:
    dagster_config = yaml.safe_load((ROOT / "dagster" / "dagster.yaml").read_text())

    assert dagster_config["run_queue"]["max_concurrent_runs"] == 4
    assert dagster_config["run_queue"]["tag_concurrency_limits"] == [
        {
            "key": "contextual/concurrency",
            "value": "daily_research",
            "limit": 1,
        }
    ]


def test_services_use_explicit_secret_allowlists() -> None:
    services = _compose()["services"]  # type: ignore[index]
    for service in services.values():  # type: ignore[union-attr]
        assert "env_file" not in service

    api = services["api"]["environment"]  # type: ignore[index]
    worker = services["dagster-code"]["environment"]  # type: ignore[index]
    daemon = services["dagster-daemon"]["environment"]  # type: ignore[index]
    webserver = services["dagster-webserver"]["environment"]  # type: ignore[index]

    assert "ALPACA_OVERLAY_API_SECRET" not in api
    assert worker["ALPACA_OVERLAY_API_SECRET"] == "${ALPACA_OVERLAY_API_SECRET:-}"
    # Both read prices; no setting of the deleted old strategy account is left.
    for environment in (api, worker):
        assert environment["ALPACA_DATA_API_SECRET"] == "${ALPACA_DATA_API_SECRET:-}"
        assert not [name for name in environment if name.startswith("ALPACA_STRATEGY")]
    assert "DATABASE_URL" not in daemon
    assert "OBJECT_STORE_SECRET_KEY" not in daemon
    for environment in (daemon, webserver):
        assert set(environment) == {"DAGSTER_HOME", "DAGSTER_POSTGRES_URL"}

    assert "contextual_api:" in api["DATABASE_URL"]
    assert "contextual_worker:" in worker["DATABASE_URL"]
    assert "contextual_dagster:" in worker["DAGSTER_POSTGRES_URL"]
    assert "contextual_dagster:" in daemon["DAGSTER_POSTGRES_URL"]


def test_minio_policies_separate_read_and_write_without_delete() -> None:
    policy_root = ROOT / "deploy" / "minio"

    def actions(name: str) -> set[str]:
        policy = json.loads((policy_root / name).read_text())
        return {action for statement in policy["Statement"] for action in statement["Action"]}

    read = actions("api-read.json")
    write = actions("worker-write.json")
    assert {path.name for path in policy_root.iterdir()} == {"api-read.json", "worker-write.json"}
    assert "s3:GetObject" in read
    assert "s3:PutObject" not in read
    assert "s3:DeleteObject" not in read
    assert "s3:PutObject" in write
    # No code path deletes objects since cleanup wave 4.
    assert "s3:DeleteObject" not in write


def test_postgres_bootstrap_defines_non_admin_runtime_roles_and_default_grants() -> None:
    source = (ROOT / "scripts" / "bootstrap_postgres_roles.py").read_text()
    compose_environment = _compose()["services"]["postgres-access"]["environment"]  # type: ignore[index]
    for role in (
        "contextual_owner",
        "contextual_api",
        "contextual_worker",
        "contextual_dagster",
    ):
        assert role in source
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE" in source
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE contextual_owner" in source
    assert "REVOKE CREATE ON SCHEMA public FROM PUBLIC" in source
    assert "CREATE EXTENSION" not in source
    assert "d.deptype IN ('a', 'i')" in source
    assert "ORDER BY CASE WHEN c.relkind = 'S' THEN 1 ELSE 0 END" in source
    assert "dagster.contextual_scheduler_heartbeat()" in source
    assert "GRANT USAGE ON SCHEMA dagster TO contextual_api" in source
    assert "GRANT SELECT ON ALL TABLES IN SCHEMA dagster" not in source
    assert "POSTGRES_BOOTSTRAP_URL" not in source
    assert "POSTGRES_BOOTSTRAP_URL" not in compose_environment
    assert compose_environment["POSTGRES_ADMIN_HOST"] == "postgres"
    assert "POSTGRES_ADMIN_PASSWORD" in compose_environment


def test_postgres_runtime_grants_are_role_specific_and_finalized_after_migrations() -> None:
    import quant_research.db.models  # noqa: F401
    from quant_research.db.session import Base
    from scripts.bootstrap_postgres_roles import (
        API_DELETE_TABLES,
        API_INSERT_TABLES,
        API_UPDATE_TABLES,
        APPLICATION_TABLES,
        ROLE_TABLE_PRIVILEGES,
        RUNTIME_READ_TABLES,
    )

    source = (ROOT / "scripts" / "bootstrap_postgres_roles.py").read_text()
    services = _compose()["services"]  # type: ignore[index]
    api = ROLE_TABLE_PRIVILEGES["contextual_api"]
    worker = ROLE_TABLE_PRIVILEGES["contextual_worker"]

    assert set(APPLICATION_TABLES) == set(Base.metadata.tables)
    # The API is read-only. Its one write is the kill switch, which runs in its container so it
    # works while the worker is down; the other operator commands run under the worker role.
    assert api["INSERT"] == API_INSERT_TABLES == ("paper_execution_control_events",)
    assert api["UPDATE"] == API_UPDATE_TABLES == ()
    assert api["DELETE"] == API_DELETE_TABLES == ()
    makefile = (ROOT / "Makefile").read_text()
    for action in ("portfolio-sync", "cancel"):
        assert f"exec -T dagster-code $(PAPER_CONTROL) {action}" in makefile
        assert f"exec -T api $(PAPER_CONTROL) {action}" not in makefile
    assert worker["SELECT"] == RUNTIME_READ_TABLES
    for privilege in ("INSERT", "UPDATE", "DELETE"):
        assert worker[privilege] == APPLICATION_TABLES
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES" not in source
    assert services["postgres-access-finalize"]["depends_on"] == {  # type: ignore[index]
        "migrate": {"condition": "service_completed_successfully"}
    }
    for service in ("api", "dagster-code"):
        assert "postgres-access-finalize" in services[service]["depends_on"]  # type: ignore[index]


def test_server_deploy_builds_every_service_it_runs_and_checks_the_schema() -> None:
    services = _compose()["services"]  # type: ignore[index]
    makefile = (ROOT / "Makefile").read_text()
    recipe = makefile.split("\nserver-deploy:\n", 1)[1].split("\n\n", 1)[0]
    named: dict[str, set[str]] = {}
    for command in recipe.split("$(SERVER_COMPOSE) ")[1:]:
        words = command.split("&&", 1)[0].split()
        named.setdefault(words[0], set()).update(word for word in words[1:] if word in services)

    # Each service with a `build:` keeps its own image, so one the deploy starts (directly or
    # as a dependency) but does not build runs the code of an earlier deploy.
    started = named["up"] | named["run"]
    pending = list(started)
    while pending:
        for dependency in services[pending.pop()].get("depends_on", {}):  # type: ignore[index]
            if dependency not in started:
                started.add(dependency)
                pending.append(dependency)
    assert {"migrate", "postgres-access", "postgres-access-finalize"} <= started
    assert {name for name in started if "build" in services[name]} <= named["build"]  # type: ignore[index]

    migrated = recipe.index("run --rm postgres-access-finalize")
    checked = recipe.index("assert_database_schema_current")
    assert migrated < checked < recipe.index("up -d api web")
    assert recipe.index("build ") < recipe.index("api python -c")
    assert "exit 1" in recipe[checked:]


@pytest.mark.parametrize(
    ("weekday_time", "refused"),
    [
        ("10829", False),
        ("10830", True),
        ("11115", True),  # entries and stops
        ("31250", True),  # the CEF basket's last run
        ("41400", False),
        ("21545", True),  # the month-end close
        ("51605", False),
        ("61000", False),
    ],
)
def test_server_deploy_is_refused_while_the_trading_runs_fire(
    weekday_time: str, refused: bool
) -> None:
    recipe = (ROOT / "Makefile").read_text().split("\nserver-deploy:\n", 1)[1]
    (line,) = (line for line in recipe.splitlines() if "now=$$(" in line)
    script = line.strip().lstrip("@").replace("$$", "$")
    script = script.replace("$(TZ=America/New_York date +%u%H%M)", weekday_time)

    result = subprocess.run(["sh", "-c", script], capture_output=True, check=False)

    assert result.returncode == (2 if refused else 0)


def test_minio_bootstrap_rejects_development_secrets_outside_development() -> None:
    environment = os.environ | {
        "APP_ENV": "production",
        "MINIO_ROOT_USER": "minio",
        "MINIO_ROOT_PASSWORD": "miniosecret",
        "OBJECT_STORE_BUCKET": "research-raw",
        "MINIO_API_ACCESS_KEY": "contextual-api",
        "OBJECT_STORE_API_SECRET_KEY": "contextual-dev-api",
        "MINIO_MAINTENANCE_ACCESS_KEY": "contextual-maintenance",
        "OBJECT_STORE_MAINTENANCE_SECRET_KEY": "contextual-dev-maintenance",
    }
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "bootstrap_minio_access.sh")],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    assert result.returncode != 0
    assert "development-only credential outside development" in result.stderr
    assert "contextual-dev-api" not in result.stderr
