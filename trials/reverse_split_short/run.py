"""reverse_split_short: sell short a liquid common stock the session after the ex-date of its
reverse split, paired with an equal purchase of SPY, and cover 60 sessions later.

The rule, its three tuning variants, the selection rule, the checks, the tuning gate and the
pass mark are fixed in ``card.md`` (written 2026-12-23 before any run); this script implements
that card and nothing else. Backtest only: no short order goes to any account.

The engine is that of ``trials/dividend_cut_short/run.py`` and, under it,
``trials/acquirer_s4_registration_short/run.py``: the limit sale, SPY pair, slots, half-account
limit, bars-end rule, placebo accounts, fee figures, trading order and trimmed comparison are
their functions; the selection rule and gate are ``trials/private_placement_notice_short``'s.
Written here is what differs: the event (the splits file), distribution days, the 120-bar return
of the placebo match (held in the engine's ``p60``), the placebo pool, the fee table, the reports,
the marks and the seed.

Rule (default): a row of the splits file with a factor of 2 or more on a common stock, the
unadjusted close of the ex-date 0.6 to 1.5 times the previous one times the factor, $5 or more,
61 bars, $10 million a day over 60 bars, no price test. Next session: a sell-short limit at 0.97 x
the last close for 5% of the account, ten slots, open shorts at most half the account, one short a
company, each paired with SPY; cover at the close 60 sessions later. 10 bps a side on both legs,
the sale 0.3% to 0.7% under the open and the cover the same over the close, a borrow fee of 1% a
year. $15,000, whole shares, no stop. Variants: hold 60 (default), 40, 20.

Pass mark: 2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over
SPY > 0; beats 90% of 200 placebo accounts of same-day shorts in liquid common stocks with no
reverse split in 250 sessions, matched on 120-session return and 60-session volatility fifths =
pass, 70% = shadow candidate; needs 15+ trades, mean all-signal net slot return (SPY less the
stock) >= 3% an event and above its matched placebo shorts, above the placebo median with the best
three trades removed from both, and account excess > 0 at a 25% borrow fee.

Tuning gate: the chosen variant on 2016-19 at a 1% borrow fee must have account excess > 0, beat
70% of its 200 placebo accounts and have a mean all-signal net slot return > 0, or the trial ends
in tuning and 2020-25 is never read.

As in the engine, a short still open on the window's last day is closed there in the account, but
has no net slot return (its 60th session is outside the window) and is counted apart.

    uv run python -m trials.reverse_split_short.run checks   (writes checks.md; reads no return)
    uv run python -m trials.reverse_split_short.run tune
    uv run python -m trials.reverse_split_short.run judge
"""

from __future__ import annotations

