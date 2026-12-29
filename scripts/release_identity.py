from __future__ import annotations

import argparse
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quant_research.source_identity import source_revision

ROOT = Path(__file__).resolve().parents[1]
def _run(command: list[str], *, required: bool = True) -> str:
    result = subprocess.run(
        command,
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    if required and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "command failed"
        raise RuntimeError(f"{' '.join(command)}: {detail}")
    return result.stdout.strip() if result.returncode == 0 else "unavailable"


def _json_records(output: str) -> list[dict[str, Any]]:
    if not output:
        return []
    try:
        decoded = json.loads(output)
    except json.JSONDecodeError:
        decoded = [json.loads(line) for line in output.splitlines() if line.strip()]
    if isinstance(decoded, dict):
        return [decoded]
    if not isinstance(decoded, list) or not all(isinstance(item, dict) for item in decoded):
        raise RuntimeError("docker compose images returned an unexpected JSON shape")
    return decoded


def deployment_manifest() -> dict[str, Any]:
    # Running containers can outlive their image-store entries after local image cleanup.
    containers = _json_records(_run(["docker", "compose", "ps", "--all", "--format", "json"]))
    images = []
    services = []
    labels: dict[str, dict[str, str]] = {}
    availability: dict[str, bool] = {}
    for container in containers:
        identity = json.loads(_run([
            "docker", "inspect", str(container["ID"]), "--format",
            '{"image_id":{{json .Image}},"labels":{{json .Config.Labels}},'
            '"configured_image":{{json .Config.Image}}}',
        ]))
        image_id = identity["image_id"]
        container_labels = identity["labels"] or {}
        labels[image_id] = container_labels
        if image_id not in availability:
            availability[image_id] = _run(
                ["docker", "image", "inspect", image_id, "--format", "{{.Id}}"], required=False
            ) != "unavailable"
        reference = identity["configured_image"]
        repository = reference.split("@", 1)[0]
        if ":" in repository.rsplit("/", 1)[-1]:
            repository = repository.rsplit(":", 1)[0]
        images.append({
            "ContainerName": container.get("Name"),
            "ID": image_id,
            "Repository": repository,
            "image_available": availability[image_id],
        })
        services.append({
            "service": container["Service"],
            "container_id": container["ID"],
            "image_id": image_id,
            "source_revision": container_labels.get("org.opencontainers.image.revision"),
            "image_available": availability[image_id],
        })
    return {
        "schema_version": 1,
        "captured_at": datetime.now(UTC).isoformat(),
        "source_revision": source_revision(ROOT),
        "source_revision_scope": "working_tree_at_capture",
        "services": sorted(services, key=lambda item: item["service"]),
        "expected_database_revision": _run(["uv", "run", "alembic", "heads"], required=False),
        "deployed_database_revision": _run(
            ["docker", "compose", "exec", "-T", "api", "alembic", "current"],
            required=False,
        ),
        "images": images,
        "image_labels": labels,
    }


def write_manifest(output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(f"{output.suffix}.tmp")
    temporary.write_text(json.dumps(deployment_manifest(), indent=2, sort_keys=True) + "\n")
    temporary.replace(output)
    print(output.relative_to(ROOT) if output.is_relative_to(ROOT) else output)


def rollback_tags(manifest: dict[str, Any]) -> list[tuple[str, str]]:
    labels_by_id = manifest.get("image_labels", {})
    tags: set[tuple[str, str]] = set()
    for image in manifest.get("images", []):
        image_id = str(image.get("ID") or image.get("Id") or image.get("ImageID") or "")
        repository = str(image.get("Repository") or "")
        if (
            image_id
            and image.get("image_available", True)
            and repository.startswith("contextual-")
            and labels_by_id.get(image_id, {}).get("com.contextual.project") == "contextual"
        ):
            tags.add((image_id, f"{repository}:rollback"))
    return sorted(tags)


def protect_rollback_images(manifest_path: Path) -> None:
    manifest = json.loads(manifest_path.read_text())
    tags = rollback_tags(manifest)
    for image_id, tag in tags:
        _run(["docker", "image", "tag", image_id, tag])
    print(f"rollback_images_tagged={len(tags)}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fingerprint or inventory a Contextual deployment."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("fingerprint", help="print the deterministic deployable-source digest")
    manifest = subparsers.add_parser("manifest", help="write image and schema rollback evidence")
    manifest.add_argument("--output", type=Path, required=True)
    protect = subparsers.add_parser("protect", help="pin project images named by a manifest")
    protect.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "fingerprint":
        print(source_revision(ROOT))
    elif args.command == "protect":
        protect_rollback_images(args.manifest.resolve())
    else:
        write_manifest(args.output.resolve())


if __name__ == "__main__":
    main()
