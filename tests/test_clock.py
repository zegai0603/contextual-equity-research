from datetime import UTC, datetime

from quant_research.clock import SimulationClock, use_clock, utc_now
from quant_research.db.models import WorkflowRun


def test_production_research_risk_and_approval_modules_share_simulation_clock() -> None:
    from quant_research.services import (
        portfolio_risk,
        research_decisions,
        research_snapshots,
    )

    cutoff = datetime(2020, 2, 3, 4, 5, tzinfo=UTC)
    with use_clock(SimulationClock(cutoff)):
        assert research_snapshots.utc_now() == cutoff
        assert portfolio_risk.utc_now() == cutoff
        assert research_decisions.utc_now() == cutoff


def test_simulation_clock_reaches_production_model_defaults(session) -> None:
    cutoff = datetime(2020, 2, 3, 4, 5, tzinfo=UTC)
    with use_clock(SimulationClock(cutoff)):
        row = WorkflowRun(workflow_name="clock-test")
        session.add(row)
        session.flush()
        assert utc_now() == cutoff
        assert row.created_at == cutoff
        assert row.started_at == cutoff
