from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.config import Settings
from quant_research.db.models import AccountEquitySession, PriceBar, Security
from quant_research.domain.execution_schemas import PerformanceResponse
from quant_research.services.account_equity import (
    _brokers,
    account_performance_view,
    capture_account_equity,
    with_live_benchmark,
)
from quant_research.services.market_calendar import NEW_YORK

# Thursday 2 Oct 2025 to Monday 6 Oct 2025: three sessions around a weekend.
THU, FRI, MON = date(2025, 10, 2), date(2025, 10, 3), date(2025, 10, 6)


def _stamp(day: date) -> int:
    # Alpaca labels a daily point at midnight New York.
    return int(datetime.combine(day, time(0), NEW_YORK).timestamp())


class _Broker:
    def __init__(self, history: dict[str, Any], account: dict[str, Any]) -> None:
        self.history = history
        self.account = account

    async def get_account(self) -> dict[str, Any]:
        return self.account

    async def get_portfolio_history(self, *, period: str, timeframe: str) -> dict[str, Any]:
        assert (period, timeframe) == ("1A", "1D")
        return self.history


def _rows(session: Session, account: str) -> list[AccountEquitySession]:
    return list(
        session.scalars(
            select(AccountEquitySession)
            .where(AccountEquitySession.account == account)
            .order_by(AccountEquitySession.session)
        )
    )


def test_capture_backfills_daily_equity_and_skips_days_before_funding(session: Session) -> None:
    broker = _Broker(
        {
            "timestamp": [_stamp(date(2025, 10, 1)), _stamp(THU), _stamp(FRI)],
            "equity": [0, 100000, 100250.5],
        },
        {"equity": "100300.00", "cash": "90000.00"},
    )
    # Saturday: no session is in progress, so the account read adds only cash.
    now = datetime.combine(date(2025, 10, 4), time(12), NEW_YORK)

    assert asyncio.run(capture_account_equity(session, "research", broker, now=now)) == 2

    rows = _rows(session, "research")
    assert [(row.session, row.equity, row.cash) for row in rows] == [
        (THU, Decimal("100000.00"), None),
        (FRI, Decimal("100250.50"), Decimal("90000.00")),
    ]


def test_capture_during_a_session_records_today_so_far_and_rewrites_on_rerun(
    session: Session,
) -> None:
    history = {"timestamp": [_stamp(THU), _stamp(FRI)], "equity": [100000, 100250]}
    broker = _Broker(history, {"equity": "100400", "cash": "50000"})
    open_monday = datetime.combine(MON, time(11), NEW_YORK)

    asyncio.run(capture_account_equity(session, "strategy", broker, now=open_monday))
    broker.account = {"equity": "100500", "cash": "40000"}
    later = open_monday + timedelta(hours=2)
    asyncio.run(capture_account_equity(session, "strategy", broker, now=later))

    rows = _rows(session, "strategy")
    assert [(row.session, row.equity, row.cash) for row in rows] == [
        (THU, Decimal("100000.00"), None),
        (FRI, Decimal("100250.00"), None),
        (MON, Decimal("100500.00"), Decimal("40000.00")),
    ]
    assert rows[-1].captured_at.replace(tzinfo=UTC) == later.astimezone(UTC)
    # The other account is untouched.
    assert _rows(session, "research") == []


def _spy(session: Session, closes: dict[date, str]) -> None:
    spy = Security(
        ticker="SPY", name="SPDR S&P 500", exchange="NYSEARCA", active_from=date(2020, 1, 1)
    )
    session.add(spy)
    session.flush()
    for day, close in closes.items():
        observed = datetime.combine(day, time(21), tzinfo=UTC)
        price = Decimal(close)
        session.add(
            PriceBar(
                security_id=spy.id,
                timestamp=observed,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=1_000,
                feed="sip",
                delay_seconds=0,
                created_at=observed + timedelta(hours=6),
            )
        )
    session.flush()


def test_performance_view_pairs_each_account_with_spy_from_the_first_session(
    session: Session,
) -> None:
    now = datetime.combine(MON, time(12), NEW_YORK)
    history = {"timestamp": [_stamp(THU), _stamp(FRI)], "equity": [100000, 100250]}
    asyncio.run(
        capture_account_equity(
            session, "research", _Broker(history, {"equity": "100400", "cash": "1"}), now=now
        )
    )
    _spy(session, {date(2025, 10, 1): "660", THU: "661", FRI: "662.5"})

    view = account_performance_view(session, now=now.astimezone(UTC))
    body = PerformanceResponse.model_validate(view).model_dump(mode="json")

    research, strategy = body["accounts"]
    assert research["account"] == "research"
    assert research["latest"]["session"] == "2025-10-06"
    assert research["latest"]["equity"] == "100400.00"
    assert research["previous_equity"] == "100250.00"
    assert [point["session"] for point in research["history"]] == [
        "2025-10-02",
        "2025-10-03",
        "2025-10-06",
    ]
    assert strategy == {
        "account": "strategy",
        "latest": None,
        "previous_equity": None,
        "history": [],
        "metrics_start": None,
    }
    # Monday's bar is not complete at noon, and 1 Oct is before the first account session.
    assert body["benchmark_closes"] == [
        {"session": "2025-10-02", "close": 661.0, "at": None},
        {"session": "2025-10-03", "close": 662.5, "at": None},
    ]


