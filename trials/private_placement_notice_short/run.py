"""private_placement_notice_short: sell short a listed company the session after its Form D
(the notice of a private sale of shares or notes), paired with an equal purchase of SPY, and
cover 60 sessions later.

The rule, its three tuning variants, the selection rule, the checks, the tuning gate and the
pass mark are fixed in ``card.md`` (written 2026-12-20 before any run); this script implements
that card and nothing else. Backtest only: no short order goes to any account.

The engine is that of ``trials/acquirer_s4_registration_short/run.py``, imported as the card
says: the limit sale, the SPY pair, the slots, the bars-end rule, the placebo accounts, the
all-signals table and the borrow-fee table are its functions. Written here is what differs:
the event (Form D), the ticker guard, 61 bars in place of a year of bars, the holds, the marks,
the split at $25 million a day and the seed.

Rule (default): a Form D (not D/A) by a company with no blank-cheque name and no 424B4 or 424B1
in the prior 1,100 days; its Form 4 ticker of the time (no other company's Form 4 naming that
ticker in the prior 400 days) a common stock with 61 bars, $5 or more and $10 million a day. On
the next session a sell-short limit at 0.97 x the last close for 5% of the account, ten slots,
open shorts at most half the account, each short paired with SPY of equal size; cover at the
close 60 sessions later. 10 bps a side on both legs, the sale 0.3% to 0.7% under the open and
the cover the same distance over the close, a borrow fee of 1% a year. $15,000, whole shares,
no stop. Variants: hold 60 (default), 120, 40.

Pass mark: 2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess
over SPY > 0; beats 90% of 200 placebo accounts of same-day shorts matched on 60-session return
and volatility fifths = pass, 70% = shadow candidate; needs 85+ trades (53+ at a 120-session
hold), mean all-signal net slot return (SPY less the stock) >= 2% an event and above its
matched placebo shorts, mean net slot return > 0 in the signals trading $25 million a day or
more, above the placebo median with the best 2% of trades removed from both, account excess > 0
at a 5% borrow fee, and both absolute marks holding without events flagged as blank-cheque or
newly merged companies before any return was read.

Tuning gate: the chosen variant on 2016-19 at a 1% borrow fee must have account excess > 0,
beat 70% of its 200 placebo accounts and have a mean all-signal net slot return > 0, or the
trial ends in tuning and 2020-25 is never read.

    uv run python -m trials.private_placement_notice_short.run checks
    uv run python -m trials.private_placement_notice_short.run tune
    uv run python -m trials.private_placement_notice_short.run judge-events
    uv run python -m trials.private_placement_notice_short.run judge
"""

from __future__ import annotations

import csv
import gzip
import json
import random
import re
import sys
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from math import ceil, floor
from statistics import median
from typing import Any, NamedTuple

import numpy as np
import polars as pl

from quant_research.backtesting.limit_fills import COST_PER_SIDE
from quant_research.backtesting.staged import PASS, SHADOW, Trial
from trials import common
from trials.acquirer_s4_registration_short import run as eng
from trials.first_13g_infrequent_filer.run import _carry, _epoch, _mean, fifth
from trials.insider_cluster_thin.run import _window, _worst_drop, repair_factors

NAME = "private-placement-notice-short"
OUT = common.OUT / "private_placement_notice_short"
QUESTION = (
    "A listed company that sells shares or notes privately files Form D within 15 days of the "
    "first sale. Does selling the company short at the open of the session after the notice, "
    "paired with an equal purchase of SPY, and covering 60 sessions later, earn more than SPY "
    "alone and more than the same short in random stocks of the same recent return and "
    "volatility over the same days, after trading costs and a borrow fee, on a $15,000 account? "
    "Backtest only; no short order goes to any account."
)
BENCHMARK = eng.BENCHMARK
PASS_MARK = (
    "2020-25 net of costs at a 1% borrow fee: account (SPY plus paired shorts) excess over SPY "
    "> 0; beats 90% of 200 placebo accounts of same-day shorts matched on 60-session return and "
    "volatility fifths = pass, 70% = shadow candidate; needs 85+ trades (53+ at a 120-session "
    "hold), mean all-signal net slot return (SPY less the stock) >= 2% an event and above its "
    "matched placebo shorts, mean net slot return > 0 in the signals trading $25 million a day "
    "or more, above the placebo median with the best 2% of trades removed from both, account "
    "excess > 0 at a 5% borrow fee, and both absolute marks holding without events flagged as "
    "blank-cheque or newly merged companies before any return was read"
)
MAX_VARIANTS = 3
VARIANTS = {1: 60, 2: 120, 3: 40}  # the hold in sessions; nothing else varies
MIN_TUNE_TRADES = {40: 57, 60: 57, 120: 36}  # two-thirds of the judging trade mark
MIN_JUDGE_TRADES = {40: 85, 60: 85, 120: 53}
MIN_NET = 0.02  # the absolute mark: mean net slot return an event
SEED = 20261220
SPLIT, LARGE = 25_000_000.0, 100_000_000.0  # the $25 million half; the upper half split again
QUIET = 120  # a placebo stock has had no signal of the rule in this many sessions up to n
PAT = re.compile(
    r"^(D|424B4|424B1)\s{2,}(.*?)\s+(\d+)\s+(\d{4}-\d{2}-\d{2})\s+edgar/data/\d+/(\S+?)\.txt"
)
DRUG = re.compile(r"THERAP|PHARM|BIO|MEDIC|GENE|ONCOL|HEALTH|SCIENCES")  # reported split only
FEE, FEES, BUMPS = eng.FEE, eng.FEES, eng.BUMPS


def variant(number: int) -> dict[str, Any]:
    return {"hold": VARIANTS[number]} | eng.PARAMS


