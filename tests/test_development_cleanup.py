import os
import subprocess
from pathlib import Path

import pytest

from quant_research.source_identity import source_paths
from scripts.cleanup_contextual_docker import (
    cleanup_candidates,
    is_contextual_image,
    protected_manifest_image_ids,
)
from scripts.release_identity import rollback_tags, source_revision


def test_docker_cleanup_requires_project_identity_and_unused_image() -> None:
    images = {
        "sha256:active": {
            "id": "sha256:active",
            "repositories": ["contextual-api"],
            "labels": {},
        },
        "sha256:old": {
            "id": "sha256:old",
            "repositories": ["<none>"],
            "labels": {"com.contextual.project": "contextual"},
        },
        "sha256:foreign": {
            "id": "sha256:foreign",
            "repositories": ["another-project"],
            "labels": {},
        },
    }

    assert cleanup_candidates(images, {"sha256:active"}) == [images["sha256:old"]]


def test_compose_project_label_is_accepted_but_unrelated_names_are_not() -> None:
    assert is_contextual_image(
        repositories=["<none>"], labels={"com.docker.compose.project": "contextual"}
    )
    assert not is_contextual_image(repositories=["contextuality-api"], labels={})


def test_docker_cleanup_preserves_explicit_image_aliases():
    image = {
        "id": "sha256:aliased",
        "repositories": ["contextual-api"],
        "labels": {},
        "tags": ["contextual-api:saved-before-repair", "contextual-api:rollback"],
    }
    assert cleanup_candidates({image["id"]: image}, set()) == []


def test_docker_inventory_preserves_aliases_and_all_container_references(monkeypatch):
    import json

    from scripts import cleanup_contextual_docker as cleanup

    outputs = iter(
        [
            "\n".join(
                json.dumps({"ID": "sha256:old", "Repository": "contextual-api", "Tag": tag})
                for tag in ("saved", "rollback", "<none>")
            ),
            "contextual-api",
            '{"labels":null,"digests":[]}',
            "stopped-container\nrunning-container",
            "sha256:stopped\nsha256:running",
        ]
    )
    monkeypatch.setattr(cleanup, "_run", lambda _: next(outputs))
    images, used = cleanup.inventory()
    assert images["sha256:old"]["tags"] == ["contextual-api:rollback", "contextual-api:saved"]
    assert used == {"sha256:stopped", "sha256:running"}


def test_cleanup_protects_configured_startup_profile_and_digest_images(monkeypatch):
    import json

    from scripts import cleanup_contextual_docker as cleanup

    rows = [
        {"ID": key, "Repository": repo, "Tag": tag}
        for key, repo, tag in [
            ("startup", "contextual-migrate", "latest"),
            ("profile", "contextual-maintenance", "recovery"),
            ("pinned", "contextual-pinned", "<none>"),
            ("tagged-pin", "contextual-tools", "stable"),
            ("registry-pin", "localhost:5000/contextual-tools", "stable"),
            ("old", "contextual-migrate", "old-release"),
        ]
    ]

    def run(command):
        if command[:3] == ["docker", "image", "ls"]:
            return "\n".join(json.dumps(row) for row in rows)
        if command[:2] == ["docker", "compose"]:
            assert command[2:] == ["--profile", "*", "config", "--images"]
            return (
                "contextual-migrate\ncontextual-maintenance:recovery\ncontextual-pinned@sha256:pin\n"
                "contextual-tools:stable@sha256:tagged\n"
                "localhost:5000/contextual-tools:stable@sha256:registry"
            )
        if command[:3] == ["docker", "image", "inspect"]:
            return json.dumps(
                {
                    "labels": {},
                    "digests": {
                        "pinned": ["contextual-pinned@sha256:pin"],
                        "tagged-pin": ["contextual-tools@sha256:tagged"],
                        "registry-pin": ["localhost:5000/contextual-tools@sha256:registry"],
                    }.get(command[3], []),
                }
            )
        assert command == ["docker", "ps", "-aq"]
        return ""

    monkeypatch.setattr(cleanup, "_run", run)
    images, protected = cleanup.inventory()
    assert protected == {"startup", "profile", "pinned", "tagged-pin", "registry-pin"}
    assert [item["id"] for item in cleanup.cleanup_candidates(images, protected)] == ["old"]


def test_cleanup_aborts_without_removing_images_when_compose_config_fails(monkeypatch):
    from scripts import cleanup_contextual_docker as cleanup

    calls = []

    def run(command):
        calls.append(command)
        if command[:2] == ["docker", "compose"]:
            raise RuntimeError("invalid compose configuration")
        assert command[:3] == ["docker", "image", "ls"]
        return '{"ID":"old","Repository":"contextual-api","Tag":"old"}'

    monkeypatch.setattr(cleanup, "_run", run)
    monkeypatch.setattr("sys.argv", ["cleanup_contextual_docker.py", "--apply"])
    with pytest.raises(RuntimeError, match="invalid compose configuration"):
        cleanup.main()
    assert len(calls) == 2


@pytest.mark.parametrize("failure", ["", "deploy"])
def test_rebuild_cleans_only_after_a_successful_scoped_deploy(tmp_path, failure):
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "Makefile").write_text((root / "Makefile").read_text())
    binary = tmp_path / "bin"
    binary.mkdir()
    command = """#!/bin/sh
printf '%s %s\\n' "${0##*/}" "$*" >> "$REBUILD_LOG"
case "$REBUILD_FAIL:${0##*/} $*" in
  'deploy:uv run python scripts/deploy_services.py '*) exit 1 ;;
esac
"""
    for name in ("uv", "docker", "python3"):
        path = binary / name
        path.write_text(command)
        path.chmod(0o755)
    log = tmp_path / "commands.log"
    result = subprocess.run(
        ["make", "rebuild", "SERVICES=api"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "REBUILD_LOG": str(log),
            "REBUILD_FAIL": failure,
        },
        capture_output=True,
        text=True,
    )
    commands = log.read_text().splitlines()
    # The deploy script owns build, drain, migration, health and rollback; cleanup never
    # runs unless it reported success.
    assert commands[0] == "uv run python scripts/deploy_services.py api"
    cleanup = "python3 scripts/cleanup_contextual_docker.py --apply"
    assert (cleanup in commands) is (not failure), result.stderr
    assert (result.returncode == 0) is (not failure), result.stderr


