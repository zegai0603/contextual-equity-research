from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import FundamentalSnapshot, Security, ValuationRun
from quant_research.domain.enums import DetectorMaturity
from quant_research.processing.companyfacts import COMPANYFACTS_CALCULATION_VERSION
from quant_research.processing.financial_metric_payload import typed_metric_payload
from quant_research.processing.noncontrolling_reserve import (
    ANNUALIZED_METHOD,
    NONCONTROLLING_RESERVE_ADJUSTMENT,
    NONCONTROLLING_RESERVE_EXCEEDS_CAPACITY,
    NONCONTROLLING_RESERVE_METHOD,
    NONCONTROLLING_RESERVE_SNAPSHOT_KEY,
    SAME_PERIOD_METHOD,
    noncontrolling_ownership_reserve,
    noncontrolling_reserve_basis,
)
from quant_research.processing.reverse_expectations import reverse_expectations_finding
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.portfolio_risk import (
    evaluate_risk_proposal,
    noncontrolling_reserve_method,
)
from quant_research.services.research_policy import policy_uncertainty_multiplier

PERIOD_END = "2026-06-30"
YTD_START = "2026-01-01"
SCREEN_SECURITY_ID = uuid4()


def _fact(value: object, concept: str, *, start: str | None = None, end: str = PERIOD_END):
    return {
        "value": str(value),
        "unit": "USD",
        "concept": concept,
        "start": start,
        "end": end,
        "filed": "2026-07-30",
        "accession": "0000000000-26-000001",
        "form": "10-Q",
    }


def _metrics(
    *,
    book: object | None = None,
    book_end: str = PERIOD_END,
    redeemable: dict[str, object] | None = None,
    nci_income: object | None = None,
    nci_start: str = YTD_START,
    parent_ytd: object | None = None,
    parent_concept: str = "NetIncomeLoss",
    parent_ltm: object | None = None,
) -> dict[str, Any]:
    observations: dict[str, Any] = {}
    if book is not None:
        observations["noncontrolling_interest_book_equity"] = _fact(
            book, "MinorityInterest", end=book_end
        )
    for key, value in (redeemable or {}).items():
        observations[key] = _fact(value, key)
    metrics: dict[str, Any] = {
        "noncontrolling_ownership": {
            "status": "reported_interests",
            "period_end": PERIOD_END,
            "currency": "USD",
            "observations": observations,
            "income_attribution_observations": (
                [
                    _fact(
                        nci_income,
                        "NetIncomeLossAttributableToNoncontrollingInterest",
                        start=nci_start,
                    ),
                    # A shorter quarter ending on the same date is not the YTD measure.
                    _fact(
                        Decimal(str(nci_income)) / 2,
                        "NetIncomeLossAttributableToNoncontrollingInterest",
                        start="2026-04-01",
                    ),
                ]
                if nci_income is not None
                else []
            ),
        }
    }
    if parent_ytd is not None or parent_ltm is not None:
        metrics["net_income_ltm"] = {
            **_fact(
                parent_ltm if parent_ltm is not None else parent_ytd,
                f"LTM({parent_concept})",
                start="2025-07-01",
            ),
            "components": (
                {"current_ytd": _fact(parent_ytd, parent_concept, start=YTD_START)}
                if parent_ytd is not None
                else {}
            ),
        }
    return metrics


# --- the pure reserve -------------------------------------------------------------------


def test_reserve_takes_the_larger_of_carrying_value_and_earnings_share():
    basis = noncontrolling_reserve_basis(_metrics(book=100, nci_income=10, parent_ytd=90))
    assert basis is not None
    assert basis["earnings_share"]["share"] == "0.1"
    assert basis["earnings_share"]["method"] == SAME_PERIOD_METHOD
    assert basis["earnings_share"]["period_end"] == PERIOD_END
    assert basis["earnings_share"]["period_start"] == YTD_START

    earnings = noncontrolling_ownership_reserve(basis, Decimal(2000))
    assert earnings is not None
    assert Decimal(earnings["value"]) == Decimal(200)
    assert earnings["binding_component"] == "earnings_share_value"
    assert earnings["components"] == {"carrying_value": "100", "earnings_share_value": "200.0"}
    assert earnings["method"] == NONCONTROLLING_RESERVE_METHOD

    carrying = noncontrolling_ownership_reserve(basis, Decimal(500))
    assert carrying is not None
    assert Decimal(carrying["value"]) == Decimal(100)
    assert carrying["binding_component"] == "carrying_value"


