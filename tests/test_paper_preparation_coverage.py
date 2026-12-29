from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    Candidate,
    CandidatePublication,
    CandidateStatusTransition,
    CapitalStructureSnapshot,
    FundamentalSnapshot,
    PaperExecutionRecord,
    ResearchSnapshot,
    Security,
    WorkflowRun,
)
from quant_research.domain.enums import CandidateStatus
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.autonomous_research import (
    PREPARATION_BATCH_LIMIT,
    PREPARATION_WORKFLOW,
)
from quant_research.services.daily_queue import DailyQueuePublisher
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _add_test_security,
    _daily_queue_candidate,
    _settings,
)
from tests.test_research_query_scaling import _count_selects
from tests.trade_ready_support import _fixture_store, _valuation_assumptions


def _scored_pool(
    session: Session, count: int, *, blocked: bool = False, prefix: str = "POOL"
) -> list[Candidate]:
    candidates = []
    for index in range(count):
        ticker = f"{prefix}{index}"
        _add_test_security(session, ticker)
        candidate = _daily_queue_candidate(session, ticker)
        candidate.status = CandidateStatus.SCORED
        candidate.final_score = 100 - index
        if blocked:
            priority = dict(candidate.research_priority)
            priority.pop("preliminary_valuation")
            priority.pop("underwritten_target_assumptions")
            candidate.research_priority = priority
        candidates.append(candidate)
    session.commit()
    return candidates


def _service(session: Session, source: FakePortfolioSource | None = None) -> AutonomousPaperService:
    return AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        source or FakePortfolioSource(),
        object_store=_fixture_store(session),
    )


@pytest.mark.asyncio
async def test_prepares_beyond_five_display_picks_and_skips_untracked_holdings(
    session: Session,
) -> None:
    candidates = _scored_pool(session, 13)
    for candidate in candidates[3:5]:
        priority = dict(candidate.research_priority)
        priority.pop("preliminary_valuation")
        priority.pop("underwritten_target_assumptions")
        candidate.research_priority = priority
    session.commit()
    display = DailyQueuePublisher(session).publish()
    assert [candidate.id for candidate in display] == [candidate.id for candidate in candidates[:5]]
    publication_ids = list(session.scalars(select(CandidatePublication.id)))
    source = FakePortfolioSource()
    source.positions = {f"POOL{index}": Decimal("1") for index in range(3)}
    service = _service(session, source)

    result = await service.research.prepare_candidates()

    assert {item["candidate_id"] for item in result["prepared"]} == {
        str(candidate.id) for candidate in candidates[5:]
    }
    assert len(result["blocked"]) == 2
    # External holdings have no tracked entry/research lineage to authorize a review.
    assert result["review_prepared"] == []
    assert len(result["skipped"]) == 3
    assert list(session.scalars(select(CandidatePublication.id))) == publication_ids
    assert all(candidate.status == CandidateStatus.READY_FOR_REVIEW for candidate in candidates[5:])
    enrollments = list(
        session.scalars(
            select(CandidateStatusTransition).where(
                CandidateStatusTransition.workflow_name == PREPARATION_WORKFLOW
            )
        )
    )
    assert {transition.candidate_id for transition in enrollments} == {
        candidate.id for candidate in candidates[5:]
    }
    assert all(transition.previous_status == CandidateStatus.SCORED for transition in enrollments)
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0


