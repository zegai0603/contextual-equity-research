"""Disposable SQLite reproductions; captured current/completed YELP values are anchors.
Earlier bars and after-close values are synthetic controls, not native quote evidence.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import FeatureSnapshot, PriceBar
from quant_research.domain.enums import DetectorMaturity
from quant_research.orchestration.market_refresh_assets import market_price_postcondition
from quant_research.services.daily_bars import completed_price_bars
from quant_research.services.fundamentals import (
    refresh_universe_liquidity_from_market_bars,
)
from quant_research.services.market_calendar import (
    daily_observation_available_at,
    is_us_equity_session,
    latest_completed_us_equity_session,
)
from quant_research.services.market_data import persist_price_bars
from quant_research.services.reverse_expectations_inputs import preload_reverse_expectations_inputs
from tests.test_market_data import _bar as market_bar
from tests.test_market_data import _security

INTRADAY = datetime(2026, 10, 13, 17, 17, 32, tzinfo=UTC)
CURRENT = datetime(2026, 10, 13, 4, tzinfo=UTC)
COMPLETED = datetime(2026, 10, 12, 4, tzinfo=UTC)


def _bar(ticker, timestamp, close, feed):
    return market_bar(ticker, timestamp, close, feed).model_copy(update={"delay_seconds": 900})


def bars(ticker, end=COMPLETED, close="18.63"):
    result = []
    while len(result) < 20:
        if is_us_equity_session(end.date()):
            result.append(_bar(ticker, end, close, "sip"))
        end -= timedelta(days=1)
    return result


def setup_security(session, ticker):
    security = _security(ticker)
    session.add(security)
    session.flush()
    return security


def test_current_partial_page_cannot_set_completed_eligibility(session):
    security = setup_security(session, "CLOCK_PAGE")
    data = [_bar(security.ticker, CURRENT, "19.01", "sip"), *bars(security.ticker)]
    with use_clock(SimulationClock(INTRADAY)):
        persist_price_bars(session, data, {security.ticker: security})
        assert (
            refresh_universe_liquidity_from_market_bars(
                session, {security.ticker: security}, data, feed="sip"
            )
            == 1
        )
    assert security.last_price == Decimal("19.01")
    assert security.market_data_as_of == CURRENT
    assert security.eligibility_price_as_of.replace(tzinfo=UTC) == COMPLETED
    assert security.eligibility_price == Decimal("18.63")


def test_ordinary_page_repairs_contaminated_future_session(session):
    security = setup_security(session, "CLOCK_REPAIR")
    security.eligibility_price = Decimal("19.01")
    security.eligibility_price_as_of = security.liquidity_as_of = CURRENT
    security.liquidity_feed = "sip"
    security.liquidity_observation_count = 20
    with use_clock(SimulationClock(INTRADAY)):
        assert (
            refresh_universe_liquidity_from_market_bars(
                session, {security.ticker: security}, bars(security.ticker), feed="sip"
            )
            == 1
        )
    assert security.eligibility_price_as_of.replace(tzinfo=UTC) == COMPLETED
    assert security.eligibility_price == Decimal("18.63")


def test_same_timestamp_final_daily_bar_replaces_partial_source_value(session):
    security = setup_security(session, "CLOCK_FINAL")
    mapping = {security.ticker: security}
    session.add(
        PriceBar(
            security_id=security.id,
            timestamp=CURRENT,
            open=Decimal("19.01"),
            high=Decimal("19.01"),
            low=Decimal("19.01"),
            close=Decimal("19.01"),
            volume=295487,
            feed="sip",
            delay_seconds=900,
            created_at=INTRADAY,
        )
    )
    session.flush()
    with use_clock(SimulationClock(datetime(2026, 10, 13, 20, 30, tzinfo=UTC))):
        persist_price_bars(session, [_bar(security.ticker, CURRENT, "19.50", "sip")], mapping)
    row = session.scalar(select(PriceBar).where(PriceBar.security_id == security.id))
    assert row.close == Decimal("19.50"), "stored daily bar remains the earlier partial value"


@pytest.mark.parametrize("minute, accepted", [(19, False), (20, True), (25, True), (35, True)])
@pytest.mark.parametrize("label_hour", [0, 4])
def test_wall_capture_not_entitlement_end_controls_usability(session, minute, accepted, label_hour):
    security = setup_security(session, f"CLOCK_{minute}_{label_hour}")
    request_start = datetime(2026, 10, 13, 20, minute, tzinfo=UTC)
    label = CURRENT.replace(hour=label_hour)
    assert daily_observation_available_at(label, delay_seconds=900) == CURRENT.replace(
        hour=20, minute=20
    )
    with use_clock(SimulationClock(request_start + timedelta(minutes=6))):
        count = persist_price_bars(
            session,
            [_bar(security.ticker, label, "19", "sip")],
            {security.ticker: security},
            observed_at=request_start,
        )
    assert count == int(accepted)
    # Even before the daily session completes, canonical current price is retained.
    assert security.last_price == Decimal("19")


def test_fresh_current_price_postcondition_with_no_partial_cache(session):
    security = setup_security(session, "CLOCK_POST")
    data = [_bar(security.ticker, CURRENT, "19.01", "sip"), *bars(security.ticker)]
    with use_clock(SimulationClock(INTRADAY)):
        assert persist_price_bars(session, data, {security.ticker: security}) == 20
        receipt = market_price_postcondition(
            session, {security.ticker: security}, minimum_timestamp=CURRENT
        )
    assert receipt["status"] == "ok"
    assert receipt["unavailable_count"] == 0
    assert receipt["preserved_newer"] == 1
    assert security.last_price == Decimal("19.01")


def test_completed_cache_cannot_be_replaced_by_changed_feed_delay(session):
    security = setup_security(session, "CLOCK_DELAY")
    mapping = {security.ticker: security}
    now = CURRENT.replace(hour=20, minute=25)
    with use_clock(SimulationClock(now)):
        assert (
            persist_price_bars(
                session,
                [
                    _bar(security.ticker, CURRENT, "19", "sip").model_copy(
                        update={"delay_seconds": 0}
                    )
                ],
                mapping,
            )
            == 1
        )
    with use_clock(SimulationClock(now + timedelta(hours=1))):
        assert (
            persist_price_bars(
                session,
                [
                    _bar(security.ticker, CURRENT, "99", "sip").model_copy(
                        update={"delay_seconds": 3600}
                    )
                ],
                mapping,
            )
            == 0
        )
    row = session.scalar(select(PriceBar).where(PriceBar.security_id == security.id))
    assert row.close == Decimal("19")
    assert row.delay_seconds == 0
    assert row.created_at.replace(tzinfo=UTC) == now


def test_final_generation_known_by_does_not_rewrite_frozen_or_historical_price(session):
    security = setup_security(session, "CLOCK_KNOWN")
    frozen = FeatureSnapshot(
        security_id=security.id,
        as_of=INTRADAY,
        features={"price": "19.01"},
        source_timestamps={"captured_at": INTRADAY.isoformat()},
        calculation_version="test-frozen-market-copy",
    )
    session.add(frozen)
    row = PriceBar(
        security_id=security.id,
        timestamp=CURRENT,
        open=19,
        high=19,
        low=19,
        close=19,
        volume=295487,
        feed="sip",
        delay_seconds=900,
        created_at=INTRADAY,
    )
    session.add(row)
    session.flush()
    identity = row.id
    capture = CURRENT.replace(hour=20, minute=25)
    with use_clock(SimulationClock(capture)):
        persist_price_bars(
            session,
            [_bar(security.ticker, CURRENT, "20", "sip")],
            {security.ticker: security},
            observed_at=capture,
        )
    session.expire(row)
    assert row.id == identity and row.close == 20
    assert row.created_at.replace(tzinfo=UTC) == capture
    for as_of in (INTRADAY, capture - timedelta(seconds=1)):
        assert completed_price_bars(session, security.id, as_of=as_of, sessions=1) == []
        inputs = preload_reverse_expectations_inputs(
            session, [(security, as_of)], maturity=DetectorMaturity.EXPERIMENTAL
        )[0]
        assert inputs.price is None
    inputs = preload_reverse_expectations_inputs(
        session, [(security, capture)], maturity=DetectorMaturity.EXPERIMENTAL
    )[0]
    assert inputs.price[0] == 20
    session.expire(frozen)
    assert frozen.features == {"price": "19.01"}
    assert frozen.source_timestamps == {"captured_at": INTRADAY.isoformat()}


@pytest.mark.parametrize(
    "observed, expected",
    [
        (datetime(2026, 10, 12, 15, tzinfo=UTC), "2026-10-09"),
        (datetime(2026, 10, 11, 21, tzinfo=UTC), "2026-10-09"),
        (datetime(2026, 7, 3, 21, tzinfo=UTC), "2026-07-02"),
        (datetime(2026, 11, 2, 21, 19, tzinfo=UTC), "2026-10-30"),
        (datetime(2026, 11, 2, 21, 20, tzinfo=UTC), "2026-11-02"),
    ],
)
def test_completed_session_calendar_boundaries(observed, expected):
    assert latest_completed_us_equity_session(observed).isoformat() == expected


def test_equal_completed_eligibility_recomputes_once_and_keeps_feed_precedence(session):
    security = setup_security(session, "CLOCK_EQUAL")
    mapping = {security.ticker: security}
    initial = bars(security.ticker)
    corrected = [
        initial[0].model_copy(update={"close": Decimal("18.70"), "volume": 1000010}),
        *initial[1:],
    ]
    with use_clock(SimulationClock(INTRADAY)):
        assert (
            refresh_universe_liquidity_from_market_bars(session, mapping, initial, feed="sip") == 1
        )
    with use_clock(SimulationClock(INTRADAY + timedelta(seconds=1))):
        assert (
            refresh_universe_liquidity_from_market_bars(session, mapping, corrected, feed="sip")
            == 1
        )
        assert (
            refresh_universe_liquidity_from_market_bars(session, mapping, corrected, feed="sip")
            == 0
        )
        lower_feed = [
            bar.model_copy(update={"feed": "databento_equs_summary_1d", "close": Decimal("99")})
            for bar in corrected
        ]
        assert (
            refresh_universe_liquidity_from_market_bars(
                session, mapping, lower_feed, feed="databento_equs_summary_1d"
            )
            == 0
        )
    assert security.eligibility_price == Decimal("18.70")
    assert security.liquidity_feed == "sip"


@pytest.mark.parametrize("request_offset", [-1, 0])
def test_overlapping_page_preserves_newer_eligibility_and_fresh_request_reopens(
    session, request_offset
):
    security = setup_security(session, "CLOCK_OVERLAP")
    mapping = {security.ticker: security}
    capture = CURRENT.replace(hour=21)
    current = _bar(security.ticker, CURRENT, "20", "sip").model_copy(update={"volume": 150})
    older = current.model_copy(update={"close": Decimal("19"), "volume": 100})

    def apply(incoming, started):
        persist_price_bars(session, [incoming], mapping, observed_at=started)
        return refresh_universe_liquidity_from_market_bars(
            session,
            mapping,
            [incoming],
            feed="sip",
            lookback_observations=1,
            observed_at=started,
        )

    with use_clock(SimulationClock(capture)):
        assert apply(current, capture) == 1
        session.commit()
    with use_clock(SimulationClock(capture + timedelta(minutes=2))):
        assert apply(older, capture + timedelta(minutes=request_offset)) == 0
    assert security.eligibility_price == 20 and security.avg_daily_dollar_volume == 3000
    row = session.scalar(select(PriceBar).where(PriceBar.security_id == security.id))
    assert row.close == 20 and row.volume == 150
    # A fresh source observation can genuinely revise either price or volume downward.
    later = capture + timedelta(minutes=3)
    with use_clock(SimulationClock(later)):
        assert apply(older, later) == 1
    assert security.eligibility_price == 19 and security.avg_daily_dollar_volume == 1900


async def test_actual_batch_fetch_path_does_not_block_its_own_eligibility_capture(session):
    from quant_research.orchestration.market_refresh_assets import _fetch_primary_and_benchmark_bars

    securities = [setup_security(session, ticker) for ticker in ("CLOCK_BATCH_A", "CLOCK_BATCH_B")]
    mapping = {security.ticker: security for security in securities}
    request = INTRADAY

    class Client:
        async def close(self):
            pass

    class Adapter:
        client = Client()

        async def iter_bar_batches(self, symbols, _start, _end):
            for symbol in symbols:
                yield [_bar(symbol, CURRENT, "19.01", "sip"), *bars(symbol)]

    def persist(page, selected):
        result = (
            persist_price_bars(session, page, selected, observed_at=request),
            refresh_universe_liquidity_from_market_bars(
                session, mapping, page, feed="sip", observed_at=request
            ),
        )
        session.commit()
        return result

    with use_clock(SimulationClock(request + timedelta(minutes=1))):
        result, _, error = await _fetch_primary_and_benchmark_bars(
            Adapter(), mapping, {}, request - timedelta(days=40), request, persist
        )
        assert error is None
        assert result.inserted == 40 and result.eligibility_refreshes == 2
        assert (
            market_price_postcondition(session, mapping, minimum_timestamp=CURRENT)["status"]
            == "ok"
        )
    assert all(security.eligibility_price == Decimal("18.63") for security in securities)
    assert all(security.last_price == Decimal("19.01") for security in securities)


def test_usable_cache_is_idempotent_and_rejects_preclose_request(session):
    security = setup_security(session, "CLOCK_IDEMP")
    mapping = {security.ticker: security}
    capture = CURRENT.replace(hour=20, minute=25)
    with use_clock(SimulationClock(capture)):
        assert (
            persist_price_bars(session, [_bar(security.ticker, CURRENT, "20", "sip")], mapping) == 1
        )
    row = session.scalar(select(PriceBar).where(PriceBar.security_id == security.id))
    original = (row.id, row.close, row.volume, row.created_at)
    with use_clock(SimulationClock(capture + timedelta(minutes=10))):
        assert (
            persist_price_bars(session, [_bar(security.ticker, CURRENT, "20", "sip")], mapping) == 0
        )
        assert (
            persist_price_bars(
                session,
                [_bar(security.ticker, CURRENT, "99", "sip")],
                mapping,
                observed_at=CURRENT.replace(hour=20, minute=19),
            )
            == 0
        )
    session.expire(row)
    assert (row.id, row.close, row.volume, row.created_at) == original


def test_daily_cache_later_volume_and_close_observations_keep_actual_known_by(session):
    security = setup_security(session, "CLOCK_UPDATES")
    mapping = {security.ticker: security}
    first_capture = CURRENT.replace(hour=20, minute=25)
    first = _bar(security.ticker, CURRENT, "20", "sip").model_copy(update={"volume": 100})
    with use_clock(SimulationClock(first_capture)):
        assert persist_price_bars(session, [first], mapping) == 1
    row = session.scalar(select(PriceBar).where(PriceBar.security_id == security.id))
    identity = row.id
    frozen = FeatureSnapshot(
        security_id=security.id,
        as_of=first_capture,
        features={"price_bar_id": str(identity), "price": "20", "volume": 100},
        source_timestamps={"price_capture": first_capture.isoformat()},
        calculation_version="test-copied-market-observation",
    )
    session.add(frozen)
    session.flush()
    updates = [
        (first_capture + timedelta(hours=2), first.model_copy(update={"volume": 150})),
        (
            first_capture + timedelta(days=1),
            first.model_copy(update={"close": Decimal("20.10"), "volume": 150}),
        ),
    ]
    for capture, incoming in updates:
        with use_clock(SimulationClock(capture)):
            assert persist_price_bars(session, [incoming], mapping, observed_at=capture) == 0
        # Replay and other same-session callers can already hold this cache identity.
        current = completed_price_bars(session, security.id, as_of=capture, sessions=1)[0]
        assert (current.close, current.volume) == (incoming.close, incoming.volume)
        session.expire(row)
        assert (row.id, row.close, row.volume) == (identity, incoming.close, incoming.volume)
        assert row.created_at.replace(tzinfo=UTC) == capture
        assert completed_price_bars(session, security.id, as_of=first_capture, sessions=1) == []
        historical = preload_reverse_expectations_inputs(
            session, [(security, first_capture)], maturity=DetectorMaturity.EXPERIMENTAL
        )[0]
        assert historical.price is None
        assert (
            completed_price_bars(session, security.id, as_of=capture, sessions=1)[0].id == identity
        )
        # The next response began before this newer generation was captured.
        with use_clock(SimulationClock(capture + timedelta(minutes=5))):
            persist_price_bars(
                session,
                [first],
                mapping,
                observed_at=capture - timedelta(minutes=1),
            )
        session.expire(row)
        assert (row.close, row.volume, row.created_at.replace(tzinfo=UTC)) == (
            incoming.close,
            incoming.volume,
            capture,
        )
        # Repeated identical responses do not churn the generation's availability clock.
        with use_clock(SimulationClock(capture + timedelta(minutes=10))):
            persist_price_bars(session, [incoming], mapping)
        session.expire(row)
        assert row.created_at.replace(tzinfo=UTC) == capture
    session.expire(frozen)
    assert frozen.features == {"price_bar_id": str(identity), "price": "20", "volume": 100}
    assert frozen.source_timestamps == {"price_capture": first_capture.isoformat()}


def test_daily_cache_future_stored_capture_cannot_be_repaired_by_older_response(session):
    security = setup_security(session, "CLOCK_FUTURE")
    now = CURRENT.replace(hour=22)
    row = PriceBar(
        security_id=security.id,
        timestamp=CURRENT,
        created_at=now + timedelta(hours=1),
        open=20,
        high=20,
        low=20,
        close=20,
        volume=100,
        feed="sip",
        delay_seconds=900,
    )
    session.add(row)
    session.flush()
    with use_clock(SimulationClock(now)):
        persist_price_bars(
            session,
            [_bar(security.ticker, CURRENT, "19", "sip")],
            {security.ticker: security},
        )
    session.expire(row)
    assert row.close == 20 and row.created_at.replace(tzinfo=UTC) == now + timedelta(hours=1)


def test_completed_eligibility_repairs_market_cap_from_existing_share_action_sources(session):
    from quant_research.db.models import FundamentalSnapshot
    from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
    from quant_research.services.fundamentals import refresh_cached_market_caps
    from tests.share_basis_support import share_basis_metrics

    security = setup_security(session, "CLOCK_CAP")
    security.eligibility_price = Decimal("19.01")
    security.eligibility_price_as_of = security.liquidity_as_of = CURRENT
    security.liquidity_feed = "sip"
    security.market_cap = Decimal("1901000000")
    security.market_cap_as_of = CURRENT
    source = share_basis_metrics(INTRADAY)
    source["share_count_quality"] = {"status": "ok"}
    fundamental = FundamentalSnapshot(
        security_id=security.id,
        as_of=INTRADAY,
        fiscal_period="Q2",
        metrics=source,
        source_document_ids=[source["current_shares"]["accession"]],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    session.add(fundamental)
    session.flush()
    coverage = source["share_actions_coverage"] | {
        "source_reference": "alpaca_corporate_actions/aa/" + "a" * 64 + "-ledger"
    }
    with use_clock(SimulationClock(INTRADAY)):
        assert (
            refresh_universe_liquidity_from_market_bars(
                session, {security.ticker: security}, bars(security.ticker), feed="sip"
            )
            == 1
        )
        assert (
            refresh_cached_market_caps(
                session, [security], as_of=INTRADAY, action_coverage=coverage, actions_by_symbol={}
            )
            == 1
        )
    assert security.market_cap == Decimal("1863000000")
    assert security.market_cap_as_of.replace(tzinfo=UTC) == COMPLETED
    assert fundamental.id.hex in security.market_cap_source


def test_market_feature_context_uses_decision_clock_not_daily_price_bucket(session):
    from quant_research.services.market_features import _load_candidate_market_contexts
    from tests.trade_ready_support import _finding, _workflow

    security = setup_security(session, "CLOCK_FEATURE")
    with use_clock(SimulationClock(INTRADAY)):
        persist_price_bars(
            session,
            [_bar(security.ticker, CURRENT, "19.01", "sip"), *bars(security.ticker)],
            {security.ticker: security},
        )
        candidate = _workflow(session).record_finding(
            _finding(security, DetectorMaturity.EXPERIMENTAL)
        )
        contexts, _ = _load_candidate_market_contexts(session, [candidate])
    context = contexts[candidate.id]
    assert context.observed_at == INTRADAY
    assert context.reverse_inputs.price[0] == Decimal("18.63")
    assert context.reverse_inputs.price[1].replace(tzinfo=UTC) == COMPLETED
    assert security.market_data_as_of.replace(tzinfo=UTC) == CURRENT


def test_preferred_partial_cannot_hide_completed_same_session_backup(session):
    from quant_research.services.market_data import reconcile_security_prices_from_bars

    security = setup_security(session, "CLOCK_SOURCE_CHOICE")
    for feed, capture, value in (
        ("sip", COMPLETED.replace(hour=17), "99"),
        ("databento_equs_summary_1d", COMPLETED.replace(hour=21), "18.63"),
    ):
        session.add(
            PriceBar(
                security_id=security.id,
                timestamp=COMPLETED,
                created_at=capture,
                feed=feed,
                delay_seconds=900,
                open=value,
                high=value,
                low=value,
                close=value,
                volume=1_000_000,
            )
        )
    session.flush()
    with use_clock(SimulationClock(INTRADAY)):
        selected = preload_reverse_expectations_inputs(
            session, [(security, INTRADAY)], maturity=DetectorMaturity.EXPERIMENTAL
        )[0]
        assert selected.price[0] == Decimal("18.63")
        receipt = reconcile_security_prices_from_bars(session, {security.ticker: security})
    assert receipt.updated == 1 and security.last_price == Decimal("18.63")


def test_non_session_dates_never_count_toward_twenty_sessions(session):
    security = setup_security(session, "CLOCK_CLOSED")
    data = bars(security.ticker)[:-1]
    data.append(_bar(security.ticker, datetime(2026, 10, 11, 4, tzinfo=UTC), "99", "sip"))
    with use_clock(SimulationClock(INTRADAY)):
        assert (
            refresh_universe_liquidity_from_market_bars(
                session, {security.ticker: security}, data, feed="sip"
            )
            == 0
        )
    assert security.eligibility_price is None
