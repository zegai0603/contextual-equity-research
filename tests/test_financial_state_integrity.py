from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    CapitalStructureSnapshot,
    EvidenceItem,
    FundamentalSnapshot,
    PriceBar,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import DecisionType, DetectorMaturity, EvidenceRole
from quant_research.domain.research_schemas import (
    EvidenceItemInput,
    PortfolioSnapshotInput,
    ResearchDecisionRequest,
)
from quant_research.processing.financial_metric_payload import typed_metric_payload
from quant_research.services.fundamentals import persist_fundamentals
from quant_research.services.reverse_expectations_scan import (
    REVERSE_EXPECTATIONS_CALCULATION_VERSION,
    build_reverse_expectations_finding,
)
from tests.share_basis_support import share_basis_metrics
from tests.trade_ready_support import (
    _capital_structure,
    _finding,
    _security,
    _valuation_assumptions,
    _workflow,
)


def _approved_intent(session: Session):
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    workflow.create_research_snapshot(candidate.id, _valuation_assumptions(security))
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        )
    )
    workflow.create_risk_proposal(candidate.id)
    request = ResearchDecisionRequest(
        decision=DecisionType.APPROVE,
        rationale="The version-locked evidence supports bounded paper risk.",
        typed_ticker="TEST",
    )
    approval, intent = workflow.decide(candidate.id, request)
    assert intent is not None
    return workflow, candidate, approval, intent, request


