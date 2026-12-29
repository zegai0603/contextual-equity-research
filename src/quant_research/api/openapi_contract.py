from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, cast

from quant_research.api.main import app


def _resolve_ref(document: dict[str, Any], reference: str) -> dict[str, Any]:
    target: Any = document
    for part in reference.removeprefix("#/").split("/"):
        target = target[part]
    return cast(dict[str, Any], target)


def unconstrained_response_objects(
    document: dict[str, Any],
    *,
    paths: frozenset[str] | None = None,
) -> list[str]:
    """Locate open object values reachable from every public GET response."""

    issues: list[str] = []
    reference_issues: dict[tuple[str, frozenset[str]], tuple[str, ...]] = {}
    paths = paths or frozenset(
        path for path, operations in document.get("paths", {}).items() if "get" in operations
    )

    def walk(node: Any, location: str, active_refs: frozenset[str]) -> None:
        if not isinstance(node, dict):
            return
        reference = node.get("$ref")
        if isinstance(reference, str):
            if reference not in active_refs:
                key = (reference, active_refs)
                if key not in reference_issues:
                    start = len(issues)
                    walk(
                        _resolve_ref(document, reference),
                        f"{location} -> {reference}",
                        active_refs | {reference},
                    )
                    reference_issues[key] = tuple(
                        issue[len(location) :] for issue in issues[start:]
                    )
                else:
                    issues.extend(location + suffix for suffix in reference_issues[key])
            return
        if not node:
            issues.append(f"{location}: empty schema")
            return

        object_like = (
            node.get("type") == "object" or "properties" in node or "additionalProperties" in node
        )
        if object_like:
            additional = node.get("additionalProperties")
            if additional is True or additional == {}:
                issues.append(f"{location}: unconstrained additionalProperties")
            elif isinstance(additional, dict):
                walk(additional, f"{location}.*", active_refs)
            elif additional is None:
                issues.append(f"{location}: unspecified additionalProperties")
            for name, child in node.get("properties", {}).items():
                walk(child, f"{location}.{name}", active_refs)

        if "items" in node:
            walk(node["items"], f"{location}[]", active_refs)
        for keyword in ("allOf", "anyOf", "oneOf"):
            for index, child in enumerate(node.get(keyword, [])):
                walk(child, f"{location}.{keyword}[{index}]", active_refs)

    for path in sorted(paths):
        operation = document.get("paths", {}).get(path, {}).get("get")
        if operation is None:
            issues.append(f"{path}: missing GET operation")
            continue
        for status, response in operation.get("responses", {}).items():
            if not str(status).startswith("2"):
                continue
            for media_type, content in response.get("content", {}).items():
                walk(
                    content.get("schema", {}),
                    f"{path} GET {status} {media_type}",
                    frozenset(),
                )
    return issues


def validate_response_contracts(document: dict[str, Any]) -> None:
    issues = unconstrained_response_objects(document)
    if issues:
        raise RuntimeError("Unconstrained active response objects:\n" + "\n".join(issues))


def canonical_openapi() -> str:
    """Return the current API contract deterministically for client generation/diffing."""

    document = app.openapi()
    validate_response_contracts(document)
    return json.dumps(document, indent=2, sort_keys=True, default=str) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate Contextual's canonical OpenAPI schema")
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--output", type=Path)
    destination.add_argument("--check", type=Path)
    args = parser.parse_args()
    payload = canonical_openapi()
    if args.check:
        current = args.check.read_text(encoding="utf-8") if args.check.is_file() else None
        if current != payload:
            raise SystemExit(f"OpenAPI contract is stale: regenerate {args.check} with --output")
    elif args.output:
        args.output.write_text(payload, encoding="utf-8")
    else:
        print(payload, end="")


if __name__ == "__main__":
    main()
