from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    PaperExecutionEvent,
    ResearchApproval,
    ResearchSnapshot,
    Security,
)
from quant_research.domain.enums import DetectorMaturity
from quant_research.domain.execution_schemas import PaperExecutionResponse, PaperPositionReviewInput
from quant_research.services.autonomous_trading import PositionExitPolicy
from quant_research.services.paper_case_checks import append_case_monitoring_observation
from quant_research.services.paper_execution import PaperExecutionError
from quant_research.services.paper_execution_read_model import PaperExecutionReadModel
from quant_research.services.paper_monitoring_controls import (
    approved_monitoring_controls,
    effective_monitoring_controls,
)
from quant_research.services.paper_position_reviews import PaperPositionReviewService
from tests.paper_execution_support import FakeExecutionClient, _settings
from tests.test_paper_execution_orders import _open_reviewable_entry, _seed_pre_coverage_authority
from tests.trade_ready_support import _finding, _valuation_assumptions, _workflow


def _narrative_entry(session: Session, *, legacy: bool = False):
    entry = _open_reviewable_entry(session)
    intent = session.get(ApprovedTradeIntentRecord, entry.trade_intent_id)
    assert intent is not None
    constraints = deepcopy(intent.risk_constraints)
    constraints["strategy"]["exit"]["falsifiers"] = ["Historical narrative thesis control."]
    if legacy:
        _seed_pre_coverage_authority(session, intent)
        constraints.pop("approval_lineage")
        constraints["strategy"]["entry"].pop("valuation_role")
        constraints["strategy"]["exit"].pop("evidence_deadline_at")
    # Test-only historical fixture, matching the retained pre-control records.
    session.execute(
        update(ApprovedTradeIntentRecord)
        .where(ApprovedTradeIntentRecord.id == intent.id)
        .values(risk_constraints=constraints)
    )
    session.commit()
    session.expire_all()
    return entry, intent


def _check(session, entry):
    payload = PaperExecutionReadModel(session).execution_payload(entry)
    PaperExecutionResponse.model_validate(payload)
    return payload["case_check"]


def _request(check, *, adopt=True):
    return {
        "outcome": "watch",
        "rationale": "Adopt existing approved controls while reviewing current evidence.",
        "typed_ticker": "TEST",
        "expected_review_input_hash": check["review_input_hash"],
        "next_evidence_deadline_at": datetime.now(UTC) + timedelta(days=7),
        "reviewer": "authenticated-test-reviewer",
        "expected_monitoring_controls_hash": (
            check["monitoring_controls_proposal"]["hash"] if adopt else None
        ),
    }


@pytest.mark.parametrize("legacy", [False, True])
def test_explicit_adoption_is_prospective_idempotent_and_retained(session, legacy):
    entry, intent = _narrative_entry(session, legacy=legacy)
    before = _check(session, entry)
    original = deepcopy(intent.risk_constraints)
    assert before["data_quality"]["executable_falsifiers"] == 0
    assert "current_monitoring_controls_incomplete" in before["reasons"]
    proposal = before["monitoring_controls_proposal"]
    assert proposal["frozen_downside_price"] == str(
        original["strategy"]["exit"]["downside_review_price"]
    )
    service = PaperPositionReviewService(session)
    request = _request(before)
    PaperPositionReviewInput.model_validate({k: v for k, v in request.items() if k != "reviewer"})
    reviewed = service.review(entry.id, **request)["case_check"]
    assert reviewed["review_required"] is False
    assert reviewed["latest_position_review"]["current"] is True
    assert reviewed["monitoring_controls"] == proposal
    assert reviewed["data_quality"]["executable_falsifiers"] == 2
    assert reviewed["entry_expectations"] == before["entry_expectations"]
    assert reviewed["lineage"] == before["lineage"]
    assert intent.risk_constraints == original
    if legacy:
        assert reviewed["lineage"]["frozen_at_approval"] is False
        assert reviewed["unavailable_reason"] == "legacy_approval_lineage_unassessable"
    replayed = service.review(entry.id, **request)["case_check"]
    assert (
        replayed["latest_position_review"]["event_id"]
        == reviewed["latest_position_review"]["event_id"]
    )
    assert session.scalar(select(func.count()).select_from(PaperExecutionEvent)) == 1
    first_event = session.get(
        PaperExecutionEvent, UUID(reviewed["latest_position_review"]["event_id"])
    )
    assert first_event.payload["prior_position_review_id"] is None
    assert _check(session, entry)["review_required"] is False

    second = service.review(entry.id, **_request(reviewed, adopt=False))["case_check"]
    assert second["monitoring_controls"] == proposal
    assert second["review_required"] is False
    second_event = session.get(
        PaperExecutionEvent, UUID(second["latest_position_review"]["event_id"])
    )
    assert second_event.payload["prior_position_review_id"] == str(first_event.id)
    append_case_monitoring_observation(
        session,
        entry,
        trigger="fundamental_snapshot_changed",
        decision="review",
        observed={"source": "new-primary-fundamental"},
    )
    session.commit()
    reopened = _check(session, entry)
    assert reopened["review_required"] is True
    assert reopened["monitoring_controls"] == proposal
    assert intent.risk_constraints == original


