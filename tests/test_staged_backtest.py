from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from quant_research.backtesting.staged import BLOCKS, DEV_END, Trial, summary

A = {"lookback": 20, "stop": 2.5}
B = {"lookback": 30, "stop": 2.5}


def _trial(tmp_path: Path, name: str = "trend", **protocol: Any) -> Trial:
    return Trial.register(
        name,
        tmp_path / "backtests" / "ledger.jsonl",
        question="Does the rule beat the index?",
        benchmark="SPY",
        pass_mark="ahead of SPY and of 90% of placebos",
        **protocol,
    )


def _run(
    trial: Trial, params_by_block: list[dict[str, float]], *, placebo_share: float = 0.95
) -> tuple[tuple[date, date], str]:
    """Freeze and record each block; returns the last judging window and result."""
    for params in params_by_block:
        window = trial.freeze(params)
        result = trial.record(params=params, excess=2.0, placebo_share=placebo_share)
    return window, result


def test_visible_end_moves_only_through_freeze(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    assert (trial.state, trial.visible_end) == ("developing", DEV_END)

    assert trial.freeze(A) == BLOCKS[0]
    assert (trial.state, trial.visible_end) == ("open", date(2012, 12, 31))

    assert trial.record(params=A, excess=1.0, placebo_share=0.5) == "advance"
    assert (trial.state, trial.visible_end) == ("developing", date(2012, 12, 31))


def test_second_freeze_before_record_is_refused(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    trial.freeze(A)
    with pytest.raises(ValueError, match="record the open block"):
        trial.freeze(A)
    assert trial.visible_end == date(2012, 12, 31)


def test_record_without_an_open_block_is_refused(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    with pytest.raises(ValueError, match="freeze to open a block"):
        trial.record(params=A, excess=1.0, placebo_share=0.5)
    _run(trial, [A])
    with pytest.raises(ValueError, match="freeze to open a block"):
        trial.record(params=A, excess=1.0, placebo_share=0.5)


@pytest.mark.parametrize("placebo_share", [-0.1, 1.1, float("nan")])
def test_record_refuses_a_placebo_share_outside_zero_to_one(
    tmp_path: Path, placebo_share: float
) -> None:
    trial = _trial(tmp_path)
    trial.freeze(A)
    with pytest.raises(ValueError, match="between 0 and 1"):
        trial.record(params=A, excess=1.0, placebo_share=placebo_share)
    assert trial.state == "open"


def test_futility_kills_after_the_first_block_and_the_name_stays_taken(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    with pytest.raises(ValueError, match="registered once"):
        _trial(tmp_path)

    trial.freeze(A)
    assert trial.record(params=A, excess=-3.0, placebo_share=0.29) == "dead"
    assert trial.state == "dead"
    with pytest.raises(ValueError, match="finished trial"):
        trial.freeze(A)
    with pytest.raises(ValueError, match="registered once"):
        _trial(tmp_path)


def test_five_blocks_with_unchanged_parameters_pass(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    window, result = _run(trial, [A] * 5)
    assert window == (date(2010, 1, 1), date(2025, 12, 31))
    assert (result, trial.state) == ("pass", "passed")
    with pytest.raises(ValueError, match="finished trial"):
        trial.freeze(A)


@pytest.mark.parametrize(
    ("changed_at", "window_start", "result", "state"),
    [
        (4, date(2019, 1, 1), "pass", "passed"),  # seven clean years
        (5, date(2022, 1, 1), "unproven", "unproven"),  # four clean years
    ],
)
def test_a_parameter_change_restarts_the_clean_span(
    tmp_path: Path, changed_at: int, window_start: date, result: str, state: str
) -> None:
    trial = _trial(tmp_path)
    params = [A] * (changed_at - 1) + [B] * (6 - changed_at)
    assert _run(trial, params) == ((window_start, date(2025, 12, 31)), result)
    assert trial.state == state


@pytest.mark.parametrize(
    "marks",
    [
        {"excess": 2.0, "placebo_share": 0.69},
        {"excess": 0.0, "placebo_share": 0.95},
        {"excess": 2.0, "placebo_share": 0.95, "extra_ok": False},
    ],
)
def test_a_final_block_short_of_a_mark_fails(tmp_path: Path, marks: dict[str, float]) -> None:
    trial = _trial(tmp_path)
    _run(trial, [A] * 4)
    trial.freeze(A)
    assert trial.record(params=A, **marks) == "fail"
    assert trial.state == "failed"


def test_small_cap_tunes_to_2019_and_reads_its_one_block_once(tmp_path: Path) -> None:
    trial = _trial(tmp_path, protocol="small-cap")
    assert (trial.protocol.benchmark, trial.visible_end) == ("IWM", date(2019, 12, 31))

    assert trial.freeze(A) == (date(2020, 1, 1), date(2025, 12, 31))
    assert (trial.state, trial.visible_end) == ("open", date(2025, 12, 31))

    assert trial.record(params=A, excess=2.0, placebo_share=0.95) == "pass"  # six clean years
    with pytest.raises(ValueError, match="finished trial"):
        trial.freeze(A)
    assert summary(trial.ledger).splitlines()[1].split() == [
        "trend",
        "passed",
        "1",
        "2020-01-01",
        "+2.0",
        "95%",
    ]


def test_recent_tunes_to_2019_and_has_one_block_against_spy(tmp_path: Path) -> None:
    trial = _trial(tmp_path, protocol="recent")
    assert (trial.protocol.benchmark, trial.visible_end) == ("SPY", date(2019, 12, 31))
    assert trial.protocol.blocks == ((date(2020, 1, 1), date(2025, 12, 31)),)
    assert trial.freeze(A) == (date(2020, 1, 1), date(2025, 12, 31))


@pytest.mark.parametrize(
    ("marks", "result", "state"),
    [
        ({"excess": 2.0, "placebo_share": 0.90}, "pass", "passed"),
        ({"excess": 2.0, "placebo_share": 0.89}, "shadow", "shadow candidate"),
        ({"excess": 2.0, "placebo_share": 0.70}, "shadow", "shadow candidate"),
        ({"excess": 2.0, "placebo_share": 0.69}, "fail", "failed"),
        ({"excess": 0.0, "placebo_share": 0.80}, "fail", "failed"),
        ({"excess": 2.0, "placebo_share": 0.80, "extra_ok": False}, "fail", "failed"),
    ],
)
def test_the_final_record_passes_fails_or_is_a_shadow_candidate(
    tmp_path: Path, marks: dict[str, float], result: str, state: str
) -> None:
    trial = _trial(tmp_path, protocol="small-cap")
    trial.freeze(A)
    assert trial.record(params=A, **marks) == result
    assert trial.state == state
    assert summary(trial.ledger).splitlines()[1].split()[1:-4] == state.split()
    with pytest.raises(ValueError, match="finished trial"):
        trial.freeze(A)


def test_an_earlier_block_between_the_marks_still_advances(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    trial.freeze(A)
    assert trial.record(params=A, excess=2.0, placebo_share=0.8) == "advance"


def test_tune_caps_distinct_variants_and_ends_at_the_first_freeze(tmp_path: Path) -> None:
    trial = _trial(tmp_path, protocol="small-cap", max_variants=2)
    assert trial.tune(A) == 1
    assert trial.tune(B, note="longer lookback") == 2
    assert trial.tune(A, note="rerun after a bug fix") == 2  # a logged variant never hits the cap
    with pytest.raises(ValueError, match="all 2 tuning variants"):
        trial.tune({"lookback": 40, "stop": 2.5})
    assert trial.tune(B) == 2
    assert (trial.state, trial.visible_end) == ("developing", date(2019, 12, 31))

    reloaded = Trial("trend", trial.ledger)
    with pytest.raises(ValueError, match="all 2 tuning variants"):
        reloaded.tune({"lookback": 40, "stop": 2.5})
    assert reloaded.freeze(A) == (date(2020, 1, 1), date(2025, 12, 31))
    with pytest.raises(ValueError, match="first freeze"):
        reloaded.tune(A)

    uncapped = _trial(tmp_path, "uncapped")
    assert [uncapped.tune({"lookback": n}) for n in (10, 20, 20, 30)] == [1, 2, 2, 3]


def test_an_unknown_protocol_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown protocol 'micro-cap'"):
        _trial(tmp_path, protocol="micro-cap")
    assert _trial(tmp_path).state == "developing"  # the name was not taken


def test_a_register_event_from_before_protocols_reads_as_standard(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    old = {"event": "register", "trial": "old", "at": "2026-11-27T00:00:00+00:00"}
    old |= {"question": "?", "benchmark": "SPY", "pass_mark": "?"}
    ledger.write_text(json.dumps(old) + "\n")

    trial = Trial("old", ledger)
    assert (trial.protocol.benchmark, trial.max_variants) == ("SPY", None)
    assert trial.visible_end == DEV_END
    assert trial.freeze(A) == BLOCKS[0]
    assert trial.record(params=A, excess=1.0, placebo_share=0.5) == "advance"
    assert summary(ledger).splitlines()[1].split()[:4] == ["old", "developing", "1", "2010-01-01"]


def test_state_survives_reloading_from_the_file(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    _run(trial, [A, A])
    trial.freeze(B)

    reloaded = Trial("trend", trial.ledger)
    assert (reloaded.state, reloaded.visible_end) == ("open", date(2018, 12, 31))
    assert reloaded.record(params=B, excess=1.0, placebo_share=0.6) == "advance"
    assert reloaded.freeze(B) == (date(2016, 1, 1), date(2021, 12, 31))
    with pytest.raises(ValueError, match="no trial named"):
        Trial("other", trial.ledger)


def test_clip_cuts_a_date_indexed_series_at_visible_end(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")  # replay scripts bring pandas; the project does not
    trial = _trial(tmp_path)
    series = pd.Series(
        [1.0, 2.0, 3.0, 4.0, 5.0],
        index=pd.to_datetime(
            ["2009-12-30", "2009-12-31", "2010-01-04", "2012-12-31 15:30", "2013-01-02"],
            format="mixed",
        ),
    )
    assert trial.clip(series).tolist() == [1.0, 2.0]
    trial.freeze(A)
    assert trial.clip(series).tolist() == [1.0, 2.0, 3.0, 4.0]
    with pytest.raises(ValueError, match="oldest first"):
        trial.clip(series.iloc[::-1])


def test_clip_slices_loc_to_visible_end_and_refuses_an_unsorted_index(tmp_path: Path) -> None:
    class Loc:
        def __getitem__(self, key: slice) -> slice:
            return key

    class Index:
        is_monotonic_increasing = True

    class Frame:
        loc, index = Loc(), Index()

    trial = _trial(tmp_path)
    assert trial.clip(Frame()) == slice(None, "2009-12-31")
    Index.is_monotonic_increasing = False
    with pytest.raises(ValueError, match="oldest first"):
        trial.clip(Frame())


def test_summary_lists_every_trial_and_the_expected_lucky_passes(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    _run(trial, [A, B])
    _trial(tmp_path, "untouched")

    lines = summary(trial.ledger).splitlines()
    assert lines[1].split() == ["trend", "developing", "2", "2013-01-01", "+2.0", "95%"]
    assert lines[2].split() == ["untouched", "developing", "0", "-", "-", "-"]
    assert lines[-1].startswith("2 trials registered; about one in ten")
    assert lines[-1].endswith("expect 0.2 lucky passes.")

    printed = subprocess.run(
        [sys.executable, "-m", "quant_research.backtesting.staged", str(trial.ledger)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert printed == summary(trial.ledger) + "\n"


def test_record_refuses_parameters_other_than_the_frozen_ones(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    _run(trial, [A])
    trial.freeze(A)  # a judge run frozen on A dies; its rerun must not record B against the block
    reloaded = Trial("trend", trial.ledger)
    assert reloaded.open_window == (date(2010, 1, 1), date(2015, 12, 31))
    with pytest.raises(ValueError, match="not the parameters the open block froze"):
        reloaded.record(params=B, excess=2.0, placebo_share=0.95)
    assert reloaded.state == "open"
    assert reloaded.record(params=A, excess=2.0, placebo_share=0.95) == "advance"
    with pytest.raises(ValueError, match="no block is open"):
        reloaded.open_window  # noqa: B018


def test_a_torn_last_line_is_skipped_and_a_bad_middle_line_raises(tmp_path: Path) -> None:
    trial = _trial(tmp_path)
    trial.freeze(A)
    with trial.ledger.open("a") as handle:
        handle.write('{"event": "record", "trial": "tre')  # a writer killed mid-append
    with pytest.warns(UserWarning, match="unreadable last line"):
        assert trial.state == "open"
    with pytest.raises(ValueError, match="ends in a torn line"):
        trial.record(params=A, excess=1.0, placebo_share=0.5)
    with trial.ledger.open("a") as handle:
        handle.write('\n{"event": "register", "trial": "other"}\n')  # now in the middle
    with pytest.raises(json.JSONDecodeError):
        trial.state  # noqa: B018


def test_writers_hold_the_ledger_lock(tmp_path: Path) -> None:
    import fcntl

    trial = _trial(tmp_path)
    with trial.ledger.open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)  # another session mid-write
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; from pathlib import Path; "
                "from quant_research.backtesting.staged import Trial; "
                "Trial('trend', Path(sys.argv[1])).freeze({'lookback': 20, 'stop': 2.5})",
                str(trial.ledger),
            ]
        )
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=2)  # the freeze waits for the lock
        assert trial.state == "developing"
    assert child.wait(timeout=30) == 0
    assert trial.state == "open"


def test_numpy_scalars_hash_as_their_values_and_other_types_are_refused(tmp_path: Path) -> None:
    np = pytest.importorskip("numpy")
    trial = _trial(tmp_path)
    trial.freeze({"lookback": np.int64(20), "stop": np.float64(2.5)})
    assert trial.record(params=A, excess=1.0, placebo_share=0.5) == "advance"
    assert json.loads(trial.ledger.read_text().splitlines()[1])["params"] == A
    with pytest.raises(TypeError, match="cannot hash a parameter of type date"):
        trial.freeze({"start": date(2010, 1, 1)})
