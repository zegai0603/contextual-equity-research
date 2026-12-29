"""Missing eligibility pauses discovery; it does not disprove the investment case."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.clock import aware_datetime
from quant_research.db.models import CandidateStatusTransition, DetectorRun
from quant_research.domain.enums import CandidateStatus, DetectorMaturity, DetectorType
from quant_research.services import reverse_expectations_scan
from quant_research.services.review import ReviewService
from quant_research.services.universe import capture_security_eligibility
from tests.test_research_query_scaling import _eligible_security_fixture
from tests.trade_ready_support import _finding


@pytest.mark.parametrize(
    "outcome", ["recovery", "policy_failure", "inactive", "economic_failure", "real_expiry"]
)
def test_next_session_missing_eligibility_preserves_research_until_decisive_evidence(
    session: Session, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    first_session = datetime(2026, 9, 14, 22, tzinfo=UTC)
    next_session = first_session + timedelta(days=1)
    security, _ = _eligible_security_fixture(session, first_session)
    failed_economics = False

    def finding(_session, current_security, as_of, **_kwargs):
        if failed_economics:
            return None
        return _finding(current_security, DetectorMaturity.EXPERIMENTAL).model_copy(
            update={"as_of": as_of, "calculation_version": "reverse-expectations.v20"}
        )

    monkeypatch.setattr(reverse_expectations_scan, "build_reverse_expectations_finding", finding)

    def run(as_of):
        record = DetectorRun(
            detector_type=DetectorType.REVERSE_EXPECTATIONS,
            as_of=as_of,
            universe_as_of=as_of,
            detector_version="reverse-expectations.v20",
            input_manifest={},
            status="running",
        )
        session.add(record)
        session.flush()
        return reverse_expectations_scan.run_reverse_expectations_scan(
            session, as_of, record
        ), record

    initial, _ = run(first_session)
    assert len(initial) == 1
    prior = initial[0]
    original_expiry = aware_datetime(prior.expires_at)
    original_fingerprint = prior.feature_snapshot_id
    original_sector = security.sector
    security.sector = None
    capture_security_eligibility(
        session, security, captured_at=first_session + timedelta(minutes=1)
    )
    session.commit()
    same_session_missing, same_session_run = run(first_session + timedelta(minutes=2))
    session.refresh(prior)
    assert same_session_missing == []
    assert prior.status == CandidateStatus.SCORED
    assert same_session_run.input_manifest["eligibility_data_unavailable_count"] == 1
    missing, missing_run = run(next_session)
    assert missing == []
    session.refresh(prior)
    assert prior.status == CandidateStatus.SCORED
    assert aware_datetime(prior.expires_at) == original_expiry
    assert prior.feature_snapshot_id == original_fingerprint
    assert (
        session.scalar(
            select(CandidateStatusTransition).where(
                CandidateStatusTransition.candidate_id == prior.id
            )
        )
        is None
    )
    assert missing_run.input_manifest["eligibility_data_unavailable_count"] == 1
    reasons = missing_run.input_manifest["eligibility_data_unavailable"][0]
    assert reasons["status"] == "eligibility_data_unavailable"
    assert "stale_market_cap_price_provenance" in reasons["data_failures"]
    assert missing_run.input_manifest["changed_input_no_longer_qualifies_count"] == 0

    if outcome == "real_expiry":
        ReviewService(session).expire_stale(now=original_expiry + timedelta(seconds=1))
        session.refresh(prior)
        assert prior.status == CandidateStatus.EXPIRED
        return

    recovery_time = next_session + timedelta(minutes=5)
    security.sector = original_sector
    security.market_cap_as_of = recovery_time
    security.liquidity_as_of = recovery_time
    security.eligibility_price_as_of = recovery_time
    if outcome == "policy_failure":
        security.market_cap = Decimal("100000000")
    elif outcome == "inactive":
        security.active_to = first_session.date()
    elif outcome == "economic_failure":
        failed_economics = True
    capture_security_eligibility(session, security, captured_at=recovery_time)
    session.commit()
    successors, recovery_run = run(recovery_time + timedelta(minutes=1))
    session.refresh(prior)
    assert recovery_run.input_manifest["eligibility_data_unavailable_count"] == 0
    assert prior.status == CandidateStatus.EXPIRED
    transition = session.scalar(
        select(CandidateStatusTransition).where(CandidateStatusTransition.candidate_id == prior.id)
    )
    assert transition is not None
    if outcome == "recovery":
        assert len(successors) == 1
        assert transition.reason in {"discovery_inputs_superseded", "evidence_input_superseded"}
        assert recovery_run.input_manifest["changed_input_no_longer_qualifies_count"] == 0
    else:
        assert successors == []
        assert transition.reason == "discovery_inputs_no_longer_qualify"
        assert recovery_run.input_manifest["changed_input_no_longer_qualifies_count"] == 1


def test_current_eligibility_does_not_turn_stale_share_coverage_into_failed_economics(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from quant_research.clock import SimulationClock, SystemClock
    from quant_research.db.models import PriceBar
    from tests import test_event_underwriting
    from tests.trade_ready_support import _fixture_store

    first = datetime(2026, 9, 14, 22, tzinfo=UTC)
    later = first + timedelta(days=1)
    clock = SimulationClock(first)
    monkeypatch.setattr(SystemClock, "now", lambda _self: clock.now())
    security, _ = _eligible_security_fixture(session, first)
    security.last_price = Decimal("8.5")
    security.market_data_as_of = first
    test_event_underwriting._fundamentals(session, security)

    def market_snapshot(as_of):
        nonlocal clock
        clock = SimulationClock(as_of)
        security.market_cap_as_of = security.liquidity_as_of = security.eligibility_price_as_of = (
            as_of
        )
        capture_security_eligibility(session, security, captured_at=as_of)
        session.add(
            PriceBar(
                security_id=security.id,
                timestamp=as_of,
                open=Decimal("8.5"),
                high=Decimal("8.5"),
                low=Decimal("8.5"),
                close=Decimal("8.5"),
                volume=1000000,
                feed="sip",
                delay_seconds=0,
            )
        )
        session.commit()

    def scan(as_of):
        nonlocal clock
        clock = SimulationClock(as_of)
        run = DetectorRun(
            detector_type=DetectorType.REVERSE_EXPECTATIONS,
            detector_version=reverse_expectations_scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION,
            as_of=as_of,
            universe_as_of=as_of,
            input_manifest={},
            status="running",
        )
        session.add(run)
        session.flush()
        return reverse_expectations_scan.run_reverse_expectations_scan(
            session, as_of, run, object_store=_fixture_store(session)
        ), run

    market_snapshot(first)
    initial, _ = scan(first)
    assert len(initial) == 1
    prior = initial[0]
    original_expiry = aware_datetime(prior.expires_at)
    market_snapshot(later)
    missing, run = scan(later)
    session.refresh(prior)
    assert missing == []
    assert prior.status == CandidateStatus.SCORED
    assert aware_datetime(prior.expires_at) == original_expiry
    assert run.input_manifest["eligibility_data_unavailable_count"] == 0
    assert run.input_manifest["reverse_inputs_unavailable"] == [
        {
            "security_id": str(security.id),
            "reasons": ["current_share_action_basis_unreconciled"],
        }
    ]
    assert run.input_manifest["changed_input_no_longer_qualifies_count"] == 0

    recovery = later + timedelta(minutes=1)
    security.market_data_as_of = later
    clock = SimulationClock(recovery)
    test_event_underwriting._fundamentals(session, security)
    recovered, recovery_run = scan(recovery)
    assert len(recovered) == 1
    assert recovery_run.input_manifest["reverse_inputs_unavailable_count"] == 0
    session.refresh(prior)
    assert prior.status == CandidateStatus.EXPIRED

    failed_at = recovery + timedelta(minutes=1)
    clock = SimulationClock(failed_at)
    session.add(
        PriceBar(
            security_id=security.id,
            timestamp=failed_at,
            open=Decimal("1000"),
            high=Decimal("1000"),
            low=Decimal("1000"),
            close=Decimal("1000"),
            volume=1000000,
            feed="sip",
            delay_seconds=0,
        )
    )
    session.commit()
    failed, failed_run = scan(failed_at)
    session.refresh(recovered[0])
    assert failed == []
    assert failed_run.input_manifest["reverse_inputs_unavailable_count"] == 0
    assert recovered[0].status == CandidateStatus.EXPIRED
    assert failed_run.input_manifest["changed_input_no_longer_qualifies_count"] == 1