@pytest.mark.parametrize("legacy", [False, True])
def test_missing_controls_cannot_be_waived_by_new_or_old_watch(session, legacy):
    entry, _ = _narrative_entry(session, legacy=legacy)
    check = _check(session, entry)
    with pytest.raises(PaperExecutionError, match="requires executable monitoring controls"):
        PaperPositionReviewService(session).review(entry.id, **_request(check, adopt=False))
    session.add(
        PaperExecutionEvent(
            execution_id=entry.id,
            event_hash="d" * 64,
            event_type="position_review_decision",
            event_at=datetime.now(UTC),
            payload={
                "schema_version": "position-review.v1",
                "outcome": "watch",
                "review_evidence_hash": check["review_evidence_hash"],
                "next_evidence_deadline_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
            },
        )
    )
    session.commit()
    current = _check(session, entry)
    assert current["review_required"] is True
    assert "current_monitoring_controls_incomplete" in current["reasons"]


@pytest.mark.parametrize("mismatch", ["hash", "rules", "identity"])
def test_altered_proposal_or_adopted_event_does_not_authorize_controls(session, mismatch):
    entry, intent = _narrative_entry(session)
    check = _check(session, entry)
    if mismatch == "hash":
        request = _request(check)
        request["expected_monitoring_controls_hash"] = "0" * 64
        with pytest.raises(PaperExecutionError, match="proposal changed"):
            PaperPositionReviewService(session).review(entry.id, **request)
        assert session.scalar(select(func.count()).select_from(PaperExecutionEvent)) == 0
    else:
        proposal = deepcopy(check["monitoring_controls_proposal"])
        if mismatch == "rules":
            proposal["falsifiers"][0]["threshold"] = "0.01"
        else:
            proposal["approval_id"] = "00000000-0000-0000-0000-000000000000"
        raw, adopted = effective_monitoring_controls(intent, {"monitoring_controls": proposal})
        assert adopted is None
        assert raw == intent.risk_constraints["strategy"]["exit"]["falsifiers"]


@pytest.mark.parametrize("downside", [None, "NaN", "Infinity", "-1", "0"])
def test_proposal_requires_existing_finite_positive_approved_downside(session, downside):
    _, intent = _narrative_entry(session)
    constraints = deepcopy(intent.risk_constraints)
    constraints["strategy"]["exit"]["downside_review_price"] = downside
    intent.risk_constraints = constraints
    assert approved_monitoring_controls(intent) is None
    session.rollback()


