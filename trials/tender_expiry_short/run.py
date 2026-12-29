"""tender_expiry_short: sell short a liquid common stock at the open of the first session after the
expiry date printed in its own tender offer document, paired with an equal purchase of SPY, and
cover at the close five sessions later.

The rule, its two tuning variants, the selection rule, the checks, the tuning gate and the pass
mark are fixed in ``card.md`` (written 2026-12-23 before any run); this script implements that card
and nothing else. Backtest only: no short order goes to any account.

The engine is that of ``trials/acquirer_s4_registration_short/run.py`` as the reverse-split card
uses it: the limit sale, SPY pair, slots, half-account limit, bars-end rule, placebo accounts, fee
figures and trimmed comparison are its functions (or ``trials/dividend_cut_short``'s); the
selection rule and gate are ``trials/private_placement_notice_short``'s. Written here is what
differs: the event (the offer list, read by ``offers`` alone), the tests on it, the placebo's
exclusion, the reports, the marks and the seed.

Rule (default): an offer with a cash price and a ticker, not in another currency, whose ticker has
a common stock's bar on r (the last session on or before the expiry date), its close before the
filing day 0.5 x low to 1.5 x high, $5 or more, 61 bars, $10 million a day over 60 bars, no price
test. Next session: a sell-short limit at 0.97 x the last close for 5% of the account, ten slots,
open shorts at most half the account, one short a company, each paired with SPY; cover at the close
5 sessions later. 10 bps a side on both legs, the sale 0.3% to 0.7% under the open and the cover
the same over the close, a borrow fee of 1% a year. $15,000, whole shares, no stop. Variants: hold
5 (default), 10.

Pass mark: 2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over
SPY > 0; beats 90% of 200 placebo accounts of same-day shorts in liquid common stocks with no
tender offer of their own, matched on 60-session return and volatility fifths = pass, 70% = shadow
candidate; needs 22+ trades, mean all-signal net slot return (SPY less the stock) >= 1% an event
and above its matched placebo shorts, above the placebo median with the best three trades removed
from both, and account excess > 0 at a 5% borrow fee.

Tuning gate: the chosen variant on 2016-19 at a 1% borrow fee must have account excess > 0, beat
70% of its 200 placebo accounts and have a mean all-signal net slot return > 0, or the trial ends
in tuning and 2020-25 is never read.

As in the engine, a short still open on the window's last day is closed there in the account, but
has no net slot return and is counted apart.

    uv run python -m trials.tender_expiry_short.run checks   (writes checks.md; reads no return)
    uv run python -m trials.tender_expiry_short.run tune
    uv run python -m trials.tender_expiry_short.run judge
"""

from __future__ import annotations

import csv
import gzip
import html
import json
import random
import re
import runpy
import sys
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from math import floor
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common
from trials.acquirer_s4_registration_short import run as eng
from trials.dividend_cut_short.run import (
    BEST,
    Signal,  # its ``cut`` holds this trial's row of the offer list
    alone,
    ended_note,
    placebo_pools,
    ranked,
    summary,
    trimmed_comparison,
)
from trials.first_13g_infrequent_filer.run import _carry, _epoch, fifth
from trials.insider_cluster_thin.run import _window, _worst_drop, repair_factors
from trials.private_placement_notice_short.run import choose, gate

NAME = "tender-expiry-short"
OUT = common.OUT / "tender_expiry_short"
TENDER = Path("/data/contextual/artifacts/alpha-2026-11-10/tender")
QUESTION = (
    "Does selling a liquid common stock short at the open of the first session after the expiry "
    "date printed in its own tender offer document, paired with an equal purchase of SPY, and "
    "covering at the close five sessions later, earn more than SPY alone and more than the same "
    "short in random liquid common stocks of the same recent return and volatility over the same "
    "days, after trading costs and a borrow fee, on a $15,000 account? Backtest only; no short "
    "order goes to any account."
)
PASS_MARK = (
    "2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY > "
    "0; beats 90% of 200 placebo accounts of same-day shorts in liquid common stocks with no "
    "tender offer of their own, matched on 60-session return and volatility fifths = pass, 70% = "
    "shadow candidate; needs 22+ trades, mean all-signal net slot return (SPY less the stock) >= "
    "1% an event and above its matched placebo shorts, above the placebo median with the best "
    "three trades removed from both, and account excess > 0 at a 5% borrow fee"
)
MAX_VARIANTS = 2
VARIANTS = {1: 5, 2: 10}  # the hold in sessions; nothing else varies
MIN_TUNE_TRADES, MIN_JUDGE_TRADES = 13, 22
MIN_NET = 0.01  # the absolute mark: mean net slot return an event
SEED = 2026122318
CARD_SIGNALS = 28  # the card's count on 2016-19; more than 2 away means a different rule

PARSE = (0.5, 1.5)  # the close before the filing day: from 0.5 x low to 1.5 x high
QUIET = 60  # sessions after an offer's day 0 before its stock may be a placebo
PATH = 10  # sessions after n in the reported path
FEE, BUMPS = eng.FEE, eng.BUMPS
FEES = (0.0, 0.01, 0.05, 0.10, 0.25)
FOREIGN, PARSE_TEST = "priced in another currency", "check of the parse"
PRICE_TEST = "price test in force"
MISSING_DIVIDENDS = ("2016-03-18", "2018-06-15")  # of the SPY file

EXTENDED = re.compile(  # the card's pattern; "unless the offer is extended" does not match
    r"extending the (?:expiration|offer|tender offer)"
    r"|extension of the (?:expiration|offer|tender offer)"
    r"|(?:has|have|had|is|are) (?:been )?extend(?:ed|ing) (?:the|its|their|until|to)\b"
    r"|(?:has|have|had) been extended|announced (?:an|the) extension"
    r"|extended the (?:expiration|offer|tender offer)",
    re.IGNORECASE,
)
DAY = re.compile(
    r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},\s+\d{4}",
    re.IGNORECASE,
)


