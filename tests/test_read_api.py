"""The API is a read-only view for the paper console and the system page, plus its stop switch."""

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from quant_research.api import paper_execution_routes
from quant_research.api.main import app
from quant_research.api.openapi_contract import unconstrained_response_objects
from quant_research.config import Settings
from quant_research.db.session import get_session
from quant_research.domain.research_schemas import PortfolioSnapshotInput
from quant_research.services.entry_priority import REALIZATION_VELOCITY_VERSION
from quant_research.services.strategy_layers import paper_stopped
from tests.paper_execution_support import _approved_intent
from tests.test_paper_execution_orders import _open_reviewable_entry


@pytest.fixture
def client(session: Session) -> Iterator[TestClient]:
    app.dependency_overrides[get_session] = lambda: session
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


def _intent(session: Session):
    return _approved_intent(
        session,
        PortfolioSnapshotInput(
            as_of=datetime.now(UTC), nav=Decimal("100000"), cash=Decimal("100000")
        ),
    )


def test_api_writes_only_the_stop_switch() -> None:
    writes = {
        (path, method)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
        if method not in ("get", "parameters")
    }
    assert writes == {("/paper-execution/control", "post")}


def test_the_console_stops_at_once_and_resumes_only_when_typed(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The strategy server: market-data keys present, the research feature off.
    settings = Settings(
        _env_file=None,
        alpaca_api_key="paper-key",
        alpaca_api_secret="paper-secret",
        paper_execution_enabled=False,
    )
    monkeypatch.setattr(paper_execution_routes, "get_settings", lambda: settings)
    stopped = client.post(
        "/paper-execution/control", json={"action": "disable", "reason": "checking fills"}
    )
    assert stopped.status_code == 200
    assert stopped.json()["kill_switch"] == "locked"
    event = stopped.json()["last_control_event"]
    assert (event["action"], event["reason"], event["reviewer"]) == (
        "disable",
        "checking fills",
        "console",
    )

    untyped = client.post(
        "/paper-execution/control",
        json={"action": "enable", "reason": "fills checked", "expected_latest_id": event["id"]},
    )
    assert untyped.status_code == 409
    assert "ENABLE PAPER EXECUTION" in untyped.json()["detail"]
    # A resume that does not name the stop it releases is refused.
    unnamed = client.post(
        "/paper-execution/control",
        json={
            "action": "enable",
            "reason": "fills checked",
            "confirmation": "ENABLE PAPER EXECUTION",
        },
    )
    assert unnamed.status_code == 409
    # A stop made from that console must still be releasable from it.
    resumed = client.post(
        "/paper-execution/control",
        json={
            "action": "enable",
            "reason": "fills checked",
            "confirmation": "ENABLE PAPER EXECUTION",
            "expected_latest_id": event["id"],
        },
    )
    assert resumed.status_code == 200
    assert resumed.json()["last_control_event"]["action"] == "enable"
    assert "paper_execution_feature_disabled" in resumed.json()["blocking_failures"]
    assert not paper_stopped(session)
    assert (
        client.post("/paper-execution/control", json={"action": "stop", "reason": "x"}).status_code
        == 422
    )


def test_a_stale_resume_never_releases_a_newer_stop(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        _env_file=None,
        alpaca_api_key="paper-key",
        alpaca_api_secret="paper-secret",
        paper_execution_enabled=False,
    )
    monkeypatch.setattr(paper_execution_routes, "get_settings", lambda: settings)
    first = client.post(
        "/paper-execution/control", json={"action": "disable", "reason": "first stop"}
    ).json()["last_control_event"]
    # Another tab stops again after this page rendered the first stop.
    client.post("/paper-execution/control", json={"action": "disable", "reason": "newer stop"})
    stale = client.post(
        "/paper-execution/control",
        json={
            "action": "enable",
            "reason": "resume from an old page",
            "confirmation": "ENABLE PAPER EXECUTION",
            "expected_latest_id": first["id"],
        },
    )
    assert stale.status_code == 409
    latest = client.get("/paper-execution/control").json()["last_control_event"]
    assert (latest["action"], latest["reason"]) == ("disable", "newer stop")


def test_the_api_answers_only_its_own_host_names(client: TestClient) -> None:
    # A DNS-rebinding page reaches 127.0.0.1:8000 under its own name; it is refused.
    assert client.get("/health", headers={"host": "evil.example:8000"}).status_code == 400
    for host in ("localhost:8000", "127.0.0.1:8000", "api:8000"):
        assert client.get("/health", headers={"host": host}).status_code == 200, host


def test_all_get_routes_publish_concrete_openapi_responses() -> None:
    document = app.openapi()
    for path, methods in document["paths"].items():
        schema = methods["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        concrete = "$ref" in schema or (
            schema.get("type") == "array" and "$ref" in schema.get("items", {})
        )
        assert concrete, path
    assert unconstrained_response_objects(document) == []


def test_unconstrained_nested_objects_are_reported() -> None:
    document = {
        "paths": {
            "/health": {
                "get": {
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "additionalProperties": False,
                                        "properties": {
                                            "nested": {
                                                "type": "object",
                                                "additionalProperties": True,
                                            }
                                        },
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    assert unconstrained_response_objects(document, paths=frozenset({"/health"})) == [
        "/health GET 200 application/json.nested: unconstrained additionalProperties"
    ]


def test_paper_console_reads_serve_an_empty_book(client: TestClient) -> None:
    control = client.get("/paper-execution/control")
    assert control.status_code == 200
    assert control.json()["environment"] == "paper"
    assert control.json()["kill_switch"] == "locked"

    queue = client.get("/paper-execution/entry-queue")
    assert queue.status_code == 200
    assert queue.json()["strategy_version"] == REALIZATION_VELOCITY_VERSION
    assert queue.json()["items"] == []

    scorecard = client.get("/paper-execution/strategy-scorecard")
    assert scorecard.status_code == 200
    assert scorecard.json()["realized_exit_lots"] == 0
    assert scorecard.json()["fifo_counterfactual"]["comparison_count"] == 0

    layers = client.get("/strategy-layers")
    assert layers.status_code == 200
    assert [layer["layer"] for layer in layers.json()["layers"]] == ["drift_long"]
    assert layers.json()["active_positions"] == []
    assert (layers.json()["overlay"], layers.json()["entry_fills"]["count"]) == (None, 0)

    activity = client.get("/activity")
    assert activity.status_code == 200
    assert (activity.json()["events"], activity.json()["omitted"]) == ([], 0)

    performance = client.get("/performance")
    assert performance.status_code == 200
    assert [account["history"] for account in performance.json()["accounts"]] == [[], []]
    # Each account counts from its own start: the strategy account's is the mix account's.
    assert performance.json()["accounts"][1]["metrics_start"] == "2026-11-11"

    assert client.get("/paper-executions").json() == []
    assert client.get("/approved-trade-intents").json() == []


def test_paper_execution_reads_serialize_an_open_position(
    session: Session, client: TestClient
) -> None:
    entry = _open_reviewable_entry(session)
    listing = client.get("/paper-executions", params={"include_active": "true"})
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()] == [str(entry.id)]

    detail = client.get(f"/paper-executions/{entry.id}")
    assert detail.status_code == 200
    assert detail.json()["symbol"] == "TEST"
    assert detail.json()["case_check"]["review_input_hash"]

    missing = client.get("/paper-executions/00000000-0000-4000-8000-000000000000")
    assert missing.status_code == 404


def test_approved_intent_list_omits_bulk_audit_history(
    session: Session, client: TestClient
) -> None:
    intent = _intent(session)
    response = client.get("/approved-trade-intents", params={"limit": 100})
    assert response.status_code == 200
    item = next(row for row in response.json() if row["id"] == str(intent.id))
    assert set(item["risk_constraints"]) == {"strategy"}
    assert item["invalidations"] == []
    assert item["effective_status"] == "approved"


def test_approved_intent_views_batch_related_rows(session: Session, client: TestClient) -> None:
    intent = _intent(session)
    session.expunge_all()
    select_count = 0

    def count_selects(*statement: object) -> None:
        nonlocal select_count
        if str(statement[2]).lstrip().upper().startswith("SELECT"):
            select_count += 1

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", count_selects)
    try:
        response = client.get("/approved-trade-intents")
    finally:
        event.remove(bind, "before_cursor_execute", count_selects)
    assert response.status_code == 200
    payload = response.json()[0]
    assert payload["id"] == str(intent.id)
    assert payload["ticker"] == "TEST"
    assert payload["risk_constraints"]["strategy"]["entry"]["order_type"] == "limit"
    assert select_count == 5
