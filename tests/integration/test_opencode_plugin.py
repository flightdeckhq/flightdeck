"""What the OpenCode plugin sends, through the pipeline.

``plugin/tests/fixtures/opencode/expected/`` holds what the plugin sends for
each recorded run of OpenCode 2; its own tests keep the files up to date.
Here they are POSTed to the real ingestion API with new ids and today's
times, and read back: a session's token total on the server is OpenCode's
own, also after it was closed and opened again.

Parallel-safe: every run has session and event ids of its own.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from .conftest import (
    API_URL,
    auth_headers,
    get_session_event_count,
    post_event,
    session_events,
    wait_for_state,
    wait_until,
)

EXPECTED = (
    Path(__file__).resolve().parents[2] / "plugin/tests/fixtures/opencode/expected"
)
ID_KEYS = ("id", "session_id", "parent_session_id")


def _run(name: str, *, capture: bool = True) -> list[dict[str, Any]]:
    """A run as if it had ended now, under new ids."""
    events: list[dict[str, Any]] = json.loads((EXPECTED / f"{name}.json").read_text())
    ids: dict[str, str] = {}
    last = max(datetime.fromisoformat(e["timestamp"]) for e in events)
    later = datetime.now(UTC) - last
    for event in events:
        for key in ID_KEYS:
            if key in event:
                event[key] = ids.setdefault(event[key], str(uuid.uuid4()))
        moved = datetime.fromisoformat(event["timestamp"]) + later
        event["timestamp"] = moved.isoformat()
        if event["event_type"] == "session_start":
            event["capture_prompts"] = capture
    return events


def _post(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Send a run and return its sessions, closed and with every event stored."""
    for event in events:
        post_event(event)
    sessions = {}
    for sid in dict.fromkeys(e["session_id"] for e in events):
        sent = sum(e["session_id"] == sid for e in events)
        wait_until(
            lambda sid=sid, sent=sent: get_session_event_count(sid) == sent,
            timeout=20,
            msg=f"{sent} events of session {sid}",
        )
        sessions[sid] = wait_for_state(sid, "closed")
    return sessions


def _tokens(events: list[dict[str, Any]], sid: str) -> int:
    return sum(e.get("tokens_total") or 0 for e in events if e["session_id"] == sid)


def _content(event_id: str) -> dict[str, Any] | None:
    req = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content", headers=auth_headers()
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())  # type: ignore[no-any-return]
    except urllib.error.HTTPError as exc:
        assert exc.code == 404
        return None


@pytest.mark.parametrize(
    ("name", "tokens"),
    [
        # Closed when it was archived, and opened again by the next prompt.
        ("2.6.7-archived", 321),
        # Closed and opened again in the middle of an answer.
        ("2.6.7-reload-in-answer", 214),
        ("2.6.7-compaction-and-delete", 321),
        # The summary's tokens are named twice and counted once.
        ("2.6.7-background-compaction", 45428),
        ("2.6.7-read-file", 3350),
    ],
)
def test_a_session_has_the_tokens_opencode_counts(name: str, tokens: int) -> None:
    events = _run(name)
    ((sid, detail),) = _post(events).items()
    session = detail["session"]
    assert session["tokens_used"] == tokens == _tokens(events, sid)
    assert session["client_type"] == "opencode"
    assert session["flavor"] == "opencode"
    assert session["context"]["frameworks"] == ["opencode/2.6.7"]
    assert session["context"]["telemetry"] == "plugin"


def test_a_sub_agent_is_a_child_with_tokens_of_its_own() -> None:
    events = _run("2.6.7-subagent")
    sessions = _post(events)
    parent, child = sessions
    assert sessions[child]["session"]["parent_session_id"] == parent
    assert sessions[child]["session"]["agent_role"] == "general"
    for sid, detail in sessions.items():
        assert detail["session"]["tokens_used"] == _tokens(events, sid)


def _payloads(detail: dict[str, Any], event_type: str) -> list[dict[str, Any]]:
    """What is stored of a session's events of one type, oldest first."""
    found = [e for e in session_events(detail) if e["event_type"] == event_type]
    return [e["payload"] for e in sorted(found, key=lambda e: e["occurred_at"])]


def test_a_sub_agent_called_twice_is_opened_twice_and_counts_both_runs() -> None:
    events = _run("2.6.7-subagent-twice")
    sessions = _post(events)
    parent, child = sessions
    assert sessions[parent]["session"]["tokens_used"] == 6 * 107
    assert sessions[child]["session"]["tokens_used"] == 2 * 107
    started = _payloads(sessions[child], "session_start")
    ended = _payloads(sessions[child], "session_end")
    assert [p["incoming_message"]["body"].splitlines()[-1] for p in started] == [
        "The first task",
        "Say it again",
    ]
    assert [p["outgoing_message"]["body"] for p in ended] == ["first", "second"]
    assert {p["end_reason"] for p in ended} == {"subagent_finished"}


