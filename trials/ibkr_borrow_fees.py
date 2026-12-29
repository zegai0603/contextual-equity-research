"""Saves Interactive Brokers' public borrow-fee file before each open. No account, no orders.

The file lists, for each US stock, the borrow fee, the rebate and the shares Interactive Brokers
has to lend. It holds the present only and cannot be read back; Alpaca's borrow flag gives no
fee. The short shadows (``ipo_lockup_expiry_short``, ``reverse_split_short``) may read a saved
copy beside their own flags at their looks. It is in no trial's rule or pass mark.

Terms (https://www.interactivebrokers.com/en/general/homepage-disclosures.php, "Proprietary
rights", read 2026-12-24): copies may be kept for personal non-commercial use when the copyright
notice stays with them. So the copies stay under ``artifacts/`` (never in git, never passed on)
with ``NOTICE.txt`` beside them.

Run from the repository root:
    uv run python -m trials.ibkr_borrow_fees            # save, 08:00-09:30 New York weekdays
    uv run python -m trials.ibkr_borrow_fees install    # run it at :25 of every hour
"""

from __future__ import annotations

import gzip
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, time
from pathlib import Path

import httpx

from quant_research.clock import utc_now
from quant_research.services.market_calendar import NEW_YORK

URL = "https://www.interactivebrokers.com/shortstock/usa.txt"
ROOT = Path(__file__).resolve().parents[1]
FEES = ROOT / "artifacts/shadows/ibkr-fees"
LABEL = "dev.contextual.ibkr-borrow-fees"
NOTICE = f"""The files in this folder are copies of {URL}.
They are owned by Interactive Brokers Group and its affiliates and protected by copyright.
They are kept for personal non-commercial use only and must not be passed on or published.
Terms: https://www.interactivebrokers.com/en/general/homepage-disclosures.php
"""


def download() -> bytes:
    response = httpx.get(URL, timeout=60, follow_redirects=True)
    response.raise_for_status()
    return response.content


def save(now: datetime, fetch: Callable[[], bytes] = download, folder: Path = FEES) -> str:
    """Save the fee file as it is, in a new file named by ``now`` (New York time); outside
    08:00 to 09:30 on a weekday it does nothing."""
    if now.weekday() > 4 or not time(8) <= now.time() < time(9, 30):
        return "no save: it is not 08:00 to 09:30 on a New York weekday"
    out = folder / now.date().isoformat() / f"{now:%H%M}.txt.gz"
    if out.exists():
        return f"no save: {out} exists"
    body = fetch()
    lines = body.splitlines()
    # a day not saved is gone for good, so a file that looks wrong is kept and named as such
    whole = len(lines) > 2 and lines[0].startswith(b"#BOF") and lines[-1].startswith(b"#EOF")
    out.parent.mkdir(parents=True, exist_ok=True)
    (folder / "NOTICE.txt").write_text(NOTICE)
    with gzip.open(out, "xb") as file:  # never over a saved file
        file.write(body)
    return f"saved {out}: {len(lines)} lines" + ("" if whole else ", NOT WHOLE (no #BOF or #EOF)")


def plist() -> str:
    """A LaunchAgent that runs ``save`` at minute 25 of every hour while logged in; the command
    itself keeps to its New York window, whatever the Mac's time zone."""
    log = ROOT / "artifacts/runtime/ibkr-borrow-fees.log"
    arguments = "".join(
        f"<string>{part}</string>" for part in (sys.executable, "-m", "trials.ibkr_borrow_fees")
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key><array>{arguments}</array>
  <key>WorkingDirectory</key><string>{ROOT}</string>
  <key>StartCalendarInterval</key><dict><key>Minute</key><integer>25</integer></dict>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
"""


def install() -> None:
    target = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    (ROOT / "artifacts/runtime").mkdir(parents=True, exist_ok=True)
    target.write_text(plist())
    subprocess.run(["launchctl", "unload", str(target)], check=False, capture_output=True)
    subprocess.run(["launchctl", "load", str(target)], check=True)
    print(f"installed {target}")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "save"
    if command == "install":
        install()
    elif command == "save":
        print(save(utc_now().astimezone(NEW_YORK)))
    else:
        sys.exit(f"unknown command: {command}")
