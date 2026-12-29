from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import respx
from httpx import Response
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from quant_research.db.models import Document, FundamentalSnapshot, Security, WorkflowRun
from quant_research.services import autonomous_research, research_recovery
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.entry_priority import PaperEntryQueueService
from quant_research.services.research_recovery import DAILY_RESEARCH_STAGES
from quant_research.services.sec_filing_evidence import (
    issuer_filing_manifest_hash,
    persist_issuer_filing_manifest,
)
from quant_research.storage import MemoryObjectStore
from tests import test_sec_filing_evidence
from tests.paper_execution_support import (
    FakeExecutionClient,
    FakePortfolioSource,
    _add_test_security,
    _approved_intent,
    _daily_queue_candidate,
    _settings,
)
from tests.test_sec_filing_evidence import _clock_headers, _fetch_manifest
from tests.trade_ready_support import _fixture_store


@pytest.fixture
async def partial_research(session: Session, monkeypatch: pytest.MonkeyPatch):
    candidate = _daily_queue_candidate(session)
    sibling = _add_test_security(session, "BACKLOG")
    _daily_queue_candidate(session, sibling.ticker)
    from sqlalchemy import delete

    # BACKLOG intentionally has no completed financial acquisition in this fixture.
    session.execute(
        delete(FundamentalSnapshot).where(FundamentalSnapshot.security_id == sibling.id)
    )
    security = session.get(Security, candidate.security_id)
    now = datetime.now(UTC) + timedelta(minutes=5)
    monkeypatch.setattr(autonomous_research, "utc_now", lambda: now)
    monkeypatch.setattr(research_recovery, "utc_now", lambda: now)
    monkeypatch.setattr("quant_research.clock.SystemClock.now", lambda self: now)
    observed = (now - timedelta(minutes=1)).replace(microsecond=0)
    previous = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    source_entries = previous.metrics["sec_filing_evidence_manifest"]["documents"]
    source_documents = [
        session.get(Document, UUID(entry["document_id"])) for entry in source_entries
    ]
    store = _fixture_store(session)
    originals = {doc.canonical_url: store.objects[doc.object_key] for doc in source_documents}
    submissions = test_sec_filing_evidence._submissions(observed)
    submissions["cik"] = security.cik
    recent = submissions["filings"]["recent"]
    # Newly listed filings have distinct accessions from the retained cash originals.
    recent["accessionNumber"] = [
        accession[:-6] + str(900000 + int(accession[-6:]))
        for accession in recent["accessionNumber"]
    ]
    for entry in source_entries:
        recent["accessionNumber"].append(entry["accession"])
        recent["form"].append(entry["form"])
        recent["acceptanceDateTime"].append(entry["accepted_at"])
        recent["primaryDocument"].append(entry["primary_document"])
    with respx.mock, monkeypatch.context() as source_listing:
        source_listing.setattr(test_sec_filing_evidence, "_submissions", lambda _: submissions)
        respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
            side_effect=lambda request: Response(
                200,
                content=originals.get(
                    str(request.url), b"<html><p>Routine current filing.</p></html>"
                ),
            )
        )
        manifest, fetched = await _fetch_manifest(security, observed)
    payload = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        fetched,
        clock_headers=_clock_headers(security, manifest, observed),
    )
    assert payload["complete"] is True
    fundamental = FundamentalSnapshot(
        security_id=security.id,
        as_of=observed,
        fiscal_period="partial-gate-test",
        metrics=previous.metrics | {"sec_filing_evidence_manifest": payload},
        source_document_ids=[],
        calculation_version=previous.calculation_version,
    )
    session.add(fundamental)
    target, _ = research_recovery.latest_research_session_due(now)
    runs = {}
    for index, stage in enumerate(DAILY_RESEARCH_STAGES):
        finished = now - timedelta(seconds=40 - index * 5)
        metrics = {"research_session": target.isoformat()}
        if stage == "daily_fundamental_refresh":
            metrics |= {
                "backlog_remaining": True,
                "completed_security_ids": [str(security.id), str(sibling.id)],
                "retry_security_ids": [str(sibling.id)],
                "remaining_security_ids": [],
                "inputs_changed": False,
            }
        run = WorkflowRun(
            workflow_name=stage,
            status="blocked" if index == 2 else "succeeded",
            started_at=finished - timedelta(seconds=1),
            finished_at=finished,
            metrics=metrics,
        )
        session.add(run)
        runs[stage] = run
    session.commit()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    return service, security, sibling, fundamental, runs, now


