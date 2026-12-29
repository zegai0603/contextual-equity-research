from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from quant_research.clock import SimulationClock, use_clock
from quant_research.services.market_calendar import (
    is_us_equity_session,
    latest_completed_us_equity_session,
    market_data_is_current,
)


def test_premarket_requires_the_previous_completed_session() -> None:
    now = datetime(2026, 8, 11, 10, 30, tzinfo=UTC)  # Tuesday 06:30 New York

    assert latest_completed_us_equity_session(now) == date(2026, 8, 10)
    assert market_data_is_current(datetime(2026, 8, 10, 4, tzinfo=UTC), now)
    assert not market_data_is_current(datetime(2026, 8, 7, 4, tzinfo=UTC), now)


def test_weekend_and_market_holiday_use_the_prior_session() -> None:
    saturday = datetime(2026, 8, 15, 14, tzinfo=UTC)
    independence_day_observed = datetime(2026, 7, 3, 22, tzinfo=UTC)

    assert latest_completed_us_equity_session(saturday) == date(2026, 8, 14)
    assert latest_completed_us_equity_session(independence_day_observed) == date(2026, 7, 2)


def test_completed_session_bar_is_current_the_following_singapore_afternoon() -> None:
    now = datetime(2026, 8, 19, 8, 30, tzinfo=UTC)

    assert latest_completed_us_equity_session(now) == date(2026, 8, 18)
    assert market_data_is_current(datetime(2026, 8, 18, 4, tzinfo=UTC), now)
    assert not market_data_is_current(datetime(2026, 8, 17, 4, tzinfo=UTC), now)


@pytest.mark.parametrize("offset", [timedelta(microseconds=1), timedelta(days=1)])
@pytest.mark.parametrize("naive", [False, True])
def test_market_observation_cannot_be_in_the_future(offset, naive) -> None:
    now = datetime(2026, 8, 19, 8, 30, tzinfo=UTC)
    as_of = now + offset
    if naive:
        as_of = as_of.replace(tzinfo=None)
        now = now.replace(tzinfo=None)

    assert not market_data_is_current(as_of, now)
    assert market_data_is_current(now, now)


def test_market_observation_uses_its_utc_trading_date() -> None:
    now = datetime(2026, 8, 19, 8, 30, tzinfo=UTC)
    latest_bar = datetime(2026, 8, 18, 4, tzinfo=UTC)

    assert market_data_is_current(latest_bar.astimezone(timezone(timedelta(hours=-7))), now)
    assert not market_data_is_current(None, now)


def test_market_observation_uses_the_replay_clock_when_now_is_omitted() -> None:
    now = datetime(2026, 8, 19, 8, 30, tzinfo=UTC)

    with use_clock(SimulationClock(now)):
        assert market_data_is_current(now)
        assert not market_data_is_current(now + timedelta(microseconds=1))


def test_year_end_friday_before_a_saturday_new_year_is_a_session() -> None:
    for day in (date(2010, 12, 31), date(2021, 12, 31), date(2027, 12, 31)):
        assert is_us_equity_session(day)
    # A Sunday New Year's Day still closes the Monday, and a Saturday Christmas the Friday.
    assert not is_us_equity_session(date(2023, 1, 2))
    assert not is_us_equity_session(date(2027, 12, 24))
