from __future__ import annotations

import os

# Never let a test reach the operator's live database through .env. Disposable PostgreSQL
# tests pass their own explicit URLs and are unaffected.
os.environ["DATABASE_URL"] = "sqlite+pysqlite:///:memory:"
# Tests run offline; the recovery sensor's network preflight is covered by its own tests.
os.environ["NETWORK_PREFLIGHT_HOST"] = ""

from collections.abc import Generator
from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from quant_research.db.models import EarningsCalendarSnapshot, PriceBar, Security
from quant_research.db.session import Base
from quant_research.services.market_calendar import (
    AFTER_CLOSE_REFRESH_TIME,
    NEW_YORK,
    latest_completed_us_equity_session,
)
from quant_research.services.universe import capture_security_eligibility


@pytest.fixture
def session() -> Generator[Session, None, None]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    with factory() as database_session:
        completed_session = datetime.combine(
            latest_completed_us_equity_session(), time(4), tzinfo=UTC
        )
        security = Security(
            ticker="TEST",
            name="Test Systems",
            cik="0000123456",
            exchange="NASDAQ",
            sector="Technology",
            active_from=date(2020, 1, 1),
            market_cap=Decimal("1200000000"),
            market_cap_as_of=completed_session,
            market_cap_source="fixture_sec_shares_x_consolidated_close",
            avg_daily_dollar_volume=Decimal("10000000"),
            liquidity_as_of=completed_session,
            liquidity_feed="sip",
            liquidity_observation_count=20,
            eligibility_price=Decimal("8.50"),
            eligibility_price_as_of=completed_session,
            last_price=Decimal("8.50"),
            market_data_as_of=completed_session,
        )
        database_session.add(security)
        database_session.flush()
        capture_security_eligibility(
            database_session,
            security,
            captured_at=completed_session,
        )
        # A current, quiet earnings calendar: the pre-report entry block stays on at its
        # production default without blocking tests that do not concern it.
        database_session.add(EarningsCalendarSnapshot(provider_row_count=0, next_report_dates={}))
        database_session.commit()
        yield database_session
    engine.dispose()


@pytest.fixture
def persisted_completed_price_bar(session: Session) -> None:
    """Supply a completed source observation only to tests that need a passing screen."""

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    observed_at = datetime.combine(
        latest_completed_us_equity_session(), AFTER_CLOSE_REFRESH_TIME, tzinfo=NEW_YORK
    ).astimezone(UTC)
    session.add(
        PriceBar(
            security_id=security.id,
            timestamp=observed_at,
            open=Decimal("8.50"),
            high=Decimal("8.50"),
            low=Decimal("8.50"),
            close=Decimal("8.50"),
            volume=1_000_000,
            feed="sip",
            delay_seconds=0,
            created_at=observed_at,
        )
    )
    session.commit()


# Test files, mostly real-filing parsing, that dominate suite time. `make test` skips them;
# `make test-all` and the nightly GitHub job run everything. Each file took at least 75 s of test
# time in a full parallel run on 2026-10-18; together they were more than 80% of the suite.
SLOW_TEST_FILES: frozenset[str] = frozenset(
    {
        "test_balance_sheet_debt.py",
        "test_capital_balance_sheet_reconciliation.py",
        "test_cash_capex_preparation_category.py",
        "test_claims_evidence_revisions.py",
        "test_combined_capex_forecast.py",
        "test_common_class_shares.py",
        "test_continuing_parent_earnings.py",
        "test_current_capital_reconciliation.py",
        "test_current_capital_transaction_scope.py",
        "test_current_economic_components.py",
        "test_current_investing_capex.py",
        "test_cross_session_renewal_invariance.py",
        "test_failed_sale_financing.py",
        "test_fundamental_host_outage.py",
        "test_fundamental_manifest_recovery.py",
        "test_gross_treasury_income.py",
        "test_hri_rental_capex.py",
        "test_htld_pdf_decoding.py",
        "test_ifrs_parent_readback.py",
        "test_inclusive_equity_sbc.py",
        "test_ma_parent_earnings.py",
        "test_paper_preparation_coverage.py",
        "test_parent_earnings_pipeline.py",
        "test_parent_earnings_raw_binding.py",
        "test_parent_earnings_source.py",
        "test_partial_research_entry_gate.py",
        "test_prg_gross_principal.py",
        "test_prgs_investing_capex.py",
        "test_primary_depositary_listing.py",
        "test_receivables_earnings_incidence.py",
        "test_referenced_earnings_exhibit.py",
        "test_reverse_negative_reuse.py",
        "test_reviewed_pdf_replay.py",
        "test_rush_parent_earnings.py",
        "test_sec_native_parent.py",
        "test_sec_native_parent_readback.py",
        "test_segmented_primary_cash.py",
        "test_supplementary_financial_sources.py",
        "test_targeted_fundamental_retry.py",
        "test_through_date_repurchase.py",
        "test_treasury_primary_real_statements.py",
        "test_type3_compatibility.py",
        "test_type3_source_authority.py",
    }
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # `make ci` names the slow files a branch changed; they run with the fast tier.
    included = set(filter(None, os.environ.get("INCLUDE_SLOW_FILES", "").split(",")))
    for item in items:
        if item.path.name in SLOW_TEST_FILES and item.path.name not in included:
            item.add_marker(pytest.mark.slow)
