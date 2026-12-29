"""An unchanged SEC inventory renews across UTC days without repeating normalization.

The successor row carries the last full normalization's facts only while no source date
the normalizer compares with its cutoff moves across the elapsed days, within the reuse age
measured from that normalization, and never changes a decision metric.
"""

import json
import re
import sys
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import set_committed_value

from quant_research.db.models import (
    Document,
    FilingCoverageObservation,
    FundamentalSnapshot,
    TradeIntentInvalidation,
)
from quant_research.services import filing_inventory_renewal as renewal_module
from quant_research.services import fundamentals as service
from quant_research.services.filing_inventory_renewal import (
    _companyfacts_date_crossing,
    _context_date_pattern,
    _text_date_pattern,
    persist_inventory_renewal,
    unchanged_filing_inventory,
)
from quant_research.services.fundamentals import (
    SEC_INVENTORY_RENEWAL,
    SHARE_ACTIONS_RENEWAL,
    fundamental_decision_metrics,
    is_share_actions_renewal,
    latest_fundamental_snapshot,
    roll_forward_share_action_coverage,
)
from tests.share_basis_support import ledger_action
from tests.test_filing_inventory_renewal import inventory as inventory
from tests.test_filing_inventory_renewal import inventory_clock as inventory_clock
from tests.test_filing_inventory_renewal import refresh as refresh

US_GAAP = {"contract": "sec-financial-framework.v1", "status": "selected", "framework": "us-gaap"}
COPIED = {"share_actions_coverage", "share_basis", "sec_filing_evidence_manifest"}


def _facts_digest(companyfacts):
    body = json.dumps(companyfacts, sort_keys=True, separators=(",", ":")).encode()
    return "companyfacts_sha256:" + sha256(body).hexdigest()


def _ledger(case, at, *, digest="b", actions=()):
    """The pass's complete market-wide ledger observed shortly before ``at``."""
    start, end = case.action["start"], at.date().isoformat()
    ledger = {k: v for k, v in case.action.items() if k != "actions"} | {
        "observed_at": (at - timedelta(hours=1)).isoformat(),
        "end": end,
        "source_reference": f"alpaca_corporate_actions/{digest * 2}/{digest * 64}-{start}:{end}",
    }
    return ledger | {"actions": [action(ledger) for action in actions]}


def _close(case, at):
    """The security's eligibility and market prices move to the session before ``at``."""
    case.security.eligibility_price_as_of = at - timedelta(hours=2)
    case.security.market_data_as_of = at - timedelta(hours=2)


def _renew(session, case, base, at, ledger, *, companyfacts=None, refusal=None):
    return unchanged_filing_inventory(
        session,
        case.store,
        case.security,
        base,
        {} if companyfacts is None else companyfacts,
        case.submissions,
        ledger,
        at,
        refusal=refusal,
    )


def _set(snapshot, **values):
    """Adjust a flushed append-only fixture row in memory, as the readers under test see it."""
    for key, value in values.items():
        set_committed_value(snapshot, key, value)


def _carried(metrics):
    return {k: v for k, v in metrics.items() if k not in COPIED | {SEC_INVENTORY_RENEWAL}}


@pytest.fixture
def cross(session, inventory):
    """The inventory fixture as a full US-GAAP normalization written at ``case.at``."""
    case = inventory
    _set(case.fund, metrics=case.fund.metrics | {"financial_reporting_framework": US_GAAP})
    return case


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


def _next_day_clock(monkeypatch, module, days=1):
    """Shift ``module``'s wall clock past the fixture clock, as a later pass would see it."""
    shifted = sys.modules["tests.test_filing_inventory_renewal"].datetime

    class Later(shifted):
        @classmethod
        def now(cls, tz=None):
            return shifted.now(tz) + timedelta(days=days, minutes=1)

    monkeypatch.setattr(module, "datetime", Later)


