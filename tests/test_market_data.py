from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select

import quant_research.services.market_data as market_data_module
from quant_research.adapters.alpaca import AlpacaAssetReference
from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    CandidatePublication,
    FundamentalSnapshot,
    PaperExecutionRecord,
    PriceBar,
    ResearchApproval,
    Security,
    SecurityEligibilitySnapshot,
)
from quant_research.domain.source_schemas import MarketBar, SecurityInput
from quant_research.orchestration.market_refresh_assets import (
    _fetch_primary_and_benchmark_bars,
    _retain_benchmark_references,
    _tradable_assets_or_error,
    benchmark_reference_input,
    eligibility_security_map,
    market_price_postcondition,
    primary_market_security_map,
)
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.services.fundamentals import (
    refresh_cached_market_caps,
    refresh_universe_liquidity_from_market_bars,
)
from quant_research.services.market_calendar import is_us_equity_session
from quant_research.services.market_data import (
    PRICE_RECONCILIATION_BATCH_SIZE,
    persist_price_bars,
    reconcile_security_prices_from_bars,
)
from quant_research.services.market_features import BENCHMARK_TICKERS
from quant_research.services.universe import (
    EligibilityStatus,
    assess_security_eligibility,
    capture_security_eligibility,
    eligibility_snapshots_at,
    refresh_point_in_time_universe,
)
from tests.share_basis_support import share_basis_metrics


def test_two_session_eligibility_refresh_uses_observation_clock_and_cached_shares(session):
    security = _security("TWO_SESSIONS")
    first = datetime(2026, 9, 10, 21, tzinfo=UTC)
    second = datetime(2026, 9, 11, 21, tzinfo=UTC)
    security.eligibility_price = Decimal("9")
    security.eligibility_price_as_of = first.replace(hour=4)
    security.liquidity_as_of = first.replace(hour=4)
    security.market_cap = Decimal("900000000")
    security.market_cap_as_of = first.replace(hour=4)
    security.market_cap_source = "sec_shares_x_consolidated_close"
    security.liquidity_feed = "sip"
    security.liquidity_observation_count = 20
    session.add(security)
    session.flush()
    metrics = share_basis_metrics(first)
    metrics["share_count_quality"] = {"status": "ok"}
    fundamental = FundamentalSnapshot(
        security_id=security.id,
        as_of=first,
        fiscal_period="Q2",
        metrics=metrics,
        source_document_ids=[metrics["current_shares"]["accession"]],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    session.add(fundamental)
    capture_security_eligibility(session, security, captured_at=first)
    session.commit()
    first_snapshot = eligibility_snapshots_at(session, [security.id], as_of=first)[security.id]

    # Next day's reference refresh sees yesterday's inputs before delayed bars arrive.
    capture_security_eligibility(session, security, captured_at=second)
    session.commit()
    observed = second + timedelta(minutes=5)
    with use_clock(SimulationClock(observed)):
        assert (
            refresh_universe_liquidity_from_market_bars(
                session,
                {security.ticker: security},
                [
                    _bar(security.ticker, _session_offset(second.replace(hour=4), i), "10", "sip")
                    for i in range(20)
                ],
                feed="sip",
            )
            == 1
        )
    session.commit()
    latest = eligibility_snapshots_at(session, [security.id], as_of=observed)[security.id]
    assert latest.captured_at.replace(tzinfo=UTC) == observed
    assert latest.eligibility_price == Decimal("10")
    assert assess_security_eligibility(latest, now=observed).data_failures == (
        "stale_market_cap_price_provenance",
    )
    # The existing cycle ledger extends action coverage; the SEC fact is reused.
    coverage = share_basis_metrics(observed)["share_actions_coverage"]
    coverage["source_reference"] = "alpaca_corporate_actions/aa/" + "a" * 64 + "-ledger"
    assert (
        refresh_cached_market_caps(
            session,
            [security],
            as_of=observed,
            action_coverage=coverage,
            actions_by_symbol={},
        )
        == 1
    )
    session.commit()
    latest = eligibility_snapshots_at(session, [security.id], as_of=observed)[security.id]
    assert latest.market_cap == Decimal("1000000000")
    assert assess_security_eligibility(latest, now=observed).eligible
    assert str(fundamental.id).replace("-", "") in latest.market_cap_source
    assert "a" * 64 in latest.market_cap_source
    assert (
        eligibility_snapshots_at(session, [security.id], as_of=first)[security.id].id
        == first_snapshot.id
    )
    count = session.scalar(select(func.count()).select_from(SecurityEligibilitySnapshot))
    assert (
        refresh_cached_market_caps(
            session,
            [security],
            as_of=observed,
            action_coverage=coverage,
            actions_by_symbol={},
        )
        == 0
    )
    session.commit()
    assert session.scalar(select(func.count()).select_from(SecurityEligibilitySnapshot)) == count
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1

    # A later reference observation can shadow already-correct live values.
    shadow_time = observed + timedelta(minutes=1)
    security.market_cap = Decimal("900000000")
    capture_security_eligibility(session, security, captured_at=shadow_time)
    security.market_cap = Decimal("1000000000")
    session.commit()
    assert (
        refresh_cached_market_caps(
            session,
            [security],
            as_of=shadow_time + timedelta(seconds=1),
            action_coverage=coverage,
            actions_by_symbol={},
        )
        == 1
    )
    session.commit()
    repaired = eligibility_snapshots_at(
        session, [security.id], as_of=shadow_time + timedelta(seconds=1)
    )[security.id]
    assert repaired.market_cap == security.market_cap


def test_cached_market_cap_survives_a_normalizer_version_bump(session):
    observed = datetime(2026, 9, 11, 21, tzinfo=UTC)
    security = _security("OLD_VERSION")
    security.eligibility_price = Decimal("10")
    security.eligibility_price_as_of = observed.replace(hour=4)
    security.liquidity_feed = "sip"
    session.add(security)
    session.flush()
    metrics = share_basis_metrics(observed)
    metrics["share_count_quality"] = {"status": "ok"}
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=observed,
            fiscal_period="Q2",
            metrics=metrics,
            source_document_ids=[],
            calculation_version="sec-companyfacts.v1",
        )
    )
    session.commit()
    coverage = metrics["share_actions_coverage"].copy()
    coverage["source_reference"] = "alpaca_corporate_actions/aa/" + "a" * 64 + "-ledger"

    refreshed = refresh_cached_market_caps(
        session, [security], as_of=observed, action_coverage=coverage, actions_by_symbol={}
    )

    assert refreshed == 1
    assert security.market_cap == Decimal("1000000000.00")
    assert security.market_cap_as_of == security.eligibility_price_as_of


