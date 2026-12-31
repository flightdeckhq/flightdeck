"""Integration tests for the stop of a session that hooks report.

A coding agent whose hooks run ``flightdeck agent-hook`` acknowledges a
stop at once and ends the session after its last call. No agent has a
handler in the binary yet, so these tests send what the hooks send: the
events of contracts/directive_events.json, which
internal/agenthook/directive_test.go holds the hook runner to. The runner
itself against a real server is tested in cmd/flightdeck. Requires the dev
stack.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from .conftest import (
    create_policy,
    delete_policy,
    exec_sql,
    get_session_detail,
    make_event,
    post_directive,
    post_event,
    post_heartbeat,
    session_events,
    wait_for_state,
    wait_until,
)

CONTRACT = json.loads(
    (
        Path(__file__).resolve().parents[2] / "contracts" / "directive_events.json"
    ).read_text(encoding="utf-8")
)

CALL_TOKENS = 60
# Room for the worker to process a handful of events on a loaded runner.
PROCESSING_TIMEOUT_SECS = 20.0


def _owed(reason: str) -> list[dict[str, Any]]:
    """What a Codex CLI hook sends for a stop, without the fields that say
    whose session it is."""
    agent = CONTRACT["agents"]["codex"]
    [case] = [
        c
        for c in CONTRACT["cases"]
        if c["agent"] == "codex"
        and c["directive"]["action"] == "shutdown"
        and c["directive"]["reason"] == reason
    ]
    return [
        {k: v for k, v in e.items() if k not in agent["base"] and k != "timestamp"}
        for e in case["events"]
    ]


class _Run:
    """One session a client's hooks report, its events a moment apart."""

    def __init__(self, client_type: str) -> None:
        self.client_type = client_type
        self.sid = str(uuid.uuid4())
        self.flavor = f"agent-hook-{uuid.uuid4().hex[:6]}"
        self.at = datetime.now(UTC)

    def post(self, event_type: str, **fields: Any) -> dict[str, Any] | None:
        """Send one event and return the directive its answer carries."""
        self.at += timedelta(milliseconds=10)
        stamp = self.at.isoformat(timespec="microseconds").replace("+00:00", "Z")
        answer = post_event(
            make_event(
                self.sid,
                self.flavor,
                event_type,
                agent_type="coding",
                client_type=self.client_type,
                agent_name=f"agent-hook/{self.flavor}",
                id=str(uuid.uuid4()),
                timestamp=stamp,
                **fields,
            )
        )
        return answer["directive"]  # type: ignore[no-any-return]

    def call(self) -> dict[str, Any] | None:
        return self.post("post_call", model="gpt-5.5", tokens_total=CALL_TOKENS)

    def stop(self, reason: str) -> None:
        """The hook's part once it learned of the stop: acknowledge it, let
        the turn's last call through, end the session."""
        *at_once, end = _owed(reason)
        for event in at_once:
            self.post(**event)
        self.call()
        self.post(**end)

    def ended(self, count: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The session and its events once ``count`` are stored, without the
        gate's heartbeats."""
        events: list[dict[str, Any]] = []

        def stored() -> bool:
            events[:] = [
                e
                for e in session_events(get_session_detail(self.sid))
                if e["event_type"] != "heartbeat"
            ]
            return len(events) >= count

        wait_until(
            stored,
            timeout=PROCESSING_TIMEOUT_SECS,
            msg=f"{count} events of {self.sid}",
        )
        return get_session_detail(self.sid)["session"], events


# The worker counts a call of Codex CLI by its date and one of Cursor by
# when it was published; the order the hooks keep is right for both.
@pytest.mark.parametrize("client_type", ["codex", "cursor"])
def test_an_operators_stop_ends_the_session_after_its_last_call(
    client_type: str,
) -> None:
    run = _Run(client_type)
    run.post("session_start")
    wait_for_state(run.sid, "active", PROCESSING_TIMEOUT_SECS)
    post_directive("shutdown", session_id=run.sid, reason="manual stop")
    directive = run.post("tool_call", tool_name="Bash")
    assert directive is not None
    assert (directive["action"], directive["reason"]) == ("shutdown", "manual stop")
    run.stop("manual stop")

    session, events = run.ended(5)
    assert (session["state"], session["tokens_used"]) == ("closed", CALL_TOKENS)
    assert [e["event_type"] for e in events] == [
        "session_start",
        "tool_call",
        "directive_result",
        "post_call",
        "session_end",
    ]
    assert events[2]["payload"]["directive_status"] == "acknowledged"
    assert events[-1]["payload"]["close_reason"] == "directive_shutdown"

    # Started again, the session is open and the old stop does not come back.
    assert run.post("session_start") is None
    wait_for_state(run.sid, "active", PROCESSING_TIMEOUT_SECS)
    assert post_heartbeat(run.sid)["directive"] is None


@pytest.mark.parametrize("client_type", ["codex", "cursor"])
def test_a_budgets_stop_reaches_a_quiet_session(client_type: str) -> None:
    run = _Run(client_type)
    policy = create_policy("session", run.sid, CALL_TOKENS, block_at_pct=100)
    try:
        run.post("session_start")
        wait_for_state(run.sid, "active", PROCESSING_TIMEOUT_SECS)
        # The answer to the call that uses the budget up carries its stop
        # when the worker is done before ingestion looks for a directive. An
        # answer carries one, the oldest: this older one is what the call's
        # answer takes, so the stop comes after the session's last event and
        # only the gate's heartbeat can bring it.
        exec_sql(
            "INSERT INTO directives (session_id, flavor, action, reason, issued_by) "
            "VALUES (:'sid'::uuid, :'flavor', 'warn', 'older', 'policy_evaluator')",
            sid=run.sid,
            flavor=run.flavor,
        )
        answered = run.call()
        assert answered is not None
        assert answered["reason"] == "older"
        found: list[dict[str, Any]] = []

        def asked() -> bool:
            directive = post_heartbeat(run.sid)["directive"]
            if directive is not None:
                found.append(directive)
            return bool(found)

        wait_until(asked, timeout=PROCESSING_TIMEOUT_SECS, msg="the budget's stop")
        reason = found[0]["reason"]
        assert (found[0]["action"], reason) == ("shutdown", "token_budget_exceeded")
        run.stop(reason)
    finally:
        delete_policy(policy["id"])

    session, events = run.ended(6)
    assert (session["state"], session["tokens_used"]) == ("closed", 2 * CALL_TOKENS)
    assert [e["event_type"] for e in events] == [
        "session_start",
        "post_call",
        "directive_result",
        "policy_block",
        "post_call",
        "session_end",
    ]
    decision = events[3]["payload"]["policy_decision"]
    assert decision["decision"] == "block"
    assert decision["reason"].startswith("Token budget exceeded (server policy); ")