import csv
import json
import random
import re
import sys
import time
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import floor
from statistics import median
from types import SimpleNamespace
from typing import Any

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common
from trials.acquirer_s4_registration_short import run as eng
from trials.dividend_cut_short.run import (
    BEST,
    Signal,  # its ``cut`` holds this trial's row of the splits file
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

NAME = "reverse-split-short"
OUT = common.OUT / "reverse_split_short"
SPLITS = common.DATA / "alpaca-corporate-actions-2015-2025" / "splits.parquet"
QUESTION = (
    "Does selling a liquid common stock short at the open of the session after the ex-date of "
    "its reverse split, paired with an equal purchase of SPY, and covering 60 sessions later, "
    "earn more than SPY alone and more than the same short in random liquid common stocks of the "
    "same recent return and volatility over the same days, after trading costs and a borrow fee, "
    "on a $15,000 account? Backtest only; no short order goes to any account."
)
PASS_MARK = (
    "2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY "
    "> 0; beats 90% of 200 placebo accounts of same-day shorts in liquid common stocks with no "
    "reverse split in 250 sessions, matched on 120-session return and 60-session volatility "
    "fifths = pass, 70% = shadow candidate; needs 15+ trades, mean all-signal net slot return "
    "(SPY less the stock) >= 3% an event and above its matched placebo shorts, above the placebo "
    "median with the best three trades removed from both, and account excess > 0 at a 25% borrow "
    "fee"
)
MAX_VARIANTS = 3
VARIANTS = {1: 60, 2: 40, 3: 20}  # the hold in sessions; nothing else varies
MIN_TUNE_TRADES, MIN_JUDGE_TRADES = 8, 15
MIN_NET = 0.03  # the absolute mark: mean net slot return an event
SEED = 20261223
CARD_SIGNALS = 16  # the card's count on 2016-19; more than 2 away means a different rule

FACTOR, RATIO = 2.0, (0.6, 1.5)
RETURN_BARS = 120  # the return of the placebo match
QUIET = 250  # sessions a placebo stock has had no reverse split
FEE, BUMPS = eng.FEE, eng.BUMPS
FEES = (0.0, 0.01, 0.05, 0.25, 0.50)
STEP_OK = 0.02  # a kept event's factor step against the file's factor (check 2)
PRICE_TEST = "price test in force"
RATIO_TEST = "ratio test (a spin-off or a misdated row)"
PROPERTY = re.compile(r"\b(REIT|REALTY|PROPERTY|PROPERTIES|RESIDENTIAL|MORTGAGE|TRUST)\b")
SHIPPING = re.compile(r"\b((DRY)?SHIPS?|SHIPPING|TANKERS?|MARITIME|BULK(ERS)?|NAVIGATION)\b")
PRICES = ("open", "high", "low", "close")


def variant(number: int) -> dict[str, Any]:
    return {"hold": VARIANTS[number]} | eng.PARAMS


@dataclass
class Market(eng.Market):
    """The engine's grid with one row per security; ``p60`` holds the 120-bar return."""

    rows: list[dict[str, Any]] = field(default_factory=list)  # factor 2 or more, tests failed
    flattened: list[dict[str, Any]] = field(default_factory=list)  # the distribution days


def splits(trial: Trial) -> pl.DataFrame:
    """The only read of the splits file: rows after the visible end go before anything else."""
    end = trial.visible_end.isoformat()
    rows = pl.scan_parquet(SPLITS).filter(pl.col("ex_date") <= end).collect()
    assert rows["ex_date"].max() <= end, "a split row after the visible end"
    return rows.unique(["symbol", "ex_date"], keep="first", maintain_order=True).sort(
        "ex_date", "symbol"
    )


def measures(bars: pl.DataFrame, big: pl.DataFrame) -> pl.DataFrame:
    """Per-bar measures, each window by security, never by symbol, and ending at the bar itself.
    ``big``: symbol, date, factor of the splits rows of 2 or more. A distribution day (such a row
    whose raw close did not rise by 0.6 of the factor) gets no adjusted close-to-close change:
    the security's earlier adjusted prices are rescaled, before any measure is built."""
    s = "security"
    step = pl.col("raw_close") / pl.col("close")
    bars = (
        bars.join(big, on=["symbol", "date"], how="left")
        .sort(s, "date")
        .with_columns(
            praw=pl.col("raw_close").shift(1).over(s),
            fstep=step / step.shift(1).over(s),
        )
        .with_columns(ratio=pl.col("raw_close") / pl.col("praw") / pl.col("factor"))
        .with_columns(spun=(pl.col("ratio") < RATIO[0]).fill_null(False))
    )
    jump = pl.when("spun").then(pl.col("close") / pl.col("close").shift(1).over(s)).otherwise(1.0)
    bars = bars.with_columns(jump=jump).with_columns(
        scale=pl.col("jump").cum_prod(reverse=True).over(s) / pl.col("jump")
    )
    bars = bars.with_columns([pl.col(name) * pl.col("scale") for name in PRICES])
    before = pl.col("close").shift(1).over(s)
    return bars.with_columns(
        prev_adj=before,
        nbar=pl.col("date").cum_count().over(s),
        dv=(pl.col("raw_close") * pl.col("volume")).rolling_median(eng.BARS).over(s),
        p120=pl.col("close") / pl.col("close").shift(RETURN_BARS).over(s) - 1,
        change=pl.col("close") / before - 1,
        price_test=(pl.col("low") / before - 1 <= eng.PRICE_TEST).fill_null(False),
    ).with_columns(v60=pl.col("change").rolling_std(eng.BARS).over(s))


def tested(frame: pl.DataFrame, big: pl.DataFrame, last_session: str) -> list[dict[str, Any]]:
    """Every row of ``big`` with the tests it fails, in the card's order; none is a signal."""
    joined = big.join(
        frame.drop("factor"), on=["symbol", "date"], how="left", maintain_order="left"
    )
    out = []
    for row in joined.sort("date", "symbol").iter_rows(named=True):
        if row["security"] is None:
            failed = ["no bar under the symbol on the ex-date"]
        elif row["kind"] != "common":
            failed = ["not a common stock"]
        elif row["praw"] is None:
            failed = ["no earlier bar of the security"]
        else:
            tests = {
                RATIO_TEST: not RATIO[0] <= row["ratio"] <= RATIO[1],
                "under $5": row["raw_close"] < eng.MIN_PRICE,
                "under 61 bars": row["nbar"] <= eng.BARS,
                "under $10 million a day": not (row["dv"] or 0.0) >= eng.MIN_DV,
                "no next session": row["date"] >= last_session,
                PRICE_TEST: row["price_test"],
            }
            failed = [name for name, fails in tests.items() if fails]
        out.append(row | {"failed": failed})
    return out


def load(trial: Trial) -> Market:
    bench = common.benchmark(trial)
    dates = bench["date"].to_list()
    raw = common.bars(trial)
    fixed, repairs, factor_steps_left = repair_factors(raw)
    if not set(raw["date"].unique()) <= set(dates):
        raise ValueError("a stock bar falls on a day SPY did not trade")
    every = splits(trial)
    big = every.filter(pl.col("factor") >= FACTOR).select("symbol", "factor", date="ex_date")
    # securities(): only kind and name are read (first, last and bars describe the future)
    kinds = common.securities().select("security", "kind", "name")
    f = pl.col("raw_close") / pl.col("close")  # the factor step in the file's own copy (check 2)
    own = raw.sort("security", "date").select(
        "security", "date", fstep_file=f / f.shift(1).over("security")
    )
    frame = measures(fixed.join(kinds, on="security", how="left"), big).join(
        own, on=["security", "date"], how="left", maintain_order="left"
    )
    assert len(raw) == len(frame), "a join changed the rows"
    # No window crosses from one company to the next under a ticker: every security starts anew.
    assert frame.filter(pl.col("nbar") < eng.BARS)["dv"].is_null().all()
    assert frame.filter(pl.col("nbar") <= RETURN_BARS)["p120"].is_null().all()
    assert frame.filter(pl.col("nbar") == 1)["prev_adj"].is_null().all()
    assert (frame.filter("spun")["change"].abs() < 1e-9).all(), "a distribution day moved"

    rows = tested(frame, big, dates[-1])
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

    pool = flags(
        frame.select(
            (
                (pl.col("kind") == "common")
                & (pl.col("raw_close") >= eng.MIN_PRICE)
                & (pl.col("nbar") > RETURN_BARS)
                & (pl.col("dv") >= eng.MIN_DV)
                & ~pl.col("price_test")
                & pl.col("p120").is_not_null()
                & pl.col("v60").is_not_null()
            ).fill_null(False)
        ).to_series()
    )
    for row in rows:
        if row["security"] is not None:  # no placebo in the 250 sessions from a reverse split
            row["sym"], row["r"] = index[row["security"]], at[row["date"]]
            pool[row["sym"], row["r"] : row["r"] + QUIET] = False
    c = dense("close")
    has, lc, run = _carry(c)
    newest = {"bars": frame["date"].max(), "SPY": dates[-1], "splits": every["ex_date"].max()}
    return Market(
        dates=dates,
        days=np.array([_epoch(day) for day in dates]),
        symbols=names["symbol"].to_list(),
        o=dense("open"),
        h=dense("high"),
        c=c,
        rc=dense("raw_close"),
        v=dense("volume"),
        has=has,
        lc=lc,
        run=run,
        dv=dense("dv"),
        p60=dense("p120"),  # the engine's return field: this card matches on 120 bars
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
            "split rows": len(every),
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
        flattened=[row for row in rows if row["spun"]],
    )


def in_window(m: Market, start: int, end: int) -> list[dict[str, Any]]:
    return [row for row in m.rows if m.dates[start] <= row["date"] <= m.dates[end]]


def funnel(m: Market, start: int, end: int) -> dict[str, int]:
    found = in_window(m, start, end)
    first = Counter(row["failed"][0] for row in found if row["failed"])
    return {
        "rows with a factor of 2 or more": len(found),
        **{f"- {name}": count for name, count in first.most_common()},
        "signals": sum(not row["failed"] for row in found),
    }


def signals(m: Market, start: int, end: int) -> list[Signal]:
    """The window's signals in the order of entry session and symbol, each with its fill distance
    drawn in that order. ``base_order`` puts them in trading order."""
    rng, out = random.Random(SEED), []
    for row in in_window(m, start, end):  # sorted by date and symbol
        if row["failed"] or row["r"] >= end:  # an order needs a later session in the window
            continue
        _, _, _, p, v = m.cells(row["r"])
        # no 120-bar return: fifth 0, an empty cell, so the placebo falls back to volatility alone
        q = 0 if row["p120"] is None else int(fifth(p, row["p120"]))
        vq, u = int(fifth(v, row["v60"])), rng.uniform(*eng.U_RANGE)
        out.append(Signal(row["r"], row["sym"], row["date"], u, q, vq, row, row["name"] or ""))
    return out


def base_order(m: Market, start: int, end: int) -> list[Signal]:
    sigs, rng = signals(m, start, end), random.Random(SEED)
    return ranked(sigs, [rng.random() for _ in sigs])


def group_of(row: dict[str, Any]) -> str:
    return "from under $5" if row["praw"] < eng.MIN_PRICE else "from $5 up"


def mark_of(row: dict[str, Any]) -> str:
    name = (row["name"] or "").upper()
    return "property" if PROPERTY.search(name) else "shipping" if SHIPPING.search(name) else ""


def spun_inside(m: Market, shorts: list[eng.Short], end: int) -> list[str]:
    """The distribution days between a short's reference close and its cover."""
    return [
        f"{row['symbol']} {row['date']} ({m.dates[row['r']]}, session {row['r'] - sh.n} after "
        "entry)"
        for sh in shorts
        for row in m.flattened
        if row["sym"] == sh.sym and sh.r < row["r"] <= (end if sh.x is None else sh.x)
    ]


def price_test_drops(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """The signals only the price test dropped, traded alone as if the short had been possible,
    at the middle fill distance. Reported only."""
    found = [row for row in in_window(m, start, end) if row["failed"] == [PRICE_TEST]]
    u = sum(eng.U_RANGE) / 2
    sigs = [
        Signal(row["r"], row["sym"], row["date"], u, 0, 0, row, row["name"] or "")
        for row in found
        if row["r"] < end
    ]
    nets = {}
    for sh in alone(m, sigs, hold, end):
        a, b, _ = eng.slot_return(m, sh)
        nets[f"{m.symbols[sh.sym]} {sigs[sh.i].filed}"] = a - b * FEE
    return {
        "names": [f"{row['symbol']} {row['date']}" for row in found],
        "net_slot_returns": nets,
        "mean": float(np.mean(list(nets.values()))) if nets else None,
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

    entry_year = np.array([month[:4] for month in table.month], dtype=str)
    under_5 = np.array([group_of(g.cut) == "from under $5" for g in sigs], dtype=bool)
    label = np.array([mark_of(g.cut) for g in sigs], dtype=str)
    everyone = np.ones(len(sigs), dtype=bool)
    groups = {
        "all": everyone,
        "from_under_5": under_5,
        "from_5_up": ~under_5,
        "property_trusts": label == "property",
        "shipping": label == "shipping",
        "factor_10_or_more": np.array([g.cut["factor"] >= 10 for g in sigs], dtype=bool),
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
    dividend = bisect_left(m.dates, "2018-06-15")  # the SPY file lacks this dividend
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
            "open_across_2018-06-15": [
                m.symbols[sh.sym]
                for sh in base["shorts"]
                if sh.n < dividend <= (end if sh.x is None else sh.x)
            ],
            "bars_ended": [ended_note(m, sigs, sh) for sh in base["shorts"] if sh.ended],
            "distribution_days_inside": spun_inside(m, base["shorts"], end),
        },
        "all_signals": {
            **tables(everyone),
            "unfilled": int((~sold).sum()),
            "cover_after_the_window": int(sold.sum() - filled.sum()),
        },
        "without_best_trades": trimmed_comparison(table),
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
        "15+ trades": row["trades"] >= MIN_JUDGE_TRADES,
        "mean all-signal net slot return >= 3%": everything.get("mean", 0.0) >= MIN_NET,
        "mean matched excess > 0": everything.get("mean_matched_excess", 0.0) > 0,
        "above the placebo median without the best three": row["without_best_trades"]["ok"],
        "account excess > 0 at a 25% borrow fee": bool(
            row["borrow_fee"]["account_excess_by_fee"]["25%"] > 0
        ),
    }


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
        row, event = eng._trade_row(m, sigs, sh, end), sigs[sh.i].cut
        for name in ("company_number", "accessions", "days_since_first_425"):  # the S-4 card's
            del row[name]
        row["signal_time"] = "the close of the ex-date (signal_day): tradable the next session"
        row |= {k: event[k] for k in ("factor", "praw", "raw_close", "dv")}
        trades.append(row | {"group": group_of(event)})
    # A spin-off with no splits row reads as a fall, a false gain: listed for every signal.
    singles = alone(m, sigs, hold, end)
    falls = [(sh, eng._moves(m, sh, end)) for sh in singles]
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
            for sh, moves in falls
            if moves.min() <= eng.BIG_FALL
        ],
        "all_signals_bars_ended": [ended_note(m, sigs, sh) for sh in singles if sh.ended],
        "trade_list": trades,
    }


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def step_check(row: dict[str, Any]) -> bool:
    """Check 2: the factor step on the ex-date is the file's factor in both copies, and the
    adjusted change is the raw change over the factor, each within 2%."""
    raw_change = row["raw_close"] / row["praw"] / row["factor"]
    return bool(
        abs(row["fstep_file"] / row["factor"] - 1) < STEP_OK
        and abs(row["fstep"] / row["factor"] - 1) < STEP_OK
        and abs(row["close"] / row["prev_adj"] / raw_change - 1) < STEP_OK
    )