def test_consolidated_profit_loss_is_not_double_counted_with_outside_income():
    basis = noncontrolling_reserve_basis(
        _metrics(nci_income=25, parent_ytd=100, parent_concept="ProfitLoss")
    )
    assert basis is not None
    assert Decimal(basis["earnings_share"]["share"]) == Decimal("0.25")
    assert basis["earnings_share"]["parent_net_income"] == "75"


def test_redeemable_interest_counts_once_preferring_fair_value():
    redeemable = {
        "redeemable_noncontrolling_interest_fair_value": 30,
        "redeemable_noncontrolling_interest_book_equity": 20,
        "redeemable_noncontrolling_interest_common_book_equity": 10,
    }
    basis = noncontrolling_reserve_basis(_metrics(book=100, redeemable=redeemable))
    assert basis is not None
    assert basis["carrying_value"] == "130"
    assert [item["observation"] for item in basis["carrying_components"]] == [
        "noncontrolling_interest_book_equity",
        "redeemable_noncontrolling_interest_fair_value",
    ]
    del redeemable["redeemable_noncontrolling_interest_fair_value"]
    basis = noncontrolling_reserve_basis(_metrics(book=100, redeemable=redeemable))
    assert basis is not None and basis["carrying_value"] == "120"


def test_an_explicit_zero_fair_value_does_not_hide_a_current_redeemable_carrying_amount():
    redeemable = {
        "redeemable_noncontrolling_interest_fair_value": 0,
        "redeemable_noncontrolling_interest_book_equity": 500,
    }
    basis = noncontrolling_reserve_basis(_metrics(book=100, redeemable=redeemable))
    assert basis is not None and basis["carrying_value"] == "600"


def test_earnings_share_is_capped_at_the_whole():
    basis = noncontrolling_reserve_basis(_metrics(book=1, nci_income=50, parent_ytd=-10))
    assert basis is not None
    assert Decimal(basis["earnings_share"]["share"]) == Decimal(1)


def test_outside_losses_leave_only_a_current_carrying_value_as_the_bound():
    # Owners absorbing a loss still hold a claim, so a zero share must not reserve nothing.
    basis = noncontrolling_reserve_basis(_metrics(book=30, nci_income=-5, parent_ytd=100))
    assert basis is not None
    assert basis["earnings_share"] is None
    assert basis["earnings_share_unavailable_reason"] == "negative_noncontrolling_net_income"
    reserve = noncontrolling_ownership_reserve(basis, Decimal(10_000))
    assert reserve is not None and reserve["value"] == "30"
    assert noncontrolling_reserve_basis(_metrics(nci_income=-5, parent_ytd=100)) is None


def test_nonpositive_consolidated_income_uses_only_a_current_carrying_value():
    current = noncontrolling_reserve_basis(_metrics(book=50, nci_income=5, parent_ytd=-20))
    assert current is not None
    assert current["earnings_share"] is None
    assert current["earnings_share_unavailable_reason"] == "nonpositive_consolidated_net_income"
    reserve = noncontrolling_ownership_reserve(current, Decimal(10_000))
    assert reserve is not None and reserve["value"] == "50"
    assert reserve["components"]["earnings_share_value"] is None

    historical = _metrics(book=50, book_end="2025-12-31", nci_income=5, parent_ytd=-20)
    assert noncontrolling_reserve_basis(historical) is None
    # Neither a share nor any balance: the existing ownership block stays in force.
    assert noncontrolling_reserve_basis(_metrics(nci_income=5, parent_ytd=-20)) is None
    assert noncontrolling_reserve_basis({"noncontrolling_ownership": {"status": "x"}}) is None


def test_historical_only_carrying_value_still_counts_beside_an_earnings_share():
    basis = noncontrolling_reserve_basis(
        _metrics(book=400, book_end="2025-12-31", nci_income=10, parent_ytd=90)
    )
    assert basis is not None
    assert basis["carrying_value_current"] is False
    reserve = noncontrolling_ownership_reserve(basis, Decimal(1000))
    assert reserve is not None and reserve["value"] == "400"


def test_unmatched_parent_period_annualizes_ytd_outside_income_against_ltm():
    metrics = _metrics(nci_income=181, nci_start="2026-01-01", parent_ltm=3650)
    basis = noncontrolling_reserve_basis(metrics)
    assert basis is not None
    share = basis["earnings_share"]
    assert share["method"] == ANNUALIZED_METHOD
    assert Decimal(share["noncontrolling_net_income"]) == Decimal(365)
    assert Decimal(share["share"]) == Decimal(365) / Decimal(4015)
    assert share["period_start"] == "2025-07-01"