@pytest.mark.asyncio
async def test_adoption_does_not_override_break_or_trade(session):
    entry, _ = _narrative_entry(session)
    append_case_monitoring_observation(
        session,
        entry,
        trigger="case_rejected",
        decision="break",
        observed={"status": "rejected"},
    )
    session.commit()
    check = _check(session, entry)
    with pytest.raises(PaperExecutionError, match="triggered break"):
        PaperPositionReviewService(session).review(entry.id, **_request(check))
    client = FakeExecutionClient()
    assert (
        await PositionExitPolicy(session, _settings(), client)._exit_reason(entry)
        == "case_monitoring_break:case_rejected"
    )
    assert client.submit_count == 0


def test_new_research_reopens_adopted_review_without_replacing_approved_terms(session):
    entry, intent = _narrative_entry(session)
    reviewed = PaperPositionReviewService(session).review(
        entry.id, **_request(_check(session, entry))
    )["case_check"]
    security = session.get(Security, intent.security_id)
    assert security is not None
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    latest = workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    reopened = _check(session, entry)
    assert reopened["same_security_research"]["research_snapshot_id"] == str(latest.id)
    assert reopened["review_required"] is True
    assert reopened["monitoring_controls"] == reviewed["monitoring_controls"]
    assert "fundamental_revision_review" in reopened["triggered_falsifiers"]
    acknowledged = PaperPositionReviewService(session).review(
        entry.id, **_request(reopened, adopt=False)
    )["case_check"]
    assert acknowledged["review_required"] is False
    assert acknowledged["entry_expectations"] == reviewed["entry_expectations"]


def test_unavailable_source_price_basis_cannot_be_adopted(session):
    entry, intent = _narrative_entry(session)
    approval = session.get(ResearchApproval, intent.approval_id)
    research = session.get(ResearchSnapshot, approval.research_snapshot_id)
    payload = deepcopy(research.payload)
    # Keep the financial authority that approval coverage proofs bind; drop only price markers.
    payload["input_lineage"].pop("market_data_as_of", None)
    payload.pop("capital_structure_snapshot", None)
    session.execute(
        update(ResearchSnapshot).where(ResearchSnapshot.id == research.id).values(payload=payload)
    )
    session.commit()
    session.expire_all()
    check = _check(session, entry)
    assert check["monitoring_controls_proposal"] is None
    assert "approved_price_basis_unavailable" in check["monitoring_controls_proposal_failures"]