def test_partial_gate_admits_authenticated_issuer_and_excludes_failed_sibling(partial_research):
    service, security, sibling, _, _, _ = partial_research
    gate = service.research.daily_research_gate()
    assert gate["status"] == "partial"
    assert gate["eligible_security_ids"] == [str(security.id)]
    assert str(sibling.id) not in gate["eligible_security_ids"]
    assert not research_recovery.daily_research_recovery(service.research.session).complete


def _overlapping_refresh(session, runs, now, completed_stages=3):
    refresh = {}
    for index, stage in enumerate(DAILY_RESEARCH_STAGES[2:]):
        original = runs[stage]
        started = now - timedelta(seconds=12 - index * 3)
        refresh[stage] = WorkflowRun(
            workflow_name=stage,
            started_at=started,
            finished_at=started + timedelta(seconds=1) if index < completed_stages else None,
            status=original.status if index < completed_stages else "running",
            metrics=original.metrics,
        )
        session.add(refresh[stage])
        if index == completed_stages:
            break
    session.commit()
    return refresh


@pytest.mark.parametrize("completed_stages", [1, 2, 3])
def test_partial_gate_preserves_coherent_cohort_during_downstream_refresh(
    partial_research, session: Session, completed_stages: int
):
    service, security, _, _, runs, now = partial_research
    _overlapping_refresh(session, runs, now, completed_stages)
    gate = service.research.daily_research_gate()
    assert gate["status"] == "partial"
    assert gate["eligible_security_ids"] == [str(security.id)]


async def test_partial_overlap_excludes_new_issuer_input_without_blocking_unchanged_sibling(
    partial_research, session: Session, monkeypatch: pytest.MonkeyPatch
):
    service, security, sibling, fundamental, runs, now = partial_research
    # These fictional filings belong to another issuer, not the shared cash-source fixture.
    sibling.cik = "0000123457"
    observed = fundamental.as_of
    submissions = test_sec_filing_evidence._submissions(observed)
    submissions["cik"] = sibling.cik
    submissions["filings"]["recent"]["accessionNumber"] = [
        f"{sibling.cik}-26-000002",
        f"{sibling.cik}-26-000001",
    ]
    monkeypatch.setattr(test_sec_filing_evidence, "_submissions", lambda _: submissions)
    with respx.mock:
        respx.get(url__startswith="https://www.sec.gov/Archives/edgar/data/").mock(
            return_value=Response(200, text="<html><p>Unchanged sibling filing body.</p></html>")
        )
        manifest, fetched = await _fetch_manifest(sibling, observed)
    payload = persist_issuer_filing_manifest(
        session,
        MemoryObjectStore(),
        sibling,
        manifest,
        fetched,
        clock_headers=_clock_headers(sibling, manifest, observed),
    )
    assert payload["complete"] is True, payload
    session.add(
        FundamentalSnapshot(
            security_id=sibling.id,
            as_of=observed,
            fiscal_period=fundamental.fiscal_period,
            metrics=fundamental.metrics | {"sec_filing_evidence_manifest": payload},
            source_document_ids=[],
            calculation_version="fixture.v1",
        )
    )
    checkpoint = runs["daily_fundamental_refresh"]
    checkpoint.metrics = checkpoint.metrics | {"retry_security_ids": []}
    _overlapping_refresh(session, runs, now)
    assert set(service.research.daily_research_gate()["eligible_security_ids"]) == {
        str(security.id),
        str(sibling.id),
    }
    session.add(
        FundamentalSnapshot(
            security_id=security.id,
            as_of=now - timedelta(seconds=10),
            fiscal_period=fundamental.fiscal_period,
            metrics=fundamental.metrics,
            source_document_ids=[],
            calculation_version="fixture.v1",
        )
    )
    session.commit()
    assert service.research.daily_research_gate()["eligible_security_ids"] == [str(sibling.id)]


