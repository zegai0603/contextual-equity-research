"""Forward trial of the IPO lock-up short. It sends no orders.

Fixed on 2026-12-18, before its first signal. Any change to the rule, the inputs or the marks
below ends this trial; the changed version is a new one with a new start.

IDEA: ``ipo-lockup-expiry-short`` (card.md beside this file) met every return mark on 2020-25
and failed its gate on the trade count. What no backtest can show is whether the stocks could
have been borrowed. This trial records the broker's flag each day and scores the rule forward.

RULE: an IPO is a company that files a 424B4 or 424B1 and whose name matches an Alpaca US
equity (not a warrant, unit or right) with its first daily bar from 7 days before to 4 days
after the filing. E is the first session on or after that bar's day plus 180 days. On the
session 40 sessions before E, from 2026-12-21, the stock is a signal if it has 61 bars, closed
at $5 or more and traded a median $10 million a day over its last 60 bars. The short sells at
that session's open and covers at the close of E (the last close if the bars end first), with
SPY of equal size held beside it. Every signal is scored; there are no slots. The flat 180 days
is used because the trial's prospectus reading cost trades and added no return.

INPUT: EDGAR's quarterly form index; Alpaca SIP daily bars, adjusted; Alpaca's asset list. The
``capture`` command saves each day's borrow flags, which Alpaca does not keep: a signal's flag
is the one saved on its entry day or the four days before, else unknown.

Added 2026-12-27, before any signal: ``capture`` also saves the list of easy-to-borrow symbols
and Alpaca's whole asset records (``assets/<day>.json.gz``), and the report counts the easy
signals whose symbol was in none of the day's lists (``easy_not_listed``). A symbol missing from
Alpaca's list still reads as easy, as before: no flag reading and no mark changed.

COSTS: sale 0.5% under the open, cover 0.5% over the close, 10 bps on four sides, a borrow fee
of 1% a year on each day's close.

LOOKS: 2027-12-20 and 2028-12-20, over the signals covered before each. Before the first the
report holds counts only.
PASS, at the first look with 20 signals the broker marked easy to borrow: their mean net slot
return (SPY less the stock) is 2% or more and over half are above zero. A pass is a reason to
ask for paper shorts, not proof. No short order goes to any account without the owner's word.

Cannot show: the borrow fee (the flag says only that a locate is not needed), fills, or a slot
limit. A price test on adjusted closes can differ from the raw close after a split.

Run from the repository root:
    uv run python -m trials.ipo_lockup_expiry_short.shadow            # the report
    uv run python -m trials.ipo_lockup_expiry_short.shadow capture    # save today's flags
    uv run python -m trials.ipo_lockup_expiry_short.shadow install    # capture every 4 hours
"""

from __future__ import annotations

import asyncio
import gzip
import json
import statistics
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from quant_research.adapters.alpaca import AlpacaMarketDataSource
from quant_research.adapters.sec import SecCompanyFactsSource
from quant_research.clock import utc_now
from quant_research.config import Settings, get_settings
from quant_research.services.market_calendar import NEW_YORK, is_us_equity_session
from quant_research.services.month_end_shadow import BarSource
from trials.ipo_quiet_period_runup.run import BAD_NAME, FORMS, MATCH_DAYS, key

START = date(2026, 12, 21)
LOOKS = (date(2027, 12, 20), date(2028, 12, 20))
LOCKUP_DAYS, BEFORE = 180, 40
SLIP, COST, FEE = 0.005, 0.001, 0.01
MIN_PRICE, MIN_DOLLARS, MIN_BARS = 5.0, 10e6, 61
MIN_EASY, MIN_MEAN = 20, 0.02
FILED_FROM = START - timedelta(days=LOCKUP_DAYS)  # an IPO filed earlier has its entry before START
ASSETS = "https://paper-api.alpaca.markets/v2/assets"
ROOT = Path(__file__).resolve().parents[2]
FLAGS = ROOT / "artifacts/shadows/ipo-lockup/flags"
RECORDS = FLAGS.parent / "assets"
LABEL = "dev.contextual.ipo-lockup-flags"

