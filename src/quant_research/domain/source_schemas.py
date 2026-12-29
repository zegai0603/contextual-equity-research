from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, HttpUrl, model_validator

from quant_research.domain.enums import (
    ClaimKind,
    DetectorMaturity,
    DetectorType,
    EventArchetype,
    EvidenceRole,
    EvidenceTier,
    OpportunityOrigin,
    SourceType,
    ValidationSeverity,
)
from quant_research.domain.schema_base import ImmutableModel


class SecurityInput(ImmutableModel):
    ticker: str
    name: str
    cik: str | None = None
    exchange: str
    sector: str | None = None
    security_type: str = "common_stock"
    adr_ratio: Decimal | None = None
    adr_ratio_as_of: datetime | None = None
    adr_ratio_source: str | None = None
    active_from: date
    active_to: date | None = None
    market_cap: Decimal | None = None
    market_cap_as_of: datetime | None = None
    market_cap_source: str | None = None
    avg_daily_dollar_volume: Decimal | None = None
    liquidity_as_of: datetime | None = None
    liquidity_feed: str | None = None
    liquidity_observation_count: int | None = Field(default=None, ge=0)
    eligibility_price: Decimal | None = None
    eligibility_price_as_of: datetime | None = None
    last_price: Decimal | None = None
    market_data_as_of: datetime | None = None


class RawDocument(ImmutableModel):
    provider_id: str
    source_name: str
    source_type: SourceType
    evidence_tier: EvidenceTier
    canonical_url: HttpUrl
    title: str
    raw_bytes: bytes
    content_type: str = "text/html"
    published_at: datetime
    first_seen_at: datetime
    retrieved_at: datetime
    effective_at: datetime
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


class NormalizedDocument(ImmutableModel):
    raw: RawDocument
    text: str
    sha256: str
    simhash: int
    market_session: str
    section_offsets: dict[str, tuple[int, int]] = Field(default_factory=dict)


class EvidenceSpan(ImmutableModel):
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    text: str

    @model_validator(mode="after")
    def valid_range(self) -> EvidenceSpan:
        if self.end <= self.start:
            raise ValueError("evidence end must be after start")
        return self


class ExtractedClaim(ImmutableModel):
    actor: str
    action: str
    kind: ClaimKind
    metric: str | None = None
    value: Decimal | None = None
    prior_value: Decimal | None = None
    unit: str | None = None
    period: str | None = None
    conditions: str | None = None
    evidence: EvidenceSpan
    confidence: float = Field(ge=0, le=1)
    novelty: str = "new"


class EventUnderwritingTerm(ImmutableModel):
    """One numeric event term tied to the exact primary-source span."""

    value: Decimal
    unit: str
    evidence: EvidenceSpan
    payer: str | None = None
    recipient: str | None = None
    conditions: str | None = None


class EventUnderwritingTerms(ImmutableModel):
    """Typed optional terms used to underwrite a filing event without a reverse thesis."""

    effective_date: date | None = None
    effective_date_evidence: EvidenceSpan | None = None
    # Event cash effects are only usable for their explicitly disclosed forecast
    # window.  A date in the announcement is not a substitute for that window.
    forecast_period_end: date | None = None
    forecast_period_end_evidence: EvidenceSpan | None = None
    guidance_prior_revenue: EventUnderwritingTerm | None = None
    guidance_new_revenue: EventUnderwritingTerm | None = None
    annual_cash_savings: EventUnderwritingTerm | None = None
    cash_restructuring_charge: EventUnderwritingTerm | None = None
    cash_charge_date: date | None = None
    cash_charge_date_evidence: EvidenceSpan | None = None
    repurchase_cash: EventUnderwritingTerm | None = None
    repurchased_shares: EventUnderwritingTerm | None = None
    # A disclosed completed-period total has no single execution date. It is
    # usable only after both cash and share balances already capture the period.
    repurchase_period_end: date | None = None
    repurchase_period_end_evidence: EvidenceSpan | None = None
    repurchase_period_basis: Literal["completed_reported_period"] | None = None
    new_debt_principal: EventUnderwritingTerm | None = None
    retired_debt_principal: EventUnderwritingTerm | None = None
    cash_proceeds: EventUnderwritingTerm | None = None
    cash_repayment: EventUnderwritingTerm | None = None
    financing_fees: EventUnderwritingTerm | None = None
    prior_annual_cash_interest: EventUnderwritingTerm | None = None
    new_annual_cash_interest: EventUnderwritingTerm | None = None
    financing_debt_terms: EvidenceSpan | None = None
    cash_consideration_per_share: EventUnderwritingTerm | None = None
    termination_fee: EventUnderwritingTerm | None = None
    close_date: date | None = None
    close_date_evidence: EvidenceSpan | None = None
    close_window_end: date | None = None
    close_window_end_evidence: EvidenceSpan | None = None
    close_window_basis: str | None = None
    conditions: tuple[EvidenceSpan, ...] = ()