@pytest.mark.parametrize("stage", DAILY_RESEARCH_STAGES)
@pytest.mark.parametrize("failure", ["failed", "future", "inverted", "missing_finish"])
def test_partial_overlap_does_not_hide_invalid_latest_terminal_stage(
    partial_research, session: Session, stage: str, failure: str
):
    service, _, _, _, runs, now = partial_research
    refresh = _overlapping_refresh(session, runs, now)
    run = refresh.get(stage, runs[stage])
    run.status = "succeeded"
    run.finished_at = now - timedelta(seconds=1)
    if failure == "failed":
        run.status = "failed"
    elif failure == "future":
        run.finished_at = now + timedelta(seconds=1)
    elif failure == "inverted":
        run.finished_at = run.started_at - timedelta(seconds=1)
    else:
        run.finished_at = None
    session.commit()
    assert service.research._partially_ready_security_ids(run.metrics["research_session"]) is None


@pytest.mark.parametrize("stage", DAILY_RESEARCH_STAGES[3:-1])
@pytest.mark.parametrize(
    "failure", ["failed", "inverted", "missing_finish", "late_finish", "wrong_session", "missing"]
)
def test_partial_overlap_revalidates_selected_historical_dependency(
    partial_research, session: Session, stage: str, failure: str
):
    service, _, _, _, runs, now = partial_research
    _overlapping_refresh(session, runs, now)
    run = runs[stage]
    if failure in {"failed", "inverted", "missing_finish", "late_finish"}:
        session.add(
            WorkflowRun(
                workflow_name=stage,
                started_at=run.started_at - timedelta(microseconds=2),
                finished_at=run.started_at - timedelta(microseconds=1),
                status="succeeded",
                metrics=run.metrics,
            )
        )
    if failure == "failed":
        run.status = "failed"
    elif failure == "inverted":
        run.started_at = run.finished_at + timedelta(microseconds=1)
    elif failure == "missing_finish":
        run.finished_at = None
    elif failure == "late_finish":
        run.finished_at = now - timedelta(seconds=13)
    elif failure == "wrong_session":
        run.metrics = run.metrics | {"research_session": "2000-01-01"}
    else:
        session.delete(run)
    session.commit()
    assert service.research.daily_research_gate()["status"] == "blocked"


@pytest.mark.parametrize("newer_input", [False, True])
def test_targeted_refresh_gate_observes_authenticated_scan_cutoff(
    partial_research, session: Session, newer_input
):
    service, security, _, fundamental, runs, now = partial_research
    original = runs["daily_fundamental_refresh"]
    original.metrics |= {"status": "blocked_fundamental_backlog"}
    if newer_input:
        session.add(
            FundamentalSnapshot(
                security_id=security.id,
                as_of=now - timedelta(seconds=10),
                fiscal_period="targeted-cutoff-test",
                metrics=fundamental.metrics,
                source_document_ids=[],
                calculation_version="fixture.v1",
            )
        )
    session.add(
        WorkflowRun(
            workflow_name=original.workflow_name,
            started_at=now - timedelta(seconds=9),
            finished_at=now - timedelta(seconds=8),
            status="blocked",
            metrics=original.metrics | {"requested_retry_security_ids": [str(security.id)]},
        )
    )
    session.commit()
    gate = service.research.daily_research_gate()
    assert gate["eligible_security_ids"] == ([] if newer_input else [str(security.id)])


