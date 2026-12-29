"""new_preferred_month_end: buy each new NYSE preferred share with a resting limit five sessions
before its first month-end, when the largest preferred fund adds it at the close, and sell at the
close one session before that date, in up to five slots funded out of an SPY holding.

The rule, its six tuning variants, the choice among them, the checks, the tuning gate and the pass
mark are fixed in ``card.md`` (written 2026-12-22 before any run); this script implements that card
and nothing else. Backtest only.

Rule (default; T is the month's last session): a symbol's month-end is the first T six or more
sessions after its first bar, traded when that is at most 30. A buy limit at the raw close of T-5
works T-4 and T-3 for a fifth of the account; what filled is sold at the raw close of T-1. SPY is
sold at the close of a fill session and bought back at the exit. 10 bps a side on all four legs, a
fill at the open pays 0.5% over it up to the limit, 5% of the day's volume, whole preferred shares.
Five slots a month-end, by a seeded draw. $15,000.
Variants: 2 enters at T-7, 3 exits at the open of T, 4 at the close of T, 5 sets the limit 0.1%
lower, 6 takes only first bars 6 to 15 sessions before T.

Pass mark: ``PASS_MARK`` below. Tuning gate: the chosen variant on 2019 has account excess over SPY
above zero and beats 70% of its 200 placebo accounts, or 2020-25 is never read.

    uv run python -m trials.new_preferred_month_end.run checks   (writes checks.md; no rule return)
    uv run python -m trials.new_preferred_month_end.run tune
    uv run python -m trials.new_preferred_month_end.run judge
"""

from __future__ import annotations

import csv
import json
import random
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from math import floor
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE, buy_limit_fill
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common
from trials.first_13g_infrequent_filer.run import _t_by_month
from trials.insider_cluster_thin.run import _worst_drop

NAME = "new-preferred-month-end"
OUT = common.OUT / "new_preferred_month_end"
DATA = Path(
    "/data/contextual/artifacts/quant-factory/cycle-10/card16-data"
)
QUESTION = (
    "A newly listed NYSE preferred share that qualifies for the ICE index is added at the first "
    "month-end after its listing, and the fund buys it at that close. Does buying each new NYSE "
    "preferred with a resting limit order five sessions before its first month-end and selling at "
    "the close one session before it, in up to five slots funded out of an SPY holding, beat SPY "
    "bought and held, and beat seasoned preferreds bought over the same sessions through the same "
    "orders, after the costs of both legs, on a $15,000 account?"
)
PASS_MARK = (
    "2020-25 net of 10 bps a side on the preferred and on the SPY legs: account (SPY plus up to "
    "five slots) excess over SPY > 0; beats 90% of 200 placebo accounts of seasoned NYSE "
    "preferreds bought over the same sessions through the same orders = pass, 70% = shadow "
    "candidate; needs 68+ trades, mean all-signal net slot excess over SPY > 0 and above its "
    "matched placebo slots, above the placebo median with the best three trades removed from both, "
    "account excess > 0 with fills only 0.5% through the limit, and mean net slot excess > 0 on "
    "29+ filled signals in 2022-25 alone"
)
DEFAULT = {"ref": 5, "exit": "close", "exit_before": 1, "below": 0.0, "min_age": 6, "max_age": 30}
VARIANTS: dict[int, dict[str, Any]] = {
    1: DEFAULT,
    2: DEFAULT | {"ref": 7, "min_age": 8},
    3: DEFAULT | {"exit": "open", "exit_before": 0},
    4: DEFAULT | {"exit_before": 0},
    5: DEFAULT | {"below": 0.001},
    6: DEFAULT | {"max_age": 15},
}
ACCOUNT, SLOTS = 15_000.0, 5
SIGNAL_SLOT = ACCOUNT / SLOTS  # order size where slots are ignored; it only sets the volume cap
FIRST_AGE = 6  # a symbol's month-end is the first with this age, whatever the variant trades
STEP, SPLIT = 0.002, 0.20  # factor steps read as a dividend and as a split
GAP = 5  # sessions without a trade before a holding is closed at its last close
U, U_RANGE = 0.005, (0.003, 0.007)
SEEDS, PAIRED_SEEDS = range(1000, 1200), range(40)
POOL_AGE, POOL_DV, DV_BARS = 60, 100_000.0, 20
MIN_TUNE_TRADES, GATE_SHARE = 20, 0.70
MIN_TRADES, MIN_LATE = 68, 29
BEST = 3
SEED = 20261222
TUNE_OPEN = "2019-01-31"  # the account opens at this close
# The card's counts on 2019: events, and orders filled with slots ignored.
CARD_COUNTS = {1: (75, 58), 2: (67, 52), 3: (75, 58), 4: (75, 58), 5: (75, 35), 6: (40, 33)}


def load(trial: Trial, kind: str) -> pl.DataFrame:
    """The one reader of the two bar files: nothing after ``trial.visible_end`` leaves it."""
    end = trial.visible_end.isoformat()
    frame = pl.scan_parquet(DATA / f"bars_{kind}.parquet").filter(pl.col("date") <= end).collect()
    assert frame["date"].max() <= end <= "2025-12-31"
    return frame.sort("symbol", "date")


