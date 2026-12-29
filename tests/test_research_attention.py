from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    CandidatePublication,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
    PriceBar,
    ResearchApproval,
    ResearchCase,
    Security,
)
from quant_research.domain.enums import CandidateStatus, DetectorType
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.audit_trail import AuditTrailService
from quant_research.services.daily_queue import DailyQueuePublisher
from quant_research.services.market_calendar import (
    is_us_equity_session,
    latest_completed_us_equity_session,
)
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.research_attention import attention_reason, publication_attention_state
from quant_research.services.review import ReviewService
from quant_research.services.universe import capture_security_eligibility
from quant_research.storage import MemoryObjectStore
from tests.event_candidate_support import event_candidate
from tests.test_pipeline import raw_document


def _payload():
    return {
        "candidate": {"id": "old", "prices": {"current_review": "100"}},
        "sources": [
            {"kind": "captured_document", "content_sha256": "body-a", "accession": "filing-a"}
        ],
        "claims": [
            {
                "kind": "metric",
                "actor": "Issuer",
                "metric": "revenue",
                "value": "900",
                "unit": "USD",
            }
        ],
        "fundamental_snapshots": [
            {
                "id": "facts-old",
                "metrics": {
                    "operating_cash_flow_ltm": {
                        "value": "100",
                        "unit": "USD",
                        "start": "2025-01-01",
                        "end": "2025-12-31",
                    }
                },
            }
        ],
        "capital_structure_snapshots": [{"id": "capital-old", "current_shares": "10"}],
        "automated_evaluation": {
            "audit": {
                "core_execution_blockers": [
                    "source_evidence: missing agreement",
                    "missing_typed_valuation_contract",
                    "existing_position_in_security",
                ]
            }
        },
    }


def test_refresh_ids_clocks_scores_and_duplicate_source_inventory_are_not_new_evidence():
    before = _payload()
    after = deepcopy(before)
    after["candidate"].update(id="new", as_of="2026-09-10", score={"final": 99})
    after["fundamental_snapshots"][0].update(id="facts-new", as_of="2026-09-10")
    after["capital_structure_snapshots"][0].update(id="capital-new", as_of="2026-09-10")
    after["sources"].append(
        after["sources"][0]
        | {"url": "new-url", "retrieved_at": "2026-09-10", "accession": "new-inventory-alias"}
    )
    after["claims"][0].update(id="claim-new", evidence_start=800, evidence_end=900, value="900.00")
    after["fundamental_snapshots"][0]["metrics"]["operating_cash_flow_ltm"].update(
        metric_id="metric-new",
        accession="same-facts-new-inventory",
        filed="2026-09-10",
        value="100.00",
    )
    assert publication_attention_state(after) == publication_attention_state(before)
    assert (
        attention_reason(publication_attention_state(after), publication_attention_state(before))
        is None
    )


@pytest.mark.parametrize(
    ("price", "shares", "reason"),
    [
        ("109.99", "10", None),
        ("110", "10", "material_price_change"),
        ("90", "10", "material_price_change"),
        ("50", "20", None),
        ("110", None, None),
        ("NaN", "10", None),
    ],
)
def test_price_attention_requires_material_move_on_same_share_basis(price, shares, reason):
    previous = _payload()
    current = deepcopy(previous)
    current["candidate"]["prices"]["current_review"] = price
    current["capital_structure_snapshots"][0]["current_shares"] = shares
    assert (
        attention_reason(
            publication_attention_state(current), publication_attention_state(previous)
        )
        == reason
    )


def test_split_only_fundamental_share_change_does_not_manufacture_new_evidence():
    before = _payload()
    before["fundamental_snapshots"][0]["metrics"]["current_shares"] = {
        "value": "10",
        "unit": "shares",
    }
    after = deepcopy(before)
    after["candidate"]["prices"]["current_review"] = "50"
    after["capital_structure_snapshots"][0]["current_shares"] = "20"
    after["fundamental_snapshots"][0]["metrics"]["current_shares"]["value"] = "20"
    assert (
        attention_reason(publication_attention_state(after), publication_attention_state(before))
        is None
    )


