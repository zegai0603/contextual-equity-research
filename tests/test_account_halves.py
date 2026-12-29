from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.alpaca import AlpacaPaperExecutionClient
from quant_research.api import paper_execution_routes
from quant_research.api.main import app
from quant_research.config import Settings
from quant_research.db.models import AccountActivity, AccountEquitySession
from quant_research.db.session import get_session
from quant_research.domain.execution_schemas import StrategyHalvesResponse
from quant_research.services import account_halves
from quant_research.services.account_halves import (
    capture_account_activities,
    halves_view,
    stored_activities,
    strategy_halves,
)
from quant_research.services.market_calendar import NEW_YORK

# Wednesday 1 Oct 2025 (the close the account starts from) to Wednesday 8 Oct 2025.
WED, THU, FRI, MON, TUE, NEXT = (
    date(2025, 10, 1),
    date(2025, 10, 2),
    date(2025, 10, 3),
    date(2025, 10, 6),
    date(2025, 10, 7),
    date(2025, 10, 8),
)


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), NEW_YORK).astimezone(UTC)


def _row(
    kind: str, symbol: str, shares: float, price: float, at: datetime, spy: float | None
) -> AccountActivity:
    return AccountActivity(
        account="strategy",
        activity_id=f"{at.isoformat()}-{symbol}-{kind}",
        symbol=symbol,
        kind=kind,
        quantity=Decimal(str(shares)),
        amount=Decimal(str(shares * price if shares else price)),
        at=at,
        benchmark_price=None if spy is None else Decimal(str(spy)),
    )


def _activities() -> list[AccountActivity]:
    """A stock bought and part sold; a fund left and bought again; SPY held with a dividend."""

    return [
        _row("buy", "SSO", 20, 50, _at(THU, 9, 45), 500),
        _row("buy", "AAA", 10, 100, _at(THU, 10, 45), 500),
        _row("sell", "SSO", 20, 45, _at(FRI, 9, 30), 510),
        _row("buy", "SPY", 2, 510, _at(FRI, 9, 45), 510),
        _row("buy", "SSO", 10, 46, _at(MON, 9, 45), 520),
        _row("sell", "AAA", 4, 110, _at(MON, 11), 520),
        # A dividend has no shares; its amount is the payment.
        _row("dividend", "SPY", 0, 3, _at(TUE, 0), None),
    ]


CLOSES = {
    "AAA": {THU: 101.0, FRI: 104.0, MON: 108.0, TUE: 109.0},
    "SSO": {THU: 49.0, FRI: 45.5, MON: 47.0, TUE: 48.0},
    "SPY": {THU: 505.0, FRI: 512.0, MON: 522.0, TUE: 525.0},
}


def _start() -> AccountEquitySession:
    return AccountEquitySession(
        account="strategy", session=WED, equity=Decimal("30000.00"), captured_at=_at(WED, 16)
    )