@dataclass
class Market:
    """Raw prices on a grid of symbol by session; NaN where a symbol has no bar."""

    dates: list[str]
    symbols: list[str]
    o: np.ndarray
    lo: np.ndarray
    c: np.ndarray
    v: np.ndarray
    factor: np.ndarray  # adjusted close over raw close
    dv: np.ndarray  # median dollar volume of the last 20 bars
    spy: dict[str, np.ndarray]  # adjusted open and close
    pff: dict[str, np.ndarray]
    spy_raw: dict[str, np.ndarray]
    has: np.ndarray = field(init=False)
    last: np.ndarray = field(init=False)  # the last raw close, carried over sessions with no bar
    div: np.ndarray = field(init=False)  # dollars a share going ex on the session
    cum: np.ndarray = field(init=False)  # running sum of div
    split: np.ndarray = field(init=False)
    first: np.ndarray = field(init=False)  # session of the first bar
    month_ends: list[int] = field(init=False)

    def __post_init__(self) -> None:
        self.has = ~np.isnan(self.c)
        at = np.where(self.has, np.arange(len(self.dates)), 0)
        at = np.maximum.accumulate(at, axis=1)
        rows = np.arange(len(self.symbols))[:, None]
        self.last, factor = self.c[rows, at], self.factor[rows, at]
        ratio = np.ones_like(factor)
        ratio[:, 1:] = factor[:, 1:] / factor[:, :-1]
        ratio = np.nan_to_num(ratio, nan=1.0)  # NaN before the first bar
        self.split = np.abs(ratio - 1) >= SPLIT
        paid = (ratio - 1 >= STEP) & ~self.split
        self.div = np.zeros_like(ratio)
        before = np.roll(self.last, 1, axis=1)
        self.div[paid] = (before * (1 - 1 / ratio))[paid]
        self.cum = self.div.cumsum(axis=1)
        self.first = self.has.argmax(axis=1)
        self.month_ends = [
            i
            for i, day in enumerate(self.dates)
            if i + 1 == len(self.dates) or self.dates[i + 1][:7] != day[:7]
        ]


def market(trial: Trial) -> Market:
    raw, adjusted = load(trial, "raw"), load(trial, "all")
    assert raw.select("symbol", "date").equals(adjusted.select("symbol", "date"))
    raw = raw.with_columns(
        factor=adjusted["close"] / raw["close"],
        dv=(pl.col("close") * pl.col("volume"))
        .rolling_median(DV_BARS, min_samples=1)
        .over("symbol"),
    )
    dates = raw.filter(pl.col("symbol") == "SPY")["date"].to_list()

    def fund(frame: pl.DataFrame, symbol: str) -> dict[str, np.ndarray]:
        own = frame.filter(pl.col("symbol") == symbol)
        assert own["date"].to_list() == dates, f"{symbol} lacks a session"
        return {name: own[name].to_numpy() for name in ("open", "close")}

    prefs = raw.filter(pl.col("symbol").str.contains(".PR", literal=True))
    symbols = sorted(prefs["symbol"].unique())
    # strict: a preferred bar on a day SPY did not trade raises
    si = prefs["symbol"].replace_strict({s: i for i, s in enumerate(symbols)}).to_numpy()
    ti = prefs["date"].replace_strict({d: i for i, d in enumerate(dates)}).to_numpy()

    def dense(name: str) -> np.ndarray:
        out = np.full((len(symbols), len(dates)), np.nan)
        out[si, ti] = prefs[name].to_numpy()
        return out

    return Market(
        dates,
        symbols,
        *(dense(name) for name in ("open", "low", "close", "volume", "factor", "dv")),
        spy=fund(adjusted, "SPY"),
        pff=fund(adjusted, "PFF"),
        spy_raw=fund(raw, "SPY"),
    )


# --- events and placebo pool ---------------------------------------------------------------------


def continues(m: Market, s: int, ref: int, loose: bool = False) -> bool:
    """The symbol carries on another preferred under a new name, as seen on session ``ref``.
    ``loose`` (reported only): any series letter, last bar one to three sessions before."""
    first = m.first[s]
    suffix = m.symbols[s].split(".PR")[1]
    for gap in (1, 2, 3) if loose else (1,):
        if first < gap:
            continue
        ended = m.has[:, first - gap] & ~m.has[:, first - gap + 1 : ref + 1].any(axis=1)
        near = np.abs(m.o[s, first] / m.last[:, first - gap] - 1) <= 0.02
        for other in np.flatnonzero(ended & near):
            if other != s and (loose or m.symbols[other].split(".PR")[1] == suffix):
                return True
    return False


def events(m: Market, p: dict[str, Any], start: int, end: int) -> dict[int, list[int]]:
    """Month-end session -> the symbols (rows, in symbol order) with their event there."""
    out: dict[int, list[int]] = {}
    for s, first in enumerate(m.first):
        T = next((t for t in m.month_ends if t - first >= FIRST_AGE), None)
        if first == 0 or T is None or not start < T <= end:
            continue
        ref = T - p["ref"]
        aged = p["min_age"] <= T - first <= p["max_age"]
        if aged and m.has[s, ref] and not continues(m, s, ref):
            out.setdefault(T, []).append(s)
    return dict(sorted(out.items()))


def pool(m: Market, T: int, ref: int) -> list[int]:
    seasoned = (m.first == 0) | (T - m.first >= POOL_AGE)
    return np.flatnonzero(seasoned & m.has[:, ref] & (m.dv[:, ref] >= POOL_DV)).tolist()


def five(m: Market, found: dict[int, list[int]], offset: int = 0) -> dict[int, list[int]]:
    """At most five a month-end, by the card's seeded draw."""
    return {
        T: rows
        if len(rows) <= SLOTS
        else random.Random(int(m.dates[T].replace("-", "")) + offset).sample(rows, SLOTS)
        for T, rows in found.items()
    }


def drawn(
    pools: dict[int, list[int]], found: dict[int, list[int]], seed: int
) -> dict[int, list[int]]:
    """One seed's placebo set; its first five a month-end are the seed's account."""
    rng = random.Random(seed)
    return {T: rng.sample(pools[T], len(rows)) for T, rows in found.items()}


# --- one order -----------------------------------------------------------------------------------


@dataclass
class Slot:
    s: int
    T: int
    status: str = "unfilled"  # or filled, dear (a share over the slot), split
    limit: float = 0.0  # as first placed
    shares: int = 0
    buys: list[tuple[int, int, float]] = field(default_factory=list)  # session, shares, price
    at_open: list[bool] = field(default_factory=list)
    # session, shares, price, dividends a share, moment
    sells: list[tuple[int, int, float, float, str]] = field(default_factory=list)
    marks: list[tuple[int, float]] = field(default_factory=list)  # value held at a close
    ended: bool = False  # the bars ended while held
    cut: bool = False  # still held at the window's end, closed there at the last close

    @property
    def filled(self) -> int:
        return sum(n for _, n, _ in self.buys)

    @property
    def cost(self) -> float:
        return sum(n * price for _, n, price in self.buys)