@pytest.mark.parametrize(
    ("name", "market_cap", "capacity", "book", "nci", "parent", "after"),
    [
        # Live-database reference measurements (USD bn); not hard-coded in the model.
        ("DXC", "3.79", "5.69", "0.4396", "11.5", "88.5", "4.60"),
        ("MGM", "11.16", "5.20", "0.85", "22", "78", "1.60"),
        ("TPC", "4.00", "1.91", None, "37", "63", None),
        ("HESM", "8.00", "3.05", None, "45", "55", None),
    ],
)
def test_reference_measurements(name, market_cap, capacity, book, nci, parent, after):
    bn = Decimal(1_000_000_000)
    basis = noncontrolling_reserve_basis(
        _metrics(book=Decimal(book) * bn if book else None, nci_income=nci, parent_ytd=parent)
    )
    consolidated = (Decimal(market_cap) + Decimal(capacity)) * bn
    reserve = noncontrolling_ownership_reserve(basis, consolidated)
    assert reserve is not None
    remaining = (consolidated - Decimal(reserve["value"]) - Decimal(market_cap) * bn) / bn
    if after is None:
        assert remaining < 0, name
    else:
        assert abs(remaining - Decimal(after)) < Decimal("0.02"), name


def test_reference_kodk_uses_carrying_value_without_outside_income():
    basis = noncontrolling_reserve_basis(
        _metrics(
            book=30_000_000,
            book_end="2025-12-31",
            redeemable={"redeemable_noncontrolling_interest_fair_value": 10_000_000},
            parent_ytd=-15_000_000,
        )
    )
    assert basis is not None and basis["carrying_value_current"] is True
    reserve = noncontrolling_ownership_reserve(basis, Decimal(500_000_000))
    assert reserve is not None and Decimal(reserve["value"]) == Decimal(40_000_000)


# --- the reverse-expectations screen -----------------------------------------------------


def _screen(**overrides: Any):
    arguments: dict[str, Any] = {
        "security_id": SCREEN_SECURITY_ID,
        "as_of": datetime(2026, 9, 30, tzinfo=UTC),
        "reference_price": Decimal("10"),
        "selected_shares": Decimal("100000000"),
        "market_cap": Decimal("1000000000"),
        "enterprise_value": Decimal("1100000000"),
        "cash": Decimal("50000000"),
        "debt": Decimal("150000000"),
        "other_senior_claims": Decimal("0"),
        "operating_cash_flow": Decimal("200000000"),
        "capital_expenditure": Decimal("40000000"),
        "interest_paid": Decimal("8000000"),
        "stock_based_compensation": Decimal("10000000"),
    }
    return reverse_expectations_finding(**(arguments | overrides))


def _ownership_screen(metrics: dict[str, Any]):
    return _screen(
        noncontrolling_ownership=metrics["noncontrolling_ownership"],
        noncontrolling_reserve_basis=noncontrolling_reserve_basis(metrics),
    )


def test_reserved_name_is_valued_with_the_reserve_as_a_senior_claim():
    unreserved = _screen().preliminary_valuation
    consolidated = Decimal(unreserved["flat_case_equity_value"])
    finding = _ownership_screen(_metrics(book=1_000_000, nci_income=20, parent_ytd=80))
    screen = finding.preliminary_valuation

    assert "status" not in screen
    reserve = screen["noncontrolling_ownership_reserve"]
    value = Decimal(reserve["value"])
    assert value == consolidated * Decimal("0.2")
    assert reserve["consolidated_equity_value"] == str(consolidated)
    assert Decimal(screen["flat_case_equity_value"]) == consolidated - value
    assert Decimal(screen["other_senior_claims"]) == value
    assert Decimal(screen["enterprise_value"]) == Decimal("1100000000") + value
    assert NONCONTROLLING_RESERVE_ADJUSTMENT in screen["quality_adjustments"]
    scenario = screen["valuation_contract"]
    assert Decimal(scenario["capital_structure"]["other_senior_claims"]["value"]) == value
    receipt = json.loads(
        scenario["source_assumption_snapshot"][NONCONTROLLING_RESERVE_SNAPSHOT_KEY]
    )
    assert receipt == reserve
    assert screen["expectations_gap_present"] is True
    assert finding.research_priority_score < _screen().research_priority_score


