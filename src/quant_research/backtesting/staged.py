"""Staged backtests: a ledger and a date gate, so a rule is not tuned on the data that judges it.

A trial tunes on data to its protocol's ``dev_end``; ``tune`` logs each variant and holds the
trial to the number it registered. The rest of history opens one block at a time: ``freeze`` the
parameters to open the next block, then ``record`` the result over the judging window it returned,
with the same parameters. Writers lock the ledger, so two sessions cannot both pass a check.
The final record passes, fails or, between the two marks, is a shadow candidate (no orders). The
module runs no strategy and computes no return; replay scripts import it.
``python -m quant_research.backtesting.staged <ledger path>`` prints every trial.
"""

from __future__ import annotations

import fcntl
import json
import sys
import warnings
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import numpy as np

DEV_END = date(2009, 12, 31)  # data to here is free for tuning
# Three-year blocks, not two: the overlay earned 4.5 points a year over the market in 1928-2009
# yet trailed it in 38% of two-year blocks, 29% of three-year and 20% of four-year blocks, so a
# pass-every-block rule would kill real strategies; hence the stop is a futility check on the
# pooled record. 2026 onward is never opened.
BLOCKS = (
    (date(2010, 1, 1), date(2012, 12, 31)),
    (date(2013, 1, 1), date(2015, 12, 31)),
    (date(2016, 1, 1), date(2018, 12, 31)),
    (date(2019, 1, 1), date(2021, 12, 31)),
    (date(2022, 1, 1), date(2025, 12, 31)),
)
FUTILITY = 0.30  # a trial dies when its record beats a smaller share of its placebos
PASS = 0.90  # share of placebos the final record must beat
SHADOW = 0.70  # a final record ahead of this share but short of PASS may run as a no-orders shadow
MIN_CLEAN_YEARS = 6


@dataclass(frozen=True)
class Protocol:
    dev_end: date
    blocks: tuple[tuple[date, date], ...]
    benchmark: str


# small-cap: the listed-stock price file starts in 2016, so 2016-19 tunes and 2020-25 is read once.
PROTOCOLS = {
    "standard": Protocol(DEV_END, BLOCKS, "SPY"),
    "small-cap": Protocol(date(2019, 12, 31), ((date(2020, 1, 1), date(2025, 12, 31)),), "IWM"),
    # recent: for a rule whose effect is recent; 2016-19 tunes, 2020-25 is read once, against SPY.
    "recent": Protocol(date(2019, 12, 31), ((date(2020, 1, 1), date(2025, 12, 31)),), "SPY"),
}
_STATES = {
    "advance": "developing",
    "dead": "dead",
    "pass": "passed",
    "shadow": "shadow candidate",
    "fail": "failed",
    "unproven": "unproven",
}


def _events(ledger: Path, name: str | None = None) -> list[dict[str, Any]]:
    if not ledger.exists():
        return []
    lines = [line for line in ledger.read_text().splitlines() if line.strip()]
    events = []
    for number, line in enumerate(lines, 1):
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            if number < len(lines):  # a bad line inside the ledger is damage, not a torn write
                raise
            # A writer killed mid-append leaves a torn last line; it never completed, so skip it.
            warnings.warn(
                f"{ledger}: skipping an unreadable last line: {line[:80]!r}", stacklevel=2
            )
    return [event for event in events if name is None or event["trial"] == name]


@contextmanager
def _locked(ledger: Path) -> Iterator[None]:
    """Hold the ledger lock over a read-check-append, so two writers cannot both pass a check."""
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)  # released when the handle closes
        with ledger.open("rb") as tail:
            if tail.seek(0, 2) and (tail.seek(-1, 2), tail.read(1))[1] != b"\n":
                # A new row would join the torn line and be skipped with it.
                raise ValueError(f"{ledger} ends in a torn line; remove it before writing")
        yield


def _append(ledger: Path, event: str, name: str, **fields: object) -> None:
    row = {"event": event, "trial": name, "at": datetime.now(UTC).isoformat(), **fields}
    # numpy scalars as their values, so stored params rehash to their stored hash; dates as ISO
    plain = lambda value: value.item() if isinstance(value, np.generic) else str(value)  # noqa: E731
    line = (json.dumps(row, sort_keys=True, default=plain) + "\n").encode()
    with ledger.open("ab", buffering=0) as handle:  # unbuffered: the whole line in one write
        handle.write(line)


