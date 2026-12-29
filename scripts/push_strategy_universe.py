"""Push the Mac's eligible drift list to the strategy server whenever it changes.

Runs on the host (not in a container) from the LaunchAgent that `make server-push-install`
installs, every hour while the Mac is awake. The list is only non-empty after the last completed
session's eligibility refresh ran, so a sleeping Mac pushes nothing and the server keeps trading
on its last copy. The server's copy is replaced only when the list changed, so its file age is the
list's age (deploy/strategy-server/run-job.sh alerts past 14 days). `SERVER` is an ~/.ssh/config
host. Standard library only, so the LaunchAgent needs no project environment.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER = "contextual-server"
REMOTE = "/opt/contextual-data/universe.json"
LABEL = "dev.contextual.strategy-universe-push"
INTERVAL_SECONDS = 3600
# Today's list holds about 1,400 names; far fewer means a broken refresh, so keep the old copy.
MIN_SECURITIES = 1000


def export() -> bytes:
    result = subprocess.run(
        ["docker", "compose", "exec", "-T", "dagster-code"]
        + ["python", "-m", "quant_research.cli", "strategy-universe"],
        cwd=ROOT,
        capture_output=True,
        timeout=600,
    )
    if result.returncode:
        # The log is the only place a failed hourly export can be diagnosed from.
        error = result.stderr.decode(errors="replace").strip()[-2000:]
        sys.exit(f"{datetime.now().isoformat(timespec='seconds')} export failed: {error}")
    return result.stdout


def push(payload: bytes) -> None:
    replace = (
        f"cat > {REMOTE}.new && if cmp -s {REMOTE}.new {REMOTE}; "
        f"then rm {REMOTE}.new; else mv {REMOTE}.new {REMOTE}; fi"
    )
    subprocess.run(
        ["ssh", "-o", "BatchMode=yes", SERVER, replace], input=payload, check=True, timeout=120
    )


def launch_agent(python: str) -> str:
    script = Path(__file__).resolve()
    log = ROOT / "artifacts/runtime/strategy-universe-push.log"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>{python}</string><string>{script}</string></array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>{os.environ.get("PATH", "/usr/bin:/bin")}</string></dict>
  <key>StartInterval</key><integer>{INTERVAL_SECONDS}</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
"""


def install() -> int:
    target = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    (ROOT / "artifacts/runtime").mkdir(parents=True, exist_ok=True)
    target.write_text(launch_agent(sys.executable))
    subprocess.run(["launchctl", "unload", str(target)], check=False, capture_output=True)
    subprocess.run(["launchctl", "load", str(target)], check=True)
    print(f"installed {target}")
    return 0


def main() -> int:
    if sys.argv[1:] == ["--install"]:
        return install()
    payload = export()
    count = len(json.loads(payload)["securities"])
    if count >= MIN_SECURITIES:
        push(payload)
    at = datetime.now().isoformat(timespec="seconds")
    print(json.dumps({"at": at, "securities": count, "pushed": count >= MIN_SECURITIES}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
