from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]


@dataclass(frozen=True)
class ConfiguredSource:
    name: str
    enabled: bool
    source_type: str
    evidence_tier: str
    cadence: str
    retention: str
    entitlement: str = "public"
    signal_use: str = "unspecified"
    retry_policy: dict[str, Any] = field(default_factory=dict)
    configuration: dict[str, Any] = field(default_factory=dict)


def load_source_registry(path: Path) -> dict[str, ConfiguredSource]:
    if not path.is_file():
        raise FileNotFoundError(f"source registry not found: {path}")
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict) or not isinstance(payload.get("sources"), list):
        raise ValueError("source registry must contain a top-level 'sources' list")
    output: dict[str, ConfiguredSource] = {}
    for item in payload.get("sources", []):
        if not isinstance(item, dict):
            raise ValueError("each configured source must be a mapping")
        name = str(item["name"])
        if name in output:
            raise ValueError(f"duplicate configured source: {name}")
        source = ConfiguredSource(
            name=name,
            enabled=bool(item.get("enabled", True)),
            source_type=str(item["type"]),
            evidence_tier=str(item.get("evidence_tier", "primary")),
            cadence=str(item.get("cadence", "hourly")),
            retention=str(item.get("retention", "metadata_and_source_copy")),
            entitlement=str(item.get("entitlement", "public")),
            signal_use=str(item.get("signal_use", "unspecified")),
            retry_policy=dict(item.get("retry_policy", {})),
            configuration=dict(item.get("configuration", {}))
            if isinstance(item.get("configuration", {}), dict)
            else {},
        )
        output[source.name] = source
    missing = {"sec_edgar", "alpaca_basic"} - output.keys()
    if missing:
        raise ValueError(f"missing required source configuration: {sorted(missing)}")
    return output