def test_reserve_exceeding_capacity_blocks_with_the_numbers():
    finding = _ownership_screen(_metrics(nci_income=50, parent_ytd=50))
    screen = finding.preliminary_valuation
    assert screen["status"] == NONCONTROLLING_RESERVE_EXCEEDS_CAPACITY
    assert "valuation_contract" not in screen
    capacity = Decimal(screen["ownership_claim_capacity"])
    reserve = Decimal(screen["noncontrolling_ownership_reserve"]["value"])
    assert capacity > 0 and reserve > capacity
    assert Decimal(screen["capacity_after_ownership_reserve"]) == capacity - reserve
    assert "exceeds" in finding.market_implied_assumption


def test_no_computable_reserve_keeps_the_existing_ownership_block():
    metrics = _metrics(book=50, book_end="2025-12-31")
    assert noncontrolling_reserve_basis(metrics) is None
    finding = _ownership_screen(metrics)
    legacy = _screen(noncontrolling_ownership=metrics["noncontrolling_ownership"])
    assert finding == legacy
    assert finding.preliminary_valuation["status"] == (
        "blocked_unreconciled_common_equity_ownership"
    )
    assert "noncontrolling_ownership_reserve" not in finding.preliminary_valuation


def test_supported_parent_common_earnings_is_screened_before_any_reserve(monkeypatch, session):
    from quant_research.services import reverse_expectations_scan as scan
    from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs

    sentinel = object()
    monkeypatch.setattr(scan, "_parent_earnings_screen", lambda *args, **kwargs: sentinel)
    monkeypatch.setattr(
        scan,
        "_calculated_reverse_finding",
        lambda *args, **kwargs: pytest.fail("cash reserve path used for parent earnings"),
    )
    metrics = _metrics(book=1_000_000, nci_income=20, parent_ytd=80) | {
        "parent_common_earnings": {"status": "supported"}
    }
    fundamentals = FundamentalSnapshot(
        security_id=uuid4(),
        as_of=datetime(2026, 9, 30, tzinfo=UTC),
        period_end=date(2026, 6, 30),
        fiscal_period="LTM",
        metrics=metrics,
        source_document_ids=[],
        calculation_version=COMPANYFACTS_CALCULATION_VERSION,
    )
    inputs = ReverseExpectationsInputs(
        fundamentals=fundamentals,
        capital=None,
        price=(Decimal("10"), datetime(2026, 9, 30, tzinfo=UTC), None),
        maturity=DetectorMaturity.EXPERIMENTAL,
        filing_documents_by_id={},
    )
    security = Security(ticker="PCE", name="Parent common earnings")
    assert (
        scan.build_reverse_expectations_finding(
            session, security, datetime(2026, 9, 30, tzinfo=UTC), inputs=inputs
        )
        is sentinel
    )


# --- sizing ------------------------------------------------------------------------------


def _risk(**overrides: Any):
    decision_at = datetime(2026, 1, 5, 22, tzinfo=UTC)
    arguments: dict[str, Any] = {
        "readiness_failures": [],
        "now": decision_at,
        "portfolio_as_of": decision_at,
        "current_price": Decimal("10"),
        "valuation_entry_ceiling": Decimal("10"),
        "valuation_downside_value": Decimal("7.5"),
        "has_held_position": False,
        "nav": Decimal("100000"),
        "cash": Decimal("100000"),
        "average_daily_dollar_volume": Decimal("10000000"),
        "sector_exposure": Decimal("0"),
        "experimental": False,
        "decision_sensitivity": {},
    }
    return evaluate_risk_proposal(**(arguments | overrides))


def test_reserve_quarters_size_once_without_compounding():
    full = _risk()
    reserved = _risk(noncontrolling_reserve_method=NONCONTROLLING_RESERVE_METHOD)
    both = _risk(
        noncontrolling_reserve_method=NONCONTROLLING_RESERVE_METHOD,
        capex_reserve_method="ppe_only_capex_reserve",
    )
    assert full.uncertainty_multiplier == 1
    assert reserved.uncertainty_multiplier == both.uncertainty_multiplier == Decimal("0.25")
    assert reserved.proposed_max_notional == full.proposed_max_notional * Decimal("0.25")
    assert both.proposed_max_notional == reserved.proposed_max_notional
    assert policy_uncertainty_multiplier([], noncontrolling_ownership_reserve=True) == Decimal(
        "0.25"
    )


