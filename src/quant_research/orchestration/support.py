from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from dagster import AssetExecutionContext
from quant_research.config import get_settings
from quant_research.db.models import Source
from quant_research.db.session import assert_database_schema_current
from quant_research.domain.enums import EvidenceTier, SourceType
from quant_research.services.research_recovery import (
    research_session_from_context,
)
from quant_research.services.source_registry import ConfiguredSource
from quant_research.storage import ObjectStore


def ensure_infrastructure() -> ObjectStore:
    assert_database_schema_current()
    store = ObjectStore(get_settings())
    store.ensure_bucket()
    return store


def daily_research_result(context: AssetExecutionContext, result: dict[str, Any]) -> dict[str, Any]:
    return result | {"research_session": research_session_from_context(context).isoformat()}


def _evidence_tier(value: str) -> EvidenceTier:
    return {
        "primary": EvidenceTier.PRIMARY,
        "reputable_news": EvidenceTier.REPUTABLE_NEWS,
    }[value]


def _source_type(value: str) -> SourceType:
    return SourceType(value)


def retry_attempts(configured: ConfiguredSource | None) -> int:
    return int((configured.retry_policy if configured else {}).get("max_attempts", 4))


def ensure_source(session: Session, configured: ConfiguredSource) -> Source:
    source = session.scalar(select(Source).where(Source.name == configured.name))
    policy = {
        "cadence": configured.cadence,
        "retry_policy": configured.retry_policy,
        "configuration": configured.configuration,
        "signal_use": configured.signal_use,
    }
    if source is None:
        source = Source(
            name=configured.name,
            source_type=_source_type(configured.source_type),
            evidence_tier=_evidence_tier(configured.evidence_tier),
            retrieval_policy=policy,
            entitlement=configured.entitlement,
            permitted_retention=configured.retention,
            enabled=configured.enabled,
        )
        session.add(source)
        session.flush()
    else:
        for key in ("coverage", "retained_event_processing"):
            receipt = (source.retrieval_policy or {}).get(key)
            if isinstance(receipt, dict):
                policy[key] = receipt
        source.source_type = _source_type(configured.source_type)
        source.evidence_tier = _evidence_tier(configured.evidence_tier)
        source.retrieval_policy = policy
        source.entitlement = configured.entitlement
        source.permitted_retention = configured.retention
        source.enabled = configured.enabled
    return source
