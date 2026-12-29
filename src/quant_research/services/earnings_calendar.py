from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from quant_research.adapters.alpha_vantage import parse_earnings_calendar, ticker_key
from quant_research.clock import aware_datetime
from quant_research.db.models import EarningsCalendarSnapshot
from quant_research.services.market_calendar import NEW_YORK, nth_us_equity_session_after

# Without a capture this recent, every autonomous entry is blocked.
CALENDAR_MAX_AGE = timedelta(days=4)
# Reports further out cannot block anything before the capture is replaced; a 10-session
# block read on the capture's last day still ends well inside this window.
RETAINED_REPORT_DAYS = 30
CAPTURE_RETENTION = timedelta(days=90)


def record_earnings_calendar(
    session: Session, raw: bytes, *, captured_at: datetime
) -> EarningsCalendarSnapshot:
    """Keep each ticker's next report date and prune captures nothing reads any more."""

    rows = parse_earnings_calendar(raw)
    today = aware_datetime(captured_at).astimezone(NEW_YORK).date()
    horizon = today + timedelta(days=RETAINED_REPORT_DAYS)
    next_dates: dict[str, date] = {}
    for row in rows:
        if today <= row.report_date <= horizon:
            next_dates[row.ticker] = min(
                next_dates.get(row.ticker, row.report_date), row.report_date
            )
    snapshot = EarningsCalendarSnapshot(
        created_at=captured_at,
        provider_row_count=len(rows),
        next_report_dates={ticker: day.isoformat() for ticker, day in next_dates.items()},
    )
    session.add(snapshot)
    session.execute(
        delete(EarningsCalendarSnapshot).where(
            EarningsCalendarSnapshot.created_at < captured_at - CAPTURE_RETENTION
        )
    )
    session.commit()
    return snapshot


def current_earnings_calendar(session: Session, now: datetime) -> EarningsCalendarSnapshot | None:
    return session.scalar(
        select(EarningsCalendarSnapshot)
        .where(
            EarningsCalendarSnapshot.created_at <= now,
            EarningsCalendarSnapshot.created_at > now - CALENDAR_MAX_AGE,
        )
        .order_by(EarningsCalendarSnapshot.created_at.desc())
        .limit(1)
    )


def earnings_entry_blocker(
    calendar: EarningsCalendarSnapshot | None,
    ticker: str,
    *,
    now: datetime,
    sessions: int,
) -> str | None:
    """Block a new entry from report day back through ``sessions`` sessions before it."""

    if sessions == 0:
        return None
    if calendar is None:
        return "earnings_calendar_unavailable"
    report_day = next_report_date(calendar, ticker)
    if report_day is None:
        return None
    today = aware_datetime(now).astimezone(NEW_YORK).date()
    if report_within_sessions(today, report_day, sessions):
        return f"earnings_report_within_{sessions}_sessions:{report_day.isoformat()}"
    return None


def next_report_date(calendar: EarningsCalendarSnapshot | None, ticker: str) -> date | None:
    report = calendar.next_report_dates.get(ticker_key(ticker)) if calendar else None
    return date.fromisoformat(report) if report else None


def report_within_sessions(today: date, report_date: date, sessions: int) -> bool:
    """Whether a report falls on ``today`` or within the next ``sessions`` sessions."""

    return today <= report_date <= nth_us_equity_session_after(today, sessions)