# --- discovery to publication -----------------------------------------------------------


def _reserved_fundamentals(session: Session, security: Security, as_of: datetime, manifest):
    from tests.share_basis_support import share_basis_metrics
    from tests.test_trade_ready_detection import _operating_cash_metric

    metrics = _metrics(book=2_000_000, nci_income=3_000_000, parent_ytd=57_000_000)
    metrics["noncontrolling_ownership"]["issuer_cik"] = str(security.cik).zfill(10)
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=as_of,
            period_end=date(2026, 6, 30),
            fiscal_period="LTM",
            metrics={
                **share_basis_metrics(as_of),
                **{
                    name: security._fixture_cash_metrics[name]
                    for name in (
                        "cash",
                        "debt_total",
                        "current_shares",
                        "share_actions_coverage",
                        "share_basis",
                        "current_capital_reconciliation",
                    )
                },
                "operating_cash_flow_ltm": _operating_cash_metric("120000000"),
                "capital_expenditure_ltm": typed_metric_payload(
                    "capital_expenditure_ltm",
                    {
                        "accession": "0000000000-26-000001",
                        "fiscal_period": "LTM",
                        "value": "20000000",
                        "unit": "USD",
                        "coverage": {
                            "status": "broader_economic_capex",
                            "included": [
                                "capital_expenditure_ppe",
                                "capital_expenditure_software",
                                "capital_expenditure_intangibles",
                            ],
                        },
                        "start": "2025-07-01",
                        "end": "2026-06-30",
                    },
                    as_of,
                ),
                "interest_paid_ltm": {
                    "value": "10000000",
                    "unit": "USD",
                    "start": "2025-07-01",
                    "end": "2026-06-30",
                },
                "stock_based_compensation_ltm": {
                    "value": "5000000",
                    "unit": "USD",
                    "accession": "0000000000-26-000001",
                    "start": "2025-07-01",
                    "end": "2026-06-30",
                },
                "cash_flow_quality": {"status": "supported", "reasons": []},
                "share_count_quality": {"status": "ok"},
                "sec_filing_evidence_manifest": manifest,
                "weighted_average_diluted_shares": {
                    "value": "105000000",
                    "unit": "shares",
                    "accession": "0000000000-26-000001",
                },
                **metrics,
            },
            source_document_ids=["0000000000-26-000001"],
            calculation_version=COMPANYFACTS_CALCULATION_VERSION,
        )
    )
    session.commit()


def test_reserved_name_is_underwritten_published_and_quarter_sized(session: Session):
    from quant_research.services.reverse_expectations_scan import (
        build_reverse_expectations_finding,
    )
    from tests.test_trade_ready_detection import _add_sec_claims_coverage, _security
    from tests.trade_ready_support import _capital_structure, _fixture_store, _workflow

    security = _security(session)
    _capital_structure(session, security)
    as_of = datetime.now(UTC)
    manifest = _add_sec_claims_coverage(
        session, security.id, as_of, operating_cash_flow="120000000"
    )
    _reserved_fundamentals(session, security, as_of, manifest)

    finding = build_reverse_expectations_finding(
        session, security, as_of, object_store=_fixture_store(session)
    )
    assert finding is not None
    screen = finding.preliminary_valuation
    assert "status" not in screen
    assert finding.missing_core_evidence == ()
    assert finding.calculation_version == "reverse-expectations.v42"
    reserve = screen["noncontrolling_ownership_reserve"]
    assert reserve["share_method"] == SAME_PERIOD_METHOD
    assert Decimal(reserve["earnings_share"]) == Decimal("0.05")
    assert NONCONTROLLING_RESERVE_ADJUSTMENT in screen["quality_adjustments"]

    workflow = _workflow(session)
    candidate = workflow.record_finding(finding)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert assumptions["valuation_role"] == "underwritten_target"
    assert not [
        item
        for item in assumptions["underwriting_resolution"]["blockers"]
        if item["gap"] == "Parent ownership valuation of consolidated cash flow"
    ]
    contract = assumptions["valuation_contract"]
    value = Decimal(reserve["value"])
    assert Decimal(contract["scenario"]["capital_structure"]["other_senior_claims"]["value"]) == (
        value
    )

    for tamper in ("receipt", "claims"):
        tampered = deepcopy(assumptions)
        scenarios = [
            tampered["valuation_contract"]["scenario"],
            tampered["valuation_contract"]["dcf_calculation_lineage"]["scenario"],
        ]
        for scenario in scenarios:
            if tamper == "receipt":
                receipt = json.loads(
                    scenario["source_assumption_snapshot"][NONCONTROLLING_RESERVE_SNAPSHOT_KEY]
                )
                receipt["value"] = str(value / 2)
                scenario["source_assumption_snapshot"][NONCONTROLLING_RESERVE_SNAPSHOT_KEY] = (
                    json.dumps(receipt, sort_keys=True)
                )
            else:
                scenario["capital_structure"]["other_senior_claims"]["value"] = str(value / 2)
        with pytest.raises(ValueError, match="reserve does not reproduce|senior claims do not"):
            workflow.create_research_snapshot(candidate.id, tampered)
    stripped = deepcopy(assumptions)
    for scenario in (
        stripped["valuation_contract"]["scenario"],
        stripped["valuation_contract"]["dcf_calculation_lineage"]["scenario"],
    ):
        del scenario["source_assumption_snapshot"][NONCONTROLLING_RESERVE_SNAPSHOT_KEY]
    with pytest.raises(ValueError, match="does not support reported noncontrolling ownership"):
        workflow.create_research_snapshot(candidate.id, stripped)

    research = workflow.create_research_snapshot(candidate.id, assumptions)
    assert research.valuation_run_id is not None
    valuation = session.get(ValuationRun, research.valuation_run_id)
    assert noncontrolling_reserve_method(valuation) == NONCONTROLLING_RESERVE_METHOD
    assert noncontrolling_reserve_method(None) is None


