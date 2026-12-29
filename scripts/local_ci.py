"""Run the project's checks on this machine instead of GitHub Actions.

`make ci` checks what the branch changed since it left origin/main (committed, staged,
unstaged and untracked files):

- Python, unless only apps/web, docs or top-level Markdown changed: ruff on the changed Python
  files (the whole tree has older violations in hash-pinned sources), the OpenAPI contract
  check, and pytest. A branch that changes only test files runs just those files; any other
  Python change runs the fast tier plus the slow files it touched or whose fixtures it changed.
- Web, when apps/web or the CI itself changed: lint, typecheck, OpenAPI types check, vitest and
  Playwright. It runs beside pytest, its output in artifacts/ci/web.log.

`make ci-full` runs everything, slow tests included. A pass is recorded per commit in
artifacts/ci/passed, so the pre-push hook skips a clean commit that already passed.
Standard library only, so the hook can run it with any python3.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "artifacts/ci"
PASSED = OUT / "passed"
WEB = "apps/web/"
# Changing the CI itself runs every stage, so a broken stage cannot slip through.
CI_FILES = ("scripts/local_ci.py", "Makefile", ".githooks/", ".github/")
WEB_STEPS = (
    ("lint", ["npm", "run", "lint"]),
    ("typecheck", ["npx", "tsc", "--noEmit"]),
    ("openapi types", ["npm", "run", "api:types:check"]),
    ("vitest", ["npm", "run", "test:components"]),
    ("playwright", ["npm", "run", "test:e2e"]),
)


@dataclass
class Plan:
    python: bool = False
    web: bool = False
    contract: bool = False
    # None: the fast tier. A list: only these test files.
    test_files: list[str] | None = None
    slow_files: list[str] = field(default_factory=list)
    include_slow: bool = False
    lint_files: list[str] = field(default_factory=list)
    lint_all: bool = False


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout


def changed_files(base: str, fetch: bool = True) -> list[str]:
    remote, _, branch = base.partition("/")
    if fetch and branch:
        # A stale origin/main would count main's newer commits as this branch's changes.
        subprocess.run(["git", "fetch", "--quiet", remote, branch], cwd=ROOT, check=False)
    merge_base = _git("merge-base", "HEAD", base).strip()
    tracked = _git("diff", "--name-only", merge_base).splitlines()
    untracked = _git("ls-files", "--others", "--exclude-standard").splitlines()
    return sorted({path for path in tracked + untracked if path})


_ATTRIBUTED_IDENTITY = re.compile(r"claude|anthropic", re.I)
_ATTRIBUTED_MESSAGE = re.compile(
    r"^co-authored-by:.*(claude|anthropic)|claude\.ai/|generated with.*claude", re.I | re.M
)


def is_attributed(identity: str, message: str) -> bool:
    """Whether a commit credits Claude or Anthropic (AGENTS.md "Branches and commits").

    As its author or committer, or by a co-author, session or "generated with" line; a message
    that only mentions the model in its subject matter is fine.
    """

    return bool(_ATTRIBUTED_IDENTITY.search(identity) or _ATTRIBUTED_MESSAGE.search(message))


def attributed_commits(base: str) -> list[str]:
    """The branch's commits that credit Claude or Anthropic, plus a claude/ branch name."""

    log = _git("log", f"{base}..HEAD", "--format=%h%x1f%an %ae %cn %ce%x1f%B%x1e")
    found = [
        fields[0].strip()
        for fields in (entry.split("\x1f") for entry in log.split("\x1e"))
        if len(fields) == 3 and is_attributed(fields[1], fields[2])
    ]
    branch = _git("rev-parse", "--abbrev-ref", "HEAD").strip()
    return found + ([f"branch {branch}"] if branch.startswith("claude/") else [])


def slow_test_files() -> list[str]:
    """The SLOW_TEST_FILES set in tests/conftest.py, read without importing pytest."""

    text = (ROOT / "tests/conftest.py").read_text()
    block = text.split("SLOW_TEST_FILES", 1)[1].split(")", 1)[0]
    return sorted(f"tests/{name}" for name in re.findall(r'"(test_[\w]+\.py)"', block))


def _is_python_scope(path: str) -> bool:
    if path.startswith((WEB, "docs/")):
        return False
    return not ("/" not in path and path.endswith(".md"))


def _is_test_file(path: str) -> bool:
    return path.startswith("tests/") and Path(path).name.startswith("test_")


