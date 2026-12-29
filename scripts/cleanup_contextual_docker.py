from __future__ import annotations

import argparse
import json
import subprocess
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

PROJECT_LABELS = {
    "com.contextual.project": "contextual",
    "com.docker.compose.project": "contextual",
}
ROOT = Path(__file__).resolve().parents[1]
DEPLOYMENT_MANIFESTS = (
    ROOT / "artifacts/runtime/deployments/current.json",
    ROOT / "artifacts/runtime/deployments/previous.json",
)


def _run(command: list[str]) -> str:
    result = subprocess.run(command, cwd=ROOT, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "command failed"
        raise RuntimeError(f"{' '.join(command)}: {detail}")
    return result.stdout.strip()


def _json_lines(output: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def is_contextual_image(*, repositories: Iterable[str], labels: dict[str, str]) -> bool:
    return any(repository.startswith("contextual-") for repository in repositories) or any(
        labels.get(key) == value for key, value in PROJECT_LABELS.items()
    )


def cleanup_candidates(
    images: dict[str, dict[str, Any]], used_image_ids: set[str]
) -> list[dict[str, Any]]:
    return sorted(
        (
            image
            for image_id, image in images.items()
            if image_id not in used_image_ids
            and len(image.get("tags", [])) <= 1
            and is_contextual_image(
                repositories=image["repositories"], labels=image.get("labels", {})
            )
        ),
        key=lambda image: str(image["id"]),
    )


def protected_manifest_image_ids(paths: Iterable[Path] = DEPLOYMENT_MANIFESTS) -> set[str]:
    protected: set[str] = set()
    for path in paths:
        if not path.is_file():
            continue
        manifest = json.loads(path.read_text())
        for image in manifest.get("images", []):
            image_id = image.get("ID") or image.get("Id") or image.get("ImageID")
            if image_id:
                protected.add(str(image_id))
    return protected


def inventory() -> tuple[dict[str, dict[str, Any]], set[str]]:
    rows = _json_lines(_run(["docker", "image", "ls", "--no-trunc", "--format", "{{json .}}"]))
    configured: set[str] = set()
    for name in _run(["docker", "compose", "--profile", "*", "config", "--images"]).splitlines():
        repository, separator, digest = name.partition("@")
        tagged = ":" in repository.rsplit("/", 1)[-1]
        if separator:
            repository = repository.rsplit(":", 1)[0] if tagged else repository
            configured.add(f"{repository}@{digest}")
        else:
            configured.add(name if tagged else f"{name}:latest")
    repositories: dict[str, set[str]] = defaultdict(set)
    tags: dict[str, set[str]] = defaultdict(set)
    sizes: dict[str, str] = {}
    for row in rows:
        image_id = str(row["ID"])
        repositories[image_id].add(str(row.get("Repository", "<none>")))
        if row.get("Tag") not in (None, "<none>"):
            tags[image_id].add(f"{row['Repository']}:{row['Tag']}")
        sizes[image_id] = str(row.get("Size", "unknown"))

    images: dict[str, dict[str, Any]] = {}
    configured_ids: set[str] = set()
    for image_id, names in repositories.items():
        metadata = json.loads(
            _run(
                [
                    "docker",
                    "image",
                    "inspect",
                    image_id,
                    "--format",
                    '{"labels":{{json .Config.Labels}},"digests":{{json .RepoDigests}}}',
                ]
            )
        )
        # Startup and opt-in services need their configured image without a live container.
        if configured & (tags[image_id] | set(metadata["digests"] or [])):
            configured_ids.add(image_id)
        images[image_id] = {
            "id": image_id,
            "repositories": sorted(names),
            # Explicit aliases may pin historical images; never force their removal.
            "tags": sorted(tags[image_id]),
            "size": sizes[image_id],
            "labels": {str(key): str(value) for key, value in (metadata["labels"] or {}).items()},
        }

    container_ids = _run(["docker", "ps", "-aq"]).splitlines()
    used = (
        set(
            _run(
                ["docker", "container", "inspect", *container_ids, "--format", "{{.Image}}"]
            ).splitlines()
        )
        if container_ids
        else set()
    )
    return images, used | configured_ids


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Preview or remove only unused images attributable to Contextual."
    )
    parser.add_argument("--apply", action="store_true", help="remove the listed image IDs")
    args = parser.parse_args()
    images, used = inventory()
    candidates = cleanup_candidates(images, used | protected_manifest_image_ids())
    for image in candidates:
        action = "remove" if args.apply else "would remove"
        print(f"{action}\t{image['size']}\t{image['id']}\t{','.join(image['repositories'])}")
        if args.apply:
            _run(["docker", "image", "rm", str(image["id"])])
    print(f"{'removed' if args.apply else 'candidate'}_images\t{len(candidates)}")


if __name__ == "__main__":
    main()
