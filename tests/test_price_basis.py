from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from quant_research.services.price_basis import (
    cash_action_currency,
    frozen_price_basis,
    valuation_price_from_current_unit,
)


@dataclass(frozen=True)
class _Intent:
    id: object
    price_timestamp: datetime


def _coverage(*actions: dict[str, object]) -> dict[str, object]:
    return {
        "contract": "share-actions.v1",
        "complete": True,
        "start": "2026-01-01",
        "end": "2026-01-10",
        "source": "alpaca_corporate_actions",
        "source_reference": "fixture:coverage",
        "observed_at": "2026-01-10T20:00:00+00:00",
        "availability_basis": "observed",
        "actions": list(actions),
    }


def _split(action_id: str, effective: str, *, new: str = "2", old: str = "1") -> dict[str, object]:
    return {
        "id": action_id,
        "type": "forward_splits",
        "effective_date": effective,
        "process_date": effective,
        "new_rate": new,
        "old_rate": old,
        "source_reference": f"fixture:{action_id}",
        "retrieved_at": f"{effective}T20:00:00+00:00",
    }


def _cash(
    action_id: str, effective: str, cash: str = "1", *, process_date: str | None = None
) -> dict[str, object]:
    return {
        "id": action_id,
        "type": "cash_dividends",
        "effective_date": effective,
        "process_date": process_date or effective,
        "cash": cash,
        "currency": "USD",
        "source_reference": f"fixture:{action_id}",
        "retrieved_at": f"{effective}T20:00:00+00:00",
    }


def _basis(coverage: dict[str, object] | None):
    frozen = datetime(2026, 1, 2, 20, tzinfo=UTC)
    current = datetime(2026, 1, 10, 20, tzinfo=UTC)
    return frozen_price_basis(
        _Intent(uuid4(), frozen),  # type: ignore[arg-type]
        coverage,
        price_as_of=current,
        source_cutoff=current,
    )


def test_missing_share_action_coverage_is_not_reported_as_an_ambiguous_action() -> None:
    basis = _basis(None)

    assert not basis.available
    assert basis.reason == "share_basis:missing_share_action_coverage"
    assert basis.price(Decimal("20")) is None


def test_valuation_cash_before_later_split_scales_into_current_share_units() -> None:
    basis = _basis(
        _coverage(_cash("cash-before", "2026-01-03"), _split("split-after", "2026-01-06"))
    )

    assert basis.available and basis.factor == Decimal("2")
    assert basis.price(Decimal("20")) == Decimal("10")
    assert basis.quantity(Decimal("1")) == Decimal("2")
    assert basis.valuation_available
    assert basis.cash_offset == Decimal("0.5")
    assert basis.valuation_price(Decimal("20")) == Decimal("9.5")
    assert basis.metadata()["valuation_actions"] == [
        {
            "id": "cash-before",
            "type": "cash_dividends",
            "effective_date": "2026-01-03",
            "process_date": "2026-01-03",
            "retrieved_at": "2026-01-03T20:00:00+00:00",
            "currency": "USD",
            "cash": "1",
            "cash_offset_current_units": "0.5",
            "source_reference": "fixture:cash-before",
        }
    ]


def test_valuation_same_day_split_precedes_cash_and_duplicate_cash_fails_closed() -> None:
    valid = _basis(
        _coverage(_cash("cash-same-day", "2026-01-06"), _split("split-same-day", "2026-01-06"))
    )

    assert valid.valuation_available
    assert valid.cash_offset == Decimal("1")
    assert valid.valuation_price(Decimal("20")) == Decimal("9")

    duplicate = _basis(
        _coverage(_cash("cash-retry", "2026-01-03"), _cash("cash-retry", "2026-01-03"))
    )
    assert duplicate.available
    assert duplicate.price(Decimal("20")) == Decimal("20")
    assert duplicate.quantity(Decimal("1")) == Decimal("1")
    assert not duplicate.valuation_available
    assert duplicate.valuation_reason == "cash_action:unproven_or_invalid"
    assert duplicate.valuation_price(Decimal("20")) is None


def test_valuation_rejects_cash_without_retrieval_clock_or_currency() -> None:
    action = _cash("cash-missing-provenance", "2026-01-03")
    action.pop("retrieved_at")
    action.pop("currency")

    basis = _basis(_coverage(action))

    assert basis.available
    assert not basis.valuation_available
    assert basis.valuation_reason == "cash_action:unproven_or_invalid"
    assert basis.price(Decimal("20")) == Decimal("20")
    assert basis.quantity(Decimal("1")) == Decimal("1")


def test_cash_action_currency_accepts_one_matching_source_field_only() -> None:
    assert cash_action_currency({"currency": "usd"}) == "USD"
    assert cash_action_currency({"provider_currency": "USD"}) == "USD"
    assert cash_action_currency({"currency": "USD", "provider_currency": "USD"}) == "USD"
    assert cash_action_currency({"currency": "USD", "provider_currency": "CAD"}) is None
    assert cash_action_currency({"currency": "CAD"}) is None
    assert cash_action_currency({}) is None


def test_current_unit_valuation_requires_a_positive_finite_result() -> None:
    assert valuation_price_from_current_unit(Decimal("10"), Decimal("1")) == Decimal("9")
    assert valuation_price_from_current_unit(Decimal("1"), Decimal("1")) is None
    assert valuation_price_from_current_unit(Decimal("10"), Decimal("-1")) is None


def test_valuation_accepts_known_ex_date_cash_before_future_payment_processing() -> None:
    basis = _basis(
        _coverage(
            _cash(
                "known-ex-date-cash",
                "2026-01-03",
                process_date="2026-01-11",
            )
        )
    )

    assert basis.valuation_available
    assert basis.cash_offset == Decimal("1")
    assert basis.valuation_price(Decimal("20")) == Decimal("19")
