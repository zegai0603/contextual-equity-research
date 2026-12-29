from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session

from quant_research.services import paper_execution_lifecycle as lifecycle
from quant_research.services import price_basis
from quant_research.services.market_calendar import NEW_YORK
from quant_research.services.paper_execution import PaperExecutionError
from quant_research.services.paper_execution_lifecycle import coverage_current_for_new_york_day
from tests.test_paper_cancel_recovery import _open_target


def _coverage(end: str, **fields: Any) -> dict[str, Any]:
    return {
        "complete": True,
        "source": "alpaca_corporate_actions",
        "source_reference": "alpaca_corporate_actions/ab/ledger",
        "start": "2026-07-01",
        "end": end,
        **fields,
    }


@pytest.mark.parametrize(
    "coverage,cutoff,current",
    [
        # 00:00:42 UTC Oct 24 is still the evening of Oct 23 in New York.
        (_coverage("2026-10-23"), datetime(2026, 10, 24, 0, 0, 42, tzinfo=UTC), True),
        (_coverage("2026-10-23"), datetime(2026, 10, 24, 13, 30, tzinfo=UTC), False),
        (_coverage("2026-10-22"), datetime(2026, 10, 24, 0, 0, 42, tzinfo=UTC), False),
        (_coverage("2026-10-23", complete=False), datetime(2026, 10, 24, 0, 1, tzinfo=UTC), False),
        (_coverage("2026-10-23", source="other"), datetime(2026, 10, 24, 0, 1, tzinfo=UTC), False),
        (_coverage("2026-10-23", source_reference=""), datetime(2026, 10, 24, tzinfo=UTC), False),
        (None, datetime(2026, 10, 24, 0, 1, tzinfo=UTC), False),
    ],
)
def test_coverage_is_judged_on_the_new_york_date(
    coverage: dict[str, Any] | None, cutoff: datetime, current: bool
) -> None:
    assert coverage_current_for_new_york_day(coverage, cutoff) is current


def _rollover(monkeypatch: pytest.MonkeyPatch, coverage_end: str) -> None:
    original = price_basis.current_frozen_price_basis

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        basis = original(*args, **kwargs)
        return replace(basis, factor=None, reason="share_basis:incomplete_share_action_coverage")

    monkeypatch.setattr(lifecycle, "current_frozen_price_basis", unavailable)
    monkeypatch.setattr(
        lifecycle, "latest_share_actions_coverage", lambda *_: _coverage(coverage_end)
    )


async def test_resting_target_survives_the_utc_coverage_rollover(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client, _, entry, target = await _open_target(session)
    _rollover(monkeypatch, datetime.now(UTC).astimezone(NEW_YORK).date().isoformat())

    result = await service.ensure_policy_target_exit(entry["id"])

    assert result["id"] == target.id
    assert client.cancel_count == 0
    assert target.status not in {"canceled", "pending_cancel"}


async def test_resting_target_is_cancelled_when_coverage_misses_the_new_york_day(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client, _, entry, _ = await _open_target(session)
    stale = datetime.now(UTC).astimezone(NEW_YORK).date() - timedelta(days=1)
    _rollover(monkeypatch, stale.isoformat())

    with pytest.raises(PaperExecutionError, match="incomplete_share_action_coverage"):
        await service.ensure_policy_target_exit(entry["id"])

    assert client.cancel_count == 1
