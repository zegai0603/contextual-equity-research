from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import UTC, date, datetime, time
from typing import Protocol, cast
from uuid import UUID

from sqlalchemy import Date, Time, and_, case, func, literal, literal_column, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from quant_research.clock import aware_datetime
from quant_research.db.models import PriceBar
from quant_research.services.market_calendar import (
    AFTER_CLOSE_REFRESH_TIME,
    daily_observation_available_at,
    is_us_equity_session,
    latest_completed_us_equity_session,
)


def available_price_bar_predicate(
    session: Session, known_by: datetime | ColumnElement[datetime]
) -> ColumnElement[bool]:
    """Apply the shared capture clock before a SQL rank/limit, including legacy rows."""
    if session.get_bind().dialect.name == "sqlite":
        connection = session.connection().connection.driver_connection
        assert isinstance(connection, sqlite3.Connection)

        def available(timestamp: str, delay: int) -> str | None:
            try:
                return (
                    daily_observation_available_at(
                        datetime.fromisoformat(timestamp), delay_seconds=delay
                    )
                    .replace(tzinfo=None)
                    .isoformat(sep=" ", timespec="microseconds")
                )
            except (TypeError, ValueError):
                return None

        connection.create_function("daily_price_available_at", 2, available, deterministic=True)
        source_clock = func.daily_price_available_at(PriceBar.timestamp, PriceBar.delay_seconds)
    elif session.get_bind().dialect.name == "postgresql":
        utc = func.timezone("UTC", PriceBar.timestamp)
        local = func.timezone("America/New_York", PriceBar.timestamp)
        day = sql_cast(utc, Date)
        delayed = PriceBar.delay_seconds * literal_column("INTERVAL '1 second'")
        labeled = or_(sql_cast(utc, Time) == time.min, sql_cast(local, Time) == time.min)
        source_clock = func.greatest(
            func.timezone("America/New_York", day + literal(AFTER_CLOSE_REFRESH_TIME, Time)),
            func.timezone("America/New_York", day + literal(time(16), Time) + delayed),
            case((labeled, PriceBar.timestamp), else_=PriceBar.timestamp + delayed),
        )
    else:
        raise RuntimeError("unsupported daily-price database dialect")
    return and_(
        PriceBar.delay_seconds >= 0,
        PriceBar.created_at >= source_clock,
        PriceBar.created_at <= known_by,
    )


class DailyBarLike(Protocol):
    security_id: object
    timestamp: datetime
    feed: str
    delay_seconds: int


def preferred_daily_bar[BarT](existing: BarT | None, candidate: BarT) -> BarT:
    """Choose one deterministic point-in-time observation for a security session."""

    if existing is None:
        return candidate
    existing_bar = cast(DailyBarLike, existing)
    candidate_bar = cast(DailyBarLike, candidate)
    existing_key = (
        aware_datetime(existing_bar.timestamp),
        -existing_bar.delay_seconds,
        existing_bar.feed,
    )
    candidate_key = (
        aware_datetime(candidate_bar.timestamp),
        -candidate_bar.delay_seconds,
        candidate_bar.feed,
    )
    return candidate if candidate_key > existing_key else existing


def canonical_daily_bars[BarT](
    bars: Iterable[BarT], *, completed_through: date
) -> dict[tuple[str, date], BarT]:
    """Collapse observations to one daily bar while excluding incomplete/future sessions."""

    selected: dict[tuple[str, date], BarT] = {}
    for bar in bars:
        daily_bar = cast(DailyBarLike, bar)
        bar_date = aware_datetime(daily_bar.timestamp).date()
        if bar_date > completed_through or not is_us_equity_session(bar_date):
            continue
        key = (str(daily_bar.security_id), bar_date)
        selected[key] = preferred_daily_bar(selected.get(key), bar)
    return selected


def completed_price_bars(
    session: Session,
    security_id: object,
    *,
    as_of: datetime,
    sessions: int,
) -> list[PriceBar]:
    """Return the last canonical completed daily bars available at ``as_of``."""

    if not isinstance(security_id, UUID):
        security_id = UUID(str(security_id))
    return completed_price_bars_by_security(
        session,
        [security_id],
        as_of=as_of,
        sessions=sessions,
    ).get(security_id, [])


def completed_price_bars_by_security(
    session: Session,
    security_ids: Iterable[UUID],
    *,
    as_of: datetime,
    sessions: int,
) -> dict[UUID, list[PriceBar]]:
    """Bulk-load canonical completed bars for a queue without per-intent queries."""

    ids = set(security_ids)
    if not ids:
        return {}
    completed_through = latest_completed_us_equity_session(as_of)
    cutoff = datetime.combine(completed_through, time.max, tzinfo=UTC)
    observations = session.scalars(
        select(PriceBar)
        .where(
            PriceBar.security_id.in_(ids),
            PriceBar.timestamp <= cutoff,
            available_price_bar_predicate(session, as_of),
        )
        .order_by(
            PriceBar.security_id,
            PriceBar.timestamp,
            PriceBar.delay_seconds.desc(),
            PriceBar.feed,
        )
    )
    selected = canonical_daily_bars(
        (
            bar
            for bar in observations
            if daily_observation_available_at(bar.timestamp, delay_seconds=bar.delay_seconds)
            <= aware_datetime(bar.created_at)
        ),
        completed_through=completed_through,
    )
    grouped: dict[UUID, list[tuple[date, PriceBar]]] = {security_id: [] for security_id in ids}
    for (_, bar_date), bar in selected.items():
        grouped[bar.security_id].append((bar_date, bar))
    return {
        security_id: [bar for _, bar in sorted(bars, key=lambda item: item[0])[-sessions:]]
        for security_id, bars in grouped.items()
    }
