from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True)
class SimulationClock:
    as_of: datetime

    def now(self) -> datetime:
        if self.as_of.tzinfo is None:
            raise ValueError("simulation time must be timezone-aware")
        return self.as_of.astimezone(UTC)


_CLOCK: ContextVar[Clock | None] = ContextVar("quant_research_clock", default=None)


def utc_now() -> datetime:
    """Return the context-scoped time used by replayable production services."""

    clock = _CLOCK.get()
    return clock.now() if clock is not None else SystemClock().now()


@contextmanager
def use_clock(clock: Clock) -> Iterator[None]:
    token = _CLOCK.set(clock)
    try:
        yield
    finally:
        _CLOCK.reset(token)


def aware_datetime(value: datetime) -> datetime:
    """Read a naive timestamp as UTC and keep an aware one in its own zone."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def utc_datetime(value: datetime) -> datetime:
    """Read a naive timestamp as UTC and convert an aware one to UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