def test_next_day_inventory_appends_a_successor_without_changing_decisions(
    session, cross, changes, monkeypatch
):
    from quant_research.orchestration import source_assets
    from quant_research.orchestration.source_assets import pending_fundamental_securities

    case = cross
    before = dict(case.fund.metrics)
    at = case.at + timedelta(days=1)
    _close(case, at)
    ledger = _ledger(case, at)
    _next_day_clock(monkeypatch, source_assets)
    assert pending_fundamental_securities(session, [case.security], today=at.date()) == [
        case.security
    ]
    refusal = []
    result = _renew(session, case, case.fund, at, ledger, refusal=refusal)
    assert result is not None, refusal
    manifest = result[0]
    assert manifest["cutoff"] == at.isoformat()
    successor = persist_inventory_renewal(session, case.security, case.fund, manifest, ledger, at)
    session.flush()
    assert successor.id != case.fund.id and successor.as_of == at
    assert case.fund.metrics == before
    assert _carried(successor.metrics) == _carried(before)
    assert successor.metrics["sec_filing_evidence_manifest"] == manifest
    assert successor.metrics["share_actions_coverage"]["end"] == at.date().isoformat()
    assert successor.metrics["share_basis"]["status"] == "ok"
    assert successor.metrics["share_basis"]["price_as_of"] == (
        case.security.eligibility_price_as_of.isoformat()
    )
    assert successor.metrics[SEC_INVENTORY_RENEWAL] == {
        "contract": "sec-inventory-renewal.v1",
        "base_fundamental_snapshot_id": str(case.fund.id),
        "base_as_of": case.fund.as_of.replace(tzinfo=UTC).isoformat(),
        "authority_fundamental_snapshot_id": str(case.fund.id),
        "previous_fundamental_snapshot_id": str(case.fund.id),
    }
    assert (successor.source_document_ids, successor.calculation_version) == (
        case.fund.source_document_ids,
        case.fund.calculation_version,
    )
    assert not is_share_actions_renewal(successor)
    assert fundamental_decision_metrics(successor.metrics) == fundamental_decision_metrics(before)
    # A real SEC inventory check: the refresh queue counts it as today's refresh.
    assert pending_fundamental_securities(session, [case.security], today=at.date()) == []
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 0
    assert changes == []
    assert session.scalar(select(func.count()).select_from(TradeIntentInvalidation)) == 0
    # The same receipt later that day renews the successor's coverage in place.
    later = at + timedelta(hours=1)
    again = _renew(session, case, successor, later, ledger)
    assert again is not None
    assert (
        persist_inventory_renewal(session, case.security, successor, again[0], ledger, later)
        is successor
    )
    assert session.scalar(select(func.count()).select_from(FilingCoverageObservation)) == 1


def test_same_day_renewal_keeps_a_stored_dividend_currency_proof(session, cross):
    """The provider ledger never repeats the SEC currency proof, so it is not a change."""
    from quant_research.processing.share_basis import reconcile_share_basis

    case = cross
    dividend = [
        lambda row: (
            ledger_action(
                row, "old-dividend", "cash_dividends", process=case.at.date() - timedelta(days=30)
            )
            | {"cash": "0.5"}
        )
    ]
    stored = _ledger(case, case.at, actions=dividend)
    stored["actions"][0]["currency_resolution"] = {"status": "resolved", "currency": "USD"}
    basis = reconcile_share_basis(
        case.fund.metrics["current_shares"],
        stored,
        price_as_of=case.security.eligibility_price_as_of,
        as_of=case.at,
    )
    assert basis["status"] == "ok"
    _set(
        case.fund,
        metrics=case.fund.metrics | {"share_actions_coverage": stored, "share_basis": basis},
    )
    later = case.at + timedelta(hours=1)
    provider = _ledger(case, later, actions=dividend)
    assert "currency_resolution" not in provider["actions"][0]
    result = _renew(session, case, case.fund, later, provider)
    assert result is not None
    assert (
        persist_inventory_renewal(session, case.security, case.fund, result[0], provider, later)
        is case.fund
    )
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1
    assert case.fund.metrics["share_actions_coverage"]["actions"][0]["currency_resolution"] == {
        "status": "resolved",
        "currency": "USD",
    }