def _fixture_names(path: str) -> set[str]:
    """tests/fixtures/<name>/... and tests/fixtures/<name>.json are found by <name>."""

    if not path.startswith("tests/fixtures/"):
        return set()
    first = path.removeprefix("tests/fixtures/").split("/", 1)[0]
    return {first, Path(first).stem}


def related_slow_files(changed: list[str], slow: list[str], read=None) -> list[str]:
    """Slow test files the branch changed, directly or through a fixture they name.

    Slow files that only import a changed module are left to `make ci-full`: most source
    changes reach most of them, and together they take hours.
    """

    read = read or (lambda p: (ROOT / p).read_text())
    names: set[str] = set()
    for path in changed:
        names |= _fixture_names(path)
    patterns = [re.compile(rf"(?<![\w.]){re.escape(n)}(?![\w])") for n in sorted(names)]

    def names_fixture(test: str) -> bool:
        return (
            bool(patterns)
            and (ROOT / test).exists()
            and any(p.search(read(test)) for p in patterns)
        )

    return [test for test in slow if test in changed or names_fixture(test)]


def plan_for(changed: list[str] | None, slow: list[str], read=None) -> Plan:
    if changed is None:
        return Plan(python=True, web=True, contract=True, include_slow=True, lint_all=True)
    if not changed:
        return Plan()
    ci_changed = any(path.startswith(CI_FILES) for path in changed)
    python_paths = [path for path in changed if _is_python_scope(path)]
    plan = Plan(
        python=bool(python_paths) or ci_changed,
        web=ci_changed or any(path.startswith(WEB) for path in changed),
    )
    plan.contract = plan.python or f"{WEB}openapi.json" in changed
    plan.lint_files = [
        path for path in python_paths if path.endswith(".py") and (ROOT / path).exists()
    ]
    if not plan.python:
        return plan
    existing = [path for path in python_paths if (ROOT / path).exists()]
    if existing and not ci_changed and all(_is_test_file(path) for path in existing):
        plan.test_files = [path for path in existing if path.endswith(".py")]
    else:
        plan.slow_files = related_slow_files(python_paths, slow, read)
    return plan