@pytest.mark.parametrize("changed", ["document", "claim", "cash_flow"])
def test_changed_source_or_economics_reopens_previously_seen_and_held_research(changed):
    before = _payload()
    after = deepcopy(before)
    if changed == "document":
        after["sources"][0]["content_sha256"] = "body-b"
    elif changed == "claim":
        after["claims"][0]["value"] = "950"
    else:
        after["fundamental_snapshots"][0]["metrics"]["operating_cash_flow_ltm"]["value"] = "120"
    for held in (False, True):
        assert (
            attention_reason(
                publication_attention_state(after), publication_attention_state(before), held=held
            )
            == "new_evidence"
        )


def test_only_strict_financial_blocker_reduction_reopens_attention():
    before = _payload()
    after = deepcopy(before)
    after["automated_evaluation"]["audit"]["core_execution_blockers"].remove(
        "existing_position_in_security"
    )
    assert (
        attention_reason(publication_attention_state(after), publication_attention_state(before))
        is None
    )
    after["automated_evaluation"]["audit"]["core_execution_blockers"].remove(
        "source_evidence: missing agreement"
    )
    assert (
        attention_reason(publication_attention_state(after), publication_attention_state(before))
        == "resolved_blocker"
    )
    after["automated_evaluation"]["audit"]["core_execution_blockers"].append(
        "source_evidence: missing proxy"
    )
    assert (
        attention_reason(publication_attention_state(after), publication_attention_state(before))
        is None
    )


def test_new_screen_methodology_reopens_attention_only_when_both_sides_are_known():
    before = _payload()
    before["feature_snapshot"] = {"calculation_version": "reverse-expectations.v33"}
    after = deepcopy(before)
    after["candidate"]["score"] = {"final": 81.6}
    assert (
        attention_reason(publication_attention_state(after), publication_attention_state(before))
        is None
    )
    after["feature_snapshot"]["calculation_version"] = "reverse-expectations.v34"
    assert (
        attention_reason(publication_attention_state(after), publication_attention_state(before))
        == "methodology_changed"
    )
    unknown = deepcopy(before)
    del unknown["feature_snapshot"]
    assert (
        attention_reason(publication_attention_state(after), publication_attention_state(unknown))
        is None
    )


async def _candidate(session, ticker="TEST", score=90):
    seed = session.scalar(select(Security).where(Security.ticker == "TEST"))
    security = session.scalar(select(Security).where(Security.ticker == ticker))
    if security is None:
        security = Security(
            **{
                name: getattr(seed, name)
                for name in (
                    "exchange",
                    "sector",
                    "active_from",
                    "market_cap",
                    "market_cap_as_of",
                    "market_cap_source",
                    "avg_daily_dollar_volume",
                    "liquidity_as_of",
                    "liquidity_feed",
                    "liquidity_observation_count",
                    "eligibility_price",
                    "eligibility_price_as_of",
                    "last_price",
                    "market_data_as_of",
                )
            },
            ticker=ticker,
            name=f"{ticker} Systems",
            cik=str(int(seed.cik) + 1),
        )
        session.add(security)
        session.flush()
        capture_security_eligibility(session, security, captured_at=security.market_data_as_of)
        bar = session.scalar(select(PriceBar).where(PriceBar.security_id == seed.id))
        session.add(
            PriceBar(
                security_id=security.id,
                **{
                    name: getattr(bar, name)
                    for name in (
                        "timestamp",
                        "open",
                        "high",
                        "low",
                        "close",
                        "volume",
                        "feed",
                        "delay_seconds",
                        "created_at",
                    )
                },
            )
        )
        session.commit()
    text = (
        raw_document("text")
        .raw_bytes.decode()
        .replace("Test Systems", security.name)
        .replace("NASDAQ: TEST", f"NASDAQ: {ticker}")
    )
    candidate = await event_candidate(
        session,
        MemoryObjectStore(),
        raw_document(str(uuid4()), text_override=text),
    )
    assert candidate is not None
    candidate.final_score = score
    candidate.expires_at = datetime.now(UTC) + timedelta(days=7)
    session.commit()
    return candidate