@pytest.mark.parametrize(
    "cached_status", ["degraded_cached_alpaca_reference", "degraded_cached_sec_reference"]
)
@pytest.mark.parametrize("native_baseline", [False, True])
def test_cached_reference_retries_preserve_original_partial_issuer_authority(
    partial_research, session: Session, cached_status, native_baseline
):
    service, security, sibling, _, runs, now = partial_research
    original = runs["daily_reference_refresh"]
    original.metrics = original.metrics | {"status": "ok" if native_baseline else cached_status}
    retry = WorkflowRun(
        workflow_name=original.workflow_name,
        started_at=now - timedelta(seconds=2),
        finished_at=now - timedelta(seconds=1),
        status="succeeded",
        metrics=original.metrics | {"status": cached_status, "identity_changes": 0},
    )
    session.add(retry)
    session.commit()
    receipts = [(run.id, run.started_at, run.finished_at, run.metrics) for run in (original, retry)]
    gate = service.research.daily_research_gate()
    assert gate["status"] == "partial"
    assert gate["eligible_security_ids"] == [str(security.id)]
    assert str(sibling.id) not in gate["eligible_security_ids"]
    assert not research_recovery.daily_research_recovery(session, now).complete
    assert receipts == [
        (run.id, run.started_at, run.finished_at, run.metrics) for run in (original, retry)
    ]


@pytest.mark.parametrize(
    "outcome", ["native", "failed", "future", "unfinished", "invalid_terminal", "other_session"]
)
def test_cached_reference_baseline_preserves_reference_guards(
    partial_research, session: Session, outcome
):
    service, security, _, _, runs, now = partial_research
    original = runs["daily_reference_refresh"]
    original.metrics = original.metrics | {"status": "degraded_cached_alpaca_reference"}
    session.add(
        WorkflowRun(
            workflow_name=original.workflow_name,
            started_at=now,
            finished_at=(
                None
                if outcome in {"unfinished", "invalid_terminal"}
                else now + timedelta(seconds=1)
                if outcome == "future"
                else now
            ),
            status="running"
            if outcome == "unfinished"
            else "failed"
            if outcome == "failed"
            else "succeeded",
            metrics=original.metrics
            | {
                "status": "ok" if outcome == "native" else "degraded_cached_alpaca_reference",
                "identity_changes": 0,
                "research_session": "2000-01-01"
                if outcome == "other_session"
                else original.metrics["research_session"],
            },
        )
    )
    session.commit()
    expected = {security.id} if outcome in {"unfinished", "other_session"} else None
    assert (
        service.research._partially_ready_security_ids(original.metrics["research_session"])
        == expected
    )


@pytest.mark.parametrize("overlap", [False, True])
def test_partial_gate_materialization_is_bounded_by_stages(
    partial_research, session: Session, overlap: bool
):
    service, security, _, _, runs, now = partial_research
    if overlap:
        _overlapping_refresh(session, runs, now)
    for stage, latest in runs.items():
        for index in range(60):
            session.add(
                WorkflowRun(
                    workflow_name=stage,
                    started_at=latest.started_at - timedelta(minutes=index + 1),
                    finished_at=latest.finished_at - timedelta(minutes=index + 1),
                    status="failed",
                    metrics=latest.metrics | {"diagnostics": "x" * 10_000},
                )
            )
    target = runs["daily_fundamental_refresh"].metrics["research_session"]
    session.commit()
    session.expunge_all()
    selected = []

    def observe(state):
        if "workflow_runs" in str(state.statement):
            result = state.invoke_statement().freeze()
            selected.extend(result.data)
            return result()
        return None

    event.listen(session, "do_orm_execute", observe, retval=True)
    try:
        assert service.research._partially_ready_security_ids(target) == {security.id}
    finally:
        event.remove(session, "do_orm_execute", observe)
    # Latest policy deferral adds one narrow row, independent of retry history.
    assert len(selected) == len(DAILY_RESEARCH_STAGES) + 1 + (2 if overlap else 0)
    assert len(repr(selected)) < 3_000
    assert not any(isinstance(row, WorkflowRun) for row in session.identity_map.values())


@pytest.mark.parametrize(
    "failure", ["failed", "future", "unfinished", "invalid_terminal", "old_session"]
)
def test_partial_gate_uses_latest_finished_stage_in_session(
    partial_research, session: Session, failure: str
):
    service, security, _, _, runs, now = partial_research
    stage = "after_close_universe_scans"
    session.add(
        WorkflowRun(
            workflow_name=stage,
            started_at=now,
            finished_at=(
                None
                if failure in {"unfinished", "invalid_terminal"}
                else now + timedelta(seconds=1)
                if failure == "future"
                else now
            ),
            status="running"
            if failure == "unfinished"
            else "succeeded"
            if failure == "future"
            else "failed",
            metrics={
                "research_session": "2000-01-01"
                if failure == "old_session"
                else runs[stage].metrics["research_session"]
            },
        )
    )
    session.commit()
    target = runs[stage].metrics["research_session"]
    expected = {security.id} if failure in {"unfinished", "old_session"} else None
    assert service.research._partially_ready_security_ids(target) == expected