def trade(
    m: Market,
    s: int,
    T: int,
    p: dict[str, Any],
    slot: float,
    end: int,
    *,
    us: tuple[float, float, float] = (U, U, U),  # first and second working open, exit open
    cap: float = 0.05,
    through: float = 0.001,
    slip: float = 0.0,
) -> Slot:
    out, ref, exit_day = Slot(s, T), T - p["ref"], T - p["exit_before"]
    if m.split[s, ref + 1 : exit_day + 1].any():
        out.status = "split"
        return out
    limit = floor(m.c[s, ref] * (1 - p["below"]) * 100 + 1e-9) / 100
    out.limit, out.shares = limit, floor(slot / limit)
    if not out.shares:
        out.status = "dear"
        return out
    left = out.shares
    for t, u in ((ref + 1, us[0]), (ref + 2, us[1])):
        if m.div[s, t] > 0:
            limit = floor((limit - m.div[s, t]) * 100 + 1e-9) / 100
        if not left or not m.has[s, t]:
            continue
        o = m.o[s, t]
        n, price = buy_limit_fill(
            limit,
            open=o,
            low=m.lo[s, t],
            volume=m.v[s, t],
            shares=left,
            participation=cap,
            through=through,
        )
        if n:
            opened = bool(o <= limit)
            out.buys.append((t, n, float(min(o * (1 + u), limit) if opened else price)))
            out.at_open.append(opened)
            left -= n
    if not out.buys:
        return out
    out.status = "filled"

    held, missing = 0, 0
    bought = {t: n for t, n, _ in out.buys}
    base, total = 0.0, 0  # shares-weighted dividend level at the fills
    for t in range(out.buys[0][0], end + 1):
        if m.split[s, t]:  # only a late exit can meet one: the tested sessions are above
            out.status = "split"
            return out
        if t in bought:
            held += bought[t]
            total += bought[t]
            base += bought[t] * m.cum[s, t]
        has = m.has[s, t]
        # the feed prints zero-volume bars for some symbols after their last trade
        missing = 0 if has and m.v[s, t] > 0 else missing + 1
        paid = m.cum[s, t] - base / total
        sold, price, moment = 0, 0.0, "close"
        if missing == GAP:
            sold, price, out.ended = held, m.last[s, t], True
        elif t >= exit_day and has:
            sold = min(held, floor(cap * m.v[s, t]))
            if p["exit"] == "open" and t == exit_day:
                price, moment = m.o[s, t] * (1 - us[2]), "open"
            else:
                price = m.c[s, t] * (1 - slip)
        if t == end and sold < held:
            if sold:
                out.sells.append((t, sold, float(price), float(paid), moment))
                held -= sold
            sold, price, moment, out.cut = held, m.last[s, t], "close", True
        if sold:
            out.sells.append((t, sold, float(price), float(paid), moment))
            held -= sold
        if not held:
            return out
        out.marks.append((t, float(held * (m.last[s, t] + paid))))
    raise AssertionError("a holding outlived the window")


def net_excess(m: Market, slot: Slot, bench: dict[str, np.ndarray]) -> float:
    """The card's net slot excess: the preferred less ``bench`` from the close of the fill
    session to the exit moment, less four sides of cost; shares-weighted over fills and sales."""
    total, out = slot.filled, 0.0
    for t, n, paid in slot.buys:
        for x, k, price, _, moment in slot.sells:
            dividends = m.cum[slot.s, x] - m.cum[slot.s, t]
            own = (price + dividends) / paid
            out += n * k / total**2 * (own - bench[moment][x] / bench["close"][t])
    return float(out - 4 * COST_PER_SIDE)


# --- the account ---------------------------------------------------------------------------------


def run_account(
    m: Market,
    orders: dict[int, list[int]],
    p: dict[str, Any],
    start: int,
    end: int,
    *,
    whole: bool = False,
    draws: dict[int, list[tuple[bool, tuple[float, float, float]]]] | None = None,
    **how: Any,
) -> dict[str, Any]:
    """SPY held, with each filled order paid out of it. ``draws`` gives each order of a month-end
    whether it is missed and its open-fill distances. ``whole``: SPY legs in whole shares."""
    n = len(m.dates)
    units, cash, marks = np.zeros(n), np.zeros(n), np.zeros(n)
    units[start] = ACCOUNT / m.spy["close"][start]
    slots: list[Slot] = []
    idle = 0.0  # cash left by whole-share legs
    for T, rows in orders.items():
        ref = T - p["ref"]
        assert ref >= start
        equity = units[: ref + 1].sum() * m.spy["close"][ref] + cash[: ref + 1].sum() + marks[ref]
        new = []
        for j, s in enumerate(rows):
            missed, us = draws[T][j] if draws else (False, how.get("us", (U, U, U)))
            if not missed:
                new.append(trade(m, s, T, p, equity / SLOTS, end, **how | {"us": us}))
        slots += new
        flows = []
        for slot in new:
            if slot.status == "filled":
                flows += [(t, "close", -k * px * (1 + COST_PER_SIDE)) for t, k, px in slot.buys]
                flows += [
                    (t, moment, k * (px * (1 - COST_PER_SIDE) + paid))
                    for t, k, px, paid, moment in slot.sells
                ]
                for t, value in slot.marks:
                    marks[t] += value
        for t, moment, dollars in sorted(flows):
            adjusted, raw = m.spy[moment][t], m.spy_raw[moment][t]
            side = 1 + COST_PER_SIDE if dollars > 0 else 1 - COST_PER_SIDE
            if whole:  # sell just enough, buy back what the cash covers
                shares = (idle + dollars) / (raw * side)
                shares = floor(shares) if dollars > 0 else min(0, floor(shares))
                left = idle + dollars - shares * raw * side
                cash[t] += left - idle
                idle = left
                units[t] += shares * raw / adjusted
            else:
                units[t] += dollars / (side * adjusted)
    held = units.cumsum()
    curve = (held * m.spy["close"] + cash.cumsum() + marks)[start : end + 1]
    index = m.spy["close"][start : end + 1] / m.spy["close"][start] * ACCOUNT
    years = (date.fromisoformat(m.dates[end]) - date.fromisoformat(m.dates[start])).days / 365.25

    def annual(line: np.ndarray) -> float:
        return float((line[-1] / line[0]) ** (1 / years) - 1)

    status = Counter(slot.status for slot in slots)
    return {
        "orders": len(slots),
        "trades": status["filled"],
        "skipped_dear": status["dear"],
        "skipped_split": status["split"],
        "net_return": float(curve[-1] / ACCOUNT - 1),
        "spy_return": float(index[-1] / ACCOUNT - 1),
        "excess": 100 * (annual(curve) - annual(index)),
        "excess_dollars": float(curve[-1] - index[-1]),
        "share_of_money_in_slots": float((marks[start : end + 1] / curve).mean()),
        "least_spy_share_of_account": float(
            (held * m.spy["close"])[start : end + 1].min() / ACCOUNT
        ),
        "slots": slots,
        "curve": curve,
        "index": index,
    }