@pytest.mark.asyncio
async def test_all_blocked_pool_rotates_and_late_fresh_candidate_is_not_starved(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates = _scored_pool(session, PREPARATION_BATCH_LIMIT + 3, blocked=True)
    selected_at = datetime.now(UTC)
    monkeypatch.setattr("quant_research.services.autonomous_research.utc_now", lambda: selected_at)
    service = _service(session)

    first = await service.research.prepare_candidates()
    second = await _service(session).research.prepare_candidates()

    first_ids = [item["candidate_id"] for item in first["blocked"]]
    second_ids = [item["candidate_id"] for item in second["blocked"]]
    assert len(first_ids) == len(second_ids) == PREPARATION_BATCH_LIMIT
    assert first_ids == [str(candidate.id) for candidate in candidates[:PREPARATION_BATCH_LIMIT]]
    assert second_ids[:3] == [
        str(candidate.id) for candidate in candidates[PREPARATION_BATCH_LIMIT:]
    ]
    assert set(first_ids + second_ids) == {str(candidate.id) for candidate in candidates}
    assert first["prepared"] == second["prepared"] == []
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 0
    assert service.research.approve_ready_candidates() == ([], [])

    _add_test_security(session, "LATE")
    late = _daily_queue_candidate(session, "LATE")
    late.status = CandidateStatus.SCORED
    late.final_score = 1
    session.commit()
    third = await _service(session).research.prepare_candidates()
    assert third["prepared"][0]["candidate_id"] == str(late.id)
    assert len(third["prepared"]) + len(third["blocked"]) == PREPARATION_BATCH_LIMIT
    snapshot = session.scalar(
        select(ResearchSnapshot).where(ResearchSnapshot.candidate_id == late.id)
    )
    assert snapshot is not None
    fourth = await _service(session).research.prepare_candidates()
    assert len(fourth["prepared"]) + len(fourth["blocked"]) == PREPARATION_BATCH_LIMIT
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0
    selections = list(
        session.scalars(
            select(WorkflowRun).where(WorkflowRun.workflow_name == PREPARATION_WORKFLOW)
        )
    )
    assert len(selections) == 4
    assert all(run.status == "succeeded" and run.finished_at is not None for run in selections)


@pytest.mark.asyncio
async def test_scored_eligibility_expiry_and_same_security_authority_are_preserved(
    session: Session,
) -> None:
    candidates = _scored_pool(session, 4)
    candidates[0].expires_at = datetime.now(UTC) - timedelta(seconds=1)
    candidates[1].research_priority = {}
    candidates[2].research_priority = dict(candidates[2].research_priority) | {
        "economic_mechanism": ""
    }
    session.commit()
    service = _service(session)
    result = await service.research.prepare_candidates()
    assert [item["candidate_id"] for item in result["prepared"]] == [str(candidates[3].id)]
    assert all(candidate.status == CandidateStatus.SCORED for candidate in candidates[:3])
    approved, blocked = service.research.approve_ready_candidates()
    assert len(approved) == 1 and blocked == []
    sibling = _daily_queue_candidate(session, "POOL3")
    sibling.status = CandidateStatus.SCORED
    session.commit()
    retry = await service.research.prepare_candidates()
    assert retry["prepared"] == retry["blocked"] == []
    assert sibling.status == CandidateStatus.SCORED
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 1


@pytest.mark.asyncio
async def test_older_scored_finding_does_not_resurface_after_newer_case_finishes(
    session: Session,
) -> None:
    older = _daily_queue_candidate(session)
    newer = _daily_queue_candidate(session)
    older.status = CandidateStatus.SCORED
    newer.status = CandidateStatus.APPROVED_TRADE_INTENT
    session.commit()
    result = await _service(session).research.prepare_candidates()
    assert result["prepared"] == result["blocked"] == []
    assert older.status == CandidateStatus.SCORED
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 0


@pytest.mark.asyncio
async def test_scored_enrollment_reuses_immutable_research_and_completes_risk_transition(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = _service(session)
    first = await service.research.prepare_candidates()
    snapshot_id = first["prepared"][0]["research_snapshot_id"]
    candidate.status = CandidateStatus.SCORED
    session.commit()

    second = await service.research.prepare_candidates()

    assert second["prepared"][0]["research_snapshot_id"] == snapshot_id
    assert candidate.status == CandidateStatus.READY_FOR_REVIEW
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0


def _refresh_fundamental(session: Session, candidate: Candidate, **clocks) -> FundamentalSnapshot:
    previous = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == candidate.security_id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    snapshot = FundamentalSnapshot(
        security_id=candidate.security_id,
        as_of=clocks.pop("as_of", datetime.now(UTC)),
        fiscal_period=previous.fiscal_period,
        metrics=deepcopy(previous.metrics),
        source_document_ids=previous.source_document_ids,
        calculation_version=previous.calculation_version,
        **clocks,
    )
    session.add(snapshot)
    session.commit()
    return snapshot


@pytest.mark.asyncio
async def test_current_source_renewal_precedes_large_first_time_pool_and_keeps_price_gate(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    security = session.get(Security, candidate.security_id)
    candidate.research_priority = dict(candidate.research_priority) | {
        "underwritten_target_assumptions": _valuation_assumptions(
            security, base_value_per_share=Decimal("5"), downside_value_per_share=Decimal("2")
        )
    }
    session.commit()
    service = _service(session)
    await service.research.prepare_candidates()
    historical = session.scalar(
        select(ResearchSnapshot).where(ResearchSnapshot.candidate_id == candidate.id)
    )
    retained = deepcopy(historical.payload)
    current = _refresh_fundamental(session, candidate)
    ordinary = _scored_pool(session, 13, blocked=True, prefix="NEW")

    result = await service.research.prepare_candidates()

    assert [item["candidate_id"] for item in result["prepared"]] == [str(candidate.id)]
    assert len(result["prepared"]) + len(result["blocked"]) == PREPARATION_BATCH_LIMIT
    assert [item["candidate_id"] for item in result["blocked"]] == [
        str(item.id) for item in ordinary[: PREPARATION_BATCH_LIMIT - 1]
    ]
    renewed = session.scalar(
        select(ResearchSnapshot)
        .where(ResearchSnapshot.candidate_id == candidate.id)
        .order_by(ResearchSnapshot.version.desc())
    )
    assert renewed.version == historical.version + 1
    assert renewed.payload["input_lineage"]["fundamental_snapshot_id"] == str(current.id)
    assert historical.payload == retained
    approved, blocked = service.research.approve_ready_candidates()
    assert approved == []
    assert "research_not_based_on_latest_fundamental_snapshot" not in blocked[0]["reason"]
    assert "current_price_above_two_to_one_entry_ceiling" in blocked[0]["reason"]
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 0


@pytest.mark.asyncio
async def test_failed_same_input_renewal_rotates_but_new_identity_reopens_priority(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = _service(session)
    await service.research.prepare_candidates()
    refreshed = _refresh_fundamental(session, candidate)
    priority = dict(candidate.research_priority)
    priority.pop("preliminary_valuation")
    priority.pop("underwritten_target_assumptions")
    candidate.research_priority = priority
    session.commit()
    _scored_pool(session, 21, blocked=True)

    first = await service.research.prepare_candidates()
    second = await service.research.prepare_candidates()

    assert first["blocked"][0]["candidate_id"] == str(candidate.id)
    assert str(candidate.id) not in {item["candidate_id"] for item in second["blocked"]}
    selected = session.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_name == PREPARATION_WORKFLOW)
        .order_by(WorkflowRun.started_at.desc())
    )
    assert len(selected.metrics["selected_candidate_ids"]) == PREPARATION_BATCH_LIMIT
    changed = _refresh_fundamental(session, candidate)
    assert changed.id != refreshed.id
    third = await service.research.prepare_candidates()
    assert third["blocked"][0]["candidate_id"] == str(candidate.id)
    fourth = await service.research.prepare_candidates()
    # The same failed input can re-enter only in ordinary rotation, after the
    # remaining first-time and less-attempted failures, never as the first renewal.
    assert fourth["blocked"][0]["candidate_id"] != str(candidate.id)


@pytest.mark.asyncio
async def test_many_renewals_keep_half_the_batch_for_ordinary_progress(session: Session) -> None:
    renewals = _scored_pool(session, 7)
    service = _service(session)
    assert len((await service.research.prepare_candidates())["prepared"]) == 7
    for candidate in renewals:
        _refresh_fundamental(session, candidate)
    ordinary = _scored_pool(session, 13, blocked=True, prefix="NEW")

    result = await service.research.prepare_candidates()

    assert [item["candidate_id"] for item in result["prepared"]] == [
        str(candidate.id) for candidate in renewals[:5]
    ]
    assert [item["candidate_id"] for item in result["blocked"]] == [
        str(candidate.id) for candidate in ordinary[:5]
    ]
    later = await service.research.prepare_candidates()
    assert [item["candidate_id"] for item in later["prepared"]] == [
        str(candidate.id) for candidate in renewals[5:]
    ]
    assert len(later["prepared"]) + len(later["blocked"]) == PREPARATION_BATCH_LIMIT


@pytest.mark.asyncio
async def test_one_privileged_sibling_preserves_ordinary_sibling_and_unique_candidates(
    session: Session,
) -> None:
    first = _daily_queue_candidate(session)
    sibling = _daily_queue_candidate(session)
    service = _service(session)
    assert len((await service.research.prepare_candidates())["prepared"]) == 2
    _refresh_fundamental(session, first)
    ordinary = _scored_pool(session, 4, blocked=True)

    result = await service.research.prepare_candidates()

    selection = session.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_name == PREPARATION_WORKFLOW)
        .order_by(WorkflowRun.started_at.desc())
    )
    ids = selection.metrics["selected_candidate_ids"]
    assert ids == [str(first.id), *(str(candidate.id) for candidate in ordinary), str(sibling.id)]
    assert len(set(ids)) == len(ids) == 6
    assert len(result["prepared"]) == 2 and len(result["blocked"]) == 4
    assert set(selection.metrics["selected_input_observations"]) == set(ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["ordinary_ready", "first_time_scored", "privileged_ready"])
