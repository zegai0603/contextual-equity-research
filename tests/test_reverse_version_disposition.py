"""Private lifecycle controls; financial outcomes are stubs, never entry proofs."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from quant_research.db.models import (
    Candidate,
    CandidateStatusTransition,
    DetectorRun,
    FundamentalSnapshot,
    PaperExecutionRecord,
    PortfolioPosition,
    PortfolioSnapshot,
    ResearchApproval,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import (
    ApprovalMode,
    CandidateStatus,
    DecisionType,
    DetectorMaturity,
    DetectorType,
)
from quant_research.services import reverse_expectations_scan as scan
from quant_research.services.market_calendar import latest_completed_us_equity_session
from quant_research.services.research_intents import research_only_candidate_ids
from quant_research.services.review import ReviewService
from quant_research.services.universe import capture_security_eligibility
from tests.paper_execution_support import FakePortfolioSource, _approved_intent
from tests.trade_ready_support import _finding, _security, _workflow


def _execution(session, intent, *, side="buy", status="filled", filled=Decimal("10")):
    observed = datetime.now(UTC) - timedelta(milliseconds=1)
    record = PaperExecutionRecord(
        trade_intent_id=intent.id,
        client_order_id=f"renewal-{side}",
        broker_order_id=f"renewal-broker-{side}",
        symbol="TEST",
        side=side,
        quantity=Decimal("10"),
        filled_quantity=filled,
        limit_price=Decimal("8.50"),
        worst_case_notional=Decimal("85"),
        request_hash="a" * 64,
        status=status,
        first_filled_at=observed if filled else None,
        last_broker_event_at=observed,
        last_reconciled_at=observed,
    )
    session.add(record)
    session.commit()
    return record


def _seed(session, version, *, now=None):
    now = now or datetime.now(UTC)
    security = _security(session)
    candidates = []
    for index, status in enumerate(
        (
            CandidateStatus.EVIDENCE_GATHERING,
            CandidateStatus.VALUATION_READY,
            CandidateStatus.READY_FOR_REVIEW,
        )
    ):
        finding = _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
            update={"as_of": now - timedelta(days=1, minutes=index), "calculation_version": version}
        )
        candidate = _workflow(session).record_finding(finding, input_fingerprint="prior")
        candidate.status = status
        candidates.append(candidate)
    session.commit()
    return security, candidates


def _scan(
    session, monkeypatch, *, outcome="none", before_result=None, fingerprint="changed", as_of=None
):
    as_of = as_of or datetime.now(UTC)
    run = DetectorRun(
        detector_type=DetectorType.REVERSE_EXPECTATIONS,
        detector_version=scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION,
        as_of=as_of,
        universe_as_of=as_of,
        input_manifest={},
        status="running",
        maturity_status=DetectorMaturity.EXPERIMENTAL,
    )
    session.add(run)
    session.flush()
    calls = []

    def financial_result(_session, security, cutoff, **kwargs):
        calls.append(cutoff)
        if before_result:
            before_result(cutoff)
        if outcome == "unavailable":
            kwargs["unavailable_input_reasons"].append("source_model_inputs_unavailable")
        if outcome in {"none", "unavailable"}:
            return None
        return _finding(security, DetectorMaturity.EXPERIMENTAL).model_copy(
            update={
                "as_of": cutoff,
                "calculation_version": scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION,
                "research_priority_score": 54 if outcome != "qualifying" else 82,
                "preliminary_valuation": {"status": "blocked_unreconciled_common_equity_ownership"}
                if outcome == "diligence"
                else {},
            }
        )

    monkeypatch.setattr(scan, "_reverse_input_fingerprint", lambda *_: fingerprint)
    monkeypatch.setattr(scan, "build_reverse_expectations_finding", financial_result)
    candidates = scan.run_reverse_expectations_scan(
        session, as_of, run, workflow_run_id="version-disposition-control"
    )
    session.flush()
    return candidates, run, calls


@pytest.mark.parametrize(
    "version", ["reverse-expectations.v25", scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION]
)
@pytest.mark.parametrize(
    "outcome", ["none", "subthreshold", "unavailable", "qualifying", "diligence"]
)
def test_completed_current_outcome_dispositions_versions_without_stale_fallback(
    session, monkeypatch, version, outcome
):
    _, priors = _seed(session, version)
    original_expiry = [item.expires_at for item in priors]
    replacements, run, calls = _scan(session, monkeypatch, outcome=outcome)
    assert len(calls) == 1
    for candidate in priors:
        session.refresh(candidate)
    if outcome == "unavailable":
        assert [p.status for p in priors] == [
            CandidateStatus.EVIDENCE_GATHERING,
            CandidateStatus.VALUATION_READY,
            CandidateStatus.READY_FOR_REVIEW,
        ]
        assert [item.expires_at for item in priors] == original_expiry
        assert run.input_manifest["reverse_inputs_unavailable_count"] == 1
        assert run.input_manifest["no_longer_qualifying_preparation_candidate_count"] == 0
    else:
        assert all(item.status == CandidateStatus.EXPIRED for item in priors)
        expected = (
            "discovery_inputs_no_longer_qualify"
            if outcome in {"none", "subthreshold"}
            else "evidence_input_superseded"
        )
        assert {t.reason for t in session.scalars(select(CandidateStatusTransition))} == {expected}
    assert len(replacements) == (1 if outcome in {"qualifying", "diligence"} else 0)


def _approval_record(session, candidate):
    # Existing authority record; this negative control does not run admission or place orders.
    approval = ResearchApproval(
        candidate_id=candidate.id,
        research_snapshot_id=uuid4(),
        risk_proposal_id=uuid4(),
        decision=DecisionType.APPROVE,
        rationale="Synthetic authority protection control",
        reviewer="synthetic",
        approval_mode=ApprovalMode.POLICY,
        typed_ticker="TEST",
        input_hash="a" * 64,
    )
    session.add(approval)
    session.flush()


@pytest.mark.parametrize(
    "protection",
    ["approval_record", "approved_status", "held", "future", "missing_as_of", "expired"],
)
def test_locked_reread_excludes_protected_or_out_of_cutoff_candidates(
    session, monkeypatch, protection
):
    security, priors = _seed(session, "reverse-expectations.v25")
    chosen = priors[0]

    def race(cutoff):
        if protection == "approval_record":
            _approval_record(session, chosen)
        elif protection == "held":
            portfolio = PortfolioSnapshot(
                as_of=cutoff,
                nav=100,
                cash=0,
                source_hash="held-control",
                source_metadata={"authoritative": True},
            )
            session.add(portfolio)
            session.flush()
            session.add(
                PortfolioPosition(
                    portfolio_snapshot_id=portfolio.id,
                    security_id=security.id,
                    quantity=1,
                    market_value=100,
                )
            )
            session.flush()
        else:
            values = {
                "approved_status": {"status": CandidateStatus.APPROVED_TRADE_INTENT},
                "future": {"as_of": cutoff + timedelta(seconds=1)},
                "missing_as_of": {"as_of": None},
                "expired": {"expires_at": cutoff - timedelta(seconds=1)},
            }[protection]
            session.execute(
                update(Candidate)
                .where(Candidate.id == chosen.id)
                .values(**values)
                .execution_options(synchronize_session=False)
            )

    _scan(session, monkeypatch, before_result=race)
    session.refresh(chosen)
    assert chosen.status != CandidateStatus.EXPIRED
    transitions = list(session.scalars(select(CandidateStatusTransition)))
    if protection == "held":
        assert transitions == []
    else:
        assert {t.candidate_id for t in transitions} == {c.id for c in priors[1:]}


@pytest.mark.parametrize(
    "authority",
    [
        "pending",
        "expired_pending",
        "invalidated_pending",
        "terminal_unfilled",
        "open",
        "unknown",
        "full_sale",
    ],
)
async def test_real_shared_authority_and_quantity_predicate_protects_ordinary_scan(
    session, monkeypatch, authority
):
    intent = _approved_intent(session, await FakePortfolioSource().get_snapshot())
    if authority != "pending":
        _execution(
            session,
            intent,
            status="new"
            if "pending" in authority
            else "canceled"
            if authority == "terminal_unfilled"
            else "filled",
            filled=Decimal("0")
            if "pending" in authority or authority == "terminal_unfilled"
            else Decimal("10"),
        )
    if authority == "expired_pending":
        cutoff = intent.expires_at.replace(tzinfo=UTC) + timedelta(seconds=1)
        security = _security(session)
        completed = datetime.combine(
            latest_completed_us_equity_session(cutoff), time(20), tzinfo=UTC
        )
        security.market_cap_as_of = security.liquidity_as_of = security.eligibility_price_as_of = (
            completed
        )
        capture_security_eligibility(session, security, captured_at=cutoff)
    elif authority == "invalidated_pending":
        session.add(
            TradeIntentInvalidation(
                trade_intent_id=intent.id,
                reason="synthetic invalidation",
                observed_hash="b" * 64,
                details={},
            )
        )
    elif authority == "full_sale":
        _execution(session, intent, side="sell")
    elif authority == "unknown":
        original = session.scalar(
            select(FundamentalSnapshot).order_by(FundamentalSnapshot.as_of.desc())
        )
        session.add(
            FundamentalSnapshot(
                security_id=original.security_id,
                as_of=datetime.now(UTC),
                fiscal_period="synthetic-unavailable-action-ledger",
                metrics=original.metrics | {"share_actions_coverage": {"complete": False}},
                source_document_ids=original.source_document_ids,
                calculation_version=original.calculation_version,
            )
        )
    session.commit()
    cutoff = cutoff if authority == "expired_pending" else datetime.now(UTC)
    _, priors = _seed(session, "reverse-expectations.v25", now=cutoff)
    _, run, _ = _scan(session, monkeypatch, as_of=cutoff)
    for candidate in priors:
        session.refresh(candidate)
    if authority in {"terminal_unfilled", "full_sale"}:
        assert all(candidate.status == CandidateStatus.EXPIRED for candidate in priors)
        assert run.input_manifest["no_longer_qualifying_preparation_candidate_count"] == 3
    else:
        assert all(candidate.status != CandidateStatus.EXPIRED for candidate in priors)
        assert run.input_manifest["no_longer_qualifying_preparation_candidate_count"] == 0


@pytest.mark.parametrize(
    "version", ["reverse-expectations.v25", scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION]
)
def test_only_current_version_can_use_exact_retry_fingerprint(session, monkeypatch, version):
    _, priors = _seed(session, version)
    _, run, calls = _scan(session, monkeypatch, fingerprint="prior")
    assert len(calls) == (1 if version != scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION else 0)
    assert run.input_manifest["exact_retry_skip_count"] == (
        1 if version == scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION else 0
    )
    before = session.query(CandidateStatusTransition).count()
    _scan(session, monkeypatch, fingerprint="prior")
    assert session.query(CandidateStatusTransition).count() == before


def test_disposition_failure_rolls_back_the_whole_transition_batch(session, monkeypatch):
    _, priors = _seed(session, "reverse-expectations.v25")
    original = ReviewService.transition_candidates

    def fail_after_write(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise RuntimeError("synthetic transition failure")

    monkeypatch.setattr(ReviewService, "transition_candidates", fail_after_write)
    with pytest.raises(RuntimeError, match="synthetic transition failure"):
        _scan(session, monkeypatch)
    session.rollback()
    for candidate in priors:
        session.refresh(candidate)
        assert candidate.status != CandidateStatus.EXPIRED
    assert session.query(CandidateStatusTransition).count() == 0


def test_shared_predicate_requires_one_identified_security_and_accepts_empty(session):
    assert research_only_candidate_ids(session, [], datetime.now(UTC)) == set()
    with pytest.raises(ValueError, match="one identified security"):
        research_only_candidate_ids(
            session,
            [Candidate(security_id=uuid4()), Candidate(security_id=uuid4())],
            datetime.now(UTC),
        )


@pytest.mark.parametrize(
    "version", ["reverse-expectations.v25", scan.REVERSE_EXPECTATIONS_CALCULATION_VERSION]
)
@pytest.mark.parametrize("state", ["ineligible", "unavailable"])
def test_current_eligibility_policy_failure_dispositions_but_missing_source_preserves(
    session, monkeypatch, version, state
):
    security, priors = _seed(session, version)
    if state == "ineligible":
        security.market_cap = Decimal("100000000")
    else:
        security.sector = None
    capture_security_eligibility(session, security, captured_at=datetime.now(UTC))
    session.commit()
    _, run, calls = _scan(session, monkeypatch)
    assert calls == []
    for candidate in priors:
        session.refresh(candidate)
    assert all(
        (candidate.status == CandidateStatus.EXPIRED) is (state == "ineligible")
        for candidate in priors
    )
    assert run.input_manifest["eligibility_data_unavailable_count"] == (
        1 if state == "unavailable" else 0
    )


def test_persisted_naive_utc_cutoff_has_the_same_disposition_semantics(session, monkeypatch):
    _, priors = _seed(session, "reverse-expectations.v25")
    _scan(session, monkeypatch, as_of=datetime.now(UTC).replace(tzinfo=None))
    assert all(item.status == CandidateStatus.EXPIRED for item in priors)
