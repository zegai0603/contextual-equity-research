"""Financial fixtures exercise the shared event case producer, never live approvals."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    EvidenceItem,
    FundamentalSnapshot,
    PriceBar,
    Security,
)
from quant_research.domain.financials import TargetPriceContract
from quant_research.services.autonomous_assumptions import lineage_aware_research_assumptions
from quant_research.services.event_case_evidence import (
    CASE_EVIDENCE_TYPE,
    _claims,
    current_event_case_claims,
)
from quant_research.services.fundamentals import capital_bridge_at_price
from quant_research.services.research_valuation import build_research_packet
from tests.helpers.historical_inputs import FixedPortfolioSource
from tests.test_completed_period_repurchase import _source
from tests.test_event_underwriting import _candidate, _fundamentals
from tests.trade_ready_support import _fixture_store, _workflow


async def _setup(session: Session) -> tuple[Candidate, Security]:
    security = session.scalar(select(Security).where(Security.ticker == "TEST"))
    assert security is not None
    _fundamentals(session, security)
    source = _source("XRAY")
    text = "Test Systems (NASDAQ: TEST)\n" + source["text"].replace(source["issuer"], security.name)
    return await _candidate(session, "case-fixture", text), security


def _inputs(
    session: Session, candidate: Candidate, security: Security, assumptions: dict[str, Any]
) -> dict[str, Any]:
    fundamental = session.scalar(
        select(FundamentalSnapshot).where(FundamentalSnapshot.security_id == security.id)
    )
    capital = session.scalar(
        select(CapitalStructureSnapshot).where(CapitalStructureSnapshot.security_id == security.id)
    )
    assert capital is not None and security.last_price is not None
    return dict(
        candidate=candidate,
        security=security,
        fundamentals=fundamental,
        capital=capital,
        current=capital_bridge_at_price(capital, security.last_price),
        contract=TargetPriceContract.model_validate(assumptions["valuation_contract"]),
        assumptions=assumptions,
    )


def _evidence(session: Session, candidate: Candidate) -> list[EvidenceItem]:
    return list(
        session.scalars(select(EvidenceItem).where(EvidenceItem.candidate_id == candidate.id))
    )


async def test_current_case_reproduces_distinct_claims_and_reuses_unchanged_rows(
    session: Session,
    persisted_completed_price_bar: None,
) -> None:
    candidate, security = await _setup(session)
    session.expire_all()  # Begin from persisted inputs, as the worker does.
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    snapshot = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    original = _evidence(session, candidate)
    derived = [item for item in original if item.evidence_type == CASE_EVIDENCE_TYPE]
    assert len(derived) == 3
    assert all(item.evidence_text is None for item in derived)
    assert {tuple(item.provenance["supports_case_pillars"]) for item in derived} == {
        ("economic_mechanism",),
        ("variant_wedge",),
        ("market_implied_assumption",),
    }
    for item in derived:
        pillar = item.provenance["pillar"]
        assert snapshot.payload[pillar] == item.statement
        assert (
            item.provenance["inputs"]["market_snapshot_at"]
            != item.provenance["price_bar"]["timestamp"]
        )
        assert "metrics" not in item.provenance
    mechanism = next(item for item in derived if item.provenance["pillar"] == "economic_mechanism")
    assert mechanism.provenance["calculation"]["cash_delta"] == "0"
    assert mechanism.provenance["calculation"]["share_delta"] == "0"
    session.expire_all()  # DB numeric scale and timezone restoration must not create churn.
    repeated = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert repeated["event_case_evidence_hash"] == assumptions["event_case_evidence_hash"]
    assert {item.id for item in _evidence(session, candidate)} == {item.id for item in original}
    assert _workflow(session).create_research_snapshot(candidate.id, repeated).id == snapshot.id


@pytest.mark.parametrize("defect", ["missing", "value", "different_session", "future"])
async def test_unproved_price_keeps_case_unsupported_without_preventing_valuation(
    session: Session,
    persisted_completed_price_bar: None,
    defect: str,
) -> None:
    candidate, security = await _setup(session)
    bar = session.scalar(select(PriceBar).where(PriceBar.security_id == security.id))
    assert bar is not None
    if defect == "missing":
        session.delete(bar)
    elif defect == "value":
        bar.close += Decimal("1")
    elif defect == "different_session":
        bar.timestamp -= timedelta(days=1)
    else:
        bar.timestamp += timedelta(days=7)
    session.flush()
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert "event_case_evidence_hash" not in assumptions
    snapshot = _workflow(session).create_research_snapshot(candidate.id, assumptions)
    assert snapshot.valuation_run_id is not None
    assert not any(
        item["provenance"].get("supports_case_pillars") for item in snapshot.payload["evidence"]
    )


@pytest.mark.parametrize(
    "defect",
    [
        "hash",
        "statement",
        "calculation",
        "source",
        "source_absent",
        "stale_contract",
        "inactive",
        "provenance_non_dict",
        "pillar_object",
        "source_term_object",
    ],
)
async def test_altered_or_obsolete_evidence_cannot_support_the_current_case(
    session: Session,
    persisted_completed_price_bar: None,
    defect: str,
) -> None:
    candidate, security = await _setup(session)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    inputs = _inputs(session, candidate, security, assumptions)
    evidence = [
        EvidenceItem(
            **{
                column.key: deepcopy(getattr(item, column.key))
                for column in EvidenceItem.__table__.columns
            }
        )
        for item in _evidence(session, candidate)
    ]
    selected = next(item for item in evidence if item.evidence_type == CASE_EVIDENCE_TYPE)
    if defect == "provenance_non_dict":
        selected.provenance = []  # type: ignore[assignment]
    elif defect == "pillar_object":
        selected.provenance["pillar"] = ["economic_mechanism"]
    elif defect == "source_term_object":
        source = next(item for item in evidence if item.provenance.get("underwriting_term"))
        source.provenance["underwriting_term"] = ["repurchase_cash"]
    elif defect == "hash":
        selected.provenance["inputs"]["contract_hash"] = "altered"
    elif defect == "statement":
        selected.statement = "Unsupported claimed market mispricing"
    elif defect == "calculation":
        selected.provenance["calculation"]["cash_delta"] = "1000000000"
    elif defect in {"source", "source_absent"}:
        source = next(item for item in evidence if item.provenance.get("underwriting_term"))
        if defect == "source":
            source.evidence_text = "tampered source span"
        else:
            evidence.remove(source)
    elif defect == "inactive":
        selected.status = "inactive"
    else:
        inputs["contract"] = inputs["contract"].model_copy(
            update={
                "base_equity_value": inputs["contract"].base_equity_value.model_copy(
                    update={"value": Decimal("1")}
                )
            }
        )
    claims, ids = current_event_case_claims(evidence, **inputs)
    assert len(claims) < 3
    assert str(selected.id) not in ids


@pytest.mark.parametrize(
    "defect",
    ["non_dict", "missing_policy", "missing_model", "missing_rate", "zero_flow", "missing_clock"],
)
async def test_incomplete_assumptions_are_unsupported_not_a_packet_exception(
    session: Session,
    persisted_completed_price_bar: None,
    defect: str,
) -> None:
    candidate, security = await _setup(session)
    assumptions = deepcopy(
        lineage_aware_research_assumptions(
            session, candidate, security, object_store=_fixture_store(session)
        )
    )
    inputs = _inputs(session, candidate, security, assumptions)
    if defect == "non_dict":
        assumptions["sensitivities"] = None
    elif defect.startswith("missing_") and defect != "missing_clock":
        key = {
            "missing_policy": "policy",
            "missing_model": "model_run_id",
            "missing_rate": "discount_rate",
        }[defect]
        assumptions["sensitivities"].pop(key)
    elif defect == "missing_clock":
        security.market_data_as_of = None
    else:
        contract = inputs["contract"]
        inputs["contract"] = contract.model_copy(
            update={
                "scenario": contract.scenario.model_copy(
                    update={
                        "selected_cash_flow": contract.scenario.selected_cash_flow.model_copy(
                            update={"value": Decimal("0")}
                        )
                    }
                )
            }
        )
    assert current_event_case_claims(_evidence(session, candidate), **inputs) == ({}, set())


async def test_new_price_appends_claims_and_packet_excludes_old_support(
    session: Session,
    persisted_completed_price_bar: None,
) -> None:
    candidate, security = await _setup(session)
    before = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    old_rows = _evidence(session, candidate)
    old_case_ids = {str(item.id) for item in old_rows if item.evidence_type == CASE_EVIDENCE_TYPE}
    security.last_price = Decimal("9")
    bar = session.scalar(select(PriceBar).where(PriceBar.security_id == security.id))
    assert bar is not None
    session.add(
        PriceBar(
            security_id=security.id,
            timestamp=bar.timestamp + timedelta(seconds=1),
            open=Decimal("9"),
            high=Decimal("9"),
            low=Decimal("9"),
            close=Decimal("9"),
            volume=1000000,
            feed="sip",
            delay_seconds=0,
        )
    )
    session.flush()
    after = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    assert after["event_case_evidence_hash"] != before["event_case_evidence_hash"]
    evidence = _evidence(session, candidate)
    assert len([item for item in evidence if item.evidence_type == CASE_EVIDENCE_TYPE]) == 6
    # A raw event fact with arbitrary pillar tags cannot become derived case support.
    evidence.append(
        EvidenceItem(
            id=old_rows[0].id,
            candidate_id=candidate.id,
            evidence_type="fact",
            role=old_rows[0].role,
            status="active",
            confidence=1,
            statement="generic priority",
            source_url="https://example.com/source",
            provenance={
                "supports_case_pillars": [
                    "variant_wedge",
                    "market_implied_assumption",
                    "economic_mechanism",
                ]
            },
        )
    )
    evidence.append(
        EvidenceItem(
            id=old_rows[0].id,
            candidate_id=candidate.id,
            evidence_type="fact",
            role=old_rows[0].role,
            status="active",
            confidence=1,
            statement="Malformed raw metadata",
            source_url="https://example.com/source",
            provenance=[],
        )
    )
    inputs = _inputs(session, candidate, security, after)
    packet = build_research_packet(
        candidate,
        security,
        evidence,
        priority=candidate.research_priority,
        assumptions=after,
        falsifiers=[],
        input_hash="fixture",
        valuation=None,
        valuation_contract=inputs["contract"],
        capital_structure=inputs["capital"],
        current_capital=inputs["current"],
        decision_sensitivity={},
        valuation_role="underwritten_target",
        fundamental_snapshot=inputs["fundamentals"],
    )
    support = [
        item for item in packet["evidence"] if item["provenance"].get("supports_case_pillars")
    ]
    assert len(support) == 3
    assert not old_case_ids.intersection(item["id"] for item in packet["evidence"])
    assert all(packet[item["provenance"]["pillar"]] == item["statement"] for item in support)


async def test_bounded_capital_and_cash_proxy_are_labeled_assumptions(
    session: Session,
    persisted_completed_price_bar: None,
) -> None:
    candidate, security = await _setup(session)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    inputs = _inputs(session, candidate, security, assumptions)
    sensitivities = assumptions["sensitivities"] | {
        "bounded_capital": {"assumption_label": "source-backed debt upper bound"},
        "cash_interest_policy": "omitted_addback_after_interest_conservative_cash_proxy",
    }
    claim, calculation = _claims(
        inputs["contract"], sensitivities, inputs["current"], inputs["capital"].other_senior_claims
    )["market_implied_assumption"]
    assert "source-supported upper-bound debt assumption" in claim
    assert "conservative after-interest cash proxy" in claim
    assert calculation["capital_basis"] in claim and calculation["cash_flow_basis"] in claim


async def test_stored_event_candidate_is_never_prepared_or_approved_for_entry(
    session: Session,
    persisted_completed_price_bar: None,
) -> None:
    from quant_research.clock import utc_now
    from quant_research.db.models import ResearchApproval, ResearchSnapshot
    from quant_research.domain.research_schemas import PortfolioSnapshotInput
    from quant_research.services.autonomous_recovery import AutonomousCandidateRecovery
    from quant_research.services.autonomous_research import AutonomousResearchPolicy

    candidate, _ = await _setup(session)
    policy = AutonomousResearchPolicy(
        session,
        FixedPortfolioSource(PortfolioSnapshotInput(as_of=utc_now(), nav="100000", cash="100000")),
        AutonomousCandidateRecovery(session),
        object_store=_fixture_store(session),
    )
    prepared = await policy.prepare_candidates()
    assert prepared["prepared"] == []
    approved, _ = policy.approve_ready_candidates()
    assert approved == []
    for model in (ResearchSnapshot, ResearchApproval):
        assert session.scalar(select(model).where(model.candidate_id == candidate.id)) is None


async def test_case_enterprise_multiple_includes_additional_assumed_senior_reserve_once(
    session: Session,
    persisted_completed_price_bar: None,
) -> None:
    candidate, security = await _setup(session)
    assumptions = lineage_aware_research_assumptions(
        session, candidate, security, object_store=_fixture_store(session)
    )
    inputs = _inputs(session, candidate, security, assumptions)
    contract = inputs["contract"].model_copy(deep=True)
    baseline = inputs["capital"].other_senior_claims
    claims = contract.scenario.capital_structure.other_senior_claims.model_copy(
        update={"value": baseline + Decimal("300062000")}
    )
    capital_structure = contract.scenario.capital_structure.model_copy(
        update={"other_senior_claims": claims}
    )
    contract = contract.model_copy(
        update={
            "scenario": contract.scenario.model_copy(
                update={"capital_structure": capital_structure}
            )
        }
    )
    _, proof = _claims(contract, assumptions["sensitivities"], inputs["current"], baseline)[
        "market_implied_assumption"
    ]
    assert Decimal(proof["enterprise_value"]) == inputs["current"].enterprise_value + Decimal(
        "300062000"
    )
    assert Decimal(proof["additional_scenario_senior_claims"]) == Decimal("300062000")
    assert (
        Decimal(proof["enterprise_cash_multiple"])
        == Decimal(proof["enterprise_value"]) / contract.scenario.selected_cash_flow.value
    )
