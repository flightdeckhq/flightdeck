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
