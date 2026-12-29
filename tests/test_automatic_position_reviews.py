from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    FundamentalSnapshot,
    PaperExecutionEvent,
    PortfolioSnapshot,
    ResearchCase,
    ResearchSnapshot,
    Security,
)
from quant_research.domain.enums import CaseStatus
from quant_research.services.paper_case_checks import append_case_monitoring_observation
from quant_research.services.paper_execution import PaperExecutionError
from quant_research.services.paper_execution_read_model import PaperExecutionReadModel
from quant_research.services.paper_position_reviews import PaperPositionReviewService
from tests.test_paper_execution_orders import _open_reviewable_entry
from tests.test_paper_monitoring_controls import _narrative_entry


def _fixture(session, *, watch=False, narrative=False):
    entry = _narrative_entry(session)[0] if narrative else _open_reviewable_entry(session)
    research = session.scalar(select(ResearchSnapshot).order_by(ResearchSnapshot.as_of.desc()))
    case = session.scalar(
        select(ResearchCase).where(ResearchCase.candidate_id == research.candidate_id)
    )
    case.status = CaseStatus.WATCH if watch else CaseStatus.ACCEPTED
    # Fixture-only immutable input alteration provides an explicit fixed policy deadline.
    payload = deepcopy(research.payload)
    payload["assumptions"]["evidence_deadline_at"] = (
        datetime.now(UTC) + timedelta(days=3)
    ).isoformat()
    session.execute(
        update(ResearchSnapshot).where(ResearchSnapshot.id == research.id).values(payload=payload)
    )
    session.commit()
    session.expire_all()
    return entry, research


def _events(session):
    return session.scalar(
        select(func.count())
        .select_from(PaperExecutionEvent)
        .where(PaperExecutionEvent.event_type == "position_review_decision")
    )


@pytest.mark.parametrize("watch", [False, True])
@pytest.mark.parametrize("narrative", [False, True])
def test_policy_records_qualified_review_once_and_preserves_frozen_terms(session, watch, narrative):
    entry, research = _fixture(session, watch=watch, narrative=narrative)
    intent = session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
    original = deepcopy(intent.risk_constraints)
    service = PaperPositionReviewService(session)
    result = service.review_automatically(entry.id, research_snapshot_id=research.id)
    review = result["case_check"]["latest_position_review"]
    assert review["outcome"] == ("watch" if watch else "keep")
    assert review["current"] is True
    assert (
        review["next_evidence_deadline_at"]
        == research.payload["assumptions"]["evidence_deadline_at"]
    )
    assert intent.risk_constraints == original
    event = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.event_type == "position_review_decision"
        )
    )
    assert event.payload["reviewer_mode"] == "autonomous_policy"
    assert event.payload["policy_research_snapshot_id"] == str(research.id)
    assert _events(session) == 1
    # A fresh portfolio identifier/mark changes the request digest, not the reviewed evidence.
    portfolio = session.scalar(select(PortfolioSnapshot).order_by(PortfolioSnapshot.as_of.desc()))
    session.execute(
        update(PortfolioSnapshot)
        .where(PortfolioSnapshot.id == portfolio.id)
        .values(as_of=datetime.now(UTC))
    )
    session.commit()
    again = service.review_automatically(entry.id, research_snapshot_id=research.id)
    assert again["case_check"]["latest_position_review"]["event_id"] == review["event_id"]
    assert _events(session) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "future",
        "stale",
        "readiness",
        "diagnostic",
        "lineage",
        "deadline",
        "expired",
        "wrong_id",
        "rejected",
    ],
)
def test_policy_fails_closed_for_unqualified_research_even_watch(session, fault):
    entry, research = _fixture(session, watch=True)
    payload = deepcopy(research.payload)
    changes = {}
    if fault == "future":
        changes["as_of"] = datetime.now(UTC) + timedelta(minutes=1)
    elif fault == "stale":
        changes["as_of"] = datetime.now(UTC) - timedelta(days=10)
    elif fault == "readiness":
        changes["readiness_failures"] = ["missing_current_common_equity_bridge"]
    elif fault == "diagnostic":
        payload["valuation_role"] = "screen_diagnostic"
    elif fault == "lineage":
        payload.pop("input_lineage")
    elif fault == "deadline":
        payload["assumptions"].pop("evidence_deadline_at")
    elif fault == "expired":
        payload["assumptions"]["evidence_deadline_at"] = (
            datetime.now(UTC) - timedelta(days=1)
        ).isoformat()
    elif fault == "rejected":
        case = session.scalar(
            select(ResearchCase).where(ResearchCase.candidate_id == research.candidate_id)
        )
        case.status = CaseStatus.REJECTED
    session.execute(
        update(ResearchSnapshot)
        .where(ResearchSnapshot.id == research.id)
        .values(payload=payload, **changes)
    )
    session.commit()
    session.expire_all()
    with pytest.raises(PaperExecutionError):
        PaperPositionReviewService(session).review_automatically(
            entry.id, research_snapshot_id=uuid4() if fault == "wrong_id" else research.id
        )
    assert _events(session) == 0


