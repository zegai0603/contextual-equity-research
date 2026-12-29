from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    Candidate,
    PortfolioPosition,
    PortfolioSnapshot,
    TradeIntentInvalidation,
)
from quant_research.domain.enums import (
    DecisionType,
    DetectorMaturity,
    EventArchetype,
    EvidenceRole,
    EvidenceTier,
    SourceType,
)
from quant_research.domain.research_schemas import (
    EvidenceItemInput,
    PortfolioPositionInput,
    PortfolioSnapshotInput,
    ResearchDecisionRequest,
)
from quant_research.domain.source_schemas import (
    ContingentAssetExtraction,
    EntityMatch,
    EvidenceSpan,
    ExtractedEvent,
    RawDocument,
)
from quant_research.processing.valuation import (
    MODERATE_RISK_POLICY,
)
from quant_research.services.evaluation import audit_candidate_evidence
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.research_errors import ResearchReadinessError
from quant_research.storage import MemoryObjectStore
from tests.trade_ready_support import (
    _capital_structure,
    _finding,
    _security,
    _valuation_assumptions,
    _workflow,
)


def test_equivalent_account_observation_preserves_its_actual_clock(session: Session) -> None:
    workflow = _workflow(session)
    first_input = PortfolioSnapshotInput(
        as_of=datetime.now(UTC) - timedelta(minutes=5, seconds=1),
        nav=Decimal("100000"),
        cash=Decimal("100000"),
        source_metadata={"source": "alpaca_paper", "environment": "paper", "authoritative": True},
    )
    first = workflow.ingest_portfolio(first_input)
    observed = first_input.model_copy(
        update={"as_of": first_input.as_of + timedelta(minutes=4, seconds=59)}
    )
    refreshed = workflow.ingest_portfolio(observed)

    assert refreshed.id != first.id
    assert refreshed.as_of.replace(tzinfo=UTC) == observed.as_of
    assert refreshed.source_metadata["risk_state_hash"] == first.source_metadata["risk_state_hash"]
    assert workflow.ingest_portfolio(observed).id == refreshed.id
    assert session.scalar(select(func.count()).select_from(PortfolioSnapshot)) == 2
    assert session.scalar(select(func.count()).select_from(TradeIntentInvalidation)) == 0


def test_unknown_account_ticker_cannot_leave_a_partial_authoritative_snapshot(
    session: Session,
) -> None:
    security = _security(session)
    portfolio = PortfolioSnapshotInput(
        as_of=datetime.now(UTC),
        nav=Decimal("100000"),
        cash=Decimal("99000"),
        positions=tuple(
            PortfolioPositionInput(
                ticker=ticker, quantity=Decimal("1"), market_value=Decimal("500")
            )
            for ticker in (security.ticker, "UNKNOWN")
        ),
        source_metadata={"source": "alpaca_paper", "environment": "paper", "authoritative": True},
    )
    with pytest.raises(ResearchReadinessError, match="portfolio ticker not found: UNKNOWN"):
        _workflow(session).ingest_portfolio(portfolio)
    # Reconciliation may commit its failure control event after the rejected ingest.
    session.commit()
    assert session.scalar(select(func.count()).select_from(PortfolioSnapshot)) == 0
    assert session.scalar(select(func.count()).select_from(PortfolioPosition)) == 0


