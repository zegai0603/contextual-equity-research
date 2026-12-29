from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import Security
from quant_research.services.universe import summarize_security_eligibility


def _test_security(session: Session) -> Security:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    return security


def test_summary_detects_stale_provenance_behind_current_canonical_price(session) -> None:
    security = _test_security(session)
    current = datetime(2026, 8, 21, 20, tzinfo=UTC)
    stale = datetime(2026, 8, 20, 20, tzinfo=UTC)
    security.last_price = Decimal("10")
    security.market_data_as_of = current
    security.market_cap_as_of = stale
    security.liquidity_as_of = stale
    security.eligibility_price_as_of = stale

    summary = summarize_security_eligibility([security], now=datetime(2026, 8, 22, 12, tzinfo=UTC))

    assert summary.eligible == 0
    assert summary.data_unavailable == 1
    assert summary.stale_provenance == 1
    assert summary.broad_stale_provenance


def test_summary_counts_policy_ineligible_names_without_stale_provenance(session) -> None:
    security = _test_security(session)
    security.sector = "Financials"

    summary = summarize_security_eligibility([security], now=datetime.now(UTC))

    assert summary.eligible == 0
    assert summary.policy_ineligible == 1
    assert summary.stale_provenance == 0
    assert not summary.broad_stale_provenance


def test_individual_unavailability_stays_explicit_without_a_broad_alarm(session) -> None:
    unavailable = Security(
        ticker="NO_DATA",
        name="No Data",
        exchange="NASDAQ",
        security_type="common_stock",
        sector=None,
        active_from=date(2020, 1, 1),
    )

    summary = summarize_security_eligibility(
        [_test_security(session), unavailable], now=datetime.now(UTC)
    )

    assert summary.eligible == 1
    assert summary.data_unavailable == 1
    assert summary.status == "ok_with_explicit_unavailability"
    assert not summary.broad_stale_provenance
