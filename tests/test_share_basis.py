from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from quant_research.adapters.alpaca import AlpacaCorporateAction
from quant_research.db.models import Security
from quant_research.orchestration.definitions import defs
from quant_research.orchestration.fundamental_assets import fetch_share_action_coverage
from quant_research.orchestration.source_assets import pending_fundamental_securities
from quant_research.processing.share_basis import reconcile_share_basis, share_action_symbols
from quant_research.services.fundamentals import (
    build_capital_structure,
    current_capital_bridge,
    persist_fundamentals,
)
from quant_research.storage import MemoryObjectStore
from tests.share_basis_support import share_basis_metrics

AS_OF = datetime(2026, 8, 12, 21, tzinfo=UTC)


@pytest.mark.parametrize("schedule_basis", ["proven", "missing", "ambiguous", "future"])
def test_reverse_forward_schedule_uses_same_split_basis_as_current_shares(
    monkeypatch, schedule_basis
):
    from uuid import uuid4

    from quant_research.db.models import CapitalStructureSnapshot, FundamentalSnapshot
    from quant_research.domain.enums import DetectorMaturity
    from quant_research.services import reverse_expectations_scan as scan
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs

    metrics = share_basis_metrics(AS_OF)
    metrics["share_count_quality"] = {"status": "ok"}
    metrics["share_actions_coverage"]["actions"] = [_split()]
    metrics["operating_cash_flow"] = {"value": "100", "unit": "USD"}
    metrics["capital_expenditure"] = {"value": "20", "unit": "USD"}
    schedule = {
        "value": "110000000",
        "source_document_id": "schedule-accession",
        "basis": "forward_award_and_issuance_schedule",
        "share_basis_date": "2026-07-01",
        "source_published_at": "2026-07-10T12:00:00Z",
    }
    if schedule_basis == "missing":
        del schedule["share_basis_date"]
    elif schedule_basis == "ambiguous":
        schedule["source_published_at"] = AS_OF.isoformat()
    elif schedule_basis == "future":
        schedule["source_published_at"] = "2026-08-13T12:00:00Z"
    metrics["forward_diluted_shares"] = schedule
    fundamentals = FundamentalSnapshot(metrics=metrics, as_of=AS_OF, calculation_version="fixture")
    capital = CapitalStructureSnapshot(
        calculation_version="fixture",
        current_shares=Decimal("200000000"),
        cash=Decimal(0),
        debt=Decimal(0),
        other_senior_claims=Decimal(0),
    )
    selected = ReverseExpectationsInputs(
        fundamentals=fundamentals,
        capital=capital,
        price=(Decimal(10), AS_OF, None),
        maturity=DetectorMaturity.EXPERIMENTAL,
        filing_documents_by_id={},
    )
    monkeypatch.setattr(
        scan,
        "claims_coverage_screen",
        lambda *a, **kw: ({"listed_accessions": ["schedule-accession"]}, False),
    )
    monkeypatch.setattr(scan, "resolved_capex_coverage", lambda *a, **kw: {})
    monkeypatch.setattr(
        scan,
        "_assess_reverse_quality",
        lambda *a, **kw: SimpleNamespace(
            material_transition_cash_unreconciled=False, cash_bridge_unreconciled=False
        ),
    )
    monkeypatch.setattr(scan, "_reverse_evidence", lambda **kw: ())
    monkeypatch.setattr(scan, "_calculated_reverse_finding", lambda *args: args[-1])
    result = scan.build_reverse_expectations_finding(
        None,
        Security(id=uuid4(), ticker="TEST", security_type="common_stock"),
        AS_OF,
        inputs=selected,
    )
    if schedule_basis == "proven":
        assert result.value == Decimal("220000000")
        assert '"factor": "2"' in result.source.location
    else:
        assert result is None


@pytest.mark.parametrize("kind", ["cash_mergers", "stock_mergers"])
def test_share_action_issuer_roles_do_not_hide_acquirer_dilution(kind):
    symbols = share_action_symbols(kind, "ACQUIREE", "ACQUIRER")
    assert "ACQUIREE" in symbols
    assert ("ACQUIRER" in symbols) == (kind == "stock_mergers")
    metrics = share_basis_metrics(AS_OF)
    coverage = metrics["share_actions_coverage"] | {
        "actions": [_split(type=kind)] if "ACQUIRER" in symbols else []
    }
    result = reconcile_share_basis(
        metrics["current_shares"], coverage, price_as_of=AS_OF, as_of=AS_OF
    )
    assert result["status"] == ("unavailable" if kind == "stock_mergers" else "ok")


