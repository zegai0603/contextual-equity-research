from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import Field, model_validator

from quant_research.domain.schema_base import ImmutableModel

PriceMetric = Literal["current_review_price", "paper_mark_price"]
BooleanMetric = Literal[
    "fundamental_snapshot_changed",
    "research_case_rejected",
    "event_source_status_updated",
    "event_source_status_failed",
]
FalsifierMetric = PriceMetric | BooleanMetric
FalsifierOperator = Literal["lt", "lte", "gt", "gte", "eq"]
FalsifierAction = Literal["review", "break"]
INTRINSIC_DOWNSIDE_MONITORING = "intrinsic-downside-source-monitoring.v1"


def intrinsic_value_monitoring(exit_policy: object) -> bool:
    """Only a frozen prospective marker separates intrinsic value from a price stop."""
    return isinstance(exit_policy, dict) and (
        exit_policy.get("monitoring_policy") == INTRINSIC_DOWNSIDE_MONITORING
    )


class ExecutableFalsifier(ImmutableModel):
    """A deterministic monitoring rule that can affect an approved paper case."""

    id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    statement: str = Field(min_length=1, max_length=500)
    source: Literal["portfolio_snapshot", "security_market_data", "research_lineage"]
    metric: FalsifierMetric
    operator: FalsifierOperator
    threshold: str | bool
    action: FalsifierAction

    @model_validator(mode="after")
    def validate_metric_contract(self) -> ExecutableFalsifier:
        if self.metric in {"current_review_price", "paper_mark_price"}:
            if self.operator == "eq" or isinstance(self.threshold, bool):
                raise ValueError("price falsifiers require an ordered numeric threshold")
            try:
                value = Decimal(self.threshold)
                if not value.is_finite() or value <= 0:
                    raise ValueError("price falsifier threshold must be finite and positive")
            except (InvalidOperation, TypeError, ValueError) as error:
                raise ValueError("price falsifier threshold must be numeric") from error
            expected_source = (
                "portfolio_snapshot"
                if self.metric == "paper_mark_price"
                else "security_market_data"
            )
            if self.source != expected_source:
                raise ValueError(f"{self.metric} must use {expected_source}")
        else:
            if self.operator != "eq" or not isinstance(self.threshold, bool):
                raise ValueError("lineage falsifiers require an explicit boolean equality test")
            if self.source != "research_lineage":
                raise ValueError(f"{self.metric} must use research_lineage")
        return self


def executable_falsifiers(raw: object) -> list[ExecutableFalsifier]:
    """Return only fully valid executable rules; narrative and malformed items stay separate."""

    if not isinstance(raw, list):
        return []
    rules: list[ExecutableFalsifier] = []
    seen_ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            rule = ExecutableFalsifier.model_validate(item)
        except ValueError:
            continue
        if rule.id in seen_ids:
            continue
        seen_ids.add(rule.id)
        rules.append(rule)
    return rules


def underwritten_falsifiers(
    downside_price: Decimal, *, monitoring_policy: str | None = None
) -> list[dict[str, object]]:
    """Create the two source-bounded controls required for a new automated underwrite."""

    return [
        (
            ExecutableFalsifier(
                id="research_case_rejection_break",
                statement="Break when the source-backed research case is rejected.",
                source="research_lineage",
                metric="research_case_rejected",
                operator="eq",
                threshold=True,
                action="break",
            )
            if monitoring_policy == INTRINSIC_DOWNSIDE_MONITORING
            else ExecutableFalsifier(
                id="downside_price_break",
                statement="Break if the paper mark reaches or falls below the approved downside.",
                source="portfolio_snapshot",
                metric="paper_mark_price",
                operator="lte",
                threshold=str(downside_price),
                action="break",
            )
        ).model_dump(mode="json"),
        ExecutableFalsifier(
            id="fundamental_revision_review",
            statement="Review when a newer fundamental research snapshot is recorded.",
            source="research_lineage",
            metric="fundamental_snapshot_changed",
            operator="eq",
            threshold=True,
            action="review",
        ).model_dump(mode="json"),
    ]


def event_underwritten_falsifiers(
    *,
    detector_type: object,
    downside_price: Decimal,
    deadline_at: object,
    monitoring_policy: str | None = None,
) -> list[dict[str, object]]:
    """Attach source-observable event controls to an underwritten event target."""

    family = str(getattr(detector_type, "value", detector_type)).replace("_", " ")
    return [
        *underwritten_falsifiers(downside_price, monitoring_policy=monitoring_policy)[
            : 2 if monitoring_policy == INTRINSIC_DOWNSIDE_MONITORING else 1
        ],
        ExecutableFalsifier(
            id="event_source_failure_break",
            statement=(
                f"Break if a later primary same-issuer source reports {family} termination, "
                "withdrawal, cancellation, or noncompletion."
            ),
            source="research_lineage",
            metric="event_source_status_failed",
            operator="eq",
            threshold=True,
            action="break",
        ).model_dump(mode="json"),
        ExecutableFalsifier(
            id="event_source_update_review",
            statement=(
                "Review when a later primary same-issuer source updates the event status; "
                f"source status must be checked by {deadline_at}."
            ),
            source="research_lineage",
            metric="event_source_status_updated",
            operator="eq",
            threshold=True,
            action="review",
        ).model_dump(mode="json"),
    ]


def automatic_monitoring_policy(assumptions: dict[str, Any]) -> str | None:
    """Validate a prospective policy in the published automatic target contract."""
    contract = assumptions.get("valuation_contract")
    scenario = contract.get("scenario", {}) if isinstance(contract, dict) else {}
    if not isinstance(scenario, dict):
        raise ValueError("automatic monitoring scenario must be an object")
    source = scenario.get("source_assumption_snapshot", {})
    if not isinstance(source, dict):
        raise ValueError("automatic monitoring source snapshot must be an object")
    marker = source.get("monitoring_policy")
    if marker is None:
        return None
    rules = executable_falsifiers(assumptions.get("falsifiers"))
    required = {
        ("research_case_rejected", "break"),
        ("fundamental_snapshot_changed", "review"),
    }
    if assumptions.get("underwriting_basis") == "event_source_bounded":
        required |= {
            ("event_source_status_failed", "break"),
            ("event_source_status_updated", "review"),
        }
    if (
        marker != INTRINSIC_DOWNSIDE_MONITORING
        or not isinstance(assumptions.get("falsifiers"), list)
        or len(rules) != len(assumptions["falsifiers"])
        or assumptions.get("valuation_role") != "underwritten_target"
        or assumptions.get("underwriting_basis")
        not in {"event_source_bounded", "automatic_source_bounded"}
        or not required.issubset(
            {
                (rule.metric, rule.action)
                for rule in rules
                if rule.operator == "eq" and rule.threshold is True
            }
        )
    ):
        raise ValueError("automatic monitoring policy lacks its versioned source controls")
    return str(marker)