def test_partial_gate_tied_start_times_use_deterministic_latest_failure(
    partial_research, session: Session
):
    service, _, _, _, runs, _ = partial_research
    previous = runs["after_close_universe_scans"]
    session.add(
        WorkflowRun(
            id=UUID(int=2**128 - 1),
            workflow_name=previous.workflow_name,
            started_at=previous.started_at,
            finished_at=previous.finished_at,
            status="failed",
            metrics=previous.metrics,
        )
    )
    session.commit()
    assert (
        service.research._partially_ready_security_ids(previous.metrics["research_session"]) is None
    )


@pytest.mark.parametrize("unavailable", [None, 0, False, "bad", {}, [0], [None], [False]])
def test_partial_gate_rejects_malformed_optional_checkpoint(
    partial_research, session: Session, unavailable
):
    service, _, _, _, runs, _ = partial_research
    checkpoint = runs["daily_fundamental_refresh"]
    checkpoint.metrics = checkpoint.metrics | {"unavailable_companyfacts_security_ids": unavailable}
    session.commit()
    assert (
        service.research._partially_ready_security_ids(checkpoint.metrics["research_session"])
        == set()
    )


@pytest.mark.parametrize(
    "failure",
    [
        "incomplete_manifest",
        "tampered_manifest",
        "tampered_entry",
        "malformed_checkpoint",
        "missing_retry_proof",
        "stale_manifest",
        "new_generation",
        "retry",
        "remaining",
        "unavailable",
        "new_filing",
        "action_due",
    ],
)
@pytest.mark.parametrize("refresh", ["none", "cached_reference", "downstream_overlap"])
def test_partial_gate_fails_closed_per_issuer(
    partial_research,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    refresh: str,
):
    service, security, _, fundamental, runs, now = partial_research
    if refresh == "downstream_overlap":
        _overlapping_refresh(session, runs, now)
    if refresh == "cached_reference":
        reference = runs["daily_reference_refresh"]
        reference.metrics = reference.metrics | {"status": "degraded_cached_alpaca_reference"}
        session.add(
            WorkflowRun(
                workflow_name=reference.workflow_name,
                started_at=now - timedelta(seconds=2),
                finished_at=now - timedelta(seconds=1),
                status="succeeded",
                metrics=reference.metrics,
            )
        )
    checkpoint = session.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_name == "daily_fundamental_refresh")
        .order_by(WorkflowRun.started_at.desc())
        .limit(1)
    )
    if failure == "malformed_checkpoint":
        checkpoint.metrics = checkpoint.metrics | {"completed_security_ids": [42]}
    elif failure == "missing_retry_proof":
        checkpoint.metrics = {
            key: value for key, value in checkpoint.metrics.items() if key != "retry_security_ids"
        }
    elif failure in {"retry", "remaining", "unavailable"}:
        key = {
            "retry": "retry_security_ids",
            "remaining": "remaining_security_ids",
            "unavailable": "unavailable_companyfacts_security_ids",
        }[failure]
        checkpoint.metrics = checkpoint.metrics | {key: [str(security.id)]}
    elif failure in {"new_filing", "action_due"}:
        helper = (
            "new_primary_filing_due_ids"
            if failure == "new_filing"
            else "held_action_coverage_due_ids"
        )
        monkeypatch.setattr(autonomous_research, helper, lambda *_: {security.id})
    else:
        manifest = dict(fundamental.metrics["sec_filing_evidence_manifest"])
        if failure == "incomplete_manifest":
            manifest["complete"] = False
        elif failure == "tampered_manifest":
            manifest["manifest_hash"] = "untrusted"
        elif failure == "tampered_entry":
            manifest["documents"] = [dict(entry) for entry in manifest["documents"]]
            manifest["documents"][0]["sha256"] = "0" * 64
            manifest["manifest_hash"] = issuer_filing_manifest_hash(manifest)
        elif failure == "stale_manifest":
            monkeypatch.setattr(autonomous_research, "utc_now", lambda: now + timedelta(hours=3))
        replacement = FundamentalSnapshot(
            security_id=security.id,
            as_of=now if failure == "new_generation" else fundamental.as_of + timedelta(seconds=1),
            fiscal_period="replacement",
            metrics=fundamental.metrics | {"sec_filing_evidence_manifest": manifest},
            source_document_ids=[],
            calculation_version="fixture.v1",
        )
        session.add(replacement)
    session.commit()
    assert service.research.daily_research_gate()["eligible_security_ids"] == []