async def test_event_underwriting_deducts_the_same_reserve(session: Session):
    from quant_research.services.event_underwriting import _event_flow_inputs
    from quant_research.services.fundamentals import build_capital_structure
    from quant_research.services.research_errors import ResearchReadinessError
    from tests.test_event_underwriting import _candidate as event_candidate
    from tests.test_event_underwriting import _event_text, _fundamentals
    from tests.trade_ready_support import _fixture_store, _workflow

    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None and security.market_data_as_of is not None
    _fundamentals(session, security)
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await event_candidate(
        session, "ownership", _event_text("capital_allocation", day, day)
    )
    before = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    fundamentals = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    assert fundamentals is not None

    def successor(ownership: dict[str, Any]) -> FundamentalSnapshot:
        row = FundamentalSnapshot(
            security_id=security.id,
            as_of=datetime.now(UTC),
            period_end=fundamentals.period_end,
            fiscal_period=fundamentals.fiscal_period,
            metrics=fundamentals.metrics | ownership,
            source_document_ids=fundamentals.source_document_ids,
            calculation_version=fundamentals.calculation_version,
        )
        session.add(row)
        session.flush()
        assert build_capital_structure(session, security, row, row.as_of)
        session.flush()
        return row

    unbounded = successor(_metrics(book=1_000_000, book_end="2025-12-31"))
    with pytest.raises(ResearchReadinessError, match="noncontrolling_ownership_model"):
        _event_flow_inputs(unbounded, datetime.now(UTC))
    successor(_metrics(book=1_000_000))
    after = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    scenario = after["valuation_contract"]["scenario"]
    receipt = json.loads(
        scenario["source_assumption_snapshot"][NONCONTROLLING_RESERVE_SNAPSHOT_KEY]
    )
    assert receipt["value"] == "1000000"
    for key in ("base_equity_value", "downside_equity_value"):
        assert Decimal(before["valuation_contract"][key]["value"]) - Decimal(
            after["valuation_contract"][key]["value"]
        ) == Decimal(1_000_000)
    assert Decimal(scenario["capital_structure"]["other_senior_claims"]["value"]) == (
        Decimal(
            before["valuation_contract"]["scenario"]["capital_structure"]["other_senior_claims"][
                "value"
            ]
        )
        + Decimal(1_000_000)
    )
    tampered = deepcopy(after)
    tampered["valuation_contract"]["scenario"]["source_assumption_snapshot"][
        NONCONTROLLING_RESERVE_SNAPSHOT_KEY
    ] = json.dumps(receipt | {"value": "1"}, sort_keys=True)
    with pytest.raises(ValueError, match="noncontrolling ownership reserve"):
        _workflow(session).create_research_snapshot(candidate.id, tampered)
    research = _workflow(session).create_research_snapshot(candidate.id, after)
    assert research.valuation_run_id is not None
