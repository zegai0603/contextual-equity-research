from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select

from quant_research.db.models import Security, WorkflowRun
from quant_research.orchestration.market_refresh_assets import eligibility_security_map
from quant_research.services.operations import reconcile_stale_workflow_runs, run_id_from_context


class _AssetContext:
    class Run:
        run_id = "current-dagster-run"

    run = Run()


def test_workflow_identity_uses_the_current_asset_context_contract() -> None:
    assert run_id_from_context(_AssetContext()) == "current-dagster-run"


def test_stale_workflow_reconciliation_closes_only_expired_running_rows(session) -> None:
    now = datetime.now(UTC)
    stale = WorkflowRun(
        workflow_name="stale_job",
        status="running",
        started_at=now - timedelta(hours=7),
        metrics={"original": True},
    )
    current = WorkflowRun(
        workflow_name="current_job",
        status="running",
        started_at=now - timedelta(minutes=30),
    )
    session.add_all([stale, current])
    session.flush()

    result = reconcile_stale_workflow_runs(session, now=now)

    assert result == {
        "stale_workflow_runs_reconciled": 1,
        "stale_workflow_runs_would_reconcile": 0,
    }
    session.flush()
    session.expire_all()
    rows = {row.workflow_name: row for row in session.scalars(select(WorkflowRun))}
    assert rows["stale_job"].status == "failed"
    assert rows["stale_job"].error_type == "StaleWorkflowRun"
    assert rows["stale_job"].metrics["original"] is True
    assert rows["current_job"].status == "running"


def test_eligibility_scope_excludes_warrants_units_and_otc() -> None:
    securities = [
        Security(
            ticker="COMMON",
            name="Common",
            exchange="NASDAQ",
            security_type="common_stock",
            active_from=date(2020, 1, 1),
        ),
        Security(
            ticker="ADR",
            name="ADR",
            exchange="NYSE",
            security_type="adr",
            active_from=date(2020, 1, 1),
        ),
        Security(
            ticker="WARRANT",
            name="Warrant",
            exchange="NASDAQ",
            security_type="warrant",
            active_from=date(2020, 1, 1),
        ),
        Security(
            ticker="UNIT",
            name="Unit",
            exchange="NASDAQ",
            security_type="unit",
            active_from=date(2020, 1, 1),
        ),
        Security(
            ticker="PINK",
            name="OTC Common",
            exchange="PINK",
            security_type="common_stock",
            active_from=date(2020, 1, 1),
        ),
    ]

    assert set(eligibility_security_map(securities)) == {"COMMON", "ADR"}