@pytest.mark.parametrize(
    "failure", ["reference", "market", "scan", "publication", "old_session", "ordering"]
)
def test_partial_gate_preserves_global_dependencies(
    partial_research, session: Session, failure: str
):
    service, _, _, _, runs, now = partial_research
    stage = {
        "reference": "daily_reference_refresh",
        "market": "after_close_market_refresh",
        "scan": "after_close_universe_scans",
        "publication": "publish_daily_queue",
        "old_session": "daily_fundamental_refresh",
        "ordering": "after_close_market_refresh",
    }[failure]
    run = runs[stage]
    if failure == "old_session":
        run.metrics = run.metrics | {"research_session": "2000-01-01"}
    elif failure == "ordering":
        run.finished_at = now - timedelta(seconds=2)
    else:
        run.status = "failed"
    session.commit()
    assert service.research.daily_research_gate()["status"] == "blocked"


async def test_cycle_passes_same_restriction_to_preparation_approval_and_publication(
    partial_research,
    monkeypatch: pytest.MonkeyPatch,
):
    service, security, _, _, _, _ = partial_research
    prepare = AsyncMock(return_value={})
    approve = Mock(return_value=([], []))
    publish = AsyncMock(return_value={"publication_id": "fixture", "items": []})
    monkeypatch.setattr(service.research, "prepare_candidates", prepare)
    monkeypatch.setattr(service.research, "approve_ready_candidates", approve)
    monkeypatch.setattr(service.entry_queue, "publish", publish)
    monkeypatch.setattr(service, "_reconcile_cycle", AsyncMock(return_value=({}, None)))
    monkeypatch.setattr(service.trading, "process_exits", AsyncMock(return_value=[]))
    monkeypatch.setattr(service.trading, "process_entries", AsyncMock(return_value=[]))
    result = await service.run_cycle()
    assert result["research_gate"]["status"] == "partial"
    for method in (prepare, approve, publish):
        method.assert_called_once_with(allowed_security_ids={security.id})


async def test_empty_restriction_cannot_prepare_approve_or_publish_existing_authority(
    session: Session,
):
    portfolio = FakePortfolioSource()
    _approved_intent(session, await portfolio.get_snapshot(), policy=True)
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        portfolio,
        object_store=_fixture_store(session),
    )
    assert service.research._preparation_candidates(allowed_security_ids=set()) == []
    assert (await service.research.prepare_candidates(allowed_security_ids=set()))["prepared"] == []
    assert service.research.approve_ready_candidates(allowed_security_ids=set()) == ([], [])
    queue = PaperEntryQueueService(session, _settings(autonomous=True), FakeExecutionClient())
    assert queue._pending_rows()
    assert (await queue.publish(allowed_security_ids=set()))["items"] == []


async def test_restricted_preparation_keeps_allowed_candidate_only(session: Session):
    allowed = _daily_queue_candidate(session)
    blocked_security = _add_test_security(session, "BACKLOG")
    blocked = _daily_queue_candidate(session, blocked_security.ticker)
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        FakeExecutionClient(),
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    selected = service.research._preparation_candidates(allowed_security_ids={allowed.security_id})
    assert [candidate.id for candidate in selected] == [allowed.id]
    result = await service.research.prepare_candidates(allowed_security_ids={allowed.security_id})
    assert [item["candidate_id"] for item in result["prepared"]] == [str(allowed.id)]
    assert blocked.id != allowed.id
