from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from quant_research.adapters.http import ProviderHostResolutionError
from quant_research.db.models import PaperExecutionControlEvent, WorkflowRun
from quant_research.paper_control import main as paper_control
from quant_research.services.autonomous_paper import AutonomousPaperService
from quant_research.services.paper_execution import (
    AUTOMATIC_LOCK_PREFIX,
    PaperExecutionService,
    connectivity_only_lock,
)
from tests.paper_execution_support import FakeExecutionClient, FakePortfolioSource, _settings
from tests.trade_ready_support import _fixture_store

CLEAN = {"status": "ok", "failures": [], "connectivity_failures": [], "recovery_deferred": []}
DNS_LOCK = AUTOMATIC_LOCK_PREFIX + "portfolio_sync:ProviderHostResolutionError"


def _service(session: Session) -> PaperExecutionService:
    return PaperExecutionService(session, _settings(), FakeExecutionClient(), FakePortfolioSource())


def _lock(session: Session, reason: str, *, reviewer: str = "system", at: datetime) -> None:
    session.add(
        PaperExecutionControlEvent(
            action="disable", reason=reason, reviewer=reviewer, confirmation_hash="x", created_at=at
        )
    )
    session.commit()


def _cycles(session: Session, results: list[dict], *, after: datetime) -> None:
    for offset, result in enumerate(results, start=1):
        started = after + timedelta(minutes=5 * offset)
        session.add(
            WorkflowRun(
                workflow_name="paper_lifecycle",
                started_at=started,
                finished_at=started + timedelta(seconds=10),
                status="succeeded",
                metrics={"status": "emergency_stopped", "reconciliation": result},
            )
        )
    session.commit()


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (DNS_LOCK, True),
        (
            AUTOMATIC_LOCK_PREFIX + "portfolio_sync:ReadTimeout, broker_order_listing:ConnectError",
            True,
        ),
        (AUTOMATIC_LOCK_PREFIX + "orphan_broker_order:abc", False),
        (AUTOMATIC_LOCK_PREFIX + "portfolio_sync:HTTPStatusError", False),
        (AUTOMATIC_LOCK_PREFIX + "0b6fd5ca-10f4-426b-8315-d59e3f32f102:ReadTimeout", False),
        (AUTOMATIC_LOCK_PREFIX + "portfolio_sync:ValueError", False),
        (AUTOMATIC_LOCK_PREFIX + ("portfolio_sync:ConnectError, " * 30)[:400], False),
        ("manual maintenance", False),
    ],
)
def test_only_untruncated_account_connectivity_locks_qualify(reason: str, expected: bool) -> None:
    assert connectivity_only_lock(reason) is expected


def test_system_dns_lock_releases_after_three_clean_reconciliations(session: Session) -> None:
    locked_at = datetime.now(UTC) - timedelta(hours=1)
    _lock(session, DNS_LOCK, at=locked_at)
    service = _service(session)
    _cycles(session, [CLEAN], after=locked_at)
    assert service.release_connectivity_lock(CLEAN) is False
    _cycles(session, [CLEAN], after=locked_at + timedelta(minutes=5))

    assert service.release_connectivity_lock(CLEAN) is True
    state = service.control_state()
    assert state["transmission_ready"] is True
    assert state["last_control_event"]["reviewer"] == "system"


@pytest.mark.parametrize(
    "dirty",
    [
        CLEAN | {"status": "deferred_connectivity", "connectivity_failures": ["portfolio_sync:X"]},
        CLEAN | {"status": "blocked_state", "failures": ["orphan_broker_order:abc"]},
        CLEAN | {"recovery_deferred": ["execution"]},
    ],
)
def test_any_unclean_recent_cycle_keeps_the_lock(session: Session, dirty: dict) -> None:
    locked_at = datetime.now(UTC) - timedelta(hours=1)
    _lock(session, DNS_LOCK, at=locked_at)
    _cycles(session, [CLEAN, CLEAN, dirty], after=locked_at)
    service = _service(session)

    assert service.release_connectivity_lock(CLEAN) is False
    assert service.release_connectivity_lock(dirty) is False
    assert service.control_state()["kill_switch"] == "locked"


