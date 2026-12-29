"""The pass's market-wide action ledger renews unchanged fundamentals' share coverage."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import monotonic
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from quant_research.clock import utc_datetime
from quant_research.db.models import (
    CapitalStructureSnapshot,
    FundamentalSnapshot,
    PortfolioPosition,
    PortfolioSnapshot,
    Security,
    TradeIntentInvalidation,
)
from quant_research.orchestration.source_assets import pending_fundamental_securities
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.share_basis import reconcile_share_basis
from quant_research.services import fundamentals as service
from quant_research.services.fundamentals import (
    SHARE_ACTIONS_RENEWAL,
    build_capital_structure,
    capital_inputs_are_compatible,
    current_capital_bridge,
    fundamental_decision_metrics,
    latest_fundamental_snapshot,
    listed_share_count,
    persist_fundamentals,
    reconcile_stale_capital_structures,
    roll_forward_share_action_coverage,
)
from quant_research.services.market_calendar import (
    AFTER_CLOSE_REFRESH_TIME,
    NEW_YORK,
    latest_completed_us_equity_session,
)
from tests.share_basis_support import ledger_action, market_ledger
from tests.test_filing_inventory_renewal import inventory as inventory
from tests.test_filing_inventory_renewal import inventory_clock as inventory_clock
from tests.test_filing_inventory_renewal import renew
from tests.test_share_action_reuse import OBSERVED, PRICE_AT, _reuse, _seed
from tests.test_share_action_reuse import database as database


def _fundamentals(security, at, coverage, *, price_at):
    """Latest SEC-written facts whose share basis reconciled at an earlier close."""
    fact = {
        "value": "100000000",
        "unit": "shares",
        "end": (price_at.date() - timedelta(days=60)).isoformat(),
        "filed": (price_at.date() - timedelta(days=30)).isoformat(),
        "accession": "0000123456-26-000001",
    }
    basis = reconcile_share_basis(fact, coverage, price_as_of=price_at, as_of=at)
    assert basis["status"] == "ok"
    return FundamentalSnapshot(
        security_id=security.id,
        as_of=at,
        fiscal_period="latest_available",
        metrics={
            "current_shares": fact,
            "share_count_quality": {"status": "ok"},
            "cash": {"value": "100", "unit": "USD"},
            "debt_total": {"value": "10", "unit": "USD"},
            "current_capital_reconciliation": {
                "status": "supported",
                "component_status": {
                    "cash": "supported",
                    "debt_total": "supported",
                    "current_shares": "supported",
                },
            },
            "share_actions_coverage": coverage,
            "share_basis": basis,
        },
        source_document_ids=["companyfacts_sha256:" + "c" * 64, "0000123456-26-000001"],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )


def _setup(
    session, *, price_at=None, gap_days=2, old_actions=(), security=None, extra_metrics=None
):
    """Coverage and capital that reconciled ``gap_days`` before the current close."""
    security = security or session.scalar(select(Security).where(Security.ticker == "TEST"))
    price_at = price_at or security.eligibility_price_as_of
    old_price = price_at - timedelta(days=gap_days)
    old_at = old_price + timedelta(hours=1)
    old_end = old_price.date()
    old_ledger = market_ledger(old_end - timedelta(days=730), old_end, old_at, digest="a" * 64)
    coverage = old_ledger | {
        "actions": [action(old_ledger) for action in old_actions],
    }
    old = _fundamentals(security, old_at, coverage, price_at=old_price)
    if extra_metrics is not None:
        old.metrics = old.metrics | extra_metrics(security, old_at)
    session.add(old)
    session.flush()
    security.eligibility_price_as_of = security.market_data_as_of = old_price
    capital = build_capital_structure(session, security, old, old_at)
    assert capital is not None
    security.eligibility_price_as_of = security.market_data_as_of = price_at
    session.commit()
    return SimpleNamespace(
        security=security,
        old=old,
        old_metrics=deepcopy(old.metrics),
        capital=capital,
        price_at=price_at,
    )


def _roll(session, security, *, end, observed, as_of=None, actions=(), **kwargs):
    ledger = market_ledger(end - timedelta(days=730), end, observed)
    rows = [action(ledger) for action in actions]
    return roll_forward_share_action_coverage(
        session,
        security if isinstance(security, list) else [security],
        as_of=as_of or observed,
        action_coverage=ledger,
        actions_by_symbol={"TEST": rows} if rows else {},
        **kwargs,
    )


def _now():
    # The fixture prices at the latest completed session, so "now" is that session:
    # a weekend between it and the wall clock would otherwise age the base facts past the limit.
    # It is the minute the session became the latest one, which the wall clock has always
    # passed; production code reads the real clock and refuses a later observation.
    session = latest_completed_us_equity_session()
    return datetime.combine(session, AFTER_CLOSE_REFRESH_TIME, tzinfo=NEW_YORK).astimezone(UTC)


def _count(session, model):
    return session.scalar(select(func.count()).select_from(model))


@pytest.fixture
def changes(monkeypatch):
    seen = []
    record = service._record_decision_input_change
    monkeypatch.setattr(
        service,
        "_record_decision_input_change",
        lambda session, **kwargs: seen.append(kwargs["reason"]) or record(session, **kwargs),
    )
    return seen


def test_clean_ledger_appends_one_renewal_and_restores_every_share_basis_reader(session, changes):
    case = _setup(session)
    security, old, capital = case.security, case.old, case.capital
    # The status quo: the latest coverage ends before the close, so current capital refuses.
    assert current_capital_bridge(capital, security, old) is None
    now = _now()
    result = _roll(session, security, end=now.date(), observed=now)
    assert result == {
        "status": "completed",
        "checked": 1,
        "current": 0,
        "written": 1,
        "skipped": {},
    }
    renewal = latest_fundamental_snapshot(session, security.id)
    assert renewal is not None and renewal.id != old.id
    assert session.get(FundamentalSnapshot, old.id).metrics == case.old_metrics
    assert renewal.metrics[SHARE_ACTIONS_RENEWAL] == {
        "contract": "share-actions-renewal.v1",
        "base_fundamental_snapshot_id": str(old.id),
        "base_as_of": utc_datetime(old.as_of).isoformat(),
        "previous_fundamental_snapshot_id": str(old.id),
        "source_reference": renewal.metrics["share_actions_coverage"]["source_reference"],
    }
    assert {
        key: value
        for key, value in renewal.metrics.items()
        if key not in {"share_actions_coverage", "share_basis", SHARE_ACTIONS_RENEWAL}
    } == {
        key: value
        for key, value in case.old_metrics.items()
        if key not in {"share_actions_coverage", "share_basis"}
    }
    assert renewal.metrics["share_actions_coverage"]["end"] == now.date().isoformat()
    assert (renewal.source_document_ids, renewal.calculation_version) == (
        old.source_document_ids,
        old.calculation_version,
    )
    assert (renewal.period_end, renewal.fiscal_period) == (old.period_end, old.fiscal_period)
    assert fundamental_decision_metrics(renewal.metrics) == fundamental_decision_metrics(
        case.old_metrics
    )
    basis = renewal.metrics["share_basis"]
    assert basis["status"] == "ok"
    assert basis["price_as_of"] == case.price_at.isoformat()
    # The existing capital row stays compatible and is not rebuilt.
    assert capital_inputs_are_compatible(capital, renewal)
    assert current_capital_bridge(capital, security, renewal) is not None
    stale = reconcile_stale_capital_structures(session, [security], as_of=_now())
    assert (stale["checked"], stale["current"], stale["rebuilt"]) == (1, 1, 0)
    assert _count(session, CapitalStructureSnapshot) == 1
    # The reverse-expectations scan's share-basis check at the eligibility close.
    scan_basis = reconcile_share_basis(
        renewal.metrics["current_shares"],
        renewal.metrics["share_actions_coverage"],
        price_as_of=security.eligibility_price_as_of,
        as_of=_now(),
    )
    assert scan_basis["status"] == "ok"
    assert listed_share_count(security, Decimal(scan_basis["shares"])) == capital.current_shares
    assert changes == []
    assert _count(session, TradeIntentInvalidation) == 0


@pytest.mark.parametrize(
    "split,reason",
    [
        # A split inside the coverage gap changes the factor: only the full refresh may apply it.
        ({"days_before_close": 1}, "share_basis_changed"),
        # A split between the share period end and the filing remains unprovable.
        ({"days_before_close": 45}, "new_share_basis_ambiguous_filing_split_basis"),
    ],
)
def test_split_in_new_ledger_never_renews(session, changes, split, reason):
    case = _setup(session)
    close = case.price_at.date()
    effective = close - timedelta(days=split["days_before_close"])
    now = _now()
    result = _roll(
        session,
        case.security,
        end=now.date(),
        observed=now,
        actions=[
            lambda ledger: ledger_action(
                ledger,
                "split-1",
                "forward_splits",
                process=close - timedelta(days=1),
                effective=effective,
                new_rate="2",
                old_rate="1",
            )
        ],
    )
    assert (result["written"], result["skipped"]) == (0, {reason: 1})
    latest = latest_fundamental_snapshot(session, case.security.id)
    assert latest.id == case.old.id
    assert current_capital_bridge(case.capital, case.security, latest) is None
    assert changes == []


@pytest.mark.parametrize("change", ["new_dividend", "aged_out", "carried_currency"])
def test_action_set_must_be_unchanged_and_carries_currency_proof(session, change):
    close = datetime.now(UTC).date()
    proof = {"contract": "sec-dividend-currency.v1", "status": "resolved", "currency": "USD"}

    def dividend(ledger, *, process, **fields):
        return ledger_action(
            ledger, f"dividend-{process}", "cash_dividends", process=process, cash="0.25", **fields
        )

    old_actions = []
    new_actions = []
    if change == "aged_out":
        # The first day of the old 730-day window precedes the new window.
        old_actions.append(
            lambda ledger: dividend(ledger, process=date.fromisoformat(ledger["start"]))
        )
    elif change == "carried_currency":
        kept = close - timedelta(days=100)
        old_actions.append(
            lambda ledger: dividend(ledger, process=kept) | {"currency_resolution": proof}
        )
        new_actions.append(lambda ledger: dividend(ledger, process=kept))
    else:
        new_actions.append(lambda ledger: dividend(ledger, process=close - timedelta(days=1)))
    case = _setup(session, old_actions=old_actions)
    now = _now()
    result = _roll(session, case.security, end=now.date(), observed=now, actions=new_actions)
    latest = latest_fundamental_snapshot(session, case.security.id)
    if change == "carried_currency":
        assert (result["written"], result["skipped"]) == (1, {})
        (action,) = latest.metrics["share_actions_coverage"]["actions"]
        assert action["currency_resolution"] == proof
        assert action["source_reference"].startswith(
            latest.metrics["share_actions_coverage"]["source_reference"]
        )
    else:
        assert (result["written"], result["skipped"]) == (0, {"share_actions_changed": 1})
        assert latest.id == case.old.id


def test_point_in_time_cutoffs_and_future_ledger(session):
    case = _setup(session)
    now = _now()
    future = _roll(
        session, case.security, end=now.date(), observed=now + timedelta(hours=1), as_of=now
    )
    assert future["status"] == "ledger_invalid" and future["written"] == 0
    assert _count(session, FundamentalSnapshot) == 1
    assert _roll(session, case.security, end=now.date(), observed=now)["written"] == 1
    before = now - timedelta(seconds=1)
    assert latest_fundamental_snapshot(session, case.security.id, as_of=before).id == case.old.id
    assert latest_fundamental_snapshot(session, case.security.id, as_of=now).id != case.old.id


@pytest.mark.parametrize(
    "change",
    [
        {"contract": "share-actions.v0"},
        {"complete": False},
        {"coverage_scope": "symbol_query"},
        {"availability_basis": "historical_public_source"},
        {"source_reference": "fixture:complete-action-ledger"},
    ],
)
def test_ledger_receipt_must_be_the_complete_observed_market_original(session, change):
    case = _setup(session)
    now = _now()
    ledger = market_ledger(now.date() - timedelta(days=730), now.date(), now) | change
    result = roll_forward_share_action_coverage(
        session, [case.security], as_of=now, action_coverage=ledger, actions_by_symbol={}
    )
    assert result["status"] == "ledger_invalid"
    assert _count(session, FundamentalSnapshot) == 1


def test_renewal_is_idempotent_and_only_written_when_the_close_advances(session, changes):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    close = security.eligibility_price_as_of - timedelta(days=6)
    case = _setup(session, price_at=close)
    first_end = close.date() + timedelta(days=1)
    first_at = close + timedelta(days=1, hours=1)
    assert _roll(session, security, end=first_end, observed=first_at)["written"] == 1
    again = _roll(session, security, end=first_end, observed=first_at)
    assert (again["written"], again["current"]) == (0, 1)
    # A later ledger without a later close is not needed: snapshot identity stays stable.
    later = _roll(
        session,
        security,
        end=first_end + timedelta(days=1),
        observed=first_at + timedelta(days=1),
    )
    assert (later["written"], later["current"]) == (0, 1)
    assert _count(session, FundamentalSnapshot) == 2
    # The next close renews again, chained to the same SEC-written base.
    security.eligibility_price_as_of = security.market_data_as_of = close + timedelta(days=2)
    chained = _roll(
        session,
        security,
        end=first_end + timedelta(days=2),
        observed=first_at + timedelta(days=2),
    )
    assert chained["written"] == 1
    latest = latest_fundamental_snapshot(session, security.id)
    assert latest.metrics[SHARE_ACTIONS_RENEWAL]["base_fundamental_snapshot_id"] == str(case.old.id)
    assert latest.metrics[SHARE_ACTIONS_RENEWAL]["previous_fundamental_snapshot_id"] != str(
        case.old.id
    )
    assert latest.metrics[SHARE_ACTIONS_RENEWAL]["base_as_of"] == (
        utc_datetime(case.old.as_of).isoformat()
    )
    # Carried SEC facts are re-proved at the renewal's as_of; past the bound, SEC must refresh.
    security.eligibility_price_as_of = security.market_data_as_of = close + timedelta(days=4)
    aged = _roll(
        session,
        security,
        end=first_end + timedelta(days=4),
        observed=first_at + timedelta(days=4),
    )
    assert (aged["written"], aged["skipped"]) == (0, {"base_sec_facts_too_old": 1})
    assert changes == []


def test_deadline_stops_before_any_write(session):
    case = _setup(session)
    now = _now()
    result = _roll(session, case.security, end=now.date(), observed=now, deadline=monotonic() - 1)
    assert (result["status"], result["written"]) == ("deadline_reached", 0)
    assert _count(session, FundamentalSnapshot) == 1


def test_deadline_keeps_committed_chunks_and_leaves_the_rest(session, monkeypatch):
    template = session.scalar(select(Security).where(Security.ticker == "TEST"))
    other = Security(
        **{
            column.key: getattr(template, column.key)
            for column in Security.__table__.columns
            if column.key not in {"id", "created_at", "ticker", "cik"}
        },
        ticker="TWO",
        cik="0000654321",
    )
    session.add(other)
    session.flush()
    first, second = _setup(session), _setup(session, security=other)
    clock = iter([0.0])
    monkeypatch.setattr(service, "SHARE_ACTIONS_RENEWAL_CHUNK", 1)
    monkeypatch.setattr(service, "monotonic", lambda: next(clock, 10.0))
    now = _now()
    result = _roll(
        session, [first.security, second.security], end=now.date(), observed=now, deadline=5.0
    )
    assert (result["status"], result["checked"], result["written"]) == ("deadline_reached", 1, 1)
    session.expire_all()
    assert _count(session, FundamentalSnapshot) == 3


def test_renewal_rows_stay_queued_and_a_real_refresh_appends_an_unmarked_row(session, changes):
    from tests.test_share_basis import _companyfacts

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    close = security.eligibility_price_as_of
    old_price = close - timedelta(days=2)
    old_at = old_price + timedelta(hours=1)
    old_ledger = market_ledger(old_price.date() - timedelta(days=730), old_price.date(), old_at)
    security.eligibility_price_as_of = security.market_data_as_of = old_price
    first = persist_fundamentals(
        session,
        security,
        _companyfacts(),
        old_at,
        share_actions_coverage=old_ledger | {"actions": []},
    )
    assert first.metrics["share_basis"]["status"] == "ok"
    security.eligibility_price_as_of = security.market_data_as_of = close
    session.commit()
    now = _now()
    ledger = market_ledger(now.date() - timedelta(days=730), now.date(), now)
    result = roll_forward_share_action_coverage(
        session, [security], as_of=now, action_coverage=ledger, actions_by_symbol={}
    )
    assert result["written"] == 1
    renewal = latest_fundamental_snapshot(session, security.id)
    assert SHARE_ACTIONS_RENEWAL in renewal.metrics
    assert pending_fundamental_securities(session, [security], today=now.date()) == [security]
    refreshed_at = now + timedelta(minutes=1)
    refreshed = persist_fundamentals(
        session,
        security,
        _companyfacts(),
        refreshed_at,
        share_actions_coverage=ledger | {"actions": []},
    )
    assert refreshed.id not in {first.id, renewal.id}
    assert SHARE_ACTIONS_RENEWAL not in refreshed.metrics
    assert fundamental_decision_metrics(refreshed.metrics) == fundamental_decision_metrics(
        renewal.metrics
    )
    assert changes == []
    session.commit()
    assert pending_fundamental_securities(session, [security], today=now.date()) == []
    retry = persist_fundamentals(
        session,
        security,
        _companyfacts(),
        now + timedelta(minutes=2),
        share_actions_coverage=ledger | {"actions": []},
    )
    assert retry.id == refreshed.id


@pytest.mark.parametrize("marked", [False, True])
def test_marked_base_takes_the_full_filing_inventory_path(session, inventory, marked):
    fund = inventory.fund
    renewal = {SHARE_ACTIONS_RENEWAL: {"base_fundamental_snapshot_id": str(fund.id)}}
    copy = FundamentalSnapshot(
        security_id=fund.security_id,
        as_of=fund.as_of + timedelta(seconds=1),
        fiscal_period=fund.fiscal_period,
        metrics=fund.metrics | (renewal if marked else {}),
        source_document_ids=fund.source_document_ids,
        calculation_version=fund.calculation_version,
    )
    session.add(copy)
    session.flush()
    case = SimpleNamespace(**vars(inventory) | {"fund": copy})
    assert (renew(session, case) is None) is marked


def test_held_renewal_still_requires_the_daily_sec_refresh(session):
    from quant_research.services.research_recovery import held_action_coverage_due_ids

    case = _setup(session)
    portfolio = PortfolioSnapshot(
        as_of=_now(),
        nav=Decimal("100"),
        cash=Decimal("90"),
        source_hash="d" * 64,
        source_metadata={"source": "alpaca_paper", "authoritative": True},
    )
    session.add(portfolio)
    session.flush()
    session.add(
        PortfolioPosition(
            portfolio_snapshot_id=portfolio.id,
            security_id=case.security.id,
            quantity=Decimal("1"),
            market_value=Decimal("10"),
        )
    )
    session.commit()
    now = _now()
    assert _roll(session, case.security, end=now.date(), observed=now)["written"] == 1
    assert held_action_coverage_due_ids(session, _now()) == {case.security.id}


def test_retained_market_ledger_still_reuses_a_renewal_receipt(database):
    from quant_research.clock import SimulationClock, use_clock

    state = _seed(database)
    coverage, actions = _reuse(state)
    sibling = Security(
        ticker="QUIET",
        name="No-action fixture",
        cik="0000999999",
        exchange="NYSE",
        security_type="common_stock",
        active_from=state.security.active_from,
        eligibility_price=Decimal("10"),
        eligibility_price_as_of=PRICE_AT,
        last_price=Decimal("10"),
        market_data_as_of=PRICE_AT,
    )
    database.add(sibling)
    database.flush()
    old_price = PRICE_AT - timedelta(days=1)
    old_at = old_price + timedelta(hours=1)
    old_ledger = market_ledger(
        old_price.date() - timedelta(days=730), old_price.date(), old_at, digest="e" * 64
    )
    database.add(_fundamentals(sibling, old_at, old_ledger | {"actions": []}, price_at=old_price))
    database.commit()
    renewed_at = OBSERVED + timedelta(hours=1)
    with use_clock(SimulationClock(renewed_at)):
        result = roll_forward_share_action_coverage(
            database,
            [sibling],
            as_of=renewed_at,
            action_coverage=coverage,
            actions_by_symbol=actions,
        )
    assert result["written"] == 1
    newest = database.scalar(
        select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc()).limit(1)
    )
    assert SHARE_ACTIONS_RENEWAL in newest.metrics
    reads = len(state.store.reads)
    reused = _reuse(state)
    assert reused is not None and len(state.store.reads) == reads + 1
    next_coverage, next_actions = reused
    assert next_coverage["source_reference"] == coverage["source_reference"]
    assert next_coverage["observed_at"] == coverage["observed_at"]
    assert fundamental_decision_metrics(
        {"share_actions_coverage": coverage | {"actions": actions["ZIM"]}}
    ) == fundamental_decision_metrics(
        {"share_actions_coverage": next_coverage | {"actions": next_actions["ZIM"]}}
    )


def test_renewal_carries_the_base_filing_coverage_cutoff(session, changes):
    from quant_research.db.models import FilingCoverageObservation
    from quant_research.services.filing_coverage import (
        coverage_cutoff,
        filing_coverage_observation,
        persist_filing_coverage,
    )
    from quant_research.services.sec_filing_evidence import issuer_filing_manifest_hash

    def manifest_at(at, base=None):
        value = (base or {}) | {"cutoff": at.isoformat()}
        value["manifest_hash"] = issuer_filing_manifest_hash(value)
        return value

    def with_manifest(security, at):
        return {
            "sec_filing_evidence_manifest": manifest_at(
                at,
                {
                    "schema_version": "sec-issuer-filing-manifest.v2",
                    "issuer_cik": security.cik,
                    "issuer_security_id": str(security.id),
                    "complete": True,
                    "window_start": (at - timedelta(days=30)).isoformat(),
                    "listed_accessions": ["0000123456-26-000001"],
                    "documents": [],
                },
            )
        }

    case = _setup(session, extra_metrics=with_manifest)
    manifest = case.old.metrics["sec_filing_evidence_manifest"]
    renewed_at = utc_datetime(case.old.as_of) + timedelta(hours=20)
    # The base's later equivalent renewal is the issuer's current coverage, as for DEC.
    assert persist_filing_coverage(session, case.old, manifest_at(renewed_at, manifest), renewed_at)
    session.commit()
    now = _now()
    assert _roll(session, case.security, end=now.date(), observed=now)["written"] == 1
    renewal = latest_fundamental_snapshot(session, case.security.id)
    assert renewal.id != case.old.id
    assert renewal.metrics["sec_filing_evidence_manifest"] == manifest
    assert coverage_cutoff(renewal, _now()) == renewed_at
    carried = filing_coverage_observation(renewal, _now(), use_cache=False)
    assert carried["fundamental_snapshot_id"] == str(renewal.id)
    assert carried["observed_at"] == utc_datetime(renewal.as_of).isoformat()
    assert _count(session, FilingCoverageObservation) == 2
    assert changes == []
