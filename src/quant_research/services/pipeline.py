from __future__ import annotations

from datetime import UTC, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.base import ModelProvider
from quant_research.adapters.sec import authenticated_complete_event_identity
from quant_research.db.models import (
    Candidate,
    Document,
    MarketEvent,
    ModelRun,
    Source,
)
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.domain.source_schemas import RawDocument
from quant_research.processing.normalize import normalize_document
from quant_research.services.daily_queue import DailyQueuePublisher
from quant_research.services.pipeline_documents import (
    ClaimHistory,
    DocumentEventExtractor,
    DocumentIngestor,
    ImmutableObjectStore,
    StoredDocument,
    has_current_normalization_proof,
)
from quant_research.services.pipeline_events import EventCorroborator, MarketEventWriter
from quant_research.services.pipeline_universe import SecurityUniverse


class ResearchPipeline:
    """Coordinate document ingestion into market events and daily publication."""

    def __init__(
        self,
        session: Session,
        object_store: ImmutableObjectStore,
        model_provider: ModelProvider,
    ) -> None:
        self.session = session
        self._ingestor = DocumentIngestor(session, object_store)
        self._extractor = DocumentEventExtractor(session, model_provider)
        self._universe = SecurityUniverse(session)
        self._claim_history = ClaimHistory(session)
        self._events = MarketEventWriter(session)
        self._corroborator = EventCorroborator(session)
        self._queue = DailyQueuePublisher(session)

    async def process_document(
        self,
        raw: RawDocument,
        *,
        commit: bool = True,
    ) -> MarketEvent | None:
        """Ingest and extract one document into the market event it reports or corroborates.

        Transaction ownership may be left to the caller.
        """

        document = self._ingestor.ingest(raw)
        if document is None and raw.source_name == "sec_edgar":
            identity = authenticated_complete_event_identity(
                raw.provider_id, str(raw.canonical_url), raw.published_at, raw.provider_metadata
            )
            if identity is not None:
                # Fundamentals can retain this source before the disclosure poll extracts it.
                retained = self.session.scalar(
                    select(Document)
                    .join(Source, Source.id == Document.source_id)
                    .where(
                        Source.name == "sec_edgar",
                        Source.source_type == SourceType.SEC,
                        Source.evidence_tier == EvidenceTier.PRIMARY,
                        Document.provider_id.in_(
                            {identity[1], f"{identity[1]}:complete-submission"}
                        ),
                        Document.canonical_url == str(raw.canonical_url),
                        Document.sha256 == sha256(raw.raw_bytes).hexdigest(),
                        Document.published_at == raw.published_at,
                        Document.effective_at == raw.effective_at,
                    )
                    .order_by(Document.created_at.desc())
                    .limit(1)
                )
                if (
                    retained is not None
                    and authenticated_complete_event_identity(
                        retained.provider_id,
                        retained.canonical_url,
                        retained.published_at,
                        retained.provider_metadata,
                    )
                    == identity
                    and has_current_normalization_proof(retained, retained.sha256, raw.content_type)
                    and self.session.scalar(
                        select(ModelRun.id)
                        .where(
                            ModelRun.prompt_version == "atomic-claims.v1",
                            ModelRun.success.is_(True),
                            ModelRun.request_payload["document_id"].as_string() == str(retained.id),
                        )
                        .limit(1)
                    )
                    is None
                ):
                    raw = raw.model_copy(
                        update={
                            name: value if value.tzinfo else value.replace(tzinfo=UTC)
                            for name in (
                                "published_at",
                                "first_seen_at",
                                "retrieved_at",
                                "effective_at",
                            )
                            for value in (getattr(retained, name),)
                        }
                        | {"provider_metadata": retained.provider_metadata}
                    )
                    document = StoredDocument(normalize_document(raw), retained)
        if document is None:
            self._finish(commit=commit)
            return None

        universe = self._universe.load()
        extraction = await self._extractor.extract(document, universe)
        if not extraction.event.entities:
            self._finish(commit=commit)
            return None
        entity = extraction.event.entities[0]
        effective_date = raw.effective_at.date()
        security = next(
            (
                item
                for item in universe.securities
                if item.ticker == entity.ticker
                and item.active_from <= effective_date
                and (item.active_to is None or item.active_to >= effective_date)
            ),
            None,
        )
        if security is None:
            self._finish(commit=commit)
            return None

        event = self._claim_history.annotate(
            extraction.event,
            security.id,
            raw.published_at,
        )
        extraction = extraction.__class__(
            event=event,
            model_run=extraction.model_run,
            issues=extraction.issues,
        )
        existing_event = self.session.scalar(
            select(MarketEvent)
            .where(
                MarketEvent.security_id == security.id,
                MarketEvent.archetype == event.archetype,
                MarketEvent.published_at >= raw.published_at - timedelta(days=1),
                MarketEvent.published_at <= raw.published_at + timedelta(days=1),
            )
            .order_by(MarketEvent.published_at.desc())
        )
        if existing_event is not None:
            self._corroborator.attach(
                existing_event,
                document.record,
                document.normalized.simhash,
                event,
            )
            self._finish(commit=commit)
            return existing_event

        return self._events.create(
            raw=raw,
            document=document,
            extraction=extraction,
            security=security,
            commit=commit,
        )

    def _finish(self, *, commit: bool) -> None:
        if commit:
            self.session.commit()
        else:
            self.session.flush()

    def publish_daily_queue(
        self,
        limit: int = 5,
        *,
        workflow_run_id: str | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> list[Candidate]:
        return self._queue.publish(
            limit,
            workflow_run_id=workflow_run_id,
            diagnostics=diagnostics,
        )