def selfcheck() -> None:
    """The engine's own checks (a flat slot loses exactly its costs, a stock up 10% loses 10%
    more, the fills, the bars-end cover), then the event tests and a distribution day."""
    eng.selfcheck()
    days = [(date(2017, 1, 2) + timedelta(days=i)).isoformat() for i in range(100)]
    r = 70

    def frame_of(raw: np.ndarray, factors: dict[int, float], owner: Any = "X#0") -> pl.DataFrame:
        """The bars of a stock with these raw closes, as the repaired file would hold them, with
        a row of the splits file for each session of ``factors``."""
        adjust = np.ones(len(raw))
        for t, factor in factors.items():
            if 0.6 <= raw[t] / raw[t - 1] / factor <= 1.5:  # a real split is in the factor
                adjust[:t] *= factor
        close = raw * adjust
        bars = pl.DataFrame(
            {"symbol": "X", "security": owner, "date": days, "kind": "common", "raw_close": raw}
            | dict.fromkeys(PRICES, close)
            | {"volume": 1e8}
        )
        rows = {"symbol": "X", "factor": list(factors.values())}
        return measures(bars, pl.DataFrame(rows | {"date": [days[t] for t in factors]}))

    def failed(raw: np.ndarray, factor: float, owner: Any = "X#0", last: int = 99) -> list[str]:
        big = pl.DataFrame({"symbol": ["X"], "factor": [factor], "date": [days[r]]})
        (row,) = tested(frame_of(raw, {r: factor}, owner), big, days[last])
        return row["failed"]

    steady = np.full(100, 10.0)
    split = np.where(np.arange(100) < r, 2.0, 10.0)
    assert failed(split, 5.0) == [] and failed(split, 5.0, last=r) == ["no next session"]
    assert failed(steady, 3.0) == [RATIO_TEST]
    assert failed(split / 4, 5.0) == ["under $5"]
    assert failed(np.where(np.arange(100) < r, 2.0, 8.5), 5.0) == [PRICE_TEST]
    owners = np.where(np.arange(100) < r, "X#0", "X#1")
    assert failed(split, 5.0, owners) == ["no earlier bar of the security"]

    # a distribution day inside a trade changes its result by nothing
    results = []
    for raw, factors in (
        (steady, {}),
        (np.where(np.arange(100) < 80, 10.0, 7.0), {80: 2.0}),  # sold on 71, spun off on 80
    ):
        c = frame_of(raw, {r: 1.0} | factors)["close"].to_numpy()[None, :]
        has, lc, run = _carry(c)
        m = SimpleNamespace(o=c, h=c, c=c, rc=raw[None, :], lc=lc, has=has, run=run, _paths={})
        m.v, m.spy_o, m.spy_c = np.full(c.shape, 1e7), np.ones(100), np.ones(100)
        m.days, m.symbols = np.arange(100) + _epoch(days[0]), ["X"]
        out = eng.run_account(m, [Signal(r, 0, days[r], 0.005, 1, 1, {}, "")], 20, 0, 99)
        results.append((out["net_return"], *eng.slot_return(m, out["shorts"][0])))
    assert np.allclose(*results, rtol=0, atol=1e-12), results