@pytest.mark.parametrize("fault", ["portfolio", "basis", "break", "target"])
def test_policy_reuses_final_writer_safety_guards(session, fault):
    entry, research = _fixture(session)
    if fault == "portfolio":
        session.execute(
            update(PortfolioSnapshot).values(as_of=datetime.now(UTC) - timedelta(minutes=10))
        )
    elif fault == "basis":
        snapshot = session.scalar(select(FundamentalSnapshot))
        session.execute(
            update(FundamentalSnapshot)
            .where(FundamentalSnapshot.id == snapshot.id)
            .values(metrics={})
        )
    elif fault == "target":
        from quant_research.db.models import PortfolioPosition

        session.execute(update(PortfolioPosition).values(market_value=1000000))
    else:
        append_case_monitoring_observation(
            session, entry, trigger="case_rejected", observed={}, decision="break"
        )
    session.commit()
    session.expire_all()
    with pytest.raises(PaperExecutionError):
        PaperPositionReviewService(session).review_automatically(
            entry.id, research_snapshot_id=research.id
        )
    assert _events(session) == 0


def test_policy_caps_deadline_at_original_holding_boundary(session):
    entry, research = _fixture(session)
    intent = session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
    days = intent.risk_constraints["strategy"]["exit"]["maximum_holding_days"]
    maximum = entry.first_filled_at.replace(tzinfo=UTC) + timedelta(days=days)
    payload = deepcopy(research.payload)
    payload["assumptions"]["evidence_deadline_at"] = (maximum + timedelta(days=50)).isoformat()
    session.execute(
        update(ResearchSnapshot).where(ResearchSnapshot.id == research.id).values(payload=payload)
    )
    session.commit()
    session.expire_all()
    result = PaperPositionReviewService(session).review_automatically(
        entry.id, research_snapshot_id=research.id
    )
    assert (
        datetime.fromisoformat(
            result["case_check"]["latest_position_review"]["next_evidence_deadline_at"]
        )
        == maximum
    )


def test_policy_detects_source_replaced_after_preparation(session):
    entry, research = _fixture(session)
    security = session.scalar(select(Security))
    source = session.scalar(select(FundamentalSnapshot))
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=datetime.now(UTC),
            fiscal_period=source.fiscal_period,
            metrics=source.metrics,
            source_document_ids=source.source_document_ids,
            calculation_version=source.calculation_version,
        )
    )
    session.commit()
    with pytest.raises(PaperExecutionError, match="source lineage changed"):
        PaperPositionReviewService(session).review_automatically(
            entry.id, research_snapshot_id=research.id
        )
    assert _events(session) == 0