class ContingentAssetExtraction(ImmutableModel):
    asset_type: str
    economic_owner: str
    priority: str | None = None
    gross_value: Decimal | None = None
    unit: str | None = None
    timing: str | None = None
    conditions: tuple[str, ...] = ()
    disclosed_probability: Decimal | None = None
    disclosed_leakage_rate: Decimal | None = None
    evidence: EvidenceSpan
    confidence: float = Field(ge=0, le=1)


class EntityMatch(ImmutableModel):
    security_id: UUID | None = None
    ticker: str | None = None
    cik: str | None = None
    confidence: float = Field(ge=0, le=1)
    matched_text: str


class ExtractedEvent(ImmutableModel):
    archetype: EventArchetype
    subtype: str
    headline: str
    summary: str
    entities: tuple[EntityMatch, ...]
    claims: tuple[ExtractedClaim, ...]
    underwriting_terms: EventUnderwritingTerms = Field(default_factory=EventUnderwritingTerms)
    contingent_assets: tuple[ContingentAssetExtraction, ...] = ()
    financial_drivers: tuple[str, ...] = ()
    confidence: float = Field(ge=0, le=1)
    model_provider: str
    model_name: str
    schema_version: str


class ValidationIssue(ImmutableModel):
    severity: ValidationSeverity
    code: str
    message: str
    claim_index: int | None = None


class MarketBar(ImmutableModel):
    ticker: str
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    feed: str
    delay_seconds: int


class FeatureInput(ImmutableModel):
    event_materiality: float = Field(ge=0, le=20)
    novelty: float = Field(ge=0, le=15)
    fundamental_impact: float = Field(ge=0, le=20)
    expectations_gap: float = Field(ge=0, le=20)
    valuation_support: float = Field(ge=0, le=15)
    evidence_quality: float = Field(ge=0, le=10)
    penalties: dict[str, float] = Field(default_factory=dict)


class EvidenceFinding(ImmutableModel):
    role: EvidenceRole
    evidence_type: str
    statement: str
    source_url: str | None = None
    evidence_text: str | None = None
    confidence: float = Field(ge=0, le=1)
    provenance: dict[str, Any] = Field(default_factory=dict)


class DetectorFinding(ImmutableModel):
    detector_type: DetectorType
    security_id: UUID
    as_of: datetime
    origin_type: OpportunityOrigin
    origin_event_id: UUID | None = None
    variant_wedge: str
    market_implied_assumption: str
    economic_mechanism: str
    preliminary_valuation: dict[str, Any]
    downside_mechanism: str
    falsifiers: tuple[str | dict[str, Any], ...]
    evidence: tuple[EvidenceFinding, ...] = ()
    missing_core_evidence: tuple[str, ...] = ()
    missing_confirmatory_evidence: tuple[str, ...] = ()
    maturity_status: DetectorMaturity = DetectorMaturity.EXPERIMENTAL
    research_priority_score: float = Field(ge=0, le=100)
    calculation_version: str
