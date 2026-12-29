from __future__ import annotations

import gzip
from datetime import datetime
from pathlib import Path

import pytest

from quant_research.services.market_calendar import NEW_YORK
from trials.ibkr_borrow_fees import plist, save

NOW = datetime(2027, 1, 5, 8, 25, tzinfo=NEW_YORK)  # a Tuesday
BODY = b"#BOF|2027.01.05|08:17:38\n#SYM|CUR|NAME|\nAAA|USD|A INC|\n#EOF|1\n"


def _never() -> bytes:
    raise AssertionError("the file is not fetched")


def test_save_keeps_the_file_as_it_came_and_never_writes_over_it(tmp_path: Path) -> None:
    said = save(NOW, lambda: BODY, tmp_path)

    out = tmp_path / "2027-01-05" / "0825.txt.gz"
    assert said == f"saved {out}: 4 lines"
    assert gzip.decompress(out.read_bytes()) == BODY
    assert "personal non-commercial use" in (tmp_path / "NOTICE.txt").read_text()
    assert save(NOW, _never, tmp_path) == f"no save: {out} exists"


def test_a_file_cut_short_is_still_saved_and_named_as_such(tmp_path: Path) -> None:
    said = save(NOW, lambda: BODY[:-8], tmp_path)

    assert said.endswith("3 lines, NOT WHOLE (no #BOF or #EOF)")
    assert gzip.decompress((tmp_path / "2027-01-05" / "0825.txt.gz").read_bytes()) == BODY[:-8]


@pytest.mark.parametrize(
    "now",
    [
        NOW.replace(hour=7, minute=59),
        NOW.replace(hour=9, minute=30),  # the open
        NOW.replace(day=9),  # a Saturday
    ],
)
def test_save_does_nothing_outside_its_window(now: datetime, tmp_path: Path) -> None:
    assert save(now, _never, tmp_path) == "no save: it is not 08:00 to 09:30 on a New York weekday"
    assert list(tmp_path.iterdir()) == []


def test_the_launch_agent_runs_save_at_minute_twenty_five_of_every_hour() -> None:
    text = plist()

    assert "<string>-m</string><string>trials.ibkr_borrow_fees</string></array>" in text
    assert "<key>StartCalendarInterval</key><dict><key>Minute</key><integer>25</integer>" in text