@pytest.mark.usefixtures("persisted_completed_price_bar")
async def test_legacy_unchanged_top_case_leaves_slot_for_unseen_lower_scored_issuer(session):
    old = await _candidate(session, score=99)
    unseen = await _candidate(session, "NEXT", score=70)
    unseen.as_of -= timedelta(days=1)
    old.status = CandidateStatus.READY_FOR_REVIEW
    case = ReviewService(session).ensure_case(old)
    AuditTrailService(session).publish(old)
    session.commit()
    diagnostics = {}
    selected = DailyQueuePublisher(session).publish(limit=1, diagnostics=diagnostics)
    assert [c.id for c in selected] == [unseen.id]
    assert old.status == CandidateStatus.READY_FOR_REVIEW
    assert session.get(ResearchCase, case.id).candidate_id == old.id
    assert diagnostics["attention_suppressed_counts"] == {"unchanged_research": 1}
    assert diagnostics["attention_selected_reasons"][str(unseen.id)] == "new_research"


@pytest.mark.usefixtures("persisted_completed_price_bar")
async def test_publication_survives_utc_midnight_then_rotates_next_completed_us_session(
    session, monkeypatch
):
    candidate = await _candidate(session)
    day = datetime.now(UTC).date()
    while not is_us_equity_session(day):
        day += timedelta(days=1)
    now = datetime.combine(day, time(23, 55), UTC)
    candidate.expires_at = now + timedelta(days=10)
    session.commit()
    monkeypatch.setattr("quant_research.services.daily_queue.utc_now", lambda: now)
    publisher = DailyQueuePublisher(session)
    assert [c.id for c in publisher.publish()] == [candidate.id]
    case_id = session.scalar(
        select(ResearchCase.id).where(ResearchCase.candidate_id == candidate.id)
    )
    count = session.scalar(select(func.count()).select_from(CandidatePublication))
    assert [c.id for c in publisher.publish()] == [candidate.id]
    assert session.scalar(select(func.count()).select_from(CandidatePublication)) == count
    now += timedelta(minutes=10)
    assert now.date() != day
    assert latest_completed_us_equity_session(now) == day
    assert [c.id for c in publisher.publish()] == [candidate.id]
    assert session.scalar(select(func.count()).select_from(CandidatePublication)) == count
    next_session = day + timedelta(days=1)
    while not is_us_equity_session(next_session):
        next_session += timedelta(days=1)
    now = datetime.combine(next_session, time(22), UTC)
    diagnostics = {}
    assert publisher.publish(diagnostics=diagnostics) == []
    assert diagnostics["attention_suppressed_counts"] == {"unchanged_research": 1}
    assert candidate.status == CandidateStatus.SCORED
    assert session.get(ResearchCase, case_id) is not None


