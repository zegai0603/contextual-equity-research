"""Forward trial of the short after a reverse split. It sends no orders.

Fixed on 2026-12-23, before its first signal. Any change to the rule, the inputs or the marks
below ends this trial; the changed version is a new one with a new start.

IDEA: ``reverse-split-short`` (card.md and run.py beside this file) met every mark on 2020-25,
but almost all of its gain came between the open and the close of the entry day. So what matters
is whether the stock could be borrowed at the first open after the split, which no backtest can
show. This trial scores the rule forward beside the broker's borrow flag on the ex-date and on
the entry day. If most signals are not easy to borrow on the entry day, that is the finding:
the rule cannot be traded.

RULE (run.py at a hold of 60, every signal scored, no slots): an Alpaca reverse-split record
with an ex-date from 2026-12-28 and 2 or more old shares per new share, on a common stock (a
symbol of letters only that passes ``common_stock``). On the ex-date the stock has 61 bars, its
unadjusted close is 0.6 to 1.5 times the previous one times the factor and $5 or more, the
median of unadjusted close x volume over its last 60 bars is $10 million or more, and its
adjusted low is not 10% or more under the previous adjusted close (a short-sale price test
would be in force). The next session a sell-short limit rests at 0.97 x the ex-date close: it
fills at the open when the open is at or above the limit, at the limit when the day trades
0.1% through it, and otherwise the signal is recorded as unfilled. Cover at the close of the
60th session after entry (the next bar's close if that day has none; the last close after 5
sessions without a bar). SPY of equal size is held beside the short from its open on the entry
day to its close on the cover day.

INPUT: Alpaca's corporate actions, SIP daily bars (unadjusted for the price and volume tests,
adjusted for everything else) and asset record of each symbol; Nasdaq's symbol directory for
the fund flag. The borrow flags come from this trial's own ``capture``, which Alpaca does not
keep: between 08:00 and 09:30 New York it saves the asset record of every stock with a reverse
split from four days back to one day ahead. A signal has two flags, from the last capture on
its ex-date and the last on its entry day: easy, hard, none (not shortable, not active or not
known to Alpaca), or unknown when the capture did not run that day (the Mac was off, or the
LaunchAgent is not installed), did not hold the stock, or Alpaca sent no borrow field. No
other day stands in.

COSTS: sale 0.5% under the open (never under the limit), cover 0.5% over the close, 10 bps on
four sides, a borrow fee of 1% a year on each session's close.

LOOKS: 2027-12-20, 2028-12-20 and 2029-12-20, over the signals covered before each. Before the
first the report holds counts only. At a look each signal's net slot return (SPY less the
stock, after costs) is shown with its entry-day part (SPY less the stock from the sale to that
day's close) and the remainder, which carries the other costs.
PASS, at the first look with 15 covered signals the broker marked easy to borrow on the entry
day: their mean net slot return is 3% or more and over half are above zero. A pass is a reason
to ask for paper shorts, not proof. No short order goes to any account without the owner's
word.

Cannot show: the borrow fee (the flag says only that a locate is not needed), whether a short
sale would fill at the open, or a slot limit. The flag is from up to ninety minutes before the
open. Securities are told apart at report time, not on the ex-date, and closed-end funds,
lending companies and depositary receipts whose names do not say so pass as common stocks. A
symbol Alpaca has dropped or handed to another company by report time is not scored. The report
counts the captured splits whose record is gone (``captured_not_in_sample``); one whose record
stays while its asset or bars are gone leaves the sample uncounted. A partnership's units fail
the common-stock test. A rename ends the bars like a delisting. A split Alpaca has not yet put
in its adjusted prices hides the price test. run.py took out the false one-day fall of a
spin-off recorded as a split inside a hold; this does not. The backtest had 18 signals in six
years, so 15 easy-to-borrow ones may take two to three years.

Run from the repository root:
    uv run python -m trials.reverse_split_short.shadow            # the report
    uv run python -m trials.reverse_split_short.shadow capture    # save the flags, 08:00-09:30
    uv run python -m trials.reverse_split_short.shadow install    # capture at :20 of every hour
"""

from __future__ import annotations

import asyncio
import json
import re
import statistics
import subprocess
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import numpy as np

from quant_research.adapters.alpaca import AlpacaMarketDataSource
from quant_research.adapters.nasdaq import NasdaqDirectorySource
from quant_research.clock import utc_now
from quant_research.config import get_settings
from quant_research.domain.source_schemas import MarketBar
from quant_research.services.market_calendar import NEW_YORK
from quant_research.services.universe import infer_security_type
from trials.acquirer_s4_registration_short import run as eng
from trials.first_13g_infrequent_filer.run import _carry
from trials.ipo_lockup_expiry_short.shadow import ASSETS, FEE, SLIP, easy, market_source
from trials.reverse_split_short.run import FACTOR, RATIO

