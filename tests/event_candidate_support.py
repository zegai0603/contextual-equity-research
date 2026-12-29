"""Stored event-detector candidates for tests of the code that still manages them.

The event detectors were retired in cleanup wave 5; extraction still writes market events, and
an open position entered through an event candidate is still re-underwritten and monitored.
These helpers write a candidate row in the shape the retired detectors stored, on top of a
market event produced by the normal ingestion path.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.db.models import (
    Candidate,
    Document,
    EventCluster,
    EvidenceItem,
    MarketEvent,
    ModelRun,
)
from quant_research.domain.enums import (
    DetectorMaturity,
    DetectorType,
    EvidenceRole,
    OpportunityOrigin,
)
from quant_research.domain.source_schemas import (
    DetectorFinding,
    EvidenceFinding,
    ExtractedEvent,
    RawDocument,
)
from quant_research.processing.extract import DeterministicModelProvider
from quant_research.services.pipeline import ResearchPipeline
from quant_research.services.research_candidates import ResearchCandidateService
from quant_research.services.sec_event_terms import underwriting_term_evidence

EVENT_DETECTOR_VERSION = "event-detectors.v3"

_LOGIC: dict[DetectorType, tuple[str, str, tuple[str, str]]] = {
    DetectorType.EARNINGS_GUIDANCE: (
        "A guidance or earnings reset may have moved price more than normalized cash flow.",
        "The reset is structural and estimates continue falling.",
        (
            "Reported owner cash flow falls below the reset case.",
            "Management lowers the same operating driver again.",
        ),
    ),
    DetectorType.RESTRUCTURING: (
        "Cash savings may exceed restructuring cost and revenue leakage.",
        "Revenue deterioration overwhelms savings or charges become recurring.",
        (
            "Realized savings miss the disclosed timetable.",
            "Revenue loss exceeds gross run-rate savings.",
        ),
    ),
    DetectorType.CAPITAL_ALLOCATION: (
        "Capital deployment may increase per-share owner value at the current price.",
        "Repurchases or distributions impair liquidity or occur above intrinsic value.",
        (
            "Net share count does not decline after the authorization.",
            "Leverage exceeds the stated capital-allocation guardrail.",
        ),
    ),
    DetectorType.FINANCING: (
        "Refinancing may remove a zero-equity tail or reveal an over-discounted liability.",
        "Higher cash interest, dilution or covenants transfer value from common equity.",
        (
            "Interest coverage falls below the modeled downside case.",
            "The financing requires unmodeled common-equity issuance.",
        ),
    ),
    DetectorType.CORPORATE_ACTION: (
        "Transaction consideration or structural change may unlock value not in price.",
        "Approvals fail, timing extends, or tax and financing leakage erase the spread.",
        (
            "A required approval is denied or materially delayed.",
            "Break value falls below the underwritten downside.",
        ),
    ),
}

UNDERWRITING_TERMS: dict[DetectorType, tuple[str, ...]] = {
    DetectorType.EARNINGS_GUIDANCE: (
        "guidance_prior_revenue",
        "guidance_new_revenue",
        "effective_date",
        "forecast_period_end",
    ),
    DetectorType.RESTRUCTURING: (
        "annual_cash_savings",
        "cash_restructuring_charge",
        "effective_date",
        "forecast_period_end",
        "cash_charge_date",
    ),
    DetectorType.CAPITAL_ALLOCATION: ("repurchase_cash", "repurchased_shares", "effective_date"),
    DetectorType.FINANCING: (
        "new_debt_principal",
        "retired_debt_principal",
        "cash_proceeds",
        "cash_repayment",
        "financing_fees",
        "prior_annual_cash_interest",
        "new_annual_cash_interest",
        "financing_debt_terms",
        "effective_date",
    ),
    DetectorType.CORPORATE_ACTION: (
        "cash_consideration_per_share",
        "termination_fee",
        "close_date",
        "condition",
    ),
}


def underwriting_missing(detector_type: DetectorType, event: ExtractedEvent) -> tuple[str, ...]:
    """The core-evidence gaps the retired detectors recorded for absent source terms."""

    terms = event.underwriting_terms
    missing = [
        name
        for name in UNDERWRITING_TERMS[detector_type]
        if (
            not terms.conditions
            if name == "condition"
            else terms.close_date is None and terms.close_window_end is None
            if name == "close_date"
            else terms.effective_date is None and terms.repurchase_period_end is None
            if name == "effective_date" and detector_type == DetectorType.CAPITAL_ALLOCATION
            else getattr(terms, name) is None
        )
    ]
    return tuple(f"Event underwriting source term: {name}" for name in missing)


def event_finding(
    event: ExtractedEvent,
    *,
    security_id,
    event_id,
    source_url: str,
    as_of: datetime | None = None,
    research_priority_score: float = 70.0,
) -> DetectorFinding:
    detector_type = DetectorType(event.archetype.value)
    mechanism, downside, falsifiers = _LOGIC[detector_type]
    evidence = tuple(
        EvidenceFinding(
            role=EvidenceRole.CORE if index < 3 else EvidenceRole.CONFIRMATORY,
            evidence_type=claim.kind.value,
            statement=claim.action,
            source_url=source_url,
            evidence_text=claim.evidence.text,
            confidence=claim.confidence,
            provenance={
                "start": claim.evidence.start,
                "end": claim.evidence.end,
                "metric": claim.metric,
                "value": str(claim.value) if claim.value is not None else None,
                "unit": claim.unit,
            },
        )
        for index, claim in enumerate(event.claims)
    ) + underwriting_term_evidence(event, source_url)
    return DetectorFinding(
        detector_type=detector_type,
        security_id=security_id,
        as_of=as_of or datetime.now(UTC),
        origin_type=OpportunityOrigin.MARKET_EVENT,
        origin_event_id=event_id,
        variant_wedge=(
            f"The market may be miscapitalizing this {event.subtype} change relative to "
            "its common-equity cash-flow effect."
        ),
        market_implied_assumption="Requires a dated price-reaction or reverse-valuation refresh.",
        economic_mechanism=mechanism,
        preliminary_valuation={
            "event_underwriting_terms": event.underwriting_terms.model_dump(mode="json")
        },
        downside_mechanism=downside,
        falsifiers=falsifiers,
        evidence=evidence,
        missing_core_evidence=underwriting_missing(detector_type, event),
        missing_confirmatory_evidence=("Independent durability evidence",),
        maturity_status=DetectorMaturity.EXPERIMENTAL,
        research_priority_score=research_priority_score,
        calculation_version=EVENT_DETECTOR_VERSION,
    )


def stored_event_candidate(
    session: Session,
    market_event: MarketEvent,
    *,
    as_of: datetime | None = None,
    research_priority_score: float = 70.0,
) -> Candidate:
    """Write the candidate a retired event detector stored for this market event."""

    run = session.get(ModelRun, market_event.model_run_id)
    cluster = session.get(EventCluster, market_event.event_cluster_id)
    assert run is not None and cluster is not None
    document = session.get(Document, cluster.canonical_document_id)
    assert document is not None
    finding = event_finding(
        ExtractedEvent.model_validate(run.response_payload),
        security_id=market_event.security_id,
        event_id=market_event.id,
        source_url=document.canonical_url,
        as_of=as_of,
        research_priority_score=research_priority_score,
    )
    # The detectors bound every finding to the event's canonical source document, so the
    # evidence rows are written here rather than by the document-free finding recorder.
    candidate = ResearchCandidateService(session).record_finding(
        finding.model_copy(update={"evidence": ()}), commit=False
    )
    candidate.research_priority = finding.model_dump(mode="json")
    for item in finding.evidence:
        session.add(
            EvidenceItem(
                candidate_id=candidate.id,
                document_id=document.id,
                role=item.role,
                evidence_type=item.evidence_type,
                statement=item.statement,
                source_url=item.source_url,
                evidence_text=item.evidence_text,
                confidence=item.confidence,
                provenance=item.provenance,
            )
        )
    session.commit()
    session.refresh(candidate)
    return candidate


async def event_candidate(
    session: Session, store, raw: RawDocument, *, provider=None, **kwargs
) -> Candidate | None:
    """Ingest a document and store the event candidate a retired detector made from it."""

    market_event = await ResearchPipeline(
        session, store, provider or DeterministicModelProvider()
    ).process_document(raw)
    if market_event is None:
        return None
    existing = session.scalar(
        select(Candidate).where(
            Candidate.market_event_id == market_event.id,
            Candidate.detector_type == DetectorType(market_event.archetype.value),
        )
    )
    return existing or stored_event_candidate(session, market_event, **kwargs)


def reopen_retired_event_entry(patch: pytest.MonkeyPatch) -> None:
    """Reopen the retired event entry path to build an intent approved before its retirement.

    Production never prepares or approves an event candidate for a new entry. Tests of how an
    open event position stays managed (YELP's capital-allocation intent) still need such an
    intent, so this patches only the two entry guards; event underwriting stays as in production.
    """

    from quant_research.services import autonomous_research, research_decisions

    patch.setattr(autonomous_research, "EVENT_DETECTOR_TYPES", frozenset())
    patch.setattr(research_decisions, "EVENT_DETECTOR_TYPES", frozenset())