def variant(number: int) -> dict[str, Any]:
    return {"hold": VARIANTS[number]} | eng.PARAMS


@dataclass
class Market(eng.Market):
    """The engine's grid with one row per security."""

    rows: list[dict[str, Any]] = field(default_factory=list)  # offers, with the first test failed


def offers(trial: Trial) -> list[dict[str, Any]]:
    """The only read of the offer list. A row with no expiry date, or whose day 0 (the first
    session after that date) is not on or before the visible end, goes before anything else."""
    dates, end = common.benchmark(trial)["date"].to_list(), trial.visible_end.isoformat()
    kept = []
    for line in (TENDER / "offers.jsonl").read_text().splitlines():
        row = json.loads(line)
        if row["expiry"] and row["expiry"] < dates[-1]:
            row["n"] = bisect_right(dates, row["expiry"])
            row["r"], row["day0"] = row["n"] - 1, dates[row["n"]]
            kept.append(row)
    assert all(row["day0"] <= end and row["expiry"] <= end for row in kept), "after the visible end"
    return sorted(kept, key=lambda row: (row["day0"], row["day"], row["accession"]))


def _text(path: Path) -> str:
    raw = gzip.decompress(path.read_bytes())[:600_000].decode("latin-1")
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw)))


def later_date(text: str, expiry: str) -> str | None:
    """The new date of an extension: in the 300 characters after the card's wording, a date later
    than the original expiry and not after the end of the next calendar year."""
    for found in EXTENDED.finditer(text):
        for day in DAY.findall(text[found.end() : found.end() + 300]):
            try:
                new = datetime.strptime(re.sub(r"\s+", " ", day), "%B %d, %Y").date().isoformat()
            except ValueError:  # "February 30, 2018"
                continue
            if expiry < new <= f"{int(expiry[:4]) + 1}-12-31":
                return new
    return None


def extension(row: dict[str, Any], trail: dict[str, Any]) -> tuple[str, str]:
    """The card's group (extended, not extended, unknown) of an offer, and what shows it."""
    if row["accession"] not in trail:
        return "unknown", ""
    for day, accession, form in trail[row["accession"]]:
        path = TENDER / "amend" / f"{accession}.gz"
        if form == "SC TO-I/A" and day <= row["day0"] and path.exists():
            new = later_date(_text(path), row["expiry"])
            if new:
                return "extended", f"{day} to {new}"
    return "not extended", ""


def failed(row: dict[str, Any]) -> str | None:
    """The first of the card's tests that an offer with its stock's measures fails. Test 8 (a next
    session exists) is met by every row ``offers`` returns."""
    if row["low"] is None:
        return "no cash price read"
    if row["ticker"] is None:
        return "no ticker read"
    if row["foreign"]:
        return FOREIGN
    if row["security"] is None:
        return "no bar under the ticker on r"
    if row["kind"] != "common":
        return "not a common stock"
    before = row["before_filing"]
    if before is None or not PARSE[0] * row["low"] <= before <= PARSE[1] * row["high"]:
        return PARSE_TEST
    if row["raw_close"] < eng.MIN_PRICE:
        return "under $5"
    if row["nbar"] <= eng.BARS:
        return "under 61 bars"
    if not (row["dv"] or 0.0) >= eng.MIN_DV:
        return "under $10 million a day"
    return PRICE_TEST if row["price_test"] else None


def measures(bars: pl.DataFrame) -> pl.DataFrame:
    """Per-bar measures, each window by security, never by symbol, and ending at the bar itself."""
    s = "security"
    before = pl.col("close").shift(1).over(s)
    return (
        bars.sort(s, "date")
        .with_columns(
            nbar=pl.col("date").cum_count().over(s),
            dv=(pl.col("raw_close") * pl.col("volume")).rolling_median(eng.BARS).over(s),
            p60=pl.col("close") / pl.col("close").shift(eng.BARS).over(s) - 1,
            change=pl.col("close") / before - 1,
            price_test=(pl.col("low") / before - 1 <= eng.PRICE_TEST).fill_null(False),
        )
        .with_columns(v60=pl.col("change").rolling_std(eng.BARS).over(s))
    )