START = date(2026, 12, 28)
LOOKS = (date(2027, 12, 20), date(2028, 12, 20), date(2029, 12, 20))
HOLD = 60
MIN_EASY, MIN_MEAN = 15, 0.03
GROUPS = ("easy", "hard", "none", "unknown")
FUND_EXCHANGES = ("ARCA", "BATS")  # they list funds and notes, and almost no companies
# what a name shows that infer_security_type lets through. Whole words, so that United and
# Rightmove are companies, as is one whose name starts with Preferred.
NOT_STOCK = re.compile(
    r"ACQUISITION|MERGER|WARRANT|\bUNITS?\b|\bRIGHTS?\b|\bFUND\b|.PREFERRED|%|\bNOTES?\b"
    r"|DEBENTURE|\bAD[RS]S?\b"
)
ROOT = Path(__file__).resolve().parents[2]
FLAGS = ROOT / "artifacts/shadows/reverse-split/flags"
LABEL = "dev.contextual.reverse-split-flags"

Bars = dict[date, MarketBar]
Captures = dict[date, dict[str, list[dict[str, Any]]]]  # day -> HHMM -> a row for each stock


def common_stock(asset: dict[str, Any], funds: Collection[str]) -> bool:
    """Whether Alpaca's asset, of a symbol of letters only, is a common stock. ``funds``:
    Nasdaq's exchange-traded funds."""
    name = str(asset.get("name") or "")
    return (
        asset["symbol"] not in funds
        and asset.get("exchange") not in FUND_EXCHANGES
        and infer_security_type(name) == "common_stock"
        and not NOT_STOCK.search(name.upper())
    )


def flag_on(captures: Captures, symbol: str, day: date) -> tuple[str, str | None]:
    """The stock's flag in the last capture of ``day``, and that capture's New York time."""
    if day not in captures:
        return "unknown", None
    at = max(captures[day])
    row = next((row for row in captures[day][at] if row["symbol"] == symbol), None)
    if row is None:
        return "unknown", at
    if row.get("missing") or row.get("status") != "active" or not row.get("shortable"):
        return "none", at
    if "borrow_status" not in row and "easy_to_borrow" not in row:
        return "unknown", at  # Alpaca sent no borrow field, which is not "hard to borrow"
    return ("easy" if easy(row) else "hard"), at


def liquid(raw: Bars, ex: date, factor: float) -> bool:
    """run.py's tests on unadjusted bars: 61 bars, the ratio, $5 and $10 million a day."""
    bars = [raw[day] for day in sorted(raw) if day <= ex]
    if ex not in raw or len(bars) <= eng.BARS:
        return False
    ratio = float(bars[-1].close / bars[-2].close) / factor  # under 0.6: a spin-off, not a split
    dollars = statistics.median(float(bar.close) * bar.volume for bar in bars[-eng.BARS :])
    return (
        RATIO[0] <= ratio <= RATIO[1]
        and float(bars[-1].close) >= eng.MIN_PRICE
        and dollars >= eng.MIN_DV
    )


def trade(stock: Bars, spy: Bars, ex: date) -> dict[str, Any] | None:
    """One liquid event's signal from its adjusted bars, or None: the price test is in force or
    the entry session is not over. Fill, cover and net slot return are run.py's engine's."""
    sessions = sorted(spy)
    r = sessions.index(ex)
    before = [day for day in stock if day < ex]
    if ex not in stock or not before or r + 1 == len(sessions):
        return None
    if float(stock[ex].low / stock[max(before)].close) - 1 <= eng.PRICE_TEST:
        return None

    def row(bars: Bars, field: str) -> np.ndarray:
        return np.array([float(getattr(bars[d], field)) if d in bars else np.nan for d in sessions])

    c = row(stock, "close")[None, :]
    has, lc, run = _carry(c)
    m = SimpleNamespace(
        o=row(stock, "open")[None, :],
        h=row(stock, "high")[None, :],
        c=c,
        rc=c,  # only sizes whole shares, and one share is sold
        v=row(stock, "volume")[None, :],  # only caps a fill at 5% of the day, far above one share
        has=has,
        lc=lc,
        run=run,
        spy_o=row(spy, "open"),
        spy_c=row(spy, "close"),
        _paths={},
    )
    sh = eng.short(m, 0, 0, r, 1, SLIP, HOLD, len(sessions) - 1, 0.0)
    signal: dict[str, Any] = {"entry": sessions[r + 1], "filled": sh is not None, "net": None}
    if sh is not None and sh.x is not None:
        a, b, _ = eng.slot_return(m, sh)
        n = r + 1
        signal |= {
            "cover": sessions[sh.x],
            "net": a - b * FEE,
            "entry_day": float(m.spy_c[n] / m.spy_o[n] - c[0, n] / sh.sale),
        }
    return signal