@pytest.mark.parametrize("routine_observation", [False, True])
def test_policy_does_not_override_existing_current_watch(session, routine_observation):
    entry, research = _fixture(session)
    service = PaperPositionReviewService(session)
    check = PaperExecutionReadModel(session).execution_payload(entry)["case_check"]
    first = service.review(
        entry.id,
        outcome="watch",
        rationale="Preserve this deliberate Watch while the current evidence remains unchanged.",
        typed_ticker=entry.symbol,
        expected_review_input_hash=check["review_input_hash"],
        next_evidence_deadline_at=datetime.now(UTC) + timedelta(days=2),
        reviewer="authenticated-test-reviewer",
    )
    # The automatic result would be Keep with a three-day deadline. It must preserve
    # an existing current Watch and its stricter deadline for unchanged evidence.
    if routine_observation:
        append_case_monitoring_observation(
            session, entry, trigger="approval_contract_unassessable", observed={}, decision="review"
        )
        session.commit()
    again = service.review_automatically(entry.id, research_snapshot_id=research.id)
    prior = first["case_check"]["latest_position_review"]
    current = again["case_check"]["latest_position_review"]
    for key in ("event_id", "outcome", "next_evidence_deadline_at"):
        assert current[key] == prior[key]
    assert _events(session) == 1


def test_policy_rejects_observation_newer_than_prepared_evidence(session):
    entry, research = _fixture(session)
    append_case_monitoring_observation(
        session,
        entry,
        trigger="new_material_filing_or_event",
        observed={"document_id": "new"},
        decision="review",
    )
    session.commit()
    with pytest.raises(PaperExecutionError, match="predates a monitoring observation"):
        PaperPositionReviewService(session).review_automatically(
            entry.id, research_snapshot_id=research.id
        )
    assert _events(session) == 0


def test_policy_rechecks_sources_under_final_writer_lock(session, monkeypatch):
    entry, research = _fixture(session)
    service = PaperPositionReviewService(session)
    original = service._automatic_terms
    calls = 0

    def racing_terms(*args):
        nonlocal calls
        result = original(*args)
        calls += 1
        if calls == 1:
            source = session.scalar(select(FundamentalSnapshot))
            session.add(
                FundamentalSnapshot(
                    security_id=source.security_id,
                    as_of=datetime.now(UTC),
                    fiscal_period=source.fiscal_period,
                    metrics=source.metrics,
                    source_document_ids=source.source_document_ids,
                    calculation_version=source.calculation_version,
                )
            )
            session.flush()
        return result

    monkeypatch.setattr(service, "_automatic_terms", racing_terms)
    with pytest.raises(PaperExecutionError, match="source lineage changed"):
        service.review_automatically(entry.id, research_snapshot_id=research.id)
    assert _events(session) == 0


@pytest.mark.parametrize("watch", [False, True])
def test_policy_rejects_market_evidence_newer_than_research_even_when_known_now(session, watch):
    entry, research = _fixture(session, watch=watch)
    security = session.scalar(select(Security))
    # This timestamp is already known now, but was not knowable at snapshot creation.
    market_as_of = datetime.now(UTC)
    assert market_as_of > research.as_of.replace(tzinfo=UTC)
    payload = deepcopy(research.payload)
    payload["input_lineage"]["market_data_as_of"] = market_as_of.isoformat()
    session.execute(
        update(Security).where(Security.id == security.id).values(market_data_as_of=market_as_of)
    )
    session.execute(
        update(ResearchSnapshot).where(ResearchSnapshot.id == research.id).values(payload=payload)
    )
    session.commit()
    session.expire_all()
    with pytest.raises(PaperExecutionError, match="market lineage changed or is stale"):
        PaperPositionReviewService(session).review_automatically(
            entry.id, research_snapshot_id=research.id
        )
    assert _events(session) == 0