async def test_selected_identity_handles_late_commit_with_earlier_source_and_insert_clocks(
    session: Session,
    path: str,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = _service(session)
    if path == "first_time_scored":
        candidate.status = CandidateStatus.SCORED
        session.commit()
    else:
        await service.research.prepare_candidates()
        if path == "privileged_ready":
            _refresh_fundamental(session, candidate)
    await service.research.prepare_candidates()
    selection = session.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_name == PREPARATION_WORKFLOW)
        .order_by(WorkflowRun.started_at.desc())
    )
    observed_identity = selection.metrics["selected_input_observations"][str(candidate.id)]
    current = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == candidate.security_id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    assert observed_identity[0] == str(current.id)
    earlier_clock = current.as_of.replace(tzinfo=UTC) + timedelta(microseconds=1)
    assert earlier_clock < selection.started_at.replace(tzinfo=UTC)
    # Emulate B becoming visible after the A attempt despite an earlier insert
    # clock. Exact observed identity, rather than timestamps, reopens renewal.
    late_commit = _refresh_fundamental(
        session, candidate, as_of=earlier_clock, created_at=earlier_clock
    )
    _scored_pool(session, 13, blocked=True)

    result = await service.research.prepare_candidates()

    assert [item["candidate_id"] for item in result["prepared"]] == [str(candidate.id)]
    latest = session.scalar(
        select(ResearchSnapshot)
        .where(ResearchSnapshot.candidate_id == candidate.id)
        .order_by(ResearchSnapshot.version.desc())
    )
    assert latest.payload["input_lineage"]["fundamental_snapshot_id"] == str(late_commit.id)


