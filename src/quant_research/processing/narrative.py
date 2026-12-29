from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field

from quant_research.domain.financials import DebtDefinition, SBCMethod, ValuationMethod

MULTIPLE_PATTERN = re.compile(r"(?P<value>\d+(?:\.\d+)?)\s*[x×]", re.IGNORECASE)
PERCENT_PATTERN = re.compile(r"(?P<value>-?\d+(?:\.\d+)?)\s*%")
CURRENCY_PATTERN = re.compile(
    r"(?:\$|USD\s*)\s*(?P<value>\d+(?:\.\d+)?)\s*(?P<scale>bn|billion|m|million)?",
    re.IGNORECASE,
)


class NarrativeContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    structured_multiples: dict[str, Decimal] = Field(default_factory=dict)
    structured_percentages: dict[str, Decimal] = Field(default_factory=dict)
    structured_currency_values: dict[str, Decimal] = Field(default_factory=dict)
    debt_definition: DebtDefinition = DebtDefinition.GROSS_DEBT
    sbc_method: SBCMethod | None = None
    selected_cash_flow_label: str | None = None
    valuation_method: ValuationMethod | None = None
    prior_multiple: Decimal | None = None
    applied_multiple: Decimal | None = None
    constant_enterprise_value_case: bool = False
    target_price_method: str | None = None
    target_price_horizon: str | None = None
    target_price_assumptions: tuple[str, ...] = ()


class NarrativeLintIssue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    message: str


def _matches_any(value: Decimal, supported: list[Decimal], tolerance: Decimal) -> bool:
    return any(abs(value - candidate) <= tolerance for candidate in supported)


