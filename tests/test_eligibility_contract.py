import importlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import FundamentalSnapshot, Security
from quant_research.domain.source_schemas import MarketBar
from quant_research.services.fundamentals import (
    build_capital_structure,
    listed_share_count,
    refresh_universe_liquidity_from_market_bars,
)
from quant_research.services.universe import (
    EligibilityStatus,
    sector_from_sic,
)
from quant_research.services.universe import (
    assess_security_eligibility as _assess_security_eligibility,
)
from tests.share_basis_support import share_basis_metrics

AS_OF = datetime(2026, 8, 14, 20, tzinfo=UTC)
ASSESSMENT_NOW = datetime(2026, 8, 17, 13, tzinfo=UTC)


def assess_security_eligibility(security: Security, *, now: datetime = ASSESSMENT_NOW):
    """Keep fixture eligibility deterministic as wall-clock time advances."""

    return _assess_security_eligibility(security, now=now)


def _security(
    ticker: str,
    *,
    security_type: str = "common_stock",
    adr_ratio: Decimal | None = None,
    sector: str = "Industrials",
    market_cap: Decimal = Decimal("900000000"),
    adtv: Decimal = Decimal("10000000"),
    feed: str = "sip",
) -> Security:
    return Security(
        ticker=ticker,
        name=ticker,
        exchange="NASDAQ",
        sector=sector,
        security_type=security_type,
        adr_ratio=adr_ratio,
        adr_ratio_as_of=AS_OF if adr_ratio is not None else None,
        adr_ratio_source="issuer_deposit_agreement" if adr_ratio is not None else None,
        active_from=date(2020, 1, 1),
        market_cap=market_cap,
        market_cap_as_of=AS_OF,
        market_cap_source="sec_companyfacts_current_shares_x_consolidated_close",
        avg_daily_dollar_volume=adtv,
        liquidity_as_of=AS_OF,
        liquidity_feed=feed,
        liquidity_observation_count=20,
        eligibility_price=Decimal("8.50"),
        eligibility_price_as_of=AS_OF,
        last_price=Decimal("8.50"),
        market_data_as_of=AS_OF,
    )


@pytest.mark.parametrize(
    "ticker",
    ["VIST", "ENVX", "EXK", "PPTA"],
)
def test_four_verified_false_negatives_are_eligible_with_consolidated_inputs(
    ticker: str,
) -> None:
    assessment = assess_security_eligibility(_security(ticker))
    assert assessment.status == EligibilityStatus.ELIGIBLE
    assert assessment.policy_failures == ()
    assert assessment.data_failures == ()


def test_three_audited_names_retain_truthful_distinct_gates() -> None:
    gilt = _security("GILT")
    gilt.market_cap = None
    gilt.market_cap_as_of = None
    gilt.market_cap_source = None
    ht = _security("HTHT", security_type="adr")
    rdy = _security("RDY", security_type="adr", sector="Biotechnology")

    gilt_assessment = assess_security_eligibility(gilt)
    ht_assessment = assess_security_eligibility(ht)
    rdy_assessment = assess_security_eligibility(rdy)

    assert gilt_assessment.status == EligibilityStatus.DATA_UNAVAILABLE
    assert "missing_market_cap" in gilt_assessment.data_failures
    assert ht_assessment.status == EligibilityStatus.DATA_UNAVAILABLE
    assert "missing_adr_ratio" in ht_assessment.data_failures
    assert rdy_assessment.status == EligibilityStatus.POLICY_INELIGIBLE
    assert rdy_assessment.policy_failures == ("excluded_sector",)
    assert "missing_adr_ratio" in rdy_assessment.data_failures


def test_adr_is_eligible_only_with_complete_ratio_provenance() -> None:
    assessment = assess_security_eligibility(
        _security("ADR_OK", security_type="adr", adr_ratio=Decimal("10"))
    )
    assert assessment.status == EligibilityStatus.ELIGIBLE


def test_iex_liquidity_is_data_unavailable_not_policy_ineligible() -> None:
    assessment = assess_security_eligibility(_security("VIST", feed="iex"))
    assert assessment.status == EligibilityStatus.DATA_UNAVAILABLE
    assert assessment.policy_failures == ()
    assert assessment.data_failures == ("non_consolidated_or_missing_liquidity_feed",)


def test_iex_derived_market_cap_is_not_treated_as_consolidated() -> None:
    security = _security("VIST")
    security.market_cap_source = "sec_companyfacts_current_shares_x_iex_close"
    assessment = assess_security_eligibility(security)
    assert assessment.status == EligibilityStatus.DATA_UNAVAILABLE
    assert assessment.data_failures == ("non_consolidated_market_cap_price",)


