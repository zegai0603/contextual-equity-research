from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from dateutil.easter import easter

from quant_research.clock import utc_now

NEW_YORK = ZoneInfo("America/New_York")
AFTER_CLOSE_REFRESH_TIME = time(16, 20)
REGULAR_SESSION_OPEN_TIME = time(9, 30)
REGULAR_SESSION_CLOSE_TIME = time(16)


def _nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (occurrence - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    first_next_month = date(year + (month == 12), month % 12 + 1, 1)
    candidate = first_next_month - timedelta(days=1)
    return candidate - timedelta(days=(candidate.weekday() - weekday) % 7)


def _observed(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def us_equity_market_holidays(year: int) -> set[date]:
    """Regular full-day NYSE closures used by the deterministic freshness gate."""

    holidays = {
        _observed(date(year, 1, 1)),
        _nth_weekday(year, 1, 0, 3),
        _nth_weekday(year, 2, 0, 3),
        easter(year) - timedelta(days=2),
        _last_weekday(year, 5, 0),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),
        _nth_weekday(year, 11, 3, 4),
        _observed(date(year, 12, 25)),
    }
    if year >= 2022:
        holidays.add(_observed(date(year, 6, 19)))
    # No entry for a New Year's Day on a Saturday: NYSE Rule 7.2 keeps the Friday open when it
    # ends a yearly accounting period (2010-12-31 and 2021-12-31 traded; next 2027-12-31).
    return holidays


def is_us_equity_session(day: date) -> bool:
    return day.weekday() < 5 and day not in us_equity_market_holidays(day.year)


def nth_us_equity_session_after(day: date, sessions: int) -> date:
    """The session ``sessions`` trading days after ``day``; ``day`` itself when zero."""

    for _ in range(sessions):
        day += timedelta(days=1)
        while not is_us_equity_session(day):
            day += timedelta(days=1)
    return day


def previous_us_equity_session(day: date) -> date:
    """The last session strictly before ``day``."""

    day -= timedelta(days=1)
    while not is_us_equity_session(day):
        day -= timedelta(days=1)
    return day


def us_equity_session_open(day: date) -> datetime | None:
    """Return the regular-session open in UTC, including DST and holidays.

    Early-close sessions still open at 09:30 New York time.
    """

    if not is_us_equity_session(day):
        return None
    return datetime.combine(day, REGULAR_SESSION_OPEN_TIME, tzinfo=NEW_YORK).astimezone(UTC)


def us_equity_session_close(day: date) -> datetime | None:
    """Return the regular-session close in UTC; early closes are not modelled (later is safer)."""

    if not is_us_equity_session(day):
        return None
    return datetime.combine(day, REGULAR_SESSION_CLOSE_TIME, tzinfo=NEW_YORK).astimezone(UTC)


def latest_completed_us_equity_session(now: datetime | None = None) -> date:
    observed_at = now or utc_now()
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=UTC)
    local = observed_at.astimezone(NEW_YORK)
    candidate = local.date()
    if local.timetz().replace(tzinfo=None) < AFTER_CLOSE_REFRESH_TIME:
        candidate -= timedelta(days=1)
    while not is_us_equity_session(candidate):
        candidate -= timedelta(days=1)
    return candidate


def market_data_is_current(as_of: datetime | None, now: datetime | None = None) -> bool:
    if as_of is None:
        return False
    observed_at = now or utc_now()
    observed_at = (
        observed_at.replace(tzinfo=UTC)
        if observed_at.tzinfo is None
        else observed_at.astimezone(UTC)
    )
    as_of = as_of.replace(tzinfo=UTC) if as_of.tzinfo is None else as_of.astimezone(UTC)
    # Alpaca daily bars retain the trading date in their UTC date component.
    return as_of <= observed_at and as_of.date() >= latest_completed_us_equity_session(observed_at)


def daily_observation_available_at(observed_at: datetime, *, delay_seconds: int) -> datetime:
    """Keep daily session completion separate from its provider timestamp label."""
    if type(delay_seconds) is not int or delay_seconds < 0:
        raise ValueError("daily observation delay must be nonnegative")
    observed = (
        observed_at.replace(tzinfo=UTC)
        if observed_at.tzinfo is None
        else observed_at.astimezone(UTC)
    )
    day = observed.date()
    completion = datetime.combine(day, AFTER_CLOSE_REFRESH_TIME, tzinfo=NEW_YORK)
    delayed_close = datetime.combine(day, time(16), tzinfo=NEW_YORK) + timedelta(
        seconds=delay_seconds
    )
    local = observed.astimezone(NEW_YORK)
    labeled = observed.time() == time.min or local.timetz().replace(tzinfo=None) == time.min
    return max(
        completion.astimezone(UTC),
        delayed_close.astimezone(UTC),
        observed if labeled else observed + timedelta(seconds=delay_seconds),
    )