def test_performance_view_is_empty_before_any_capture(session: Session) -> None:
    view = account_performance_view(session)
    assert view["benchmark_closes"] == []
    assert [account["history"] for account in view["accounts"]] == [[], []]


def test_performance_view_counts_an_account_from_its_metrics_start(session: Session) -> None:
    wed = date(2025, 10, 1)
    now = datetime.combine(MON, time(12), NEW_YORK)
    history = {
        "timestamp": [_stamp(wed), _stamp(THU), _stamp(FRI)],
        "equity": [90000, 100000, 100250],
    }
    asyncio.run(
        capture_account_equity(
            session, "research", _Broker(history, {"equity": "100400", "cash": "1"}), now=now
        )
    )
    _spy(session, {wed: "660", THU: "661", FRI: "662.5"})

    view = account_performance_view(
        session, now=now.astimezone(UTC), metrics_starts={"research": FRI}
    )
    body = PerformanceResponse.model_validate(view).model_dump(mode="json")

    research, strategy = body["accounts"]
    # Thursday's close is the base; Wednesday is before the start and dropped.
    assert [point["session"] for point in research["history"]] == [
        "2025-10-02",
        "2025-10-03",
        "2025-10-06",
    ]
    assert research["metrics_start"] == "2025-10-03"
    assert research["previous_equity"] == "100250.00"
    assert strategy["metrics_start"] is None
    assert [close["session"] for close in body["benchmark_closes"]] == [
        "2025-10-02",
        "2025-10-03",
    ]


class _Market:
    def __init__(
        self, trades: dict[str, tuple[float, datetime]] | Exception, bars: list[Any] | None = None
    ) -> None:
        self.trades = trades
        self.bars = bars or []
        self.asked: list[list[str]] = []

    async def get_latest_trades(self, symbols: list[str]) -> dict[str, tuple[float, datetime]]:
        self.asked.append(symbols)
        if isinstance(self.trades, Exception):
            raise self.trades
        return self.trades

    async def get_bars(self, symbols: list[str], start: datetime, end: datetime) -> list[Any]:
        assert symbols == ["SPY"] and start == datetime.combine(THU, time(0), NEW_YORK)
        return self.bars


def _live_view(latest: date) -> dict[str, Any]:
    return {
        "accounts": [
            {"account": "strategy", "latest": {"session": latest}, "history": [{"session": THU}]},
            {"account": "research", "latest": None, "history": []},
        ],
        "benchmark_closes": [{"session": FRI, "close": 500.0}],
    }


def test_today_gets_the_benchmark_latest_trade_until_its_close_is_stored() -> None:
    at = datetime.combine(MON, time(11, 51), NEW_YORK)
    market = _Market({"SPY": (502.5, at)})
    view = asyncio.run(with_live_benchmark(_live_view(MON), market))
    assert view["benchmark_closes"][-1] == {"session": MON, "close": 502.5, "at": at}
    assert market.asked == [["SPY"]]
    # Once the close for the account's latest session is stored, nothing is fetched.
    stored = _live_view(FRI)
    assert asyncio.run(with_live_benchmark(stored, market)) is stored
    assert market.asked == [["SPY"]]


def test_a_stale_or_failed_benchmark_feed_leaves_the_closes() -> None:
    stale = _Market({"SPY": (499.0, datetime.combine(FRI, time(15, 59), NEW_YORK))})
    closes = asyncio.run(with_live_benchmark(_live_view(MON), stale))["benchmark_closes"]
    assert closes[-1]["session"] == FRI
    failed = _Market(TimeoutError())
    assert len(asyncio.run(with_live_benchmark(_live_view(MON), failed))["benchmark_closes"]) == 1


def test_the_research_account_is_captured_only_where_research_trades() -> None:
    keys = {"alpaca_api_key": "k", "alpaca_api_secret": "s"}
    # The price keys are the mix account's, but only its own setting opens the account.
    data = {"alpaca_data_api_key": "k2", "alpaca_data_api_secret": "s2"}
    assert _brokers(Settings(_env_file=None, **data)) == {"strategy": None}
    keys |= {"alpaca_overlay_api_key": "k2", "alpaca_overlay_api_secret": "s2"}

    for enabled, accounts in ((True, {"research", "strategy"}), (False, {"strategy"})):
        brokers = _brokers(Settings(_env_file=None, paper_execution_enabled=enabled, **keys))
        assert set(brokers) == accounts
        for broker in brokers.values():
            if broker is not None:
                asyncio.run(broker.close())


def test_with_no_stored_closes_the_feed_supplies_completed_daily_closes_then_today() -> None:
    def bar(day: date, close: float) -> SimpleNamespace:
        # Alpaca stamps a daily bar at midnight New York.
        return SimpleNamespace(timestamp=datetime.combine(day, time(0), NEW_YORK), close=close)

    at = datetime.combine(MON, time(11, 51), NEW_YORK)
    market = _Market({"SPY": (503.0, at)}, [bar(MON, 503.0), bar(FRI, 500.0), bar(THU, 498.0)])
    view = _live_view(MON) | {"benchmark_closes": []}
    closes = asyncio.run(with_live_benchmark(view, market, now=at))["benchmark_closes"]
    # Monday's bar is still forming at noon, so it gives way to the live trade.
    assert closes == [
        {"session": THU, "close": 498.0},
        {"session": FRI, "close": 500.0},
        {"session": MON, "close": 503.0, "at": at},
    ]
