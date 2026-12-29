from __future__ import annotations

import re
from hashlib import sha256
from typing import Any, cast
from uuid import UUID

import orjson
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from quant_research.clock import utc_now
from quant_research.db.models import (
    Candidate,
    CandidatePublication,
    CapitalStructureSnapshot,
    Claim,
    DetectorRun,
    Document,
    EventCluster,
    EventDocument,
    EvidenceItem,
    FeatureSnapshot,
    FundamentalSnapshot,
    MarketEvent,
    ModelRun,
    Security,
)
from quant_research.payload_hash import hash_payload
from quant_research.services.evaluation import audit_candidate_evidence

AUDIT_SCHEMA_VERSION = "candidate-publication.v1"
ACCESSION_PATTERN = re.compile(r"^\d{10}-\d{2}-\d{6}$")


def _jsonable[T](value: T) -> T:
    return cast(
        T,
        orjson.loads(orjson.dumps(value, option=orjson.OPT_SORT_KEYS, default=str)),
    )


def _hash_payload(payload: dict[str, Any]) -> str:
    return sha256(orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)).hexdigest()


def _row_payload(row: Any, *fields: str) -> dict[str, Any] | None:
    if row is None:
        return None
    return _jsonable({field: getattr(row, field) for field in fields})


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


def _sec_filing_url(cik: str, accession: str) -> str:
    compact = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{compact}/{accession}-index.html"