NUMBERS = (
    *("orders", "trades", "skipped_dear", "skipped_split", "net_return", "spy_return"),
    *("excess", "excess_dollars", "share_of_money_in_slots", "least_spy_share_of_account"),
)


# --- reports -------------------------------------------------------------------------------------


def without_best(values: Any) -> float:
    return float(np.sort(values)[:-BEST].mean()) if len(values) > BEST else 0.0


def describe(values: Any, months: Any) -> dict[str, Any]:
    values, months = np.asarray(values, dtype=float), list(months)
    if not len(values):
        return {"n": 0}
    return {
        "n": len(values),
        "mean": float(values.mean()),
        "median": float(np.median(values)),
        "share_above_zero": float((values > 0).mean()),
        "t_by_month_end": _t_by_month(months, values) if len(set(months)) > 1 else None,
        "mean_without_best_3": without_best(values),
    }


def name_kind(name: str) -> str:
    """The card's split of the name text; from later snapshots, so reported and never traded on."""
    n = name.lower()
    if any(w in n for w in ("equity unit", "corporate unit")):  # not a partnership's preferred
        return "units"
    if any(w in n for w in ("fund", "gabelli", "gdl", "priority income", "highland", "trust inc")):
        return "fund"
    if "onvertible" in n:
        return "convertible"
    return "notes" if "notes" in n or "debenture" in n else "plain"


def names() -> dict[str, str]:
    with (DATA / "symbols.csv").open() as handle:
        return {row["alpaca"]: row["name"] for row in csv.DictReader(handle)}


def signal_mean(
    m: Market, found: dict[int, list[int]], p: dict[str, Any], end: int, **how: Any
) -> list[tuple[int, float]]:
    """(month-end, net slot excess) of every filled signal, slots ignored."""
    slots = [trade(m, s, T, p, SIGNAL_SLOT, end, **how) for T, rows in found.items() for s in rows]
    return [(slot.T, net_excess(m, slot, m.spy)) for slot in slots if slot.status == "filled"]


def mean(values: Any) -> float:
    return float(np.mean(values)) if len(values) else 0.0


def signal_table(
    m: Market, found: dict[int, list[int]], p: dict[str, Any], end: int, text: dict[str, str]
) -> list[dict[str, Any]]:
    """One row a signal, slots ignored, filled or not."""
    out = []
    for T, rows in found.items():
        ref, x = T - p["ref"], T - p["exit_before"]
        for s in rows:
            slot = trade(m, s, T, p, SIGNAL_SLOT, end)
            filled = slot.status == "filled"
            at_open = p["exit"] == "open"
            price = m.o[s, x] if at_open and m.has[s, x] else m.last[s, x]
            paper = (price + m.cum[s, x] - m.cum[s, ref]) / m.c[s, ref]
            spy = m.spy[p["exit"]][x] / m.spy["close"][ref]
            before = np.nan_to_num(m.v[s, T - 5 : T])
            symbol = m.symbols[s]
            out.append(
                {
                    "symbol": symbol,
                    "name": text.get(symbol, ""),
                    "T": m.dates[T],
                    "age": int(T - m.first[s]),
                    "status": slot.status,
                    "first_fill": ("open" if slot.at_open[0] else "limit") if filled else None,
                    "in_full": slot.filled == slot.shares if filled else None,
                    "net": net_excess(m, slot, m.spy) if filled else None,
                    "net_over_pff": net_excess(m, slot, m.pff) if filled else None,
                    "paper": None if slot.status == "split" else float(paper - spy),
                    "volume_on_T": float(np.nan_to_num(m.v[s, T]) / np.median(before))
                    if np.median(before) > 0
                    else None,
                    "kind": name_kind(text.get(symbol, "")),
                    "dollar_volume": float(m.dv[s, ref]),
                    "loose_symbol_change": continues(m, s, ref, loose=True),
                    "ended": slot.ended,
                    "cut": slot.cut,
                }
            )
    return out


