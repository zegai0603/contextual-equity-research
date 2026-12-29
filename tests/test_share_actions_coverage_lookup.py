from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from quant_research.db.models import FundamentalSnapshot, Security
from quant_research.services import price_basis
from quant_research.services.price_basis import latest_share_actions_coverage

START = datetime(2026, 1, 5, 21, tzinfo=UTC)


def _snapshot(session, security, day, coverage):
    metrics = {"revenue": 1} if coverage is None else {"share_actions_coverage": coverage}
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=START + timedelta(days=day),
            fiscal_period=f"day-{day}",
            metrics=metrics,
            calculation_version="test",
        )
    )


def test_newest_coverage_known_at_cutoff_wins(session):
    security = session.scalar(select(Security))
    _snapshot(session, security, 0, {"day": 0})
    _snapshot(session, security, 1, None)
    _snapshot(session, security, 2, {"day": 2})
    _snapshot(session, security, 3, {"day": 3})
    session.commit()

    assert latest_share_actions_coverage(session, security.id, START + timedelta(days=5)) == {
        "day": 3
    }
    assert latest_share_actions_coverage(session, security.id, START + timedelta(days=2)) == {
        "day": 2
    }
    assert latest_share_actions_coverage(session, security.id, START + timedelta(days=1)) == {
        "day": 0
    }
    assert latest_share_actions_coverage(session, security.id, START - timedelta(days=1)) is None


def test_coverage_older_than_the_recent_window_is_still_found(session, monkeypatch):
    monkeypatch.setattr(price_basis, "_COVERAGE_LOOKBACK", 2)
    security = session.scalar(select(Security))
    _snapshot(session, security, 0, {"day": 0})
    for day in range(1, 5):
        _snapshot(session, security, day, None)
    session.commit()

    assert latest_share_actions_coverage(session, security.id, START + timedelta(days=9)) == {
        "day": 0
    }