def test_equivalent_alpaca_refresh_does_not_invalidate_intent(session: Session) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    candidate = workflow.record_finding(_finding(security, DetectorMaturity.MATURE))
    workflow.create_research_snapshot(
        candidate.id,
        _valuation_assumptions(security),
    )
    first_as_of = datetime.now(UTC)
    first = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_as_of,
            nav=Decimal("100000"),
            cash=Decimal("100000"),
            source_metadata={"source": "alpaca_paper"},
        )
    )
    workflow.create_risk_proposal(candidate.id)
    _, intent = workflow.decide(
        candidate.id,
        ResearchDecisionRequest(
            decision=DecisionType.APPROVE,
            rationale="The version-locked packet supports bounded paper risk.",
            typed_ticker="TEST",
        ),
    )
    assert intent is not None

    same = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_as_of + timedelta(minutes=6),
            nav=Decimal("100000.00"),
            cash=Decimal("100000.00"),
            source_metadata={"source": "alpaca_paper"},
        )
    )
    assert same.id != first.id
    assert (
        session.scalar(
            select(TradeIntentInvalidation).where(
                TradeIntentInvalidation.trade_intent_id == intent.id
            )
        )
        is None
    )

    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_as_of + timedelta(minutes=12),
            nav=Decimal("99000"),
            cash=Decimal("99000"),
            source_metadata={"source": "alpaca_paper"},
        )
    )
    invalidation = session.scalar(
        select(TradeIntentInvalidation).where(TradeIntentInvalidation.trade_intent_id == intent.id)
    )
    assert invalidation is not None
    assert invalidation.reason == "portfolio_snapshot_changed"
    workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_as_of + timedelta(minutes=18),
            nav=Decimal("98000"),
            cash=Decimal("98000"),
            source_metadata={"source": "alpaca_paper"},
        )
    )
    assert (
        session.scalar(
            select(func.count())
            .select_from(TradeIntentInvalidation)
            .where(
                TradeIntentInvalidation.trade_intent_id == intent.id,
                TradeIntentInvalidation.reason == "portfolio_snapshot_changed",
            )
        )
        == 1
    )


def test_mark_to_market_movement_changes_risk_identity_but_not_transaction_identity(
    session: Session,
) -> None:
    security = _security(session)
    workflow = _workflow(session)
    first_as_of = datetime.now(UTC)
    first = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_as_of,
            nav=Decimal("100000"),
            cash=Decimal("90000"),
            positions=(
                PortfolioPositionInput(
                    ticker=security.ticker,
                    quantity=Decimal("100"),
                    market_value=Decimal("10000"),
                ),
            ),
            source_metadata={"source": "alpaca_paper"},
        )
    )

    refreshed = workflow.ingest_portfolio(
        PortfolioSnapshotInput(
            as_of=first_as_of + timedelta(minutes=6),
            nav=Decimal("101000"),
            cash=Decimal("90000"),
            positions=(
                PortfolioPositionInput(
                    ticker=security.ticker,
                    quantity=Decimal("100"),
                    market_value=Decimal("11000"),
                ),
            ),
            source_metadata={"source": "alpaca_paper"},
        )
    )

    assert refreshed.id != first.id
    assert refreshed.source_metadata["state_hash"] == first.source_metadata["state_hash"]
    assert refreshed.source_metadata["risk_state_hash"] != first.source_metadata["risk_state_hash"]
    assert refreshed.source_metadata["risk_state_version"] == "portfolio-risk-state.v2"


def test_core_gap_flows_to_risk_until_source_linked_evidence_resolves_it(
    session: Session,
) -> None:
    security = _security(session)
    _capital_structure(session, security)
    workflow = _workflow(session)
    gap = "Issuer-specific senior claims and dilution review"
    finding = _finding(security, DetectorMaturity.MATURE).model_copy(
        update={"missing_core_evidence": (gap,)}
    )
    candidate = workflow.record_finding(finding)
    assumptions = _valuation_assumptions(security)
    unresolved = workflow.create_research_snapshot(candidate.id, assumptions)
    assert f"unresolved_core_evidence:{gap}" in unresolved.readiness_failures

    workflow.add_evidence(
        candidate.id,
        EvidenceItemInput(
            role=EvidenceRole.CORE,
            evidence_type="sec_capital_structure_review",
            statement="The filing reconciles debt, senior claims, and diluted shares.",
            source_url="https://www.sec.gov/example-capital-structure",
            evidence_text="Borrowings and diluted shares are disclosed in the filing.",
            confidence=0.95,
            provenance={"resolves_core_evidence": [gap]},
        ),
    )
    resolved = workflow.create_research_snapshot(candidate.id, assumptions)
    assert f"unresolved_core_evidence:{gap}" not in resolved.readiness_failures
    audit = audit_candidate_evidence(session, candidate)
    assert f"unresolved_core_evidence:{gap}" not in audit["audit"]["core_execution_blockers"]