def test_evidence_rolls_back_when_snapshot_creation_fails(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    security = _security(session)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    before = session.scalar(
        select(func.count())
        .select_from(EvidenceItem)
        .where(EvidenceItem.candidate_id == candidate.id)
    )

    def fail_after_evidence_flush(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("controlled post-evidence failure")

    monkeypatch.setattr(workflow.research, "create_research_snapshot", fail_after_evidence_flush)
    with pytest.raises(RuntimeError, match="controlled post-evidence failure"):
        workflow.add_evidence(
            candidate.id,
            EvidenceItemInput(
                role=EvidenceRole.CORE,
                evidence_type="controlled_failure_fixture",
                statement="This row must not outlive a failed research snapshot.",
                confidence=1,
            ),
        )

    assert (
        session.scalar(
            select(func.count())
            .select_from(EvidenceItem)
            .where(EvidenceItem.candidate_id == candidate.id)
        )
        == before
    )


def test_exact_duplicate_evidence_reuses_evidence_and_research_snapshot(
    session: Session,
) -> None:
    security = _security(session)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    item = EvidenceItemInput(
        role=EvidenceRole.CONFIRMATORY,
        evidence_type="sec_filing",
        statement="The filing confirms the same reconciled owner-cash-flow bridge.",
        source_url="https://www.sec.gov/example-confirmation",
        evidence_text="Operating cash flow less capital expenditure remained stable.",
        confidence=0.95,
        provenance={"document_version": "2026-Q2"},
    )

    first_evidence, first_snapshot = workflow.add_evidence(candidate.id, item)
    second_evidence, second_snapshot = workflow.add_evidence(candidate.id, item)

    assert second_evidence.id == first_evidence.id
    assert second_snapshot.id == first_snapshot.id
    assert (
        session.scalar(
            select(func.count())
            .select_from(EvidenceItem)
            .where(
                EvidenceItem.candidate_id == candidate.id,
                EvidenceItem.evidence_type == "sec_filing",
                EvidenceItem.source_url == "https://www.sec.gov/example-confirmation",
            )
        )
        == 1
    )


def test_exact_approval_retry_reuses_the_active_intent(session: Session) -> None:
    workflow, candidate, first_approval, first_intent, request = _approved_intent(session)

    second_approval, second_intent = workflow.decide(candidate.id, request)

    assert second_approval.id == first_approval.id
    assert second_intent is not None and second_intent.id == first_intent.id


def test_backdated_detector_excludes_future_fundamentals_capital_and_price(
    session: Session,
) -> None:
    security = _security(session)
    cutoff = datetime(2026, 8, 10, 21, tzinfo=UTC)
    old_fundamental = FundamentalSnapshot(
        security_id=security.id,
        as_of=cutoff - timedelta(minutes=30),
        period_end=date(2026, 6, 30),
        fiscal_period="LTM",
        metrics={
            **share_basis_metrics(cutoff - timedelta(minutes=30)),
            "operating_cash_flow_ltm": {"value": "120000000", "unit": "USD"},
            "capital_expenditure_ltm": typed_metric_payload(
                "capital_expenditure_ltm",
                {
                    "value": "20000000",
                    "unit": "USD",
                    "accession": "old-filing",
                    "fiscal_period": "LTM",
                    "coverage": {"status": "broader_economic_capex"},
                },
                cutoff - timedelta(minutes=30),
            ),
            "interest_paid_ltm": {"value": "10000000", "unit": "USD"},
            "cash_flow_quality": {"status": "supported", "reasons": []},
            "share_count_quality": {"status": "ok"},
        },
        source_document_ids=["old-filing"],
        calculation_version="fixture.v1",
    )
    future_fundamental = FundamentalSnapshot(
        security_id=security.id,
        as_of=cutoff + timedelta(days=1),
        period_end=date(2026, 6, 30),
        fiscal_period="LTM",
        metrics={
            **old_fundamental.metrics,
            "operating_cash_flow_ltm": {"value": "900000000", "unit": "USD"},
        },
        source_document_ids=["future-restatement"],
        calculation_version="fixture.v2",
    )
    old_capital = CapitalStructureSnapshot(
        security_id=security.id,
        as_of=cutoff - timedelta(days=1),
        price=Decimal("8"),
        current_shares=Decimal("100000000"),
        market_cap=Decimal("800000000"),
        cash=Decimal("100000000"),
        debt=Decimal("200000000"),
        other_senior_claims=Decimal("0"),
        enterprise_value=Decimal("900000000"),
        source_document_ids=["old-filing"],
        calculation_version="fixture.v1",
    )
    future_capital = CapitalStructureSnapshot(
        security_id=security.id,
        as_of=cutoff + timedelta(days=1),
        price=Decimal("20"),
        current_shares=Decimal("200000000"),
        market_cap=Decimal("4000000000"),
        cash=Decimal("500000000"),
        debt=Decimal("0"),
        other_senior_claims=Decimal("0"),
        enterprise_value=Decimal("3500000000"),
        source_document_ids=["future-restatement"],
        calculation_version="fixture.v2",
    )
    old_bar = PriceBar(
        security_id=security.id,
        timestamp=cutoff - timedelta(hours=1),
        created_at=cutoff - timedelta(minutes=30),
        open=Decimal("8"),
        high=Decimal("9"),
        low=Decimal("8"),
        close=Decimal("9"),
        volume=1_000_000,
        feed="sip",
        delay_seconds=0,
    )
    future_bar = PriceBar(
        security_id=security.id,
        timestamp=cutoff + timedelta(hours=1),
        created_at=cutoff + timedelta(hours=1),
        open=Decimal("19"),
        high=Decimal("21"),
        low=Decimal("19"),
        close=Decimal("20"),
        volume=1_000_000,
        feed="sip",
        delay_seconds=0,
    )
    session.add_all(
        [old_fundamental, future_fundamental, old_capital, future_capital, old_bar, future_bar]
    )
    session.commit()

    finding = build_reverse_expectations_finding(session, security, cutoff)

    assert finding is not None
    capital_evidence = next(
        item for item in finding.evidence if item.evidence_type == "common_equity_bridge"
    )
    assert capital_evidence.provenance["fundamental_snapshot_id"] == str(old_fundamental.id)
    assert capital_evidence.provenance["capital_structure_snapshot_id"] == str(old_capital.id)
    assert capital_evidence.provenance["price_bar_id"] == str(old_bar.id)
    assert finding.calculation_version == REVERSE_EXPECTATIONS_CALCULATION_VERSION
    selected_cap = capital_evidence.statement.split("market cap is ", 1)[1].split(",", 1)[0]
    assert Decimal(selected_cap) == Decimal("900000000")
    assert finding.preliminary_valuation["status"] == "blocked_unreconciled_cash_bridge"


def test_late_fundamental_restatement_invalidates_active_same_security_intent(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, _, intent, _ = _approved_intent(session)
    security = _security(session)
    metrics = {
        "current_shares": {"value": "100000000", "unit": "shares"},
        "share_count_quality": {"status": "ok"},
        "cash": {"value": "100000000", "unit": "USD"},
        "debt_total": {"value": "200000000", "unit": "USD"},
    }
    first = session.scalar(
        select(FundamentalSnapshot)
        .where(FundamentalSnapshot.security_id == security.id)
        .order_by(FundamentalSnapshot.as_of.desc())
    )
    assert first is not None
    monkeypatch.setattr(
        "quant_research.services.fundamentals._normalize_companyfacts",
        lambda *_args, **_kwargs: metrics | {"debt_total": {"value": "350000000", "unit": "USD"}},
    )

    revised = persist_fundamentals(session, security, {}, datetime.now(UTC))
    session.commit()

    assert revised.id != first.id
    invalidation = session.scalar(
        select(TradeIntentInvalidation).where(
            TradeIntentInvalidation.trade_intent_id == intent.id,
            TradeIntentInvalidation.reason == "fundamental_snapshot_changed",
        )
    )
    assert invalidation is not None
    assert invalidation.details["fundamental_snapshot_id"] == str(revised.id)
