"""Forward trial of a bitcoin trend sleeve. It sends no orders.

Restarted on 2026-12-16, before its first signal (the close of 2026-12-17). The first version
(fixed 2026-12-14, first signal 2026-12-15) counted the day's unfinished bar as a close when run
during a session; it ended unscored. This one reads completed sessions only. Any change to the
rule, the inputs or the marks below ends this trial; the changed version is a new one with a new
start.

IDEA: bitcoin held only while above its 50-day average beat holding it and beat randomly shifted
timing on 2018-2024 and on a later holdout (the beat-SPY search of 2026-11-08), but one more
day's delay cut the holdout gain by half, and it has not been through the staged gate.

RULE: after each close from 2026-12-17, IBIT (a fund that holds bitcoin) above the average of
its last 35 closes (about 50 calendar days) means hold it, otherwise cash that earns nothing.
A change is traded at the next session's close, at 10 bps a side.

INPUT: Alpaca SIP daily bars, adjusted. The earlier test used bitcoin's own daily closes, every
calendar day; the fund trades in stock sessions only and charges 0.25% a year.

LOOKS. Before 2027-12-15 the report holds counts only. On or after it, once: the returns over
the sessions from 2026-12-21 to 2027-12-14.
PASS: the rule's return is above SPY's over the same sessions and its worst drop is shallower
than IBIT's held throughout. A pass is a reason to ask for a paper sleeve, not proof: a trend
rule is judged over a full rise and fall, and one year may hold neither.

Cannot show: fills (closes are assumed), weekend moves the fund cannot trade, or how a sleeve
would sit beside the overlay's leverage.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from quant_research.adapters.alpaca import AlpacaMarketDataSource
from quant_research.clock import utc_now
from quant_research.config import Settings
from quant_research.services.market_calendar import NEW_YORK
from quant_research.services.month_end_shadow import BarSource

START = date(2026, 12, 17)
RETURN_LOOK = date(2027, 12, 15)
FUND, BENCHMARK = "IBIT", "SPY"
AVERAGE = 35
COST = 0.001


def _worst_drop(returns: list[float]) -> float:
    value = peak = 1.0
    worst = 0.0
    for change in returns:
        value *= 1 + change
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
    return worst


def _total(returns: list[float]) -> float:
    value = 1.0
    for change in returns:
        value *= 1 + change
    return value - 1


async def bitcoin_shadow(market: BarSource, today: date) -> dict[str, Any]:
    closes: dict[str, dict[date, float]] = {FUND: {}, BENCHMARK: {}}
    for bar in await market.get_bars(
        [FUND, BENCHMARK],
        datetime.combine(START - timedelta(days=90), time(), tzinfo=UTC),
        datetime.combine(today + timedelta(days=1), time(), tzinfo=UTC),
    ):
        day = bar.timestamp.astimezone(NEW_YORK).date()
        if day < today:  # today's bar is unfinished until the close
            closes[bar.ticker][day] = float(bar.close)
    sessions = sorted(day for day in closes[FUND].keys() & closes[BENCHMARK].keys())
    sessions = [day for day in sessions if day < RETURN_LOOK]
    fund = [closes[FUND][day] for day in sessions]
    # The signal after each close from START; it is held from the next close to the one after.
    signals = [
        fund[index] > sum(fund[index - AVERAGE + 1 : index + 1]) / AVERAGE
        for index, day in enumerate(sessions)
        if day >= START
    ]
    first = len(sessions) - len(signals)
    if first < AVERAGE - 1:
        raise ValueError(f"the bitcoin shadow needs {AVERAGE} closes before its start")
    rule: list[float] = []
    held = False
    for offset, wanted in enumerate(signals[:-2]):
        index = first + offset + 2
        change = fund[index] / fund[index - 1] - 1 if wanted else 0.0
        rule.append(change - COST * (wanted != held))
        held = wanted
    report: dict[str, Any] = {
        "start": START.isoformat(),
        "through": sessions[-1].isoformat() if signals else None,
        "signals": len(signals),
        "signals_to_hold": sum(signals),
        "switches": sum(
            1 for before, after in zip(signals, signals[1:], strict=False) if before != after
        ),
        "return": f"not read before {RETURN_LOOK.isoformat()}",
    }
    if today < RETURN_LOOK or not rule:
        return report
    scored = range(first + 2, len(sessions))
    held_fund = [fund[index] / fund[index - 1] - 1 for index in scored]
    spy = [closes[BENCHMARK][day] for day in sessions]
    benchmark = _total([spy[index] / spy[index - 1] - 1 for index in scored])
    report["return"] = {
        "sessions": len(rule),
        "rule_percent": round(100 * _total(rule), 2),
        "fund_held_percent": round(100 * _total(held_fund), 2),
        "spy_percent": round(100 * benchmark, 2),
        "rule_worst_drop_percent": round(100 * _worst_drop(rule), 2),
        "fund_worst_drop_percent": round(100 * _worst_drop(held_fund), 2),
        "pass": _total(rule) > benchmark and _worst_drop(rule) < _worst_drop(held_fund),
    }
    return report


async def run_bitcoin_shadow(settings: Settings) -> dict[str, Any]:
    if not (keys := settings.market_data_keys):
        raise ValueError("the bitcoin shadow needs Alpaca credentials")
    market = AlpacaMarketDataSource(*keys, feed="sip")
    today = utc_now().astimezone(NEW_YORK).date()
    try:
        return await bitcoin_shadow(market, today)
    finally:
        await market.client.close()
