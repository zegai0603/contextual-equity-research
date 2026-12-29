from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import polars as pl
import pytest

from quant_research.backtesting.staged import Trial
from trials import common


def test_loaders_stop_at_visible_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "DATA", tmp_path)
    days = ["2020-01-02", "2019-12-31", "2019-12-30"]  # newest first on disk
    (tmp_path / common.LISTED).mkdir()
    pl.DataFrame(
        {"symbol": ["XYZ", "XYZ", "XYZ", "ABC", "ABC", "ABC"], "date": days * 2, "close": 1.0}
    ).write_parquet(tmp_path / common.LISTED / "bars.parquet")
    pl.DataFrame(
        {"symbol": ["XYZ", "ABC"], "first": "2019-12-30", "security": ["XYZ#0", "ABC#0"]}
    ).write_parquet(tmp_path / common.LISTED / "securities.parquet")
    (tmp_path / common.INDEX).mkdir()
    stamps = [datetime(*map(int, day.split("-")), 5, tzinfo=UTC) for day in days]
    pl.DataFrame(
        {"timestamp": stamps, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1}
    ).write_parquet(tmp_path / common.INDEX / "IWM.parquet")
    (tmp_path / "sec-insider-2015-2025").mkdir()
    accepted = [
        datetime(2020, 1, 1, 0, 30, tzinfo=UTC),  # 19:30 New York on the last day: held back
        datetime(2019, 12, 31, 21, 0, tzinfo=UTC),
        None,
        None,
    ]
    pl.DataFrame(
        {
            "accession": ["late", "seen", "undated-late", "undated-seen"],
            "filing_date": ["2019-12-31", "2019-12-31", "2020-01-02", "2019-12-30"],
            "accepted_at": pl.Series(accepted, dtype=pl.Datetime("ns", "UTC")),
        }
    ).write_parquet(tmp_path / "sec-insider-2015-2025" / "transactions.parquet")
    trial = Trial.register(
        "t", tmp_path / "ledger.jsonl", question="?", benchmark="IWM", pass_mark="?"
    )

    with pytest.raises(ValueError, match="no benchmark file"):
        common.benchmark(trial)  # the standard protocol's benchmark has no file here
    trial = Trial.register(
        "s",
        tmp_path / "ledger.jsonl",
        question="?",
        benchmark="IWM",
        pass_mark="?",
        protocol="small-cap",
    )
    assert common.bars(trial).select("date", "symbol").rows() == [
        ("2019-12-30", "ABC"),
        ("2019-12-30", "XYZ"),
        ("2019-12-31", "ABC"),
        ("2019-12-31", "XYZ"),
    ]
    assert common.benchmark(trial)["date"].to_list() == ["2019-12-30", "2019-12-31"]
    assert common.insider(trial)["accession"].to_list() == ["undated-seen", "seen"]

    trial.freeze({})
    assert common.bars(trial).height == 6
    assert common.insider(trial).height == 4


def test_bars_tell_a_reused_ticker_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "DATA", tmp_path)
    (tmp_path / common.LISTED).mkdir()
    # ICON: Iconix to 2021-08-03, Icon Energy from 2024-07-12
    days = ["2021-08-02", "2021-08-03", "2024-07-12", "2024-07-15"]
    pl.DataFrame({"symbol": "ICON", "date": days, "close": [1.0, 2.0, 3.0, 4.0]}).write_parquet(
        tmp_path / common.LISTED / "bars.parquet"
    )
    pl.DataFrame(
        {
            "symbol": ["ICON", "ICON"],
            "first": ["2024-07-12", "2016-01-04"],  # unsorted on disk
            "security": ["ICON#1", "ICON#0"],
        }
    ).write_parquet(tmp_path / common.LISTED / "securities.parquet")
    trial = Trial.register(
        "t",
        tmp_path / "ledger.jsonl",
        question="?",
        benchmark="SPY",
        pass_mark="?",
        protocol="small-cap",
    )
    trial.freeze({})

    bars = common.bars(trial)
    assert bars["security"].to_list() == ["ICON#0", "ICON#0", "ICON#1", "ICON#1"]
    change = pl.col("close").pct_change().over("security")
    assert bars.select(change)["close"].to_list() == [None, 1.0, None, pytest.approx(1 / 3)]