def test_reuse_age_is_measured_from_the_last_full_normalization(session, cross):
    case = cross
    facts_at = case.fund.as_of.replace(tzinfo=UTC)
    base = case.fund
    for days in (1, 3, 5):
        at = facts_at + timedelta(days=days)
        _close(case, at)
        ledger = _ledger(case, at)
        result = _renew(session, case, base, at, ledger)
        assert result is not None, days
        successor = persist_inventory_renewal(session, case.security, base, result[0], ledger, at)
        session.flush()
        marker = successor.metrics[SEC_INVENTORY_RENEWAL]
        assert marker["base_fundamental_snapshot_id"] == str(case.fund.id)
        assert marker["base_as_of"] == facts_at.isoformat()
        assert marker["authority_fundamental_snapshot_id"] == str(base.id)
        base = successor
    at = facts_at + timedelta(days=5, seconds=1)
    _close(case, at)
    refusal = []
    assert _renew(session, case, base, at, _ledger(case, at), refusal=refusal) is None
    assert refusal == ["normalization_older_than_reuse_age"]
    # Never from the full base either.
    refusal = []
    assert _renew(session, case, case.fund, at, _ledger(case, at), refusal=refusal) is None
    assert refusal == ["normalization_older_than_reuse_age"]


def test_changed_inventory_takes_the_full_path_across_days(session, cross):
    case = cross
    at = case.at + timedelta(days=1)
    _close(case, at)
    recent = case.submissions["filings"]["recent"]
    for values in recent.values():
        values.append(values[0])
    recent["accessionNumber"][-1] = "0000123456-26-000002"
    recent["form"][-1] = "8-K"
    recent["acceptanceDateTime"][-1] = (at - timedelta(hours=3)).isoformat()
    assert _renew(session, case, case.fund, at, _ledger(case, at)) is None


@pytest.mark.parametrize(
    "concept, field, offset, reason",
    [
        ("ExampleDisclosure", "end", 1, "companyfacts_end_date_in_window"),
        ("ExampleDisclosure", "filed", 1, "companyfacts_filed_date_in_window"),
        ("ExampleDisclosure", "start", 1, "companyfacts_start_date_in_window"),
        ("ExampleDisclosure", "end", 0, None),
        ("ExampleDisclosure", "end", 2, None),
        ("EntityCommonStockSharesOutstanding", "end", -370, "current_share_count_ages_out"),
        ("EntityCommonStockSharesOutstanding", "end", -365, None),
    ],
)
def test_source_dates_crossing_the_elapsed_days_take_the_full_path(
    session, cross, concept, field, offset, reason
):
    case = cross
    at = case.at + timedelta(days=1)
    _close(case, at)
    day = (case.fund.as_of.date() + timedelta(days=offset)).isoformat()
    row = {"end": "2026-06-30", "filed": "2026-08-01", "val": 1, "form": "10-Q"}
    row = row | {"accn": "0000123456-26-000001", field: day}
    companyfacts = {"facts": {"dei": {concept: {"units": {"pure": [row]}}}}}
    _set(case.fund, source_document_ids=[_facts_digest(companyfacts)])
    refusal = []
    result = _renew(
        session, case, case.fund, at, _ledger(case, at), companyfacts=companyfacts, refusal=refusal
    )
    assert (result is None) is (reason is not None)
    assert refusal == ([reason] if reason else [])


def test_dates_stated_in_source_text_or_contexts_take_the_full_path(session, cross, monkeypatch):
    case = cross
    at = case.at + timedelta(days=1)
    _close(case, at)
    ledger = _ledger(case, at)
    stated = date(2026, 6, 30)
    assert "June 30, 2026" in session.scalar(select(Document)).normalized_text

    def state():
        refusal = []
        return _renew(session, case, case.fund, at, ledger, refusal=refusal), refusal

    result, refusal = state()
    assert result is not None and refusal == []
    # Had the elapsed days included the stated period end, the text would have refused it;
    # the authenticated text, not the stored metrics, is what is scanned.
    real = renewal_module._text_date_pattern
    monkeypatch.setattr(renewal_module, "_text_date_pattern", lambda days: real([stated]))
    assert state() == (None, ["stated_source_date_in_window"])
    monkeypatch.setattr(renewal_module, "_text_date_pattern", real)
    # Inline XBRL contexts are read from every periodic original's bytes, not from its text.
    monkeypatch.setattr(
        renewal_module, "_context_date_pattern", lambda days: re.compile(b"Controlled")
    )
    assert state() == (None, ["context_date_in_window"])


