"""A read-only check of the strategy runner's real Alpaca calls, run at the end of a deploy.

Tests give the runner fake brokers and price sources, so a call Alpaca refuses (a feed the keys
do not cover, a revoked key) first showed on a trading run. This makes each read the drift layer
and the overlay depend on, on the objects their job builds from the same settings, and sends no
order: ``python -m quant_research.services.strategy_live_check`` (``make server-check``).
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from collections.abc import Awaitable, Callable
from datetime import datetime, time, timedelta
from functools import partial
from pathlib import Path
from typing import Protocol

from quant_research.backtesting.earnings_drift import DriftInputs
from quant_research.clock import utc_now
from quant_research.config import Settings, get_settings
from quant_research.services.account_halves import ActivityBroker
from quant_research.services.market_calendar import (
    NEW_YORK,
    latest_completed_us_equity_session,
)
from quant_research.services.overlay_layer import OverlayBroker
from quant_research.services.strategy_layers import (
    OVERLAY_BUYS,
    REGIME_BENCHMARK,
    Broker,
    MarketInputs,
    layer_broker,
)

# No order carries this client id, so Alpaca's answer to an accepted lookup is "not found".
NO_SUCH_ORDER = "live-check-no-such-order"


class MixBroker(Broker, OverlayBroker, ActivityBroker, Protocol):
    """The mix account's reads: the drift layer's, the overlay's, the equity job's fills."""


async def live_check(inputs: MarketInputs, mix: MixBroker | None) -> int:
    """Make every call, print a line for each, and return 0 only if none failed."""

    async def bars() -> None:
        # The runner's windows end at the same session.
        end = latest_completed_us_equity_session()
        history = (await inputs.bars([REGIME_BENCHMARK], end - timedelta(days=10), end)).get(
            REGIME_BENCHMARK
        )
        if history is None or not history.dates:
            raise ValueError("no bars")

    calls: list[tuple[str, Callable[[], Awaitable[object]]]] = [
        (f"inputs.bars({REGIME_BENCHMARK})", bars),
    ]
    if mix is None:
        print("skipped mix account: no keys (the runner is in shadow mode)")
    else:
        calls += [
            ("mix.get_account", mix.get_account),
            ("mix.get_positions", mix.get_positions),
            ("mix.get_order_by_client_id", partial(mix.get_order_by_client_id, NO_SUCH_ORDER)),
        ]
        # The overlay and drift entries price each buy on the account's latest trade, or its
        # quote if that is old.
        for fund in OVERLAY_BUYS:
            calls += [
                (f"mix.get_latest_trade({fund})", partial(mix.get_latest_trade, fund)),
                (f"mix.get_latest_quote({fund})", partial(mix.get_latest_quote, fund)),
            ]
        # The equity job stores the account's fills and prices each in SPY at its minute: the
        # first bar from a minute on, or for a closing-auction fill the last one before it.
        noon = datetime.combine(latest_completed_us_equity_session(), time(12), NEW_YORK)
        calls += [
            (
                "mix.get_account_activities",
                partial(mix.get_account_activities, utc_now() - timedelta(days=7)),
            ),
            (
                f"mix.get_minute_bars({REGIME_BENCHMARK})",
                partial(_some_bar, mix, noon, noon + timedelta(minutes=15), newest_first=False),
            ),
            (
                f"mix.get_minute_bars({REGIME_BENCHMARK}, newest first)",
                partial(_some_bar, mix, noon - timedelta(hours=1), noon, newest_first=True),
            ),
        ]
    failed = False
    for name, call in calls:
        try:
            await call()
        except Exception as error:
            failed = True
            # httpx puts a second line in its status errors; a call keeps to one.
            message = " ".join(str(error).split())[:200]
            print(f"FAILED {name}: {type(error).__name__}: {message}")
        else:
            print(f"ok {name}")
    return 1 if failed else 0


async def _some_bar(mix: MixBroker, start: datetime, end: datetime, *, newest_first: bool) -> None:
    if not await mix.get_minute_bars(REGIME_BENCHMARK, start, end, newest_first=newest_first):
        raise ValueError("no minute bar")


async def run_live_check(settings: Settings) -> int:
    with tempfile.TemporaryDirectory(prefix="strategy-live-check-") as cache:
        inputs = DriftInputs(settings, Path(cache))
        mix = layer_broker(settings)
        try:
            return await live_check(inputs, mix)
        finally:
            await inputs.close()
            if mix is not None:
                await mix.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(run_live_check(get_settings())))