def _split(**updates):
    return {
        "id": "split-1",
        "type": "forward_splits",
        "effective_date": "2026-08-12",
        "process_date": "2026-08-10",
        "new_rate": "2",
        "old_rate": "1",
        "source_reference": "fixture:action-ledger#split-1",
        "retrieved_at": AS_OF.isoformat(),
    } | updates


@pytest.mark.parametrize(
    ("new", "old", "expected"), [("2", "1", "200000000"), ("1", "10", "10000000")]
)
def test_share_basis_applies_forward_and_reverse_splits_with_source_lineage(new, old, expected):
    metrics = share_basis_metrics(AS_OF)
    coverage = metrics["share_actions_coverage"]
    coverage["actions"] = [_split(new_rate=new, old_rate=old)]
    result = reconcile_share_basis(
        metrics["current_shares"], coverage, price_as_of=AS_OF, as_of=AS_OF
    )
    assert result["status"] == "ok" and Decimal(result["shares"]) == Decimal(expected)
    assert result["reported_shares"] == "100000000"
    assert result["source_accession"] == metrics["current_shares"]["accession"]
    assert result["applied_actions"][0]["source_reference"].endswith("#split-1")


def test_share_basis_uses_effective_date_instead_of_process_or_filing_period_alone():
    metrics = share_basis_metrics(AS_OF)
    fact = metrics["current_shares"]
    coverage = metrics["share_actions_coverage"]
    coverage["actions"] = [_split(type="name_changes")]
    assert reconcile_share_basis(fact, coverage, price_as_of=AS_OF, as_of=AS_OF)["shares"] == (
        "100000000"
    )
    # Announcement/processing before the share fact does not make a later split already reflected.
    coverage["actions"] = [_split(process_date="2026-05-15")]
    assert (
        reconcile_share_basis(fact, coverage, price_as_of=AS_OF, as_of=AS_OF)["shares"]
        == "200000000"
    )
    # A split before the explicitly reported share date is already on the filing's basis.
    coverage["actions"] = [_split(effective_date="2026-05-15", process_date="2026-05-15")]
    assert (
        reconcile_share_basis(fact, coverage, price_as_of=AS_OF, as_of=AS_OF)["shares"]
        == "100000000"
    )
    # Date-only filing contexts cannot prove whether this intervening split is restated.
    coverage["actions"] = [_split(effective_date=fact["filed"], process_date=fact["filed"])]
    assert (
        reconcile_share_basis(fact, coverage, price_as_of=AS_OF, as_of=AS_OF)["reason"]
        == "ambiguous_filing_split_basis"
    )
    coverage["actions"] = [_split(effective_date="2026-08-13", process_date="2026-08-13")]
    assert (
        reconcile_share_basis(fact, coverage, price_as_of=AS_OF, as_of=AS_OF)["shares"]
        == "100000000"
    )
    coverage["actions"] = [_split(process_date="2026-08-13")]
    assert (
        reconcile_share_basis(fact, coverage, price_as_of=AS_OF, as_of=AS_OF)["reason"]
        == "share_action_not_processed_at_decision"
    )


@pytest.mark.parametrize(
    "updates",
    [
        {"old_rate": "0"},
        {"new_rate": "0"},
        {"old_rate": None},
        {"source_reference": ""},
        {"effective_date": None},
        {"process_date": None},
    ],
)
def test_share_basis_fails_closed_for_malformed_source_actions(updates):
    metrics = share_basis_metrics(AS_OF)
    coverage = metrics["share_actions_coverage"] | {"actions": [_split(**updates)]}
    assert (
        reconcile_share_basis(metrics["current_shares"], coverage, price_as_of=AS_OF, as_of=AS_OF)[
            "status"
        ]
        == "unavailable"
    )


