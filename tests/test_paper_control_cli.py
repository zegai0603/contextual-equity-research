"""The paper operator CLI replaces the removed manual POST routes."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from quant_research import paper_control as cli
from quant_research.db.models import PaperExecutionEvent, PaperExecutionRecord, PortfolioSnapshot
from tests.paper_execution_support import FakePortfolioSource, _settings
from tests.test_paper_cancel_recovery import _open_target
from tests.test_paper_monitoring_controls import _check, _narrative_entry


def _use(monkeypatch: pytest.MonkeyPatch, session: Session, client=None, portfolio=None) -> None:
    monkeypatch.setattr(cli, "SessionLocal", lambda: session)
    monkeypatch.setattr(cli, "get_settings", lambda: _settings(autonomous=True))
    if client is not None:
        monkeypatch.setattr(cli, "AlpacaPaperExecutionClient", lambda *_: client)
        monkeypatch.setattr(cli, "AlpacaPaperPortfolioSource", lambda *_: portfolio)


def _review_args(entry_id, check, **overrides: str) -> list[str]:
    values = {
        "--outcome": "watch",
        "--rationale": "Adopt the proposed controls while reviewing current evidence.",
        "--ticker": "TEST",
        "--review-input-hash": check["review_input_hash"],
        "--next-evidence-deadline-at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
        "--monitoring-controls-hash": check["monitoring_controls_proposal"]["hash"],
    } | overrides
    return ["review", str(entry_id), *[part for item in values.items() for part in item]]


def test_cancel_requires_the_exact_ticker_and_records_the_cli_reviewer(
    session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, client, portfolio, _, target = asyncio.run(_open_target(session))
    target_id = target.id
    client.close = AsyncMock()  # type: ignore[attr-defined]
    portfolio.client = SimpleNamespace(close=AsyncMock())  # type: ignore[attr-defined]
    _use(monkeypatch, session, client, portfolio)

    assert cli.main(["cancel", str(target_id), "--confirm", "CANCEL OTHER PAPER"]) == 1
    assert 'type exactly "CANCEL TEST PAPER"' in capsys.readouterr().err
    assert client.cancel_count == 0

    assert cli.main(["cancel", str(target_id), "--confirm", "CANCEL TEST PAPER"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == str(target_id)
    assert client.cancel_count == 1
    requested = session.scalar(
        select(PaperExecutionEvent).where(
            PaperExecutionEvent.execution_id == target_id,
            PaperExecutionEvent.event_type == "cancel_requested",
        )
    )
    assert requested is not None and requested.payload["reviewer"].startswith("cli:")
    client.close.assert_awaited()  # type: ignore[attr-defined]
    portfolio.client.close.assert_awaited()  # type: ignore[attr-defined]


def test_cancel_reports_an_unknown_execution(
    session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = SimpleNamespace(close=AsyncMock())
    portfolio = SimpleNamespace(client=SimpleNamespace(close=AsyncMock()))
    _use(monkeypatch, session, client, portfolio)

    assert cli.main(["cancel", str(uuid4()), "--confirm", "CANCEL TEST PAPER"]) == 1
    assert "paper execution not found" in capsys.readouterr().err
    client.close.assert_awaited()


def test_review_adopts_the_proposed_controls_as_the_cli_reviewer(
    session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entry, _ = _narrative_entry(session)
    entry_id = entry.id
    check = _check(session, entry)
    _use(monkeypatch, session)

    assert cli.main(_review_args(entry_id, check)) == 0

    result = json.loads(capsys.readouterr().out)["case_check"]
    assert result["monitoring_controls"]["hash"] == check["monitoring_controls_proposal"]["hash"]
    assert result["latest_position_review"]["reviewer"].startswith("cli:")
    assert result["review_required"] is False


def test_review_rejects_invalid_input_and_a_stale_review_hash(
    session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entry, _ = _narrative_entry(session)
    entry_id = entry.id
    check = _check(session, entry)
    _use(monkeypatch, session)

    assert cli.main(_review_args(entry_id, check, **{"--rationale": "short"})) == 2
    assert "rationale" in capsys.readouterr().err
    assert cli.main(_review_args(entry_id, check, **{"--review-input-hash": "0" * 64})) == 1
    assert capsys.readouterr().out == ""
    entry = session.get(PaperExecutionRecord, entry_id)
    assert _check(session, entry)["latest_position_review"] is None


def test_portfolio_sync_records_a_fresh_paper_snapshot(
    session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    portfolio = FakePortfolioSource()
    portfolio.client = SimpleNamespace(close=AsyncMock())  # type: ignore[attr-defined]
    _use(monkeypatch, session, SimpleNamespace(close=AsyncMock()), portfolio)
    before = session.scalar(select(func.count()).select_from(PortfolioSnapshot))

    assert cli.main(["portfolio-sync"]) == 0

    snapshot = json.loads(capsys.readouterr().out)
    assert session.get(PortfolioSnapshot, UUID(snapshot["id"])) is not None
    assert session.scalar(select(func.count()).select_from(PortfolioSnapshot)) == before + 1
    portfolio.client.close.assert_awaited()  # type: ignore[attr-defined]


def test_cancel_without_credentials_records_nothing(
    session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, client, _, _, target = asyncio.run(_open_target(session))
    target_id = target.id
    _use(monkeypatch, session)
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: _settings(autonomous=True).model_copy(update={"alpaca_api_secret": None}),
    )
    events = select(func.count()).where(PaperExecutionEvent.execution_id == target_id)
    before = session.scalar(events)

    assert cli.main(["cancel", str(target_id), "--confirm", "CANCEL TEST PAPER"]) == 1

    assert "credentials are not configured" in capsys.readouterr().err
    assert client.cancel_count == 0
    assert session.scalar(events) == before


def test_database_errors_exit_cleanly(
    session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, session)

    def denied(*_: object, **__: object) -> None:
        raise ProgrammingError("SELECT 1", {}, Exception("permission denied for table x"))

    monkeypatch.setattr(cli.PaperPositionReviewService, "review", denied)
    check = {"review_input_hash": "0" * 64, "monitoring_controls_proposal": {"hash": "1" * 64}}

    assert cli.main(_review_args(uuid4(), check)) == 1
    assert "permission denied for table x" in capsys.readouterr().err