def evaluate(m: Market, number: int, start: int, end: int) -> dict[str, Any]:
    """One variant: the base account, its 200 placebo accounts and sets, and the card's reports."""
    p = VARIANTS[number]
    found = events(m, p, start, end)
    orders = five(m, found)
    base = run_account(m, orders, p, start, end)
    rows = signal_table(m, found, p, end, names())
    filled = [row for row in rows if row["status"] == "filled"]
    nets = np.array([row["net"] for row in filled])

    pools = {T: pool(m, T, T - p["ref"]) for T in found}
    accounts, sets = [], []
    for seed in SEEDS:
        picks = drawn(pools, found, seed)
        firsts = {T: chosen[:SLOTS] for T, chosen in picks.items()}
        accounts.append(run_account(m, firsts, p, start, end))
        sets.append([net for _, net in signal_mean(m, picks, p, end)])
    others = np.array([account["excess"] for account in accounts])
    set_means = np.array([mean(one) for one in sets])
    trimmed = np.array([without_best(one) for one in sets])

    def part(keep: Any) -> dict[str, Any]:
        kept = [row for row in filled if keep(row)]
        return describe([row["net"] for row in kept], [row["T"] for row in kept])

    def paper(keep: Any) -> dict[str, Any]:
        kept = [row for row in rows if row["paper"] is not None and keep(row)]
        return describe([row["paper"] for row in kept], [row["T"] for row in kept])

    offered = [row["net"] or 0.0 for row in rows if row["status"] in ("filled", "unfilled")]
    footprint = [row["volume_on_T"] for row in rows if row["volume_on_T"] is not None]
    attacks = {}
    for label, how in {
        "fills only 0.5% through the limit": {"through": 0.005},
        "open fills pay the open": {"us": (0.0, 0.0, 0.0)},
        "closing exits 0.2% under the close": {"slip": 0.002},
    }.items():
        account = run_account(m, orders, p, start, end, **how)
        hit = signal_mean(m, found, p, end, **how)
        attacks[label] = {
            "account_excess": account["excess"],
            "account_trades": account["trades"],
            "all_signals_n": len(hit),
            "all_signals_mean": mean([net for _, net in hit]),
        }
    whole = run_account(m, orders, p, start, end, whole=True)
    attacks["SPY legs in whole shares"] = {
        "account_excess": whole["excess"],
        "account_trades": whole["trades"],
        "all_signals_n": None,  # a slot return has no share rounding
        "all_signals_mean": None,
    }
    losses = [
        (slot_dollars(slot), m.symbols[slot.s], m.dates[slot.T])
        for slot in base["slots"]
        if slot.status == "filled"
    ]
    return {
        "variant": number,
        "params": p,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "month_ends": len(found),
        "signals": len(rows),
        "signals_by_status": dict(Counter(row["status"] for row in rows)),
        **{name: base[name] for name in NUMBERS},
        "placebo_share": float((others < base["excess"]).mean()),
        "placebo_excess_median": float(np.median(others)),
        "placebo_trades_median": float(np.median([a["trades"] for a in accounts])),
        "placebo_pool": {
            "least": min(map(len, pools.values())),
            "most": max(map(len, pools.values())),
        },
        "placebo_skipped_split": sum(a["skipped_split"] for a in accounts),
        "placebo_skipped_dear": sum(a["skipped_dear"] for a in accounts),
        "placebo_bars_ended": sum(slot.ended for a in accounts for slot in a["slots"]),
        "bars_ended": [m.symbols[slot.s] for slot in base["slots"] if slot.ended],
        "closed_at_window_end": [m.symbols[slot.s] for slot in base["slots"] if slot.cut],
        "all_signals": {
            **describe(nets, [row["T"] for row in filled]),
            "placebo_sets_mean": float(set_means.mean()),
            "mean_matched_excess": mean(nets) - float(set_means.mean()),
            "share_of_placebo_sets_below": float((set_means < mean(nets)).mean()),
            "placebo_sets_median_without_best_3": float(np.median(trimmed)),
            "over_pff": describe(
                [row["net_over_pff"] for row in filled], [row["T"] for row in filled]
            ),
            "per_order_offered": mean(offered),
            "by_year": {
                year: part(lambda row, year=year: row["T"][:4] == year)
                for year in sorted({row["T"][:4] for row in rows})
            },
            "from_2022": part(lambda row: row["T"] >= "2022"),
            "first_fill_at_open": part(lambda row: row["first_fill"] == "open"),
            "first_fill_at_limit": part(lambda row: row["first_fill"] == "limit"),
            "by_kind": {
                kind: part(lambda row, kind=kind: row["kind"] == kind)
                for kind in ("plain", "fund", "notes", "convertible", "units")
            },
            "dollar_volume_1m_or_more": part(lambda row: row["dollar_volume"] >= 1e6),
            "dollar_volume_under_1m": part(lambda row: row["dollar_volume"] < 1e6),
            "without_loose_symbol_changes": part(lambda row: not row["loose_symbol_change"]),
        },
        "paper_return_over_spy_no_costs": {
            "filled": paper(lambda row: row["status"] == "filled"),
            "unfilled": paper(lambda row: row["status"] == "unfilled"),
            "filled_at_open": paper(lambda row: row["first_fill"] == "open"),
            "filled_at_limit": paper(lambda row: row["first_fill"] == "limit"),
        },
        "volume_on_T_over_the_five_sessions_before": {
            "n": len(footprint),
            "median": median(footprint) if footprint else None,
            "share_three_times_or_more": mean(np.array(footprint) >= 3),
        },
        "attacks": attacks,
        "worst_drop": _worst_drop(base["curve"]),
        "spy_worst_drop": _worst_drop(base["index"]),
        "largest_trade_loss": min(losses, default=None),
        "placebo_excess": others.tolist(),
        "signal_table": rows,
    }


def slot_dollars(slot: Slot) -> float:
    """Dollars made on the preferred leg alone, after its own costs."""
    got = sum(k * (px * (1 - COST_PER_SIDE) + paid) for _, k, px, paid, _ in slot.sells)
    return got - slot.cost * (1 + COST_PER_SIDE)


def marks_met(row: dict[str, Any]) -> dict[str, bool]:
    """The card's ``extra_ok`` conditions (the judged window's; in tuning they are reported)."""
    every = row["all_signals"]
    late = every["from_2022"]
    return {
        "68+ trades": row["trades"] >= MIN_TRADES,
        "mean net slot excess > 0": every.get("mean", 0.0) > 0,
        "mean matched slot excess > 0": every["mean_matched_excess"] > 0,
        "above the placebo median without the best three": every.get("mean_without_best_3", 0.0)
        > every["placebo_sets_median_without_best_3"],
        "account excess > 0 with fills only 0.5% through": row["attacks"][
            "fills only 0.5% through the limit"
        ]["account_excess"]
        > 0,
        "2022-25 mean > 0 on 29+ filled signals": late["n"] >= MIN_LATE and late["mean"] > 0,
    }


def choose(rows: dict[int, dict[str, Any]]) -> int:
    """The default, unless an eligible challenger beats it on all three of the card's figures."""

    def figures(row: dict[str, Any]) -> tuple[float, float, float]:
        return row["excess"], row["all_signals"]["mean_matched_excess"], row["placebo_share"]

    excess, matched, share = figures(rows[1])
    better = []
    for number, row in rows.items():
        a, b, c = figures(row)
        if row["trades"] >= MIN_TUNE_TRADES and a > excess and b > matched and c >= share:
            better.append((-b, number))
    return min(better)[1] if better else 1