@pytest.mark.usefixtures("persisted_completed_price_bar")
async def test_held_name_gets_monitoring_baseline_and_new_source_can_resurface(session):
    candidate = await _candidate(session)
    portfolio = PortfolioSnapshot(
        as_of=datetime.now(UTC),
        nav=Decimal("100000"),
        cash=Decimal("99915"),
        source_hash="attention-held",
        source_metadata={"authoritative": True},
    )
    session.add(portfolio)
    session.flush()
    session.add(
        PortfolioPosition(
            portfolio_snapshot_id=portfolio.id,
            security_id=candidate.security_id,
            quantity=Decimal("10"),
            market_value=Decimal("85"),
        )
    )
    session.commit()
    publisher = DailyQueuePublisher(session)
    assert publisher.publish() == []
    baseline = session.scalar(
        select(CandidatePublication).where(CandidatePublication.candidate_id == candidate.id)
    )
    assert baseline.payload["attention"]["queue_selected"] is False
    assert baseline.payload["attention"]["reason"] == "monitoring_baseline"
    assert candidate.status == CandidateStatus.SCORED
    assert publisher.publish() == []
    assert session.scalar(select(func.count()).select_from(CandidatePublication)) == 1
    assert session.scalar(select(ResearchCase).where(ResearchCase.candidate_id == candidate.id))
    # The production corroboration path attaches a fresh source document to this event.
    await ResearchPipeline(
        session, MemoryObjectStore(), DeterministicModelProvider()
    ).process_document(
        raw_document(
            "held-update", suffix="Additional issuer disclosure confirms the revised outlook."
        ),
    )
    diagnostics = {}
    selected = publisher.publish(diagnostics=diagnostics)
    assert len(selected) == 1 and selected[0].security_id == candidate.security_id
    assert diagnostics["attention_selected_reasons"][str(selected[0].id)] == "new_evidence"
    for model in (ResearchApproval, ApprovedTradeIntentRecord, PaperExecutionRecord):
        assert session.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.usefixtures("persisted_completed_price_bar")
async def test_issuer_has_one_slot_and_terminal_candidates_are_ineligible(session):
    high = await _candidate(session, score=99)
    next_issuer = await _candidate(session, "NEXT", score=70)
    duplicate = Candidate(
        **{
            column.name: getattr(high, column.name)
            for column in Candidate.__table__.columns
            if column.name not in {"id", "created_at", "updated_at"}
        }
    )
    duplicate.detector_type = DetectorType.CAPITAL_ALLOCATION
    duplicate.final_score = 90
    session.add(duplicate)
    session.commit()
    selected = DailyQueuePublisher(session).publish(limit=2)
    assert {c.id for c in selected} == {high.id, next_issuer.id}
    high.status = CandidateStatus.REJECTED
    duplicate.status = CandidateStatus.EXPIRED
    next_issuer.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    assert DailyQueuePublisher(session).publish() == []


@pytest.mark.usefixtures("persisted_completed_price_bar")
async def test_refreshed_candidate_identity_and_higher_score_do_not_reopen_legacy_research(session):
    old = await _candidate(session, score=80)
    old.status = CandidateStatus.READY_FOR_REVIEW
    case = ReviewService(session).ensure_case(old)
    AuditTrailService(session).publish(old)
    session.commit()
    refreshed = Candidate(
        **{
            column.name: getattr(old, column.name)
            for column in Candidate.__table__.columns
            if column.name not in {"id", "created_at", "updated_at"}
        }
    )
    refreshed.status = CandidateStatus.SCORED
    refreshed.final_score = 99
    session.add(refreshed)
    session.commit()
    diagnostics = {}
    assert DailyQueuePublisher(session).publish(diagnostics=diagnostics) == []
    assert diagnostics["attention_suppressed_counts"] == {"unchanged_research": 1}
    assert old.status == CandidateStatus.READY_FOR_REVIEW
    assert session.get(ResearchCase, case.id) is not None


@pytest.mark.usefixtures("persisted_completed_price_bar")
async def test_live_publisher_recognizes_reduced_financial_blocker_without_new_source(session):
    candidate = await _candidate(session)
    audit = AuditTrailService(session)
    previous = audit.build_payload(candidate)
    previous["automated_evaluation"]["audit"]["core_execution_blockers"].append(
        "source_evidence: previously missing original agreement"
    )
    audit.publish(candidate, payload=previous)
    session.commit()
    diagnostics = {}
    assert [c.id for c in DailyQueuePublisher(session).publish(diagnostics=diagnostics)] == [
        candidate.id
    ]
    assert diagnostics["attention_selected_reasons"][str(candidate.id)] == "resolved_blocker"


