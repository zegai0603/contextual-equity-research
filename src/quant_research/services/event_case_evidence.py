"""Reproducible event case claims from an already validated financial contract."""

import json
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from quant_research.clock import aware_datetime
from quant_research.db.models import (
    Candidate,
    CapitalStructureSnapshot,
    Document,
    EvidenceItem,
    FundamentalSnapshot,
    ModelRun,
    Security,
)
from quant_research.domain.enums import EvidenceRole
from quant_research.domain.financials import TargetPriceContract
from quant_research.services.daily_bars import completed_price_bars
from quant_research.services.fundamentals import CurrentCapitalBridge, capital_bridge_at_price
from quant_research.services.research_intents import lock_candidate
from quant_research.services.sec_event_terms import period_corroboration_is_current

CASE_EVIDENCE_VERSION = "event-case-evidence.v1"
CASE_EVIDENCE_TYPE = "event_underwritten_case"


def _hash(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _number(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _contract_hash(contract: TargetPriceContract) -> str:
    payload = contract.model_dump(mode="json")
    # The caller assigns an immutable scenario revision after underwriting. Its
    # ordinal is not a financial input; all amounts, clocks and source fields are.
    payload["scenario"].pop("version")
    payload["scenario"]["reference_price"]["value"] = _number(
        contract.scenario.reference_price.value
    )
    return _hash(payload)


def _identity(
    candidate: Candidate,
    security: Security,
    fundamentals: FundamentalSnapshot,
    capital: CapitalStructureSnapshot,
    contract: TargetPriceContract,
    sensitivities: dict[str, Any],
) -> dict[str, Any]:
    assert security.market_data_as_of is not None
    return {
        "version": CASE_EVIDENCE_VERSION,
        "candidate_id": str(candidate.id),
        "contract_hash": _contract_hash(contract),
        "fundamental_snapshot_id": str(fundamentals.id),
        "capital_structure_snapshot_id": str(capital.id),
        "event_model_run_id": sensitivities["model_run_id"],
        "financial_policy": sensitivities["policy"],
        "market_price": _number(contract.scenario.reference_price.value),
        "market_snapshot_at": aware_datetime(security.market_data_as_of).isoformat(),
        "sensitivities_hash": _hash(sensitivities),
    }


def _source_hash(evidence: list[EvidenceItem], source_ids: set[str]) -> str:
    return _hash(
        [
            {
                "id": str(item.id),
                "document_id": str(item.document_id),
                "statement": item.statement,
                "evidence_text": item.evidence_text,
                "provenance": item.provenance,
            }
            for item in sorted(evidence, key=lambda item: str(item.id))
            if str(item.id) in source_ids
        ]
    )


def _claims(
    contract: TargetPriceContract,
    sensitivities: dict[str, Any],
    current: CurrentCapitalBridge,
    snapshot_senior_claims: Decimal,
) -> dict[str, tuple[str, dict[str, Any]]]:
    scenario = contract.scenario
    shares = scenario.share_schedule.projected_shares.value
    base = contract.base_equity_value.value / shares
    downside = contract.downside_equity_value.value / shares
    cash = scenario.selected_cash_flow.value
    scenario_claims = scenario.capital_structure.other_senior_claims
    additional_claims = (
        max(Decimal(0), scenario_claims.value - snapshot_senior_claims)
        if scenario_claims is not None
        else Decimal(0)
    )
    enterprise_value = current.enterprise_value + additional_claims
    multiple = enterprise_value / cash
    definitions = scenario.selected_cash_flow.metric_name
    price_text, base_text, downside_text, gap_text, cap_text, ev_text, flow_text, multiple_text = (
        _number(value)
        for value in (
            current.price,
            base,
            downside,
            base - current.price,
            current.market_cap,
            enterprise_value,
            cash,
            multiple,
        )
    )
    source_terms = "; ".join(
        f"{name}={value}" for name, value in sorted(sensitivities["event_source_terms"].items())
    )
    mechanism = {
        "source_terms": sensitivities["event_source_terms"],
        "cash_delta": sensitivities["cash_delta"],
        "debt_delta": sensitivities["debt_delta"],
        "share_delta": sensitivities["share_delta"],
        "finite_cash_effect_pv": sensitivities["finite_event_cash_effect_pv"],
        "effect_end": sensitivities["finite_event_effect_end"],
        "formula": "source event terms -> bounded balance deltas and finite cash-effect PV",
    }
    variant = {
        "price": price_text,
        "base": base_text,
        "downside": downside_text,
        "base_minus_price": gap_text,
        "discount_rate": sensitivities["discount_rate"],
        "terminal_growth": sensitivities["terminal_growth"],
        "cash_stress": sensitivities["downside_cash_stress"],
        "cash_interest_policy": sensitivities["cash_interest_policy"],
        "formula": "base equity / projected shares - observed price",
    }
    capital_basis = (
        "source-supported upper-bound debt assumption"
        if sensitivities.get("bounded_capital")
        else "source-reconciled current capital"
    )
    cash_basis = (
        "conservative after-interest cash proxy"
        if sensitivities["cash_interest_policy"].startswith("omitted_addback")
        else "FCFF with modeled after-tax interest addback"
    )
    market = {
        "price": price_text,
        "market_cap": cap_text,
        "enterprise_value": ev_text,
        "annual_cash_flow": flow_text,
        "cash_flow_definition": definitions,
        "capital_basis": capital_basis,
        "cash_flow_basis": cash_basis,
        "enterprise_cash_multiple": multiple_text,
        "additional_scenario_senior_claims": _number(additional_claims),
        "formula": (
            "EV = price * current shares + debt + senior claims - cash; multiple = EV / flow"
        ),
    }
    return {
        "economic_mechanism": (
            f"Derived from primary event terms ({source_terms}): modeled cash delta "
            f"{mechanism['cash_delta']} USD, debt delta {mechanism['debt_delta']} USD "
            "and share delta "
            f"{mechanism['share_delta']}; finite cash-effect PV "
            f"{mechanism['finite_cash_effect_pv']} "
            f"USD through {mechanism['effect_end']}. Completed period totals already captured in "
            "balances add no further cash or share effect; "
            "contractual payments remain conditional.",
            mechanism,
        ),
        "variant_wedge": (
            f"Modeled base value {base_text} USD/share and downside value "
            f"{downside_text} USD/share versus "
            f"observed price {price_text} USD/share give a signed base-price gap of "
            f"{gap_text} USD/share. Policy discount rate {variant['discount_rate']}, "
            f"terminal growth {variant['terminal_growth']}, cash stress {variant['cash_stress']}; "
            f"interest treatment {variant['cash_interest_policy']}. "
            "These values are model assumptions.",
            variant,
        ),
        "market_implied_assumption": (
            f"Observed price {price_text} USD/share implies equity market value "
            f"{cap_text} USD. Applying {capital_basis} yields enterprise value {ev_text} USD. "
            f"That is {multiple_text} times selected annual cash flow "
            f"{flow_text} USD ({definitions}; {cash_basis}); "
            "this is a derived price capitalization multiple, not an observed investor forecast.",
            market,
        ),
    }


def persist_event_case_evidence(
    session: Session,
    *,
    candidate: Candidate,
    security: Security,
    fundamentals: FundamentalSnapshot,
    capital: CapitalStructureSnapshot,
    contract: TargetPriceContract,
    sensitivities: dict[str, Any],
    event_evidence: list[EvidenceItem],
    as_of: datetime,
) -> str | None:
    """Append compact distinct derived claims only with a matching completed price bar."""
    bars = completed_price_bars(session, security.id, as_of=as_of, sessions=1)
    if not bars or security.market_data_as_of is None:
        return None
    bar = bars[-1]
    if (
        bar.close != security.last_price
        or aware_datetime(bar.timestamp).date() != aware_datetime(security.market_data_as_of).date()
        or aware_datetime(bar.timestamp) > aware_datetime(as_of)
    ):
        return None
    documents = sensitivities.get("event_document_ids", [])
    document = session.get(Document, UUID(documents[0])) if documents else None
    event_evidence_ids = [str(item.id) for item in event_evidence]
    if document is None or not event_evidence_ids:
        return None
    identity = _identity(candidate, security, fundamentals, capital, contract, sensitivities)
    identity["event_source_hash"] = _source_hash(event_evidence, set(event_evidence_ids))
    observation = {
        "id": str(bar.id),
        "timestamp": aware_datetime(bar.timestamp).isoformat(),
        "feed": bar.feed,
    }
    fingerprint = _hash({"inputs": identity, "price_bar": observation})
    lock_candidate(session, candidate.id)
    existing = {
        (item.provenance.get("input_fingerprint"), item.provenance.get("pillar"))
        for item in session.scalars(
            select(EvidenceItem).where(
                EvidenceItem.candidate_id == candidate.id,
                EvidenceItem.evidence_type == CASE_EVIDENCE_TYPE,
            )
        )
        if isinstance(item.provenance, dict)
        and isinstance(item.provenance.get("input_fingerprint"), str)
        and isinstance(item.provenance.get("pillar"), str)
    }
    current = capital_bridge_at_price(capital, bar.close)
    for pillar, (statement, calculation) in _claims(
        contract, sensitivities, current, capital.other_senior_claims
    ).items():
        if (fingerprint, pillar) in existing:
            continue
        session.add(
            EvidenceItem(
                candidate_id=candidate.id,
                document_id=document.id,
                role=EvidenceRole.CORE,
                evidence_type=CASE_EVIDENCE_TYPE,
                statement=statement,
                source_url=document.canonical_url,
                evidence_text=None,
                confidence=0.82,
                status="active",
                provenance={
                    "supports_case_pillars": [pillar],
                    "pillar": pillar,
                    "derivation_type": "derived_from_source_inputs_with_explicit_model_assumptions",
                    "inputs": identity,
                    "price_bar": observation,
                    "input_fingerprint": fingerprint,
                    "calculation": calculation,
                    "statement_hash": _hash(statement),
                    "event_evidence_ids": event_evidence_ids
                    if pillar == "economic_mechanism"
                    else [],
                    "source_clock": aware_datetime(document.published_at).isoformat(),
                },
            )
        )
    session.flush()
    return fingerprint


def current_event_case_claims(
    evidence: list[EvidenceItem],
    *,
    candidate: Candidate,
    security: Security,
    fundamentals: FundamentalSnapshot | None,
    capital: CapitalStructureSnapshot | None,
    current: CurrentCapitalBridge | None,
    contract: TargetPriceContract | None,
    assumptions: dict[str, Any],
) -> tuple[dict[str, str], set[str]]:
    """Use only reproduced claims for the current contract and immutable input IDs."""
    if security.market_data_as_of is None or any(
        item is None for item in (fundamentals, capital, current, contract)
    ):
        return {}, set()
    assert (
        fundamentals is not None
        and capital is not None
        and current is not None
        and contract is not None
    )
    sensitivities = assumptions.get("sensitivities", {})
    fingerprint = assumptions.get("event_case_evidence_hash")
    if (
        not isinstance(sensitivities, dict)
        or not fingerprint
        or not isinstance(sensitivities.get("event_source_terms"), dict)
        or not sensitivities["event_source_terms"]
    ):
        return {}, set()
    source_id_list = sensitivities.get("event_source_evidence_ids")
    if not isinstance(source_id_list, list) or not all(isinstance(i, str) for i in source_id_list):
        return {}, set()
    source_ids = set(source_id_list)
    active_source_ids = {
        str(item.id)
        for item in evidence
        if item.status == "active"
        and item.role == EvidenceRole.CORE
        and item.confidence >= 0.70
        and item.document_id is not None
        and isinstance(item.provenance, dict)
        and isinstance(item.provenance.get("underwriting_term"), str)
        and item.provenance["underwriting_term"] in sensitivities["event_source_terms"]
    }
    if not source_ids or not source_ids.issubset(active_source_ids):
        return {}, set()
    try:
        session = object_session(candidate)
        run = session.get(ModelRun, UUID(sensitivities["model_run_id"])) if session else None
        if (
            session is None
            or run is None
            or not period_corroboration_is_current(
                session,
                run,
                security,
                fundamentals,
                candidate=candidate,
                as_of=contract.scenario.as_of,
            )
        ):
            return {}, set()
        identity = _identity(candidate, security, fundamentals, capital, contract, sensitivities)
        identity["event_source_hash"] = _source_hash(evidence, source_ids)
        claims = _claims(contract, sensitivities, current, capital.other_senior_claims)
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return {}, set()
    selected: dict[str, str] = {}
    ids: set[str] = set()
    for item in evidence:
        proof = item.provenance
        if not isinstance(proof, dict):
            continue
        pillar = proof.get("pillar")
        if not isinstance(pillar, str) or pillar not in claims:
            continue
        statement, calculation = claims[pillar]
        if (
            item.evidence_type == CASE_EVIDENCE_TYPE
            and item.status == "active"
            and item.role == EvidenceRole.CORE
            and item.confidence >= 0.70
            and proof.get("inputs") == identity
            and proof.get("input_fingerprint") == fingerprint
            and _hash({"inputs": identity, "price_bar": proof.get("price_bar")}) == fingerprint
            and proof.get("supports_case_pillars") == [pillar]
            and item.statement == statement
            and proof.get("statement_hash") == _hash(statement)
            and proof.get("calculation") == calculation
        ):
            selected[pillar] = statement
            ids.add(str(item.id))
    return selected, ids