def test_stated_and_context_date_patterns():
    days = [date(2026, 10, 30), date(2026, 10, 31)]
    pattern = _text_date_pattern(days)
    for text in (
        "On October 31, 2026 the merger closed",
        "effective october 30 2026",
        "dated 31 October 2026",
        "as of 2026-10-30.",
        "a debt offering in October 2026 for",  # read as the month's last day
    ):
        assert pattern.search(text), text
    for text in (
        "On October 3, 2026",
        "October 310, 2026",
        "2026-10-301",
        "November 2026",
        "September 30, 2026",
    ):
        assert not pattern.search(text), text
    assert not _text_date_pattern([date(2026, 10, 21)]).search("in October 2026")
    contexts = _context_date_pattern(days)
    assert contexts.search(b"<xbrli:endDate>2026-10-31</xbrli:endDate>")
    assert not contexts.search(b"<xbrli:endDate>2026-10-29</xbrli:endDate>")


def test_companyfacts_date_crossing_window_is_exclusive_of_the_base_day():
    facts = {"facts": {"us-gaap": {"Cash": {"units": {"USD": [{"end": "2026-10-20"}]}}}}}
    assert _companyfacts_date_crossing(facts, date(2026, 10, 20), date(2026, 10, 25)) is None
    assert _companyfacts_date_crossing(facts, date(2026, 10, 19), date(2026, 10, 20)) == (
        "companyfacts_end_date_in_window"
    )
    assert _companyfacts_date_crossing(facts, date(2026, 10, 20), date(2026, 10, 20)) is None
    assert _companyfacts_date_crossing({"facts": []}, date(2026, 1, 1), date(2026, 1, 2)) == (
        "companyfacts_unrecognized"
    )


@pytest.mark.parametrize(
    "change, reason",
    [
        ("ifrs", "not_us_gaap_framework"),
        ("unselected", "not_us_gaap_framework"),
        ("fx", "external_fx_translation"),
        ("dividend", "share_actions_changed"),
        ("split", "share_basis_changed"),
        ("incomplete_ledger", "action_ledger_invalid"),
        ("older_ledger", "action_ledger_older_than_base"),
        ("future_price", "eligibility_price_unavailable"),
    ],
)
def test_time_dependent_or_changed_inputs_take_the_full_path(session, cross, change, reason):
    case = cross
    at = case.at + timedelta(days=1)
    _close(case, at)
    ledger = _ledger(case, at)
    metrics = case.fund.metrics
    if change == "ifrs":
        metrics = metrics | {"financial_reporting_framework": US_GAAP | {"framework": "ifrs-full"}}
    elif change == "unselected":
        metrics = metrics | {"financial_reporting_framework": US_GAAP | {"status": "unresolved"}}
    elif change == "fx":
        metrics = metrics | {"equity_currency_translation": {"rate": "1.1"}}
    elif change == "dividend":
        ledger = _ledger(
            case,
            at,
            actions=[
                lambda row: ledger_action(
                    row, "new-dividend", "cash_dividends", process=at.date(), cash="0.1"
                )
            ],
        )
    elif change == "split":
        effective = at.date() - timedelta(days=1)
        ledger = _ledger(
            case,
            at,
            actions=[
                lambda row: ledger_action(
                    row,
                    "new-split",
                    "forward_splits",
                    process=effective,
                    new_rate="2",
                    old_rate="1",
                )
            ],
        )
    elif change == "incomplete_ledger":
        ledger = ledger | {"complete": False}
    elif change == "older_ledger":
        ledger = ledger | {"end": (case.at.date() - timedelta(days=1)).isoformat()}
    elif change == "future_price":
        case.security.eligibility_price_as_of = at + timedelta(minutes=1)
    _set(case.fund, metrics=metrics)
    refusal = []
    assert _renew(session, case, case.fund, at, ledger, refusal=refusal) is None
    assert refusal == [reason]
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1