def paired(m: Market, number: int, start: int, end: int) -> dict[str, Any]:
    p = VARIANTS[number]
    found = events(m, p, start, end)
    pools = {T: pool(m, T, T - p["ref"]) for T in found}
    rows = []
    for seed in PAIRED_SEEDS:
        rng = random.Random(seed)
        how = {
            "cap": rng.choice((0.025, 0.05, 0.10)),
            "through": rng.choice((0.0005, 0.001, 0.002)),
        }
        draws = {
            T: [
                (rng.random() < 0.10, tuple(rng.uniform(*U_RANGE) for _ in range(3)))
                for _ in range(SLOTS)
            ]
            for T in found
        }
        rule = five(m, found, 100_000_000 * (seed + 1))
        other = {T: picks[:SLOTS] for T, picks in drawn(pools, found, seed).items()}
        a, b = (
            run_account(m, orders, p, start, end, draws=draws, **how) for orders in (rule, other)
        )
        rows.append(
            {"seed": seed, **how, "excess": a["excess"], "placebo_excess": b["excess"]}
            | {"trades": a["trades"], "placebo_trades": b["trades"]}
        )
    excess = [row["excess"] for row in rows]
    return {
        "median_excess": median(excess),
        "worst_excess": min(excess),
        "share_ahead_of_spy": mean([x > 0 for x in excess]),
        "share_ahead_of_paired_placebo": mean(
            [row["excess"] > row["placebo_excess"] for row in rows]
        ),
        "histories": rows,
    }


def details(m: Market, number: int, start: int, end: int) -> dict[str, Any]:
    """The by-year table, the paired histories and the trade list of the chosen variant."""
    p, text = VARIANTS[number], names()
    base = run_account(m, five(m, events(m, p, start, end)), p, start, end)
    curve, index = base["curve"], base["index"]
    by_year = []
    for year in sorted({day[:4] for day in m.dates[start + 1 : end + 1]}):
        inside = [t - start for t in range(start + 1, end + 1) if m.dates[t][:4] == year]
        first, last = inside[0] - 1, inside[-1]
        account, spy = curve[last] / curve[first] - 1, index[last] / index[first] - 1
        trades = [
            slot
            for slot in base["slots"]
            if slot.status == "filled" and m.dates[slot.T][:4] == year
        ]
        by_year.append(
            {"year": year, "account": float(account), "spy": float(spy)}
            | {"excess": float(account - spy), "trades": len(trades)}
        )
    return {
        "by_year": by_year,
        "paired_histories": paired(m, number, start, end),
        "trade_list": [
            {
                "symbol": m.symbols[slot.s],
                "name": text.get(m.symbols[slot.s], ""),
                "first_bar": m.dates[m.first[slot.s]],
                "month_end": m.dates[slot.T],
                "signal_time": f"{m.dates[slot.T - p['ref']]} close",
                "order_day": m.dates[slot.T - p["ref"] + 1],
                "limit": slot.limit,
                "shares_ordered": slot.shares,
                "status": slot.status,
                "fills": [
                    {"day": m.dates[t], "shares": n, "price": px, "at": "open" if o else "limit"}
                    for (t, n, px), o in zip(slot.buys, slot.at_open, strict=True)
                ],
                "sales": [
                    {"day": m.dates[t], "shares": n, "price": px, "dividends": paid, "at": moment}
                    for t, n, px, paid, moment in slot.sells
                ],
                "net_slot_excess": net_excess(m, slot, m.spy) if slot.status == "filled" else None,
                "preferred_leg_dollars": slot_dollars(slot) if slot.status == "filled" else None,
                "bars_ended": slot.ended,
            }
            for slot in base["slots"]
        ],
    }


# --- stages --------------------------------------------------------------------------------------


