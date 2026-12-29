"""Show a macOS notification when /health gains or clears an attention item.

Runs on the host (not in a container) from the LaunchAgent that `make health-notifier`
installs, every 15 minutes. It only reads GET /health and remembers the last attention list in
artifacts/runtime/health-notify.json, so each problem is announced once when it starts and once
when it clears. Standard library only, so the LaunchAgent needs no project environment.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "artifacts/runtime/health-notify.json"
HEALTH_URL = "http://127.0.0.1:8000/health"
LABEL = "dev.contextual.health-notify"
INTERVAL_SECONDS = 900
# The API itself unreachable is an attention item of its own.
API_DOWN = "api_unreachable"


def read_attention(url: str = HEALTH_URL) -> list[str]:
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            body = json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return [API_DOWN]
    attention = body.get("attention")
    return [str(item) for item in attention] if isinstance(attention, list) else [API_DOWN]


def changes(previous: list[str], current: list[str]) -> tuple[list[str], list[str]]:
    """(new items, cleared items), each in the order health reports them."""

    return (
        [item for item in current if item not in previous],
        [item for item in previous if item not in current],
    )


def message(new: list[str], cleared: list[str]) -> str | None:
    parts = []
    if new:
        parts.append("Needs attention: " + ", ".join(item.replace("_", " ") for item in new))
    if cleared:
        parts.append("Cleared: " + ", ".join(item.replace("_", " ") for item in cleared))
    return ". ".join(parts) or None


def notify(text: str) -> None:
    script = (
        f'display notification {json.dumps(text)} with title "Contextual" '
        'subtitle "Open localhost:3001/system" sound name "Basso"'
    )
    subprocess.run(["/usr/bin/osascript", "-e", script], check=False, timeout=30)


def launch_agent(python: str) -> str:
    """The LaunchAgent plist that runs this script every INTERVAL_SECONDS while logged in."""

    script = Path(__file__).resolve()
    log = ROOT / "artifacts/runtime/health-notify.log"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>{python}</string><string>{script}</string></array>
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
    target.write_text(launch_agent(sys.executable))
    subprocess.run(["launchctl", "unload", str(target)], check=False, capture_output=True)
    subprocess.run(["launchctl", "load", str(target)], check=True)
    print(f"installed {target}")
    return 0


def main() -> int:
    if sys.argv[1:] == ["--install"]:
        return install()
    previous: list[str] = []
    if STATE.is_file():
        try:
            previous = list(json.loads(STATE.read_text()).get("attention", []))
        except (json.JSONDecodeError, AttributeError):
            previous = []
    current = read_attention()
    text = message(*changes(previous, current))
    if text is not None:
        notify(text)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"attention": current}))
    print(json.dumps({"attention": current, "notified": text}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