def load(trial: Trial) -> Market:
    bench = common.benchmark(trial)
    dates = bench["date"].to_list()
    raw = common.bars(trial)
    fixed, repairs, factor_steps_left = repair_factors(raw)
    if not set(raw["date"].unique()) <= set(dates):
        raise ValueError("a stock bar falls on a day SPY did not trade")
    # securities(): only kind and name are read (first, last and bars describe the future)
    kinds = common.securities().select("security", "kind", "name")
    frame = measures(fixed.join(kinds, on="security", how="left"))
    assert len(raw) == len(frame), "a join changed the rows"
    # No window crosses from one company to the next under a ticker: every security starts anew.
    young = frame.filter(pl.col("nbar") < eng.BARS)
    assert young["dv"].is_null().all() and young["p60"].is_null().all()
    assert young["v60"].is_null().all()
    assert frame.filter(pl.col("nbar") == 1)["change"].is_null().all()

    names = frame.group_by("security", maintain_order=True).agg(
        pl.col("symbol").first(), n=pl.col("symbol").n_unique()
    )
    assert names["n"].max() == 1, "a security with two tickers"
    index = {security: i for i, security in enumerate(names["security"])}
    si = frame["security"].replace_strict(index, return_dtype=pl.Int64).to_numpy()
    at = {day: i for i, day in enumerate(dates)}
    ti = frame["date"].replace_strict(at, return_dtype=pl.Int64).to_numpy()
    shape = (len(names), len(dates))

    def dense(column: str) -> np.ndarray:
        out = np.full(shape, np.nan)
        out[si, ti] = frame[column].to_numpy()
        return out

    def flags(values: pl.Series) -> np.ndarray:
        out = np.zeros(shape, dtype=bool)
        out[si, ti] = values.to_numpy()
        return out

    c, rc = dense("close"), dense("raw_close")
    has, lc, run = _carry(c)
    pool = flags(
        frame.select(
            (
                (pl.col("kind") == "common")
                & (pl.col("raw_close") >= eng.MIN_PRICE)
                & (pl.col("nbar") > eng.BARS)
                & (pl.col("dv") >= eng.MIN_DV)
                & ~pl.col("price_test")
                & pl.col("p60").is_not_null()
                & pl.col("v60").is_not_null()
            ).fill_null(False)
        ).to_series()
    )

    rows = offers(trial)
    trail = json.loads((TENDER / "amendments.json").read_text())  # looked up for ``rows`` only
    columns = ("security", "kind", "name", "raw_close", "nbar", "dv", "p60", "v60", "price_test")
    wanted = {(row["ticker"], dates[row["r"]]) for row in rows if row["ticker"] and row["r"] >= 0}
    on_r = {
        (bar["symbol"], bar["date"]): bar
        for bar in frame.filter(pl.col("symbol").is_in({t for t, _ in wanted}))
        .select("symbol", "date", *columns)
        .iter_rows(named=True)
        if (bar["symbol"], bar["date"]) in wanted
    }
    seen: set[tuple[int, int]] = set()
    for row in rows:
        bar = on_r.get((row["ticker"], dates[row["r"]])) if row["r"] >= 0 else None
        row["company"] = row.pop("name")  # the document's; ``name`` is the price file's
        row |= {column: bar and bar[column] for column in columns}
        row["before_filing"] = row["low_r"] = row["high_r"] = None
        if bar is not None:
            s, r = index[bar["security"]], row["r"]
            row["sym"] = s
            filing = bisect_left(dates, row["day"])  # the first session on or after the filing day
            earlier = np.flatnonzero(has[s, :filing])
            if len(earlier):
                b = int(earlier[-1])
                row["before_filing"] = float(rc[s, b])
                if row["low"] is not None:  # the range in the share units of r
                    units = float(rc[s, r] / c[s, r] / (rc[s, b] / c[s, b]))
                    row["low_r"], row["high_r"] = row["low"] * units, row["high"] * units
            # no placebo from the filing day until its day 0 is over 60 sessions before n
            pool[s, filing : row["n"] + QUIET] = False
        row["failed"] = failed(row)
        if row["failed"] is None:
            if (row["sym"], row["n"]) in seen:  # rows of one day 0 are in the order of filing
                row["failed"] = "same stock and day 0 as an earlier filing"
            seen.add((row["sym"], row["n"]))
            row["above"] = row["raw_close"] > row["high_r"]
            row["dutch"] = row["low"] < row["high"]
            row["extension"], row["extension_note"] = extension(row, trail)

    newest = {
        "bars": frame["date"].max(),
        "SPY": dates[-1],
        "offers (day 0)": max(row["day0"] for row in rows),
    }
    return Market(
        dates=dates,
        days=np.array([_epoch(day) for day in dates]),
        symbols=names["symbol"].to_list(),
        o=dense("open"),
        h=dense("high"),
        c=c,
        rc=rc,
        v=dense("volume"),
        has=has,
        lc=lc,
        run=run,
        dv=dense("dv"),
        p60=dense("p60"),
        v60=dense("v60"),
        price_test=flags(frame["price_test"]),
        pool=pool,
        bank=np.zeros(0, dtype=bool),  # this and the next blanks: the S-4 card's, not used here
        spy_o=bench["open"].to_numpy(),
        spy_c=bench["close"].to_numpy(),
        events=[],
        funnel={},
        notes={
            "newest": newest,
            "tickers of more than one security": int(
                (names["symbol"].value_counts()["count"] > 1).sum()
            ),
        },
        structure={},
        names={},
        newest=max(newest.values()),
        repairs=repairs,
        factor_steps_left=factor_steps_left,
        reach_mismatch=0,
        rows=rows,
    )


def in_window(m: Market, start: int, end: int) -> list[dict[str, Any]]:
    """An offer belongs to the window that holds its day 0."""
    return [row for row in m.rows if start <= row["n"] <= end]


def funnel(m: Market, start: int, end: int) -> dict[str, int]:
    found = in_window(m, start, end)
    dropped = Counter(row["failed"] for row in found if row["failed"])
    return {
        "offers with an expiry date": len(found),
        **{f"- {name}": count for name, count in dropped.most_common()},
        "signals": sum(row["failed"] is None for row in found),
    }


def signals(m: Market, start: int, end: int) -> list[Signal]:
    """The window's signals in the order of entry session and symbol, each with its fill distance
    drawn in that order. ``base_order`` puts them in trading order."""
    rng, out = random.Random(SEED), []
    kept = [row for row in in_window(m, start, end) if row["failed"] is None]
    for row in sorted(kept, key=lambda row: (row["n"], row["ticker"])):
        _, _, _, p, v = m.cells(row["r"])
        q, vq, u = int(fifth(p, row["p60"])), int(fifth(v, row["v60"])), rng.uniform(*eng.U_RANGE)
        out.append(
            Signal(
                row["r"],
                row["sym"],
                row["expiry"],
                u,
                q,
                vq,
                row,
                row["company"],
                accessions=(row["accession"],),
            )
        )
    return out


def base_order(m: Market, start: int, end: int) -> list[Signal]:
    sigs, rng = signals(m, start, end), random.Random(SEED)
    return ranked(sigs, [rng.random() for _ in sigs])


