from datetime import datetime
from typing import Literal

from pydantic import Field

from quant_research.domain.execution_schemas import PaperExecutionControlResponse
from quant_research.domain.schema_base import ImmutableModel


class LivenessResponse(ImmutableModel):
    status: Literal["alive"] = "alive"


class OrchestratorHealthResponse(ImmutableModel):
    status: Literal["ok", "stale", "missing", "unavailable"]
    scheduler_heartbeat_at: datetime | None
    scheduler_heartbeat_age_seconds: float | None
    scheduler_heartbeat_max_age_seconds: int


class WorkflowBacklogResponse(ImmutableModel):
    """Issuers a bounded fundamental refresh pass left for later passes."""

    queued: int = Field(ge=0)
    failing: int = Field(ge=0)


class WorkflowHealthResponse(ImmutableModel):
    status: str
    started_at: datetime
    finished_at: datetime | None
    error: str | None
    # The run's own metrics status, such as "blocked_fundamental_backlog"; display only.
    reason: str | None
    # Set only for reason "blocked_fundamental_backlog".
    backlog: WorkflowBacklogResponse | None


class HealthResponse(ImmutableModel):
    """Small operator summary; trading gates live in the services, not here."""

    status: Literal["ok", "degraded"]
    attention: list[str]
    source_revision: str
    generated_at: datetime
    orchestrator: OrchestratorHealthResponse
    # The latest run of each scheduled workflow; null when it has never run.
    workflows: dict[str, WorkflowHealthResponse | None]
    paper_control: PaperExecutionControlResponse
    unresolved_dead_letters: int = Field(ge=0)
    data_counts: dict[str, int]