def lint_financial_narrative(
    text: str, context: NarrativeContext
) -> tuple[NarrativeLintIssue, ...]:
    """Reject valuation prose that cannot be regenerated from structured outputs."""

    issues: list[NarrativeLintIssue] = []
    lowered = text.lower()
    supported_multiples = list(context.structured_multiples.values())
    for match in MULTIPLE_PATTERN.finditer(text):
        try:
            value = Decimal(match.group("value"))
        except InvalidOperation:
            continue
        if _matches_any(value, supported_multiples, Decimal("0.01")):
            continue
        rounded_source = next(
            (
                candidate
                for candidate in supported_multiples
                if abs(candidate - value) < Decimal("1")
            ),
            None,
        )
        nearby = lowered[max(match.start() - 50, 0) : match.end() + 80]
        if rounded_source is None or "round" not in nearby or f"{rounded_source:.2f}" not in nearby:
            issues.append(
                NarrativeLintIssue(
                    code="untraceable_multiple",
                    message=(
                        f"{value}x is not a structured multiple or an explicit rounding of one"
                    ),
                )
            )

    supported_percentages = [
        value * Decimal("100") for value in context.structured_percentages.values()
    ]
    for match in PERCENT_PATTERN.finditer(text):
        value = Decimal(match.group("value"))
        if not _matches_any(value, supported_percentages, Decimal("0.05")):
            issues.append(
                NarrativeLintIssue(
                    code="untraceable_percentage",
                    message=f"{value}% is not present in the structured model output",
                )
            )

    supported_currency = list(context.structured_currency_values.values())
    scales = {
        "bn": Decimal("1000000000"),
        "billion": Decimal("1000000000"),
        "m": Decimal("1000000"),
        "million": Decimal("1000000"),
    }
    for match in CURRENCY_PATTERN.finditer(text):
        value = Decimal(match.group("value")) * scales.get(
            (match.group("scale") or "").lower(), Decimal("1")
        )
        tolerance = max(abs(value) * Decimal("0.0001"), Decimal("0.01"))
        if not _matches_any(value, supported_currency, tolerance):
            issues.append(
                NarrativeLintIssue(
                    code="untraceable_currency_value",
                    message=f"{match.group(0)} is not present in the structured model output",
                )
            )

    if context.debt_definition == DebtDefinition.NET_DEBT:
        debt_mentions = re.finditer(r"\bdebt\b", lowered)
        if any(
            lowered[max(0, item.start() - 4) : item.start()] != "net " for item in debt_mentions
        ):
            issues.append(
                NarrativeLintIssue(
                    code="gross_net_debt_label_mismatch",
                    message="a net-debt figure is described as debt",
                )
            )
    if (
        "cash available for debt repayment" in lowered
        and context.sbc_method == SBCMethod.OWNER_EARNINGS
    ):
        issues.append(
            NarrativeLintIssue(
                code="after_sbc_not_literal_cash",
                message=(
                    "SBC-deducted owner earnings must be labelled shareholder-adjusted value "
                    "creation, not debt-repayment cash"
                ),
            )
        )
    if "revenue is growing" in lowered and not re.search(
        r"quarter|full[- ]year|annual|year[- ]over[- ]year|sequential|versus|compared", lowered
    ):
        issues.append(
            NarrativeLintIssue(
                code="unspecified_growth_period",
                message="revenue growth requires a stated period and comparison",
            )
        )
    if re.search(
        r"quarter(?:ly)?[^.]{0,120}(?:therefore|implies|so)[^.]{0,80}"
        r"(?:full[- ]year|annual)",
        lowered,
    ):
        issues.append(
            NarrativeLintIssue(
                code="quarterly_to_full_year_non_sequitur",
                message="quarterly movement cannot establish full-year growth without a bridge",
            )
        )
    if "no rerating" in lowered and (
        context.prior_multiple is not None
        and context.applied_multiple is not None
        and context.prior_multiple != context.applied_multiple
    ):
        issues.append(
            NarrativeLintIssue(
                code="hidden_rerating",
                message="the narrative says no rerating although the applied multiple changed",
            )
        )
    if context.constant_enterprise_value_case and "constant multiple" in lowered:
        issues.append(
            NarrativeLintIssue(
                code="constant_ev_is_not_constant_multiple",
                message=(
                    "a constant-enterprise-value case cannot be called a constant-multiple case"
                ),
            )
        )
    if re.search(r"market (?:guarantees|guaranteed|ensures|proves) (?:a )?decline", lowered):
        issues.append(
            NarrativeLintIssue(
                code="market_guarantee_claim",
                message="reverse-valuation results must be described as model-implied",
            )
        )
    has_target_value_claim = any(
        phrase in lowered for phrase in ("target price", "price target", "fair value target")
    )
    if has_target_value_claim and (
        not context.target_price_method
        or not context.target_price_horizon
        or not context.target_price_assumptions
    ):
        issues.append(
            NarrativeLintIssue(
                code="unsupported_target_price",
                message="target prices require method, horizon, and assumptions",
            )
        )
    if has_target_value_claim:
        for match in re.finditer(
            r"(?:target price|price target|fair value target)"
            r"\D{0,20}(?P<value>\d+(?:\.\d+)?)",
            text,
            re.I,
        ):
            value = Decimal(match.group("value"))
            if not _matches_any(value, supported_currency, Decimal("0.01")):
                issues.append(
                    NarrativeLintIssue(
                        code="untraceable_target_price",
                        message=(
                            f"target price {value} is not present in the structured model output"
                        ),
                    )
                )
    if context.valuation_method == ValuationMethod.REVERSE_DCF and (
        context.selected_cash_flow_label
    ):
        normalized_label = context.selected_cash_flow_label.casefold().replace("_", " ")
        if normalized_label not in lowered.replace("-", " "):
            issues.append(
                NarrativeLintIssue(
                    code="missing_reverse_dcf_cash_definition",
                    message="reverse-DCF prose must name the structured starting cash definition",
                )
            )
    return tuple(issues)


def assert_narrative_valid(text: str, context: NarrativeContext) -> None:
    issues = lint_financial_narrative(text, context)
    if issues:
        raise ValueError(
            "narrative/model divergence: "
            + "; ".join(f"{issue.code}: {issue.message}" for issue in issues)
        )
