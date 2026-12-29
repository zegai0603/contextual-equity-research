from __future__ import annotations

from hashlib import sha256
from pathlib import Path

SOURCE_ROOTS = ("apps/web", "config", "dagster", "deploy", "migrations", "scripts", "src")
SOURCE_FILES = (
    ".dockerignore",
    "Dockerfile",
    "Makefile",
    "README.md",
    "alembic.ini",
    "docker-compose.yml",
    "pyproject.toml",
    "uv.lock",
)
EXCLUDED_PARTS = {
    ".DS_Store",
    ".git",
    ".mypy_cache",
    ".next",
    ".playwright-cli",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    ".vercel",
    "__pycache__",
    "artifacts",
    "node_modules",
    "playwright-report",
    "test-results",
}
EXCLUDED_PATHS = {
    "dagster/storage",
    "deploy/oracle/contextual_oci",
    "deploy/oracle/contextual_oci.pub",
}


def source_paths(root: Path) -> list[Path]:
    paths = [root / relative for relative in SOURCE_FILES if (root / relative).is_file()]
    for relative in SOURCE_ROOTS:
        source_root = root / relative
        if not source_root.exists():
            continue
        for directory, subdirectories, filenames in source_root.walk():
            # Prune before descending; dependency/build trees are not source inputs.
            subdirectories[:] = [
                name
                for name in subdirectories
                if name not in EXCLUDED_PARTS
                and not any(
                    (directory / name).relative_to(root).is_relative_to(excluded)
                    for excluded in EXCLUDED_PATHS
                )
            ]
            paths.extend(
                path
                for name in filenames
                if not name.startswith(".env")
                and not name.endswith(".tsbuildinfo")
                and name not in EXCLUDED_PARTS
                if (path := directory / name).is_file()
                and not any(
                    path.relative_to(root).is_relative_to(excluded) for excluded in EXCLUDED_PATHS
                )
            )
    return sorted(set(paths), key=lambda path: path.relative_to(root).as_posix())


def source_revision(root: Path) -> str:
    digest = sha256()
    for path in source_paths(root):
        relative = path.relative_to(root).as_posix().encode()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        content = path.read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()