def test_position_sizing_uses_all_moderate_constraints() -> None:
    result = MODERATE_RISK_POLICY.size_position(
        nav=Decimal("100000"),
        cash=Decimal("90000"),
        downside_fraction=Decimal("0.25"),
        average_daily_dollar_volume=Decimal("10000000"),
        sector_exposure=Decimal("24000"),
        experimental=False,
    )
    assert result.maximum_notional == Decimal("1000")
    assert result.binding_constraint == "sector_headroom"
    assert MODERATE_RISK_POLICY.calculation_version == "moderate-risk-policy.v3"
    assert MODERATE_RISK_POLICY.constraint_metadata() == {
        "position_cap_mature": "0.05",
        "position_cap_experimental": "0.025",
        "loss_budget_mature": "0.01",
        "loss_budget_experimental": "0.005",
        "daily_adv_participation": "0.15",
        "exit_days": 3,
        "sector_cap": "0.25",
        "required_reward_risk": "2.0",
    }


@pytest.mark.asyncio
async def test_source_linked_appn_style_asset_is_extracted_without_opening_an_opportunity(
    session: Session,
) -> None:
    security = _security(session)
    text = (
        "Test Systems (NASDAQ: TEST) owns an insurance recovery contract "
        "with a stated value of $50 million."
    )
    start = text.index("Test Systems")

    class Provider:
        name = "fixture"

        async def extract(self, *_: object) -> ExtractedEvent:
            return ExtractedEvent(
                archetype=EventArchetype.CORPORATE_ACTION,
                subtype="insurance_recovery",
                headline="TEST discloses insurance recovery contract",
                summary=text,
                entities=(
                    EntityMatch(
                        security_id=security.id,
                        ticker="TEST",
                        cik=security.cik,
                        confidence=0.99,
                        matched_text="TEST",
                    ),
                ),
                claims=(),
                contingent_assets=(
                    ContingentAssetExtraction(
                        asset_type="insurance recovery contract",
                        economic_owner="TEST common equity",
                        gross_value=Decimal("50"),
                        unit="USD_million",
                        conditions=("Insurer validates the covered claim",),
                        evidence=EvidenceSpan(start=start, end=len(text), text=text),
                        confidence=0.96,
                    ),
                ),
                financial_drivers=("free_cash_flow",),
                confidence=0.95,
                model_provider="fixture",
                model_name="fixture-v1",
                schema_version="event.v2",
            )

    now = datetime.now(UTC)
    pipeline = ResearchPipeline(session, MemoryObjectStore(), Provider())  # type: ignore[arg-type]
    market_event = await pipeline.process_document(
        RawDocument(
            provider_id="appn-style-fixture",
            source_name="fixture_primary",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=("https://www.sec.gov/Archives/edgar/data/123456/appn-style-fixture.htm"),
            title="TEST discloses insurance recovery contract",
            raw_bytes=text.encode(),
            content_type="text/plain",
            published_at=now,
            first_seen_at=now,
            retrieved_at=now,
            effective_at=now,
        )
    )
    # The structured asset is still validated with the event. Since the event detectors' retirement
    # extraction opens no opportunity, and no separate CONTINGENT_ASSET one is recorded either.
    assert market_event is not None and market_event.security_id == security.id
    assert market_event.archetype == EventArchetype.CORPORATE_ACTION
    assert session.scalar(select(Candidate).where(Candidate.security_id == security.id)) is None