def test_harmless_price_changes_preserve_review_but_break_transitions_do_not(session):
    from decimal import Decimal

    from quant_research.domain.research_schemas import (
        PortfolioPositionInput,
        PortfolioSnapshotInput,
    )

    entry, intent = _narrative_entry(session)
    service = PaperPositionReviewService(session)
    reviewed = service.review(entry.id, **_request(_check(session, entry)))["case_check"]
    security = session.get(Security, intent.security_id)
    for price, broken in [(Decimal("9.10"), False), (Decimal("0.01"), True)]:
        security.last_price = price
        _workflow(session).ingest_portfolio(
            PortfolioSnapshotInput(
                as_of=datetime.now(UTC),
                nav=Decimal("100100"),
                cash=Decimal("100010"),
                positions=(
                    PortfolioPositionInput(
                        ticker="TEST", quantity=Decimal("10"), market_value=price * 10
                    ),
                ),
                source_metadata={
                    "source": "alpaca_paper",
                    "environment": "paper",
                    "authoritative": True,
                },
            )
        )
        check = _check(session, entry)
        assert check["review_input_hash"] != reviewed["review_input_hash"]
        if not broken:
            assert check["review_evidence_hash"] == reviewed["review_evidence_hash"]
            assert check["review_required"] is False
        else:
            assert check["review_evidence_hash"] != reviewed["review_evidence_hash"]
            assert check["recommended_monitoring_decision"] == "break"
            with pytest.raises(PaperExecutionError, match="downside threshold"):
                service.review(entry.id, **_request(check, adopt=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("adopt", [False, True])
async def test_original_and_adopted_rules_share_split_cash_basis_in_display_and_policy(
    session, monkeypatch, adopt
):
    from dataclasses import replace
    from decimal import Decimal

    from quant_research.services import autonomous_trading, paper_case_checks
    from quant_research.services.price_basis import current_frozen_price_basis

    entry, intent = (
        _narrative_entry(session)
        if adopt
        else (
            (entry := _open_reviewable_entry(session)),
            session.get(ApprovedTradeIntentRecord, entry.trade_intent_id),
        )
    )
    if adopt:
        PaperPositionReviewService(session).review(entry.id, **_request(_check(session, entry)))
    original_basis = current_frozen_price_basis(
        session, intent, price_as_of=datetime.now(UTC), source_cutoff=datetime.now(UTC)
    )
    assert original_basis.valuation_available
    # Isolate the shared consumers from the separately tested action ledger: after a
    # 2-for-1 split and $0.50 current-unit distribution both must use the same basis.
    adjusted = replace(original_basis, factor=Decimal("2"), cash_offset=Decimal("0.5"))
    monkeypatch.setattr(paper_case_checks, "frozen_price_basis", lambda *a, **k: adjusted)
    monkeypatch.setattr(autonomous_trading, "current_frozen_price_basis", lambda *a, **k: adjusted)
    check = _check(session, entry)
    rule = next(item for item in check["falsifiers"] if item.get("metric") == "paper_mark_price")
    expected = Decimal(str(rule["frozen_threshold"])) / 2 - Decimal("0.5")
    assert Decimal(str(rule["threshold"])) == expected
    if not adopt:
        assert check["entry_expectations"]["falsifiers"] == check["falsifiers"]
    else:
        assert check["entry_expectations"]["falsifiers"][0]["status"] == "not_evaluated"
    evaluated = []
    original_evaluate = autonomous_trading.evaluate_falsifiers

    def capture(*args, **kwargs):
        result = original_evaluate(*args, **kwargs)
        evaluated.extend(result)
        return result

    monkeypatch.setattr(autonomous_trading, "evaluate_falsifiers", capture)
    exit_policy = intent.risk_constraints["strategy"]["exit"]
    client = FakeExecutionClient()
    client.price = (
        Decimal(str(exit_policy["base_value_review_price"])) / 2 - Decimal("0.5") + expected
    ) / 2
    assert await PositionExitPolicy(session, _settings(), client)._exit_reason(entry) is None
    observed_rule = next(item for item in evaluated if item.get("metric") == "paper_mark_price")
    assert Decimal(str(observed_rule["threshold"])) == expected
    assert client.submit_count == 0


@pytest.mark.parametrize("missing_case", [False, True])
def test_keep_uses_current_evidence_without_requiring_impossible_legacy_history(
    session, missing_case
):
    from sqlalchemy import delete

    from quant_research.db.models import ResearchCase

    entry, intent = _narrative_entry(session, legacy=True)
    approval = session.get(ResearchApproval, intent.approval_id)
    session.execute(
        update(ResearchSnapshot)
        .where(ResearchSnapshot.id == approval.research_snapshot_id)
        .values(readiness_failures=[])
    )
    if missing_case:
        session.execute(
            delete(ResearchCase).where(ResearchCase.candidate_id == approval.candidate_id)
        )
    session.commit()
    session.expire_all()
    check = _check(session, entry)
    request = _request(check)
    request["outcome"] = "keep"
    if missing_case:
        with pytest.raises(PaperExecutionError, match="complete current evidence"):
            PaperPositionReviewService(session).review(entry.id, **request)
        watched = PaperPositionReviewService(session).review(entry.id, **_request(check))[
            "case_check"
        ]
        assert watched["review_required"] is True
        assert "current_research_case_unavailable" in watched["reasons"]
    else:
        kept = PaperPositionReviewService(session).review(entry.id, **request)["case_check"]
        assert kept["recommended_monitoring_decision"] == "keep"
        assert kept["review_required"] is False
        assert kept["lineage"]["frozen_at_approval"] is False
        assert kept["lineage"]["case_hash"] is None
