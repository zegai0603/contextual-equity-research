from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import date
from typing import Any

import pytest

from quant_research.backtesting.earnings_drift import PriceHistory
from quant_research.services.strategy_live_check import NO_SUCH_ORDER, live_check
from tests.test_strategy_layers import _history


class _Inputs:
    async def releases(self, universe: Any, start: date) -> list[Any]:
        raise AssertionError("not an Alpaca call")

    async def bars(self, symbols: Iterable[str], start: date, end: date) -> dict[str, PriceHistory]:
        return {symbol: _history([end], [100.0]) for symbol in symbols}


class _Broker:
    """Answers every read; has no method that sends, replaces or cancels an order."""

    def __init__(self, refused: str | None = None) -> None:
        self.refused = refused
        self.calls: list[str] = []

    def _read(self, name: str, answer: Any) -> Any:
        self.calls.append(name)
        if name == self.refused:
            raise PermissionError("403 Forbidden\nmore: " + "x" * 300)
        return answer

    async def get_account(self) -> dict[str, Any]:
        return self._read("get_account", {})

    async def get_positions(self) -> list[dict[str, Any]]:
        return self._read("get_positions", [])

    async def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        assert client_order_id == NO_SUCH_ORDER
        return self._read("get_order_by_client_id", None)

    async def get_latest_trade(self, symbol: str) -> dict[str, Any]:
        return self._read("get_latest_trade", {})

    async def get_latest_quote(self, symbol: str) -> dict[str, Any]:
        return self._read("get_latest_quote", {})

    async def get_account_activities(self, after: Any = None) -> list[dict[str, Any]]:
        return self._read("get_account_activities", [])

    async def get_minute_bars(
        self, symbol: str, start: Any, end: Any, *, newest_first: bool = False
    ) -> list[dict[str, Any]]:
        return self._read("get_minute_bars", [{"o": 700.0, "c": 700.5}])


READS = ["get_account", "get_positions", "get_order_by_client_id"]
# The latest trade and quote of each fund the overlay buys.
PRICES = ["get_latest_trade", "get_latest_quote"] * 4
# The equity job's fills, and SPY's minute bar read forwards and backwards.
FILLS = ["get_account_activities", "get_minute_bars", "get_minute_bars"]


def test_every_call_passing_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    mix = _Broker()

    assert asyncio.run(live_check(_Inputs(), mix)) == 0  # type: ignore[arg-type]

    assert mix.calls == [*READS, *PRICES, *FILLS]
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 15 and all(line.startswith("ok ") for line in lines)
    for fund in ("SPY", "UPRO", "IEF", "GLDM"):
        assert {f"ok mix.get_latest_trade({fund})", f"ok mix.get_latest_quote({fund})"} < {*lines}


def test_a_refused_call_exits_one_and_the_rest_still_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    mix = _Broker(refused="get_positions")

    assert asyncio.run(live_check(_Inputs(), mix)) == 1  # type: ignore[arg-type]

    assert mix.calls == [*READS, *PRICES, *FILLS]
    lines = capsys.readouterr().out.splitlines()
    (failure,) = (line for line in lines if not line.startswith("ok "))
    assert failure.startswith("FAILED mix.get_positions: PermissionError: 403 Forbidden more: x")
    assert len(failure) < 260
    assert "ok mix.get_order_by_client_id" in lines


def test_without_broker_keys_only_the_market_reads_are_checked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert asyncio.run(live_check(_Inputs(), None)) == 0

    assert capsys.readouterr().out.splitlines() == [
        "skipped mix account: no keys (the runner is in shadow mode)",
        "ok inputs.bars(SPY)",
    ]