class Signal(NamedTuple):
    """The fields the engine reads (r, sym, filed, u; accessions, cik, company and lag for its
    trade rows) and this card's own."""

    r: int  # reference session: the last one on or before the filing day
    sym: int
    filed: str
    dv: float
    q: int  # fifth of the 60-bar return on r among the session's placebo pool
    vq: int  # fifth of the 60-bar volatility
    accessions: tuple[str, ...]  # several notices with one entry session are one signal
    cik: int
    company: str  # the filer's name in the index
    lag: int | None  # days since the company's last 424B4 or 424B1 in the index, if any
    u: float  # the trade's fill distance
    drug: bool


@dataclass
class Market(eng.Market):
    drug: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))  # per symbol


def filings(visible_end: date) -> list[tuple[str, str, int, str, str]]:
    """(form, company, company number, day, accession) of every D, 424B4 and 424B1 row dated on
    or before ``visible_end``. The index has no gated loader: a quarter file that starts after
    that day is never opened and later rows are dropped before anything else."""
    end = visible_end.isoformat()
    rows = []
    for path in sorted(eng.IDX.glob("20??Q?.gz")):
        year, quarter = int(path.name[:4]), int(path.name[5])
        if year > 2025 or date(year, 3 * quarter - 2, 1) > visible_end:
            continue  # 2026 is never opened
        with gzip.open(path, "rt", errors="ignore") as handle:
            for line in handle:
                if line.startswith(("D ", "424B4 ", "424B1 ")):  # "D/A" and "DEF 14A" do not
                    found = PAT.match(line)
                    if found:
                        form, company, cik, day, accession = found.groups()
                        rows.append((form, company.strip(), int(cik), day, accession))
    rows = [row for row in rows if row[3] <= end]
    assert rows and max(row[3] for row in rows) <= end, "an index row after the visible end"
    return rows


def contested(named: dict[str, list[tuple[str, int]]], symbol: str, cik: int, day: str) -> bool:
    """The ticker guard: a Form 4 of another company names this ticker in the 400 days before
    ``day``. ``named``: ticker -> sorted (filing day, company number)."""
    found = named.get(symbol, [])
    a = bisect_left(found, (eng._back(day, eng.LOOKBACK), 0))
    return any(other != cik for _, other in found[a : bisect_left(found, (day, 0))])


