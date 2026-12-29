from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from quant_research.api import health
from quant_research.api.main import app
from quant_research.db.models import Candidate, WorkflowRun
from quant_research.db.session import get_session
from quant_research.domain.enums import OpportunityOrigin
from quant_research.services import funnel_watch
from quant_research.services.market_calendar import (
    previous_us_equity_session,
    us_equity_session_close,
)

# Wednesday 2026-10-21 16:30 New York: the 10-21 close ended the latest complete cycle.
NOW = datetime(2026, 10, 21, 20, 30, tzinfo=UTC)
CYCLE_CLOSES = []
_day = previous_us_equity_session(NOW.date() + timedelta(days=1))
for _ in range(funnel_watch.BASELINE_CYCLES + 2):
    CYCLE_CLOSES.append(us_equity_session_close(_day))
    _day = previous_us_equity_session(_day)
CYCLE_CLOSES.reverse()


def _candidate(origin: OpportunityOrigin, created_at: datetime) -> Candidate:
    return Candidate(
        origin_type=origin,
        feature_snapshot_id=uuid4(),
        gross_score=1.0,
        penalty_score=0.0,
        final_score=1.0,
        bucket="b",
        score_components={},
        why_surfaced="w",
        first_rejection="",
        created_at=created_at,
    )


def _seed_cycles(session: Session, origin: OpportunityOrigin, per_cycle: list[int]) -> None:
    """per_cycle[i] candidates in the i-th complete cycle, oldest first, latest last."""

    bounds = CYCLE_CLOSES[-(len(per_cycle) + 1) :]
    for (start, _), count in zip(zip(bounds, bounds[1:], strict=False), per_cycle, strict=True):
        session.add_all(
            _candidate(origin, start + timedelta(hours=1, minutes=index)) for index in range(count)
        )
    session.commit()


def _activity(session: Session) -> dict[str, funnel_watch.StageActivity]:
    return {item.stage: item for item in funnel_watch.stage_activity(session, NOW)}


def test_a_busy_stage_that_goes_quiet_is_stalled(session: Session) -> None:
    _seed_cycles(
        session, OpportunityOrigin.UNIVERSE_SCAN, [20, 30, 25, 40, 22, 19, 31, 28, 24, 26, 0]
    )

    activity = _activity(session)["universe_scan_candidates"]

    assert (activity.latest, activity.baseline) == (0, 25.5)
    assert activity.stalled
    assert "funnel_stalled:universe_scan_candidates" in funnel_watch.funnel_attention(session, NOW)


def test_a_stage_that_rarely_produces_is_never_stalled(session: Session) -> None:
    # Approvals and most quiet stages: a zero cycle is ordinary when the median is below 3.
    _seed_cycles(session, OpportunityOrigin.UNIVERSE_SCAN, [0, 1, 0, 0, 2, 0, 0, 1, 0, 0, 0])

    activity = _activity(session)["universe_scan_candidates"]

    assert activity.latest == 0
    assert not activity.stalled
    assert funnel_watch.funnel_attention(session, NOW) == []


def test_output_after_the_latest_close_waits_for_the_next_cycle(session: Session) -> None:
    _seed_cycles(session, OpportunityOrigin.UNIVERSE_SCAN, [5] * 10 + [0])
    # Tonight's scan writes after the 10-21 close; it belongs to the cycle still running.
    session.add(
        _candidate(OpportunityOrigin.UNIVERSE_SCAN, CYCLE_CLOSES[-1] + timedelta(minutes=5))
    )
    session.commit()

    activity = _activity(session)["universe_scan_candidates"]

    assert (activity.latest, activity.baseline, activity.stalled) == (0, 5.0, True)
    assert activity.current == 1
    report = funnel_watch.funnel_report(session, NOW)
    assert report["latest_close"] == CYCLE_CLOSES[-1].isoformat()
    assert report["stages"]["universe_scan_candidates"] == {
        "since_latest_close": 1,
        "latest_cycle": 0,
        "median_previous_cycles": 5.0,
        "stalled": True,
    }


def test_a_cycle_with_output_is_not_stalled(session: Session) -> None:
    _seed_cycles(session, OpportunityOrigin.UNIVERSE_SCAN, [5] * 10 + [1])

    assert not _activity(session)["universe_scan_candidates"].stalled


def _backlog_run(started_at: datetime, queued: int, status: str = "blocked_fundamental_backlog"):
    return WorkflowRun(
        workflow_name="daily_fundamental_refresh",
        status="blocked" if status == "blocked_fundamental_backlog" else "succeeded",
        started_at=started_at,
        finished_at=started_at + timedelta(minutes=15),
        metrics={
            "status": status,
            "remaining_security_ids": [str(index) for index in range(queued)],
            "retry_security_ids": [],
        },
    )


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        # Draining after a normalizer bump: smaller than a day ago.
        ([(30, 1490), (20, 1200), (1, 860)], False),
        # Stuck: as large as a day ago.
        ([(30, 1262), (20, 1270), (1, 1262)], True),
        # Growing.
        ([(26, 900), (1, 1300)], True),
        # The streak is under a day old, so there is nothing to compare yet.
        ([(20, 1300), (1, 1300)], False),
        # A pass cleared the backlog in between, which restarts the comparison.
        ([(30, 1300), (10, 0, "completed"), (1, 1300)], False),
        # Nothing queued, only failing retries keep the pass blocked: nothing to fall behind on.
        ([(30, 0), (20, 0), (1, 0)], False),
    ],
)
def test_fundamental_backlog_must_shrink_within_a_day(
    session: Session, history: list[tuple], expected: bool
) -> None:
    session.add_all(
        _backlog_run(NOW - timedelta(hours=hours_ago), *rest) for hours_ago, *rest in history
    )
    session.commit()

    assert funnel_watch.fundamental_backlog_not_shrinking(session, NOW) is expected


def test_health_reports_stalls(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "read_scheduler_heartbeat", lambda _: (True, datetime.now(UTC)))
    monkeypatch.setattr(
        health,
        "funnel_attention",
        lambda _session, _now: ["funnel_stalled:valuations", "fundamental_backlog_not_shrinking"],
    )
    app.dependency_overrides[get_session] = lambda: session
    try:
        with TestClient(app) as client:
            body = client.get("/health").json()
    finally:
        app.dependency_overrides.clear()

    assert body["status"] == "degraded"
    assert body["attention"] == [
        "funnel_stalled:valuations",
        "fundamental_backlog_not_shrinking",
    ]


def test_a_run_without_a_queued_list_restarts_the_backlog_comparison(session: Session) -> None:
    unlisted = _backlog_run(NOW - timedelta(hours=10), 0)
    unlisted.metrics = {"status": "blocked_fundamental_backlog"}
    session.add_all([_backlog_run(NOW - timedelta(hours=30), 1300), unlisted])
    session.add(_backlog_run(NOW - timedelta(hours=1), 1300))
    session.commit()

    assert funnel_watch.fundamental_backlog_not_shrinking(session, NOW) is False