def test_eligibility_requires_latest_completed_session_provenance() -> None:
    security = _security("VIST")
    fresh = assess_security_eligibility(security, now=datetime(2026, 8, 17, 13, tzinfo=UTC))
    assert fresh.status == EligibilityStatus.ELIGIBLE

    stale = assess_security_eligibility(security, now=datetime(2026, 8, 18, 21, tzinfo=UTC))
    assert stale.status == EligibilityStatus.DATA_UNAVAILABLE
    assert stale.data_failures == (
        "stale_market_cap_price_provenance",
        "stale_liquidity_provenance",
        "stale_eligibility_price_provenance",
    )


def test_stale_market_observation_does_not_masquerade_as_policy_ineligible() -> None:
    security = _security("SAFX", adtv=Decimal("1700000"))
    assessment = assess_security_eligibility(security, now=datetime(2026, 8, 18, 21, tzinfo=UTC))
    assert assessment.status == EligibilityStatus.DATA_UNAVAILABLE
    assert "average_daily_dollar_volume_below_5m" not in assessment.policy_failures
    assert "stale_liquidity_provenance" in assessment.data_failures


def test_partial_generation_preserves_audited_observations_but_cannot_refresh(
    session: Session,
) -> None:
    security = _security("VIST")
    prior = (
        security.avg_daily_dollar_volume,
        security.liquidity_as_of,
        security.liquidity_observation_count,
        security.eligibility_price,
        security.eligibility_price_as_of,
    )
    bars = [
        MarketBar(
            ticker="VIST",
            timestamp=AS_OF - timedelta(days=offset),
            open=Decimal("9"),
            high=Decimal("10"),
            low=Decimal("8"),
            close=Decimal("9.33"),
            volume=1_000_000,
            feed="databento_equs_summary_1d",
            delay_seconds=0,
        )
        for offset in range(19)
    ]
    assert (
        refresh_universe_liquidity_from_market_bars(
            session,
            {"VIST": security},
            bars,
            feed="databento_equs_summary_1d",
        )
        == 0
    )
    assert (
        security.avg_daily_dollar_volume,
        security.liquidity_as_of,
        security.liquidity_observation_count,
        security.eligibility_price,
        security.eligibility_price_as_of,
    ) == prior


def test_true_illiquid_and_excluded_sector_remain_policy_ineligible() -> None:
    illiquid = assess_security_eligibility(_security("SAFX", adtv=Decimal("1700000")))
    financial = assess_security_eligibility(_security("CNC", sector="Financials"))
    assert illiquid.status == EligibilityStatus.POLICY_INELIGIBLE
    assert illiquid.policy_failures == ("average_daily_dollar_volume_below_5m",)
    assert financial.status == EligibilityStatus.POLICY_INELIGIBLE
    assert financial.policy_failures == ("excluded_sector",)


def test_missing_market_cap_is_explicitly_data_unavailable() -> None:
    security = _security("LI")
    security.market_cap = None
    security.market_cap_as_of = None
    security.market_cap_source = None
    assessment = assess_security_eligibility(security)
    assert assessment.status == EligibilityStatus.DATA_UNAVAILABLE
    assert "missing_market_cap" in assessment.data_failures
    assert "missing_market_cap_provenance" in assessment.data_failures


def test_adr_share_conversion_requires_explicit_positive_ratio() -> None:
    assert listed_share_count(_security("HTHT", security_type="adr"), Decimal("1000")) is None
    assert listed_share_count(
        _security("HTHT", security_type="adr", adr_ratio=Decimal("10")), Decimal("1000")
    ) == Decimal("100")


def test_adr_ratio_without_source_provenance_is_data_unavailable() -> None:
    security = _security("HTHT", security_type="adr", adr_ratio=Decimal("10"))
    security.adr_ratio_as_of = None
    security.adr_ratio_source = None
    assessment = assess_security_eligibility(security)
    assert assessment.status == EligibilityStatus.DATA_UNAVAILABLE
    assert assessment.data_failures == ("missing_adr_ratio_provenance",)
    assert listed_share_count(security, Decimal("1000")) is None


