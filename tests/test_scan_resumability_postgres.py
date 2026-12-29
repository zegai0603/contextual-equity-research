"""Optional real transaction/lease checks, restricted to an explicit disposable database."""

import os
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from quant_research.db.models import WorkflowRun
from quant_research.db.session import Base
from quant_research.services.operations import workflow_singleton
from tests.test_scan_resumability import AT
from tests.test_scan_resumability import scan_case as scan_case
from tests.test_scan_resumability import (
    test_timeout_keeps_completed_batches_and_resume_finishes_without_duplicates as check_resume,
)


@pytest.fixture
def session():
    url = os.environ.get("CONTEXTUAL_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("requires explicit disposable CONTEXTUAL_TEST_POSTGRES_URL")
    parsed = make_url(url)
    assert parsed.host in {"127.0.0.1", "localhost"}
    assert parsed.port not in {None, 5432} and parsed.database.endswith("_test")
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    try:
        with Session(engine, expire_on_commit=False, autoflush=False) as db:
            yield db
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_real_postgres_commits_resume_and_lease_survives_batches(session, scan_case):
    check_resume(session, scan_case, TimeoutError)
    with workflow_singleton(session.get_bind().engine, "daily_universe_scans") as acquired:
        assert acquired


@pytest.mark.parametrize("change", [False, True, None, 0, "false"])
def test_postgres_source_baseline_preserves_unknown_and_historical_changes(session, change):
    from quant_research.services.research_recovery import fundamental_input_baseline

    first, middle, last = [AT - timedelta(minutes=minutes) for minutes in (30, 10, 5)]
    for at, value in ((first, True), (middle, change), (last, False)):
        metrics = {"research_session": AT.date().isoformat()}
        if value is not None:
            metrics["inputs_changed"] = value
        session.add(
            WorkflowRun(
                workflow_name="daily_fundamental_refresh",
                status="succeeded",
                started_at=at - timedelta(seconds=1),
                finished_at=at,
                metrics=metrics,
            )
        )
    session.commit()
    assert fundamental_input_baseline(session, AT.date().isoformat(), finished_through=AT) == (
        first if change is False else middle
    )
    assert (
        fundamental_input_baseline(
            session, AT.date().isoformat(), finished_through=AT - timedelta(minutes=15)
        )
        == first
    )