def load(trial: Trial) -> Market:
    """The S-4 card's grid, Form 4 ticker and placebo pool, with 61 bars in place of a year of
    bars, and this card's events."""
    end = trial.visible_end.isoformat()
    bench = common.benchmark(trial)
    dates = bench["date"].to_list()
    days = np.array([_epoch(day) for day in dates])
    bars, repairs, factor_steps_left = repair_factors(common.bars(trial))
    if not set(bars["date"].unique()) <= set(dates):
        raise ValueError("a stock bar falls on a day SPY did not trade")
    symbols = sorted(bars["symbol"].unique())
    index = {s: i for i, s in enumerate(symbols)}
    change = pl.col("close") / pl.col("close").shift(1).over("symbol") - 1
    bars = bars.with_columns(  # sorted by symbol and date: bars, not sessions, are counted
        dv=(pl.col("raw_close") * pl.col("volume")).rolling_median(eng.BARS).over("symbol"),
        p60=pl.col("close") / pl.col("close").shift(eng.BARS).over("symbol") - 1,
        v60=change.rolling_std(eng.BARS).over("symbol"),
    )
    si = bars["symbol"].replace_strict(index, return_dtype=pl.Int64).to_numpy()
    ti = (
        bars["date"]
        .replace_strict({d: i for i, d in enumerate(dates)}, return_dtype=pl.Int64)
        .to_numpy()
    )
    shape = (len(symbols), len(dates))

    def dense(column: str) -> np.ndarray:
        out = np.full(shape, np.nan)
        out[si, ti] = bars[column].to_numpy()
        return out

    c, rc, lo = dense("close"), dense("raw_close"), dense("low")
    dv, p60, v60 = dense("dv"), dense("p60"), dense("v60")
    has, lc, run = _carry(c)
    with np.errstate(invalid="ignore"):
        price_test = np.zeros(shape, dtype=bool)
        price_test[:, 1:] = lo[:, 1:] / lc[:, :-1] - 1 <= eng.PRICE_TEST
        liquid = (rc >= eng.MIN_PRICE) & (dv >= eng.MIN_DV)
    # 61 bars through the session: what the 60-bar return and volatility need
    history = (np.cumsum(has, axis=1) > eng.BARS) & ~np.isnan(p60) & ~np.isnan(v60)

    # securities(): only kind and name are read (first, last and bars describe the future)
    listed: set[str] = set()
    bad: set[str] = set()
    druggish: set[str] = set()
    names: dict[str, list[str]] = {}
    for symbol, kind, name in common.securities().select("symbol", "kind", "name").iter_rows():
        names.setdefault(symbol, []).append(f"{kind}: {name}")
        upper = (name or "").upper()
        if kind == "common":
            listed.add(symbol)
        if eng.BAD_NAME.search(upper):
            bad.add(symbol)
        if DRUG.search(upper):
            druggish.add(symbol)
    name_ok = np.array([s in listed and s not in bad for s in symbols])

    # Form 4 ticker of a company number: the symbol on its latest filing before the day
    rows = common.insider(trial).filter(
        pl.col("issuer_symbol").is_not_null(), pl.col("filing_date") <= end
    )
    newest_form4 = rows["filing_date"].max()
    form4 = (
        rows.select(
            cik=pl.col("issuer_cik").cast(pl.Int64),
            day="filing_date",
            sy=pl.col("issuer_symbol").str.strip_chars().str.to_uppercase(),
        )
        .filter(~pl.col("sy").is_in(eng.NO_TICKER))
        .group_by("cik", "day")
        .agg(pl.col("sy").mode().sort().first())  # sorted: a tie is settled the same each run
        .sort("cik", "day")
        .with_columns(e=pl.col("day").str.to_date().dt.epoch("d"))
    )
    form4 = form4.with_columns(nxt=pl.col("e").shift(-1).over("cik"))
    by_cik: dict[int, tuple[list[str], list[str]]] = {}
    named: dict[str, list[tuple[str, int]]] = {}
    for cik, day, sy in form4.select("cik", "day", "sy").iter_rows():
        entry = by_cik.setdefault(cik, ([], []))
        entry[0].append(day)
        entry[1].append(sy)
        named.setdefault(sy, []).append((day, cik))
    for found in named.values():
        found.sort()

    def ticker(cik: int, day: str) -> str | None:
        found = by_cik.get(cik)
        if found is None:
            return None
        i = bisect_left(found[0], day) - 1
        return found[1][i] if i >= 0 and found[0][i] >= eng._back(day, eng.LOOKBACK) else None

    family = filings(trial.visible_end)
    prospectus: dict[int, list[str]] = {}
    for form, _, cik, day, _ in family:
        if form != "D":
            prospectus.setdefault(cik, []).append(day)
    for found in prospectus.values():
        found.sort()

    # The ticker lookup for every session at once: a filing's ticker holds from the day after
    # it to the company's next filing day, at most 400 days; a company with a 424B4 or 424B1
    # in the prior 1,100 days gives its ticker no place in the placebo pool.
    filed = form4["e"].to_numpy()
    until = np.minimum(form4["nxt"].fill_null(2**31 - 1).to_numpy(), filed + eng.LOOKBACK)
    row_sym = np.array([index.get(s, -1) for s in form4["sy"]])
    row_cik = form4["cik"].to_numpy()
    first, stop = np.searchsorted(days, filed, "right"), np.searchsorted(days, until, "right")
    keep = (row_sym >= 0) & (stop > first)
    fresh = np.isin(row_cik, list(prospectus))
    steps = np.zeros((len(symbols), len(dates) + 1), dtype=np.int32)
    np.add.at(steps, (row_sym[keep & ~fresh], first[keep & ~fresh]), 1)
    np.add.at(steps, (row_sym[keep & ~fresh], stop[keep & ~fresh]), -1)
    reach = np.cumsum(steps, axis=1)[:, :-1] > 0
    blocked: dict[int, np.ndarray] = {}
    for k in np.flatnonzero(keep & fresh).tolist():
        cik = int(row_cik[k])
        if cik not in blocked:
            blocked[cik] = np.zeros(len(dates), dtype=bool)
            for day in prospectus[cik]:
                a = np.searchsorted(days, _epoch(day), "left")
                b = np.searchsorted(days, _epoch(day) + eng.PROSPECTUS_DAYS, "right")
                blocked[cik][a:b] = True
        reach[row_sym[k], first[k] : stop[k]] |= ~blocked[cik][first[k] : stop[k]]
    probe = random.Random(SEED)
    reach_mismatch = 0
    for cik in probe.sample(sorted(by_cik), min(300, len(by_cik))):
        t = probe.randrange(len(dates))
        symbol = ticker(cik, dates[t])
        clean = not eng._within(prospectus.get(cik, []), dates[t], eng.PROSPECTUS_DAYS)
        if symbol in index and clean and not reach[index[symbol], t]:
            reach_mismatch += 1
    pool = has & liquid & history & ~price_test & name_ok[:, None] & reach

    funnel: Counter[str] = Counter()
    notes: dict[str, Any] = {"removed by the ticker guard": []}
    events: list[eng.Event] = []
    notices = sorted(
        (day, cik, company, acc) for form, company, cik, day, acc in family if form == "D"
    )
    for day, cik, company, accession in notices:
        funnel["Form D rows"] += 1
        symbol = ticker(cik, day)
        r = bisect_right(dates, day) - 1
        s = index.get(symbol, -1) if symbol else -1
        if symbol is None:
            reason = "no Form 4 ticker"
        elif symbol not in listed:
            reason = "ticker not a common stock in the price file"
        elif contested(named, symbol, cik, day):
            reason = "ticker also named by another company's Form 4"
            notes["removed by the ticker guard"].append(
                f"{day} {symbol} {company} | {' / '.join(names[symbol])}"
            )
        elif r < 0 or r >= len(dates) - 1:
            reason = "no next session"
        elif s < 0 or not has[s, r]:
            reason = "no bar on r"
        elif eng.INDEX_NAME.search(company.upper()) or symbol in bad:
            reason = "blank-cheque name"
        elif eng._within(prospectus.get(cik, []), day, eng.PROSPECTUS_DAYS):
            reason = "424B4 or 424B1 in the prior 1,100 days"
        elif not history[s, r]:
            reason = "under 61 bars"
        elif rc[s, r] < eng.MIN_PRICE:
            reason = "under $5"
        elif not dv[s, r] >= eng.MIN_DV:
            reason = "under $10 million a day"
        else:
            funnel["pass company and stock tests"] += 1
            before = prospectus.get(cik, [])
            i = bisect_right(before, day) - 1
            lag = (date.fromisoformat(day) - date.fromisoformat(before[i])).days if i >= 0 else None
            events.append(eng.Event(r, s, day, accession, cik, company, lag))
            continue
        funnel[f"- {reason}"] += 1
    notes["newest"] = {
        "index": max(row[3] for row in family),
        "Form 4": newest_form4,
        "bars": bars["date"].max(),
        "SPY": dates[-1],
    }
    return Market(
        dates=dates,
        days=days,
        symbols=symbols,
        o=dense("open"),
        h=dense("high"),
        c=c,
        rc=rc,
        v=dense("volume"),
        has=has,
        lc=lc,
        run=run,
        dv=dv,
        p60=p60,
        v60=v60,
        price_test=price_test,
        pool=pool,
        bank=np.zeros(0, dtype=bool),  # the S-4 card's split; not used here
        spy_o=bench["open"].to_numpy(),
        spy_c=bench["close"].to_numpy(),
        events=events,
        funnel=dict(funnel),
        notes=notes,
        structure={},
        names=names,
        newest=max(notes["newest"].values()),
        repairs=repairs,
        factor_steps_left=factor_steps_left,
        reach_mismatch=reach_mismatch,
        drug=np.array([s in druggish for s in symbols]),
    )