def test_cached_market_cap_matches_stored_cent_scale_for_half_cent_closes(session):
    observed = datetime(2026, 9, 11, 21, tzinfo=UTC)
    security = _security("HALF_CENT")
    security.eligibility_price = Decimal("10.005")
    security.eligibility_price_as_of = observed.replace(hour=4)
    security.liquidity_feed = "sip"
    session.add(security)
    session.flush()
    metrics = share_basis_metrics(observed)
    metrics["share_count_quality"] = {"status": "ok"}
    metrics["current_shares"]["value"] = "100000001"
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=observed,
            fiscal_period="Q2",
            metrics=metrics,
            source_document_ids=[],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    session.commit()
    coverage = metrics["share_actions_coverage"].copy()
    coverage["source_reference"] = "alpaca_corporate_actions/aa/" + "a" * 64 + "-ledger"

    refresh_cached_market_caps(
        session, [security], as_of=observed, action_coverage=coverage, actions_by_symbol={}
    )

    # 100,000,001 x 10.005 = 1,000,500,010.005 -> stored cent scale, rounded down.
    assert security.market_cap == Decimal("1000500010.00")


@pytest.mark.parametrize(
    "failure",
    ["stale_coverage", "unproven_shares", "future_fact", "unsupported_action"],
)
def test_cached_market_cap_requires_current_proven_share_basis(session, failure):
    observed = datetime(2026, 9, 11, 21, tzinfo=UTC)
    security = _security("UNPROVEN_SHARES")
    security.eligibility_price = Decimal("10")
    security.eligibility_price_as_of = observed.replace(hour=4)
    security.liquidity_feed = "sip"
    session.add(security)
    session.flush()
    metrics = share_basis_metrics(observed)
    metrics["share_count_quality"] = {"status": "ok"}
    if failure == "unproven_shares":
        metrics["share_count_quality"] = {"status": "unavailable"}
    snapshot = FundamentalSnapshot(
        security_id=security.id,
        as_of=observed + timedelta(days=1) if failure == "future_fact" else observed,
        fiscal_period="Q2",
        metrics=metrics,
        source_document_ids=[],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    session.add(snapshot)
    session.commit()
    coverage = metrics["share_actions_coverage"].copy()
    coverage["source_reference"] = "alpaca_corporate_actions/aa/" + "a" * 64 + "-ledger"
    if failure == "stale_coverage":
        coverage["end"] = "2026-09-10"
    actions = (
        {security.ticker: [{"type": "stock_mergers", "effective_date": "2026-09-11"}]}
        if failure == "unsupported_action"
        else {}
    )
    before = (security.market_cap, security.market_cap_as_of, security.market_cap_source)
    assert (
        refresh_cached_market_caps(
            session,
            [security],
            as_of=observed,
            action_coverage=coverage,
            actions_by_symbol=actions,
        )
        == 0
    )
    assert (security.market_cap, security.market_cap_as_of, security.market_cap_source) == before


def _session_offset(timestamp: datetime, offset: int) -> datetime:
    while not is_us_equity_session(timestamp.date()):
        timestamp -= timedelta(days=1)
    for _ in range(offset):
        timestamp -= timedelta(days=1)
        while not is_us_equity_session(timestamp.date()):
            timestamp -= timedelta(days=1)
    return timestamp


def _bar(
    ticker: str,
    timestamp: datetime,
    close: str,
    feed: str,
) -> MarketBar:
    price = Decimal(close)
    return MarketBar(
        ticker=ticker,
        timestamp=timestamp,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=1_000_000,
        feed=feed,
        delay_seconds=0,
    )


def _security(ticker: str) -> Security:
    return Security(
        id=uuid4(),
        ticker=ticker,
        name=ticker,
        exchange="NASDAQ",
        sector="Technology",
        active_from=date(2020, 1, 1),
    )


def test_price_pages_are_persisted_idempotently_and_refresh_latest_security(session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    security.last_price = Decimal("8")
    security.market_data_as_of = datetime(2026, 8, 2, 20, tzinfo=UTC)
    bars = [
        MarketBar(
            ticker="TEST",
            timestamp=datetime(2026, 8, day, 20, tzinfo=UTC),
            open=Decimal("8"),
            high=Decimal("9"),
            low=Decimal("7"),
            close=Decimal(str(close)),
            volume=1_000_000,
            feed="iex",
            delay_seconds=0,
        )
        for day, close in ((3, 8.5), (4, 9.25))
    ]

    assert persist_price_bars(session, bars, {"TEST": security}) == 2
    session.commit()
    assert persist_price_bars(session, bars, {"TEST": security}) == 0
    assert session.query(PriceBar).count() == 2
    assert security.last_price == Decimal("9.25")
    assert security.market_data_as_of == datetime(2026, 8, 4, 20, tzinfo=UTC)


def test_cross_feed_persistence_is_monotonic_and_reconciliation_resolves_equal_time(
    session,
) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    security.last_price = Decimal("10")
    security.market_data_as_of = datetime(2026, 8, 20, 20, tzinfo=UTC)
    mapping = {"TEST": security}
    iex_newer = _bar("TEST", datetime(2026, 8, 21, 20, tzinfo=UTC), "11", "iex")
    summary_older = _bar(
        "TEST",
        datetime(2026, 8, 20, 20, tzinfo=UTC),
        "9",
        "databento_equs_summary_1d",
    )
    summary_equal = _bar(
        "TEST",
        datetime(2026, 8, 21, 20, tzinfo=UTC),
        "11.25",
        "databento_equs_summary_1d",
    )
    iex_latest = _bar("TEST", datetime(2026, 8, 22, 20, tzinfo=UTC), "12", "iex")

    assert persist_price_bars(session, [iex_newer], mapping) == 1
    assert persist_price_bars(session, [summary_older], mapping) == 1
    assert security.last_price == Decimal("11")
    assert security.market_data_as_of == iex_newer.timestamp
    assert persist_price_bars(session, [summary_equal], mapping) == 1
    assert security.last_price == Decimal("11")

    reconciled = reconcile_security_prices_from_bars(
        session,
        mapping,
        minimum_timestamp=iex_newer.timestamp,
    )
    assert reconciled.equal_timestamp_corrected == 1
    assert security.last_price == Decimal("11.25")
    assert security.market_data_as_of == summary_equal.timestamp
    replay = reconcile_security_prices_from_bars(
        session,
        mapping,
        minimum_timestamp=iex_newer.timestamp,
    )
    assert replay.current == 1
    assert replay.updated == 0

    assert persist_price_bars(session, [iex_latest], mapping) == 1
    assert security.last_price == Decimal("12")
    assert security.market_data_as_of == iex_latest.timestamp


def test_equal_timestamp_feed_order_converges_to_same_canonical_price(session) -> None:
    timestamp = datetime(2026, 8, 21, 20, tzinfo=UTC)
    first = _security("ORDER_A")
    second = _security("ORDER_B")
    session.add_all([first, second])
    session.flush()
    first_bars = [
        _bar("ORDER_A", timestamp, "10", "iex"),
        _bar("ORDER_A", timestamp, "10.50", "databento_equs_summary_1d"),
    ]
    second_bars = [
        _bar("ORDER_B", timestamp, "10.50", "databento_equs_summary_1d"),
        _bar("ORDER_B", timestamp, "10", "iex"),
    ]
    for bar in first_bars:
        persist_price_bars(session, [bar], {"ORDER_A": first})
    for bar in second_bars:
        persist_price_bars(session, [bar], {"ORDER_B": second})

    reconcile_security_prices_from_bars(
        session,
        {"ORDER_A": first, "ORDER_B": second},
        minimum_timestamp=timestamp,
    )

    assert first.last_price == second.last_price == Decimal("10.50")
    assert first.market_data_as_of == second.market_data_as_of == timestamp


def test_reconciliation_repairs_fresh_bar_and_leaves_two_unavailable_fail_closed(
    session,
) -> None:
    floor = datetime(2026, 8, 21, 20, tzinfo=UTC)
    fresh = _security("FRESH")
    stale = _security("STALE")
    missing = _security("MISSING")
    for security in (fresh, stale, missing):
        security.last_price = Decimal("8")
        security.market_data_as_of = floor - timedelta(days=1)
    session.add_all([fresh, stale, missing])
    session.flush()
    session.add_all(
        [
            PriceBar(
                security_id=fresh.id,
                timestamp=floor,
                open=Decimal("9"),
                high=Decimal("9"),
                low=Decimal("9"),
                close=Decimal("9"),
                volume=1_000_000,
                feed="iex",
                delay_seconds=0,
            ),
            PriceBar(
                security_id=stale.id,
                timestamp=floor - timedelta(days=1),
                open=Decimal("7"),
                high=Decimal("7"),
                low=Decimal("7"),
                close=Decimal("7"),
                volume=1_000_000,
                feed="databento_equs_summary_1d",
                delay_seconds=0,
            ),
        ]
    )
    session.flush()
    before_downstream = {
        model: session.scalar(select(func.count()).select_from(model))
        for model in (
            CandidatePublication,
            ResearchApproval,
            ApprovedTradeIntentRecord,
            PaperExecutionRecord,
        )
    }

    result = reconcile_security_prices_from_bars(
        session,
        {item.ticker: item for item in (fresh, stale, missing)},
        minimum_timestamp=floor,
    )

    assert result.regressions_repaired == 1
    assert result.unavailable_tickers == ("MISSING", "STALE")
    assert fresh.last_price == Decimal("9")
    assert fresh.market_data_as_of == floor
    assert stale.last_price == missing.last_price == Decimal("8")
    assert stale.market_data_as_of == missing.market_data_as_of == floor - timedelta(days=1)
    assert {
        model: session.scalar(select(func.count()).select_from(model))
        for model in before_downstream
    } == before_downstream


def test_price_persistence_rolls_back_bar_and_security_state_together(session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    security.last_price = Decimal("8")
    security.market_data_as_of = datetime(2026, 8, 20, 20, tzinfo=UTC)
    session.commit()
    before_count = session.scalar(select(func.count()).select_from(PriceBar))

    with pytest.raises(RuntimeError, match="controlled post-price failure"):
        persist_price_bars(
            session,
            [_bar("TEST", datetime(2026, 8, 21, 20, tzinfo=UTC), "9", "iex")],
            {"TEST": security},
        )
        raise RuntimeError("controlled post-price failure")
    session.rollback()
    session.refresh(security)

    assert session.scalar(select(func.count()).select_from(PriceBar)) == before_count
    assert security.last_price == Decimal("8")
    assert security.market_data_as_of == datetime(2026, 8, 20, 20)


def test_multi_page_persistence_does_not_run_historical_price_selects(session) -> None:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    security.last_price = Decimal("8")
    security.market_data_as_of = datetime(2026, 8, 19, 20, tzinfo=UTC)
    selects = 0

    def count_selects(*statement: object) -> None:
        nonlocal selects
        if str(statement[2]).lstrip().upper().startswith("SELECT"):
            selects += 1

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", count_selects)
    try:
        persist_price_bars(
            session,
            [_bar("TEST", datetime(2026, 8, 20, 20, tzinfo=UTC), "9", "iex")],
            {"TEST": security},
        )
        persist_price_bars(
            session,
            [_bar("TEST", datetime(2026, 8, 21, 20, tzinfo=UTC), "10", "iex")],
            {"TEST": security},
        )
    finally:
        event.remove(bind, "before_cursor_execute", count_selects)

    assert selects == 0
    assert security.last_price == Decimal("10")


def test_reconciliation_chunks_live_scale_target(monkeypatch) -> None:
    rows = [_security(f"T{index:04d}") for index in range(5_881)]
    securities = {security.ticker: security for security in rows}
    chunks: list[int] = []

    def canonical_for_chunk(
        _session: object,
        security_ids: list[object],
        *,
        minimum_timestamp: datetime | None,
    ) -> dict[object, object]:
        assert minimum_timestamp == datetime(2026, 8, 21, 20, tzinfo=UTC)
        chunks.append(len(security_ids))
        return {}

    monkeypatch.setattr(market_data_module, "_canonical_prices_for_ids", canonical_for_chunk)
    result = reconcile_security_prices_from_bars(
        object(),  # type: ignore[arg-type]
        securities,
        minimum_timestamp=datetime(2026, 8, 21, 20, tzinfo=UTC),
    )

    assert chunks == [PRICE_RECONCILIATION_BATCH_SIZE, PRICE_RECONCILIATION_BATCH_SIZE, 1_881]
    assert len(result.unavailable_tickers) == 5_881


def test_market_postcondition_reports_missing_symbols(session) -> None:
    floor = datetime(2026, 8, 21, 20, tzinfo=UTC)
    current = _security("CURRENT")
    missing = _security("NO_FRESH")
    current.last_price = Decimal("10")
    current.market_data_as_of = floor
    missing.last_price = Decimal("8")
    missing.market_data_as_of = floor - timedelta(days=1)
    session.add_all([current, missing])
    session.flush()
    session.add(
        PriceBar(
            security_id=current.id,
            timestamp=floor,
            open=Decimal("10"),
            high=Decimal("10"),
            low=Decimal("10"),
            close=Decimal("10"),
            volume=1_000_000,
            feed="iex",
            delay_seconds=0,
        )
    )
    session.flush()

    metrics = market_price_postcondition(
        session,
        {"CURRENT": current, "NO_FRESH": missing},
        minimum_timestamp=floor,
    )

    assert metrics["status"] == "ok_with_price_unavailable_symbols"
    assert metrics["current"] == 1
    assert metrics["unavailable_count"] == 1
    assert metrics["unavailable_ticker_samples"] == ["NO_FRESH"]


def test_older_databento_bars_update_eligibility_but_not_canonical_price(session) -> None:
    canonical_at = datetime(2026, 8, 21, 20, tzinfo=UTC)
    security = _security("ELIGIBLE")
    security.last_price = Decimal("10")
    security.market_data_as_of = canonical_at
    session.add(security)
    session.flush()
    summaries = [
        _bar(
            "ELIGIBLE",
            _session_offset(canonical_at, offset + 1),
            "9",
            "databento_equs_summary_1d",
        )
        for offset in range(20)
    ]

    persist_price_bars(session, summaries, {"ELIGIBLE": security})
    refreshed = refresh_universe_liquidity_from_market_bars(
        session,
        {"ELIGIBLE": security},
        summaries,
        feed="databento_equs_summary_1d",
    )

    assert refreshed == 1
    assert security.last_price == Decimal("10")
    assert security.market_data_as_of == canonical_at
    assert security.eligibility_price == Decimal("9")
    assert security.eligibility_price_as_of == canonical_at - timedelta(days=1)
    assert security.liquidity_feed == "databento_equs_summary_1d"
    assert security.liquidity_observation_count == 20


def test_sip_advances_prices_but_market_cap_requires_share_proof_and_backup_cannot_regress(
    session,
) -> None:
    prior_at = datetime(2026, 8, 20, 20, tzinfo=UTC)
    current_at = datetime(2026, 8, 21, 20, tzinfo=UTC)
    security = _security("SIP_CURRENT")
    security.last_price = Decimal("10")
    security.market_data_as_of = current_at
    security.eligibility_price = Decimal("9")
    security.eligibility_price_as_of = prior_at
    security.avg_daily_dollar_volume = Decimal("9000000")
    security.liquidity_as_of = prior_at
    security.liquidity_feed = "databento_equs_summary_1d"
    security.liquidity_observation_count = 20
    security.market_cap = Decimal("900000000")
    security.market_cap_as_of = prior_at
    security.market_cap_source = "sec_companyfacts_current_shares_x_consolidated_close"
    session.add(security)
    session.flush()
    sip = [
        _bar("SIP_CURRENT", _session_offset(current_at, offset), "10", "sip")
        for offset in range(20)
    ]
    older_backup = [
        _bar(
            "SIP_CURRENT",
            _session_offset(prior_at, offset),
            "8",
            "databento_equs_summary_1d",
        )
        for offset in range(20)
    ]
    before_downstream = {
        model: session.scalar(select(func.count()).select_from(model))
        for model in (
            CandidatePublication,
            ResearchApproval,
            ApprovedTradeIntentRecord,
            PaperExecutionRecord,
        )
    }

    assert (
        refresh_universe_liquidity_from_market_bars(
            session, {security.ticker: security}, sip, feed="sip"
        )
        == 1
    )
    assert security.eligibility_price == Decimal("10")
    assert security.eligibility_price_as_of == current_at
    assert security.liquidity_as_of == current_at
    assert security.liquidity_feed == "sip"
    assert security.avg_daily_dollar_volume == Decimal("10000000")
    assert security.market_cap == Decimal("900000000")
    assert security.market_cap_as_of == prior_at

    assert (
        refresh_universe_liquidity_from_market_bars(
            session,
            {security.ticker: security},
            older_backup,
            feed="databento_equs_summary_1d",
        )
        == 0
    )
    assert security.eligibility_price == Decimal("10")
    assert security.eligibility_price_as_of == current_at
    assert security.liquidity_as_of == current_at
    assert security.liquidity_feed == "sip"
    assert security.market_cap == Decimal("900000000")
    assert security.market_cap_as_of == prior_at
    assert {
        model: session.scalar(select(func.count()).select_from(model))
        for model in before_downstream
    } == before_downstream


def test_market_cap_without_matching_consolidated_bridge_is_not_relabelled_current(
    session,
) -> None:
    prior_at = datetime(2026, 8, 20, 20, tzinfo=UTC)
    current_at = datetime(2026, 8, 21, 20, tzinfo=UTC)
    security = _security("UNPROVEN_CAP")
    security.eligibility_price = Decimal("9")
    security.eligibility_price_as_of = prior_at
    security.liquidity_as_of = prior_at
    security.liquidity_feed = "databento_equs_summary_1d"
    security.market_cap = Decimal("900000000")
    security.market_cap_as_of = prior_at
    security.market_cap_source = "reference_csv_unknown_basis"
    session.add(security)
    session.flush()

    refreshed = refresh_universe_liquidity_from_market_bars(
        session,
        {security.ticker: security},
        [
            _bar("UNPROVEN_CAP", _session_offset(current_at, offset), "10", "sip")
            for offset in range(20)
        ],
        feed="sip",
    )

    assert refreshed == 1
    assert security.eligibility_price_as_of == current_at
    assert security.market_cap == Decimal("900000000")
    assert security.market_cap_as_of == prior_at


def test_equal_timestamp_eligibility_deterministically_prefers_sip(session) -> None:
    observed = datetime(2026, 8, 21, 20, tzinfo=UTC)
    security = _security("EQUAL_FEED")
    security.eligibility_price = Decimal("8")
    security.eligibility_price_as_of = observed
    security.liquidity_as_of = observed
    security.liquidity_feed = "databento_equs_summary_1d"
    session.add(security)
    session.flush()
    sip = [
        _bar("EQUAL_FEED", _session_offset(observed, offset), "10", "sip") for offset in range(20)
    ]
    databento = [
        _bar(
            "EQUAL_FEED",
            _session_offset(observed, offset),
            "9",
            "databento_equs_summary_1d",
        )
        for offset in range(20)
    ]

    assert (
        refresh_universe_liquidity_from_market_bars(
            session, {security.ticker: security}, sip, feed="sip"
        )
        == 1
    )
    assert security.eligibility_price == Decimal("10")
    assert security.liquidity_feed == "sip"
    assert (
        refresh_universe_liquidity_from_market_bars(
            session,
            {security.ticker: security},
            databento,
            feed="databento_equs_summary_1d",
        )
        == 0
    )
    assert security.eligibility_price == Decimal("10")
    assert security.liquidity_feed == "sip"


def test_non_consolidated_liquidity_refresh_cannot_advance_consolidated_market_cap(
    session,
) -> None:
    prior_at = datetime(2026, 8, 20, 20, tzinfo=UTC)
    observed = datetime(2026, 8, 21, 20, tzinfo=UTC)
    security = _security("IEX_CAP")
    security.eligibility_price = Decimal("9")
    security.eligibility_price_as_of = prior_at
    security.liquidity_as_of = prior_at
    security.liquidity_feed = "iex"
    security.market_cap = Decimal("900000000")
    security.market_cap_as_of = prior_at
    security.market_cap_source = "sec_companyfacts_current_shares_x_consolidated_close"
    session.add(security)
    session.flush()

    refreshed = refresh_universe_liquidity_from_market_bars(
        session,
        {security.ticker: security},
        [_bar("IEX_CAP", _session_offset(observed, offset), "10", "iex") for offset in range(20)],
        feed="iex",
    )

    assert refreshed == 1
    assert security.eligibility_price_as_of == observed
    assert security.market_cap == Decimal("900000000")
    assert security.market_cap_as_of == prior_at


def test_eligibility_refresh_rolls_back_with_its_snapshot(session) -> None:
    prior_at = datetime(2026, 8, 20, 20, tzinfo=UTC)
    observed = datetime(2026, 8, 21, 20, tzinfo=UTC)
    security = _security("ROLLBACK_ELIGIBILITY")
    security.eligibility_price = Decimal("9")
    security.eligibility_price_as_of = prior_at
    security.liquidity_as_of = prior_at
    security.liquidity_feed = "databento_equs_summary_1d"
    security.liquidity_observation_count = 20
    session.add(security)
    session.commit()

    with pytest.raises(RuntimeError, match="controlled eligibility failure"):
        refresh_universe_liquidity_from_market_bars(
            session,
            {security.ticker: security},
            [
                _bar(
                    "ROLLBACK_ELIGIBILITY",
                    _session_offset(observed, offset),
                    "10",
                    "sip",
                )
                for offset in range(20)
            ],
            feed="sip",
        )
        raise RuntimeError("controlled eligibility failure")
    session.rollback()
    session.refresh(security)

    assert security.eligibility_price == Decimal("9")
    assert security.eligibility_price_as_of == prior_at.replace(tzinfo=None)
    assert security.liquidity_as_of == prior_at.replace(tzinfo=None)
    assert security.liquidity_feed == "databento_equs_summary_1d"


def test_bulk_eligibility_refresh_work_is_proportional_to_input_bars(session) -> None:
    securities = {f"T{index:04d}": _security(f"T{index:04d}") for index in range(5_881)}
    target = securities["T0000"]
    observed = datetime(2026, 8, 21, 20, tzinfo=UTC)
    session.add(target)
    session.flush()
    selects: list[str] = []

    def count_select(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    event.listen(session.get_bind(), "before_cursor_execute", count_select)
    try:
        refreshed = refresh_universe_liquidity_from_market_bars(
            session,
            securities,
            [
                _bar(target.ticker, _session_offset(observed, offset), "10", "sip")
                for offset in range(20)
            ],
            feed="sip",
        )
    finally:
        event.remove(session.get_bind(), "before_cursor_execute", count_select)

    assert refreshed == 1
    assert len(selects) == 1
    session.flush()
    captured = list(
        session.scalars(
            select(SecurityEligibilitySnapshot).where(
                SecurityEligibilitySnapshot.security_id == target.id
            )
        )
    )
    assert [snapshot.security_id for snapshot in captured] == [target.id]


def test_sip_primary_request_excludes_unsupported_instruments_without_changing_iex_scope() -> None:
    common = _security("COMMON")
    common.security_type = "common_stock"
    adr = _security("ADR")
    adr.security_type = "adr"
    warrant = _security("WARRANT")
    warrant.security_type = "warrant"
    unit = _security("UNIT")
    unit.security_type = "unit"
    benchmark = _security("XLK")
    benchmark.security_type = "etf"
    unrelated_etf = _security("OTHER_ETF")
    unrelated_etf.security_type = "etf"
    otc = _security("OTC")
    otc.security_type = "common_stock"
    otc.exchange = "OTC"
    securities = [common, adr, warrant, unit, benchmark, unrelated_etf, otc]

    assert set(primary_market_security_map(securities, feed="sip")) == {
        "ADR",
        "COMMON",
        "XLK",
    }
    assert set(primary_market_security_map(securities, feed="iex")) == {
        "ADR",
        "COMMON",
        "OTC",
        "UNIT",
        "WARRANT",
        "XLK",
        "OTHER_ETF",
    }


def test_benchmark_reference_preserves_identity_and_stays_ineligible(session) -> None:
    prior = _security("SPY")
    prior.cik = "0000884394"
    prior.security_type = "common_stock"
    prior.last_price = Decimal("640")
    prior.market_data_as_of = datetime(2026, 8, 21, 20, tzinfo=UTC)
    session.add(prior)
    session.flush()
    prior_id = prior.id
    session.add(
        PriceBar(
            security_id=prior_id,
            timestamp=prior.market_data_as_of,
            open=prior.last_price,
            high=prior.last_price,
            low=prior.last_price,
            close=prior.last_price,
            volume=1_000_000,
            feed="sip",
            delay_seconds=900,
        )
    )
    session.commit()

    reference = benchmark_reference_input(
        AlpacaAssetReference("SPY", "SPDR S&P 500 ETF Trust", "ARCA", "us_equity"),
        prior,
        as_of=datetime(2026, 8, 31, 12, tzinfo=UTC),
    )

    assert reference.security_type == "etf"
    assert reference.cik == prior.cik
    assert reference.active_from == prior.active_from
    assert reference.exchange == prior.exchange
    assert reference.last_price == Decimal("640")
    assert reference.market_data_as_of == prior.market_data_as_of
    assert "SPY" in BENCHMARK_TICKERS
    security = Security(**reference.model_dump())
    assert eligibility_security_map([security]) == {}
    assessment = assess_security_eligibility(security)
    assert assessment.status == EligibilityStatus.POLICY_INELIGIBLE
    assert "unsupported_security_type" in assessment.policy_failures

    assert (
        refresh_point_in_time_universe(
            session,
            [reference],
            date(2026, 8, 31),
            captured_at=datetime(2026, 8, 31, 12, tzinfo=UTC),
        )
        == 0
    )
    refreshed = session.scalar(select(Security).where(Security.ticker == "SPY"))
    assert refreshed is not None
    assert refreshed.id == prior_id
    assert refreshed.security_type == "etf"
    assert session.query(PriceBar).filter_by(security_id=refreshed.id).count() == 1


def test_missing_benchmark_provider_reference_retains_cached_identity() -> None:
    cached = _security("SPY")
    cached.security_type = "etf"
    cached_input = benchmark_reference_input(
        AlpacaAssetReference("SPY", "SPY", "ARCA", "us_equity"),
        cached,
        as_of=datetime(2026, 8, 30, tzinfo=UTC),
    )
    enriched: dict[str, SecurityInput] = {}

    provider_missing, persisted_missing, cached_count = _retain_benchmark_references(
        enriched,
        {},
        {"SPY": cached_input},
        as_of=datetime(2026, 8, 31, tzinfo=UTC),
    )

    assert "SPY" in provider_missing
    assert "SPY" not in persisted_missing
    assert cached_count == 1
    assert enriched["SPY"].security_type == "etf"


def test_tradable_reference_failure_is_degraded_instead_of_raised() -> None:
    assets, error = _tradable_assets_or_error(ConnectionError("provider unavailable"))

    assert assets == {}
    assert error == "ConnectionError: provider unavailable"


@pytest.mark.asyncio
async def test_benchmark_bar_failure_does_not_discard_primary_prices() -> None:
    observed_at = datetime(2026, 8, 29, 20, tzinfo=UTC)

    class Client:
        closed = False

        async def close(self) -> None:
            self.closed = True

    class Adapter:
        client = Client()

        async def iter_bar_batches(self, symbols, _start, _end):
            if symbols == ["SPY"]:
                raise ConnectionError("benchmark request failed")
            yield [_bar("TEST", observed_at, "10", "sip")]

    persisted: list[str] = []

    def persist(page, _securities):
        persisted.extend(bar.ticker for bar in page)
        return len(page), 1

    adapter = Adapter()
    primary, benchmark, error = await _fetch_primary_and_benchmark_bars(
        adapter,  # type: ignore[arg-type]
        {"TEST": _security("TEST")},
        {"SPY": _security("SPY")},
        observed_at - timedelta(days=1),
        observed_at + timedelta(days=1),
        persist,
    )

    assert primary.inserted == 1
    assert primary.observed_tickers == frozenset({"TEST"})
    assert benchmark.inserted == 0
    assert isinstance(error, ConnectionError)
    assert persisted == ["TEST"]
    assert adapter.client.closed is True
