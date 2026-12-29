"""Synthetic provider-input control; never evidence of a qualifying real investment."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from quant_research.adapters.sec import issuer_filing_manifest
from quant_research.db.models import (
    ApprovedTradeIntentRecord,
    CandidatePublication,
    Document,
    FundamentalSnapshot,
    PriceBar,
    ResearchApproval,
    ResearchSnapshot,
    Security,
)
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.fundamentals import build_capital_structure, persist_fundamentals
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.pipeline_documents import NORMALIZATION_PROOF_METADATA_KEY
from quant_research.services.sec_filing_evidence import persist_issuer_filing_manifest
from tests.event_candidate_support import reopen_retired_event_entry
from tests.paper_execution_support import FakeExecutionClient, FakePortfolioSource, _settings
from tests.test_event_underwriting import _candidate, _companyfacts, _fundamentals
from tests.test_sec_filing_evidence import _clock_headers
from tests.trade_ready_support import _fixture_store


def _source_complete_control(session, *, offering):
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    _fundamentals(session, security, offering=offering)
    store = _fixture_store(session)
    originals = {}
    for document in session.scalars(select(Document)):
        originals[document.provider_id] = RawDocument(
            provider_id=document.provider_id,
            source_name="sec_edgar",
            source_type=SourceType.SEC,
            evidence_tier=EvidenceTier.PRIMARY,
            canonical_url=document.canonical_url,
            title=document.title,
            raw_bytes=store.get_immutable(document.object_key),
            content_type=document.content_type,
            published_at=document.published_at.replace(tzinfo=UTC),
            effective_at=document.effective_at.replace(tzinfo=UTC),
            first_seen_at=document.first_seen_at.replace(tzinfo=UTC),
            retrieved_at=document.retrieved_at.replace(tzinfo=UTC),
            provider_metadata={
                key: value
                for key, value in document.provider_metadata.items()
                if key != NORMALIZATION_PROOF_METADATA_KEY
            },
        )
    now = datetime.now(UTC)
    recent = {
        "accessionNumber": list(originals),
        "form": [raw.provider_metadata["form"] for raw in originals.values()],
        "acceptanceDateTime": [raw.published_at.isoformat() for raw in originals.values()],
        "primaryDocument": ["filing.htm"] * len(originals),
    }
    manifest = issuer_filing_manifest(
        {"cik": security.cik, "filings": {"recent": recent}},
        security.cik,
        now,
        required_accessions=set(originals),
    )
    receipt = persist_issuer_filing_manifest(
        session,
        store,
        security,
        manifest,
        originals,
        clock_headers=_clock_headers(security, manifest, now),
    )
    assert receipt["complete"] is True, receipt
    facts = _companyfacts()
    facts["cik"] = security.cik
    for taxonomy in facts["facts"].values():
        for concept in taxonomy.values():
            for values in concept["units"].values():
                for item in values:
                    item["accn"] = {
                        "annual-2025": "0000123456-26-000001",
                        "quarter-2026": "0000123456-26-000002",
                    }[item["accn"]]
    previous = session.scalar(select(FundamentalSnapshot))
    fundamental = persist_fundamentals(
        session,
        security,
        facts,
        now,
        raw_object_key=store.put_immutable(
            "sec_companyfacts", security.cik, json.dumps(facts).encode()
        ),
        share_actions_coverage=previous.metrics["share_actions_coverage"],
        primary_filing_documents=tuple(originals.values()),
        filing_evidence_manifest=receipt,
    )
    assert build_capital_structure(session, security, fundamental, now) is not None
    if offering:
        assert fundamental.metrics["cash"]["value"] == "100000000"
        assert fundamental.metrics["proforma_cash"]["value"] == "150000000"
        assert "proforma_current_shares" not in fundamental.metrics
    session.commit()
    return security


@pytest.mark.parametrize("price, qualifies", [("8.50", True), ("100", False)])
@pytest.mark.parametrize("offering", [False, True])
async def test_synthetic_source_to_policy_advancement_without_readiness_bypass(
    session, persisted_completed_price_bar, monkeypatch, price, qualifies, offering
):
    # The intent is built the way the retired event path approved YELP before its retirement.
    reopen_retired_event_entry(monkeypatch)
    # Coherent hypothetical provider observations, not altered real investment evidence.
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    security.last_price = security.eligibility_price = Decimal(price)
    bar = session.scalar(select(PriceBar))
    bar.open = bar.high = bar.low = bar.close = Decimal(price)
    session.commit()
    security = _source_complete_control(session, offering=offering)
    assert security.market_cap >= 500_000_000
    day = security.market_data_as_of.strftime("%B %-d, %Y")
    candidate = await _candidate(
        session,
        "positive-control",
        "Test Systems (NASDAQ: TEST) completed a share repurchase of $50 million "
        f"for 5 million shares effective {day}.",
    )
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )
    published = ResearchPipeline(
        session, _fixture_store(session), DeterministicModelProvider()
    ).publish_daily_queue()
    assert [item.id for item in published] == [candidate.id]
    assert session.scalar(select(CandidatePublication)) is not None
    prepared = await service.research.prepare_candidates()
    assert prepared["blocked"] == [], prepared
    assert len(prepared["prepared"]) == 1, (
        prepared,
        candidate.status,
        candidate.final_score,
        candidate.score_components,
        candidate.hard_gate_failures,
    )
    assumptions = session.scalar(select(ResearchSnapshot)).payload["assumptions"]
    scenario = assumptions["valuation_contract"]["scenario"]
    assert Decimal(scenario["capital_structure"]["cash"]["value"]) == (
        150_000_000 if offering else 100_000_000
    )
    assert Decimal(scenario["share_schedule"]["projected_shares"]["value"]) == 95_000_000
    assert assumptions["sensitivities"]["cash_delta"] == "-50000000"
    assert assumptions["sensitivities"]["share_delta"] == "-5000000"
    approved, blocked = service.research.approve_ready_candidates()
    if not qualifies:
        assert approved == []
        assert blocked and "price" in blocked[0]["reason"], blocked
        assert session.scalar(select(ResearchApproval)) is None
        assert session.scalar(select(ApprovedTradeIntentRecord)) is None
        assert client.submit_count == client.cancel_count == 0
        return
    assert blocked == [], blocked
    assert len(approved) == 1, approved
    approval = session.scalar(select(ResearchApproval))
    intent = session.scalar(select(ApprovedTradeIntentRecord))
    assert approval.candidate_id == candidate.id
    assert approval.approval_mode.value == "policy"
    assert intent is not None and intent.executable is False
    assert service.research.approve_ready_candidates() == ([], [])
    assert len(list(session.scalars(select(ResearchApproval)))) == 1
    assert len(list(session.scalars(select(ApprovedTradeIntentRecord)))) == 1
    assert client.submit_count == client.cancel_count == 0
