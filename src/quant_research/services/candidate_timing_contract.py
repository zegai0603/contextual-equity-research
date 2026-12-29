from __future__ import annotations

from datetime import datetime, timedelta

from quant_research.clock import aware_datetime


def holding_deadline(entered_at: datetime, maximum_holding_days: int) -> datetime:
    """Return the exact calendar-day deadline enforced by autonomous paper exits."""

    return aware_datetime(entered_at) + timedelta(days=max(maximum_holding_days, 0))


def holding_period_reached(
    *, now: datetime, entered_at: datetime, maximum_holding_days: int
) -> bool:
    return aware_datetime(now) >= holding_deadline(entered_at, maximum_holding_days)
