"""Conservative outside-ownership reserve for consolidated cash valuations.

A consolidated cash-flow valuation belongs partly to outside (noncontrolling) owners of
subsidiaries. Instead of refusing every such issuer, the reserve deducts a bounded senior
claim: the larger of the reported carrying value of those interests (A) and the outside
share of consolidated earnings applied to the consolidated flat-case equity value (B).

The basis is a pure function of normalized fundamentals and the reserve a pure function of
the basis and one consolidated equity value, so the screen, event underwriting and target
publication reproduce the same receipt from the same snapshot.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

NONCONTROLLING_RESERVE_CONTRACT = "noncontrolling-ownership-reserve.v1"
NONCONTROLLING_RESERVE_METHOD = "noncontrolling_ownership_reserve"
NONCONTROLLING_RESERVE_ADJUSTMENT = "noncontrolling_ownership_reserve_deducted"
NONCONTROLLING_RESERVE_SNAPSHOT_KEY = "noncontrolling_ownership_reserve"
NONCONTROLLING_RESERVE_EXCEEDS_CAPACITY = "blocked_outside_ownership_exceeds_capacity"
SAME_PERIOD_METHOD = "same_period_parent_net_income"
ANNUALIZED_METHOD = "ltm_parent_net_income_with_annualized_ytd_noncontrolling_income"
_NCI_INCOME_CONCEPT = "NetIncomeLossAttributableToNoncontrollingInterest"
# NetIncomeLoss is parent-attributable; ProfitLoss already includes outside owners.
_PARENT_CONCEPT = "NetIncomeLoss"
_CONSOLIDATED_CONCEPT = "ProfitLoss"
_REDEEMABLE_PREFERENCE = (
    "redeemable_noncontrolling_interest_fair_value",
    "redeemable_noncontrolling_interest_book_equity",
    "redeemable_noncontrolling_interest_common_book_equity",
)


def _amount(item: object) -> Decimal | None:
    if not isinstance(item, Mapping) or item.get("unit", "USD") != "USD":
        return None
    try:
        value = Decimal(str(item["value"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return None
    return value if value.is_finite() else None


def _date(value: object) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _days(item: Mapping[str, Any]) -> int | None:
    start, end = _date(item.get("start")), _date(item.get("end"))
    return (end - start).days + 1 if start and end and end > start else None


def _source(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: item.get(key)
        for key in ("concept", "value", "start", "end", "filed", "accession", "form")
        if item.get(key) is not None
    }


def _carrying_components(coverage: Mapping[str, Any]) -> list[dict[str, Any]]:
    observations = coverage.get("observations")
    observations = observations if isinstance(observations, Mapping) else {}
    period_end = coverage.get("period_end")
    selected: list[tuple[str, Mapping[str, Any], Decimal]] = []
    permanent = observations.get("noncontrolling_interest_book_equity")
    if (value := _amount(permanent)) is not None:
        assert isinstance(permanent, Mapping)
        selected.append(("noncontrolling_interest_book_equity", permanent, value))
    # Redeemable interests appear once: fair value over carrying amount over its common part,
    # taking a current nonzero figure before an explicit zero or a stale one.
    redeemable = [
        (key, item, value)
        for key in _REDEEMABLE_PREFERENCE
        if isinstance(item := observations.get(key), Mapping)
        and (value := _amount(item)) is not None
    ]
    if redeemable:
        selected.append(
            next(
                (entry for entry in redeemable if entry[1].get("end") == period_end and entry[2]),
                redeemable[0],
            )
        )
    return [
        {
            "observation": key,
            "value": str(max(value, Decimal(0))),
            "reported_value": str(value),
            "current_period": item.get("end") == period_end,
            "source": _source(item),
        }
        for key, item, value in selected
    ]


def _parent_income_candidates(metrics: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    ltm = metrics.get("net_income_ltm")
    ltm = ltm if isinstance(ltm, Mapping) else {}
    components = ltm.get("components")
    current = components.get("current_ytd") if isinstance(components, Mapping) else None
    return [
        item
        for item in (current, metrics.get("net_income"), ltm)
        if isinstance(item, Mapping) and item
    ]


def _concept(item: Mapping[str, Any]) -> str:
    concept = str(item.get("concept") or "")
    return concept[4:-1] if concept.startswith("LTM(") and concept.endswith(")") else concept


def _earnings_share(
    metrics: Mapping[str, Any], coverage: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    attributions = [
        item
        for item in coverage.get("income_attribution_observations") or []
        if isinstance(item, Mapping)
        and item.get("concept") == _NCI_INCOME_CONCEPT
        and _amount(item) is not None
        and _days(item) is not None
    ]
    if not attributions:
        return None, "no_current_noncontrolling_net_income_observation"
    # Several periods can end on the balance-sheet date; the longest is the current YTD.
    nci = max(attributions, key=lambda item: (_days(item) or 0, str(item.get("filed") or "")))
    nci_value = _amount(nci)
    nci_days = _days(nci)
    assert nci_value is not None and nci_days is not None
    candidates = [
        item
        for item in _parent_income_candidates(metrics)
        if _concept(item) in {_PARENT_CONCEPT, _CONSOLIDATED_CONCEPT} and _amount(item) is not None
    ]
    same_period = next(
        (
            item
            for item in candidates
            if item.get("start") == nci.get("start") and item.get("end") == nci.get("end")
        ),
        None,
    )
    if same_period is not None:
        income, outside, method = same_period, nci_value, SAME_PERIOD_METHOD
    else:
        ltm = metrics.get("net_income_ltm")
        if (
            not isinstance(ltm, Mapping)
            or ltm not in candidates
            or ltm.get("end") != nci.get("end")
            or _days(ltm) is None
        ):
            return None, "no_parent_net_income_for_the_noncontrolling_income_period"
        income, method = ltm, ANNUALIZED_METHOD
        outside = nci_value * Decimal(365) / Decimal(nci_days)
    if outside < 0:
        # Outside owners absorbing a loss still hold a claim; only the carrying value bounds it.
        return None, "negative_noncontrolling_net_income"
    reported = _amount(income)
    assert reported is not None
    concept = _concept(income)
    parent = reported if concept == _PARENT_CONCEPT else reported - outside
    consolidated = parent + outside
    if consolidated <= 0:
        return None, "nonpositive_consolidated_net_income"
    share = min(outside / consolidated, Decimal(1))
    return (
        {
            "share": str(share),
            "method": method,
            "period_start": income.get("start"),
            "period_end": income.get("end"),
            "noncontrolling_net_income": str(outside),
            "parent_net_income": str(parent),
            "consolidated_net_income": str(consolidated),
            "noncontrolling_income_source": _source(nci),
            "net_income_source": _source(income),
        },
        None,
    )


def noncontrolling_reserve_basis(metrics: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The equity-value-independent inputs, or None when no reserve can be bounded."""

    coverage = (metrics or {}).get("noncontrolling_ownership")
    if not isinstance(coverage, Mapping) or coverage.get("status") != "reported_interests":
        return None
    assert metrics is not None
    components = _carrying_components(coverage)
    carrying = sum((Decimal(item["value"]) for item in components), Decimal(0))
    carrying_current = any(
        item["current_period"] and Decimal(item["value"]) != 0 for item in components
    )
    share, share_unavailable = _earnings_share(metrics, coverage)
    # Without an earnings share the carrying value alone bounds only a current balance.
    if share is None and not (carrying_current and carrying > 0):
        return None
    return {
        "contract": NONCONTROLLING_RESERVE_CONTRACT,
        "period_end": coverage.get("period_end"),
        "carrying_value": str(carrying),
        "carrying_value_current": carrying_current,
        "carrying_components": components,
        "earnings_share": share,
        "earnings_share_unavailable_reason": share_unavailable,
    }