async def daily(
    market: AlpacaMarketDataSource,
    symbols: list[str],
    today: date,
    adjustment: Literal["raw", "all"],
) -> dict[str, Bars]:
    """Each symbol's finished daily bars by New York day, and SPY's."""
    # 120 days hold the 61 bars the first ex-date needs
    start = datetime.combine(START - timedelta(days=120), time(), tzinfo=UTC)
    end = datetime.combine(today + timedelta(days=1), time(), tzinfo=UTC)
    out: dict[str, Bars] = {}
    for at in range(0, max(len(symbols), 1), 199):
        # SPY goes in every request: the adapter refuses one that returns no bars
        batch = ["SPY", *symbols[at : at + 199]]
        for bar in await market.get_bars(batch, start, end, adjustment=adjustment):
            day = bar.timestamp.astimezone(NEW_YORK).date()
            if day < today:  # today's bar is unfinished until the close
                out.setdefault(bar.ticker, {})[day] = bar
    return out


async def shadow(
    splits: list[tuple[str, date, float]],
    market: AlpacaMarketDataSource,
    common: Callable[[str], Awaitable[bool]],
    captures: Captures,
    today: date,
) -> dict[str, Any]:
    """``splits``: (symbol, ex-date, old shares per new share) of Alpaca's reverse splits.
    ``common``: whether the symbol is a common stock, asked only for the liquid events."""
    events: dict[tuple[str, date], float] = {}
    for symbol, ex, factor in splits:
        # letters only: a suffix marks a preferred, warrant, unit, right or share class, and
        # the bars request refuses a number
        if factor >= FACTOR and START <= ex < today and symbol.isalpha():
            events.setdefault((symbol, ex), factor)  # a repeated record counts once
    raw = await daily(market, sorted({symbol for symbol, _ in events}), today, "raw")
    kept = [key for key, factor in events.items() if liquid(raw.get(key[0], {}), key[1], factor)]
    stocks = [key for key in kept if await common(key[0])]
    bars = await daily(market, sorted({symbol for symbol, _ in stocks}), today, "all")
    signals = []
    for symbol, ex in stocks:
        signal = trade(bars.get(symbol, {}), bars["SPY"], ex)
        if signal:
            entry_flag, signal["captured"] = flag_on(captures, symbol, signal["entry"])
            signal["flags"] = (flag_on(captures, symbol, ex)[0], entry_flag)
            signals.append(signal)
    seen = {
        (row["symbol"], date.fromisoformat(row["ex_date"]))
        for day in captures.values()
        for rows in day.values()
        for row in rows
    }
    report: dict[str, Any] = {
        "start": START.isoformat(),
        "capture_days": sum(1 for day in captures if day >= START),
        "last_capture": max(captures).isoformat() if captures else None,
        # a split a capture saw that Alpaca's records no longer hold under that symbol and day
        "captured_not_in_sample": sum(
            START <= ex < today and (s, ex) not in events for s, ex in seen
        ),
        "reverse_splits": len(events),
        "liquid": len(kept),
        "common_stocks": len(stocks),
        "signals": len(signals),  # less the price test and an entry session not yet over
        "filled": sum(s["filled"] for s in signals),
        "covered": sum(s["net"] is not None for s in signals),
        "flag_on_ex_date": {g: sum(s["flags"][0] == g for s in signals) for g in GROUPS},
        "flag_on_entry_day": {g: sum(s["flags"][1] == g for s in signals) for g in GROUPS},
        "entry_day_flag_captured_at": dict(
            Counter(s["captured"] for s in signals if s["captured"])
        ),
        "return": f"not read before {LOOKS[0].isoformat()}",
    }

    def percent(values: list[float]) -> float | None:
        return round(100 * statistics.fmean(values), 2) if values else None

    for look in LOOKS:
        if look > today:
            break
        covered = [s for s in signals if s["net"] is not None and s["cover"] < look]
        result: dict[str, Any] = {"look": look.isoformat()}
        for group in GROUPS:
            mine = [s for s in covered if s["flags"][1] == group]
            result[group] = {
                "signals": len(mine),
                "mean_percent": percent([s["net"] for s in mine]),
                "above_zero": sum(s["net"] > 0 for s in mine),
                "entry_day_percent": percent([s["entry_day"] for s in mine]),
                "remainder_percent": percent([s["net"] - s["entry_day"] for s in mine]),
            }
        easy = [s["net"] for s in covered if s["flags"][1] == "easy"]
        enough = len(easy) >= MIN_EASY
        result["pass"] = enough and (
            statistics.fmean(easy) >= MIN_MEAN and 2 * sum(net > 0 for net in easy) > len(easy)
        )
        report["return"] = result
        if enough:  # the verdict is the first look with enough signals
            break
    return report


