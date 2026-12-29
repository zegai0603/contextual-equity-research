"""Reconcile reported shares to raw prices using a sourced corporate-action ledger."""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

SHARE_ACTIONS_CONTRACT = "share-actions.v1"
SHARE_BASIS_CONTRACT = "split-adjusted-share-basis.v1"
SHARE_PRECISION_CONTRACT = "reported-thousands-conservative-share-bound.v1"
SHARE_PRECISION_ASSUMPTION = (
    "Assume the reported thousands estimate is within 1,000 ordinary shares; "
    "use the upper endpoint only for positive parent-equity per-share values and "
    "the lower endpoint for minimum market-cap eligibility. No source rounding "
    "convention or statistical confidence interval is asserted."
)


def share_precision_lower(share_fact: dict[str, Any]) -> Decimal | None:
    """Validate the one supported assumed denominator before either endpoint is used."""
    receipt = share_fact.get("share_precision")
    marked = SHARE_PRECISION_CONTRACT in share_fact.get("validation_flags", [])
    if (
        receipt is None
        and not marked
        and share_fact.get("concept") != "ConservativeReportedShareCountUpper"
    ):
        return None
    if (
        not isinstance(receipt, dict)
        or receipt.get("contract") != SHARE_PRECISION_CONTRACT
        or receipt.get("reported_unit") != "thousands"
        or receipt.get("rounding_convention") != "not_disclosed"
        or receipt.get("assumption") != SHARE_PRECISION_ASSUMPTION
        or receipt.get("method") != "positive_parent_equity_only"
        or share_fact.get("status") != "assumed"
        or share_fact.get("assumption_label") != SHARE_PRECISION_ASSUMPTION
        or not marked
    ):
        raise ValueError("share_precision_receipt_missing_or_changed")
    reported = Decimal(str(receipt["reported_value"]))
    estimate = Decimal(str(receipt["estimate"]))
    lower = Decimal(str(receipt["lower"]))
    upper = Decimal(str(receipt["upper"]))
    if (
        not all(v.is_finite() for v in (reported, estimate, lower, upper))
        or reported != reported.to_integral_value()
        or estimate != reported * 1000
        or not 0 < lower == estimate - 1000
        or upper != estimate + 1000
        or Decimal(str(receipt["assumed_delta"])) != 1000
        or Decimal(str(share_fact["value"])) != upper
    ):
        raise ValueError("share_precision_endpoints_differ")
    return lower


def share_action_symbols(
    action_type: str, initiating_symbol: str, target_symbol: str | None
) -> set[str]:
    """Keep predecessor/successor roles without assigning cash-merger shares to the acquirer."""

    symbols = {initiating_symbol}
    if target_symbol and action_type.casefold() != "cash_mergers":
        symbols.add(target_symbol)
    return symbols


def _datetime(value: object) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def reconcile_share_basis(
    share_fact: dict[str, Any],
    coverage: dict[str, Any] | None,
    *,
    price_as_of: datetime,
    as_of: datetime,
) -> dict[str, Any]:
    """Preserve the filing basis; never infer a split from price or snapshot recency."""

    output: dict[str, Any] = {
        "contract": SHARE_BASIS_CONTRACT,
        "status": "unavailable",
        "shares": None,
        "reported_shares": share_fact.get("value"),
        "share_period_end": share_fact.get("end"),
        "source_accession": share_fact.get("accession"),
        "source_published_at": share_fact.get("source_published_at") or share_fact.get("filed"),
        "price_as_of": price_as_of.isoformat(),
        "applied_actions": [],
        "coverage_source_reference": coverage.get("source_reference") if coverage else None,
    }
    try:
        shares = Decimal(str(share_fact["value"]))
        lower = share_precision_lower(share_fact)
        period_end = date.fromisoformat(str(share_fact["end"]))
        published = _datetime(output["source_published_at"])
        decision = _datetime(as_of)
        price = _datetime(price_as_of)
        if not shares.is_finite() or shares <= 0 or not share_fact.get("accession"):
            raise ValueError("invalid_reported_share_basis")
        if published > decision or period_end > price.date() or price > decision:
            raise ValueError("future_share_or_price_input")
        if not coverage or coverage.get("contract") != SHARE_ACTIONS_CONTRACT:
            raise ValueError("missing_share_action_coverage")
        if (
            coverage.get("complete") is not True
            or coverage.get("source") != "alpaca_corporate_actions"
            or not coverage.get("source_reference")
            or date.fromisoformat(str(coverage["start"])) > period_end
            or date.fromisoformat(str(coverage["end"])) < price.date()
        ):
            raise ValueError("incomplete_share_action_coverage")
        observed = _datetime(coverage["observed_at"])
        availability_basis = coverage.get("availability_basis")
        if availability_basis not in {"observed", "historical_public_source"}:
            raise ValueError("unknown_share_action_availability_basis")
        if availability_basis == "observed" and observed > decision:
            raise ValueError("future_share_action_coverage")
        if observed.date() < price.date():
            raise ValueError("stale_share_action_coverage")
        actions = coverage.get("actions")
        if not isinstance(actions, list) or not all(isinstance(item, dict) for item in actions):
            raise ValueError("missing_share_action_ledger")
        seen: set[str] = set()
        factor = Decimal(1)
        for action in sorted(actions, key=lambda item: str(item.get("effective_date", ""))):
            effective = date.fromisoformat(str(action["effective_date"]))
            if effective < period_end or effective > price.date():
                continue
            kind = str(action["type"]).casefold()
            if kind == "name_changes":
                continue
            if "dividend" in kind and "stock" not in kind:
                continue
            if "split" not in kind:
                raise ValueError("unsupported_share_action")
            action_id = str(action.get("id") or "")
            if not action_id or action_id in seen or not action.get("source_reference"):
                raise ValueError("unproven_or_duplicate_share_action")
            seen.add(action_id)
            process_date = date.fromisoformat(str(action["process_date"]))
            if process_date > decision.date():
                raise ValueError("share_action_not_processed_at_decision")
            if availability_basis == "observed" and _datetime(action["retrieved_at"]) > decision:
                raise ValueError("share_action_not_observed_at_decision")
            if effective <= published.date():
                # SEC can retrospectively restate this count. Neither the end date nor
                # the filing date proves whether a same-window split is already included.
                raise ValueError("ambiguous_filing_split_basis")
            if action.get("new_rate") is not None and action.get("old_rate") is not None:
                new_rate = Decimal(str(action["new_rate"]))
                old_rate = Decimal(str(action["old_rate"]))
            elif (
                action.get("rate") is not None
                and action.get("new_rate") is None
                and action.get("old_rate") is None
            ):
                new_rate = Decimal(str(action["rate"]))
                old_rate = Decimal(1)
            else:
                raise ValueError("missing_explicit_split_ratio")
            if not new_rate.is_finite() or not old_rate.is_finite() or min(new_rate, old_rate) <= 0:
                raise ValueError("invalid_split_factor")
            applied_factor = new_rate / old_rate
            factor *= applied_factor
            output["applied_actions"].append(
                {
                    "id": action_id,
                    "effective_date": effective.isoformat(),
                    "process_date": process_date.isoformat(),
                    "factor": str(applied_factor),
                    "source_reference": action["source_reference"],
                }
            )
        output.update(status="ok", shares=str(shares * factor), factor=str(factor), reason=None)
        if lower is not None:
            output["eligibility_lower_shares"] = str(lower * factor)
            output["share_precision"] = share_fact["share_precision"]
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        output["reason"] = str(error)
    return output