def test_share_action_renewals_interoperate_and_keep_the_age_bound(session, cross, changes):
    case = cross
    facts_at = case.fund.as_of.replace(tzinfo=UTC)
    fund_id = case.fund.id

    def roll(at, ledger):
        return roll_forward_share_action_coverage(
            session,
            [case.security],
            as_of=at,
            action_coverage={k: v for k, v in ledger.items() if k != "actions"},
            actions_by_symbol={},
        )

    # The pass first rolls the new close's ledger onto the earlier full normalization ...
    day1 = facts_at + timedelta(days=1)
    _close(case, day1)
    ledger = _ledger(case, day1)
    assert roll(day1 - timedelta(minutes=30), ledger)["written"] == 1
    shared = latest_fundamental_snapshot(session, case.security.id)
    assert is_share_actions_renewal(shared)
    # ... and the unchanged inventory then renews from that row's SEC-written base.
    result = _renew(session, case, shared, day1, ledger)
    assert result is not None
    successor = persist_inventory_renewal(session, case.security, shared, result[0], ledger, day1)
    session.commit()
    assert not is_share_actions_renewal(successor)
    marker = successor.metrics[SEC_INVENTORY_RENEWAL]
    assert marker["base_fundamental_snapshot_id"] == str(fund_id)
    assert marker["authority_fundamental_snapshot_id"] == str(fund_id)
    assert marker["previous_fundamental_snapshot_id"] == str(shared.id)
    assert fundamental_decision_metrics(successor.metrics) == fundamental_decision_metrics(
        shared.metrics
    )
    assert roll(day1 + timedelta(minutes=10), ledger)["written"] == 0  # already current
    # The next close's roll-forward carries the successor and keeps the full base's clock.
    day2 = facts_at + timedelta(days=2)
    _close(case, day2)
    ledger = _ledger(case, day2, digest="c")
    assert roll(day2 - timedelta(minutes=30), ledger)["written"] == 1
    rolled = latest_fundamental_snapshot(session, case.security.id)
    assert rolled.metrics[SHARE_ACTIONS_RENEWAL]["base_fundamental_snapshot_id"] == str(
        successor.id
    )
    assert rolled.metrics[SHARE_ACTIONS_RENEWAL]["base_as_of"] == facts_at.isoformat()
    result = _renew(session, case, rolled, day2, ledger)
    assert result is not None
    second = persist_inventory_renewal(session, case.security, rolled, result[0], ledger, day2)
    session.commit()
    assert second.metrics[SEC_INVENTORY_RENEWAL] == marker | {
        "authority_fundamental_snapshot_id": str(successor.id),
        "previous_fundamental_snapshot_id": str(rolled.id),
    }
    # Past the reuse age neither renewal kind extends the chain.
    day6 = facts_at + timedelta(days=6)
    _close(case, day6)
    ledger = _ledger(case, day6, digest="d")
    assert roll(day6 - timedelta(minutes=30), ledger)["skipped"] == {"base_sec_facts_too_old": 1}
    refusal = []
    assert _renew(session, case, second, day6, ledger, refusal=refusal) is None
    assert refusal == ["normalization_older_than_reuse_age"]
    assert changes == []
    assert session.scalar(select(func.count()).select_from(TradeIntentInvalidation)) == 0


def test_share_renewal_that_is_not_an_exact_copy_has_no_authority(session, cross):
    case = cross
    at = case.at + timedelta(days=1)
    copy = FundamentalSnapshot(
        security_id=case.fund.security_id,
        as_of=case.fund.as_of + timedelta(hours=1),
        fiscal_period=case.fund.fiscal_period,
        metrics=case.fund.metrics
        | {
            "cash": {"value": "1", "unit": "USD"},
            SHARE_ACTIONS_RENEWAL: {
                "base_fundamental_snapshot_id": str(case.fund.id),
                "base_as_of": case.fund.as_of.isoformat(),
            },
        },
        source_document_ids=case.fund.source_document_ids,
        calculation_version=case.fund.calculation_version,
    )
    session.add(copy)
    session.flush()
    _close(case, at)
    assert _renew(session, case, copy, at, _ledger(case, at)) is None


def test_persist_refuses_a_receipt_that_does_not_reproduce(session, cross):
    case = cross
    at = case.at + timedelta(days=1)
    _close(case, at)
    ledger = _ledger(case, at)
    manifest = _renew(session, case, case.fund, at, ledger)[0]
    with pytest.raises(ValueError, match="receipt differs"):
        persist_inventory_renewal(
            session, case.security, case.fund, manifest | {"window_start": "x"}, ledger, at
        )
    with pytest.raises(ValueError, match="successor did not reproduce"):
        persist_inventory_renewal(
            session, case.security, case.fund, manifest, ledger | {"complete": False}, at
        )
    assert session.scalar(select(func.count()).select_from(FundamentalSnapshot)) == 1


