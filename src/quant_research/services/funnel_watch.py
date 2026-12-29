"""Notice when a pipeline stage that normally produces output has stopped producing it.

Most stalls are silent: a reader that cannot place a row holds the issuer with a reason, every
run succeeds, and nothing upstream fails. Each stage is therefore compared with its own recent
history, one research cycle at a time, so a stage that is usually busy and goes quiet is flagged
while a stage that rarely produces anything (approvals today) is not.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from statistics import median
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    Candidate,
    MarketEvent,
    ResearchApproval,
    ValuationRun,
    WorkflowRun,
)
from quant_research.domain.enums import OpportunityOrigin
from quant_research.services.market_calendar import (
    latest_completed_us_equity_session,
    previous_us_equity_session,
    us_equity_session_close,
)

# A cycle runs from one session's close to the next session's close, so a weekend or holiday
# folds into the cycle that spans it. The baseline is the median of the cycles before the latest.
BASELINE_CYCLES = 10
# A stage whose baseline median is below this produces too little to call a quiet cycle a stall.
MINIMUM_BASELINE = 3.0
FUNDAMENTAL_BACKLOG_REASON = "blocked_fundamental_backlog"
BACKLOG_COMPARISON_AGE = timedelta(hours=24)


@dataclass(frozen=True)
class StageActivity:
    stage: str
    latest: int
    baseline: float
    # Output since the latest close, in the cycle still running.
    current: int = 0

    @property
    def stalled(self) -> bool:
        return self.latest == 0 and self.baseline >= MINIMUM_BASELINE


def _cycle_bounds(now: datetime) -> list[datetime]:
    """Closes bounding the last BASELINE_CYCLES + 1 complete cycles, oldest first."""

    latest = latest_completed_us_equity_session(now)
    sessions: list[date] = [latest]
    for _ in range(BASELINE_CYCLES + 1):
        sessions.append(previous_us_equity_session(sessions[-1]))
    closes = [us_equity_session_close(day) for day in reversed(sessions)]
    return [close for close in closes if close is not None]


def _cycle_counts(created: Sequence[datetime], bounds: Sequence[datetime]) -> list[int]:
    ordered = sorted(aware_datetime(value) for value in created)
    return [
        bisect_left(ordered, end) - bisect_left(ordered, start)
        for start, end in zip(bounds, bounds[1:], strict=False)
    ]


def stage_activity(session: Session, now: datetime | None = None) -> list[StageActivity]:
    """Per stage: output in the latest complete cycle and the median of the cycles before it."""

    now = aware_datetime(now or datetime.now(UTC))
    bounds = _cycle_bounds(now)
    start = bounds[0]
    queries: dict[str, Any] = {
        # Extraction keeps writing market events after the event detectors' retirement.
        "market_events": select(MarketEvent.created_at),
        "universe_scan_candidates": select(Candidate.created_at).where(
            Candidate.origin_type == OpportunityOrigin.UNIVERSE_SCAN
        ),
        "valuations": select(ValuationRun.created_at),
        "research_approvals": select(ResearchApproval.created_at),
    }
    activity = []
    for stage, query in queries.items():
        column = query.selected_columns[0]
        created = session.scalars(query.where(column >= start, column <= now)).all()
        *counts, current = _cycle_counts(created, [*bounds, now + timedelta(microseconds=1)])
        activity.append(
            StageActivity(stage, counts[-1], float(median(counts[:-1])), current=current)
        )
    return activity


def funnel_report(session: Session, now: datetime | None = None) -> dict[str, Any]:
    """Stage activity for the operator CLI and the deploy record."""

    now = aware_datetime(now or datetime.now(UTC))
    return {
        "generated_at": now.isoformat(),
        "latest_close": _cycle_bounds(now)[-1].isoformat(),
        "stages": {
            item.stage: {
                "since_latest_close": item.current,
                "latest_cycle": item.latest,
                "median_previous_cycles": item.baseline,
                "stalled": item.stalled,
            }
            for item in stage_activity(session, now)
        },
        "fundamental_backlog_not_shrinking": fundamental_backlog_not_shrinking(session, now),
    }


def fundamental_backlog_not_shrinking(session: Session, now: datetime | None = None) -> bool:
    """True when the refresh backlog is no smaller than a day ago and never cleared since.

    A normalizer bump re-queues every issuer and the backlog then drains over a day or two; a
    backlog that stays as large for a full day means the refresh is not keeping up.
    """

    now = aware_datetime(now or datetime.now(UTC))
    # Each run lists every queued issuer; count them in the database instead of loading them.
    remaining = WorkflowRun.metrics["remaining_security_ids"]
    if session.get_bind().dialect.name == "sqlite":
        remaining_type = func.json_type(WorkflowRun.metrics, "$.remaining_security_ids")
        remaining_length = func.json_array_length(WorkflowRun.metrics, "$.remaining_security_ids")
    else:
        remaining_type = func.json_typeof(remaining)
        remaining_length = func.json_array_length(remaining)
    runs = session.execute(
        select(
            WorkflowRun.started_at,
            WorkflowRun.metrics["status"].as_string(),
            case((remaining_type == "array", remaining_length), else_=None),
        )
        .where(
            WorkflowRun.workflow_name == "daily_fundamental_refresh",
            WorkflowRun.started_at >= now - 2 * BACKLOG_COMPARISON_AGE,
        )
        .order_by(WorkflowRun.started_at)
    ).all()
    if not runs:
        return False
    queued: list[tuple[datetime, int]] = []
    for started_at, status, remaining_count in runs:
        if status != FUNDAMENTAL_BACKLOG_REASON or not remaining_count:
            # A pass that cleared the queue (or did something else) restarts the comparison; an
            # empty queue blocked only by failing retries cannot be falling behind.
            queued = []
            continue
        queued.append((aware_datetime(started_at), int(remaining_count)))
    if not queued:
        return False
    first_at, _ = queued[0]
    if now - first_at < BACKLOG_COMPARISON_AGE:
        return False
    cutoff = now - BACKLOG_COMPARISON_AGE
    day_old = [count for started_at, count in queued if started_at <= cutoff][-1]
    return queued[-1][1] >= day_old


def funnel_attention(session: Session, now: datetime | None = None) -> list[str]:
    """Health attention codes for stalled stages and a refresh that is not catching up."""

    attention = [
        f"funnel_stalled:{activity.stage}"
        for activity in stage_activity(session, now)
        if activity.stalled
    ]
    if fundamental_backlog_not_shrinking(session, now):
        attention.append("fundamental_backlog_not_shrinking")
    return attention
