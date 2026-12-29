"""Scoped deploy of committed source: drain runs, replace services, roll back on failure."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOYMENTS = ROOT / "artifacts/runtime/deployments"
BUILD_TIMEOUT_SECONDS = 1800
APP_SERVICES = {"api", "dagster-code", "dagster-daemon", "dagster-webserver", "web"}
# Services whose code reads the database and must match its schema (jobs run in dagster-code).
SCHEMA_SERVICES = ("api", "dagster-code")
# Lists in-progress runs; cancels only the resumable research job when asked.
_RUNS_PROBE = """
import json, sys
from dagster import DagsterInstance, DagsterRunStatus, RunsFilter
active = [DagsterRunStatus.STARTING, DagsterRunStatus.STARTED, DagsterRunStatus.CANCELING]
with DagsterInstance.get() as instance:
    runs = instance.get_runs(RunsFilter(statuses=active))
    if sys.argv[1:] == ["cancel-research"]:
        for run in runs:
            if run.job_name == "daily_research_job":
                instance.run_coordinator.cancel_run(run.run_id)
    print(json.dumps([{"id": r.run_id, "job": r.job_name} for r in runs]))
"""


def public_build_config() -> Path:
    """Docker config without the desktop credential helper, which can hang indefinitely.

    Base images are public, so builds need no credentials; contexts and plugins are shared.
    """
    home = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
    target = ROOT / "artifacts/runtime/docker-public-config"
    target.mkdir(parents=True, exist_ok=True)
    current = (
        json.loads((home / "config.json").read_text()) if (home / "config.json").is_file() else {}
    )
    context = current.get("currentContext", "default")
    (target / "config.json").write_text(json.dumps({"auths": {}, "currentContext": context}))
    for name in ("contexts", "cli-plugins", "buildx"):
        if (home / name).exists() and not (target / name).exists():
            (target / name).symlink_to(home / name)
    return target


def run(
    *command: str,
    env: dict[str, str] | None = None,
    capture: bool = False,
    timeout: float | None = None,
) -> str:
    result = subprocess.run(
        command, cwd=ROOT, check=True, text=True, env=env, capture_output=capture, timeout=timeout
    )
    return result.stdout.strip() if capture else ""


def compose(
    *args: str,
    env: dict[str, str] | None = None,
    capture: bool = False,
    timeout: float | None = None,
) -> str:
    return run("docker", "compose", *args, env=env, capture=capture, timeout=timeout)


def active_runs(*, cancel_research: bool = False) -> list[dict[str, str]]:
    args = [
        "exec",
        "-T",
        "dagster-code",
        "python",
        "-",
        *(["cancel-research"] if cancel_research else []),
    ]
    result = subprocess.run(
        ["docker", "compose", *args],
        cwd=ROOT,
        input=_RUNS_PROBE,
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def drain(seconds: int, *, cancel_research: bool) -> None:
    """Wait for in-flight runs to finish; the research job is canceled at half time only on request.

    Research passes are bounded (40 minutes at most) and checkpointed, but an interrupted pass
    still loses its partial work and used to show up as failed runs after every deploy.
    """
    deadline = time.monotonic() + seconds
    canceled = False
    while runs := active_runs():
        print(f"draining: {[r['job'] for r in runs]}", flush=True)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"runs still active after {seconds}s drain: {runs}")
        if cancel_research and not canceled and remaining < seconds / 2:
            active_runs(cancel_research=True)
            canceled = True
        time.sleep(15)


def funnel() -> dict[str, object]:
    """Each stage's output per close-to-close cycle, read in the running code container."""

    output = compose(
        "exec", "-T", "dagster-code", "python", "-m", "quant_research.cli", "funnel", capture=True
    )
    return json.loads(output)


def http_ok(path: str) -> None:
    with urllib.request.urlopen(f"http://127.0.0.1:8000/{path}", timeout=30) as response:
        if response.status != 200:
            raise RuntimeError(f"/{path} returned {response.status}")


def health_attention() -> list[str]:
    """The live attention list; a deploy should not leave more problems than it found."""

    with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=30) as response:
        return list(json.loads(response.read()).get("attention", []))


def schema_refusal(services: list[str], applied: str, head: str) -> str | None:
    """Why a deploy must not run: it moves the schema under a service it leaves on old code."""
    missing = [service for service in SCHEMA_SERVICES if service not in services]
    if applied == head or not missing:
        return None
    every = sorted(set(services) | set(SCHEMA_SERVICES))
    return (
        f"refusing to deploy: this release moves the database from {applied} to {head}, and "
        f"{', '.join(missing)} would keep code for the old schema and fail every run; deploy "
        f'them together: make rebuild SERVICES="{" ".join(every)}"'
    )


