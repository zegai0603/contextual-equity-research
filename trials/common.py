"""Paths and loaders for trial scripts. Each loader returns a polars frame with the file's own
columns (dates are ISO strings), oldest first, holding only rows through ``trial.visible_end``.
``Trial.clip`` wants a pandas index, which polars has not, so the clip here is a filter."""

from __future__ import annotations

import os
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import polars as pl

from quant_research.backtesting.staged import Trial

DATA = Path(os.environ.get("FACTORY_DATA", "/data/strategy-factory/data"))
LEDGER = Path(
    os.environ.get(
        "FACTORY_LEDGER",
        "/data/contextual/artifacts/backtests/ledger.jsonl",
    )
)
OUT = Path(
    os.environ.get(
        "FACTORY_OUT", "/data/contextual/artifacts/quant-factory"
    )
)
LISTED = "listed-daily-2016-2025b"
INDEX = "daily-2016-2025"


def _bars(trial: Trial) -> pl.LazyFrame:
    firsts = (
        pl.scan_parquet(DATA / LISTED / "securities.parquet")
        .select("symbol", "security", day=pl.col("first").str.to_date())
        .sort("day")
    )
    # Each bar takes the security of its symbol that listed last on or before its date.
    return (
        pl.scan_parquet(DATA / LISTED / "bars.parquet")
        .filter(pl.col("date") <= trial.visible_end.isoformat())
        .sort("date", "symbol")
        .with_columns(day=pl.col("date").str.to_date())
        .join_asof(firsts, on="day", by="symbol", check_sortedness=False)  # both sorted above
        .drop("day")
    )


def bars(trial: Trial) -> pl.DataFrame:
    """symbol, date, open, high, low, close (all four adjusted), raw_close, volume, security;
    listed US names from 2016-01-04, delisted ones included. A ticker reused by a later company
    keeps its symbol, so group per-name windows (``.over``) by ``security``, which tells the two
    companies apart, not by ``symbol``."""
    return _bars(trial).collect()


def benchmark(trial: Trial) -> pl.DataFrame:
    """The daily bars of the trial's protocol benchmark, dividends counted in the prices: date,
    open, high, low, close, volume. Index funds are not in the listed file; each has its own."""
    path = DATA / INDEX / f"{trial.protocol.benchmark}.parquet"
    if not path.exists():  # never fall back to another index: the benchmark is part of the mark
        raise ValueError(f"no benchmark file {path}")
    day = pl.col("timestamp").dt.convert_time_zone("America/New_York").dt.date().cast(pl.String)
    return (
        pl.scan_parquet(path)
        .select(day.alias("date"), "open", "high", "low", "close", "volume")
        .filter(pl.col("date") <= trial.visible_end.isoformat())
        .sort("date")
        .collect()
    )


def securities() -> pl.DataFrame:
    """symbol, first, last, bars, kind, name, security: one row per security, so a reused symbol
    has several. Not clipped: ``first``, ``last`` and ``bars`` describe the whole file to 2025,
    so choosing names by them reads the future."""
    return pl.read_parquet(DATA / LISTED / "securities.parquet")


def insider(trial: Trial) -> pl.DataFrame:
    """Form 4 and 4/A transaction rows public by the end of ``visible_end`` (UTC), by
    ``accepted_at``, the moment a filing became public. A third of the rows have no
    ``accepted_at``; those are kept on ``filing_date`` and left for the trial to time or drop."""
    end = datetime.combine(trial.visible_end + timedelta(days=1), time.min, UTC)
    undated = pl.col("accepted_at").is_null() & (
        pl.col("filing_date") <= trial.visible_end.isoformat()
    )
    return (
        pl.scan_parquet(DATA / "sec-insider-2015-2025" / "transactions.parquet")
        .filter((pl.col("accepted_at") < end) | undated)
        .sort("filing_date", "accepted_at")
        .collect()
    )
