from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from quant_research.orchestration import research_cycle_assets


class _Context:
    def __init__(self) -> None:
        self.run = SimpleNamespace(run_id="queue-metrics-run")
        self.metadata: dict[str, Any] = {}

    def add_output_metadata(self, metadata: dict[str, Any]) -> None:
        self.metadata = metadata


class _Pipeline:
    candidate_id: UUID

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        pass

    def publish_daily_queue(
        self,
        *,
        limit: int,
        workflow_run_id: str | None,
        diagnostics: dict[str, Any],
    ) -> list[SimpleNamespace]:
        assert limit == 5
        assert workflow_run_id == "queue-metrics-run"
        diagnostics.update(
            {
                "eligible_candidate_count": 2,
                "queue_day": "2026-08-25",
                "current_candidate_count": 2,
                "latest_finding_count": 2,
                "audit_action_counts": {
                    "advance_to_diligence": 1,
                    "await_automatic_evidence_refresh": 1,
                },
                "selected_candidate_count": 1,
                "audit_excluded_candidate_count": 1,
                "audit_excluded_candidates": [
                    {
                        "candidate_id": "excluded-id",
                        "ticker": "WAIT",
                        "action": "await_automatic_evidence_refresh",
                    }
                ],
                "audit_excluded_candidates_truncated": False,
            }
        )
        return [SimpleNamespace(id=self.candidate_id)]


def test_publication_workflow_metrics_include_bounded_queue_diagnostics(
    monkeypatch, session
) -> None:
    candidate_id = uuid4()
    _Pipeline.candidate_id = candidate_id
    monkeypatch.setattr(research_cycle_assets, "assert_database_schema_current", lambda: None)
    monkeypatch.setattr(
        research_cycle_assets,
        "SessionLocal",
        lambda: nullcontext(session),
    )
    monkeypatch.setattr(
        research_cycle_assets,
        "get_settings",
        lambda: SimpleNamespace(daily_queue_limit=5),
    )
    monkeypatch.setattr(research_cycle_assets, "ObjectStore", lambda _settings: object())
    monkeypatch.setattr(research_cycle_assets, "DeterministicModelProvider", lambda: object())
    monkeypatch.setattr(research_cycle_assets, "ResearchPipeline", _Pipeline)
    monkeypatch.setattr(
        research_cycle_assets,
        "daily_research_result",
        lambda _context, result: result | {"research_session": "2026-08-25"},
    )

    context = _Context()
    compute = research_cycle_assets.publish_daily_queue.node_def.compute_fn.decorated_fn.__wrapped__
    result = compute(context)

    assert result["candidate_ids"] == [str(candidate_id)]
    assert result["eligible_candidate_count"] == 2
    assert result["audit_action_counts"] == {
        "advance_to_diligence": 1,
        "await_automatic_evidence_refresh": 1,
    }
    assert result["selected_candidate_count"] == 1
    assert result["audit_excluded_candidate_count"] == 1
    assert result["audit_excluded_candidates"] == [
        {
            "candidate_id": "excluded-id",
            "ticker": "WAIT",
            "action": "await_automatic_evidence_refresh",
        }
    ]
    assert context.metadata == {
        "candidate_count": 1,
        "candidate_ids": [str(candidate_id)],
        **{
            key: result[key]
            for key in result
            if key not in {"candidate_ids", "limit", "research_session"}
        },
    }