@pytest.mark.asyncio
async def test_selection_observation_is_not_writer_consumption_or_policy_evidence(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = _service(session)
    await service.research.prepare_candidates()
    selected_source = _refresh_fundamental(session, candidate)
    _scored_pool(session, 13, blocked=True)
    original = service.research._prepare_candidate
    consumed = []

    def change_after_selection(selected, *args, **kwargs):
        if selected.id == candidate.id:
            consumed.append(_refresh_fundamental(session, candidate))
        return original(selected, *args, **kwargs)

    monkeypatch.setattr(service.research, "_prepare_candidate", change_after_selection)
    await service.research.prepare_candidates()
    selection = session.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_name == PREPARATION_WORKFLOW)
        .order_by(WorkflowRun.started_at.desc())
    )
    latest = session.scalar(
        select(ResearchSnapshot)
        .where(ResearchSnapshot.candidate_id == candidate.id)
        .order_by(ResearchSnapshot.version.desc())
    )
    assert selection.metrics["selected_input_observations"][str(candidate.id)][0] == str(
        selected_source.id
    )
    assert latest.payload["input_lineage"]["fundamental_snapshot_id"] == str(consumed[0].id)
    _refresh_fundamental(session, candidate)
    approved, blocked = service.research.approve_ready_candidates()
    assert approved == []
    assert "research_not_based_on_latest_fundamental_snapshot" in blocked[0]["reason"]
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0


@pytest.mark.asyncio
async def test_unchanged_ready_case_does_not_displace_first_time_cases(session: Session) -> None:
    _daily_queue_candidate(session)
    service = _service(session)
    await service.research.prepare_candidates()
    ordinary = _scored_pool(session, 13, blocked=True)

    result = await service.research.prepare_candidates()

    assert result["prepared"] == []
    assert [item["candidate_id"] for item in result["blocked"]] == [
        str(candidate.id) for candidate in ordinary[:PREPARATION_BATCH_LIMIT]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["gate", "expired", "held"])