def signals(m: Any, start: int, end: int) -> tuple[list[Signal], dict[str, int]]:
    """The window's events, one signal a stock and entry session, in trading order: session,
    then higher dollar volume, then symbol. The fill distance of each is drawn here, in the
    order of entry session and symbol. Returns the signals and what was merged or left out."""
    groups: dict[tuple[int, int], list[eng.Event]] = {}
    for e in m.events:
        if start <= e.r < end:  # r < end: an order needs a later session
            groups.setdefault((e.r, e.sym), []).append(e)
    left: Counter[str] = Counter()
    rng = random.Random(SEED)
    out = []
    for r, s in sorted(groups, key=lambda k: (k[0], m.symbols[k[1]])):
        found = sorted(groups[r, s], key=lambda e: e.accession)
        left["same stock, same entry session"] += len(found) - 1
        if m.price_test[s, r]:  # the SEC's short-sale price test is in force on n: no order
            left["price test in force"] += 1
            continue
        _, _, _, p_sorted, v_sorted = m.cells(r)
        e = found[0]
        out.append(
            Signal(
                r,
                s,
                e.filed,
                float(m.dv[s, r]),
                int(fifth(p_sorted, m.p60[s, r])),
                int(fifth(v_sorted, m.v60[s, r])),
                tuple(x.accession for x in found),
                e.cik,
                e.company,
                e.lag,
                rng.uniform(*eng.U_RANGE),
                bool(DRUG.search(e.company.upper())),
            )
        )
    return sorted(out, key=lambda g: (g.r, -g.dv, m.symbols[g.sym])), dict(left)


def placebo_pools(m: Market, sigs: list[Signal]) -> tuple[list[np.ndarray], int]:
    """For each signal the stocks a placebo may draw: the session's pool in the signal's return
    and volatility fifths, less every stock with a signal of the rule entering in the 120
    sessions up to n. Returns the pools and how many fell back to the volatility fifth alone."""
    entered: dict[int, list[int]] = {}
    for e in m.events:
        if not m.price_test[e.sym, e.r]:  # an event under the price test is not a signal
            entered.setdefault(e.sym, []).append(e.r + 1)
    pools, fallback = [], 0
    for g in sigs:
        n = g.r + 1
        recent = [s for s, at in entered.items() if any(n - QUIET <= t <= n for t in at)]
        members, q, vq, _, _ = m.cells(g.r)
        free = ~np.isin(members, recent)
        cell = members[free & (q == g.q) & (vq == g.vq)]
        if len(cell) < eng.MIN_CELL:
            cell = members[free & (vq == g.vq)]
            fallback += 1
        pools.append(cell)
    return pools, fallback


