"""Finite-pass and transaction tests; synthetic findings are not financial qualification proof."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from quant_research.db.models import Candidate, DetectorRun, FeatureSnapshot, Security
from quant_research.domain.enums import DetectorMaturity, DetectorType
from quant_research.services import daily_universe_scans as scans
from quant_research.services.operations import workflow_singleton
from quant_research.services.research_workflow import ResearchWorkflow
from tests.test_research_query_scaling import _add_security
from tests.trade_ready_support import _finding

AT = datetime(2026, 10, 13, 22, tzinfo=UTC)
REVERSE = DetectorType.REVERSE_EXPECTATIONS


@pytest.fixture
def scan_case(session, monkeypatch):
    securities = [_add_security(session, i, observed_at=AT) for i in range(1, 4)]
    session.commit()
    ids = [security.id for security in securities]
    state = SimpleNamespace(calls=[], fail=None, clock=AT, ticks=0, revision="test-r1")
    monkeypatch.setattr(scans, "SCAN_BATCH_SIZE", 1)
    monkeypatch.setattr(scans, "SCAN_ATTEMPT_SECONDS", 100)
    monkeypatch.setattr(scans, "monotonic", lambda: state.ticks)
    monkeypatch.setattr(scans, "utc_now", lambda: state.clock)
    monkeypatch.setattr(
        scans, "get_settings", lambda: SimpleNamespace(source_revision=state.revision)
    )
    monkeypatch.setattr(scans, "reverse_scan_security_ids", lambda *args: ids.copy())

    def runner(db, cutoff, run, *, security_ids, commit, **kwargs):
        assert commit is False
        assert scans.has_pending_universe_scan(db, cutoff)
        # The separate lease must outlive every preceding business-data commit.
        with workflow_singleton(db.get_bind().engine, "daily_universe_scans") as acquired:
            assert not acquired
        state.calls.append((run.detector_type, tuple(security_ids), cutoff))
        found = []
        for identity in security_ids:
            finding = _finding(
                db.get(Security, identity), DetectorMaturity.EXPERIMENTAL
            ).model_copy(
                update={
                    "as_of": cutoff,
                    "detector_type": run.detector_type,
                    "calculation_version": run.detector_version,
                }
            )
            found.append(ResearchWorkflow(db).record_finding(finding, run, commit=False))
        run.input_manifest = run.input_manifest | {"observed_security_count": len(security_ids)}
        db.flush()
        state.ticks += 1
        if state.fail is not None:
            state.fail(run, security_ids)
        return found

    monkeypatch.setattr(scans, "run_reverse_expectations_scan", runner)

    def run():
        return scans.run_resumable_universe_scans(
            session, state.clock, research_session=state.clock.date(), workflow_run_id="fixture"
        )

    return ids, state, run


@pytest.mark.parametrize("error_type", [TimeoutError, KeyboardInterrupt])
def test_timeout_keeps_completed_batches_and_resume_finishes_without_duplicates(
    session, scan_case, error_type
):
    ids, state, run = scan_case

    def interrupt(record, batch):
        if batch == [ids[1]]:
            raise error_type("controlled timeout after writes")

    state.fail = interrupt
    with pytest.raises(error_type, match="controlled timeout"):
        run()
    before = session.scalar(select(DetectorRun))
    assert before.detector_type == REVERSE
    round_id = before.input_manifest["scan_round_id"]
    assert before.input_manifest["next_offset"] == 1
    assert before.status == "running"
    committed = list(session.scalars(select(Candidate)))
    assert [candidate.security_id for candidate in committed] == [ids[0]]
    assert session.query(FeatureSnapshot).count() == 1
    first_cutoff = before.input_manifest["batch_cutoffs"][0].copy()
    state.fail = None
    state.clock += timedelta(minutes=6)
    result = run()
    assert result["status"] == "completed"
    assert result["scan_round_id"] == round_id
    assert result["scan_started_at"] == AT.isoformat()
    assert not scans.has_pending_universe_scan(session, state.clock)
    assert session.query(Candidate).count() == session.query(FeatureSnapshot).count() == 3
    records = list(session.scalars(select(DetectorRun)))
    assert len(records) == 1
    manifest = records[0].input_manifest
    assert manifest["next_offset"] == len(manifest["security_ids"]) == 3
    assert manifest["totals"]["observed_security_count"] == 3
    assert manifest["batch_cutoffs"][0] == first_cutoff
    assert manifest["batch_cutoffs"][1]["as_of"] == state.clock.isoformat()
    successful_first = [call for call in state.calls if call[:2] == (REVERSE, (ids[0],))]
    assert len(successful_first) == 1


def test_soft_budget_is_partial_then_resumes_pinned_cohort_across_session(
    session, scan_case, monkeypatch
):
    ids, state, run = scan_case
    monkeypatch.setattr(scans, "SCAN_ATTEMPT_SECONDS", 1)
    first = run()
    assert first["status"] == "blocked_scan_backlog"
    assert first["scan_progress"][REVERSE.value]["visited"] == 1
    assert first["scan_progress"][REVERSE.value]["remaining"] == 2
    assert list(first["scan_progress"]) == [REVERSE.value]
    # Reference changes do not continuously reset the finite pass.
    monkeypatch.setattr(
        scans, "reverse_scan_security_ids", lambda *args: pytest.fail("cohort reset")
    )
    state.clock += timedelta(days=1)
    monkeypatch.setattr(scans, "SCAN_ATTEMPT_SECONDS", 100)
    resumed = run()
    assert resumed["scan_round_id"] == first["scan_round_id"]
    assert resumed["scan_research_session"] == AT.date().isoformat()
    assert resumed["scan_started_at"] == AT.isoformat()
    assert resumed["status"] == "completed"
    assert [call[1][0] for call in state.calls if call[0] == REVERSE] == ids


def test_contract_change_restarts_unfinished_first_under_new_revision(
    session, scan_case, monkeypatch
):
    ids, state, run = scan_case
    monkeypatch.setattr(scans, "SCAN_ATTEMPT_SECONDS", 1)
    first = run()
    state.revision = "test-r2"
    state.clock += timedelta(minutes=6)
    monkeypatch.setattr(scans, "SCAN_ATTEMPT_SECONDS", 100)
    second = run()
    assert second["scan_round_id"] != first["scan_round_id"]
    assert second["scan_started_at"] == state.clock.isoformat()
    new_calls = [call[1][0] for call in state.calls[1:] if call[0] == REVERSE]
    assert new_calls == [ids[1], ids[2], ids[0]]
    old = list(session.scalars(select(DetectorRun).where(DetectorRun.status == "superseded")))
    assert [row.detector_type for row in old] == [REVERSE]
    assert not scans.has_pending_universe_scan(session, state.clock)


def test_completed_round_does_not_permanently_skip_changed_prior_issuer(session, scan_case):
    ids, state, run = scan_case
    first = run()
    security = session.get(Security, ids[0])
    security.name = "New source state"
    session.commit()
    state.clock += timedelta(minutes=6)
    second = run()
    assert second["scan_round_id"] != first["scan_round_id"]
    assert len([call for call in state.calls if call[:2] == (REVERSE, (ids[0],))]) == 2
    assert second["scan_started_at"] == state.clock.isoformat()


def test_empty_cohorts_complete_without_running_financial_logic(session, scan_case, monkeypatch):
    _, state, run = scan_case
    monkeypatch.setattr(scans, "reverse_scan_security_ids", lambda *args: [])
    result = run()
    assert result["status"] == "completed"
    assert state.calls == []
    assert not scans.has_pending_universe_scan(session, state.clock)
    assert all(row.status == "completed" for row in session.scalars(select(DetectorRun)))


def test_concurrent_coordinator_cannot_create_or_advance_a_round(session, scan_case):
    _, state, run = scan_case
    with workflow_singleton(session.get_bind().engine, "daily_universe_scans") as acquired:
        assert acquired
        assert run()["status"] == "blocked_concurrent_scan"
    assert state.calls == []
    assert session.query(DetectorRun).count() == 0


def test_only_current_checkpoint_contract_is_pending(session):
    session.add(
        DetectorRun(
            detector_type=REVERSE,
            detector_version="legacy",
            as_of=AT,
            universe_as_of=AT,
            status="running",
            input_manifest={},
            maturity_status=DetectorMaturity.EXPERIMENTAL,
        )
    )
    session.commit()
    assert not scans.has_pending_universe_scan(session, AT)


def _reverse_calls(state, after: int) -> list:
    return [call[1][0] for call in state.calls[after:] if call[0] == REVERSE]


@pytest.mark.parametrize(
    "change",
    [None, "eligibility", "expiring_candidate", "new_session", "new_revision", "stale_full_round"],
)
def test_finished_round_rescans_only_changed_issuers_in_the_same_session(
    session, scan_case, change
):
    from quant_research.clock import SimulationClock, use_clock
    from quant_research.db.models import SecurityEligibilitySnapshot
    from quant_research.domain.enums import CandidateStatus
    from quant_research.services.universe import capture_security_eligibility

    ids, state, run = scan_case
    # Fixture rows were written by the real clock; start the scan clock after them.
    state.clock = datetime.now(UTC).replace(hour=0, minute=0) + timedelta(days=1, hours=22)
    run()
    for candidate in session.scalars(select(Candidate)):
        candidate.status = CandidateStatus.EXPIRED
        candidate.expires_at = state.clock - timedelta(hours=1)  # expired before this round
    session.commit()
    first_calls = len(state.calls)
    state.clock += timedelta(minutes=30)
    if change == "eligibility":
        with use_clock(SimulationClock(state.clock - timedelta(minutes=1))):
            security = session.get(Security, ids[1])
            security.market_cap = security.market_cap + 1
            capture_security_eligibility(session, security, captured_at=state.clock)
            session.commit()  # created_at is stamped at flush, inside the replay clock
    elif change == "expiring_candidate":
        candidate = session.scalar(select(Candidate).where(Candidate.security_id == ids[2]))
        candidate.expires_at = state.clock + timedelta(days=1)
        session.commit()
    elif change == "new_session":
        state.clock += timedelta(days=1)
    elif change == "new_revision":
        state.revision = "test-r2"
    elif change == "stale_full_round":
        state.clock += scans.FULL_RESCAN_INTERVAL

    result = run()

    expected = {None: [], "eligibility": [ids[1]], "expiring_candidate": [ids[2]]}.get(change, ids)
    assert _reverse_calls(state, first_calls) == expected
    assert result["status"] == "completed"
    assert session.scalar(select(SecurityEligibilitySnapshot.id).limit(1)) is not None


def test_retired_detector_run_left_running_is_superseded_with_its_round(
    session, scan_case, monkeypatch
):
    _, state, run = scan_case
    monkeypatch.setattr(scans, "SCAN_ATTEMPT_SECONDS", 1)
    run()
    reverse_run = session.scalar(select(DetectorRun).where(DetectorRun.status == "running"))
    assert reverse_run is not None
    retired = DetectorRun(
        detector_type=DetectorType.CONTINGENT_ASSET,
        detector_version="contingent-assets.retired",
        as_of=reverse_run.as_of,
        universe_as_of=reverse_run.universe_as_of,
        status="running",
        maturity_status=reverse_run.maturity_status,
        input_manifest=dict(reverse_run.input_manifest),
    )
    session.add(retired)
    session.commit()
    state.clock += timedelta(minutes=6)
    monkeypatch.setattr(scans, "SCAN_ATTEMPT_SECONDS", 100)
    run()
    session.refresh(retired)
    assert retired.status == "superseded"
    assert not scans.has_pending_universe_scan(session, state.clock)
