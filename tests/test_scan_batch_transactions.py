"""Disposable transaction checks; stub reverse economics are not financial evidence."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text

from quant_research.db.models import (
    Candidate,
    CandidateStatusTransition,
    DetectorRun,
    EvidenceItem,
    FeatureSnapshot,
    Source,
)
from quant_research.domain.enums import CandidateStatus, DetectorMaturity, DetectorType
from quant_research.services import reverse_expectations_scan as reverse
from quant_research.services.research_workflow import ResearchWorkflow
from quant_research.services.universe import capture_security_eligibility
from tests.test_research_query_scaling import (
    _add_event_graph,
    _add_security,
    _eligible_security_fixture,
)
from tests.trade_ready_support import _finding

AT = datetime(2026, 9, 14, 22, tzinfo=UTC)
TABLES = (Candidate, FeatureSnapshot, EvidenceItem, CandidateStatusTransition)


@pytest.fixture
def batch_case(session, monkeypatch):
    first, _ = _eligible_security_fixture(session, AT)
    second = _add_security(session, 42, observed_at=AT - timedelta(hours=1))
    _add_event_graph(
        session,
        session.scalar(select(Source)),
        second,
        42,
        AT - timedelta(hours=2),
        with_claim=True,
    )
    session.commit()
    detector = DetectorType.REVERSE_EXPECTATIONS
    version = reverse.REVERSE_EXPECTATIONS_CALCULATION_VERSION
    runner = reverse.run_reverse_expectations_scan
    calls = []

    def finding(_session, security, cutoff, **_kwargs):
        calls.append(security.id)
        return _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
            update={"as_of": cutoff, "calculation_version": version}
        )

    monkeypatch.setattr(reverse, "build_reverse_expectations_finding", finding)
    return detector, version, runner, first, second, calls


def old_candidate(session, detector, security, *, protected=False, version="prior.detector.v1"):
    finding = _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
        update={
            "detector_type": detector,
            "as_of": AT - timedelta(minutes=2),
            "calculation_version": version,
        }
    )
    candidate = ResearchWorkflow(session).record_finding(finding)
    if protected:
        candidate.status = CandidateStatus.APPROVED_TRADE_INTENT
        session.commit()
    return candidate


def counts(session):
    return {table.__name__: session.query(table).count() for table in TABLES}


def run_record(session, detector, version):
    record = DetectorRun(
        detector_type=detector,
        detector_version=version,
        as_of=AT,
        universe_as_of=AT,
        input_manifest={"control": "runner-batch"},
        status="running",
        maturity_status=DetectorMaturity.EXPERIMENTAL,
    )
    session.add(record)
    session.flush()
    return record


def test_batch_only_expires_visited_unprotected_and_caller_can_rollback(
    session, monkeypatch, batch_case
):
    detector, version, runner, first, second, _ = batch_case
    prior = old_candidate(session, detector, first)
    unvisited = old_candidate(session, detector, second)
    protected = old_candidate(session, detector, first, protected=True)
    before = counts(session)
    session.rollback()
    # SQLite's legacy driver needs a real outer transaction before SAVEPOINT.
    session.execute(text("BEGIN"))
    record = run_record(session, detector, version)
    original_manifest = dict(record.input_manifest)
    commits = []
    monkeypatch.setattr(session, "commit", lambda: commits.append(True))

    found = runner(session, AT, record, security_ids=[first.id], commit=False)

    assert len(found) == 1 and found[0].security_id == first.id
    assert prior.status == CandidateStatus.EXPIRED
    assert unvisited.status == CandidateStatus.SCORED
    assert protected.status == CandidateStatus.APPROVED_TRADE_INTENT
    assert record.input_manifest != original_manifest
    assert commits == []
    assert counts(session)["CandidateStatusTransition"] > before["CandidateStatusTransition"]
    session.rollback()
    assert counts(session) == before
    assert session.get(Candidate, prior.id).status == CandidateStatus.SCORED
    assert session.get(Candidate, unvisited.id).status == CandidateStatus.SCORED
    assert session.get(Candidate, protected.id).status == CandidateStatus.APPROVED_TRADE_INTENT


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_failed_batch_rolls_back_finding_snapshot_evidence_and_expiry(session, batch_case, failure):
    detector, version, runner, first, second, _ = batch_case
    prior = old_candidate(session, detector, first)
    unvisited = old_candidate(session, detector, second)
    before = counts(session)
    record = run_record(session, detector, version)
    original_manifest = dict(record.input_manifest)

    def reject_transition(*_):
        raise failure("controlled batch interruption")

    event.listen(CandidateStatusTransition, "before_insert", reject_transition)
    try:
        with pytest.raises(failure, match="controlled batch interruption"):
            runner(session, AT, record, security_ids=[first.id], commit=False)
    finally:
        event.remove(CandidateStatusTransition, "before_insert", reject_transition)
    assert record.input_manifest == original_manifest
    # The savepoint, not a whole-session rollback, restores the completed prior state.
    assert counts(session) == before
    session.refresh(prior)
    session.refresh(unvisited)
    assert prior.status == unvisited.status == CandidateStatus.SCORED


@pytest.mark.parametrize("scope", [[], [uuid4()]])
def test_empty_or_unknown_batch_never_expires_global_candidates(session, batch_case, scope):
    detector, version, runner, first, second, _ = batch_case
    priors = [old_candidate(session, detector, item) for item in (first, second)]
    before = counts(session)
    record = run_record(session, detector, version)
    assert runner(session, AT, record, security_ids=scope, commit=False) == []
    assert counts(session) == before
    assert all(item.status == CandidateStatus.SCORED for item in priors)


def test_missing_eligibility_does_not_expire_current_version(session, batch_case):
    detector, version, runner, first, _, _ = batch_case
    prior = old_candidate(session, detector, first, version=version)
    first.sector = None
    capture_security_eligibility(session, first, captured_at=AT - timedelta(minutes=1))
    session.commit()
    record = run_record(session, detector, version)

    assert runner(session, AT, record, security_ids=[first.id], commit=False) == []
    assert prior.status == CandidateStatus.SCORED
    assert record.input_manifest["eligibility_data_unavailable_count"] == 1
    assert session.query(CandidateStatusTransition).count() == 0


def test_default_scope_and_commit_still_process_both_issuers(session, batch_case):
    detector, version, runner, first, second, _ = batch_case
    record = run_record(session, detector, version)
    found = runner(session, AT, record)
    ids = {candidate.id for candidate in found}
    assert {candidate.security_id for candidate in found} == {first.id, second.id}
    session.rollback()
    assert set(session.scalars(select(Candidate.id))) == ids
    assert session.get(DetectorRun, record.id) is not None


def test_cohort_helpers_reuse_original_known_by_selection(session, batch_case):
    _, _, _, first, second, _ = batch_case
    helper = reverse.reverse_scan_security_ids
    assert helper(session, AT) == sorted([first.id, second.id])
    future = _add_security(session, 99, observed_at=AT + timedelta(days=1))
    future.active_from = (AT + timedelta(days=1)).date()
    _add_event_graph(
        session,
        session.scalar(select(Source)),
        future,
        99,
        AT + timedelta(days=1),
        with_claim=True,
    )
    session.commit()
    assert helper(session, AT) == sorted([first.id, second.id])
    assert helper(session, AT + timedelta(days=2)) == sorted([first.id, second.id, future.id])


def test_unavailable_reverse_financial_inputs_do_not_expire_current_version(session, monkeypatch):
    first, _ = _eligible_security_fixture(session, AT)
    prior = old_candidate(
        session,
        DetectorType.REVERSE_EXPECTATIONS,
        first,
        version=reverse.REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    )

    def unavailable(_session, _security, _at, **kwargs):
        kwargs["unavailable_input_reasons"].append("source_temporarily_unavailable")
        return None

    monkeypatch.setattr(reverse, "build_reverse_expectations_finding", unavailable)
    assert (
        reverse.run_reverse_expectations_scan(session, AT, security_ids=[first.id], commit=False)
        == []
    )
    assert prior.status == CandidateStatus.SCORED
    assert session.query(CandidateStatusTransition).count() == 0


def test_prior_committed_batch_survives_later_batch_interruption(session, batch_case):
    detector, version, runner, first, second, _ = batch_case
    old_candidate(session, detector, first)
    pending = old_candidate(session, detector, second)
    record = run_record(session, detector, version)
    completed = runner(session, AT, record, security_ids=[first.id], commit=False)[0]
    session.commit()
    before = counts(session)
    completed_id = completed.id
    later_record = run_record(session, detector, version)

    def interrupt(*_):
        raise KeyboardInterrupt("second batch timeout")

    event.listen(CandidateStatusTransition, "before_insert", interrupt)
    try:
        with pytest.raises(KeyboardInterrupt, match="second batch timeout"):
            runner(
                session,
                AT + timedelta(minutes=1),
                later_record,
                security_ids=[second.id],
                commit=False,
            )
    finally:
        event.remove(CandidateStatusTransition, "before_insert", interrupt)
    session.rollback()
    assert counts(session) == before
    assert session.get(Candidate, completed_id).status == CandidateStatus.SCORED
    assert session.get(Candidate, pending.id).status == CandidateStatus.SCORED


def test_duplicate_requested_id_is_processed_once(session, batch_case):
    _, _, runner, first, _, _ = batch_case
    found = runner(session, AT, security_ids=[first.id, first.id], commit=False)
    assert len(found) == 1
    assert found[0].security_id == first.id


def test_old_version_invalidation_is_separate_from_unavailable_evidence(session, batch_case):
    detector, version, runner, first, second, _ = batch_case
    prior = old_candidate(session, detector, first)
    unvisited = old_candidate(session, detector, second)
    first.sector = None
    capture_security_eligibility(session, first, captured_at=AT - timedelta(minutes=1))
    session.commit()
    record = run_record(session, detector, version)

    assert runner(session, AT, record, security_ids=[first.id], commit=False) == []
    assert prior.status == CandidateStatus.EXPIRED
    assert unvisited.status == CandidateStatus.SCORED
    assert record.input_manifest["eligibility_data_unavailable_count"] == 1
    assert record.input_manifest["changed_input_no_longer_qualifies_count"] == 0
    assert list(session.scalars(select(CandidateStatusTransition.reason))) == [
        "detector_calculation_version_superseded"
    ]