def _view(activities: list[AccountActivity] | None = None, **changes: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {"start": _start(), "closes": CLOSES, "marks": {}} | changes
    view = halves_view(_activities() if activities is None else activities, **arguments)
    return StrategyHalvesResponse.model_validate(view).model_dump(mode="json")


def _halves(view: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    drift, overlay = view["halves"]
    assert (drift["half"], overlay["half"]) == ("drift", "overlay")
    return drift, overlay


def test_the_overlays_funds_are_one_half_and_every_other_symbol_the_other() -> None:
    view = _view()
    drift, overlay = _halves(view)

    assert [line["symbol"] for line in drift["lines"]] == ["AAA"]
    assert {line["symbol"] for line in overlay["lines"]} == {"SSO", "SPY"}
    # Each half's share of the equity at the close before the first fill.
    assert (view["start_session"], view["start_equity"]) == ("2025-10-01", "30000.00")
    assert (drift["share"], drift["base"], overlay["base"]) == (0.5, 15000.0, 15000.0)
    assert (view["marked_on"], view["marked_at"]) == ("2025-10-07", None)


def test_a_line_runs_from_flat_to_flat_through_part_sales_and_a_fund_bought_again() -> None:
    drift, overlay = _halves(_view())

    (stock,) = drift["lines"]
    # 10 bought at $100, 4 sold at $110, 6 held at the $109 close.
    assert (stock["opened"], stock["closed"]) == ("2025-10-02", None)
    assert (stock["bought_shares"], stock["sold_shares"]) == (10, 4)
    assert (stock["bought"], stock["sold"], stock["value"], stock["profit"]) == (1000, 440, 654, 94)
    # Six of the ten shares bought at $100 are left: the broker's average cost of what is held.
    assert stock["cost"] == 600

    # Best profit first: SPY with its dividend, the fund's second stretch, then its first.
    spy, again, left = overlay["lines"]
    assert (spy["symbol"], spy["dividends"], spy["value"], spy["profit"]) == ("SPY", 3, 1050, 33)
    assert (again["symbol"], again["opened"], again["closed"]) == ("SSO", "2025-10-06", None)
    assert (again["bought"], again["value"], again["profit"]) == (460, 480, 20)
    assert (left["symbol"], left["opened"], left["closed"]) == ("SSO", "2025-10-02", "2025-10-03")
    assert (left["bought"], left["sold"], left["value"], left["profit"]) == (1000, 900, 0, -100)
    assert (left["cost"], again["cost"]) == (0, 460)


def test_the_spy_match_buys_and_sells_the_same_dollars_at_the_same_minutes() -> None:
    drift, overlay = _halves(_view())

    # $1,000 bought 2 SPY at $500; selling 4 of 10 shares sold 0.8 SPY at $520; 1.2 are left
    # at $525.
    assert drift["lines"][0]["benchmark_profit"] == pytest.approx(-1000 + 0.8 * 520 + 1.2 * 525)
    assert drift["benchmark_profit"] == 46
    spy, again, left = overlay["lines"]
    # The match gets no dividend, and a closed line's match is closed with it.
    assert (spy["benchmark_profit"], left["benchmark_profit"]) == (30, 20)
    assert again["benchmark_profit"] == pytest.approx(460 / 520 * 525 - 460, abs=0.005)
    assert overlay["benchmark_profit"] == pytest.approx(54.42)


def test_each_half_is_valued_at_every_close_and_the_halves_add_up_to_the_fills() -> None:
    activities = _activities()
    drift, overlay = _halves(_view(activities))

    assert [(day["session"], day["profit"]) for day in drift["daily"]] == [
        ("2025-10-02", 10),
        ("2025-10-03", 40),
        ("2025-10-06", 88),
        ("2025-10-07", 94),
    ]
    assert [day["profit"] for day in overlay["daily"]] == [-20, -96, -66, -47]
    assert (drift["profit"], overlay["profit"], drift["bought"], overlay["bought"]) == (
        94,
        -47,
        1000,
        2480,
    )
    # The account's profit from its fills: every sale and dividend, less every buy, plus what
    # is held at the last close.
    cash = sum(float(row.amount) * (-1 if row.kind == "buy" else 1) for row in activities)
    held = 6 * 109 + 10 * 48 + 2 * 525
    assert drift["profit"] + overlay["profit"] == pytest.approx(cash + held)
    for half in (drift, overlay):
        assert half["daily"][-1]["profit"] == half["profit"]
        assert sum(line["profit"] for line in half["lines"]) == pytest.approx(half["profit"])


def test_a_latest_trade_after_the_last_close_adds_a_live_day() -> None:
    traded = _at(NEXT, 10)
    marks = {"AAA": (111.0, traded), "SPY": (530.0, traded), "SSO": (48.0, _at(MON, 15))}
    view = _view(marks=marks)
    drift, overlay = _halves(view)

    assert (view["marked_on"], view["marked_at"]) == ("2025-10-08", "2025-10-08T14:00:00Z")
    assert drift["daily"][-1] == {"session": "2025-10-08", "profit": 106}
    assert (drift["profit"], drift["lines"][0]["value"]) == (106, 666)
    # The fund's trade is older than its last close, so it keeps that close.
    assert overlay["daily"][-1]["profit"] == -47 + 2 * 5
    assert drift["lines"][0]["benchmark_profit"] == pytest.approx(-1000 + 416 + 1.2 * 530)


def test_a_symbol_with_no_close_since_its_fill_stands_at_the_fill() -> None:
    closes = CLOSES | {"AAA": {THU: 101.0}}
    drift, _ = _halves(_view(closes=closes))

    # Thursday's close values Thursday and Friday; from Monday's sale on, the $110 fill.
    assert [day["profit"] for day in drift["daily"]] == [10, 10, 440 - 1000 + 6 * 110, 100]


def test_a_dividend_dated_after_the_newest_close_leaves_the_holding_at_that_close() -> None:
    # Wednesday's dividend is listed before Wednesday has a price: SPY stays at Tuesday's $525.
    activities = [*_activities(), _row("dividend", "SPY", 0, 1, _at(NEXT, 0), None)]
    _, overlay = _halves(_view(activities))

    spy = next(line for line in overlay["lines"] if line["symbol"] == "SPY")
    assert (spy["dividends"], spy["value"], spy["profit"]) == (4, 1050, 34)


def test_a_sale_of_more_than_the_stored_fills_bought_counts_only_the_lines_own_shares() -> None:
    # Six AAA are stored as held; a sale of nine at $120 includes three from before the record.
    activities = [*_activities(), _row("sell", "AAA", 9, 120, _at(TUE, 10), 525)]
    drift, _ = _halves(_view(activities))

    line = drift["lines"][0]
    assert (line["closed"], line["sold_shares"], line["sold"]) == ("2025-10-07", 10, 440 + 6 * 120)
    assert (line["value"], line["profit"]) == (0, 160)


def test_rows_that_make_no_line_are_no_halves_and_ask_the_feed_for_nothing() -> None:
    # A dividend and a sale, both of shares bought before the first stored fill.
    rows = [
        _row("dividend", "SPY", 0, 3, _at(TUE, 0), None),
        _row("sell", "AAA", 4, 110, _at(TUE, 11), 520),
    ]

    view = asyncio.run(strategy_halves(rows, None, SimpleNamespace(), now=_at(NEXT, 10)))

    assert (view["halves"], view["marked_on"]) == ([], None)


def test_a_fill_without_a_spy_price_leaves_the_match_unknown() -> None:
    activities = _activities()
    activities[1].benchmark_price = None
    drift, overlay = _halves(_view(activities))

    assert (drift["benchmark_profit"], drift["lines"][0]["benchmark_profit"]) == (None, None)
    assert (drift["profit"], overlay["benchmark_profit"]) == (94, pytest.approx(54.42))


def test_no_stored_fill_is_no_halves() -> None:
    view = _view([], start=None, closes={})
    assert (view["halves"], view["marked_on"], view["start_equity"]) == ([], None, None)


class _Broker:
    """The broker's activity list and SPY's minute bars, keyed by the minute they open."""

    def __init__(self, activities: list[dict[str, Any]], bars: dict[datetime, float]) -> None:
        self.activities = activities
        self.bars = bars
        self.after: list[datetime | None] = []
        self.lookups = 0

    async def get_account_activities(self, after: datetime | None = None) -> list[dict[str, Any]]:
        self.after.append(after)
        return self.activities

    async def get_minute_bars(
        self, symbol: str, start: datetime, end: datetime, *, newest_first: bool = False
    ) -> list[dict[str, Any]]:
        assert symbol == "SPY"
        self.lookups += 1
        inside = sorted(minute for minute in self.bars if start <= minute <= end)
        if not inside:
            return []
        minute = inside[-1] if newest_first else inside[0]
        return [{"o": self.bars[minute], "c": self.bars[minute] + 0.5}]


def _fill(identity: str, symbol: str, side: str, shares: str, price: str, at: datetime) -> dict:
    return {
        "id": identity,
        "activity_type": "FILL",
        "symbol": symbol,
        "side": side,
        "qty": shares,
        "price": price,
        # Alpaca stamps nanoseconds.
        "transaction_time": at.strftime("%Y-%m-%dT%H:%M:%S.123456789Z"),
    }


def _stored(session: Session) -> list[AccountActivity]:
    return list(session.scalars(select(AccountActivity).order_by(AccountActivity.at)))


def test_capture_stores_fills_and_dividends_once_and_prices_each_fill_in_spy(
    session: Session,
) -> None:
    morning, auction = _at(THU, 10, 45), _at(THU, 16)
    broker = _Broker(
        [
            _fill("a1", "AAA", "buy", "10", "100.5", morning),
            _fill("a2", "AAA", "partial_fill", "0", "0", morning) | {"symbol": None},
            _fill("a3", "AAA", "sell", "10", "101", auction),
            {
                "id": "a4",
                "activity_type": "DIV",
                "symbol": "SPY",
                "date": "2025-10-03",
                "net_amount": "3.21",
            },
            {"id": "a5", "activity_type": "FEE", "date": "2025-10-03", "net_amount": "-0.02"},
            {"id": "a6", "activity_type": "JNLC", "symbol": "AAA", "date": "2025-10-03"},
        ],
        # A bar two minutes after the morning fill; nothing after the closing auction.
        {morning + timedelta(minutes=2): 500.0, _at(THU, 15, 59): 505.0},
    )

    added = asyncio.run(capture_account_activities(session, "strategy", broker, start=THU))

    assert added == 3
    buy, sell, dividend = _stored(session)
    assert (buy.kind, buy.quantity, buy.amount, buy.benchmark_price) == (
        "buy",
        Decimal("10"),
        Decimal("1005.0"),
        Decimal("500.0"),
    )
    assert buy.at.replace(tzinfo=UTC) == morning.replace(microsecond=123456)
    # The closing-auction sale takes the close of the day's last bar.
    assert (sell.kind, sell.amount, sell.benchmark_price) == ("sell", 1010, Decimal("505.5"))
    assert (dividend.kind, dividend.symbol, dividend.amount, dividend.benchmark_price) == (
        "dividend",
        "SPY",
        Decimal("3.21"),
        None,
    )
    # The first read starts at the account's first session.
    assert broker.after == [datetime.combine(THU, time(), NEW_YORK)]

    lookups = broker.lookups
    broker.activities.append(_fill("a7", "BBB", "buy", "5", "20", _at(FRI, 11)))
    assert asyncio.run(capture_account_activities(session, "strategy", broker, start=THU)) == 1

    # Only the new fill is stored, read from a few days before the newest stored row; with no
    # bar for its minute yet it stays unpriced.
    assert len(_stored(session)) == 4
    assert broker.after[1] == datetime.combine(FRI, time(), NEW_YORK) - timedelta(days=5)
    assert broker.lookups == lookups + 2
    assert _stored(session)[-1].benchmark_price is None

    broker.bars[_at(FRI, 11)] = 510.0
    assert asyncio.run(capture_account_activities(session, "strategy", broker, start=THU)) == 0
    assert _stored(session)[-1].benchmark_price == Decimal("510.0")


class _Market:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.bar_reads: list[tuple[list[str], str]] = []
        self.client = SimpleNamespace(close=self._close)

    async def _close(self) -> None:
        return None

    async def get_latest_trades(self, symbols: list[str]) -> dict[str, tuple[float, datetime]]:
        if self.error:
            raise self.error
        # Only what is still held, and SPY for the match.
        assert symbols == ["AAA", "SPY", "SSO"]
        return {"AAA": (111.0, _at(NEXT, 10))}

    async def get_bars(
        self,
        symbols: list[str],
        start: datetime,
        end: datetime,
        timeframe: str = "1Day",
        *,
        adjustment: str = "all",
    ) -> list[Any]:
        self.bar_reads.append((symbols, adjustment))
        assert start == datetime.combine(THU, time(), NEW_YORK)
        return [
            SimpleNamespace(
                ticker=symbol,
                timestamp=datetime.combine(day, time(), NEW_YORK),
                close=Decimal(str(close)),
            )
            for symbol, days in CLOSES.items()
            for day, close in days.items()
        ]


@pytest.fixture(autouse=True)
def _no_cached_closes() -> Iterator[None]:
    account_halves._CLOSES.clear()
    yield
    account_halves._CLOSES.clear()


def test_the_feed_prices_the_stored_fills_and_completed_closes_are_read_once(
    session: Session,
) -> None:
    session.add_all([*_activities(), _start()])
    # Neither another account's close nor a later one is the start.
    session.add_all(
        AccountEquitySession(account=account, session=day, equity=Decimal("9"), captured_at=now)
        for account, day, now in (("research", WED, _at(WED, 16)), ("strategy", THU, _at(THU, 16)))
    )
    session.commit()
    market, now = _Market(), _at(NEXT, 10, 5)

    activities, start = stored_activities(session)
    first = asyncio.run(strategy_halves(activities, start, market, now=now))
    second = asyncio.run(strategy_halves(activities, start, market, now=now))

    assert first == second
    assert market.bar_reads == [(["AAA", "SPY", "SSO"], "raw")]
    assert (first["start_equity"], first["marked_on"]) == ("30000.00", NEXT)
    assert [half["profit"] for half in first["halves"]] == [106, -47]
    # A session that has completed since is a new read.
    asyncio.run(strategy_halves(activities, start, market, now=now + timedelta(days=1)))
    assert len(market.bar_reads) == 2


@pytest.fixture
def client(session: Session) -> Iterator[TestClient]:
    app.dependency_overrides[get_session] = lambda: session
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


def test_the_route_serves_no_halves_without_fills_and_refuses_stale_prices(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = client.get("/strategy-halves")
    assert (empty.status_code, empty.json()["halves"]) == (200, [])

    session.add_all([*_activities(), _start()])
    session.commit()
    settings = Settings(_env_file=None, alpaca_api_key="key", alpaca_api_secret="secret")
    monkeypatch.setattr(paper_execution_routes, "get_settings", lambda: settings)
    market = _Market()
    monkeypatch.setattr(paper_execution_routes, "AlpacaMarketDataSource", lambda *_, **__: market)

    served = client.get("/strategy-halves")
    assert served.status_code == 200
    assert [half["half"] for half in served.json()["halves"]] == ["drift", "overlay"]

    market.error = httpx.ConnectError("feed down")
    assert client.get("/strategy-halves").status_code == 503
    no_keys = Settings(_env_file=None, alpaca_api_key=None, alpaca_api_secret=None)
    monkeypatch.setattr(paper_execution_routes, "get_settings", lambda: no_keys)
    assert client.get("/strategy-halves").status_code == 503


@respx.mock
async def test_the_broker_pages_through_activities_and_reads_one_minute_bar() -> None:
    page = [{"id": f"id-{number}"} for number in range(100)]
    activities = respx.get("https://paper-api.alpaca.markets/v2/account/activities").mock(
        side_effect=[httpx.Response(200, json=page), httpx.Response(200, json=[{"id": "last"}])]
    )
    bars = respx.get("https://data.alpaca.markets/v2/stocks/SPY/bars").mock(
        return_value=httpx.Response(200, json={"bars": [{"o": 700.1, "c": 700.4}], "symbol": "SPY"})
    )
    broker = AlpacaPaperExecutionClient("key", "secret", retry_attempts=1)
    after = datetime(2026, 11, 11, tzinfo=UTC)
    try:
        listed = await broker.get_account_activities(after)
        bar = await broker.get_minute_bars("SPY", after, after + timedelta(minutes=15))
        await broker.get_minute_bars("SPY", after, after, newest_first=True)
    finally:
        await broker.close()

    assert len(listed) == 101
    first, second = (dict(call.request.url.params) for call in activities.calls)
    assert first == {"direction": "asc", "page_size": "100", "after": "2026-11-11T00:00:00+00:00"}
    assert second["page_token"] == "id-99"
    assert bar == [{"o": 700.1, "c": 700.4}]
    asc, desc = (dict(call.request.url.params) for call in bars.calls)
    assert (asc["timeframe"], asc["limit"], asc["sort"], asc["feed"]) == ("1Min", "1", "asc", "iex")
    assert desc["sort"] == "desc"