async def test_changed_ready_case_preserves_admission_and_held_exclusions(
    session: Session,
    boundary: str,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = _service(session)
    await service.research.prepare_candidates()
    _refresh_fundamental(session, candidate)
    source = FakePortfolioSource()
    restriction = None
    if boundary == "gate":
        restriction = set()
    elif boundary == "expired":
        candidate.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    else:
        source.positions = {"TEST": Decimal("1")}

    result = await _service(session, source).research.prepare_candidates(
        allowed_security_ids=restriction
    )

    assert result["prepared"] == result["blocked"] == []
    assert session.scalar(select(func.count()).select_from(ResearchSnapshot)) == 1
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("clock", ["fundamental", "capital", "market"])
async def test_future_input_does_not_gain_privilege_or_policy_authority(
    session: Session,
    clock: str,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = _service(session)
    await service.research.prepare_candidates()
    future = datetime.now(UTC) + timedelta(days=1)
    if clock == "fundamental":
        _refresh_fundamental(session, candidate, as_of=future)
    elif clock == "capital":
        prior = session.scalar(
            select(CapitalStructureSnapshot)
            .where(CapitalStructureSnapshot.security_id == candidate.security_id)
            .order_by(CapitalStructureSnapshot.as_of.desc())
        )
        session.add(
            CapitalStructureSnapshot(
                **{
                    column.name: getattr(prior, column.name)
                    for column in CapitalStructureSnapshot.__table__.columns
                    if column.name not in {"id", "as_of", "created_at"}
                },
                as_of=future,
            )
        )
        session.commit()
    else:
        session.get(Security, candidate.security_id).market_data_as_of = future
        session.commit()
    ordinary = _scored_pool(session, 13, blocked=True)

    result = await service.research.prepare_candidates()

    assert result["prepared"] == []
    assert [item["candidate_id"] for item in result["blocked"]] == [
        str(item.id) for item in ordinary[:PREPARATION_BATCH_LIMIT]
    ]
    approved, blocked = service.research.approve_ready_candidates()
    assert approved == [] and len(blocked) == 1
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "offset", [timedelta(days=1), -timedelta(days=30)], ids=["future", "stale"]
)
async def test_actual_writer_and_policy_refuse_future_or_stale_market_clock(
    session: Session,
    offset: timedelta,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = _service(session)
    await service.research.prepare_candidates()
    security = session.get(Security, candidate.security_id)
    security.market_data_as_of = datetime.now(UTC) + offset
    session.commit()

    # Even an ordinary selection must pass the real writer and POLICY gates.
    renewed = await service.research.prepare_candidates()
    assert renewed["prepared"] == [] and len(renewed["blocked"]) == 1
    approved, blocked = service.research.approve_ready_candidates()

    assert approved == []
    assert "stale_current_review_price" in blocked[0]["reason"]
    assert session.scalar(select(func.count()).select_from(ApprovedTradeIntentRecord)) == 0
    assert session.scalar(select(func.count()).select_from(PaperExecutionRecord)) == 0


@pytest.mark.asyncio
async def test_legacy_selection_without_tuple_uses_conservative_attempt_clock(
    session: Session,
) -> None:
    candidate = _daily_queue_candidate(session)
    service = _service(session)
    await service.research.prepare_candidates()
    selection = session.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_name == PREPARATION_WORKFLOW)
        .order_by(WorkflowRun.started_at.desc())
    )
    selection.metrics = {"selected_candidate_ids": [str(candidate.id)]}
    session.commit()
    prior = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == candidate.security_id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    earlier = prior.as_of.replace(tzinfo=UTC) + timedelta(microseconds=1)
    assert earlier < selection.started_at.replace(tzinfo=UTC)
    _refresh_fundamental(session, candidate, as_of=earlier, created_at=earlier)
    _scored_pool(session, 13, blocked=True)
    assert (await service.research.prepare_candidates())["prepared"] == []
    _refresh_fundamental(session, candidate)
    result = await service.research.prepare_candidates()
    assert [item["candidate_id"] for item in result["prepared"]] == [str(candidate.id)]


@pytest.mark.asyncio
async def test_renewal_query_count_is_constant_as_ready_pool_grows(session: Session) -> None:
    ready = _scored_pool(session, 8)
    service = _service(session)
    await service.research.prepare_candidates()
    for candidate in ready:
        _refresh_fundamental(session, candidate)

    one_count, one = _count_selects(
        session, lambda: service.research._fair_preparation_batch(ready[:1])
    )
    many_count, many = _count_selects(
        session, lambda: service.research._fair_preparation_batch(ready)
    )

    assert len(one) == 1 and len(many) == 8
    assert one_count == many_count == 2
    # Selected first-time observations also use one set-based read, never one per case.
    first_time = _scored_pool(session, 10, blocked=True, prefix="NEW")
    observed_count, observations = _count_selects(
        session, lambda: service.research._preparation_input_observations(first_time)
    )
    assert observed_count == 1 and len(observations) == 10