@pytest.mark.parametrize(
    "coverage_update",
    [
        None,
        {"complete": False},
        {"end": "2026-08-11"},
        {"source_reference": ""},
        {"observed_at": "2026-08-13T01:00:00Z"},
    ],
)
def test_share_basis_fails_closed_for_missing_incomplete_stale_or_future_coverage(coverage_update):
    metrics = share_basis_metrics(AS_OF)
    coverage = (
        metrics["share_actions_coverage"] | coverage_update if coverage_update is not None else None
    )
    assert (
        reconcile_share_basis(metrics["current_shares"], coverage, price_as_of=AS_OF, as_of=AS_OF)[
            "status"
        ]
        == "unavailable"
    )


def _companyfacts():
    return {
        "facts": {
            "us-gaap": {
                name: {
                    "units": {
                        unit: [
                            {
                                "val": value,
                                "end": "2026-06-30",
                                "filed": "2026-07-10",
                                "accn": "0000123456-26-000001",
                                "fp": "Q2",
                            }
                        ]
                    }
                }
                for name, unit, value in (
                    ("CommonStockSharesOutstanding", "shares", 100000000),
                    ("CashAndCashEquivalentsAtCarryingValue", "USD", 100),
                    ("DebtAndCapitalLeaseObligations", "USD", 200),
                )
            }
        }
    }


@pytest.mark.parametrize("split", [False, True])
def test_preopen_coverage_intraday_bridge_afterclose_refresh_and_exact_retry(
    session, monkeypatch, split
):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    preopen = AS_OF.replace(hour=13)
    prior_close = AS_OF - timedelta(days=1)
    security.eligibility_price_as_of = prior_close
    security.eligibility_price = Decimal(20)
    security.market_data_as_of = prior_close
    security.last_price = Decimal(20)
    # Reuse the source-rich fixture's originals and current capital anchors rather
    # than the older three-scalar feed, which cannot authenticate current capital.
    from tests import test_event_underwriting as event_fixture

    inputs = {}
    original_persist = event_fixture.persist_fundamentals
    original_facts = event_fixture._companyfacts

    def source_facts():
        facts = original_facts()
        shares = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
        shares[0]["end"] = "2026-06-30"
        return facts

    def capture_inputs(*args, **kwargs):
        inputs.update(facts=args[2], source=kwargs)
        return original_persist(*args, **kwargs)

    security.market_data_as_of = preopen - timedelta(minutes=1)
    with monkeypatch.context() as fixture_patch:
        fixture_patch.setattr(event_fixture, "persist_fundamentals", capture_inputs)
        fixture_patch.setattr(event_fixture, "_companyfacts", source_facts)
        fixture_patch.setattr(event_fixture, "utc_now", lambda: preopen - timedelta(minutes=1))
        event_fixture._fundamentals(session, security)
    security.market_data_as_of = prior_close
    source = {
        key: value for key, value in inputs["source"].items() if key != "share_actions_coverage"
    }
    coverage = share_basis_metrics(preopen)["share_actions_coverage"]
    if split:
        coverage["actions"] = [_split(retrieved_at=preopen.isoformat())]
    calls = []
    monkeypatch.setattr(
        "quant_research.services.fundamentals._record_decision_input_change",
        lambda *args, **kwargs: calls.append(kwargs["reason"]),
    )
    first = persist_fundamentals(
        session, security, inputs["facts"], preopen, share_actions_coverage=coverage, **source
    )
    capital = build_capital_structure(session, security, first, preopen)
    assert capital is not None and capital.current_shares == 100000000
    assert first.period_end == date(2026, 6, 30), "coverage end is not a financial reporting period"
    assert pending_fundamental_securities(session, [security], today=preopen.date()) == []
    security.market_data_as_of = AS_OF.replace(hour=15)
    security.last_price = Decimal(10 if split else 20)
    current = current_capital_bridge(capital, security, first)
    assert (current is None) == split
    security.eligibility_price_as_of = AS_OF
    security.eligibility_price = security.last_price
    assert pending_fundamental_securities(session, [security], today=AS_OF.date()) == [security]
    fresh = coverage | {
        "observed_at": AS_OF.isoformat(),
        "source_reference": "fixture:refreshed-ledger",
    }
    if split:
        fresh["actions"] = [_split()]
    afterclose = persist_fundamentals(
        session, security, inputs["facts"], AS_OF, share_actions_coverage=fresh, **source
    )
    new_capital = build_capital_structure(session, security, afterclose, AS_OF)
    assert new_capital is not None
    assert new_capital.current_shares == (200000000 if split else 100000000)
    assert new_capital.market_cap == Decimal(2000000000)
    assert ("fundamental_snapshot_changed" in calls) == split
    retry = persist_fundamentals(
        session,
        security,
        inputs["facts"],
        AS_OF + timedelta(minutes=1),
        share_actions_coverage=fresh | {"observed_at": (AS_OF + timedelta(minutes=1)).isoformat()},
        **source,
    )
    assert retry.id == afterclose.id
    assert first.metrics["current_shares"]["value"] == "100000000"


