"""Connected production services with original earnings; no trade authority is fabricated."""

from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from quant_research.clock import SimulationClock, use_clock
from quant_research.db.models import CapitalStructureSnapshot, Document, Security, ValuationRun
from quant_research.domain.enums import DetectorMaturity
from quant_research.payload_hash import hash_payload
from quant_research.processing.valuation import reward_risk_entry_ceiling
from quant_research.services.autonomous_assumptions import (
    automatic_underwritten_research_assumptions,
    lineage_aware_research_assumptions,
)
from quant_research.services.fundamentals import capital_bridge_at_price
from quant_research.services.portfolio_risk import evaluate_risk_proposal
from quant_research.services.research_decisions import approval_eligibility_failures
from quant_research.services.research_valuation import prepare_valuation_contract
from quant_research.services.research_workflow import ResearchWorkflow
from quant_research.services.reverse_expectations_inputs import ReverseExpectationsInputs
from quant_research.services.reverse_expectations_scan import build_reverse_expectations_finding
from quant_research.services.sec_obligation_resolution import candidate_claims_resolution
from tests.test_parent_earnings_source import original_source_store, source_scope


def original_case(session, *, raws=None, price=Decimal("179.31")):
    security, fundamental, documents, cutoff = source_scope(raws)
    session.info["original_source_store"] = original_source_store(documents)
    quote = datetime(2026, 10, 8, 4, tzinfo=UTC)
    security.name = "EnerSys"
    security.active_from = date(2004, 7, 31)  # Disposable ORM identity, not eligibility proof.
    security.last_price, security.market_data_as_of = price, quote
    security.avg_daily_dollar_volume = Decimal("10000000")  # Test liquidity, not native proof.
    capital = CapitalStructureSnapshot(
        security_id=security.id,
        as_of=cutoff,
        price=price,
        current_shares=Decimal(fundamental.metrics["current_shares"]["value"]),
        market_cap=price * Decimal(fundamental.metrics["current_shares"]["value"]),
        cash=Decimal(fundamental.metrics["cash"]["value"]),
        debt=Decimal(fundamental.metrics["debt_total"]["value"]),
        other_senior_claims=0,
        enterprise_value=0,
        source_document_ids=[
            *fundamental.source_document_ids,
            "current_capital_sha256:"
            + hash_payload(fundamental.metrics["current_capital_reconciliation"]),
        ],
        calculation_version="fixture.original-capital",
    )
    session.add_all([security, fundamental, capital, *documents.values()])
    session.flush()
    inputs = ReverseExpectationsInputs(
        fundamental, capital, (price, quote, None), DetectorMaturity.MATURE, documents
    )
    finding = build_reverse_expectations_finding(
        session,
        security,
        cutoff,
        inputs=inputs,
        object_store=session.info.get("original_source_store"),
    )
    assert finding is not None
    assert finding.preliminary_valuation["status"] == "source_supported"
    # Earnings retain recognized RPA fees; the original price remains unattractive.
    if price == Decimal("179.31"):
        assert finding.preliminary_valuation["expectations_gap_present"] is False
    assert not finding.missing_core_evidence
    candidate = ResearchWorkflow(
        session, object_store=session.info.get("original_source_store")
    ).record_finding(finding)
    return security, fundamental, capital, candidate, cutoff