def pytest_workers() -> str:
    """Half the cores, at most 8, so the laptop stays usable; PYTEST_WORKERS overrides it."""
    return os.environ.get("PYTEST_WORKERS") or str(min(8, max(1, (os.cpu_count() or 2) // 2)))


def pytest_command(plan: Plan) -> list[str]:
    command = ["uv", "run", "pytest", "-n", pytest_workers(), "--durations=15"]
    if plan.include_slow:
        return command
    if plan.test_files is not None:
        return command + plan.test_files
    # Related slow files run in the same session as the fast tier (INCLUDE_SLOW_FILES, read
    # by tests/conftest.py), so they share the workers.
    return command + ["-m", "not slow"]


def describe(plan: Plan, changed: list[str] | None) -> str:
    if changed is None:
        return "full run: everything, slow tests included"
    lines = [f"{len(changed)} changed file(s) since origin/main"]
    if plan.python:
        if plan.test_files is not None:
            lines.append(f"pytest: only the {len(plan.test_files)} changed test file(s)")
        else:
            lines.append(f"pytest: fast tier + {len(plan.slow_files)} related slow file(s)")
            lines += [f"  slow: {path}" for path in plan.slow_files]
    else:
        lines.append("pytest: skipped (no Python-affecting change)")
    web = "lint, typecheck, types, vitest, playwright" if plan.web else "skipped"
    lines.append(f"web: {web}")
    return "\n".join(lines)


def _run(label: str, command: list[str], cwd: Path = ROOT, env=None) -> bool:
    print(f"\n==> {label}: {' '.join(command)}", flush=True)
    return subprocess.run(command, cwd=cwd, env=env).returncode == 0


def _web_script() -> str:
    web = ROOT / WEB
    steps = []
    lock, installed = web / "package-lock.json", web / "node_modules/.package-lock.json"
    if not installed.exists() or installed.stat().st_mtime < lock.stat().st_mtime:
        steps.append("echo '==> npm ci' && npm ci")
    for label, command in WEB_STEPS:
        steps.append(f"echo '==> {label}' && {' '.join(command)}")
    return " && ".join(steps)


def _web_env() -> dict[str, str]:
    """A preinstalled browser directory (cloud sessions) may hold another Playwright release's
    Chromium; its version-free `chromium` link is used rather than downloading a browser."""

    env = dict(os.environ)
    shared = Path(env.get("PLAYWRIGHT_BROWSERS_PATH", "")) / "chromium"
    if env.get("PLAYWRIGHT_BROWSERS_PATH") and shared.exists():
        env.setdefault("PLAYWRIGHT_CHROMIUM_EXECUTABLE", str(shared))
    return env


def head_key() -> str | None:
    """The commit, when the tree is clean; a dirty tree has no reusable result."""

    if _git("status", "--porcelain").strip():
        return None
    return _git("rev-parse", "HEAD").strip()


def already_passed(key: str | None, full: bool) -> bool:
    if key is None or not PASSED.exists():
        return False
    wanted = {f"{key} full"} | (set() if full else {f"{key} changed"})
    return bool(wanted & set(PASSED.read_text().split("\n")))


def record_pass(key: str | None, full: bool) -> None:
    if key is None:
        return
    OUT.mkdir(parents=True, exist_ok=True)
    lines = PASSED.read_text().splitlines()[-200:] if PASSED.exists() else []
    PASSED.write_text("\n".join(lines + [f"{key} {'full' if full else 'changed'}"]) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--full", action="store_true", help="run everything, slow tests too")
    parser.add_argument("--base", default=os.environ.get("CI_BASE", "origin/main"))
    parser.add_argument("--if-needed", action="store_true", help="skip a commit that passed")
    parser.add_argument("--plan", action="store_true", help="print the plan and exit")
    parser.add_argument("--no-fetch", action="store_true", help="use the base ref as it is")
    args = parser.parse_args(argv)
    if hasattr(os, "nice"):
        # Checks run beside the live stack and the desktop; let both win the CPU.
        os.nice(10)

    key = head_key()
    if args.if_needed and already_passed(key, args.full):
        print(f"local CI: {key[:12] if key else ''} already passed; skipping")
        return 0
    changed = None if args.full else changed_files(args.base, fetch=not args.no_fetch)
    plan = plan_for(changed, slow_test_files())
    print(describe(plan, changed), flush=True)
    if args.plan:
        return 0
    blocked = [] if args.full else attributed_commits(args.base)
    if blocked:
        print(
            f"\nlocal CI FAILED: {', '.join(blocked)} carry Claude or Anthropic attribution; "
            'see AGENTS.md "Branches and commits"'
        )
        return 1

    started = time.monotonic()
    OUT.mkdir(parents=True, exist_ok=True)
    web_log = OUT / "web.log"
    web = None
    if plan.web:
        print(f"\n==> web checks in the background, log: {web_log.relative_to(ROOT)}", flush=True)
        with web_log.open("w") as log:
            web = subprocess.Popen(
                ["bash", "-c", _web_script()],
                cwd=ROOT / WEB,
                env=_web_env(),
                stdout=log,
                stderr=subprocess.STDOUT,
            )

    results: dict[str, bool] = {}
    if plan.lint_all:
        results["ruff"] = _run("ruff", ["uv", "run", "ruff", "check", "src", "tests", "scripts"])
    elif plan.lint_files:
        results["ruff"] = _run("ruff", ["uv", "run", "ruff", "check", *plan.lint_files])
    if plan.contract:
        results["openapi contract"] = _run(
            "openapi contract",
            [
                "uv",
                "run",
                "python",
                "-m",
                "quant_research.api.openapi_contract",
                "--check",
                f"{WEB}openapi.json",
            ],
        )
    if plan.python:
        env = dict(os.environ)
        if plan.slow_files:
            env["INCLUDE_SLOW_FILES"] = ",".join(Path(p).name for p in plan.slow_files)
        results["pytest"] = _run("pytest", pytest_command(plan), env=env)
    if web is not None:
        results["web"] = web.wait() == 0
        if not results["web"]:
            print(f"\n==> web failed; last lines of {web_log.relative_to(ROOT)}:")
            print("\n".join(web_log.read_text().splitlines()[-40:]))

    minutes = (time.monotonic() - started) / 60
    failed = [name for name, ok in results.items() if not ok]
    head = _git("rev-parse", "--short=12", "HEAD").strip()
    scope = "full" if args.full else "changed"
    if failed:
        print(f"\nlocal CI FAILED ({scope}) at {head}: {', '.join(failed)} [{minutes:.1f} min]")
        return 1
    ran = ", ".join(results) or "nothing to check"
    print(
        f"\nlocal CI passed ({scope}) at {head}{'' if key else ' + uncommitted changes'}: "
        f"{ran} [{minutes:.1f} min]"
    )
    record_pass(key, args.full)
    return 0


if __name__ == "__main__":
    sys.exit(main())