def _describe(row: dict[str, Any]) -> str:
    return (
        f"{row['date']} {row['symbol']:<6} {(row['name'] or '')[:45]:<45} factor "
        f"{row['factor']:g} raw {row['praw']:.2f} > {row['raw_close']:.2f} (ratio "
        f"{row['ratio']:.2f}) dv60 ${(row['dv'] or 0) / 1e6:.0f}m {group_of(row)} {mark_of(row)}"
    )


def checks(trial: Trial) -> None:
    """The card's checks before tuning: counts, names and fills only; no return is printed."""
    lines = ["# reverse_split_short: checks before tuning", "", "No return is read here.", ""]
    m = load(trial)
    start, end = _window(m, date(2016, 1, 1), trial.visible_end)
    sigs, order = signals(m, start, end), base_order(m, start, end)
    lines += ["## 1. Counts", "", f"- rows of the splits file: {m.notes['split rows']} (977)"]
    lines += [f"- {k}: {v}" for k, v in funnel(m, start, end).items()]
    by_year = eng._by_year(g.filed[:4] for g in sigs)
    lines.append(f"- signals by year {by_year} (card: 1, 8, 3, 4)")
    accounts = {h: eng.run_account(m, order, h, start, end) for h in VARIANTS.values()}
    for hold, out in accounts.items():
        lines.append(
            f"- hold {hold}: orders {out['orders']}, filled {out['trades']} "
            f"{eng._by_year(m.dates[sh.n][:4] for sh in out['shorts'])}, skipped "
            f"{out['skipped']}, open at the end {out['open_at_end']}, bars ended "
            f"{out['bars_ended']}"
        )
    pools, fallback = placebo_pools(m, sigs)
    whole, sizes = [len(m.cells(g.r)[0]) for g in sigs], [len(pool) for pool in pools]
    lines += [
        f"- placebo pool on signal days: median {np.median(whole):.0f}, smallest {min(whole)} "
        f"(card 1,679 and 1,555); the signal's cell: median {np.median(sizes):.0f}, smallest "
        f"{min(sizes)} (76 and 31); fallbacks {fallback}",
        f"- signals by return fifth {eng._by_year(g.q for g in sigs)}, by volatility fifth "
        f"{eng._by_year(g.vq for g in sigs)}",
        "",
        "## 2. The repair",
        "",
        f"- {len(m.repairs)} factors changed (49 expected), {m.factor_steps_left} unconfirmed left",
        "- on a signal's ticker: "
        + "; ".join(
            f"{x['symbol']} {x['date']} step {x['factor_step']:.3f} {x['action']}"
            for x in m.repairs
            if x["symbol"] in {m.symbols[g.sym] for g in sigs}
        ),
    ]
    for row in (g.cut for g in sigs):
        assert step_check(row), f"{row['symbol']} {row['date']}: the factor step is not the split"
        lines.append(
            f"- {row['date']} {row['symbol']:<5} factor {row['factor']:g}, step in the file "
            f"{row['fstep_file']:.4f}, repaired {row['fstep']:.4f}; unadjusted {row['praw']:.2f} "
            f"> {row['raw_close']:.2f}, adjusted {row['prev_adj']:.4f} > {row['close']:.4f}"
        )
    lines += ["", "## 3. Distribution days", "", f"- flattened: {len(m.flattened)}"]
    lines += [
        f"- inside a trade at hold {hold}: {spun_inside(m, out['shorts'], end)}"
        for hold, out in accounts.items()
    ]
    lines += ["- all: " + "; ".join(f"{x['symbol']} {x['date']}" for x in m.flattened)]
    lines += ["", "## 4. The tuning list by name (the audit adds the headlines)", ""]
    lines += [f"- {_describe(g.cut)}" for g in sigs]
    lines += ["", "Dropped only by the price test:", ""]
    lines += [f"- {_describe(row)}" for row in m.rows if row["failed"] == [PRICE_TEST]]
    lines += ["", "## 5. Engine self-checks", "", "- passed (asserts, run before every stage)"]
    lines += ["", "## 6. Every fill", ""]
    for g in sigs:
        s, n = g.sym, g.r + 1
        shares = floor(eng.SLOT_FRAC * eng.ACCOUNT / m.rc[s, g.r])
        filled, price, at_open = eng.sell(m, s, g.r, shares, g.u)
        lines.append(
            f"- {m.symbols[s]} r {m.dates[g.r]} close {m.c[s, g.r]:.4f} limit "
            f"{eng.LIMIT_MULT * m.c[s, g.r]:.4f} u {g.u:.5f} | {m.dates[n]} open "
            f"{m.o[s, n]:.4f} high {m.h[s, n]:.4f} volume {m.v[s, n]:,.0f} | {filled} of {shares} "
            f"at {price:.4f} ({'open less u' if at_open else 'limit'}; open x (1 - u) = "
            f"{m.o[s, n] * (1 - g.u):.4f})"
        )
    lines += [
        "",
        "## 7. The data cut",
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
        f"{everything['mean_matched_excess']:+.2%}, t {everything['t_by_month']:+.1f} | at a 25% "
        f"fee {fees['account_excess_by_fee']['25%']:+.2f}, break-even fee "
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
            "funnel": funnel(m, start, end),
            "factor_repairs": len(m.repairs),
            "distribution_days_flattened": len(m.flattened),
            "fill_distance": f"one u a signal, uniform on 0.3% to 0.7%, random.Random({SEED}), in "
            "the order of entry session and symbol; a second generator of that seed ranks "
            "same-session signals",
            "spy_dividends": "the SPY file lacks the dividends of 2016-03-18 and 2018-06-15; not "
            "put back (card): against the rule for pair shares open across 2018-06-15, tuning "
            "years only; see account_trades.open_across_2018-06-15",
            "chosen_variant": chosen,
            "chosen_params": variant(chosen) if chosen else None,
            "gate": gated,
            "gate_met": met,
            # the judged window's conditions on the tuning years: reported, not part of the gate
            "pass_mark_conditions_on_tuning_years": marks(rows[chosen]) if chosen else None,
            "variants": list(rows.values()),
            "chosen_details": details(m, VARIANTS[chosen], start, end) if chosen else None,
            "seconds": round(time.time() - began),
        },
    )
    print(f"chosen variant {chosen}; gate {gated}: {'met' if met else 'NOT met: ended in tuning'}")


