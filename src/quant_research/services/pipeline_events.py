"""Persist extracted market events and their corroborating documents.

Events are research inputs (the reverse-expectations scan and held-position source checks read
them); no candidate is created from them.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from quant_research.db.models import (
    Claim,
    Document,
    EventCluster,
    EventDocument,
    MarketEvent,
    Security,
)
from quant_research.domain.source_schemas import ExtractedClaim, ExtractedEvent, RawDocument
from quant_research.processing.deduplicate import event_cluster_key, simhash_distance
from quant_research.services.pipeline_documents import ExtractedDocument, StoredDocument
from quant_research.services.research_intents import invalidate_trade_intents


def _claim_row(market_event_id: object, document_id: object, claim: ExtractedClaim) -> Claim:
    return Claim(
        market_event_id=market_event_id,
        document_id=document_id,
        actor=claim.actor,
        action=claim.action,
        kind=claim.kind,
        metric=claim.metric,
        value=claim.value,
        prior_value=claim.prior_value,
        unit=claim.unit,
        period=claim.period,
        conditions=claim.conditions,
        evidence_start=claim.evidence.start,
        evidence_end=claim.evidence.end,
        evidence_text=claim.evidence.text,
        confidence=claim.confidence,
        novelty=claim.novelty,
    )


class MarketEventWriter:
    """Persist a new market event, its cluster and its source-linked claims."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def create(
        self,
        *,
        raw: RawDocument,
        document: StoredDocument,
        extraction: ExtractedDocument,
        security: Security,
        commit: bool = True,
    ) -> MarketEvent | None:
        event = extraction.event
        cluster = EventCluster(
            canonical_document_id=document.record.id,
            cluster_key=event_cluster_key(
                document.normalized,
                security.ticker,
                event.archetype.value,
            ),
            headline=event.headline,
        )
        self.session.add(cluster)
        self.session.flush()
        self.session.add(EventDocument(event_cluster_id=cluster.id, document_id=document.record.id))
        market_event = MarketEvent(
            event_cluster_id=cluster.id,
            security_id=security.id,
            archetype=event.archetype,
            subtype=event.subtype,
            headline=event.headline,
            summary=event.summary,
            confidence=event.confidence,
            entity_confidence=event.entities[0].confidence,
            financial_drivers=list(event.financial_drivers),
            published_at=raw.published_at,
            model_run_id=extraction.model_run.id,
        )
        self.session.add(market_event)
        self.session.flush()
        invalidate_trade_intents(
            self.session,
            security_id=security.id,
            reason="new_material_filing_or_event",
            observed_hash=document.normalized.sha256,
            details={
                "market_event_id": str(market_event.id),
                "document_id": str(document.record.id),
            },
        )
        for claim in event.claims:
            self.session.add(_claim_row(market_event.id, document.record.id, claim))
        if not commit:
            # The source orchestrator owns the wider transaction. Propagate any
            # integrity failure so it can roll back documents, derived research,
            # cursor, budget, health, and dead-letter state together.
            self.session.flush()
            return market_event
        try:
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            return None
        self.session.refresh(market_event)
        return market_event


class EventCorroborator:
    """Attach a further source to an existing market event."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def attach(
        self,
        event: MarketEvent,
        document: Document,
        current_simhash: int,
        extracted: ExtractedEvent,
    ) -> None:
        cluster = self.session.get(EventCluster, event.event_cluster_id)
        assert cluster is not None
        canonical = self.session.get(Document, cluster.canonical_document_id)
        assert canonical is not None
        syndicated = simhash_distance(canonical.simhash, current_simhash) <= 5
        self.session.add(
            EventDocument(
                event_cluster_id=cluster.id,
                document_id=document.id,
                is_syndicated_copy=syndicated,
            )
        )
        self.session.flush()
        if syndicated:
            return
        cluster.corroboration_count += 1
        prior_claims = list(
            self.session.scalars(select(Claim).where(Claim.market_event_id == event.id))
        )
        contradiction_detected = False
        for claim in extracted.claims:
            if any(
                prior.metric == claim.metric
                and prior.period == claim.period
                and prior.unit == claim.unit
                and prior.value is not None
                and claim.value is not None
                and prior.value != claim.value
                for prior in prior_claims
            ):
                cluster.contradiction_status = "critical"
                contradiction_detected = True
            self.session.add(_claim_row(event.id, document.id, claim))
        if contradiction_detected:
            invalidate_trade_intents(
                self.session,
                security_id=event.security_id,
                reason="material_evidence_contradiction",
                observed_hash=document.sha256,
                details={
                    "market_event_id": str(event.id),
                    "document_id": str(document.id),
                },
            )
