from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from quant_research.domain.enums import (
    ApprovalMode,
    DecisionType,
    EvidenceRole,
)
from quant_research.domain.schema_base import ImmutableModel, StructuredObject

MAX_PORTFOLIO_POSITIONS = 5_000


class PortfolioPositionInput(ImmutableModel):
    ticker: str = Field(min_length=1, max_length=32)
    quantity: Decimal
    market_value: Decimal


class PortfolioSnapshotInput(ImmutableModel):
    as_of: datetime
    nav: Decimal = Field(gt=0)
    cash: Decimal = Field(ge=0)
    positions: tuple[PortfolioPositionInput, ...] = Field(
        default=(), max_length=MAX_PORTFOLIO_POSITIONS
    )
    source_metadata: dict[str, Any] = Field(default_factory=dict)


class EvidenceItemInput(ImmutableModel):
    role: EvidenceRole
    evidence_type: str
    statement: str
    source_url: str | None = None
    evidence_text: str | None = None
    confidence: float = Field(ge=0, le=1)
    provenance: dict[str, Any] = Field(default_factory=dict)
    assumptions: dict[str, Any] = Field(default_factory=dict)


class ResearchDecisionRequest(ImmutableModel):
    """An approval request; rejections and deferrals are automatic candidate transitions."""

    decision: Literal[DecisionType.APPROVE] = DecisionType.APPROVE
    rationale: str = Field(min_length=8)
    reviewer: str = "owner"
    typed_ticker: str
    waived_gates: dict[str, str] = Field(default_factory=dict)


class ApprovedTradeIntentInvalidationResponse(ImmutableModel):
    id: UUID
    reason: str
    observed_hash: str
    details: StructuredObject
    created_at: datetime


class ApprovedTradeIntentResponse(ImmutableModel):
    id: UUID
    approval_id: UUID
    candidate_id: UUID | None
    security_id: UUID
    ticker: str | None
    company_name: str | None
    side: str
    maximum_notional: Decimal
    entry_ceiling: Decimal
    expires_at: datetime
    price_timestamp: datetime
    risk_constraints: StructuredObject
    approval_mode: ApprovalMode | None
    reviewer: str | None
    rationale: str | None
    research_snapshot_id: UUID | None
    risk_proposal_id: UUID | None
    input_hash: str | None
    effective_status: Literal["approved", "expired", "invalidated"]
    created_at: datetime
    executable: Literal[False]
    invalidations: list[ApprovedTradeIntentInvalidationResponse]