@pytest.mark.parametrize(
    ("reason", "reviewer"),
    [
        (DNS_LOCK, "cli:operator"),
        ("manual kill switch", "operator"),
        (AUTOMATIC_LOCK_PREFIX + "orphan_broker_order:abc", "system"),
    ],
)
def test_human_and_state_locks_never_release_automatically(
    session: Session, reason: str, reviewer: str
) -> None:
    locked_at = datetime.now(UTC) - timedelta(hours=1)
    _lock(session, reason, reviewer=reviewer, at=locked_at)
    _cycles(session, [CLEAN] * 5, after=locked_at)

    assert _service(session).release_connectivity_lock(CLEAN) is False
    assert _service(session).control_state()["kill_switch"] == "locked"


def test_manual_kill_switch_overrides_a_pending_automatic_release(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked_at = datetime.now(UTC) - timedelta(hours=1)
    _lock(session, DNS_LOCK, at=locked_at)
    _cycles(session, [CLEAN] * 3, after=locked_at)
    monkeypatch.setattr("quant_research.paper_control.SessionLocal", lambda: session)
    monkeypatch.setattr("quant_research.paper_control.get_settings", _settings)

    assert paper_control(["disable", "--reason", "operator stop"]) == 0
    latest = session.scalar(
        select(PaperExecutionControlEvent).order_by(PaperExecutionControlEvent.created_at.desc())
    )
    assert latest is not None and latest.reviewer.startswith("cli:")
    assert _service(session).release_connectivity_lock(CLEAN) is False
    assert paper_control(["enable", "--reason", "resume"]) == 1  # typed confirmation required
    assert _service(session).control_state()["kill_switch"] == "locked"


@pytest.mark.asyncio
async def test_dns_outage_during_portfolio_sync_defers_without_locking(session: Session) -> None:
    source = FakePortfolioSource()
    source.get_snapshot = AsyncMock(  # type: ignore[method-assign]
        side_effect=ProviderHostResolutionError("provider host could not be resolved")
    )
    service = PaperExecutionService(session, _settings(), FakeExecutionClient(), source)
    service.set_control(
        action="enable",
        reason="test",
        reviewer="tester",
        typed_confirmation="ENABLE PAPER EXECUTION",
    )

    result = await service.reconcile(allow_recovery_submission=False)

    assert result["status"] == "deferred_connectivity"
    assert result["failures"] == []
    assert result["connectivity_failures"] == ["portfolio_sync:ProviderHostResolutionError"]
    assert service.control_state()["transmission_ready"] is True


@pytest.mark.asyncio
async def test_autonomous_cycle_releases_lock_but_trades_only_next_cycle(session: Session) -> None:
    locked_at = datetime.now(UTC) - timedelta(hours=1)
    _lock(session, DNS_LOCK, at=locked_at)
    _cycles(session, [CLEAN, CLEAN], after=locked_at)
    client = FakeExecutionClient()
    service = AutonomousPaperService(
        session,
        _settings(autonomous=True),
        client,
        FakePortfolioSource(),
        object_store=_fixture_store(session),
    )

    result = await service.run_cycle()

    assert result["status"] == "emergency_stopped"
    assert result["connectivity_lock_released"] is True
    assert "entries" not in result and "exits" not in result
    assert client.submit_count == 0
    assert service.execution.control_state()["transmission_ready"] is True


def test_human_stop_written_during_release_is_never_overridden(session: Session) -> None:
    locked_at = datetime.now(UTC) - timedelta(hours=1)
    _lock(session, DNS_LOCK, at=locked_at)
    _cycles(session, [CLEAN] * 3, after=locked_at)
    service = _service(session)
    original = service.preflight.system_failures

    def human_stop_lands_mid_release(**kwargs):
        if not session.info.get("stopped"):
            session.info["stopped"] = True
            _lock(session, "operator stop", reviewer="cli:human", at=datetime.now(UTC))
        return original(**kwargs)

    service.preflight.system_failures = human_stop_lands_mid_release  # type: ignore[method-assign]

    assert service.release_connectivity_lock(CLEAN) is False
    state = service.control_state()
    assert state["kill_switch"] == "locked"
    assert state["last_control_event"]["reviewer"] == "cli:human"