@pytest.mark.usefixtures("persisted_completed_price_bar")
@pytest.mark.parametrize(
    ("ratio", "current_shares", "quote_status", "expected"),
    [
        ("1.099", "1000000", "current", False),
        ("1.10", "1000000", "current", True),
        ("0.50", "2000000", "current", False),
        ("1.10", "1000000", "stale", False),
        ("1.10", "1000000", "future", False),
    ],
)
async def test_live_price_trigger_uses_current_security_quote_and_matching_shares(
    session, ratio, current_shares, quote_status, expected
):
    from quant_research.db.models import CapitalStructureSnapshot

    candidate = await _candidate(session)
    security = session.get(Security, candidate.security_id)
    now = datetime.now(UTC)
    capital = CapitalStructureSnapshot(
        security_id=security.id,
        as_of=now,
        current_shares=Decimal("1000000"),
        price=security.last_price,
        cash=Decimal("0"),
        debt=Decimal("0"),
        other_senior_claims=Decimal("0"),
        market_cap=Decimal("8500000"),
        enterprise_value=Decimal("8500000"),
        calculation_version="attention-test",
    )
    session.add(capital)
    session.commit()
    publisher = DailyQueuePublisher(session)
    # Each publish runs wholly at its simulated time: the queue's attention state and
    # the audit evaluation's quote-freshness check must read the same clock, or the
    # next-session quote looks future-dated against the wall clock on weekends and
    # US evenings.
    with use_clock(SimulationClock(now)):
        assert [c.id for c in publisher.publish()] == [candidate.id]
    original_candidate_price = candidate.current_review_price
    next_session = latest_completed_us_equity_session(now) + timedelta(days=1)
    while not is_us_equity_session(next_session):
        next_session += timedelta(days=1)
    now = datetime.combine(next_session, time(22), UTC)
    quote_day = next_session
    if quote_status == "stale":
        quote_day -= timedelta(days=10)
    elif quote_status == "future":
        quote_day += timedelta(days=1)
    security.market_data_as_of = datetime.combine(quote_day, time(4), UTC)
    security.last_price *= Decimal(ratio)
    session.add(
        CapitalStructureSnapshot(
            security_id=security.id,
            as_of=datetime.now(UTC),
            price=security.last_price,
            current_shares=Decimal(current_shares),
            market_cap=security.last_price * Decimal(current_shares),
            enterprise_value=security.last_price * Decimal(current_shares),
            calculation_version="attention-test",
        )
    )
    session.commit()
    diagnostics = {}
    with use_clock(SimulationClock(now)):
        selected = publisher.publish(diagnostics=diagnostics)
    assert bool(selected) is expected
    assert candidate.current_review_price == original_candidate_price
    if expected:
        assert (
            diagnostics["attention_selected_reasons"][str(candidate.id)] == "material_price_change"
        )
    else:
        assert diagnostics["attention_suppressed_counts"] == {"unchanged_research": 1}


@pytest.mark.usefixtures("persisted_completed_price_bar")
async def test_live_publisher_reopens_legacy_baseline_after_methodology_change(session):
    candidate = await _candidate(session)
    audit = AuditTrailService(session)
    previous = audit.build_payload(candidate)
    assert previous["feature_snapshot"]["calculation_version"]
    previous["feature_snapshot"]["calculation_version"] += "-superseded"
    legacy_state = publication_attention_state(previous)
    del legacy_state["methodology"]
    previous["attention"] = {
        "policy": "research-attention.v1",
        "state": legacy_state,
        "session_date": "2026-10-08",
        "held": False,
        "queue_selected": True,
        "reason": "new_evidence",
    }
    audit.publish(candidate, payload=previous)
    session.commit()
    diagnostics = {}
    assert [c.id for c in DailyQueuePublisher(session).publish(diagnostics=diagnostics)] == [
        candidate.id
    ]
    assert diagnostics["attention_selected_reasons"][str(candidate.id)] == "methodology_changed"
