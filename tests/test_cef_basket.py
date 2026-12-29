from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import httpx

from quant_research.domain.source_schemas import MarketBar
from quant_research.services.cef_basket import (
    FUNDS,
    UNIVERSE,
    cef_basket,
    ranked,
    turn_days,
)
from quant_research.services.market_calendar import NEW_YORK, is_us_equity_session

SIGNAL, BUY, SELL = date(2026, 12, 23), date(2026, 12, 24), date(2027, 1, 15)
NAMES = sorted(UNIVERSE)[:18]


def _bars(
    symbol: str,
    first: float,
    last: float,
    *,
    start: date = date(2026, 1, 2),
    end: date = SIGNAL,
    volume: int = 100_000,
) -> list[MarketBar]:
    """One bar a session: ``first`` on the first day, ``last`` from the second on."""

    out, day = [], start
    while day <= end:
        if is_us_equity_session(day):
            price = Decimal(str(last if out else first))
            out.append(
                MarketBar(
                    ticker=symbol,
                    timestamp=datetime.combine(day, time(), tzinfo=NEW_YORK),
                    open=price,
                    high=price,
                    low=price,
                    close=price,
                    volume=volume,
                    feed="sip",
                    delay_seconds=0,
                )
            )
        day += timedelta(days=1)
    return out


class _Market:
    def __init__(self, bars: list[MarketBar]) -> None:
        self.bars = bars

    async def get_bars(
        self,
        symbols: list[str],
        start: datetime,
        end: datetime,
        timeframe: str = "1Day",
        *,
        adjustment: str = "all",
    ) -> list[MarketBar]:
        return [b for b in self.bars if b.ticker in symbols and start <= b.timestamp < end]


class _Broker:
    """Market orders fill at once: a buy becomes a position, a sell removes it."""

    def __init__(self, positions: dict[str, str] | None = None, refuses: str = "") -> None:
        self.positions, self.refuses = dict(positions or {}), refuses
        self.orders: dict[str, dict[str, Any]] = {}

    async def get_account(self) -> dict[str, Any]:
        return {}

    async def get_positions(self) -> list[dict[str, Any]]:
        return [{"symbol": s, "qty": q} for s, q in self.positions.items()]

    async def get_latest_trade(self, symbol: str) -> dict[str, Any]:
        raise AssertionError("the basket prices from day bars")

    async def get_latest_quote(self, symbol: str) -> dict[str, Any]:
        raise AssertionError("the basket prices from day bars")

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        return self.orders.get(client_order_id)

    async def submit_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["symbol"] == self.refuses:
            request = httpx.Request("POST", "https://paper-api.alpaca.markets/v2/orders")
            raise httpx.HTTPStatusError("422", request=request, response=httpx.Response(422))
        assert payload["type"] == "market" and payload["time_in_force"] == "day"
        self.orders[payload["client_order_id"]] = payload | {"status": "filled"}
        if payload["side"] == "buy":
            self.positions[payload["symbol"]] = payload["qty"]
        else:
            del self.positions[payload["symbol"]]
        return self.orders[payload["client_order_id"]]


def _at(day: date, hour: int, minute: int) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=NEW_YORK)


def _market() -> _Market:
    """18 funds, the first the deepest faller at $10 down to $5; the third does not open on the
    buy day."""

    bars: list[MarketBar] = []
    for rank, name in enumerate(NAMES):
        bars += _bars(name, 10.0, 5.0 + rank * 0.25)
        if rank != 2:
            bars += _bars(name, 5.0 + rank * 0.25, 0, start=BUY, end=BUY)
    return _Market(bars)


def test_the_turn_bought_in_2026_runs_from_christmas_eve_to_mid_january() -> None:
    assert turn_days(2026) == (SIGNAL, BUY, SELL)


def test_ranking_keeps_liquid_funds_priced_from_the_year_start_lowest_first() -> None:
    bars = (
        _bars("FELL", 10.0, 7.0)
        + _bars("DIPPED", 10.0, 9.0)
        + _bars("CHEAP", 10.0, 2.99)
        + _bars("THIN", 10.0, 5.0, volume=10_000)
        + _bars("LATE", 10.0, 5.0, start=date(2026, 3, 2))
        + _bars("GONE", 10.0, 5.0, end=date(2026, 12, 22))
    )
    result = ranked(bars, SIGNAL)
    assert [symbol for symbol, _ in result] == ["FELL", "DIPPED"]
    assert abs(result[0][1] + 0.3) < 1e-9


def test_the_buy_day_buys_the_fifteen_lowest_that_opened_once() -> None:
    market, broker = _market(), _Broker(refuses=NAMES[5])
    early = asyncio.run(cef_basket(market, broker, _at(BUY, 10, 30)))
    assert early["status"] == "waiting" and not broker.orders
    report = asyncio.run(cef_basket(market, broker, _at(BUY, 10, 50)))
    expected = [name for rank, name in enumerate(NAMES[:17]) if rank not in (2, 5)]
    assert report["status"] == "bought" and len(expected) == FUNDS
    assert sorted(broker.positions) == expected
    assert report["skipped"] == {NAMES[2]: "no_trade_today", NAMES[5]: "refused"}
    first = broker.orders[f"cef-2026-buy-{NAMES[0]}"]
    assert first["qty"] == "200" and first["side"] == "buy"  # $1,000 at $5
    assert broker.orders[f"cef-2026-buy-{NAMES[1]}"]["qty"] == "190"  # whole shares at $5.25
    again = asyncio.run(cef_basket(market, broker, _at(BUY, 11, 30)))
    assert again["status"] == "bought" and len(broker.orders) == FUNDS
    late = asyncio.run(cef_basket(market, _Broker(), _at(BUY, 12, 50)))
    assert late["status"] == "waiting"


def test_the_sell_day_sells_the_basket_and_nothing_else() -> None:
    broker = _Broker({NAMES[0]: "200", NAMES[1]: "190", "YELP": "112"})
    market = _Market([])
    assert (
        asyncio.run(cef_basket(market, broker, _at(SELL - timedelta(days=1), 11, 0)))["status"]
        == "waiting"
    )
    assert asyncio.run(cef_basket(market, broker, _at(SELL, 10, 0)))["status"] == "waiting_to_sell"
    report = asyncio.run(cef_basket(market, broker, _at(SELL, 10, 50)))
    assert report["status"] == "sold" and broker.positions == {"YELP": "112"}
    assert broker.orders[f"cef-2026-sell-{NAMES[0]}-0115"]["qty"] == "200"
    assert asyncio.run(cef_basket(market, broker, _at(SELL, 11, 0)))["status"] == "nothing_held"


def test_a_buy_order_that_died_gives_its_place_to_the_next_fund() -> None:
    market, broker = _market(), _Broker()
    broker.orders[f"cef-2026-buy-{NAMES[0]}"] = {"status": "canceled"}
    report = asyncio.run(cef_basket(market, broker, _at(BUY, 10, 50)))
    assert NAMES[0] not in broker.positions and len(broker.positions) == FUNDS
    assert report["skipped"][NAMES[0]] == "refused"


def test_sell_now_is_the_stop() -> None:
    broker = _Broker({NAMES[0]: "200"})
    report = asyncio.run(
        cef_basket(_Market([]), broker, _at(date(2026, 12, 28), 9, 45), sell_now=True)
    )
    assert report["status"] == "sold" and not broker.positions