def image_of(service: str) -> str:
    container = compose("ps", "-q", service, capture=True)
    return run("docker", "inspect", container, "--format", "{{.Image}}", capture=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("services", nargs="+", choices=sorted(APP_SERVICES))
    # Longer than a research pass's 2400 s run limit, so a pass started just before can finish.
    parser.add_argument("--drain-seconds", type=int, default=2700)
    parser.add_argument(
        "--cancel-research",
        action="store_true",
        help="Cancel a running research pass at half the drain time instead of waiting for it",
    )
    args = parser.parse_args()
    if run("git", "status", "--porcelain", capture=True):
        print("refusing to deploy: commit or stash working-tree changes first", file=sys.stderr)
        return 2
    # Checked before anything is built or paused, so a refused deploy changes nothing.
    head = run("uv", "run", "alembic", "heads", capture=True).split()[0]
    applied = compose("exec", "-T", "api", "alembic", "current", capture=True).split()[0]
    if refusal := schema_refusal(args.services, applied, head):
        print(refusal, file=sys.stderr)
        return 2
    revision = run(
        "uv", "run", "python", "scripts/release_identity.py", "fingerprint", capture=True
    )
    env = os.environ | {"SOURCE_REVISION": revision}
    identity = ["uv", "run", "python", "scripts/release_identity.py"]
    run(*identity, "manifest", "--output", str(DEPLOYMENTS / "previous.json"))
    run(*identity, "protect", "--manifest", str(DEPLOYMENTS / "previous.json"))
    previous = {service: image_of(service) for service in args.services}
    try:
        attention_before = health_attention()
    except OSError as error:
        attention_before = [f"health_unreadable:{type(error).__name__}"]
    try:
        funnel_before: dict[str, object] = funnel()
    except (subprocess.CalledProcessError, json.JSONDecodeError) as error:
        funnel_before = {"unavailable": type(error).__name__}
    # The credential helper once stalled a build for 9.8 h; skip it and still fail fast.
    build_env = env | {"DOCKER_CONFIG": str(public_build_config())}
    compose("build", *args.services, env=build_env, timeout=BUILD_TIMEOUT_SECONDS)
    compose("pause", "dagster-daemon")
    migrated = replaced = False
    try:
        drain(args.drain_seconds, cancel_research=args.cancel_research)
        if applied != head:
            # Services refuse a schema that is not their exact head, so migrate while drained.
            compose("build", "migrate", env=build_env, timeout=BUILD_TIMEOUT_SECONDS)
            migrated = True  # a failed attempt still downgrades (a no-op if nothing applied)
            compose("run", "--rm", "--no-deps", "migrate", env=env)
        replaced = True
        compose(
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--wait",
            "--wait-timeout",
            "180",
            *args.services,
            env=env,
        )
        http_ok("startup")
        http_ok("health")
    except Exception:
        # Any failure after the build restores the previous images (and schema) as :latest.
        print("deploy failed; restoring previous release", file=sys.stderr, flush=True)
        for service, image in previous.items():
            run("docker", "image", "tag", image, f"contextual-{service}:latest")
        if migrated:
            compose("run", "--rm", "--no-deps", "migrate", "alembic", "downgrade", applied)
        if replaced:
            compose(
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "--wait",
                "--wait-timeout",
                "180",
                *args.services,
            )
        raise
    finally:
        # A redeployed daemon comes back unpaused; only resume the container we paused.
        daemon = compose("ps", "-q", "dagster-daemon", capture=True)
        if (
            run("docker", "inspect", daemon, "--format", "{{.State.Paused}}", capture=True)
            == "true"
        ):
            compose("unpause", "dagster-daemon")
    run(*identity, "manifest", "--output", str(DEPLOYMENTS / "current.json"))
    commit = run("git", "rev-parse", "HEAD", capture=True)
    attention_after = health_attention()
    print(
        json.dumps(
            {
                "deployed": args.services,
                "source_revision": revision,
                "git_commit": commit,
                "attention_before": attention_before,
                "attention_after": attention_after,
                # Stalls show up only after the next cycle; after the next close compare
                # `python -m quant_research.cli funnel` with this baseline.
                "new_attention": [item for item in attention_after if item not in attention_before],
                "funnel_before": funnel_before,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