def test_next_day_refresh_appends_the_successor_without_normalization(
    session, refresh, cross, monkeypatch
):
    from quant_research.orchestration import fundamental_assets as assets

    case = cross
    at = case.at + timedelta(days=1)
    _close(case, at)
    ledger = _ledger(case, at)
    session.commit()
    _next_day_clock(monkeypatch, assets)

    async def submissions(*args):
        return case.submissions

    async def actions(*args, **kwargs):
        return ledger, {}

    def forbidden(*args, **kwargs):
        raise AssertionError("unchanged sources must not run financial normalization")

    monkeypatch.setattr(assets.SecCompanyFactsSource, "get_submissions", submissions)
    monkeypatch.setattr(assets, "ensure_infrastructure", lambda: case.store)
    monkeypatch.setattr(assets, "fetch_share_action_coverage", actions)
    monkeypatch.setattr(assets, "retained_share_action_coverage", lambda *a, **kw: (ledger, {}))
    monkeypatch.setattr(assets, "persist_fundamentals", forbidden)
    result = refresh.run(
        bounded=True, tags={"contextual/retry_fundamental_security_ids": str(case.security.id)}
    )
    assert result["facts"] == 1, result
    assert result["unchanged_filing_inventory_renewals"] == 1
    assert result["unchanged_filing_inventory_successors"] == 1
    assert result["cross_session_renewal_refusals"] == {}
    latest = latest_fundamental_snapshot(session, case.security.id)
    assert SEC_INVENTORY_RENEWAL in latest.metrics and not is_share_actions_renewal(latest)
    assert latest.metrics[SEC_INVENTORY_RENEWAL]["base_fundamental_snapshot_id"] == str(
        case.fund.id
    )
    assert fundamental_decision_metrics(latest.metrics) == fundamental_decision_metrics(
        case.fund.metrics
    )


def test_a_real_refresh_after_a_successor_appends_an_unmarked_row(session, changes):
    from quant_research.db.models import Security
    from quant_research.services.fundamentals import persist_fundamentals
    from tests.share_basis_support import market_ledger
    from tests.test_share_basis import _companyfacts

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    at = datetime.now(UTC) - timedelta(hours=3)
    security.eligibility_price_as_of = security.market_data_as_of = at - timedelta(hours=1)
    ledger = market_ledger(at.date() - timedelta(days=730), at.date(), at) | {"actions": []}
    first = persist_fundamentals(
        session, security, _companyfacts(), at, share_actions_coverage=ledger
    )
    marker = {"base_fundamental_snapshot_id": str(first.id), "base_as_of": at.isoformat()}
    successor = FundamentalSnapshot(
        security_id=security.id,
        as_of=at + timedelta(hours=1),
        period_end=first.period_end,
        fiscal_period=first.fiscal_period,
        metrics=first.metrics | {SEC_INVENTORY_RENEWAL: marker},
        source_document_ids=first.source_document_ids,
        calculation_version=first.calculation_version,
    )
    session.add(successor)
    session.flush()
    later = at + timedelta(hours=2)
    # Identical inputs would reuse an unmarked row; a marked successor never stands in.
    refreshed = persist_fundamentals(
        session, security, _companyfacts(), later, share_actions_coverage=ledger
    )
    assert refreshed.id not in {first.id, successor.id}
    assert SEC_INVENTORY_RENEWAL not in refreshed.metrics
    assert service.sec_normalization_as_of(refreshed.metrics, refreshed.as_of) == later
    assert fundamental_decision_metrics(refreshed.metrics) == fundamental_decision_metrics(
        successor.metrics
    )
    assert changes == []
    retry = persist_fundamentals(
        session,
        security,
        _companyfacts(),
        later + timedelta(minutes=1),
        share_actions_coverage=ledger,
    )
    assert retry.id == refreshed.id


def test_marker_is_observation_only_metadata():
    metrics = {"cash": {"value": "1"}, SEC_INVENTORY_RENEWAL: {"base_as_of": "x"}}
    assert fundamental_decision_metrics(metrics) == fundamental_decision_metrics(
        {"cash": {"value": "1"}}
    )
    assert service.sec_normalization_as_of(metrics, datetime.now(UTC)) is None
    at = datetime(2026, 10, 1, tzinfo=UTC)
    assert service.sec_normalization_as_of({}, at) == at
    marked = {SEC_INVENTORY_RENEWAL: {"base_as_of": at.isoformat()}}
    assert service.sec_normalization_as_of(marked, at + timedelta(days=2)) == at
