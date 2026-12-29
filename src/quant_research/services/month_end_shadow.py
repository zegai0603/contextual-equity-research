"""Forward trial of the month-end rebalancing rule on the overlay. It sends no orders.

Restarted on 2026-12-16, before its first decision day (2026-12-23). The first version (fixed
2026-12-14) read the day's unfinished bar as its close when run during a session, and failed on
a decision day before the decision time; it ended unscored. This one reads completed sessions
only. Any change to the rule, the inputs or the marks below ends this trial; the changed version
is a new one with a new start.

IDEA (Harvey, Mazzoleni, Melone 2025, NBER w33554): funds that hold a fixed stock and bond mix
sell stocks into month-end after stocks have beaten bonds, and buy after they have lagged.
Backtest `overlay-month-end-flows` passed its staged gate on 2010-2025 (+2.8 points a year on
the overlay), but only with trades at the close: traded the next morning it was behind.

RULE, on each session whose next session is one of its month's last five, 15 minutes before
the close: DRIFT = the stock share of a 60/40 mix of SPY and IEF set at the last month-end
close, minus 60, in points. The overlay's stock exposure (2x in a calm uptrend, else 1x) goes
one notch down for the next session while DRIFT >= 0.75 and one notch up while DRIFT <= -0.75,
never under 1x or over 2x. The trade is assumed filled at that day's close and undone at the
first later close the rule no longer asks for it.

INPUTS: Alpaca SIP bars adjusted for dividends and splits, daily and 15-minute. The backtest
used the whole US market and a 10-year bond priced from its yield.

LOOKS. Before 2027-12-01 the report holds counts and two execution measures only: on how many
days the reading 15 minutes before the close gave the closing reading's tilt, and how far SPY
moved from then to the close. On or after 2027-12-01, once: the return over the twelve
month-ends from 2026-12 to 2027-11.
PASS: the summed effect on the overlay's money, after 10 bps per unit traded, is above zero,
and the tilt 15 minutes before the close matched the closing tilt on at least 90% of days.
A pass is a reason to try closing-auction orders on the paper account, not proof: on 2010-2025
the gain came from about ten days in sixteen years, so one year can refute but not confirm.

Cannot show: whether Alpaca Paper fills a closing-auction order, real fund prices (the effect is
SPY's close-to-close return times the change in exposure), and the levered fund's fee and
financing on changed days (under 1 bp a day).
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol

from quant_research.adapters.alpaca import AlpacaMarketDataSource
from quant_research.clock import utc_now
from quant_research.config import Settings
from quant_research.domain.source_schemas import MarketBar
from quant_research.services.market_calendar import NEW_YORK, nth_us_equity_session_after
from quant_research.services.overlay_layer import CALM_UPTREND_TARGETS, overlay_reading

START = date(2026, 12, 17)
RETURN_LOOK = date(2027, 12, 1)
STOCK, BOND = "SPY", "IEF"
STOCK_SHARE = 0.6
LAST_SESSIONS = 5
THRESHOLD = 0.75
COST = 0.001
MIN_SAME_AT_CLOSE = 0.9


class BarSource(Protocol):
    async def get_bars(
        self, symbols: list[str], start: datetime, end: datetime, timeframe: str = "1Day"
    ) -> list[MarketBar]: ...


def in_window(day: date) -> bool:
    """Whether the session after ``day`` is one of its month's last five."""

    following = nth_us_equity_session_after(day, 1)
    return nth_us_equity_session_after(following, LAST_SESSIONS).month != following.month


def decision_time(day: date) -> datetime:
    """Fifteen minutes before the close, which is 13:00 on the two half days a window can hold.

    The day after Thanksgiving and Christmas Eve; 3 July is never in a month's last six sessions.
    """

    thanksgiving = date(day.year, 11, 22 + (3 - date(day.year, 11, 22).weekday()) % 7)
    early = day in (thanksgiving + timedelta(days=1), date(day.year, 12, 24))
    return datetime.combine(day, time(12 if early else 15, 45), tzinfo=NEW_YORK)


def tilt(stock: float, bond: float) -> int:
    """The notch (-1, 0 or +1) from each side's growth since the last month-end close."""

    mix = STOCK_SHARE * stock
    drift = 100 * (mix / (mix + (1 - STOCK_SHARE) * bond) - STOCK_SHARE)
    return -1 if drift >= THRESHOLD else 1 if drift <= -THRESHOLD else 0