def noncontrolling_ownership_reserve(
    basis: Mapping[str, Any] | None, consolidated_equity_value: Decimal
) -> dict[str, Any] | None:
    """Reserve = max(carrying value, outside earnings share x consolidated equity value)."""

    if basis is None:
        return None
    carrying = Decimal(str(basis["carrying_value"]))
    share = basis.get("earnings_share")
    earnings_value: Decimal | None = None
    if isinstance(share, Mapping) and consolidated_equity_value > 0:
        earnings_value = Decimal(str(share["share"])) * consolidated_equity_value
        value = max(carrying, earnings_value)
    elif basis.get("carrying_value_current") and carrying > 0:
        value = carrying
    else:
        return None
    return {
        "contract": NONCONTROLLING_RESERVE_CONTRACT,
        "method": NONCONTROLLING_RESERVE_METHOD,
        "status": "assumed",
        "value": str(value),
        "binding_component": (
            "earnings_share_value"
            if earnings_value is not None and earnings_value > carrying
            else "carrying_value"
        ),
        "components": {
            "carrying_value": str(carrying),
            "earnings_share_value": str(earnings_value) if earnings_value is not None else None,
        },
        "consolidated_equity_value": str(consolidated_equity_value),
        "earnings_share": share.get("share") if isinstance(share, Mapping) else None,
        "share_method": share.get("method") if isinstance(share, Mapping) else None,
        "share_period": (
            {"start": share.get("period_start"), "end": share.get("period_end")}
            if isinstance(share, Mapping)
            else None
        ),
        "basis": dict(basis),
        "assumption_label": (
            "Outside ownership reserved as a senior claim at the larger of its reported "
            "carrying value and the outside share of consolidated net income applied to "
            "the consolidated flat-case equity value"
        ),
    }
