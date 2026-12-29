"""Fills for resting limit orders in thin stocks, judged from one daily bar, on the cautious side.

An order fills at the open when the open is already through its limit, and at the limit when the
day traded through it by ``through``; a touch of the limit fills nothing. A fill takes at most
``participation`` of the day's volume, in whole shares. A daily bar cannot show the order's place
in the queue, whether the high or the low came first, or a halt, so two orders in one name on one
day and intraday stops are beyond this model.
"""

from __future__ import annotations

from math import floor

COST_PER_SIDE = 0.001  # the 10 bps a side AGENTS.md requires


def _fill(price: float, volume: float, shares: int, participation: float) -> tuple[int, float]:
    filled = min(shares, floor(participation * volume))
    return (filled, price) if filled > 0 else (0, 0.0)


def buy_limit_fill(
    limit: float,
    *,
    open: float,
    low: float,
    volume: float,
    shares: int,
    participation: float = 0.05,
    through: float = 0.001,
) -> tuple[int, float]:
    """(whole shares filled, fill price) for a buy resting at ``limit``; (0, 0.0) when unfilled."""
    if open <= limit:
        return _fill(open, volume, shares, participation)
    if low <= limit * (1 - through):
        return _fill(limit, volume, shares, participation)
    return 0, 0.0


def sell_limit_fill(
    limit: float,
    *,
    open: float,
    high: float,
    volume: float,
    shares: int,
    participation: float = 0.05,
    through: float = 0.001,
) -> tuple[int, float]:
    """(whole shares filled, fill price) for a sell resting at ``limit``; (0, 0.0) when unfilled."""
    if open >= limit:
        return _fill(open, volume, shares, participation)
    if high >= limit * (1 + through):
        return _fill(limit, volume, shares, participation)
    return 0, 0.0