@pytest.mark.asyncio
async def test_share_action_writer_batches_source_and_retains_complete_empty_coverage():
    requests = []

    async def fetch(start, end):
        requests.append((start, end))
        return []

    store = MemoryObjectStore()
    coverage, by_symbol = await fetch_share_action_coverage(
        SimpleNamespace(get_corporate_actions=fetch),
        store,
        start=date(2024, 1, 1),
        end=date(2026, 8, 12),
    )
    assert len(requests) == 1 and by_symbol == {}
    assert coverage["complete"] is True and coverage["query_date_basis"] == "provider_process_date"
    assert coverage["source_reference"]
    schedule = defs.get_schedule_def("preopen_fundamental_job_schedule")
    assert schedule.cron_schedule == "15 9 * * 1-5"
    assert schedule.execution_timezone == "America/New_York"


@pytest.mark.asyncio
async def test_share_action_writer_retains_cash_currency_and_retrieval_provenance():
    retrieved = datetime(2026, 8, 12, 20, tzinfo=UTC)
    action = AlpacaCorporateAction(
        action_id="cash-action",
        action_type="cash_dividends",
        initiating_symbol="TEST",
        target_symbol=None,
        initiating_cusip=None,
        target_cusip=None,
        declaration_date=None,
        effective_date=date(2026, 8, 10),
        process_date=date(2026, 8, 20),
        payable_date=date(2026, 8, 20),
        retrieved_at=retrieved,
        cash=Decimal("0.25"),
        currency="USD",
        new_rate=None,
        old_rate=None,
        rate=Decimal("0.25"),
    )

    async def fetch(start, end):
        assert start == date(2024, 1, 1) and end == date(2026, 8, 12)
        return [action]

    store = MemoryObjectStore()
    first, by_symbol = await fetch_share_action_coverage(
        SimpleNamespace(get_corporate_actions=fetch),
        store,
        start=date(2024, 1, 1),
        end=date(2026, 8, 12),
    )

    assert by_symbol["TEST"] == [
        {
            "id": "cash-action",
            "type": "cash_dividends",
            "initiating_symbol": "TEST",
            "target_symbol": None,
            "effective_date": "2026-08-10",
            "process_date": "2026-08-20",
            "retrieved_at": "2026-08-12T20:00:00+00:00",
            "payable_date": "2026-08-20",
            "cash": "0.25",
            "currency": "USD",
            "new_rate": None,
            "old_rate": None,
            "rate": "0.25",
            "source_reference": by_symbol["TEST"][0]["source_reference"],
        }
    ]
    from dataclasses import replace

    action = replace(action, retrieved_at=retrieved + timedelta(minutes=10))
    second, refreshed = await fetch_share_action_coverage(
        SimpleNamespace(get_corporate_actions=fetch),
        store,
        start=date(2024, 1, 1),
        end=date(2026, 8, 12),
    )
    assert second["source_reference"] == first["source_reference"]
    assert refreshed["TEST"][0]["retrieved_at"] != by_symbol["TEST"][0]["retrieved_at"]
    assert len(store.objects) == 1
    action = replace(action, cash=Decimal("0.50"))
    changed, _ = await fetch_share_action_coverage(
        SimpleNamespace(get_corporate_actions=fetch),
        store,
        start=date(2024, 1, 1),
        end=date(2026, 8, 12),
    )
    assert changed["source_reference"] != first["source_reference"]