def selfcheck() -> None:
    """The engine on made-up bars: costs, a 1% rise, an unfilled order, a dividend, the caps, the
    end of a symbol's bars and the choice of events."""
    days = [f"2019-01-{d:02d}" for d in range(1, 11)] + [f"2019-02-{d:02d}" for d in range(1, 21)]
    n = len(days)

    def made(close: Any, volume: float = 1e6, low: Any = None, factor: Any = 1.0) -> Market:
        c = np.broadcast_to(np.asarray(close, dtype=float), (1, n)).copy()
        flat = {"open": np.full(n, 100.0), "close": np.full(n, 100.0)}
        lows = c.copy() if low is None else np.full((1, n), float(low))
        v = np.where(np.isnan(c), np.nan, volume)
        f = np.broadcast_to(np.asarray(factor, dtype=float), (1, n)).copy()
        return Market(days, ["X.PRA"], c.copy(), lows, c, v, f, c * v, flat, flat, flat)

    T, end = 19, n - 1
    zero = {"us": (0.0, 0.0, 0.0)}
    m = made(25.0)
    flat = trade(m, 0, T, DEFAULT, 3000, end)
    assert flat.shares == flat.filled == 120 and flat.buys == [(15, 120, 25.0)]
    assert flat.sells[0][:3] == (18, 120, 25.0) and abs(net_excess(m, flat, m.spy) + 0.004) < 1e-12
    account = run_account(m, {T: [0]}, DEFAULT, 0, end)
    assert abs(account["curve"][-1] - (ACCOUNT - 0.004 * 3000)) < 0.02
    up = np.full(n, 25.0)
    up[18:] = 25.25
    m = made(up)
    assert abs(net_excess(m, trade(m, 0, T, DEFAULT, 3000, end), m.spy) - 0.006) < 1e-12
    gain = run_account(m, {T: [0]}, DEFAULT, 0, end)["curve"][-1] - account["curve"][-1]
    assert abs(gain - 30) < 0.1
    risen = np.full(n, 25.0)
    risen[15:] = 26.0
    m = made(risen)
    assert trade(m, 0, T, DEFAULT, 3000, end).status == "unfilled"
    assert run_account(m, {T: [0]}, DEFAULT, 0, end)["curve"][-1] == ACCOUNT

    # an open under the limit pays up to 0.5% more, never over the limit
    m = made(np.where(np.arange(n) >= 15, 24.0, 25.0))
    assert abs(trade(m, 0, T, DEFAULT, 3000, end).buys[0][2] - 24.12) < 1e-9
    m = made(np.where(np.arange(n) >= 15, 24.95, 25.0))
    assert trade(m, 0, T, DEFAULT, 3000, end).buys[0][2] == 25.0
    # a $0.40 dividend ex on T-1: the price falls by it, the holding does not lose it
    ex = np.arange(n) >= 18
    m = made(np.where(ex, 24.6, 25.0), factor=np.where(ex, 1.0, 24.6 / 25.0))
    assert abs(net_excess(m, trade(m, 0, T, DEFAULT, 3000, end, **zero), m.spy) + 0.004) < 1e-9
    # ex on T-4: the limit falls with it, and the buyer does not receive it
    ex = np.arange(n) >= 15
    m = made(np.where(ex, 24.6, 25.0), factor=np.where(ex, 1.0, 24.6 / 25.0))
    slot = trade(m, 0, T, DEFAULT, 3000, end)
    assert abs(slot.buys[0][2] - 24.6) < 0.011 and slot.sells[0][3] == 0.0
    # 5% of 1,000 shares a day: two fills of 50, then two sales of 50
    m = made(25.0, volume=1000)
    slot = trade(m, 0, T, DEFAULT, 3000, end)
    assert [b[1] for b in slot.buys] == [50, 50] and [x[:2] for x in slot.sells] == [
        (18, 50),
        (19, 50),
    ]
    # bars that end while held close at the last close on the fifth session without one
    m = made(np.where(np.arange(n) > 16, np.nan, 25.0))
    slot = trade(m, 0, T, DEFAULT, 3000, end)
    assert slot.ended and slot.sells == [(21, 120, 25.0, 0.0, "close")]
    # the same when the bars run on at volume 0
    m = made(25.0)
    m.v[0, 17:] = 0
    slot = trade(m, 0, T, DEFAULT, 3000, end)
    assert slot.ended and slot.sells == [(21, 120, 25.0, 0.0, "close")]
    # a first bar 6 sessions before the month-end is an event there; 5 waits for the next
    for first, want in ((3, {9: [0]}), (4, {end: [0]}), (24, {})):
        m = made(np.where(np.arange(n) < first, np.nan, 25.0))
        assert events(m, DEFAULT, 0, end) == want, (first, want)
    twin = made(25.0)
    c = np.vstack(
        [np.where(np.arange(n) < 15, 25.0, np.nan), np.where(np.arange(n) < 15, np.nan, 25.0)]
    )
    twin = Market(days, ["OLD.PRA", "NEW.PRA"], c, c, c, c * 1e4, c / c, c, *[twin.spy] * 3)
    assert not events(twin, DEFAULT, 0, end), "a symbol change read as a new issue"


def window(m: Market, trial: Trial) -> tuple[int, int]:
    """The session at whose close the account opens and the last session."""
    if trial.visible_end == trial.protocol.dev_end:
        return m.dates.index(TUNE_OPEN), len(m.dates) - 1
    first, last = trial.open_window
    start = max(i for i, day in enumerate(m.dates) if day < first.isoformat())
    return start, max(i for i, day in enumerate(m.dates) if day <= last.isoformat())


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def developing(trial: Trial) -> Market:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    m = market(trial)
    assert m.dates[-1] <= dev_end.isoformat() == "2019-12-31", f"read {m.dates[-1]}"
    return m


def checks(trial: Trial) -> None:
    """The card's checks before tuning; no return of the rule is read."""
    m = developing(trial)
    start, end = window(m, trial)
    failed = []

    def test(ok: bool, text: str) -> str:
        if not ok:
            failed.append(text)
        return f"- {'ok' if ok else 'FAILED'}: {text}"

    spy = m.spy["close"][m.dates.index("2019-12-31")] / m.spy["close"][m.dates.index("2018-12-31")]
    lines = ["# new_preferred_month_end: checks before tuning", "", "## 1. SPY", ""]
    lines.append(test(1.305 <= spy <= 1.32, f"2019 total return {spy - 1:+.2%} (30.5% to 32.0%)"))
    lines += ["", "## 2. Counts on 2019", ""]
    for number, p in VARIANTS.items():
        found = events(m, p, start, end)
        slots = [trade(m, s, T, p, SIGNAL_SLOT, end) for T, rows in found.items() for s in rows]
        account = run_account(m, five(m, found), p, start, end)
        got = len(slots), sum(slot.status == "filled" for slot in slots)
        want = CARD_COUNTS[number]
        near = all(abs(a - b) <= 2 for a, b in zip(got, want, strict=True))
        lines.append(
            test(
                near,
                f"variant {number}: events {got[0]} (card {want[0]}), filled {got[1]} (card "
                f"{want[1]}), month-ends {len(found)}; orders after five slots "
                f"{account['orders']}, trades {account['trades']}; statuses "
                f"{dict(Counter(slot.status for slot in slots))}",
            )
        )
    found = events(m, DEFAULT, start, end)
    pools = {T: pool(m, T, T - 5) for T in found}
    lines.append(f"- by month-end { ({m.dates[T]: len(rows) for T, rows in found.items()}) }")
    lines.append(f"- placebo pool { ({m.dates[T]: len(rows) for T, rows in pools.items()}) }")

    a, b = m.dates.index("2019-01-02"), m.dates.index("2019-12-31")
    whole = [s for s in range(len(m.symbols)) if m.first[s] < a and m.has[s, b]]
    steps = Counter(int((m.div[s, a : b + 1] > 0).sum()) for s in whole)
    lines += ["", "## 3. Dividends", ""]
    lines.append(
        test(
            steps[4] >= 350,
            f"{steps[4]} of {len(whole)} preferreds show four steps in 2019 (350 or more); all "
            f"{dict(sorted(steps.items()))}",
        )
    )
    rng, worst, paying = random.Random(SEED), 0.0, 0
    for _ in range(20):
        T = rng.choice(sorted(found))
        s = rng.choice([s for s in pools[T] if m.has[s, T - 1]])
        r, x = T - 5, T - 1
        ours = (m.c[s, x] + m.cum[s, x] - m.cum[s, r]) / m.c[s, r]
        theirs = m.c[s, x] * m.factor[s, x] / (m.c[s, r] * m.factor[s, r])
        gap = abs(ours - theirs)
        paying += m.cum[s, x] > m.cum[s, r]
        worst = max(worst, gap)
        lines.append(f"- {m.symbols[s]} {m.dates[r]} to {m.dates[x]}: gap {gap:.3%}")
    lines.append(test(worst <= 0.0015, f"largest gap {worst:.3%} (0.15%); {paying} windows paid"))

    lines += ["", "## 4. Engine self-checks", "", "- ok: asserts, run before every stage"]
    lines += ["", "## 5. Ten fills", ""]
    slots = [trade(m, s, T, DEFAULT, SIGNAL_SLOT, end) for T, rows in found.items() for s in rows]
    slots = [slot for slot in slots if slot.status == "filled"]
    for slot in random.Random(SEED).sample(slots, 10):
        (t, k, px), opened = slot.buys[0], slot.at_open[0]
        lines.append(
            f"- {m.symbols[slot.s]} T {m.dates[slot.T]}: close of {m.dates[slot.T - 5]} "
            f"{m.c[slot.s, slot.T - 5]:.4f}, limit {slot.limit:.2f} | {m.dates[t]} open "
            f"{m.o[slot.s, t]:.4f} low {m.lo[slot.s, t]:.4f} volume {m.v[slot.s, t]:,.0f} | {k} of "
            f"{slot.shares} at {px:.4f} ({'open plus u' if opened else 'limit'}; needs low "
            f"{slot.limit * 0.999:.4f})"
        )
    lines += ["", f"Newest date read {m.dates[-1]}.", ""]
    lines.append(f"Result: {'FAILED: ' + '; '.join(failed) if failed else 'all passed'}")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "checks.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    if failed:
        raise SystemExit("a check failed: stop and report")