def evaluate(
    m: Market, hold: int, start: int, end: int, flagged: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """One hold: the base account, its 200 placebo accounts, the all-signals table and
    everything the card reports beside them. ``flagged``: accessions of events judged to be
    blank-cheque or newly merged companies before any return was read; they stay in the account."""
    sigs, left = signals(m, start, end)
    pools, fallback = placebo_pools(m, sigs)
    base = eng.run_account(m, sigs, hold, start, end, curve=True)
    placebo = eng.placebo_accounts(m, sigs, hold, start, end, pools)
    table = eng.signal_table(m, sigs, hold, end, pools)
    net = table.net()
    filled = ~np.isnan(net)

    years = sorted({month[:4] for month in table.month})
    in_year = {y: np.array([month[:4] == y for month in table.month]) for y in years}
    dvs = np.array([g.dv for g in sigs])
    drug = np.array([g.drug for g in sigs], dtype=bool)
    groups = {
        "all": np.ones(len(sigs), dtype=bool),
        "dv_25m_or_more": dvs >= SPLIT,  # the $25 million half
        "dv_10m_to_25m": dvs < SPLIT,
        "dv_25m_to_100m": (dvs >= SPLIT) & (dvs < LARGE),
        "dv_100m_or_more": dvs >= LARGE,
        "drug_like": drug,
        "other_names": ~drug,
    }

    def tables(keep: np.ndarray) -> dict[str, Any]:
        return {
            name: {
                **eng.summary(table, keep & group),
                "by_year": {y: eng.summary(table, keep & group & in_year[y]) for y in years},
            }
            for name, group in groups.items()
        }

    taken = np.zeros(len(sigs), dtype=bool)  # the signals the account shorted and covered
    taken[[sh.i for sh in base["shorts"] if sh.x is not None]] = True
    slot = np.sort(net[taken])
    worst = slot[: max(ceil(0.02 * len(slot)), 1)] if len(slot) else np.array([0.0])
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
        bumped = eng.signal_table(m, sigs, hold, end, pools, bump)
        attacks[f"+{bump:.0%}"] = {
            "excess": own["excess"],
            "placebo_share": float(np.mean(others < own["excess"])),
            "placebo_excess_median": float(np.median(others)),
            "all_signals_mean": eng.summary(bumped).get("mean"),
        }

    drawn = table.drawn()
    drawn_drug = m.drug[np.maximum(table.drawn_sym, 0)] & (table.drawn_sym >= 0)
    clean = np.array([not flagged.intersection(g.accessions) for g in sigs], dtype=bool)
    dividend = bisect_left(m.dates, "2018-06-15")  # the SPY file lacks this dividend
    first_2017 = bisect_left(m.dates, "2017-01-01") - 1  # the last session before 2017
    return {
        "hold": hold,
        "params": {"hold": hold} | eng.PARAMS,
        "first_close": m.dates[start],
        "last_close": m.dates[end],
        "signals": len(sigs),
        "signals_by_year": eng._by_year(g.filed[:4] for g in sigs),
        "merged_or_left_out": left,
        **eng._numbers(base),
        "trades_by_year": eng._by_year(sigs[sh.i].filed[:4] for sh in base["shorts"]),
        "trades_dv_25m_or_more": sum(sigs[sh.i].dv >= SPLIT for sh in base["shorts"]),
        "excess_from_2017": eng._annual_excess(m, base, start, first_2017, end)
        if start < first_2017 < end
        else None,
        "placebo_share": float(np.mean(placebo < base["excess"])),
        "placebo_excess_median": float(np.median(placebo)),
        "placebo_fallback_signals": fallback,
        "placebo_pool_sizes": {
            "smallest": int(min(map(len, pools), default=0)),
            "median": float(np.median([len(pool) for pool in pools])) if pools else 0.0,
        },
        "account_trades": {
            **tables(taken),
            "worst_slot": float(worst[0]),
            "largest_stock_leg_loss_dollars": float(min(dollars, default=0.0)),
            "mean_of_worst_2pct": float(worst.mean()),
            "open_across_2018-06-15": sum(
                sh.n < dividend <= (end if sh.x is None else sh.x) for sh in base["shorts"]
            ),
            # the adjusted last close, on the last session with a bar
            "bars_ended": [
                f"{m.symbols[sh.sym]} {sigs[sh.i].company}: last close "
                f"{m.lc[sh.sym, sh.x]:.2f} on {m.dates[sh.x - eng.GAP]}"
                for sh in base["shorts"]
                if sh.ended
            ],
        },
        "all_signals": {
            **tables(np.ones(len(sigs), dtype=bool)),
            "unfilled": int(sum(eng.sell(m, g.sym, g.r, 1, g.u)[0] == 0 for g in sigs)),
            "cover_after_the_window": int(
                sum(eng.sell(m, g.sym, g.r, 1, g.u)[0] > 0 for g in sigs) - filled.sum()
            ),
            "placebo_draws_drug_like_mean": _mean(drawn[drawn_drug]),
            "placebo_draws_other_mean": _mean(drawn[~drawn_drug]),
            "placebo_draws_drug_like_share": float(
                (drawn_drug & ~np.isnan(drawn)).sum() / max((~np.isnan(drawn)).sum(), 1)
            ),
        },
        "without_best_trades": eng.trimmed_comparison(table),
        "without_flagged_blank_cheque": {
            "flagged_signals": int((~clean).sum()),
            **eng.summary(table, clean),
        },
        "borrow_fee": {
            "account_excess_by_fee": {f"{f:.0%}": by_fee[f] for f in FEES},
            "all_signals_mean_by_fee": {f"{f:.0%}": mean_a - mean_b * f for f in FEES},
            "break_even_all_signals": mean_a / mean_b if mean_b else None,
            "break_even_account": eng._zero_fee(by_fee),
        },
        "bars_end_cover": attacks,
        "worst_drop": _worst_drop(base["curve"]),
        "spy_worst_drop": _worst_drop(base["benchmark_curve"]),
        "placebo_excess": placebo.tolist(),
    }


def marks(row: dict[str, Any]) -> dict[str, bool]:
    """The card's ``extra_ok`` conditions (the judged window's; in tuning they are reported)."""
    everything, clean = row["all_signals"]["all"], row["without_flagged_blank_cheque"]
    half = row["all_signals"]["dv_25m_or_more"]
    need = MIN_JUDGE_TRADES[row["hold"]]
    return {
        f"{need}+ trades": row["trades"] >= need,
        "mean all-signal net slot return >= 2%": everything.get("mean", 0.0) >= MIN_NET,
        "mean matched excess > 0": everything.get("mean_matched_excess", 0.0) > 0,
        "mean net slot return > 0 in the $25 million half": half.get("mean", 0.0) > 0,
        "above the placebo median without the best 2%": row["without_best_trades"]["ok"],
        "account excess > 0 at a 5% borrow fee": bool(
            row["borrow_fee"]["account_excess_by_fee"]["5%"] > 0
        ),
        "both absolute marks without flagged events": clean.get("mean", 0.0) >= MIN_NET
        and clean.get("mean_matched_excess", 0.0) > 0,
    }


def eligible(row: dict[str, Any]) -> bool:
    """Two-thirds of the judging trade mark in the account, and the $25 million half of all
    filled signals above zero on its own."""
    return bool(
        row["trades"] >= MIN_TUNE_TRADES[row["hold"]]
        and row["all_signals"]["dv_25m_or_more"].get("mean", 0.0) > 0
    )


def choose(rows: dict[int, dict[str, Any]]) -> int | None:
    """The card's selection rule: the default unless an eligible challenger beats it on placebo
    share by 10 points, on account excess and on mean matched excess (among those the highest
    placebo share, then the lowest number); the default not eligible: the eligible variant with
    the highest placebo share; none eligible: None, the trial ends in tuning."""

    def best(numbers: list[int], default: int | None) -> int | None:
        return min(numbers, key=lambda n: (-rows[n]["placebo_share"], n), default=default)

    def matched(row: dict[str, Any]) -> float:
        return row["all_signals"]["all"].get("mean_matched_excess", 0.0)

    able = [number for number, row in rows.items() if row["eligible"]]
    if 1 not in able:
        return best(able, None)
    default = rows[1]
    return best(
        [
            n
            for n in able
            if n != 1
            and rows[n]["placebo_share"] - default["placebo_share"] >= 0.10 - 1e-9
            and rows[n]["excess"] > default["excess"]
            and matched(rows[n]) > matched(default)
        ],
        1,
    )


def gate(row: dict[str, Any]) -> dict[str, bool]:
    """The tuning gate, on the chosen variant at a 1% borrow fee."""
    return {
        "account excess over SPY > 0": bool(row["excess"] > 0),
        "beats 70% of its 200 placebo accounts": bool(row["placebo_share"] >= SHADOW),
        "mean all-signal net slot return > 0": bool(row["all_signals"]["all"].get("mean", 0) > 0),
    }


def details(m: Market, hold: int, start: int, end: int) -> dict[str, Any]:
    """The by-year table, the paired histories and the trade list of the chosen variant."""
    sigs, _ = signals(m, start, end)
    pools, _ = placebo_pools(m, sigs)
    base = eng.run_account(m, sigs, hold, start, end, curve=True)
    curve, bench = base["curve"], base["benchmark_curve"]
    by_year = []
    for year in sorted({day[:4] for day in m.dates[start : end + 1]}):
        last = max(t for t in range(start, end + 1) if m.dates[t][:4] == year) - start
        first = max(min(t for t in range(start, end + 1) if m.dates[t][:4] == year) - start - 1, 0)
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

    paired = []
    for seed in eng.PAIRED_SEEDS:
        rng = np.random.default_rng(seed)
        us = rng.uniform(*eng.U_RANGE, len(sigs))
        drawn = [g._replace(u=float(u)) for g, u in zip(sigs, us, strict=True)]
        how = {"missed": rng.random(len(sigs)) < eng.MISSED}
        rule = eng.run_account(m, drawn, hold, start, end, **how)["excess"]
        other = eng.run_account(
            m, drawn, hold, start, end, pools=pools, draws=rng.random(len(sigs)), **how
        )["excess"]
        paired.append({"seed": seed, "excess": rule, "placebo_excess": other})
    excess = [row["excess"] for row in paired]

    trades = []
    for sh in base["shorts"]:
        row = eng._trade_row(m, sigs, sh, end)
        row["days_since_last_prospectus"] = row.pop("days_since_first_425")  # this card's lag
        row["dollar_volume_60_bars"] = sigs[sh.i].dv
        trades.append(row)
    # Reported only: every filled signal as its own short, slots ignored, as the absolute marks
    # count them. A spin-off reads as a fall, a false gain for a short.
    alone = [eng.short(m, i, g.sym, g.r, 1, g.u, hold, end, 0.0) for i, g in enumerate(sigs)]
    alone = [sh for sh in alone if sh is not None and sh.x is not None]
    falls = [(sh, eng._moves(m, sh, end)) for sh in alone]
    return {
        "all_signals_one_day_falls_of_20pct_or_more": [
            f"{m.symbols[sh.sym]} {sigs[sh.i].company} {m.dates[sh.r + 1 + int(moves.argmin())]} "
            f"{moves.min():+.1%}"
            for sh, moves in falls
            if moves.min() <= eng.BIG_FALL
        ],
        "all_signals_bars_ended": [
            f"{m.symbols[sh.sym]} {sigs[sh.i].company} filed {sigs[sh.i].filed}: last close "
            f"{m.lc[sh.sym, sh.x]:.2f} on {m.dates[sh.x - eng.GAP]}"
            for sh in alone
            if sh.ended
        ],
        # counted in the all-signals table though the account skips them as already short
        "all_signals_entered_while_the_same_stock_is_short": [
            f"{m.symbols[sh.sym]} {sigs[sh.i].filed}"
            for sh in alone
            if any(o.sym == sh.sym and o.n < sh.n <= o.x for o in alone)
        ],
        "by_year": by_year,
        "paired_histories": {
            "draw": "u uniform on 0.3% to 0.7% a trade and a random 10% of signals missed, "
            "numpy default_rng(seed), seeds 0 to 39; the placebo history shares both",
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
            f"{row['symbol']} {row['company']} {row['largest_day_move'][0]} "
            f"{row['largest_day_fall']:+.1%}"
            for row in trades
            if row["largest_day_fall"] <= eng.BIG_FALL
        ],
        "trade_list": trades,
    }


def _write(name: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(
        json.dumps(payload, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    )


def selfcheck() -> None:
    """The S-4 engine's own checks (a flat slot loses exactly its costs, a stock up 10% loses
    10% more, the three fills, the bars-end cover), then what is new here: the index pattern,
    the ticker guard and the selection rule."""
    eng.selfcheck()
    line = "{:<17}ACME CORP  {:>7}     2016-01-27  edgar/data/7/0000000007-16-000001.txt"
    assert PAT.match(line.format("D", 7)).group(1, 3, 4) == ("D", "7", "2016-01-27")
    assert not PAT.match(line.format("D/A", 7)) and not PAT.match(line.format("DEF 14A", 7))
    named = {"WTR": [("2016-01-05", 1), ("2016-03-01", 2)]}
    assert contested(named, "WTR", 1, "2016-06-01") and contested(named, "WTR", 2, "2016-06-01")
    assert not contested(named, "WTR", 2, "2017-03-01")  # company 1's Form 4 is 400+ days old
    assert not contested(named, "WTR", 1, "2016-03-01")  # strictly before the day

    def row(hold: int, trades: int, half: float, share: float, excess: float) -> dict[str, Any]:
        out = {"hold": hold, "trades": trades, "placebo_share": share, "excess": excess}
        out["all_signals"] = {
            "dv_25m_or_more": {"mean": half},
            "all": {"mean_matched_excess": excess},
        }
        return out | {"eligible": eligible(out)}

    weak, strong = row(60, 90, 0.01, 0.60, 1.0), row(120, 40, 0.01, 0.75, 2.0)
    assert choose({1: weak, 2: strong, 3: row(40, 56, 0.01, 0.9, 3.0)}) == 2
    assert choose({1: weak, 2: row(120, 40, 0.01, 0.69, 2.0)}) == 1  # under 10 points ahead
    assert choose({1: row(60, 90, -0.01, 0.9, 1.0), 2: strong}) == 2  # the default not eligible
    assert choose({1: row(60, 56, 0.01, 0.9, 1.0)}) is None


def checks(trial: Trial) -> None:
    """The card's checks before tuning: counts, names and fills only; no return is printed."""
    m = load(trial)
    start, end = _window(m, date(2016, 1, 1), trial.visible_end)
    print(f"check 5, newest date read, each on or before {trial.visible_end}: {m.notes['newest']}")
    print(f"sessions {m.dates[start]} to {m.dates[end]}")
    print(f"factor repairs {len(m.repairs)}, unconfirmed steps left {m.factor_steps_left}")
    print(f"pool matrix against the ticker lookup, 300 probes: {m.reach_mismatch} mismatches")
    print("\ncheck 1, counts:")
    for name, count in m.funnel.items():
        print(f"  {name}: {count}")
    print("  passes by year:", eng._by_year(e.filed[:4] for e in m.events))
    for label, found in m.notes.items():
        if label != "newest":
            print(f"  {label}: {len(found)}")
            for line in found:
                print(f"    {line}")
    sigs, left = signals(m, start, end)
    ordered = sorted(sigs, key=lambda g: (g.filed, m.symbols[g.sym]))
    print(
        f"  signals {len(sigs)} {eng._by_year(g.filed[:4] for g in sigs)} on "
        f"{len({g.sym for g in sigs})} stocks; the first {ordered[0].filed}; merged or left "
        f"out {left}"
    )
    print(
        "  by quarter:",
        eng._by_year(f"{g.filed[:4]}Q{(int(g.filed[5:7]) + 2) // 3}" for g in sigs),
    )
    pools, fallback = placebo_pools(m, sigs)
    sizes = [len(pool) for pool in pools]
    whole = [len(m.cells(g.r)[0]) for g in sigs]
    print(
        f"  placebo pool on signal days: median {int(np.median(whole))}"
        f", smallest {min(whole)}; candidates in the signal's cell: "
        f"median {int(np.median(sizes))}, 5th pct {int(np.percentile(sizes, 5))}, smallest "
        f"{min(sizes)}; fallbacks {fallback}"
    )
    dvs = np.array([g.dv for g in sigs])
    print(
        "  by return fifth",
        eng._by_year(g.q for g in sigs),
        "by volatility fifth",
        eng._by_year(g.vq for g in sigs),
        f"; drug-like {sum(g.drug for g in sigs)}; dollar volume: median "
        f"${np.median(dvs) / 1e6:.0f}m, $25m+ {np.mean(dvs >= SPLIT):.0%}, $50m+ "
        f"{np.mean(dvs >= 5e7):.0%}, $100m+ {np.mean(dvs >= LARGE):.0%}",
    )
    for hold in sorted(VARIANTS.values()):
        account = eng.run_account(m, sigs, hold, start, end)
        ended = sum(eng.path(m, g.sym, g.r + 1, hold, end)[3] for g in sigs)
        big = sum(sigs[sh.i].dv >= SPLIT for sh in account["shorts"])
        print(
            f"  hold {hold}: orders {account['orders']}, filled {account['trades']} "
            f"{eng._by_year(sigs[sh.i].filed[:4] for sh in account['shorts'])}, $25m+ {big} / "
            f"$10m to $25m {account['trades'] - big}, skipped {account['skipped']}, open at "
            f"the end {account['open_at_end']}; signals whose bars end before the cover {ended}"
        )

    print("\ncheck 2, every tuning signal: filed, ticker, index name | price-file name, $m a day")
    for g in ordered:
        symbol = m.symbols[g.sym]
        print(
            f"  {g.filed} {symbol:<6} {g.company[:40]:<40} | "
            f"{' / '.join(m.names.get(symbol, []))[:60]:<60} {g.dv / 1e6:7.0f}"
            f"{' drug-like' if g.drug else ''}"
        )
    print("\ncheck 3, engine self-checks: passed (asserts in selfcheck, run before every stage)")
    print("\ncheck 4, ten fills (seed 20261220): close of r, limit, u | bar on n | fill")
    for g in random.Random(SEED).sample(ordered, 10):
        s, n = g.sym, g.r + 1
        filled, price, at_open = eng.sell(m, s, g.r, floor(750 / m.rc[s, g.r]), g.u)
        print(
            f"  {m.symbols[s]:<6} r {m.dates[g.r]} close {m.c[s, g.r]:.4f} limit "
            f"{eng.LIMIT_MULT * m.c[s, g.r]:.4f} u {g.u:.5f} | {m.dates[n]} open {m.o[s, n]:.4f} "
            f"high {m.h[s, n]:.4f} volume {m.v[s, n]:,.0f} | {filled} shares at {price:.4f} "
            f"({'open less u' if at_open else 'limit'}; "
            f"open x (1 - u) = {m.o[s, n] * (1 - g.u):.4f})"
        )


def _line(number: int, row: dict[str, Any]) -> str:
    groups = row["all_signals"]
    everything, half, thin = groups["all"], groups["dv_25m_or_more"], groups["dv_10m_to_25m"]
    return (
        f"{number} hold {row['hold']:>3} signals {row['signals']:>4} trades {row['trades']:>4} "
        f"net {row['net_return']:+7.1%} spy {row['spy_return']:+7.1%} "
        f"excess {row['excess']:+6.2f} placebos {row['placebo_share']:4.0%} | all signals "
        f"n {everything['n']} net slot {everything['mean']:+.2%} median "
        f"{everything['median']:+.2%} matched {everything['mean_matched_excess']:+.2%} "
        f"t {everything['t_by_month']:+.1f} | $25m+ n {half['n']} {half['mean']:+.2%}, "
        f"$10m to $25m n {thin['n']} {thin['mean']:+.2%} | eligible {row['eligible']}; at a 5% "
        f"fee {row['borrow_fee']['account_excess_by_fee']['5%']:+.2f}; break-even fee "
        f"{row['borrow_fee']['break_even_all_signals']:.1%} a signal; slots open across "
        f"2018-06-15 {row['account_trades']['open_across_2018-06-15']}"
    )


def tune(trial: Trial) -> dict[str, Any]:
    dev_end = trial.protocol.dev_end
    if trial.visible_end != dev_end:
        raise SystemExit(f"{trial.name} is past tuning (state {trial.state})")
    if not (OUT / "checks.md").exists():
        raise SystemExit("write checks.md first (card, Checks before tuning)")
    began = time.time()
    m = load(trial)
    assert m.newest <= dev_end.isoformat(), f"tuning read {m.newest}, after {dev_end}"
    assert not m.factor_steps_left, f"{m.factor_steps_left} factor steps left unconfirmed"
    assert not m.reach_mismatch, "the pool matrix disagrees with the ticker lookup"
    start, end = _window(m, date(2016, 1, 1), dev_end)
    rows = {}
    for number, hold in VARIANTS.items():
        rows[number] = row = {"variant": number, **evaluate(m, hold, start, end)}
        row["eligible"] = eligible(row)
        everything = row["all_signals"]["all"]
        trial.tune(
            variant(number),
            note=f"variant {number}: {row['trades']} trades, excess {row['excess']:+.2f} pts/yr, "
            f"ahead of {row['placebo_share']:.0%} of placebos, mean all-signal net slot return "
            f"{everything['mean']:+.2%}, matched excess {everything['mean_matched_excess']:+.2%}"
            f", $25m half {row['all_signals']['dv_25m_or_more'].get('mean', 0.0):+.2%}",
        )
        print(_line(number, row), flush=True)
    chosen = choose(rows)
    gated = gate(rows[chosen]) if chosen else {"a variant is eligible": False}
    out = {
        "trial": NAME,
        "newest_date_read": m.newest,
        "newest_date_read_by_file": m.notes["newest"],
        "funnel": m.funnel,
        "factor_repairs": len(m.repairs),
        "fill_distance": "one u a signal, uniform on 0.3% to 0.7%, random.Random(20261220), "
        "drawn in the order of entry session and symbol",
        "spy_dividends": "the SPY file lacks the dividends of 2016-03-18 and 2018-06-15 and "
        "they are not put back (card): pair shares open across 2018-06-15 are understated, "
        "against the rule, in the tuning years only; see account_trades.open_across_2018-06-15",
        "chosen_variant": chosen,
        "chosen_params": variant(chosen) if chosen else None,
        "gate": gated,
        "gate_met": all(gated.values()),
        # the judged window's conditions on the tuning years: reported, not part of the gate
        "pass_mark_conditions_on_tuning_years": marks(rows[chosen]) if chosen else None,
        "variants": list(rows.values()),
        "chosen_details": details(m, VARIANTS[chosen], start, end) if chosen else None,
        "seconds": round(time.time() - began),
    }
    _write("tune.json", out)
    print(
        f"chosen variant {chosen}; tuning gate {gated}: "
        f"{'met' if out['gate_met'] else 'NOT met: ended in tuning'}"
    )
    return out


def _tuned() -> tuple[int, int]:
    tuned = json.loads((OUT / "tune.json").read_text())
    if not tuned["gate_met"]:
        raise SystemExit("the tuning gate is not met: the trial ended in tuning, nothing is frozen")
    return tuned["chosen_variant"], VARIANTS[tuned["chosen_variant"]]


def judge_events(trial: Trial) -> None:
    """Freeze the chosen variant and list the 2020-25 signals by name. No return is computed
    and no price after a signal's reference session is used."""
    number, _ = _tuned()
    if trial.state == "open":  # a run that died after its freeze: the same block
        first, last = trial.open_window
    else:
        first, last = trial.freeze(variant(number))
    m = load(trial)
    assert m.newest <= last.isoformat(), f"judging read {m.newest}, after {last}"
    sigs, left = signals(m, *_window(m, first, last))
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "events_2020_25.csv").open("w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(
            [
                "filing_date",
                "ticker",
                "index_name",
                "price_file_name",
                "dollar_volume_60_bars",
                "bars_through_r",
                "days_since_last_424B4_or_424B1",
                "accessions",
            ]
        )
        for g in sorted(sigs, key=lambda g: (g.filed, m.symbols[g.sym])):
            symbol = m.symbols[g.sym]
            row = [g.filed, symbol, g.company, " / ".join(m.names.get(symbol, []))]
            row += [round(g.dv), int(m.has[g.sym, : g.r + 1].sum()), g.lag, " ".join(g.accessions)]
            out.writerow(row)
            print(*row, sep=" | ")
    print(
        f"{len(sigs)} signals {eng._by_year(g.filed[:4] for g in sigs)}; merged or left out {left}"
    )
    print(f"funnel {m.funnel}")
    print(f"write {OUT / 'flags.csv'} (accession, reason; may be empty), then run judge")


def judge(trial: Trial) -> None:
    number, hold = _tuned()
    flags = OUT / "flags.csv"
    if trial.state != "open" or not flags.exists():
        raise SystemExit("run judge-events, then write flags.csv (it may be empty)")
    flagged = frozenset(eng.ACCESSION.findall(flags.read_text()))
    first, last = trial.open_window
    m = load(trial)
    assert m.newest <= last.isoformat(), f"judging read {m.newest}, after {last}"
    start, end = _window(m, first, last)
    row = evaluate(m, hold, start, end, flagged)
    more = details(m, hold, start, end)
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
        "flagged_accessions": sorted(flagged),
        # the verdict must say so when the two readings of the benchmark differ in sign
        "benchmark_readings_disagree": (row["excess"] > 0) != (row["excess_over_spy_price"] > 0),
        # the verdict must say so when a dearer bars-end cover puts the share across a mark
        "bars_end_cover_crosses_a_mark": any(
            eng._tier(attack["placebo_share"]) != eng._tier(row["placebo_share"])
            for attack in row["bars_end_cover"].values()
        ),
        "factor_steps_left": m.factor_steps_left,
        "factor_repairs": len(m.repairs),
        "funnel": m.funnel,
        **row,
        **more,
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
    print(
        f"{result}: excess {row['excess']:+.2f} pts/yr, ahead of {row['placebo_share']:.0%} of "
        f"placebos, {row['trades']} trades, extra_ok {extra_ok} {extra}"
    )


def open_trial() -> Trial:
    try:
        return Trial(NAME, common.LEDGER)
    except ValueError:
        return Trial.register(
            NAME,
            common.LEDGER,
            question=QUESTION,
            benchmark=BENCHMARK,
            pass_mark=PASS_MARK,
            protocol="recent",
            max_variants=MAX_VARIANTS,
        )


if __name__ == "__main__":
    stages = {"checks": checks, "tune": tune, "judge-events": judge_events, "judge": judge}
    stage = stages.get(sys.argv[1] if len(sys.argv) == 2 else "")
    if stage is None:
        raise SystemExit(
            "usage: python -m trials.private_placement_notice_short.run "
            "checks|tune|judge-events|judge"
        )
    selfcheck()
    stage(open_trial())
