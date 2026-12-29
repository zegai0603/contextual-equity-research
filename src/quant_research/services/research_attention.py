"""Research attention is separate from financial eligibility and trading permission."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from quant_research.payload_hash import hash_payload

ATTENTION_POLICY_VERSION = "research-attention.v1"


def attention_reason(
    current: dict[str, Any], previous: dict[str, Any] | None, *, held: bool = False
) -> str | None:
    if previous is None:
        return None if held else "new_research"
    if set(current.get("evidence", [])) - set(previous.get("evidence", [])):
        return "new_evidence"
    if set(current.get("blockers", [])) < set(previous.get("blockers", [])):
        return "resolved_blocker"
    # A new screen methodology re-underwrites the same evidence, so the old verdict no longer
    # stands; score moves under one methodology still never reopen research.
    if (
        current.get("methodology") is not None
        and previous.get("methodology") is not None
        and current["methodology"] != previous["methodology"]
    ):
        return "methodology_changed"
    if current.get("share_basis") is None or current.get("share_basis") != previous.get(
        "share_basis"
    ):
        return None
    try:
        price = Decimal(str(current.get("price")))
        baseline = Decimal(str(previous.get("price")))
        if (
            price.is_finite()
            and baseline.is_finite()
            and price > 0
            and baseline > 0
            and abs(price / baseline - 1) >= Decimal("0.10")
        ):
            return "material_price_change"
    except InvalidOperation:
        pass
    return None


def _economic_value(value: Any) -> Any:
    try:
        number = Decimal(str(value))
        return format(number.normalize(), "f") if number.is_finite() else value
    except InvalidOperation:
        return value


def publication_attention_state(payload: dict[str, Any]) -> dict[str, Any]:
    """Compare source/economic content, never snapshot IDs, clocks or score changes."""
    evidence: set[str] = set()
    for source in payload.get("sources", []):
        if source.get("kind") == "captured_document" and source.get("content_sha256"):
            evidence.add("document:" + str(source["content_sha256"]))
        elif source.get("accession"):
            evidence.add("filing:" + str(source["accession"]))
    for claim in payload.get("claims", []):
        evidence.add(
            "claim:"
            + hash_payload(
                {
                    key: _economic_value(claim.get(key)) if key == "value" else claim.get(key)
                    for key in (
                        "kind",
                        "actor",
                        "action",
                        "metric",
                        "value",
                        "unit",
                        "evidence_text",
                    )
                }
            )
        )
    shares = None
    for snapshot in payload.get("fundamental_snapshots", []):
        for name, metric in snapshot.get("metrics", {}).items():
            if "share" in name:
                continue
            if isinstance(metric, dict) and metric.get("value") is not None:
                evidence.add(
                    "metric:"
                    + hash_payload(
                        [
                            name,
                            {
                                key: _economic_value(metric.get(key))
                                if key == "value"
                                else metric.get(key)
                                for key in ("value", "unit", "start", "end")
                            },
                        ]
                    )
                )
    for capital in payload.get("capital_structure_snapshots", []):
        if capital.get("current_shares") is not None:
            shares = str(Decimal(str(capital["current_shares"])).normalize())
    candidate = payload.get("candidate", {})
    audit = payload.get("automated_evaluation", {}).get("audit", {})
    # Portfolio/policy and dependent risk artefacts are not new financial evidence.
    blockers = [
        str(value)
        for value in audit.get("core_execution_blockers", [])
        if str(value).startswith(
            (
                "source_evidence:",
                "unsupported_processing:",
                "unresolved_core_evidence:",
                "missing_valuation",
                "missing_typed_valuation",
                "missing_base_and_downside",
                "screen_diagnostic_has_no_underwritten_valuation",
                "invalid_base_downside_ordering",
            )
        )
    ]
    return {
        "evidence": sorted(evidence),
        "blockers": sorted(blockers),
        "price": candidate.get("prices", {}).get("current_review"),
        "share_basis": shares,
        "methodology": (payload.get("feature_snapshot") or {}).get("calculation_version"),
    }