def test_a_nested_sub_agent_is_under_the_one_that_started_it() -> None:
    root, outer, inner = (sessions := _post(_run("2.6.7-subagent-nested")))
    parents = [sessions[s]["session"].get("parent_session_id") for s in sessions]
    assert parents == [None, root, outer]
    assert sessions[outer]["session"]["tokens_used"] == 3 * 107
    # Woken by the inner one's result: nobody asked it anything.
    _, woken = _payloads(sessions[outer], "session_start")
    assert "incoming_message" not in woken
    (asked,) = _payloads(sessions[inner], "session_start")
    assert asked["incoming_message"]["body"].endswith("The inner task")


def test_a_stopped_sub_agent_reads_interrupted() -> None:
    _, child = (sessions := _post(_run("2.6.7-subagent-stopped")))
    (ended,) = _payloads(sessions[child], "session_end")
    assert ended["end_reason"] == "interrupted"
    assert "outgoing_message" not in ended


@pytest.mark.parametrize("version", ["2.0.32", "2.3.2", "2.6.7"])
def test_calls_inside_code_mode_name_their_server(version: str) -> None:
    ((_, detail),) = _post(_run(f"{version}-mcp-code-mode")).items()
    calls = [e for e in session_events(detail) if e["event_type"] == "mcp_tool_call"]
    assert len(calls) == 2
    asked = []
    for call in calls:
        assert call["tool_name"] == "echo"
        assert call["payload"]["server_name"] == "demo.srv"
        assert call["payload"]["transport"] == "stdio"
        content = _content(call["id"])
        assert content is not None
        (part,) = content["tool_output"]["content"]
        assert part["text"] == content["tool_input"]["text"]
        asked.append(part["text"])
    assert sorted(asked) == ["one", "two"]
    (server,) = detail["session"]["context"]["mcp_servers"]
    assert server["name"] == "demo.srv"


def test_a_question_and_a_summary_are_signals() -> None:
    ((_, asked),) = _post(_run("2.6.7-mcp-asked-rejected")).items()
    signals = _payloads(asked, "session_signal")
    assert sorted(s["signal"] for s in signals) == [
        "permission_denied",
        "permission_denied",
        "permission_requested",
        "permission_requested",
    ]
    for signal in signals:
        assert signal["signal_data"]["mcp_server"] == "demo.srv"
    ((_, compacted),) = _post(_run("2.6.7-compaction-and-delete")).items()
    over = next(
        e
        for e in session_events(compacted)
        if e["payload"].get("signal") == "context_compacted"
    )
    assert over["payload"]["signal_data"] == {"trigger": "manual"}
    content = _content(over["id"])
    assert content is not None
    assert content["response"] == {"compact_summary": "## Objective\n- Say ok"}


def test_a_call_keeps_its_fields_and_its_content() -> None:
    events = _run("2.6.7-reasoning")
    ((_, detail),) = _post(events).items()
    sent = next(e for e in events if e["event_type"] == "post_call" and e["content"])
    stored = next(e for e in session_events(detail) if e["id"] == sent["id"])
    assert stored["tokens_reasoning"] == sent["tokens_reasoning"] == 8
    assert stored["cost_reported"] == pytest.approx(sent["cost_reported"])
    payload = stored["payload"]
    for key in ("turn_id", "effort", "service_tier", "stop_reason", "streaming"):
        assert payload[key] == sent[key], key
    content = _content(sent["id"])
    assert content is not None
    assert content["provider"] == "opencode"
    assert content["response"] == [{"type": "text", "text": "391"}]


def test_an_error_before_the_first_step_is_a_terminal_one() -> None:
    events = _run("2.6.7-no-route")
    ((_, detail),) = _post(events).items()
    (error,) = (e for e in session_events(detail) if e["event_type"] == "llm_error")
    assert error["payload"]["terminal"] is True
    assert error["payload"]["error"]["error_type"] == "not_found"


def test_a_session_that_began_without_capture_stores_no_content() -> None:
    """The plugin sends none then; a client that did anyway is not believed."""
    events = _run("2.6.7-read-file", capture=False)
    ((_, detail),) = _post(events).items()
    assert not any(e["has_content"] for e in session_events(detail))
    for event in events:
        assert _content(event["id"]) is None