Bar = tuple[date, float, float, float]  # day, open, close, volume


def easy(asset: dict[str, Any]) -> bool:
    """Read ``borrow_status``, which replaced ``easy_to_borrow``, and the old flag without it."""
    if "borrow_status" in asset:
        return bool(asset["borrow_status"] == "easy_to_borrow")
    return bool(asset.get("easy_to_borrow"))


def flags_of(assets: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Each listed symbol under its reading; ``flag_at`` reads only the two exceptions."""
    if not any("borrow_status" in a or "easy_to_borrow" in a for a in assets):
        # without either field every shortable stock would be saved as hard to borrow
        raise ValueError("Alpaca's assets carry no borrow field")
    return {
        "none": sorted(a["symbol"] for a in assets if not a.get("shortable")),
        "hard": sorted(a["symbol"] for a in assets if a.get("shortable") and not easy(a)),
        "easy": sorted(a["symbol"] for a in assets if a.get("shortable") and easy(a)),
    }


def flag_at(flags: dict[date, dict[str, list[str]]], symbol: str, entry: date) -> str:
    for back in range(5):
        day = flags.get(entry - timedelta(days=back))
        if day is not None:
            return next((name for name in ("none", "hard") if symbol in day[name]), "easy")
    return "unknown"


def unlisted(flags: dict[date, dict[str, list[str]]], symbol: str, entry: date) -> bool:
    """Whether the day ``flag_at`` reads holds the symbol in no list, so "easy" is a guess.
    A day saved before the easy list was kept cannot tell and counts as listed."""
    day = next((flags[d] for b in range(5) if (d := entry - timedelta(days=b)) in flags), None)
    return day is not None and "easy" in day and not any(symbol in names for names in day.values())


def window(listed: date) -> tuple[date, date]:
    """The entry and event (cover) sessions of a stock whose first bar is on ``listed``."""
    days = (listed + timedelta(days=d) for d in range(LOCKUP_DAYS + 10))
    sessions = [day for day in days if is_us_equity_session(day)]
    event = next(i for i, day in enumerate(sessions) if day >= listed + timedelta(LOCKUP_DAYS))
    return sessions[event - BEFORE], sessions[event]


def liquidity(stock: list[Bar], entry: date) -> float | None:
    """The median dollar volume of the 60 bars before ``entry`` if those bars pass, else None."""
    before = [bar for bar in stock if bar[0] < entry]
    if len(before) < MIN_BARS or before[-1][2] < MIN_PRICE:
        return None
    dollars = statistics.median(bar[2] * bar[3] for bar in before[-60:])
    return dollars if dollars >= MIN_DOLLARS else None


def trade(stock: list[Bar], spy: dict[date, Bar], today: date) -> dict[str, Any] | None:
    """One IPO's signal from its bars (oldest first, from the first ever), or None."""
    entry, cover = window(stock[0][0])
    if not START <= entry < today:  # today's bar is unfinished until the close
        return None
    held = [bar for bar in stock if entry <= bar[0] <= cover]
    if not held or held[0][0] != entry or liquidity(stock, entry) is None:
        return None
    signal: dict[str, Any] = {"entry": entry, "cover": cover, "net": None}
    if cover < today:
        sale, bought = held[0][1] * (1 - SLIP), held[-1][2] * (1 + SLIP)
        stock_return = bought * (1 + COST) / (sale * (1 - COST)) - 1
        index = spy[held[-1][0]][2] * (1 - COST) / (spy[entry][1] * (1 + COST)) - 1
        borrow = FEE / 252 * sum(bar[2] for bar in held) / sale
        signal["net"] = index - stock_return - borrow
    return signal


async def ipo_bars(
    filings: list[tuple[str, date]], assets: list[dict[str, Any]], market: BarSource, today: date
) -> tuple[dict[str, list[Bar]], dict[date, Bar]]:
    """The bars of each matched IPO (oldest first) and SPY's bars by day.

    ``filings``: (company name, filed day) of each 424B4 and 424B1 since FILED_FROM.
    """
    by_name: dict[str, list[date]] = {}
    for company, day in filings:
        by_name.setdefault(key(company), []).append(day)
    filed: dict[str, list[date]] = {}  # symbol -> the filing days of a company of its name
    for asset in assets:
        name = str(asset.get("name") or "")
        listed = asset["symbol"].isalpha() and asset.get("exchange") != "OTC"  # no preferreds
        if listed and key(name) in by_name and not BAD_NAME.search(name.upper()):
            filed[asset["symbol"]] = by_name[key(name)]
    bars: dict[str, list[Bar]] = {}
    if filed:
        for bar in await market.get_bars(
            ["SPY", *sorted(filed)],
            # 40 days of earlier bars show a company that was already listed (a follow-on)
            datetime.combine(FILED_FROM - timedelta(days=40), time(), tzinfo=UTC),
            datetime.combine(today + timedelta(days=1), time(), tzinfo=UTC),
        ):
            day = bar.timestamp.astimezone(NEW_YORK).date()
            bars.setdefault(bar.ticker, []).append(
                (day, float(bar.open), float(bar.close), float(bar.volume))
            )
    spy = {bar[0]: bar for bar in bars.pop("SPY", [])}
    for stock in bars.values():
        stock.sort()
    matched = {
        symbol: stock
        for symbol, stock in bars.items()
        if any(MATCH_DAYS[0] <= (day - stock[0][0]).days <= MATCH_DAYS[1] for day in filed[symbol])
    }
    return matched, spy


async def shadow(
    filings: list[tuple[str, date]],
    assets: list[dict[str, Any]],
    market: BarSource,
    flags: dict[date, dict[str, list[str]]],
    today: date,
) -> dict[str, Any]:
    """``filings``: (company name, filed day) of each 424B4 and 424B1 since FILED_FROM."""
    matched, spy = await ipo_bars(filings, assets, market, today)
    signals = []
    for symbol, stock in matched.items():
        signal = trade(stock, spy, today)
        if signal:
            flag = flag_at(flags, symbol, signal["entry"])
            guess = flag == "easy" and unlisted(flags, symbol, signal["entry"])
            signals.append(signal | {"flag": flag, "unlisted": guess})
    groups = ("easy", "hard", "none", "unknown")
    report: dict[str, Any] = {
        "start": START.isoformat(),
        "flag_days_saved": sum(1 for day in flags if day >= START),
        "last_flags": max(flags).isoformat() if flags else None,
        "signals": {g: sum(s["flag"] == g for s in signals) for g in groups},
        "easy_not_listed": sum(s["unlisted"] for s in signals),
        "covered": sum(s["net"] is not None for s in signals),
        "return": f"not read before {LOOKS[0].isoformat()}",
    }
    for look in LOOKS:
        if look > today:
            break
        result: dict[str, Any] = {"look": look.isoformat()}
        for group in groups:
            nets = [
                s["net"]
                for s in signals
                if s["flag"] == group and s["net"] is not None and s["cover"] < look
            ]
            result[group] = {
                "signals": len(nets),
                "mean_percent": round(100 * statistics.fmean(nets), 2) if nets else None,
                "above_zero": sum(net > 0 for net in nets),
            }
        easy = result["easy"]
        enough = easy["signals"] >= MIN_EASY
        result["pass"] = enough and (
            easy["mean_percent"] >= 100 * MIN_MEAN and 2 * easy["above_zero"] > easy["signals"]
        )
        report["return"] = result
        if enough:  # the verdict is the first look with enough signals
            break
    return report


def saved_flags() -> dict[date, dict[str, list[str]]]:
    return {date.fromisoformat(f.stem): json.loads(f.read_text()) for f in FLAGS.glob("*.json")}


def market_source(settings: Settings) -> AlpacaMarketDataSource:
    if not (keys := settings.market_data_keys):
        raise ValueError("the lock-up shadow needs Alpaca credentials")
    return AlpacaMarketDataSource(*keys, feed="sip")


async def listed_assets(
    market: AlpacaMarketDataSource, statuses: tuple[str, ...] = ("active", "inactive")
) -> list[dict[str, Any]]:
    """Alpaca's US equities; a report also needs the stocks delisted since their signal."""
    assets: list[dict[str, Any]] = []
    for status in statuses:
        listing = {"asset_class": "us_equity", "status": status}
        assets += (await market.client.get(ASSETS, params=listing)).json()
    if not assets:  # an empty day would be saved as "every stock is easy to borrow"
        raise ValueError("Alpaca returned no assets")
    return assets


async def prospectuses(settings: Settings, today: date) -> list[tuple[str, date]]:
    """(company name, filed day) of each 424B4 and 424B1 filed since FILED_FROM."""
    if not settings.sec_user_agent:
        raise ValueError("the lock-up shadow needs SEC_USER_AGENT")
    sec = SecCompanyFactsSource(settings.sec_user_agent)
    filings: list[tuple[str, date]] = []
    try:
        year, quarter = FILED_FROM.year, (FILED_FROM.month - 1) // 3 + 1
        while (year, quarter) <= (today.year, (today.month - 1) // 3 + 1):
            # no form filter: a quarter's first days hold no prospectus, which the call refuses
            rows = await sec.get_quarterly_filing_index(year, quarter)
            filings += [
                (row.company_name, row.filed_date)
                for row in rows
                if row.form in FORMS and row.filed_date >= FILED_FROM
            ]
            year, quarter = (year, quarter + 1) if quarter < 4 else (year + 1, 1)
    finally:
        await sec.client.close()
    return filings


async def run(command: str) -> dict[str, Any]:
    settings = get_settings()
    market = market_source(settings)
    today = utc_now().astimezone(NEW_YORK).date()
    try:
        assets = await (
            listed_assets(market, ("active",)) if command == "capture" else listed_assets(market)
        )
        if command == "capture":
            out = FLAGS / f"{today.isoformat()}.json"
            if not out.exists():  # the first run of the New York day is the one kept
                flags = flags_of(assets)  # raises, saving nothing, without a borrow field
                FLAGS.mkdir(parents=True, exist_ok=True)
                out.write_text(json.dumps(flags))
                RECORDS.mkdir(parents=True, exist_ok=True)
                # after the flags, which are scored; Alpaca keeps no history of these records
                with gzip.open(RECORDS / f"{today.isoformat()}.json.gz", "wt") as file:
                    json.dump(assets, file)
            return {"saved": out.name, "assets": len(assets)}
        filings = await prospectuses(settings, today)
        return await shadow(filings, assets, market, saved_flags(), today)
    finally:
        await market.client.close()


def install(
    module: str = "trials.ipo_lockup_expiry_short.shadow",
    command: str = "capture",
    label: str = LABEL,
    every: int = 14400,
) -> None:
    """A LaunchAgent that runs ``command`` every ``every`` seconds while logged in."""
    log = ROOT / f"artifacts/runtime/{label.removeprefix('dev.contextual.')}.log"
    arguments = "".join(
        f"<string>{part}</string>" for part in (sys.executable, "-m", module, command)
    )
    target = Path.home() / "Library/LaunchAgents" / f"{label}.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>{arguments}</array>
  <key>WorkingDirectory</key><string>{ROOT}</string>
  <key>StartInterval</key><integer>{every}</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
""")
    subprocess.run(["launchctl", "unload", str(target)], check=False, capture_output=True)
    subprocess.run(["launchctl", "load", str(target)], check=True)
    print(f"installed {target}")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "report"
    if command == "install":
        install()
    elif command in ("capture", "report"):
        print(json.dumps(asyncio.run(run(command)), indent=2))
    else:
        sys.exit(f"unknown command: {command}")
