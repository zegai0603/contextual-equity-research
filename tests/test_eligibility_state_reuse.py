"""Source renewals reuse identical state; fresh market capture keeps its own clock."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from quant_research.db.models import Security, SecurityEligibilitySnapshot
from quant_research.services.universe import capture_security_eligibility
from tests.test_filing_inventory_renewal import inventory as inventory
from tests.test_fundamental_manifest_recovery import refresh as refresh


@pytest.fixture
def inventory_clock():
    """Keep the connected source writer and its real-time callers on one clock."""
    from quant_research.clock import SystemClock, use_clock

    with use_clock(SystemClock()):
        yield


def state(session):
    security = session.scalar(select(Security))
    at = datetime.now(UTC)
    row = capture_security_eligibility(session, security, captured_at=at)
    session.flush()
    return security, row, datetime.now(UTC) + timedelta(seconds=1)


def test_identical_state_reuses_pending_row_without_changing_original_clock(session):
    security, prior, at = state(session)
    clocks = prior.captured_at, prior.created_at
    count = session.scalar(select(func.count()).select_from(SecurityEligibilitySnapshot))
    assert (
        capture_security_eligibility(session, security, captured_at=at, reuse_identical=True)
        is prior
    )
    assert (prior.captured_at, prior.created_at) == clocks
    assert session.scalar(select(func.count()).select_from(SecurityEligibilitySnapshot)) == count
    assert capture_security_eligibility(session, security, captured_at=at) is not prior


@pytest.mark.parametrize(
    "field,value",
    [
        ("exchange", "NYSE"),
        ("sector", "Industrials"),
        ("security_type", "adr"),
        ("adr_ratio", Decimal("5")),
        ("adr_ratio_as_of", datetime(2026, 1, 1, tzinfo=UTC)),
        ("adr_ratio_source", "changed-source"),
        ("market_cap", Decimal("1300000000")),
        ("market_cap_as_of", datetime(2026, 1, 1, tzinfo=UTC)),
        ("market_cap_source", "changed-source"),
        ("avg_daily_dollar_volume", Decimal("11000000")),
        ("liquidity_as_of", datetime(2026, 1, 1, tzinfo=UTC)),
        ("liquidity_feed", "changed-feed"),
        ("liquidity_observation_count", 21),
        ("eligibility_price", Decimal("9")),
        ("eligibility_price_as_of", datetime(2026, 1, 1, tzinfo=UTC)),
    ],
)
def test_every_state_and_source_field_change_appends(session, field, value):
    security, prior, at = state(session)
    setattr(security, field, value)
    row = capture_security_eligibility(session, security, captured_at=at, reuse_identical=True)
    assert row is not prior
    assert getattr(row, field) == value


@pytest.mark.parametrize("future_field", ["captured_at", "created_at"])
def test_future_known_identical_row_is_not_reused(session, future_field):
    security = session.scalar(select(Security))
    session.query(SecurityEligibilitySnapshot).delete()
    at = datetime.now(UTC)
    prior = capture_security_eligibility(session, security, captured_at=at)
    setattr(prior, future_field, at + timedelta(hours=1))
    session.flush()
    row = capture_security_eligibility(session, security, captured_at=at, reuse_identical=True)
    assert row is not prior


def test_absent_snapshot_appends_complete_state(session):
    security = session.scalar(select(Security))
    session.query(SecurityEligibilitySnapshot).delete()
    row = capture_security_eligibility(
        session, security, captured_at=datetime.now(UTC), reuse_identical=True
    )
    session.flush()
    assert row.id and row.security_id == security.id and row.exchange == security.exchange


@pytest.mark.parametrize("change", [None, "source_clock", "sector"])
def test_thin_source_refresh_capital_preserves_state_and_negative_reuse(
    session, refresh, inventory, monkeypatch, change
):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.db.models import DetectorRun, Document, FundamentalSnapshot
    from quant_research.domain.enums import DetectorMaturity, DetectorType
    from quant_research.orchestration import fundamental_assets as assets
    from quant_research.services import reverse_expectations_scan as scan
    from quant_research.services.fundamentals import build_capital_structure
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
    from tests.trade_ready_support import _finding

    case = inventory
    now = datetime.now(UTC)
    security = case.security
    security.sector = "Technology"
    security.eligibility_price_as_of = security.market_data_as_of
    security.liquidity_as_of = security.eligibility_price_as_of
    security.market_cap_as_of = security.eligibility_price_as_of
    from quant_research.processing.share_basis import reconcile_share_basis

    share_basis = reconcile_share_basis(
        case.fund.metrics["current_shares"],
        case.action,
        price_as_of=security.eligibility_price_as_of,
        as_of=now,
    )
    base = FundamentalSnapshot(
        security_id=security.id,
        as_of=now,
        fiscal_period="latest_available",
        calculation_version=case.fund.calculation_version,
        source_document_ids=case.fund.source_document_ids,
        metrics=case.fund.metrics
        | {
            "share_basis": share_basis,
            "share_count_quality": {"status": "ok"},
            "cash": {"value": "100", "unit": "USD"},
            "debt_total": {"value": "10", "unit": "USD"},
            "current_capital_reconciliation": {
                "status": "supported",
                "component_status": {"current_shares": "supported"},
            },
        },
    )
    session.add(base)
    session.flush()
    capital = build_capital_structure(session, security, base, datetime.now(UTC))
    assert capital is not None
    session.commit()
    prior = session.scalar(
        select(SecurityEligibilitySnapshot)
        .order_by(SecurityEligibilitySnapshot.captured_at.desc())
        .limit(1)
    )
    sources = {str(d.id): d for d in session.scalars(select(Document))}
    inputs = ReverseExpectationsInputs(
        base,
        capital,
        (security.eligibility_price, security.eligibility_price_as_of, "price"),
        DetectorMaturity.EXPERIMENTAL,
        sources,
    )
    monkeypatch.setattr(scan, "preload_reverse_expectations_inputs", lambda *a, **kw: [inputs])
    calls = []

    def finding(_session, security, at, **kwargs):
        calls.append(at)
        return _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
            update={
                "as_of": at,
                "research_priority_score": 45,
                "preliminary_valuation": {"status": "source_supported"},
            }
        )

    monkeypatch.setattr(scan, "build_reverse_expectations_finding", finding)

    def scan_once(at):
        with use_clock(SimulationClock(at)):
            run = DetectorRun(
                detector_type=DetectorType.REVERSE_EXPECTATIONS,
                detector_version=scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION,
                as_of=at,
                universe_as_of=at,
                input_manifest={},
                status="running",
            )
            session.add(run)
            session.flush()
            scan.run_reverse_expectations_scan(session, at, run)
        return run

    from quant_research.services.filing_coverage import persist_filing_coverage
    from quant_research.services.filing_inventory_renewal import unchanged_filing_inventory

    fresh_at = datetime.now(UTC)
    renewed = unchanged_filing_inventory(
        session, case.store, security, base, {}, case.submissions, case.action, fresh_at
    )
    assert renewed is not None and persist_filing_coverage(session, base, renewed[0], fresh_at)
    session.flush()
    first_at = datetime.now(UTC)
    scan_once(first_at)
    assert len(calls) == 1

    if change == "source_clock":
        security.liquidity_as_of += timedelta(microseconds=1)

    async def submissions(*args):
        return case.submissions | {
            "sic": "3530" if change == "sector" else "7372",
            "sicDescription": "Construction machinery"
            if change == "sector"
            else "Services-Prepackaged Software",
        }

    monkeypatch.setattr(assets.SecCompanyFactsSource, "get_submissions", submissions)
    monkeypatch.setattr(assets, "ensure_infrastructure", lambda: case.store)
    monkeypatch.setattr(
        assets, "retained_share_action_coverage", lambda *a, **kw: (case.action, {})
    )
    monkeypatch.setattr(assets, "build_capital_structure", build_capital_structure)

    def forbidden(*args, **kwargs):
        raise AssertionError("unchanged source normalization was invoked")

    monkeypatch.setattr(assets, "persist_fundamentals", forbidden)
    result = refresh.run(
        bounded=True, tags={"contextual/retry_fundamental_security_ids": str(security.id)}
    )
    assert result["unchanged_filing_inventory_renewals"] == 1
    latest = session.scalar(
        select(SecurityEligibilitySnapshot)
        .order_by(SecurityEligibilitySnapshot.captured_at.desc())
        .limit(1)
    )
    assert (latest.id == prior.id) is (change is None)
    second = scan_once(datetime.now(UTC))
    assert len(calls) == (1 if change is None else 2)
    assert second.input_manifest["negative_retry_skip_count"] == (1 if change is None else 0)


def test_pending_capture_is_flushed_before_identical_lookup(session):
    security = session.scalar(select(Security))
    prior = capture_security_eligibility(session, security, captured_at=datetime.now(UTC))
    assert prior.id is None
    reused = capture_security_eligibility(
        session,
        security,
        captured_at=datetime.now(UTC) + timedelta(seconds=1),
        reuse_identical=True,
    )
    assert reused is prior and prior.id is not None