@pytest.mark.parametrize("prior_mode", ["authenticated_reviewer", "autonomous_policy", "legacy"])
@pytest.mark.parametrize("routine_observation", [False, True])
def test_expired_review_cannot_renew_same_evidence_but_new_research_can(
    session, monkeypatch, prior_mode, routine_observation
):
    entry, research = _fixture(session)
    service = PaperPositionReviewService(session)
    check = PaperExecutionReadModel(session).execution_payload(entry)["case_check"]
    now = datetime.now(UTC)
    service.review(
        entry.id,
        outcome="watch",
        rationale="Bounded short review interval.",
        typed_ticker=entry.symbol,
        expected_review_input_hash=check["review_input_hash"],
        next_evidence_deadline_at=now + timedelta(seconds=60),
        reviewer="prior-reviewer",
    )
    event = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.event_type == "position_review_decision"
        )
    )
    # Historical manual and policy decisions both retain their promised deadlines.
    payload = dict(event.payload, reviewer_mode=prior_mode)
    if prior_mode == "autonomous_policy":
        payload["policy_research_snapshot_id"] = str(research.id)
    elif prior_mode == "legacy":
        payload.pop("prospective_baseline")
    session.execute(
        update(PaperExecutionEvent)
        .where(PaperExecutionEvent.id == event.id)
        .values(payload=payload)
    )
    session.commit()
    session.expire_all()
    later = now + timedelta(seconds=120)
    monkeypatch.setattr("quant_research.services.paper_position_reviews.utc_now", lambda: later)
    monkeypatch.setattr("quant_research.services.paper_case_checks.utc_now", lambda: later)
    if routine_observation:
        append_case_monitoring_observation(
            session,
            entry,
            trigger="evidence_window_overdue",
            observed={},
            decision="review",
            event_at=later,
        )
        session.commit()
    with pytest.raises(PaperExecutionError, match="requires new qualified evidence"):
        service.review_automatically(entry.id, research_snapshot_id=research.id)
    assert _events(session) == 1
    assert event.payload["outcome"] == "watch"

    # A distinct, qualified research snapshot changes the stable review evidence.
    new_payload = deepcopy(research.payload)
    new_payload["assumptions"]["evidence_deadline_at"] = (later + timedelta(days=2)).isoformat()
    latest = ResearchSnapshot(
        candidate_id=research.candidate_id,
        version=research.version + 1,
        as_of=later,
        valuation_run_id=research.valuation_run_id,
        payload=new_payload,
        evidence_hash="a" * 64,
        readiness_failures=[],
    )
    session.add(latest)
    session.commit()
    result = service.review_automatically(entry.id, research_snapshot_id=latest.id)
    assert result["case_check"]["latest_position_review"]["outcome"] == "keep"
    assert _events(session) == 2


def test_material_invalidation_survives_routine_observation_until_new_research(session):
    from quant_research.db.models import TradeIntentInvalidation
    from quant_research.services.autonomous_trading import PositionExitPolicy
    from tests.paper_execution_support import FakeExecutionClient, _settings

    entry, research = _fixture(session)
    session.add(
        TradeIntentInvalidation(
            trade_intent_id=entry.trade_intent_id,
            reason="new_material_filing_or_event",
            observed_hash="f" * 64,
            details={"document_id": "new-primary-filing"},
        )
    )
    append_case_monitoring_observation(
        session,
        entry,
        trigger="new_material_filing_or_event",
        observed={"document_id": "new-primary-filing"},
        decision="review",
    )
    append_case_monitoring_observation(
        session,
        entry,
        trigger="evidence_window_overdue",
        observed={"deadline": "old"},
        decision="review",
    )
    session.commit()
    client = FakeExecutionClient()
    exit_policy = PositionExitPolicy(session, _settings(), client)
    assert exit_policy._material_reunderwriting_required(entry) is True
    with pytest.raises(PaperExecutionError, match="predates a material invalidation"):
        PaperPositionReviewService(session).review_automatically(
            entry.id, research_snapshot_id=research.id
        )
    assert _events(session) == 0
    assert exit_policy._material_reunderwriting_required(entry) is True

    latest = ResearchSnapshot(
        candidate_id=research.candidate_id,
        version=research.version + 1,
        as_of=datetime.now(UTC),
        valuation_run_id=research.valuation_run_id,
        payload=deepcopy(research.payload),
        evidence_hash="c" * 64,
        readiness_failures=[],
    )
    session.add(latest)
    session.commit()
    result = PaperPositionReviewService(session).review_automatically(
        entry.id, research_snapshot_id=latest.id
    )
    assert result["case_check"]["latest_position_review"]["outcome"] == "keep"
    assert _events(session) == 1
    assert exit_policy._material_reunderwriting_required(entry) is False
    assert client.submit_count == 0