def _line(row: dict[str, Any]) -> str:
    every = row["all_signals"]
    return (
        f"variant {row['variant']}: signals {row['signals']}, orders {row['orders']}, trades "
        f"{row['trades']}, net {row['net_return']:+.2%}, SPY {row['spy_return']:+.2%}, excess "
        f"{row['excess']:+.3f} pts/yr (${row['excess_dollars']:+.0f}), ahead of "
        f"{row['placebo_share']:.1%} of placebos (median {row['placebo_excess_median']:+.3f}) | "
        f"all signals n {every['n']}, mean {every.get('mean', 0):+.3%}, median "
        f"{every.get('median', 0):+.3%}, t {every.get('t_by_month_end')}, matched "
        f"{every['mean_matched_excess']:+.3%}"
    )


def tune(trial: Trial) -> None:
    ready = OUT / "checks.md"
    if not ready.exists() or "Result: all passed" not in ready.read_text():
        raise SystemExit("run checks first (card, Checks before tuning)")
    began = time.time()
    m = developing(trial)
    start, end = window(m, trial)
    rows = {}
    for number, p in VARIANTS.items():
        rows[number] = row = evaluate(m, number, start, end)
        row["eligible"] = row["trades"] >= MIN_TUNE_TRADES
        trial.tune(
            p,
            note=f"variant {number}: {row['trades']} trades, excess {row['excess']:+.2f} pts/yr, "
            f"ahead of {row['placebo_share']:.1%} of placebos, mean net slot excess "
            f"{row['all_signals'].get('mean', 0.0):+.2%}, matched "
            f"{row['all_signals']['mean_matched_excess']:+.2%}",
        )
        print(_line(row), flush=True)
    chosen = choose(rows)
    gate = {
        "account excess > 0": rows[chosen]["excess"] > 0,
        "ahead of 70% of placebos": rows[chosen]["placebo_share"] >= GATE_SHARE,
    }
    met = all(gate.values())
    payload = {
        "trial": NAME,
        "newest_date_read": m.dates[-1],
        "chosen_variant": chosen,
        "chosen_params": VARIANTS[chosen],
        "gate": gate,
        "gate_met": met,
        # the judged window's conditions on 2019: reported, not part of the gate
        "pass_mark_conditions_on_2019": marks_met(rows[chosen]),
        "variants": list(rows.values()),
        "chosen_details": details(m, chosen, start, end),
        "seconds": round(time.time() - began),
    }
    _write("tune.json", payload)
    print(f"chosen variant {chosen}; gate {gate}: {'met' if met else 'NOT met: ended in tuning'}")


def judge(trial: Trial) -> None:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit("the tuning gate is not met: the trial ended in tuning, nothing is frozen")
    number = tuned["chosen_variant"]
    p = VARIANTS[number]
    if trial.state != "open":  # open: a run that died after its freeze resumes the same block
        trial.freeze(p)
    first, last = trial.open_window
    m = market(trial)
    assert m.dates[-1] <= last.isoformat(), f"judging read {m.dates[-1]}, after {last}"
    start, end = window(m, trial)
    row = evaluate(m, number, start, end)
    extra = marks_met(row)
    payload = {
        "trial": NAME,
        "window": [first.isoformat(), last.isoformat()],
        "newest_date_read": m.dates[-1],
        "result": None,
        "gate": {
            "excess > 0": row["excess"] > 0,
            "placebo_share": row["placebo_share"],
            "pass_at": PASS,
            "shadow_at": SHADOW,
            "extra": extra,
            "extra_ok": all(extra.values()),
        },
        **row,
        **details(m, number, start, end),
    }
    _write("judge.json", payload)  # before the record, so a failed write leaves the block open
    payload["result"] = result = trial.record(
        params=p,
        excess=row["excess"],
        placebo_share=row["placebo_share"],
        extra_ok=all(extra.values()),
        note=f"variant {number}: {row['trades']} trades, mean net slot excess "
        f"{row['all_signals'].get('mean', 0.0):+.2%}, extra {extra}",
    )
    _write("judge.json", payload)
    print(_line(row))
    print(f"{result}: {extra}")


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
            max_variants=len(VARIANTS),
        )


if __name__ == "__main__":
    stages = {"checks": checks, "tune": tune, "judge": judge}
    stage = stages.get(sys.argv[1] if len(sys.argv) == 2 else "")
    if stage is None:
        raise SystemExit("usage: python -m trials.new_preferred_month_end.run checks|tune|judge")
    selfcheck()
    stage(open_trial())