def deviation(closes: Sequence[float], notch: int) -> int:
    """How far the notch moves the overlay's stock exposure after the last of ``closes``."""

    reading = overlay_reading(closes)
    if reading is None:
        raise ValueError("the overlay's reading needs 200 closes")
    base = 2 if reading["targets"] is CALM_UPTREND_TARGETS else 1
    return min(2, max(1, base + notch)) - base


async def month_end_shadow(market: BarSource, today: date) -> dict[str, Any]:
    daily: dict[str, dict[date, float]] = {STOCK: {}, BOND: {}}
    for bar in await market.get_bars(
        [STOCK, BOND],
        datetime.combine(START - timedelta(days=320), time(), tzinfo=UTC),
        datetime.combine(today + timedelta(days=1), time(), tzinfo=UTC),
    ):
        day = bar.timestamp.astimezone(NEW_YORK).date()
        # Today's bar is unfinished until the close, and its 15-minute reading may lie ahead.
        if day < today:
            daily[bar.ticker][day] = float(bar.close)
    sessions = sorted(daily[STOCK].keys() & daily[BOND].keys())
    stock_closes = [daily[STOCK][day] for day in sessions]
    deviations: dict[date, int] = {}
    tilts = {1: 0, -1: 0}
    same_at_close = 0
    gap = 0.0
    for index, day in enumerate(sessions):
        if day < START or day >= RETURN_LOOK or not in_window(day):
            continue
        at = decision_time(day)
        # Alpaca's end is inclusive and the adapter takes one bar a symbol a day, so the range
        # holds only the bar that ends at the decision time.
        price = {
            bar.ticker: float(bar.close)
            for bar in await market.get_bars(
                [STOCK, BOND], at - timedelta(minutes=15), at - timedelta(minutes=1), "15Min"
            )
        }
        if price.keys() != daily.keys():
            raise ValueError(f"no price in the 15 minutes before the decision on {day}")
        month_end = sessions[bisect_left(sessions, day.replace(day=1)) - 1]
        notch = tilt(price[STOCK] / daily[STOCK][month_end], price[BOND] / daily[BOND][month_end])
        closing = tilt(
            daily[STOCK][day] / daily[STOCK][month_end], daily[BOND][day] / daily[BOND][month_end]
        )
        deviations[day] = deviation([*stock_closes[:index], price[STOCK]], notch)
        if notch:
            tilts[notch] += 1
        same_at_close += notch == closing
        gap += abs(price[STOCK] / daily[STOCK][day] - 1)
    report: dict[str, Any] = {
        "start": START.isoformat(),
        "through": max(deviations).isoformat() if deviations else None,
        "decision_days": len(deviations),
        "tilts": {"up": tilts[1], "down": tilts[-1]},
        "exposure_changes": sum(1 for moved in deviations.values() if moved),
        "same_at_close": same_at_close,
        "mean_gap_to_close_bps": round(1e4 * gap / len(deviations), 1) if deviations else None,
        "return": f"not read before {RETURN_LOOK.isoformat()}",
    }
    if today < RETURN_LOOK:
        return report
    # Percent of the overlay's money, by the month of the decision day. The cost of undoing a
    # tilt falls on the first session that no longer holds it, which is in the same month.
    effect: defaultdict[tuple[int, int], float] = defaultdict(float)
    held = 0
    for index, day in enumerate(sessions):
        # A tilt set on the last close held has earned nothing yet.
        moved = deviations.get(day, 0) if index + 1 < len(sessions) else 0
        if day in deviations or held:
            earned = moved * (stock_closes[index + 1] / stock_closes[index] - 1) if moved else 0.0
            effect[day.year, day.month] += 100 * (earned - COST * abs(moved - held))
        held = moved
    total = sum(effect.values())
    report["return"] = {
        "effect_points": round(total, 2),
        "months": len(effect),
        "months_helped": sum(1 for value in effect.values() if value > 0),
        "pass": total > 0 and same_at_close >= MIN_SAME_AT_CLOSE * len(deviations),
    }
    return report


async def run_month_end_shadow(settings: Settings) -> dict[str, Any]:
    if not (keys := settings.market_data_keys):
        raise ValueError("the month-end shadow needs Alpaca credentials")
    market = AlpacaMarketDataSource(*keys, feed="sip")
    today = utc_now().astimezone(NEW_YORK).date()
    try:
        return await month_end_shadow(market, today)
    finally:
        await market.client.close()