def test_source_revision_is_stable_and_content_sensitive(tmp_path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    first = source_revision(tmp_path)
    assert first == source_revision(tmp_path)

    (tmp_path / "Dockerfile").write_text("FROM busybox\n")
    assert source_revision(tmp_path) != first


def test_source_revision_ignores_runtime_dagster_storage(tmp_path) -> None:
    (tmp_path / "dagster" / "storage").mkdir(parents=True)
    (tmp_path / "dagster" / "dagster.yaml").write_text("storage: configured\n")
    first = source_revision(tmp_path)

    (tmp_path / "dagster" / "storage" / "run-state").write_text("runtime mutation\n")

    assert source_revision(tmp_path) == first


def test_source_revision_keeps_only_source_files_and_does_not_follow_directory_links(
    tmp_path,
) -> None:
    included = {"Makefile", "src/a.py", "apps/web/app/page.tsx", "dagster/dagster.yaml"}
    excluded = {
        "migrations/.DS_Store",
        "src/__pycache__/a.pyc",
        "src/artifacts/receipt.json",
        "apps/web/.env.local",
        "apps/web/.playwright-cli/page.yml",
        "apps/web/.vercel/project.json",
        "apps/web/tsconfig.tsbuildinfo",
        "apps/web/node_modules/dependency/index.js",
        "apps/web/.next/server/app.js",
        "apps/web/test-results/result.json",
        "dagster/storage/run.json",
        "deploy/oracle/contextual_oci",
        "deploy/oracle/contextual_oci.pub",
        "vendor/code.py",
    }
    for relative in included | excluded:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative)
    (tmp_path / "src/file_link.py").symlink_to(tmp_path / "vendor/code.py")
    (tmp_path / "src/directory_link").symlink_to(tmp_path / "vendor", target_is_directory=True)
    (tmp_path / "src/broken_link").symlink_to(tmp_path / "absent")
    included.add("src/file_link.py")
    assert [path.relative_to(tmp_path).as_posix() for path in source_paths(tmp_path)] == sorted(
        included
    )
    before = source_revision(tmp_path)
    for relative in excluded - {"vendor/code.py"}:
        (tmp_path / relative).write_text("runtime change")
    assert source_revision(tmp_path) == before
    (tmp_path / "vendor/code.py").write_text("linked source change")
    assert source_revision(tmp_path) != before
    (tmp_path / "src/new.py").write_text("new source")
    assert tmp_path / "src/new.py" in source_paths(tmp_path)


def test_deployment_manifests_protect_rollback_images(tmp_path) -> None:
    manifest = tmp_path / "previous.json"
    manifest.write_text('{"images": [{"ID": "sha256:rollback"}]}')

    assert protected_manifest_image_ids([manifest, tmp_path / "missing.json"]) == {
        "sha256:rollback"
    }


def test_rollback_tags_include_only_labeled_contextual_images() -> None:
    manifest = {
        "images": [
            {"ID": "sha256:api", "Repository": "contextual-api"},
            {"ID": "sha256:postgres", "Repository": "postgres"},
            {"ID": "sha256:foreign", "Repository": "contextual-foreign"},
        ],
        "image_labels": {
            "sha256:api": {"com.contextual.project": "contextual"},
            "sha256:postgres": {},
            "sha256:foreign": {"com.contextual.project": "other"},
        },
    }

    assert rollback_tags(manifest) == [("sha256:api", "contextual-api:rollback")]


def test_deployment_manifest_preserves_mixed_running_revisions(monkeypatch) -> None:
    import json

    from scripts import release_identity

    def run(command, *, required=True):
        if command[:3] == ["docker", "compose", "ps"]:
            return json.dumps(
                [
                    {"ID": "worker-container", "Service": "dagster-code"},
                    {"ID": "api-container", "Service": "api"},
                ]
            )
        if command[:2] == ["docker", "inspect"]:
            identity = command[2]
            return json.dumps(
                {
                    "image_id": "image-" + identity,
                    "labels": {
                        "org.opencontainers.image.revision": identity,
                        "com.contextual.project": "contextual",
                    },
                    "configured_image": "contextual-" + identity,
                }
            )
        if command[:3] == ["docker", "image", "inspect"]:
            return "unavailable" if command[3] == "image-worker-container" else command[3]
        return "schema-head"

    monkeypatch.setattr(release_identity, "_run", run)
    monkeypatch.setattr(release_identity, "source_revision", lambda root: "unbuilt-working-tree")
    manifest = release_identity.deployment_manifest()
    assert manifest["source_revision_scope"] == "working_tree_at_capture"
    assert manifest["source_revision"] == "unbuilt-working-tree"
    assert manifest["services"] == [
        {
            "service": "api",
            "container_id": "api-container",
            "image_id": "image-api-container",
            "source_revision": "api-container",
            "image_available": True,
        },
        {
            "service": "dagster-code",
            "container_id": "worker-container",
            "image_id": "image-worker-container",
            "source_revision": "worker-container",
            "image_available": False,
        },
    ]
    assert rollback_tags(manifest) == [("image-api-container", "contextual-api-container:rollback")]