class AuditTrailService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def publish(
        self, candidate: Candidate, *, payload: dict[str, Any] | None = None
    ) -> CandidatePublication:
        payload = payload if payload is not None else self.build_payload(candidate)
        digest = _hash_payload(payload)
        existing = self.session.scalar(
            select(CandidatePublication).where(
                CandidatePublication.candidate_id == candidate.id,
                CandidatePublication.payload_sha256 == digest,
            )
        )
        if existing is not None:
            return existing
        version = (
            self.session.scalar(
                select(func.max(CandidatePublication.version)).where(
                    CandidatePublication.candidate_id == candidate.id
                )
            )
            or 0
        ) + 1
        publication = CandidatePublication(
            candidate_id=candidate.id,
            version=version,
            published_at=utc_now(),
            payload=payload,
            payload_sha256=digest,
            source_object_keys=sorted(
                {source["object_key"] for source in payload["sources"] if source.get("object_key")}
            ),
        )
        self.session.add(publication)
        self.session.flush()
        return publication

    def bundle(self, candidate_id: UUID, *, publication_id: UUID | None = None) -> dict[str, Any]:
        statement = select(CandidatePublication).where(
            CandidatePublication.candidate_id == candidate_id
        )
        if publication_id is not None:
            statement = statement.where(CandidatePublication.id == publication_id)
        publication = self.session.scalar(statement.order_by(CandidatePublication.version.desc()))
        if publication is None:
            raise LookupError(str(candidate_id))
        publications = list(
            self.session.scalars(
                select(CandidatePublication)
                .where(CandidatePublication.candidate_id == candidate_id)
                .order_by(CandidatePublication.version.desc())
            )
        )
        actual_hash = _hash_payload(publication.payload)
        return {
            "candidate_id": str(candidate_id),
            "publication": {
                "id": str(publication.id),
                "version": publication.version,
                "published_at": publication.published_at.isoformat(),
                "payload_sha256": publication.payload_sha256,
                "hash_verified": actual_hash == publication.payload_sha256,
                "payload": publication.payload,
            },
            "versions": [
                {
                    "id": str(item.id),
                    "version": item.version,
                    "published_at": item.published_at.isoformat(),
                    "payload_sha256": item.payload_sha256,
                }
                for item in publications
            ],
        }

    def build_payload(self, candidate: Candidate) -> dict[str, Any]:
        security = self.session.get(Security, candidate.security_id)
        if security is None:
            raise ValueError("candidate has no resolved security")
        feature = self.session.get(FeatureSnapshot, candidate.feature_snapshot_id)
        detector = (
            self.session.get(DetectorRun, candidate.detector_run_id)
            if candidate.detector_run_id
            else None
        )
        event = (
            self.session.get(MarketEvent, candidate.market_event_id)
            if candidate.market_event_id
            else None
        )
        cluster = self.session.get(EventCluster, event.event_cluster_id) if event else None
        documents = (
            [
                document
                for document_id in self.session.scalars(
                    select(EventDocument.document_id).where(
                        EventDocument.event_cluster_id == cluster.id
                    )
                )
                if (document := self.session.get(Document, document_id)) is not None
            ]
            if cluster
            else []
        )
        evidence = list(
            self.session.scalars(
                select(EvidenceItem)
                .where(EvidenceItem.candidate_id == candidate.id)
                .order_by(EvidenceItem.created_at)
            )
        )
        claims = (
            list(
                self.session.scalars(
                    select(Claim)
                    .where(Claim.market_event_id == event.id)
                    .order_by(Claim.created_at)
                )
            )
            if event
            else []
        )
        priority = dict(candidate.research_priority or {})
        priority.pop("evidence", None)

        fundamental_ids: set[UUID] = set()
        capital_ids: set[UUID] = set()
        source_ids: set[str] = set()
        source_urls: set[str] = set()
        for item in evidence:
            provenance = item.provenance or {}
            if value := _uuid(provenance.get("fundamental_snapshot_id")):
                fundamental_ids.add(value)
            if value := _uuid(provenance.get("capital_structure_snapshot_id")):
                capital_ids.add(value)
            source_ids.update(str(value) for value in provenance.get("source_document_ids", []))
            if item.source_url:
                source_urls.add(item.source_url)

        sources: list[dict[str, Any]] = [
            {
                "kind": "captured_document",
                "title": document.title,
                "url": document.canonical_url,
                "published_at": document.published_at,
                "retrieved_at": document.retrieved_at,
                "content_sha256": document.sha256,
                "object_key": document.object_key,
            }
            for document in documents
        ]
        for source_id in sorted(source_ids):
            if source_id.startswith("companyfacts_sha256:"):
                digest = source_id.removeprefix("companyfacts_sha256:")
                sources.append(
                    {
                        "kind": "sec_companyfacts_capture",
                        "title": f"SEC Companyfacts for {security.ticker}",
                        "url": (
                            f"https://data.sec.gov/api/xbrl/companyfacts/"
                            f"CIK{security.cik.zfill(10)}.json"
                            if security.cik
                            else None
                        ),
                        "content_sha256": digest,
                        "object_key": (
                            f"sec_companyfacts/{digest[:2]}/{digest}-{security.cik}"
                            if security.cik
                            else None
                        ),
                    }
                )
            elif security.cik and ACCESSION_PATTERN.fullmatch(source_id):
                sources.append(
                    {
                        "kind": "sec_filing_index",
                        "title": f"SEC filing {source_id}",
                        "url": _sec_filing_url(security.cik, source_id),
                        "accession": source_id,
                        "object_key": None,
                    }
                )
        known_urls = {str(source["url"]) for source in sources if source.get("url") is not None}
        sources.extend(
            {
                "kind": "source_record",
                "title": url,
                "url": url,
                "object_key": None,
            }
            for url in sorted(source_urls - known_urls)
        )

        document_ids = {str(document.id) for document in documents}
        model_runs = (
            list(
                self.session.scalars(
                    select(ModelRun)
                    .where(ModelRun.request_payload["document_id"].as_string().in_(document_ids))
                    .order_by(ModelRun.created_at)
                )
            )
            if document_ids
            else []
        )
        return _jsonable(
            {
                "schema_version": AUDIT_SCHEMA_VERSION,
                "candidate": {
                    "id": candidate.id,
                    "ticker": security.ticker,
                    "company_name": security.name,
                    "status": candidate.status,
                    "as_of": candidate.as_of,
                    "detector_type": candidate.detector_type,
                    "detector_status": candidate.detector_status,
                    "origin_type": candidate.origin_type,
                    "score": {
                        "gross": candidate.gross_score,
                        "penalty": candidate.penalty_score,
                        "final": candidate.final_score,
                        "components": candidate.score_components,
                    },
                    "conclusion": priority,
                    "prices": {
                        "pre_event": candidate.pre_event_price,
                        "post_event": candidate.post_event_price,
                        "current_review": candidate.current_review_price,
                        "market_data_as_of": security.market_data_as_of,
                    },
                    "missing_evidence": candidate.missing_evidence,
                },
                "feature_snapshot": _row_payload(
                    feature,
                    "id",
                    "as_of",
                    "features",
                    "source_timestamps",
                    "calculation_version",
                ),
                "detector_run": _row_payload(
                    detector,
                    "id",
                    "detector_type",
                    "detector_version",
                    "as_of",
                    "universe_as_of",
                    "input_manifest",
                    "maturity_status",
                ),
                "evidence": [
                    _row_payload(
                        item,
                        "id",
                        "role",
                        "evidence_type",
                        "statement",
                        "source_url",
                        "evidence_text",
                        "confidence",
                        "provenance",
                    )
                    for item in evidence
                ],
                "claims": [
                    _row_payload(
                        item,
                        "id",
                        "kind",
                        "actor",
                        "action",
                        "metric",
                        "value",
                        "unit",
                        "evidence_start",
                        "evidence_end",
                        "evidence_text",
                        "confidence",
                    )
                    for item in claims
                ],
                "fundamental_snapshots": [
                    _row_payload(
                        fundamental_snapshot,
                        "id",
                        "as_of",
                        "period_end",
                        "fiscal_period",
                        "metrics",
                        "source_document_ids",
                        "calculation_version",
                    )
                    for snapshot_id in sorted(fundamental_ids, key=str)
                    if (fundamental_snapshot := self.session.get(FundamentalSnapshot, snapshot_id))
                    is not None
                ],
                "capital_structure_snapshots": [
                    _row_payload(
                        capital_snapshot,
                        "id",
                        "as_of",
                        "price",
                        "current_shares",
                        "market_cap",
                        "cash",
                        "debt",
                        "other_senior_claims",
                        "enterprise_value",
                        "source_document_ids",
                        "calculation_version",
                    )
                    for snapshot_id in sorted(capital_ids, key=str)
                    if (capital_snapshot := self.session.get(CapitalStructureSnapshot, snapshot_id))
                    is not None
                ],
                "sources": sources,
                "model_runs": [
                    {
                        "id": run.id,
                        "provider": run.provider,
                        "model_name": run.model_name,
                        "prompt_version": run.prompt_version,
                        "schema_version": run.schema_version,
                        "input_hash": run.input_hash,
                        "request_manifest": run.request_payload,
                        "response_sha256": hash_payload(run.response_payload or {}),
                        "success": run.success,
                        "error": run.error,
                    }
                    for run in model_runs
                ],
                "automated_evaluation": audit_candidate_evidence(self.session, candidate),
            }
        )
