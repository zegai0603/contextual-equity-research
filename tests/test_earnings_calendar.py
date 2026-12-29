from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
import respx
from httpx import Response
from sqlalchemy import delete
from sqlalchemy.orm import Session

from quant_research.adapters.alpha_vantage import (
    AlphaVantageEarningsCalendarSource,
    AlphaVantageError,
    parse_earnings_calendar,
)
from quant_research.db.models import EarningsCalendarSnapshot
from quant_research.services.earnings_calendar import (
    current_earnings_calendar,
    earnings_entry_blocker,
    record_earnings_calendar,
)

CALENDAR = (
    b"symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay\r\n"
    b"TEST,Test Corp,2026-10-22,2026-09-30,1.10,USD,post-market\r\n"
    b"TEST,Test Corp,2027-01-21,2026-12-31,,USD,\r\n"
    b"TEST,Test Corp,2026-10-15,2026-06-30,,USD,\r\n"
    b"BRK-B,Berkshire,2026-11-02,2026-09-30,,USD,\r\n"
    b"NOPE,Unknown Corp,2026-10-20,2026-09-30,,USD,\r\n"
)
# Friday after the close in New York.
CAPTURED_AT = datetime(2026, 10, 16, 21, tzinfo=UTC)


@respx.mock
async def test_calendar_source_returns_csv_and_raises_on_provider_envelopes() -> None:
    route = respx.get("https://www.alphavantage.co/query")
    route.mock(return_value=Response(200, content=CALENDAR))
    source = AlphaVantageEarningsCalendarSource("key")
    try:
        assert await source.fetch("3month") == CALENDAR
        assert route.calls.last.request.url.params["function"] == "EARNINGS_CALENDAR"
        route.mock(return_value=Response(200, json={"Note": "requests per day limit reached"}))
        with pytest.raises(AlphaVantageError, match="rate limit"):
            await source.fetch("3month")
    finally:
        await source.client.close()


@pytest.mark.parametrize(
    "raw",
    [
        b"ticker,date\r\nTEST,2026-10-22\r\n",
        b"symbol,name,reportDate\r\n",
        CALENDAR + b"BAD,Bad Row,not-a-date\r\n",
    ],
)
def test_an_empty_or_garbled_calendar_is_rejected_not_read_as_quiet(raw: bytes) -> None:
    with pytest.raises(AlphaVantageError, match="invalid_payload"):
        parse_earnings_calendar(raw)


def test_capture_keeps_each_ticker_next_report_date_and_prunes_old_captures(
    session: Session,
) -> None:
    session.execute(delete(EarningsCalendarSnapshot))
    old = EarningsCalendarSnapshot(
        created_at=CAPTURED_AT - timedelta(days=120),
        provider_row_count=0,
        next_report_dates={},
    )
    session.add(old)
    session.commit()

    snapshot = record_earnings_calendar(session, CALENDAR, captured_at=CAPTURED_AT)

    assert snapshot.provider_row_count == 5
    # Passed (10-15) and distant (2027-01-21) reports are dropped; BRK-B is normalized.
    assert snapshot.next_report_dates == {
        "TEST": "2026-10-22",
        "BRK.B": "2026-11-02",
        "NOPE": "2026-10-20",
    }
    assert session.get(EarningsCalendarSnapshot, old.id) is None
    current = current_earnings_calendar(session, CAPTURED_AT + timedelta(days=3))
    assert current is not None and current.id == snapshot.id
    assert current_earnings_calendar(session, CAPTURED_AT + timedelta(days=5)) is None


@pytest.mark.parametrize(
    ("now", "report_date", "blocker"),
    [
        # Friday 10-16: Mon, Tue and Wed are the next three sessions.
        (datetime(2026, 10, 16, 15, tzinfo=UTC), date(2026, 10, 21), "2026-10-21"),
        (datetime(2026, 10, 16, 15, tzinfo=UTC), date(2026, 10, 22), None),
        # Report day itself still blocks; the day after does not.
        (datetime(2026, 10, 21, 15, tzinfo=UTC), date(2026, 10, 21), "2026-10-21"),
        (datetime(2026, 10, 22, 15, tzinfo=UTC), date(2026, 10, 21), None),
        # Thanksgiving is not a session, so Wednesday reaches the following Tuesday.
        (datetime(2026, 11, 25, 15, tzinfo=UTC), date(2026, 12, 1), "2026-12-01"),
        (datetime(2026, 11, 25, 15, tzinfo=UTC), date(2026, 12, 2), None),
    ],
)
def test_entry_blocker_covers_report_day_and_the_sessions_before_it(
    now: datetime, report_date: date, blocker: str | None
) -> None:
    calendar = EarningsCalendarSnapshot(next_report_dates={"BRK.B": report_date.isoformat()})

    result = earnings_entry_blocker(calendar, "BRK-B", now=now, sessions=3)

    assert result == (f"earnings_report_within_3_sessions:{blocker}" if blocker else None)


def test_entry_blocker_fails_closed_without_a_calendar_unless_disabled() -> None:
    now = datetime(2026, 10, 16, 15, tzinfo=UTC)
    quiet = EarningsCalendarSnapshot(next_report_dates={})

    assert earnings_entry_blocker(None, "TEST", now=now, sessions=3) == (
        "earnings_calendar_unavailable"
    )
    assert earnings_entry_blocker(quiet, "TEST", now=now, sessions=3) is None
    assert earnings_entry_blocker(None, "TEST", now=now, sessions=0) is None