def _plain(value: object) -> object:
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"cannot hash a parameter of type {type(value).__name__}: {value!r}")


def _hash(params: Mapping[str, object]) -> str:
    return sha256(json.dumps(dict(params), sort_keys=True, default=_plain).encode()).hexdigest()


@dataclass
class _Progress:
    opened: int = 0  # blocks opened
    clean_from: int = 0  # index of the first block opened since the parameters last changed
    params_hash: str = ""
    owed: bool = False  # a block is open and its result is not recorded
    last: dict[str, Any] | None = None  # the last record event

    @property
    def state(self) -> str:
        if self.owed:
            return "open"
        return _STATES[self.last["result"]] if self.last else "developing"


def _progress(ledger: Path, name: str) -> _Progress:
    progress = _Progress()
    for event in _events(ledger, name):
        if event["event"] == "freeze":
            if event["params_hash"] != progress.params_hash:
                progress.clean_from = progress.opened
            progress.opened += 1
            progress.params_hash, progress.owed = event["params_hash"], True
        elif event["event"] == "record":
            progress.last, progress.owed = event, False
    return progress


class Trial:
    def __init__(self, name: str, ledger: Path) -> None:
        events = _events(ledger, name)
        if not events:
            raise ValueError(f"no trial named {name!r} in {ledger}")
        self.name, self.ledger = name, ledger
        # A trial's first event is its register event; one written before protocols is standard.
        self.protocol = PROTOCOLS[events[0].get("protocol", "standard")]
        self.max_variants: int | None = events[0].get("max_variants")

    @classmethod
    def register(
        cls,
        name: str,
        ledger: Path,
        *,
        question: str,
        benchmark: str,
        pass_mark: str,
        protocol: str = "standard",
        max_variants: int | None = None,
    ) -> Trial:
        if protocol not in PROTOCOLS:
            raise ValueError(f"unknown protocol {protocol!r}; choose from {sorted(PROTOCOLS)}")
        with _locked(ledger):
            if _events(ledger, name):
                raise ValueError(
                    f"trial {name!r} is already in {ledger}; a trial is registered once"
                )
            _append(
                ledger,
                "register",
                name,
                question=question,
                benchmark=benchmark,
                pass_mark=pass_mark,
                protocol=protocol,
                max_variants=max_variants,
            )
        return cls(name, ledger)

    @property
    def state(self) -> str:
        return _progress(self.ledger, self.name).state

    @property
    def visible_end(self) -> date:
        opened = _progress(self.ledger, self.name).opened
        return self.protocol.blocks[opened - 1][1] if opened else self.protocol.dev_end

    @property
    def open_window(self) -> tuple[date, date]:
        """The judging window the open block's ``freeze`` returned, for a run that resumes it."""
        if not _progress(self.ledger, self.name).owed:
            raise ValueError(f"{self.name}: no block is open")
        freeze = [e for e in _events(self.ledger, self.name) if e["event"] == "freeze"][-1]
        first, last = freeze["window"]
        return date.fromisoformat(first), date.fromisoformat(last)

    def clip(self, obj: Any) -> Any:
        """The rows of a pandas object with a datetime index, through the day of ``visible_end``."""
        if not obj.index.is_monotonic_increasing:  # a newest-first slice would return the future
            raise ValueError("sort the index oldest first before clipping")
        # An ISO string, not the date: pandas 3 deprecates slicing a DatetimeIndex by a date, and
        # the string keeps intraday rows of the last day.
        return obj.loc[: self.visible_end.isoformat()]

    def tune(self, params: Mapping[str, object], note: str = "") -> int:
        """Log a tuning variant; returns how many distinct variants the trial has now tried."""
        params_hash = _hash(params)
        with _locked(self.ledger):
            if _progress(self.ledger, self.name).opened:
                raise ValueError(f"{self.name}: tuning ends at the first freeze")
            tried = {
                event["params_hash"]
                for event in _events(self.ledger, self.name)
                if event["event"] == "tune"
            }
            # Only a new variant counts, so a rerun of logged variants after a bug fix is never
            # refused.
            if self.max_variants is not None and len(tried | {params_hash}) > self.max_variants:
                raise ValueError(f"{self.name}: all {self.max_variants} tuning variants are used")
            _append(
                self.ledger,
                "tune",
                self.name,
                params=dict(params),
                params_hash=params_hash,
                note=note,
            )
        return len(tried | {params_hash})

    def freeze(self, params: Mapping[str, object]) -> tuple[date, date]:
        """Open the next block; returns the judging window (first clean block to the new one)."""
        params_hash, blocks = _hash(params), self.protocol.blocks
        with _locked(self.ledger):
            progress = _progress(self.ledger, self.name)
            if progress.state == "open":
                raise ValueError(
                    f"{self.name}: record the open block's result before the next freeze"
                )
            if progress.state != "developing":
                raise ValueError(
                    f"{self.name} is {progress.state}; a finished trial opens no block"
                )
            if progress.opened == len(blocks):
                raise ValueError(f"{self.name}: no block is left to open")
            same = params_hash == progress.params_hash
            clean_from = progress.clean_from if same else progress.opened
            window = (blocks[clean_from][0], blocks[progress.opened][1])
            _append(
                self.ledger,
                "freeze",
                self.name,
                params=dict(params),
                params_hash=params_hash,
                block=progress.opened,
                window=window,
            )
        return window

    def record(
        self,
        *,
        params: Mapping[str, object],
        excess: float,
        placebo_share: float,
        extra_ok: bool = True,
        note: str = "",
    ) -> str:
        """Record the result over the window ``freeze`` returned: advance, dead or the verdict.
        ``params`` must be the ones frozen, so a run killed after its freeze cannot be rerun with
        other parameters and recorded against the block."""
        blocks, params_hash = self.protocol.blocks, _hash(params)
        # Also refuses NaN, which would slip past the futility check.
        if not 0 <= placebo_share <= 1:
            raise ValueError(f"placebo_share must be between 0 and 1, got {placebo_share}")
        with _locked(self.ledger):
            progress = _progress(self.ledger, self.name)
            if progress.state != "open":
                raise ValueError(f"{self.name} is {progress.state}; freeze to open a block first")
            if params_hash != progress.params_hash:
                raise ValueError(f"{self.name}: these are not the parameters the open block froze")
            if progress.opened < len(blocks):
                result = "dead" if placebo_share < FUTILITY else "advance"
            elif not (excess > 0 and placebo_share >= SHADOW and extra_ok):
                result = "fail"
            elif placebo_share < PASS:
                result = "shadow"
            else:
                clean_years = blocks[-1][1].year - blocks[progress.clean_from][0].year + 1
                result = "pass" if clean_years >= MIN_CLEAN_YEARS else "unproven"
            _append(
                self.ledger,
                "record",
                self.name,
                block=progress.opened - 1,
                excess=float(excess),
                placebo_share=float(placebo_share),
                extra_ok=bool(extra_ok),
                note=note,
                result=result,
            )
        return result


def summary(ledger: Path) -> str:
    names = [event["trial"] for event in _events(ledger) if event["event"] == "register"]
    row = "{:<32} {:<16} {:>6}  {:<10} {:>7} {:>8}".format
    lines = [row("trial", "state", "blocks", "clean from", "excess", "placebos")]
    for name in names:
        progress, blocks = _progress(ledger, name), Trial(name, ledger).protocol.blocks
        clean = blocks[progress.clean_from][0].isoformat() if progress.opened else "-"
        excess = f"{progress.last['excess']:+.1f}" if progress.last else "-"
        placebos = f"{progress.last['placebo_share']:.0%}" if progress.last else "-"
        lines.append(row(name, progress.state, progress.opened, clean, excess, placebos))
    lines.append(
        f"{len(names)} trials registered; about one in ten of them would pass the final mark by "
        f"luck, so expect {len(names) * (1 - PASS):.1f} lucky passes."
    )
    return "\n".join(lines)


if __name__ == "__main__":
    print(summary(Path(sys.argv[1])))