def test_original_earnings_reaches_writer_publication_history_and_economic_decision(session):
    security, fundamental, capital, candidate, cutoff = original_case(session)
    with use_clock(SimulationClock(cutoff)):
        packet = automatic_underwritten_research_assumptions(candidate, security)
        contract, base, downside = prepare_valuation_contract(
            packet,
            current_price=security.last_price,
            capital_structure=capital,
            current_capital=capital_bridge_at_price(capital, security.last_price),
            readiness=[],
            fundamental_snapshot=fundamental,
            session=session,
            object_store=session.info.get("original_source_store"),
        )
        assert contract is not None
        assert contract.scenario.as_of == cutoff  # Source cutoff differs from quote clock.
        assert contract.scenario.reference_price.as_of == security.market_data_as_of
        assert Decimal("97") < base < Decimal("98")
        assert Decimal("55") < downside < Decimal("56")
        assert security.last_price > base > downside
        assert len(packet["sensitivities"]["earnings_multiple_grid"]) == 12
        assert "2,849" in packet["sensitivities"]["source_accounting_signals"]
        assert "not LTM cash costs" in packet["sensitivities"]["cost_recognition"]
        # Ordinary underwriting completes; the real price still cannot qualify for entry.
        ordinary = lineage_aware_research_assumptions(
            session, candidate, security, object_store=session.info.get("original_source_store")
        )
        assert ordinary["valuation_role"] == "underwritten_target"
        assert ordinary["underwriting_resolution"]["status"] == "ready"
        snapshot = ResearchWorkflow(
            session, object_store=session.info.get("original_source_store")
        ).create_research_snapshot(candidate.id, ordinary)
        assert snapshot.readiness_failures == []
        valuation = session.scalar(
            select(ValuationRun).where(ValuationRun.candidate_id == candidate.id)
        )
        assert valuation is not None
        assert valuation.inputs["scenario"]["parent_earnings_capitalization"]
        assert snapshot.payload["economic_mechanism"]
        risk = evaluate_risk_proposal(
            readiness_failures=snapshot.readiness_failures,
            now=cutoff,
            portfolio_as_of=cutoff,
            current_price=security.last_price,
            valuation_entry_ceiling=reward_risk_entry_ceiling(base, downside),
            valuation_downside_value=downside,
            has_held_position=False,
            nav=Decimal("100000"),  # Declared unit-test portfolio, no native eligibility claim.
            cash=Decimal("100000"),
            average_daily_dollar_volume=security.avg_daily_dollar_volume,
            sector_exposure=0,
            experimental=False,
            decision_sensitivity={},
        )
        eligibility = approval_eligibility_failures(base_failures=risk.failures)
        assert "current_price_above_two_to_one_entry_ceiling" in eligibility
        assert risk.unwaivable_research_blockers == []
        # Retrying immutable same inputs preserves scenario generation and valuation identity.
        retry = lineage_aware_research_assumptions(
            session, candidate, security, object_store=session.info.get("original_source_store")
        )
        assert retry["valuation_contract"] == ordinary["valuation_contract"]


@pytest.mark.parametrize(
    "damage", ["missing_subject", "cik", "id", "session_cik", "missing_session_subject"]
)
def test_parent_publication_requires_independent_actual_subject(session, damage):
    security, fundamental, capital, candidate, cutoff = original_case(session)
    packet = automatic_underwritten_research_assumptions(candidate, security)
    expected_cik = security.cik
    supplied = Security(id=security.id, cik=expected_cik)
    authority = None
    if damage == "missing_subject":
        supplied = None
    elif damage == "cik":
        supplied.cik = "0000000999"
    elif damage == "id":
        supplied.id = uuid4()
    elif damage == "session_cik":
        authority = session
        security.cik = "0000000999"  # A copied valid subject cannot override the actual row.
    else:
        authority = session
        fundamental = deepcopy(fundamental)
        fundamental.security_id = uuid4()
        supplied.id = fundamental.security_id
    documents = {str(doc.id): doc for doc in session.scalars(select(Document))}
    with (
        use_clock(SimulationClock(cutoff)),
        pytest.raises(ValueError, match="actual issuer subject"),
    ):
        prepare_valuation_contract(
            packet,
            current_price=security.last_price,
            capital_structure=capital,
            current_capital=capital_bridge_at_price(capital, security.last_price),
            readiness=[],
            fundamental_snapshot=fundamental,
            session=authority,
            filing_documents_by_id=documents,
            object_store=session.info["original_source_store"],
            subject_security=supplied,
        )