def reverse_splits(actions: list[Any]) -> list[tuple[str, date, float]]:
    """(symbol, ex-date, old shares per new share) of Alpaca's reverse-split records."""
    return [
        (a.initiating_symbol, a.effective_date, float(a.old_rate / a.new_rate))
        for a in actions
        if a.action_type == "reverse_splits" and a.old_rate and a.new_rate
    ]


async def asset_of(market: AlpacaMarketDataSource, symbol: str) -> dict[str, Any] | None:
    """Alpaca's asset by symbol: its list of inactive assets leaves delisted stocks out."""
    try:
        asset: dict[str, Any] = (await market.client.get(f"{ASSETS}/{symbol}")).json()
    except httpx.HTTPStatusError as error:
        if error.response.status_code != 404:
            raise
        return None  # Alpaca does not know the symbol
    return asset


async def capture(market: AlpacaMarketDataSource, now: datetime, folder: Path = FLAGS) -> str:
    """Save Alpaca's asset record of each stock with a reverse split around ``now`` (New York
    time), in a new file; outside 08:00 to 09:30 on a weekday it does nothing."""
    if now.weekday() > 4 or not time(8) <= now.time() < time(9, 30):
        return "no capture: it is not 08:00 to 09:30 on a New York weekday"
    out = folder / now.date().isoformat() / f"{now:%H%M}.json"
    if out.exists():
        return f"no capture: {out} exists"
    today = now.date()
    # the range is by process date, which is the ex-date for most and some days off for a few
    actions = await market.get_corporate_actions(
        today - timedelta(days=11), today + timedelta(days=7)
    )
    rows = []
    for symbol, ex, factor in sorted(set(reverse_splits(actions))):
        near = today - timedelta(days=4) <= ex <= today + timedelta(days=1)
        if near and factor >= FACTOR and symbol.isalpha():  # the report applies the rule later
            asset = await asset_of(market, symbol)
            # the whole record: a borrow field Alpaca renames is still in the file
            saved = {"missing": True} if asset is None else asset
            row = {"symbol": symbol, "ex_date": ex.isoformat(), "fetched": utc_now().isoformat()}
            rows.append(saved | row)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x") as file:  # never over a saved file; an empty one says "nothing to watch"
        json.dump(rows, file)
    return f"saved {out}: {len(rows)} stocks"


def saved_captures(folder: Path = FLAGS) -> Captures:
    captures: Captures = {}
    for file in folder.glob("*/*.json"):
        day = date.fromisoformat(file.parent.name)
        captures.setdefault(day, {})[file.stem] = json.loads(file.read_text())
    return captures


async def run(command: str) -> Any:
    market = market_source(get_settings())
    directory = NasdaqDirectorySource()
    now = utc_now().astimezone(NEW_YORK)
    try:
        if command == "capture":
            return await capture(market, now)
        funds = (await directory.get_directory()).etfs

        async def common(symbol: str) -> bool:
            asset = await asset_of(market, symbol)
            return asset is not None and common_stock(asset, funds)

        # the range is by process date, which can be some days before the ex-date
        actions = await market.get_corporate_actions(START - timedelta(days=7), now.date())
        report = await shadow(reverse_splits(actions), market, common, saved_captures(), now.date())
        return json.dumps(report, indent=2)
    finally:
        await market.client.close()
        await directory.client.close()


def plist() -> str:
    """A LaunchAgent that runs ``capture`` at minute 20 of every hour while logged in; the
    command itself keeps to its New York window, whatever the Mac's time zone."""
    log = ROOT / "artifacts/runtime/reverse-split-flags.log"
    arguments = "".join(
        f"<string>{part}</string>"
        for part in (sys.executable, "-m", "trials.reverse_split_short.shadow", "capture")
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key><array>{arguments}</array>
  <key>WorkingDirectory</key><string>{ROOT}</string>
  <key>StartCalendarInterval</key><dict><key>Minute</key><integer>20</integer></dict>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
"""


def install() -> None:
    target = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    (ROOT / "artifacts/runtime").mkdir(parents=True, exist_ok=True)
    target.write_text(plist())
    subprocess.run(["launchctl", "unload", str(target)], check=False, capture_output=True)
    subprocess.run(["launchctl", "load", str(target)], check=True)
    print(f"installed {target}")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "report"
    if command == "install":
        install()
    elif command in ("capture", "report"):
        print(asyncio.run(run(command)))
    else:
        sys.exit(f"unknown command: {command}")
