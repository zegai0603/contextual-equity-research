from __future__ import annotations

import re

from quant_research.domain.enums import ValidationSeverity
from quant_research.domain.source_schemas import (
    ExtractedEvent,
    NormalizedDocument,
    ValidationIssue,
)


def claim_numeric_attribution_issue(text: str, actor: str, metric: str | None) -> str | None:
    """Reject explicit other-entity ownership, without demanding issuer names in every row.

    Filing identity authenticates the publisher, not the economic subject of each number.
    Unnamed consolidated rows remain usable; ambiguous free-text extraction still needs
    the ordinary span/unit/period checks before valuation.
    """
    if metric not in {"revenue", "margin", "cash flow", "debt", "savings", "headcount"}:
        return None
    name = r"[A-Z][A-Za-z0-9&.-]*(?:\s+[A-Z][A-Za-z0-9&.-]*){0,6}"
    label = re.escape(metric) + r"s?"
    owners = [
        match.group("owner")
        for pattern in (
            rf"(?i:\b{label}\s+(?:for|of)\s+)(?P<owner>{name})",
            rf"\b(?P<owner>{name})[’']s\s+(?i:(?:total\s+|annual\s+)?{label}\b)",
        )
        for match in re.finditer(pattern, text)
    ]
    actor_words = re.findall(r"[a-z0-9]+", actor.casefold())
    while actor_words and actor_words[-1] in {
        "inc",
        "corp",
        "corporation",
        "ltd",
        "limited",
        "plc",
    }:
        actor_words.pop()
    period_words = set(
        [
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
            "jan",
            "feb",
            "mar",
            "apr",
            "jun",
            "jul",
            "aug",
            "sep",
            "sept",
            "oct",
            "nov",
            "dec",
            "fiscal",
            "calendar",
            "first",
            "second",
            "third",
            "fourth",
            "current",
            "prior",
            "previous",
            "last",
            "next",
            "full",
            "the",
            "year",
            "years",
            "quarter",
            "quarters",
            "month",
            "months",
            "period",
            "periods",
            "ended",
            "ending",
            "through",
            "to",
        ]
    )
    for owner in owners:
        words = re.findall(r"[a-z0-9]+", owner.casefold())
        # “Revenue for June-August Period” names a reporting window, not a company.
        if words and all(
            word in period_words or re.fullmatch(r"q[1-4]|h[12]|fy[0-9]*|[0-9]{4}", word)
            for word in words
        ):
            continue
        if words in (["company"], ["the", "company"], ["issuer"], ["registrant"]):
            continue
        if (
            actor_words
            and words
            and (words == actor_words[: len(words)] or actor_words == words[: len(actor_words)])
        ):
            continue
        return "numeric_metric_belongs_to_other_entity"
    return None


def validate_event(
    document: NormalizedDocument, event: ExtractedEvent, entity_gate: float = 0.90
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if event.subtype in {"unclassified", "periodic_filing_no_current_event"}:
        issues.append(
            ValidationIssue(
                severity=ValidationSeverity.HIGH,
                code="current_event_evidence_missing",
                message=(
                    "No current-period, event-specific statement supports the proposed event label"
                ),
            )
        )
    if not event.entities or event.entities[0].confidence < entity_gate:
        issues.append(
            ValidationIssue(
                severity=ValidationSeverity.CRITICAL,
                code="entity_unresolved",
                message=f"No entity cleared the {entity_gate:.2f} confidence gate",
            )
        )
    for index, claim in enumerate(event.claims):
        actual = document.text[claim.evidence.start : claim.evidence.end]
        if actual != claim.evidence.text:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.CRITICAL,
                    code="evidence_span_mismatch",
                    message="Claim evidence does not match normalized source text",
                    claim_index=index,
                )
            )
        if claim.value is not None and claim_numeric_attribution_issue(
            claim.evidence.text, claim.actor, claim.metric
        ):
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.MEDIUM,
                    code="numeric_metric_belongs_to_other_entity",
                    message=(
                        "Financial number belongs to another entity; retain the event for research"
                    ),
                    claim_index=index,
                )
            )
        if claim.value is not None and claim.unit in {"%", "percent"} and abs(claim.value) > 1000:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.HIGH,
                    code="impossible_percentage",
                    message="Percentage magnitude exceeds the deterministic limit",
                    claim_index=index,
                )
            )
    for index, asset in enumerate(event.contingent_assets):
        actual = document.text[asset.evidence.start : asset.evidence.end]
        if actual != asset.evidence.text:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.CRITICAL,
                    code="contingent_asset_evidence_span_mismatch",
                    message="Contingent-asset evidence does not match normalized source text",
                    claim_index=index,
                )
            )
        if asset.disclosed_probability is not None and not 0 <= asset.disclosed_probability <= 1:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.HIGH,
                    code="impossible_contingent_probability",
                    message="Contingent probability must be between zero and one",
                    claim_index=index,
                )
            )
    if not event.claims:
        issues.append(
            ValidationIssue(
                severity=ValidationSeverity.MEDIUM,
                code="no_atomic_claims",
                message="No material source-linked claims were extracted",
            )
        )
    return issues