def price_test_drops(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """The signals only the price test dropped, traded alone as if the short had been possible,
    at the middle fill distance. Reported only."""
    u = sum(eng.U_RANGE) / 2
    sigs = [
        Signal(row["r"], row["sym"], row["expiry"], u, 0, 0, row, row["company"])
        for row in in_window(m, start, end)
        if row["failed"] == PRICE_TEST
    ]
    nets = {}
    for sh in alone(m, sigs, hold, end):
        a, b, _ = eng.slot_return(m, sh)
        nets[f"{m.symbols[sh.sym]} {m.dates[sh.n]}"] = a - b * FEE
    return {
        "names": [f"{m.symbols[g.sym]} {m.dates[g.r + 1]}" for g in sigs],
        "net_slot_returns": nets,
        "mean": float(np.mean(list(nets.values()))) if nets else None,
    }


def stock_path(m: Market, sigs: list[Signal], end: int) -> dict[str, Any]:
    """The stock less SPY, before costs: from the close of r to the open of n (the gap the rule
    does not get), then from the open of n to each close through n + 10."""
    legs: dict[str, list[float]] = {"close of r to open of n": []}
    for g in sigs:
        s, r, n = g.sym, g.r, g.r + 1
        if not m.has[s, n]:
            continue
        legs["close of r to open of n"].append(
            m.o[s, n] / m.c[s, r] - m.spy_o[n] / m.spy_c[r]  # the two -1 cancel
        )
        for k in range(PATH + 1):
            if n + k <= end:
                legs.setdefault(f"open of n to close of n+{k}", []).append(
                    m.lc[s, n + k] / m.o[s, n] - m.spy_c[n + k] / m.spy_o[n]
                )
    return {
        name: {"n": len(x), "mean": float(np.mean(x)), "median": float(np.median(x))}
        for name, x in legs.items()
        if x
    }


def evaluate(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """One hold: the base account, its 200 placebo accounts, the all-signals table and
    everything the card reports beside them."""
    sigs = base_order(m, start, end)
    pools, fallback = placebo_pools(m, sigs)
    base = eng.run_account(m, sigs, hold, start, end, curve=True)
    placebo = eng.placebo_accounts(m, sigs, hold, start, end, pools)
    table = eng.signal_table(m, sigs, hold, end, pools)
    net = table.net()
    filled = ~np.isnan(net)
    sold = np.array([eng.sell(m, g.sym, g.r, 1, g.u)[0] > 0 for g in sigs], dtype=bool)

    def where(test: Any) -> np.ndarray:
        return np.array([test(g.cut) for g in sigs], dtype=bool)

    entry_year = np.array([month[:4] for month in table.month], dtype=str)
    everyone = np.ones(len(sigs), dtype=bool)
    dutch, above = where(lambda row: row["dutch"]), where(lambda row: row["above"])
    extended = where(lambda row: row["extension"] == "extended")
    unknown = where(lambda row: row["extension"] == "unknown")
    groups = {
        "all": everyone,
        "dutch_auction": dutch,
        "fixed_price": ~dutch,
        "extended": extended,
        "not_extended": ~extended & ~unknown,
        "extension_unknown": unknown,
        "above_the_top": above,
        "not_above_the_top": ~above,
    }
    placed, taken = np.zeros((2, len(sigs)), dtype=bool)
    placed[[sh.i for sh in base["shorts"]]] = True  # shorted, and of those covered in the window
    taken[[sh.i for sh in base["shorts"] if sh.x is not None]] = True

    def tables(keep: np.ndarray) -> dict[str, Any]:
        by_year = {}
        for year in sorted(set(entry_year.tolist())):
            inside = entry_year == year
            by_year[year] = {
                "signals": int(inside.sum()),
                "trades": int((placed & inside).sum()),
                "skipped": int((~placed & inside).sum()),
                **summary(table, keep & inside),
            }
        means = [row["mean"] for row in by_year.values() if row["n"]]
        return {
            **{name: summary(table, keep & group) for name, group in groups.items()},
            "by_entry_year": by_year,
            "mean_of_yearly_means": float(np.mean(means)) if means else 0.0,
        }

    def account_of(keep: np.ndarray) -> dict[str, Any]:
        """The account and its placebos without some of the signals (an attack, not a rule)."""
        some = [i for i in range(len(sigs)) if keep[i]]
        few, theirs = [sigs[i] for i in some], [pools[i] for i in some]
        own = eng.run_account(m, few, hold, start, end)
        others = eng.placebo_accounts(m, few, hold, start, end, theirs)
        return {
            "trades": own["trades"],
            "excess": own["excess"],
            "placebo_share": float(np.mean(others < own["excess"])),
            "all_signals": summary(table, keep),
        }

    slot = np.sort(net[taken])
    dollars = [  # the stock leg alone, in dollars
        sh.value * (1 - COST_PER_SIDE) - sh.shares * sh.cover * sh.ratio * (1 + COST_PER_SIDE)
        for sh in base["shorts"]
        if sh.x is not None
    ]
    by_fee = {f: eng.run_account(m, sigs, hold, start, end, fee=f)["excess"] for f in FEES}
    mean_a, mean_b = float(table.a[filled].mean()), float(table.b[filled].mean())
    attacks = {}
    for bump in BUMPS:
        own = eng.run_account(m, sigs, hold, start, end, bump=bump)
        others = eng.placebo_accounts(m, sigs, hold, start, end, pools, bump=bump)
        attacks[f"+{bump:.0%}"] = {
            "excess": own["excess"],
            "placebo_share": float(np.mean(others < own["excess"])),
            "placebo_excess_median": float(np.median(others)),
            "all_signals_mean": summary(eng.signal_table(m, sigs, hold, end, pools, bump)).get(
                "mean"
            ),
        }
    return {
        "hold": hold,
        "params": {"hold": hold} | eng.PARAMS,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "signals": len(sigs),
        **eng._numbers(base),
        "placebo_share": float(np.mean(placebo < base["excess"])),
        "placebo_excess_median": float(np.median(placebo)),
        "placebo_fallback_signals": fallback,
        "placebo_pool_sizes": {
            "smallest": min(map(len, pools)),
            "median": float(np.median([len(pool) for pool in pools])),
        },
        "price_test_drops": price_test_drops(m, hold, start, end),
        "account_trades": {
            **tables(taken),
            "worst_slot": float(slot[0]) if len(slot) else 0.0,
            "mean_of_worst_3": float(slot[:3].mean()) if len(slot) else 0.0,
            "largest_stock_leg_loss_dollars": float(min(dollars, default=0.0)),
            "open_across_a_missing_spy_dividend": {
                day: [
                    m.symbols[sh.sym]
                    for sh in base["shorts"]
                    if sh.n < bisect_left(m.dates, day) <= (end if sh.x is None else sh.x)
                ]
                for day in MISSING_DIVIDENDS
            },
            "bars_ended": [ended_note(m, sigs, sh) for sh in base["shorts"] if sh.ended],
        },
        "all_signals": {
            **tables(everyone),
            "unfilled": int((~sold).sum()),
            "cover_after_the_window": int(sold.sum() - filled.sum()),
        },
        "stock_less_spy_path": stock_path(m, sigs, end),
        "without_best_trades": trimmed_comparison(table),
        "without_extended_offers": account_of(~extended),
        "without_extended_or_unknown_offers": account_of(~extended & ~unknown),
        "borrow_fee": {
            "account_excess_by_fee": {f"{f:.0%}": by_fee[f] for f in FEES},
            "all_signals_mean_by_fee": {f"{f:.0%}": mean_a - mean_b * f for f in FEES},
            "break_even_all_signals": mean_a / mean_b,
            "break_even_account": eng._zero_fee(by_fee),
        },
        "bars_end_cover": attacks,
        "worst_drop": _worst_drop(base["curve"]),
        "spy_worst_drop": _worst_drop(base["benchmark_curve"]),
        "placebo_excess": placebo.tolist(),
    }


def marks(row: dict[str, Any]) -> dict[str, bool]:
    """The card's ``extra_ok`` conditions (the judged window's; in tuning they are reported)."""
    everything = row["all_signals"]["all"]
    return {
        "22+ trades": row["trades"] >= MIN_JUDGE_TRADES,
        "mean all-signal net slot return >= 1%": everything.get("mean", 0.0) >= MIN_NET,
        "mean matched excess > 0": everything.get("mean_matched_excess", 0.0) > 0,
        "above the placebo median without the best three": row["without_best_trades"]["ok"],
        "account excess > 0 at a 5% borrow fee": bool(
            row["borrow_fee"]["account_excess_by_fee"]["5%"] > 0
        ),
    }


def readings_disagree(row: dict[str, Any]) -> bool:
    """The benchmark's few dollars under one SPY share stay idle while the account's get invested.
    True when the excess is above zero on one reading (that one, or SPY's price alone) only."""
    return bool((row["excess"] > 0) != (row["excess_over_spy_price"] > 0))


def eligible(row: dict[str, Any]) -> bool:
    return row["trades"] >= MIN_TUNE_TRADES and row["all_signals"]["all"].get("mean", 0.0) > 0


def details(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """The by-year table, the paired histories and the trade list of the chosen variant."""
    sigs = base_order(m, start, end)
    base = eng.run_account(m, sigs, hold, start, end, curve=True)
    curve, bench = base["curve"], base["benchmark_curve"]
    by_year = []
    for year in sorted({day[:4] for day in m.dates[start : end + 1]}):
        inside = [t - start for t in range(start, end + 1) if m.dates[t][:4] == year]
        first, last = max(inside[0] - 1, 0), inside[-1]
        account, index = curve[last] / curve[first] - 1, bench[last] / bench[first] - 1
        by_year.append(
            {
                "year": year,
                "account": float(account),
                "spy": float(index),
                "excess": float(account - index),
                "trades_entered": sum(m.dates[sh.n][:4] == year for sh in base["shorts"]),
            }
        )

    paired, plain = [], signals(m, start, end)
    for seed in eng.PAIRED_SEEDS:
        rng = np.random.default_rng(seed)
        us = rng.uniform(*eng.U_RANGE, len(plain))
        missed = rng.random(len(plain)) < eng.MISSED
        ranks = rng.random(len(plain))
        kept = [i for i in range(len(plain)) if not missed[i]]
        drawn = ranked([plain[i]._replace(u=float(us[i])) for i in kept], ranks[kept])
        pools, _ = placebo_pools(m, drawn)
        rule = eng.run_account(m, drawn, hold, start, end)["excess"]
        other = eng.run_account(
            m, drawn, hold, start, end, pools=pools, draws=rng.random(len(drawn))
        )["excess"]
        paired.append({"seed": seed, "excess": rule, "placebo_excess": other})
    excess = [row["excess"] for row in paired]

    trades = []
    for sh in base["shorts"]:
        row, offer = eng._trade_row(m, sigs, sh, end), sigs[sh.i].cut
        for name in ("company_number", "days_since_first_425"):  # the S-4 card's
            del row[name]
        row["signal_time"] = (
            "the close of the reference session, the last one on or before the expiry date "
            "(signal_day) printed in the offer document: tradable the next session"
        )
        columns = ("day", "low", "high", "before_filing", "raw_close", "dv", "dutch", "above")
        row |= {k: offer[k] for k in (*columns, "extension", "extension_note")}
        trades.append(row)
    # A spin-off reads as a fall, a false gain for a short: listed for every filled signal, with
    # the mean without those signals.
    singles = [(sh, eng._moves(m, sh, end)) for sh in alone(m, sigs, hold, end)]
    legs = [eng.slot_return(m, sh) for sh, moves in singles if moves.min() > eng.BIG_FALL]
    return {
        "by_year": by_year,
        "paired_histories": {
            "draw": "u uniform on 0.3% to 0.7% a trade, a random 10% of signals missed and the "
            "ranks of same-session signals, numpy default_rng(seed), seeds 0 to 39; the placebo "
            "history shares all three",
            "median_excess": median(excess),
            "worst_excess": min(excess),
            "share_ahead_of_spy": sum(x > 0 for x in excess) / len(excess),
            "share_ahead_of_paired_placebo": sum(
                row["excess"] > row["placebo_excess"] for row in paired
            )
            / len(paired),
            "histories": paired,
        },
        "one_day_falls_of_20pct_or_more": [
            f"{row['symbol']} {row['company']} {row['largest_day_fall']:+.1%}"
            for row in trades
            if row["largest_day_fall"] <= eng.BIG_FALL
        ],
        "all_signals_one_day_falls_of_20pct_or_more": [
            f"{m.symbols[sh.sym]} {m.dates[sh.r + 1 + int(moves.argmin())]} {moves.min():+.1%}"
            for sh, moves in singles
            if moves.min() <= eng.BIG_FALL
        ],
        "all_signals_mean_without_those_falls": float(np.mean([a - b * FEE for a, b, _ in legs]))
        if legs
        else None,
        "all_signals_bars_ended": [ended_note(m, sigs, sh) for sh, _ in singles if sh.ended],
        "trade_list": trades,
    }


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def selfcheck() -> None:
    """The engine's own checks (a flat slot loses exactly its costs, a stock up 10% loses 10%
    more, the fills, the bars-end cover), then the tests on an offer and the extension pattern."""
    eng.selfcheck()
    good = {"low": 98.0, "high": 108.0, "ticker": "X", "foreign": False, "security": "X#0"}
    good |= {"kind": "common", "before_filing": 103.0, "raw_close": 55.0, "nbar": 61}
    good |= {"dv": 1e7, "price_test": False}
    assert failed(good) is None
    for change, reason in (
        ({"low": None}, "no cash price read"),
        ({"before_filing": 48.9}, PARSE_TEST),
        ({"before_filing": 162.1}, PARSE_TEST),
        ({"before_filing": None}, PARSE_TEST),
        ({"raw_close": 4.99}, "under $5"),
        ({"nbar": 60}, "under 61 bars"),
        ({"dv": None}, "under $10 million a day"),
        ({"price_test": True}, PRICE_TEST),
    ):
        assert failed(good | change) == reason, change
    moved = "The Company has extended the expiration date from May 16, 2018 to May 24, 2018."
    assert later_date(moved, "2018-05-16") == "2018-05-24"
    assert later_date(moved, "2018-05-24") is None and later_date(moved, "2016-05-16") is None
    assert later_date("unless the Offer is extended, on May 24, 2018", "2018-05-16") is None


def _describe(row: dict[str, Any]) -> str:
    before = "none" if row["before_filing"] is None else f"{row['before_filing']:.2f}"
    return (
        f"{row['day0']} {row['ticker']:<6} {row['company'][:32]:<32} | {(row['name'] or '')[:44]}"
        f" filed {row['day']} expiry {row['expiry']} range {row['low']:g}-{row['high']:g} close "
        f"before filing {before}, on r {row['raw_close'] or 0:.2f} dv60 "
        f"${(row['dv'] or 0) / 1e6:.0f}m {'dutch' if row['low'] < row['high'] else 'fixed'} other "
        f"{row['other']} priority {row['priority']}"
    )


def _grouped(row: dict[str, Any]) -> str:
    note = f" ({row['extension_note']})" if row["extension_note"] else ""
    return f"{row['extension']}{note}{', above the top' if row['above'] else ''}"


def checks(trial: Trial) -> None:
    """The card's checks before tuning: counts, names, documents and fills; no return is read."""
    lines = ["# tender_expiry_short: checks before tuning", "", "No return is read here.", ""]
    m = load(trial)
    start, end = _window(m, date(2016, 1, 1), trial.visible_end)
    sigs, order = signals(m, start, end), base_order(m, start, end)
    lines += ["## 1. Counts", ""]
    lines += [f"- {k}: {v}" for k, v in funnel(m, start, end).items()]
    by_year = eng._by_year(m.dates[g.r + 1][:4] for g in sigs)
    lines.append(f"- signals by year {by_year} (card: 5, 5, 9, 9), {len({g.sym for g in sigs})}")
    lines[-1] += " companies (22)"
    sold: dict[tuple[int, int], int] = {}  # the account's shares, by session r and stock
    for hold in VARIANTS.values():
        out = eng.run_account(m, order, hold, start, end)
        sold = {(sh.r, sh.sym): sh.shares for sh in out["shorts"]}
        lines.append(
            f"- hold {hold}: orders {out['orders']}, filled {out['trades']} "
            f"{eng._by_year(m.dates[sh.n][:4] for sh in out['shorts'])} (card: 26 if every order "
            f"fills: 5, 4, 8, 9), skipped {out['skipped']}, open at the end "
            f"{out['open_at_end']}, bars ended {out['bars_ended']}"
        )
    pools, fallback = placebo_pools(m, sigs)
    whole, sizes = [len(m.cells(g.r)[0]) for g in sigs], [len(pool) for pool in pools]
    lines += [
        f"- placebo pool on signal days: median {np.median(whole):.0f}, smallest {min(whole)} "
        f"(card 1,719 and 1,594, a few names larger); the signal's cell: median "
        f"{np.median(sizes):.0f}, smallest {min(sizes)} (72 and 13); fallbacks {fallback}",
        f"- signals by return fifth {eng._by_year(g.q for g in sigs)} (5, 1, 6, 8, 8), by "
        f"volatility fifth {eng._by_year(g.vq for g in sigs)} (7, 7, 3, 8, 3)",
        f"- repair: {len(m.repairs)} factors changed, {m.factor_steps_left} unconfirmed left",
        "",
        "## 2. Every tuning signal against its document",
        "",
    ]
    parse = runpy.run_path(str(TENDER / "parse.py"))  # its patterns; its main block does not run
    trail = json.loads((TENDER / "amendments.json").read_text())
    for g in sigs:
        row = g.cut
        text = parse["text_of"](TENDER / "raw" / f"{row['accession']}.gz")
        expiry = parse["EXPIRES"].search(text)
        ranges = ("RANGE_HIGH_FIRST", "RANGE_LOW_FIRST", "FIXED")
        price = next(filter(None, (parse[name].search(text) for name in ranges)), None)
        symbol = next(filter(None, (pattern.search(text) for pattern in parse["TICKER"])), None)
        lines.append(f"- {row['accession']} {_describe(row)}")
        for label, found, more in (
            ("expiry", expiry, 60),
            ("price", price, 60),
            ("ticker", symbol, 40),
        ):
            quote = text[max(found.start() - 60, 0) : found.end() + more] if found else "NOT FOUND"
            lines.append(f"  - {label}: ...{quote}...")
    lines += ["", "## 3. The check of the parse", ""]
    lines += [
        f"- {g.cut['ticker']} {g.cut['day0']}: close before the filing day "
        f"{g.cut['before_filing']:.2f}, low {g.cut['low']:g}, high {g.cut['high']:g}"
        for g in sigs
    ]
    bad = [row for row in in_window(m, start, end) if row["failed"] == PARSE_TEST]
    lines += [f"- failing it: {[_describe(row) for row in bad] or 'none'}"]
    lines += ["", "## 4. Extended offers", ""]
    result = re.compile(r"(?:preliminary|final) results", re.IGNORECASE)
    for g in sigs:
        row, said = g.cut, []
        second = m.dates[min(row["r"] + 2, end)]  # two sessions after the original expiry
        for day, accession, form in trail.get(row["accession"], []):
            path = TENDER / "amend" / f"{accession}.gz"
            if row["expiry"] <= day <= second and path.exists() and result.search(_text(path)):
                said.append(f"{day} {form}")
        listed = [f"{d} {form}" for d, _, form in trail.get(row["accession"], []) if d <= m.newest]
        lines.append(
            f"- {row['ticker']} {row['day0']}: {_grouped(row)}; results announced within two "
            f"sessions of the expiry {row['expiry']}: {said or 'NO'}; trail {listed}"
        )
    groups = Counter(g.cut["extension"] for g in sigs)
    above = [
        f"{g.cut['ticker']} {g.cut['day0']} close {g.cut['raw_close']:.2f}, top {g.cut['high']:g} "
        f"= {g.cut['high_r']:.2f} in the share units of r"
        for g in sigs
        if g.cut["above"]
    ]
    lines += [f"- groups {dict(groups)} (card: 2 extended, both HLF; no unknown)"]
    lines += ["", "## 5. Above the top of the range", "", f"- {len(above)} (card: 4): {above}"]
    lines += ["", "## 6. Engine self-checks", "", "- passed (asserts, run before every stage)"]
    lines += ["", "## 7. Every fill", ""]
    for g in sigs:
        s, n = g.sym, g.r + 1
        shares = floor(eng.SLOT_FRAC * eng.ACCOUNT / m.rc[s, g.r])
        filled, price, at_open = eng.sell(m, s, g.r, 1, g.u)
        how = "NOT FILLED" if not filled else "open less u" if at_open else "limit"
        lines.append(
            f"- {m.symbols[s]} r {m.dates[g.r]} close {m.c[s, g.r]:.4f} limit "
            f"{eng.LIMIT_MULT * m.c[s, g.r]:.4f} u {g.u:.5f} | {m.dates[n]} open "
            f"{m.o[s, n]:.4f} high {m.h[s, n]:.4f} volume {m.v[s, n]:,.0f} | "
            f"{price:.4f} ({how}; open x (1 - u) = {m.o[s, n] * (1 - g.u):.4f}); shares sold by "
            f"the account {sold.get((g.r, s), 0)} ({shares} at $15,000)"
        )
    lines += [
        "",
        "## 8. The data cut",
        "",
        f"- newest dates read {m.notes['newest']}; visible end {trial.visible_end}",
        f"- windows by security: asserted in load; {m.notes['tickers of more than one security']} "
        "tickers here belong to more than one security",
    ]
    assert m.newest <= trial.visible_end.isoformat()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "checks.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    if abs(len(sigs) - CARD_SIGNALS) > 2:
        raise SystemExit(f"{len(sigs)} signals against the card's {CARD_SIGNALS}: stop and report")


def _line(number: int, row: dict[str, Any]) -> str:
    everything, fees = row["all_signals"]["all"], row["borrow_fee"]
    return (
        f"variant {number} hold {row['hold']}: signals {row['signals']}, trades {row['trades']}, "
        f"net {row['net_return']:+.2%}, SPY {row['spy_return']:+.2%}, excess {row['excess']:+.2f} "
        f"pts/yr, ahead of {row['placebo_share']:.1%} of placebos (median "
        f"{row['placebo_excess_median']:+.2f}) | all signals n {everything['n']}, mean "
        f"{everything['mean']:+.2%}, median {everything['median']:+.2%}, without the best "
        f"{BEST} {everything['mean_without_best_3']:+.2%}, matched "
        f"{everything['mean_matched_excess']:+.2%}, t {everything['t_by_month']:+.1f} | at a 5% "
        f"fee {fees['account_excess_by_fee']['5%']:+.2f}, break-even fee "
        f"{fees['break_even_all_signals']:.1%} | eligible {row['eligible']}"
    )


def tune(trial: Trial) -> None:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    if not (OUT / "checks.md").exists():
        raise SystemExit("run checks first (card, Checks before tuning)")
    began = time.time()
    m = load(trial)
    assert m.newest <= dev_end.isoformat(), f"tuning read {m.newest}, after {dev_end}"
    assert not m.factor_steps_left, f"{m.factor_steps_left} factor steps left unconfirmed"
    start, end = _window(m, date(2016, 1, 1), dev_end)
    assert abs(len(signals(m, start, end)) - CARD_SIGNALS) <= 2, "not the card's rule"
    rows = {}
    for number, hold in VARIANTS.items():
        rows[number] = row = {"variant": number, **evaluate(m, hold, start, end)}
        row["eligible"] = eligible(row)
        everything = row["all_signals"]["all"]
        trial.tune(
            variant(number),
            note=f"variant {number}: {row['trades']} trades, excess {row['excess']:+.2f} pts/yr, "
            f"ahead of {row['placebo_share']:.1%} of placebos, mean all-signal net slot return "
            f"{everything['mean']:+.2%}, matched excess {everything['mean_matched_excess']:+.2%}",
        )
        print(_line(number, row), flush=True)
    chosen = choose(rows)
    gated = gate(rows[chosen]) if chosen else {"a variant is eligible": False}
    met = all(gated.values())
    _write(
        "tune.json",
        {
            "trial": NAME,
            "newest_date_read": m.newest,
            "newest_date_read_by_file": m.notes["newest"],
            "funnel": funnel(m, start, end),
            "factor_repairs": len(m.repairs),
            "fill_distance": f"one u a signal, uniform on 0.3% to 0.7%, random.Random({SEED}), in "
            "the order of entry session and symbol; a second generator of that seed ranks "
            "same-session signals",
            "spy_dividends": "the SPY file lacks the dividends of 2016-03-18 and 2018-06-15; not "
            "put back (card); see account_trades.open_across_a_missing_spy_dividend",
            "chosen_variant": chosen,
            "chosen_params": variant(chosen) if chosen else None,
            "gate": gated,
            "gate_met": met,
            # the judged window's conditions on the tuning years: reported, not part of the gate
            "pass_mark_conditions_on_tuning_years": marks(rows[chosen]) if chosen else None,
            "benchmark_readings_disagree": {n: readings_disagree(row) for n, row in rows.items()},
            "variants": list(rows.values()),
            "chosen_details": details(m, VARIANTS[chosen], start, end) if chosen else None,
            "seconds": round(time.time() - began),
        },
    )
    for number, row in rows.items():
        print(
            f"variant {number}: excess over SPY's price {row['excess_over_spy_price']:+.2f} pts/yr"
        )
    print(f"chosen variant {chosen}; gate {gated}: {'met' if met else 'NOT met: ended in tuning'}")


def list_events(m: Market, start: int, end: int) -> None:
    """The judged signals by name, written and printed before any return is computed; then the
    priced rows with a ticker that the currency, parse or price test dropped."""
    found = in_window(m, start, end)
    kept = [row for row in found if row["failed"] is None]
    dropped = [row for row in found if row["failed"] in (FOREIGN, PARSE_TEST, PRICE_TEST)]
    columns = ["day0", "ticker", "company", "name", "day", "expiry", "low", "high"]
    columns += ["before_filing", "raw_close", "dv", "dutch", "other", "extension"]
    columns += ["extension_note", "above", "accession", "failed"]
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "events_2020_25.csv").open("w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(columns)
        out.writerows([row.get(k) for k in columns] for row in kept + dropped)
    print("signals:")
    for row in kept:
        print(" ", _describe(row), "|", _grouped(row))
    print("priced rows with a ticker dropped by the currency, parse or price test:")
    for row in dropped:
        print(" ", _describe(row), "|", row["failed"])
    print("funnel", funnel(m, start, end))
    print("signals by entry year", eng._by_year(row["day0"][:4] for row in kept), flush=True)


def judge(trial: Trial) -> None:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit("the tuning gate is not met: the trial ended in tuning, nothing is frozen")
    number = tuned["chosen_variant"]
    if trial.state == "open":  # a run that died after its freeze: the same block
        first, last = trial.open_window
    else:
        first, last = trial.freeze(variant(number))
    m = load(trial)
    assert m.newest <= last.isoformat(), f"judging read {m.newest}, after {last}"
    start, end = _window(m, first, last)
    list_events(m, start, end)
    row = evaluate(m, VARIANTS[number], start, end)
    extra = marks(row)
    extra_ok = all(extra.values())
    payload = {
        "trial": NAME,
        "variant": number,
        "window": [first.isoformat(), last.isoformat()],
        "newest_date_read": m.newest,
        "result": None,
        "gate": {
            "excess > 0": row["excess"] > 0,
            "placebo_share": row["placebo_share"],
            "pass_at": PASS,
            "shadow_at": SHADOW,
            "extra": extra,
            "extra_ok": extra_ok,
        },
        "benchmark_readings_disagree": readings_disagree(row),
        # the verdict must say so when a dearer bars-end cover puts the share across a mark
        "bars_end_cover_crosses_a_mark": any(
            eng._tier(attack["placebo_share"]) != eng._tier(row["placebo_share"])
            for attack in row["bars_end_cover"].values()
        ),
        "factor_steps_left": m.factor_steps_left,
        "factor_repairs": len(m.repairs),
        "funnel": funnel(m, start, end),
        **row,
        **details(m, VARIANTS[number], start, end),
    }
    _write("judge.json", payload)  # before the record, so a failed write leaves the block open
    payload["result"] = result = trial.record(
        params=variant(number),
        excess=row["excess"],
        placebo_share=row["placebo_share"],
        extra_ok=extra_ok,
        note=f"variant {number}: {row['trades']} trades, mean all-signal net slot return "
        f"{row['all_signals']['all'].get('mean', 0.0):+.2%}, extra {extra}",
    )
    _write("judge.json", payload)
    print(_line(number, row | {"eligible": "n/a"}))
    print(f"{result}: extra_ok {extra_ok} {extra}")


def open_trial() -> Trial:
    try:
        return Trial(NAME, common.LEDGER)
    except ValueError:
        return Trial.register(
            NAME,
            common.LEDGER,
            question=QUESTION,
            benchmark="SPY",
            pass_mark=PASS_MARK,
            protocol="recent",
            max_variants=MAX_VARIANTS,
        )


if __name__ == "__main__":
    stages = {"checks": checks, "tune": tune, "judge": judge}
    stage = stages.get(sys.argv[1] if len(sys.argv) == 2 else "")
    if stage is None:
        raise SystemExit("usage: python -m trials.tender_expiry_short.run checks|tune|judge")
    selfcheck()
    stage(open_trial())
