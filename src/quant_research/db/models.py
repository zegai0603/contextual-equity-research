from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    inspect,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from quant_research.clock import utc_now
from quant_research.db.session import Base
from quant_research.domain.enums import (
    ApprovalMode,
    CandidateStatus,
    CaseStatus,
    ClaimKind,
    DecisionType,
    DetectorMaturity,
    DetectorType,
    EventArchetype,
    EvidenceRole,
    EvidenceTier,
    OpportunityOrigin,
    SourceType,
)


def utcnow() -> datetime:
    return utc_now()


class Timestamped:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class Security(Base, Timestamped):
    __tablename__ = "securities"
    __table_args__ = (
        UniqueConstraint("ticker", "active_from", name="uq_security_ticker_active_from"),
        Index("ix_security_point_in_time", "ticker", "active_from", "active_to"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    ticker: Mapped[str] = mapped_column(String(20), index=True)
    name: Mapped[str] = mapped_column(String(255))
    cik: Mapped[str | None] = mapped_column(String(10), index=True)
    exchange: Mapped[str] = mapped_column(String(32))
    sector: Mapped[str | None] = mapped_column(String(128))
    security_type: Mapped[str] = mapped_column(String(32), default="common_stock")
    adr_ratio: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    adr_ratio_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    adr_ratio_source: Mapped[str | None] = mapped_column(String(128))
    active_from: Mapped[date] = mapped_column(Date)
    active_to: Mapped[date | None] = mapped_column(Date)
    market_cap: Mapped[Decimal | None] = mapped_column(Numeric(24, 2))
    market_cap_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    market_cap_source: Mapped[str | None] = mapped_column(String(128))
    avg_daily_dollar_volume: Mapped[Decimal | None] = mapped_column(Numeric(24, 2))
    liquidity_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    liquidity_feed: Mapped[str | None] = mapped_column(String(32))
    liquidity_observation_count: Mapped[int | None] = mapped_column(Integer)
    eligibility_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    eligibility_price_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    market_data_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SecurityEligibilitySnapshot(Base, Timestamped):
    """Append-only eligibility inputs captured for point-in-time universe selection."""

    __tablename__ = "security_eligibility_snapshots"
    __table_args__ = (
        Index(
            "ix_security_eligibility_snapshot_cutoff",
            "security_id",
            "captured_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    security_id: Mapped[UUID] = mapped_column(ForeignKey("securities.id"), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    exchange: Mapped[str] = mapped_column(String(32))
    sector: Mapped[str | None] = mapped_column(String(128))
    security_type: Mapped[str] = mapped_column(String(32))
    adr_ratio: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    adr_ratio_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    adr_ratio_source: Mapped[str | None] = mapped_column(String(128))
    market_cap: Mapped[Decimal | None] = mapped_column(Numeric(24, 2))
    market_cap_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    market_cap_source: Mapped[str | None] = mapped_column(String(128))
    avg_daily_dollar_volume: Mapped[Decimal | None] = mapped_column(Numeric(24, 2))
    liquidity_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    liquidity_feed: Mapped[str | None] = mapped_column(String(32))
    liquidity_observation_count: Mapped[int | None] = mapped_column(Integer)
    eligibility_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    eligibility_price_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Source(Base, Timestamped):
    __tablename__ = "sources"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    source_type: Mapped[SourceType] = mapped_column(Enum(SourceType))
    evidence_tier: Mapped[EvidenceTier] = mapped_column(Enum(EvidenceTier))
    entitlement: Mapped[str] = mapped_column(String(64), default="public")
    retrieval_policy: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    permitted_retention: Mapped[str] = mapped_column(
        String(128), default="metadata_and_source_copy"
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class Document(Base, Timestamped):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "provider_id",
            "normalized_text_sha256",
            name="uq_document_source_provider_text",
        ),
        UniqueConstraint("sha256", "normalized_text_sha256", name="uq_document_sha256_text"),
        Index("ix_document_published", "published_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("sources.id"))
    provider_id: Mapped[str] = mapped_column(String(255))
    canonical_url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(String(128))
    object_key: Mapped[str] = mapped_column(Text)
    normalized_text: Mapped[str] = mapped_column(Text)
    normalized_text_sha256: Mapped[str] = mapped_column(
        String(64),
        default=lambda context: sha256(
            context.get_current_parameters()["normalized_text"].encode()
        ).hexdigest(),
    )
    sha256: Mapped[str] = mapped_column(String(64))
    simhash: Mapped[int] = mapped_column(BigInteger)
    market_session: Mapped[str] = mapped_column(String(32))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    provider_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    source: Mapped[Source] = relationship()


class ModelRun(Base, Timestamped):
    __tablename__ = "model_runs"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    provider: Mapped[str] = mapped_column(String(64))
    model_name: Mapped[str] = mapped_column(String(128))
    prompt_version: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[str] = mapped_column(String(64))
    input_hash: Mapped[str] = mapped_column(String(64))
    request_payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    response_payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    latency_ms: Mapped[int] = mapped_column(Integer)
    success: Mapped[bool] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(Text)


class EventCluster(Base, Timestamped):
    __tablename__ = "event_clusters"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    canonical_document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"))
    cluster_key: Mapped[str] = mapped_column(String(128), unique=True)
    headline: Mapped[str] = mapped_column(Text)
    corroboration_count: Mapped[int] = mapped_column(Integer, default=1)
    contradiction_status: Mapped[str] = mapped_column(String(32), default="none")


class EventDocument(Base, Timestamped):
    __tablename__ = "event_documents"
    __table_args__ = (UniqueConstraint("event_cluster_id", "document_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    event_cluster_id: Mapped[UUID] = mapped_column(ForeignKey("event_clusters.id"))
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"))
    is_syndicated_copy: Mapped[bool] = mapped_column(Boolean, default=False)


class MarketEvent(Base, Timestamped):
    __tablename__ = "market_events"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    event_cluster_id: Mapped[UUID] = mapped_column(ForeignKey("event_clusters.id"))
    security_id: Mapped[UUID] = mapped_column(ForeignKey("securities.id"))
    archetype: Mapped[EventArchetype] = mapped_column(Enum(EventArchetype), index=True)
    subtype: Mapped[str] = mapped_column(String(128))
    headline: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    entity_confidence: Mapped[float] = mapped_column(Float)
    financial_drivers: Mapped[list[str]] = mapped_column(JSON, default=list)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    model_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("model_runs.id"))

    security: Mapped[Security] = relationship()


class Claim(Base, Timestamped):
    __tablename__ = "claims"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    market_event_id: Mapped[UUID] = mapped_column(ForeignKey("market_events.id"))
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id"))
    actor: Mapped[str] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(Text)
    kind: Mapped[ClaimKind] = mapped_column(Enum(ClaimKind))
    metric: Mapped[str | None] = mapped_column(String(128))
    value: Mapped[Decimal | None] = mapped_column(Numeric(30, 8))
    prior_value: Mapped[Decimal | None] = mapped_column(Numeric(30, 8))
    unit: Mapped[str | None] = mapped_column(String(64))
    period: Mapped[str | None] = mapped_column(String(64))
    conditions: Mapped[str | None] = mapped_column(Text)
    evidence_start: Mapped[int] = mapped_column(Integer)
    evidence_end: Mapped[int] = mapped_column(Integer)
    evidence_text: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    novelty: Mapped[str] = mapped_column(String(32), default="new")


class FeatureSnapshot(Base, Timestamped):
    __tablename__ = "feature_snapshots"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    market_event_id: Mapped[UUID | None] = mapped_column(ForeignKey("market_events.id"))
    detector_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("detector_runs.id"))
    security_id: Mapped[UUID | None] = mapped_column(ForeignKey("securities.id"))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    features: Mapped[dict[str, Any]] = mapped_column(JSON)
    source_timestamps: Mapped[dict[str, Any]] = mapped_column(JSON)
    calculation_version: Mapped[str] = mapped_column(String(64))


class DetectorRun(Base, Timestamped):
    __tablename__ = "detector_runs"
    __table_args__ = (Index("ix_detector_run_type_as_of", "detector_type", "as_of"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    detector_type: Mapped[DetectorType] = mapped_column(Enum(DetectorType))
    detector_version: Mapped[str] = mapped_column(String(64))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    universe_as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    input_manifest: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(32), default="completed")
    maturity_status: Mapped[DetectorMaturity] = mapped_column(
        Enum(DetectorMaturity), default=DetectorMaturity.EXPERIMENTAL
    )
    evaluation_metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class DetectorEvaluation(Base, Timestamped):
    __tablename__ = "detector_evaluations"
    __table_args__ = (Index("ix_detector_evaluation_type_as_of", "detector_type", "as_of"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    detector_type: Mapped[DetectorType] = mapped_column(Enum(DetectorType))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    labeled_cases: Mapped[int] = mapped_column(Integer)
    labeled_documents: Mapped[int] = mapped_column(Integer)
    entity_mapping_precision: Mapped[float] = mapped_column(Float)
    event_numeric_precision: Mapped[float] = mapped_column(Float)
    evidence_span_accuracy: Mapped[float] = mapped_column(Float)
    arithmetic_fixture_reproduction: Mapped[float] = mapped_column(Float)
    top_five_human_validation_precision: Mapped[float] = mapped_column(Float)
    maturity_status: Mapped[DetectorMaturity] = mapped_column(Enum(DetectorMaturity))
    methodology_version: Mapped[str] = mapped_column(String(64))


class Candidate(Base, Timestamped):
    __tablename__ = "candidates"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    market_event_id: Mapped[UUID | None] = mapped_column(ForeignKey("market_events.id"))
    security_id: Mapped[UUID | None] = mapped_column(ForeignKey("securities.id"), index=True)
    detector_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("detector_runs.id"))
    detector_type: Mapped[DetectorType | None] = mapped_column(Enum(DetectorType), index=True)
    origin_type: Mapped[OpportunityOrigin] = mapped_column(
        Enum(OpportunityOrigin), default=OpportunityOrigin.MARKET_EVENT
    )
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    feature_snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("feature_snapshots.id"))
    status: Mapped[CandidateStatus] = mapped_column(
        Enum(CandidateStatus), default=CandidateStatus.SCORED, index=True
    )
    gross_score: Mapped[float] = mapped_column(Float)
    penalty_score: Mapped[float] = mapped_column(Float)
    final_score: Mapped[float] = mapped_column(Float, index=True)
    bucket: Mapped[str] = mapped_column(String(64))
    urgent: Mapped[bool] = mapped_column(Boolean, default=False)
    detector_status: Mapped[str] = mapped_column(String(32), default="experimental")
    score_components: Mapped[dict[str, float]] = mapped_column(JSON)
    hard_gate_failures: Mapped[list[str]] = mapped_column(JSON, default=list)
    why_surfaced: Mapped[str] = mapped_column(Text)
    first_rejection: Mapped[str] = mapped_column(Text)
    missing_evidence: Mapped[list[str]] = mapped_column(JSON, default=list)
    research_priority: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    pre_event_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    post_event_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    current_review_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    market_event: Mapped[MarketEvent | None] = relationship()


class CandidateStatusTransition(Base, Timestamped):
    """Append-only evidence for an application-driven candidate status change."""

    __tablename__ = "candidate_status_transitions"
    __table_args__ = (
        UniqueConstraint("transition_key", name="uq_candidate_status_transition_key"),
        CheckConstraint(
            "previous_status <> new_status",
            name="ck_candidate_status_transition_changes_status",
        ),
        CheckConstraint(
            "new_status <> 'expired' OR expiry_cutoff IS NOT NULL",
            name="ck_candidate_status_transition_expiry_cutoff",
        ),
        Index("ix_candidate_status_transition_candidate", "candidate_id", "effective_at"),
        Index("ix_candidate_status_transition_batch", "batch_id"),
        Index("ix_candidate_status_transition_workflow_run", "workflow_run_id"),
        Index("ix_candidate_status_transition_predecessor", "predecessor_transition_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("candidates.id"))
    previous_status: Mapped[CandidateStatus] = mapped_column(
        Enum(
            CandidateStatus,
            native_enum=False,
            length=32,
            name="candidate_transition_previous_status",
            create_constraint=True,
            values_callable=lambda enum: [member.value for member in enum],
        )
    )
    new_status: Mapped[CandidateStatus] = mapped_column(
        Enum(
            CandidateStatus,
            native_enum=False,
            length=32,
            name="candidate_transition_new_status",
            create_constraint=True,
            values_callable=lambda enum: [member.value for member in enum],
        )
    )
    reason: Mapped[str] = mapped_column(String(128))
    actor: Mapped[str] = mapped_column(String(128))
    workflow_name: Mapped[str] = mapped_column(String(128))
    workflow_run_id: Mapped[str | None] = mapped_column(String(255))
    batch_id: Mapped[str] = mapped_column(String(64))
    predecessor_transition_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("candidate_status_transitions.id")
    )
    transition_key: Mapped[str] = mapped_column(String(64))
    expiry_cutoff: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CandidatePublication(Base, Timestamped):
    """Immutable evidence packet captured when a candidate enters the review queue."""

    __tablename__ = "candidate_publications"
    __table_args__ = (
        UniqueConstraint("candidate_id", "payload_sha256", name="uq_candidate_publication_payload"),
        Index("ix_candidate_publication_candidate_version", "candidate_id", "version"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("candidates.id"))
    version: Mapped[int] = mapped_column(Integer)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    payload_sha256: Mapped[str] = mapped_column(String(64))
    source_object_keys: Mapped[list[str]] = mapped_column(JSON, default=list)


class FundamentalSnapshot(Base, Timestamped):
    __tablename__ = "fundamental_snapshots"
    __table_args__ = (
        UniqueConstraint("security_id", "as_of", "fiscal_period", name="uq_fundamental_snapshot"),
        Index("ix_fundamental_security_as_of", "security_id", "as_of"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    security_id: Mapped[UUID] = mapped_column(ForeignKey("securities.id"))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[date | None] = mapped_column(Date)
    fiscal_period: Mapped[str] = mapped_column(String(32))
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON)
    source_document_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    calculation_version: Mapped[str] = mapped_column(String(64))


class FilingCoverageObservation(Base, Timestamped):
    """Fresh acquisition of an unchanged immutable issuer filing inventory."""

    __tablename__ = "filing_coverage_observations"
    __table_args__ = (
        UniqueConstraint("fundamental_snapshot_id", "as_of", name="uq_filing_coverage_observation"),
        Index("ix_filing_coverage_fundamental_as_of", "fundamental_snapshot_id", "as_of"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    security_id: Mapped[UUID] = mapped_column(ForeignKey("securities.id"))
    fundamental_snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("fundamental_snapshots.id"))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    proof: Mapped[dict[str, Any]] = mapped_column(JSON)


class CapitalStructureSnapshot(Base, Timestamped):
    __tablename__ = "capital_structure_snapshots"
    __table_args__ = (Index("ix_capital_structure_security_as_of", "security_id", "as_of"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    security_id: Mapped[UUID] = mapped_column(ForeignKey("securities.id"))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    price: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    current_shares: Mapped[Decimal] = mapped_column(Numeric(24, 8))
    market_cap: Mapped[Decimal] = mapped_column(Numeric(24, 2))
    cash: Mapped[Decimal] = mapped_column(Numeric(24, 2), default=0)
    debt: Mapped[Decimal] = mapped_column(Numeric(24, 2), default=0)
    other_senior_claims: Mapped[Decimal] = mapped_column(Numeric(24, 2), default=0)
    enterprise_value: Mapped[Decimal] = mapped_column(Numeric(24, 2))
    source_document_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    calculation_version: Mapped[str] = mapped_column(String(64))


class EvidenceItem(Base, Timestamped):
    __tablename__ = "evidence_items"
    __table_args__ = (Index("ix_evidence_candidate_role", "candidate_id", "role"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("candidates.id"))
    document_id: Mapped[UUID | None] = mapped_column(ForeignKey("documents.id"))
    claim_id: Mapped[UUID | None] = mapped_column(ForeignKey("claims.id"))
    role: Mapped[EvidenceRole] = mapped_column(Enum(EvidenceRole))
    evidence_type: Mapped[str] = mapped_column(String(64))
    statement: Mapped[str] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(Text)
    evidence_text: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    provenance: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(32), default="active")


class ValuationRun(Base, Timestamped):
    __tablename__ = "valuation_runs"
    __table_args__ = (Index("ix_valuation_candidate_as_of", "candidate_id", "as_of"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("candidates.id"))
    method: Mapped[str] = mapped_column(String(64))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    inputs: Mapped[dict[str, Any]] = mapped_column(JSON)
    outputs: Mapped[dict[str, Any]] = mapped_column(JSON)
    sensitivities: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    calculation_version: Mapped[str] = mapped_column(String(64))
    valid: Mapped[bool] = mapped_column(Boolean, default=True)


class ResearchSnapshot(Base, Timestamped):
    __tablename__ = "research_snapshots"
    __table_args__ = (
        UniqueConstraint("candidate_id", "version", name="uq_research_snapshot_version"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("candidates.id"))
    version: Mapped[int] = mapped_column(Integer)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valuation_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("valuation_runs.id"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    evidence_hash: Mapped[str] = mapped_column(String(64))
    readiness_failures: Mapped[list[str]] = mapped_column(JSON, default=list)


class PortfolioSnapshot(Base, Timestamped):
    __tablename__ = "portfolio_snapshots"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    nav: Mapped[Decimal] = mapped_column(Numeric(24, 2))
    cash: Mapped[Decimal] = mapped_column(Numeric(24, 2))
    source_hash: Mapped[str] = mapped_column(String(64), unique=True)
    source_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class PortfolioPosition(Base, Timestamped):
    __tablename__ = "portfolio_positions"
    __table_args__ = (UniqueConstraint("portfolio_snapshot_id", "security_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    portfolio_snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("portfolio_snapshots.id"))
    security_id: Mapped[UUID] = mapped_column(ForeignKey("securities.id"))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 8))
    market_value: Mapped[Decimal] = mapped_column(Numeric(24, 2))


class RiskProposal(Base, Timestamped):
    __tablename__ = "risk_proposals"
    __table_args__ = (Index("ix_risk_candidate_as_of", "candidate_id", "as_of"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("candidates.id"))
    research_snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("research_snapshots.id"))
    portfolio_snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("portfolio_snapshots.id"))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    proposed_max_notional: Mapped[Decimal] = mapped_column(Numeric(24, 2))
    entry_ceiling: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    constraints: Mapped[dict[str, Any]] = mapped_column(JSON)
    binding_constraint: Mapped[str] = mapped_column(String(64))
    readiness_failures: Mapped[list[str]] = mapped_column(JSON, default=list)
    calculation_version: Mapped[str] = mapped_column(String(64))


class ResearchApproval(Base, Timestamped):
    __tablename__ = "research_approvals"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("candidates.id"), index=True)
    research_snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("research_snapshots.id"))
    risk_proposal_id: Mapped[UUID] = mapped_column(ForeignKey("risk_proposals.id"))
    decision: Mapped[DecisionType] = mapped_column(Enum(DecisionType))
    rationale: Mapped[str] = mapped_column(Text)
    reviewer: Mapped[str] = mapped_column(String(128))
    approval_mode: Mapped[ApprovalMode] = mapped_column(Enum(ApprovalMode))
    typed_ticker: Mapped[str] = mapped_column(String(20))
    waived_gates: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)
    input_hash: Mapped[str] = mapped_column(String(64))
    source_observation_proofs: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    defer_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence_trigger: Mapped[str | None] = mapped_column(Text)


class ApprovedTradeIntentRecord(Base, Timestamped):
    __tablename__ = "approved_trade_intents"
    __table_args__ = (
        CheckConstraint("executable = false", name="ck_approved_intent_never_executable"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    approval_id: Mapped[UUID] = mapped_column(ForeignKey("research_approvals.id"), unique=True)
    security_id: Mapped[UUID] = mapped_column(ForeignKey("securities.id"))
    side: Mapped[str] = mapped_column(String(8), default="buy")
    maximum_notional: Mapped[Decimal] = mapped_column(Numeric(24, 2))
    entry_ceiling: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    price_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    risk_constraints: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), default="approved")
    executable: Mapped[bool] = mapped_column(Boolean, default=False)


class TradeIntentInvalidation(Base, Timestamped):
    __tablename__ = "trade_intent_invalidations"
    __table_args__ = (
        UniqueConstraint(
            "trade_intent_id", "reason", "observed_hash", name="uq_trade_intent_invalidation"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    trade_intent_id: Mapped[UUID] = mapped_column(ForeignKey("approved_trade_intents.id"))
    reason: Mapped[str] = mapped_column(String(64))
    observed_hash: Mapped[str] = mapped_column(String(64))
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class PaperEntryQueuePublication(Base, Timestamped):
    """Append-only, hash-sealed snapshot of one paper-entry ordering decision."""

    __tablename__ = "paper_entry_queue_publications"
    __table_args__ = (Index("ix_paper_entry_queue_generated", "generated_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    strategy_version: Mapped[str] = mapped_column(String(64))
    priority_mode: Mapped[str] = mapped_column(String(32))
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    payload_sha256: Mapped[str] = mapped_column(String(64), unique=True)


class PaperExecutionControlEvent(Base, Timestamped):
    __tablename__ = "paper_execution_control_events"
    __table_args__ = (
        CheckConstraint("action in ('enable', 'disable')", name="ck_paper_control_action"),
        Index("ix_paper_control_created", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    action: Mapped[str] = mapped_column(String(8))
    reason: Mapped[str] = mapped_column(Text)
    reviewer: Mapped[str] = mapped_column(String(128))
    confirmation_hash: Mapped[str] = mapped_column(String(64))


class PaperPathKillEvent(Base, Timestamped):
    """A tripped paper-profit kill rule; new autonomous entries on the path stay blocked."""

    __tablename__ = "paper_path_kill_events"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    path: Mapped[str] = mapped_column(String(64), unique=True)
    reason: Mapped[str] = mapped_column(String(64))
    tripped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON)


class EarningsCalendarSnapshot(Base, Timestamped):
    """One capture of the provider's earnings calendar.

    ``next_report_dates`` maps each normalized ticker to its earliest report date in the
    window an entry block can still need when the capture is read.
    """

    __tablename__ = "earnings_calendar_snapshots"
    __table_args__ = (Index("ix_earnings_calendar_created", "created_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    provider_row_count: Mapped[int] = mapped_column(Integer)
    next_report_dates: Mapped[dict[str, str]] = mapped_column(JSON)


class StrategyPosition(Base, Timestamped):
    """One signal of a rule-based strategy layer and, unless skipped, its paper position.

    ``sector_ticker`` is the position's benchmark.
    """

    __tablename__ = "strategy_positions"
    __table_args__ = (Index("ix_strategy_position_status", "status"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    layer: Mapped[str] = mapped_column(String(32))
    ticker: Mapped[str] = mapped_column(String(16))
    sector_ticker: Mapped[str] = mapped_column(String(16))
    accession: Mapped[str] = mapped_column(String(32), unique=True)
    status: Mapped[str] = mapped_column(String(16))
    signal_date: Mapped[date] = mapped_column(Date)
    entry_date: Mapped[date] = mapped_column(Date)
    exit_date: Mapped[date | None] = mapped_column(Date)
    exit_reason: Mapped[str | None] = mapped_column(String(32))
    weight: Mapped[float] = mapped_column(Float)
    net_return: Mapped[float | None] = mapped_column(Float)
    benchmark_return: Mapped[float | None] = mapped_column(Float)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class AccountEquitySession(Base, Timestamped):
    """One paper account's equity at a session's close, or so far today on the latest row.

    ``account`` is ``research`` (the pipeline's account) or ``strategy`` (the mix account, which
    holds the overlay's fund and the drift layer's positions; sessions from before it was funded
    keep the old strategy account's equity).
    Cash is recorded only on the newest row, from the account read that captured it.
    """

    __tablename__ = "account_equity_sessions"
    __table_args__ = (UniqueConstraint("account", "session", name="uq_account_equity_session"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account: Mapped[str] = mapped_column(String(16))
    session: Mapped[date] = mapped_column(Date)
    equity: Mapped[Decimal] = mapped_column(Numeric(24, 2))
    cash: Mapped[Decimal | None] = mapped_column(Numeric(24, 2))
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AccountActivity(Base, Timestamped):
    """One fill or dividend on a paper account, as the broker's activity list gave it.

    A row never changes, so a capture stores only the ones it has not seen. ``amount`` is the
    dollars it moved: shares times price for a fill, the net payment for a dividend, which has
    no shares. ``benchmark_price`` is SPY at the fill's minute, for the console's "same dollars
    in SPY"; null on a dividend, and on a fill until a capture has priced it.
    """

    __tablename__ = "account_activities"
    __table_args__ = (UniqueConstraint("account", "activity_id", name="uq_account_activity"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account: Mapped[str] = mapped_column(String(16))
    activity_id: Mapped[str] = mapped_column(String(96))
    symbol: Mapped[str] = mapped_column(String(16))
    # buy, sell or dividend.
    kind: Mapped[str] = mapped_column(String(8))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 9))
    amount: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    benchmark_price: Mapped[Decimal | None] = mapped_column(Numeric(24, 6))


class PaperExecutionChallenge(Base, Timestamped):
    """Read-only history of the removed manual preview flow.

    No code writes these rows any more. The table stays because ``paper_executions.challenge_id``
    references it and fill reconciliation reads the baseline of legacy manual entries from it.
    """

    __tablename__ = "paper_execution_challenges"
    __table_args__ = (
        Index("ix_paper_challenge_intent_created", "trade_intent_id", "created_at"),
        CheckConstraint("quantity > 0", name="ck_paper_challenge_positive_quantity"),
        CheckConstraint("limit_price > 0", name="ck_paper_challenge_positive_limit"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    trade_intent_id: Mapped[UUID] = mapped_column(ForeignKey("approved_trade_intents.id"))
    portfolio_snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("portfolio_snapshots.id"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    terms_hash: Mapped[str] = mapped_column(String(64))
    reviewer: Mapped[str] = mapped_column(String(128))
    ticker: Mapped[str] = mapped_column(String(20))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 8))
    limit_price: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    observed_price: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    quote_as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    preflight: Mapped[dict[str, Any]] = mapped_column(JSON)


class PaperExecutionChallengeUse(Base, Timestamped):
    """Read-only history of the removed manual transmit flow; kept with its challenge table."""

    __tablename__ = "paper_execution_challenge_uses"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    challenge_id: Mapped[UUID] = mapped_column(
        ForeignKey("paper_execution_challenges.id"), unique=True
    )
    reviewer: Mapped[str] = mapped_column(String(128))
    confirmation_hash: Mapped[str] = mapped_column(String(64))


class PaperExecutionRecord(Base, Timestamped):
    __tablename__ = "paper_executions"
    __table_args__ = (
        CheckConstraint("environment = 'paper'", name="ck_paper_execution_environment"),
        CheckConstraint("side in ('buy', 'sell')", name="ck_paper_execution_side"),
        CheckConstraint(
            "submission_mode in ('manual', 'autonomous_policy')",
            name="ck_paper_execution_submission_mode",
        ),
        CheckConstraint("quantity > 0", name="ck_paper_execution_positive_quantity"),
        CheckConstraint("filled_quantity >= 0", name="ck_paper_execution_nonnegative_fill"),
        CheckConstraint(
            "filled_quantity <= quantity", name="ck_paper_execution_fill_within_quantity"
        ),
        CheckConstraint("limit_price > 0", name="ck_paper_execution_positive_limit"),
        CheckConstraint("worst_case_notional > 0", name="ck_paper_execution_positive_notional"),
        Index("ix_paper_execution_status_reconciled", "status", "last_reconciled_at"),
        UniqueConstraint(
            "trade_intent_id",
            "side",
            "attempt_number",
            name="uq_paper_execution_intent_side_attempt",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    trade_intent_id: Mapped[UUID] = mapped_column(ForeignKey("approved_trade_intents.id"))
    challenge_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("paper_execution_challenges.id"), unique=True
    )
    client_order_id: Mapped[str] = mapped_column(String(48), unique=True)
    broker_order_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    environment: Mapped[str] = mapped_column(String(8), default="paper")
    symbol: Mapped[str] = mapped_column(String(20))
    side: Mapped[str] = mapped_column(String(8), default="buy")
    submission_mode: Mapped[str] = mapped_column(String(32), default="manual")
    policy_reason: Mapped[str | None] = mapped_column(String(64))
    attempt_number: Mapped[int] = mapped_column(Integer, default=1)
    baseline_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 8), default=Decimal("0"))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 8))
    limit_price: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    worst_case_notional: Mapped[Decimal] = mapped_column(Numeric(24, 2))
    filled_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 8), default=Decimal("0"))
    filled_avg_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    request_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="submission_pending")
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_broker_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reconciliation_error: Mapped[str | None] = mapped_column(Text)


class PaperExecutionEvent(Base, Timestamped):
    __tablename__ = "paper_execution_events"
    __table_args__ = (
        UniqueConstraint("execution_id", "event_hash", name="uq_paper_execution_event_hash"),
        Index("ix_paper_execution_event_time", "execution_id", "event_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    execution_id: Mapped[UUID] = mapped_column(ForeignKey("paper_executions.id"))
    event_hash: Mapped[str] = mapped_column(String(64))
    event_type: Mapped[str] = mapped_column(String(32))
    broker_status: Mapped[str | None] = mapped_column(String(32))
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)


class ResearchCase(Base, Timestamped):
    __tablename__ = "research_cases"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("candidates.id"), unique=True)
    status: Mapped[CaseStatus] = mapped_column(Enum(CaseStatus), default=CaseStatus.UNTESTED)
    variant_wedge: Mapped[str] = mapped_column(Text)
    facts: Mapped[list[str]] = mapped_column(JSON, default=list)
    inferences: Mapped[list[str]] = mapped_column(JSON, default=list)
    thesis_pillars: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    valuation_tasks: Mapped[list[str]] = mapped_column(JSON, default=list)
    evidence_gaps: Mapped[list[str]] = mapped_column(JSON, default=list)
    thresholds: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    catalysts: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    downside_checklist: Mapped[list[str]] = mapped_column(JSON, default=list)
    red_team_questions: Mapped[list[str]] = mapped_column(JSON, default=list)


class ResearchCaseRevision(Base, Timestamped):
    __tablename__ = "research_case_revisions"
    __table_args__ = (
        UniqueConstraint("research_case_id", "version", name="uq_research_case_revision"),
        Index("ix_research_case_revision_case_version", "research_case_id", "version"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    research_case_id: Mapped[UUID] = mapped_column(ForeignKey("research_cases.id"))
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[CaseStatus] = mapped_column(Enum(CaseStatus))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    reviewer: Mapped[str] = mapped_column(String(128), default="owner")


class Decision(Base, Timestamped):
    __tablename__ = "decisions"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("candidates.id"), index=True)
    decision: Mapped[DecisionType] = mapped_column(Enum(DecisionType))
    rationale: Mapped[str] = mapped_column(Text)
    reviewer: Mapped[str] = mapped_column(String(128))
    model_version: Mapped[str] = mapped_column(String(64))
    defer_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence_trigger: Mapped[str | None] = mapped_column(Text)


class ImmutableRecordError(RuntimeError):
    pass


@event.listens_for(PaperExecutionRecord, "before_update")
def _paper_first_fill_is_immutable(_: object, __: object, target: PaperExecutionRecord) -> None:
    history = inspect(target).attrs.first_filled_at.history
    if history.deleted and history.deleted[0] is not None and history.has_changes():
        raise ImmutableRecordError("paper execution first_filled_at is immutable")


@event.listens_for(Decision, "before_update")
@event.listens_for(Decision, "before_delete")
def _decision_is_immutable(*_: object) -> None:
    raise ImmutableRecordError("decisions are append-only and cannot be updated or deleted")


@event.listens_for(CandidateStatusTransition, "before_update")
@event.listens_for(CandidateStatusTransition, "before_delete")
def _candidate_status_transition_is_immutable(*_: object) -> None:
    raise ImmutableRecordError(
        "candidate status transitions are append-only and cannot be updated or deleted"
    )


for _immutable_model in (
    CandidatePublication,
    FundamentalSnapshot,
    FilingCoverageObservation,
    CapitalStructureSnapshot,
    EvidenceItem,
    ValuationRun,
    ResearchSnapshot,
    PortfolioSnapshot,
    PortfolioPosition,
    RiskProposal,
    ResearchApproval,
    ApprovedTradeIntentRecord,
    TradeIntentInvalidation,
    PaperEntryQueuePublication,
    PaperExecutionControlEvent,
    PaperPathKillEvent,
    PaperExecutionChallenge,
    PaperExecutionChallengeUse,
    PaperExecutionEvent,
    DetectorEvaluation,
    ResearchCaseRevision,
    SecurityEligibilitySnapshot,
):
    event.listen(_immutable_model, "before_update", _decision_is_immutable)
    event.listen(_immutable_model, "before_delete", _decision_is_immutable)


class DeadLetter(Base, Timestamped):
    __tablename__ = "dead_letters"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    job_name: Mapped[str] = mapped_column(String(128), index=True)
    source_id: Mapped[UUID | None] = mapped_column(ForeignKey("sources.id"))
    external_id: Mapped[str | None] = mapped_column(String(255))
    exception_type: Mapped[str] = mapped_column(String(255))
    exception_message: Mapped[str] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(Integer, default=1)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkflowRun(Base, Timestamped):
    """Application-visible orchestration status, including failures before source polling."""

    __tablename__ = "workflow_runs"
    __table_args__ = (Index("ix_workflow_run_name_started", "workflow_name", "started_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    workflow_name: Mapped[str] = mapped_column(String(128), index=True)
    orchestrator_run_id: Mapped[str | None] = mapped_column(String(255), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), default="running", index=True)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error_type: Mapped[str | None] = mapped_column(String(255))
    error_message: Mapped[str | None] = mapped_column(Text)


class PriceBar(Base, Timestamped):
    __tablename__ = "price_bars"
    __table_args__ = (
        UniqueConstraint(
            "security_id", "timestamp", "feed", name="uq_price_bar_partitioned_observation"
        ),
        {"postgresql_partition_by": 'RANGE ("timestamp")'},
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    security_id: Mapped[UUID] = mapped_column(ForeignKey("securities.id"))
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    open: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    high: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    low: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    close: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    volume: Mapped[int] = mapped_column(BigInteger)
    feed: Mapped[str] = mapped_column(String(32))
    delay_seconds: Mapped[int] = mapped_column(Integer)


class SourceCursor(Base, Timestamped):
    __tablename__ = "source_cursors"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("sources.id"), unique=True)
    cursor_value: Mapped[str] = mapped_column(Text)
    last_polled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