def list_events(m: Market, start: int, end: int) -> None:
    """The judged signals by name, written and printed before any return is computed."""
    found = in_window(m, start, end)
    kept = [row for row in found if not row["failed"]]
    # what the ratio or the price test took from the stocks that meet the liquidity rules
    either = {RATIO_TEST, PRICE_TEST}
    dropped = [row for row in found if row["failed"] and set(row["failed"]) <= either]
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "events_2020_25.csv").open("w", newline="") as handle:
        out = csv.writer(handle)
        columns = ["name", "symbol", "date", "factor", "praw", "raw_close", "dv"]
        out.writerow([*columns, "group", "step_check", "dropped_by"])
        for row in kept + dropped:
            values = [row[k] for k in columns]
            out.writerow([*values, group_of(row), step_check(row), "; ".join(row["failed"])])
    print("signals:")
    for row in kept:
        print(" ", _describe(row), "" if step_check(row) else "FACTOR STEP NOT CONFIRMED")
    print("dropped by the ratio test or the price test, all other tests passed:")
    for row in dropped:
        print(" ", _describe(row), "|", "; ".join(row["failed"]))
    spun = [row for row in m.flattened if m.dates[start] <= row["date"] <= m.dates[end]]
    print("distribution days:", "; ".join(f"{x['symbol']} {x['date']}" for x in spun))
    print("funnel", funnel(m, start, end))
    print(
        "signals by entry year",
        eng._by_year(m.dates[g.r + 1][:4] for g in signals(m, start, end)),
        flush=True,
    )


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
        raise SystemExit("usage: python -m trials.reverse_split_short.run checks|tune|judge")
    selfcheck()
    stage(open_trial())
