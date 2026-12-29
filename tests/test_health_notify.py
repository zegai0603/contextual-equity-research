import json

import pytest

from scripts import health_notify


def test_each_problem_is_announced_when_it_starts_and_when_it_clears() -> None:
    previous = ["funnel_stalled:valuations"]
    current = ["funnel_stalled:valuations", "workflow_failed:paper_lifecycle"]

    assert health_notify.changes(previous, current) == (["workflow_failed:paper_lifecycle"], [])
    assert health_notify.changes(current, previous) == ([], ["workflow_failed:paper_lifecycle"])
    assert health_notify.message([], []) is None
    assert health_notify.message(["workflow_failed:paper_lifecycle"], ["api_unreachable"]) == (
        "Needs attention: workflow failed:paper lifecycle. Cleared: api unreachable"
    )


def test_an_unreachable_api_is_its_own_attention_item() -> None:
    assert health_notify.read_attention("http://127.0.0.1:9/health") == [health_notify.API_DOWN]


def test_main_notifies_once_and_remembers_the_state(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(health_notify, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(health_notify, "notify", sent.append)
    monkeypatch.setattr(health_notify, "read_attention", lambda: ["funnel_stalled:valuations"])

    health_notify.main()
    health_notify.main()

    assert sent == ["Needs attention: funnel stalled:valuations"]
    assert json.loads((tmp_path / "state.json").read_text()) == {
        "attention": ["funnel_stalled:valuations"]
    }


def test_launch_agent_runs_this_script_every_fifteen_minutes() -> None:
    plist = health_notify.launch_agent("/repo/.venv/bin/python")

    assert "<string>/repo/.venv/bin/python</string>" in plist
    assert f"<string>{health_notify.Path(health_notify.__file__).resolve()}</string>" in plist
    assert "<key>StartInterval</key><integer>900</integer>" in plist