def test_liquidity_refresh_uses_only_requested_feed_and_records_provenance(
    session: Session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    security.liquidity_as_of = None
    security.liquidity_feed = None
    security.liquidity_observation_count = None
    security.eligibility_price = None
    security.eligibility_price_as_of = None
    from tests.test_market_data import _session_offset

    bars = [
        MarketBar(
            ticker="TEST",
            timestamp=_session_offset(AS_OF, offset),
            open=Decimal("10"),
            high=Decimal("10"),
            low=Decimal("10"),
            close=Decimal("10"),
            volume=volume,
            feed=feed,
            delay_seconds=0 if feed == "iex" else 900,
        )
        for offset in range(20)
        for feed, volume in (("iex", 1_000), ("sip", 1_000_000))
    ]
    refreshed = refresh_universe_liquidity_from_market_bars(
        session, {"TEST": security}, bars, feed="sip"
    )
    assert refreshed == 1
    assert security.avg_daily_dollar_volume == Decimal("10000000")
    assert security.liquidity_feed == "sip"
    assert security.liquidity_observation_count == 20
    assert security.liquidity_as_of.replace(tzinfo=UTC) == AS_OF


def test_capital_structure_adjusts_explicit_adr_ratio_and_records_provenance(
    session: Session,
) -> None:
    security = _security("HTHT", security_type="adr", adr_ratio=Decimal("10"))
    session.add(security)
    session.flush()
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=AS_OF,
        fiscal_period="latest_available",
        metrics={
            **share_basis_metrics(AS_OF, shares="1000000000"),
            "share_count_quality": {"status": "ok"},
            "cash": {"value": "1", "unit": "USD"},
            "debt_total": {"value": "2", "unit": "USD"},
        },
        source_document_ids=["companyfacts_sha256:fixture"],
        calculation_version="fixture.v1",
    )
    session.add(fundamentals)
    session.flush()
    capital = build_capital_structure(session, security, fundamentals, AS_OF)
    assert capital is not None
    assert capital.current_shares == Decimal("100000000")
    assert security.market_cap == Decimal("850000000")
    assert security.market_cap_as_of == AS_OF
    assert security.market_cap_source is not None
    assert "adr_adjusted" in security.market_cap_source


def test_missing_sec_share_count_does_not_invent_market_cap(session: Session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    security.market_cap = None
    security.market_cap_as_of = None
    security.market_cap_source = None
    fundamentals = FundamentalSnapshot(
        security_id=security.id,
        as_of=AS_OF,
        fiscal_period="latest_available",
        metrics={"share_count_quality": {"status": "missing"}},
        source_document_ids=["companyfacts_sha256:missing-shares"],
        calculation_version="fixture.v1",
    )
    session.add(fundamentals)
    session.flush()
    assert build_capital_structure(session, security, fundamentals, AS_OF) is None
    assessment = assess_security_eligibility(security)
    assert assessment.status == EligibilityStatus.DATA_UNAVAILABLE
    assert "missing_market_cap" in assessment.data_failures


def test_eligibility_provenance_migration_is_idempotent_and_does_not_backfill() -> None:
    migration = importlib.import_module(
        "migrations.versions.20260817_0016_security_eligibility_provenance"
    )
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                """
                CREATE TABLE securities (
                    id VARCHAR(36) PRIMARY KEY,
                    market_cap NUMERIC(24, 2),
                    avg_daily_dollar_volume NUMERIC(24, 2)
                )
                """
            )
        )
        connection.execute(
            sa.text("INSERT INTO securities VALUES ('fixture', 900000000, 10000000)")
        )
        original_op = migration.op
        migration.op = Operations(MigrationContext.configure(connection))
        try:
            migration.upgrade()
            migration.upgrade()
        finally:
            migration.op = original_op
        row = connection.execute(
            sa.text(
                "SELECT adr_ratio_as_of, adr_ratio_source, market_cap_as_of, "
                "market_cap_source, liquidity_as_of, "
                "liquidity_feed, liquidity_observation_count, eligibility_price, "
                "eligibility_price_as_of FROM securities"
            )
        ).one()
        assert row == (None, None, None, None, None, None, None, None, None)


@pytest.mark.parametrize("sic", [1300, 1311, 1381, 1382, 1389, 1399, 2911])
def test_oil_and_gas_sic_keeps_energy_sector_for_risk_and_benchmarks(sic: int) -> None:
    assert sector_from_sic(sic) == "Energy"


@pytest.mark.parametrize("sic", [1000, 1299, 1400, 1499])
def test_neighboring_materials_sic_is_unchanged(sic: int) -> None:
    assert sector_from_sic(sic) == "Materials"


def test_explicit_financial_exclusion_still_precedes_sic_sector() -> None:
    assert sector_from_sic(1311, "Insurance") == "Financials"