@pytest.mark.parametrize("use_session", [False, True])
def test_parent_publication_actual_subject_preserves_original_values(session, use_session):
    security, fundamental, capital, candidate, cutoff = original_case(session)
    packet = automatic_underwritten_research_assumptions(candidate, security)
    documents = {str(doc.id): doc for doc in session.scalars(select(Document))}
    supplied = Security(id=uuid4(), cik="0000000999") if use_session else security
    with use_clock(SimulationClock(cutoff)):
        contract, base, downside = prepare_valuation_contract(
            packet,
            current_price=security.last_price,
            capital_structure=capital,
            current_capital=capital_bridge_at_price(capital, security.last_price),
            readiness=[],
            fundamental_snapshot=fundamental,
            session=session if use_session else None,
            filing_documents_by_id=documents,
            object_store=session.info["original_source_store"],
            subject_security=supplied,
        )
    assert contract is not None
    assert base == Decimal("97.24547946797724034654546995")
    assert downside == Decimal("55.56884541027270876945455425")
    assert security.last_price > base > downside


@pytest.mark.parametrize("entries", [None, "bad", {}, [None], ["bad"]])
def test_parent_publication_rejects_malformed_inventory_before_lookup(session, entries):
    security, fundamental, capital, candidate, cutoff = original_case(session)
    packet = automatic_underwritten_research_assumptions(candidate, security)
    fundamental.metrics["sec_filing_evidence_manifest"]["documents"] = entries
    with (
        use_clock(SimulationClock(cutoff)),
        pytest.raises(ValueError, match="inventory.*structure"),
    ):
        prepare_valuation_contract(
            packet,
            current_price=security.last_price,
            capital_structure=capital,
            current_capital=capital_bridge_at_price(capital, security.last_price),
            readiness=[],
            fundamental_snapshot=fundamental,
            session=session,
            object_store=session.info["original_source_store"],
        )


@pytest.mark.parametrize("damage", ["source_model", "source_missing", "target"])
def test_publication_never_borrows_generic_ni_or_target_only_authority(session, damage):
    security, fundamental, capital, candidate, cutoff = original_case(session)
    with use_clock(SimulationClock(cutoff)):
        packet = automatic_underwritten_research_assumptions(candidate, security)
        packet = deepcopy(packet)
        documents = None
        if damage == "source_model":
            packet["valuation_contract"]["scenario"]["parent_earnings_capitalization"] = None
        elif damage == "source_missing":
            documents = {}
        else:
            packet["valuation_contract"]["base_equity_value"]["value"] = "999999999999"
        with pytest.raises(ValueError):
            prepare_valuation_contract(
                packet,
                current_price=security.last_price,
                capital_structure=capital,
                current_capital=capital_bridge_at_price(capital, security.last_price),
                readiness=[],
                fundamental_snapshot=fundamental,
                session=session,
                filing_documents_by_id=documents,
                object_store=session.info.get("original_source_store"),
            )


def test_missing_original_source_is_an_ordinary_acquisition_blocker(session):
    security, fundamental, capital, _, cutoff = original_case(session)
    inputs = ReverseExpectationsInputs(
        fundamental,
        capital,
        (security.last_price, security.market_data_as_of, None),
        DetectorMaturity.MATURE,
        {},
    )
    reasons = []
    assert (
        build_reverse_expectations_finding(
            session,
            security,
            cutoff,
            inputs=inputs,
            unavailable_input_reasons=reasons,
            object_store=session.info.get("original_source_store"),
        )
        is None
    )
    assert reasons == ["parent_earnings_original_source_incomplete"]


def test_earnings_candidate_claims_are_reauthenticated_before_automatic_writer(session):
    _, fundamental, _, candidate, _ = original_case(session)
    expected = candidate.research_priority["preliminary_valuation"][
        "common_equity_claims_resolution"
    ]
    assert expected["status"] == "clear"
    assert expected["valuation_basis"] == "parent_common_earnings"
    assert (
        candidate_claims_resolution(
            session, candidate, object_store=session.info.get("original_source_store")
        )
        == expected
    )
    fundamental.metrics = deepcopy(fundamental.metrics)
    fundamental.metrics["sec_filing_evidence_manifest"]["manifest_hash"] = "0" * 64
    with pytest.raises(ValueError):
        candidate_claims_resolution(
            session, candidate, object_store=session.info.get("original_source_store")
        )
