"""Integration tests for a session context that two sources write.

Flightdeck's hooks and the agent's own telemetry each know a part of a
Codex CLI or Gemini CLI session. The worker merges their contexts key by
key; every other client's context is written once. Synthetic events go
through the ingestion API to the live worker. Requires the dev stack.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from .conftest import (
    exec_sql,
    get_session_detail,
    make_event,
    post_event,
    wait_until,
)

# Room for the worker to process a handful of events on a loaded runner.
PROCESSING_TIMEOUT_SECS = 15.0

HOOKS = {
    "telemetry": "otlp+hooks",
    "working_dir": "/repo",
    "supports_directives": True,
}
RECORDS = {
    "telemetry": "otlp",
    "working_dir": "/elsewhere",
    "supports_directives": False,
    "agent_version": "1.0",
}
MERGED = {**RECORDS, **HOOKS}


class _Run:
    def __init__(self, client_type: str) -> None:
        self.client_type = client_type
        self.sid = str(uuid.uuid4())
        self.flavor = f"two-sources-{uuid.uuid4().hex[:6]}"

    def post(self, event_type: str, context: dict[str, Any] | None = None) -> None:
        extra = {} if context is None else {"context": context}
        post_event(
            make_event(
                self.sid,
                self.flavor,
                event_type,
                agent_type="coding",
                client_type=self.client_type,
                agent_name=f"two-sources/{self.flavor}",
                id=str(uuid.uuid4()),
                **extra,
            )
        )

    def wait_for_events(self, count: int) -> dict[str, Any]:
        """The session once ``count`` events are stored, each after its
        effect on the session's row."""
        wait_until(
            lambda: (
                exec_sql(
                    "SELECT COUNT(*) FROM events WHERE session_id = :'sid'::uuid",
                    sid=self.sid,
                )
                == str(count)
            ),
            timeout=PROCESSING_TIMEOUT_SECS,
            msg=f"{count} events of {self.client_type} session {self.sid}",
        )
        session: dict[str, Any] = get_session_detail(self.sid)["session"]
        return session


@pytest.mark.parametrize("hooks_first", [True, False])
@pytest.mark.parametrize("client_type", ["codex", "gemini_cli"])
def test_the_hooks_start_wins_in_either_order(
    client_type: str, hooks_first: bool
) -> None:
    run = _Run(client_type)
    for context in (HOOKS, RECORDS) if hooks_first else (RECORDS, HOOKS):
        run.post("session_start", context)
    assert run.wait_for_events(2)["context"] == MERGED


@pytest.mark.parametrize("client_type", ["codex", "gemini_cli"])
def test_a_record_after_the_end_fills_only_missing_keys(client_type: str) -> None:
    run = _Run(client_type)
    run.post("session_start", HOOKS)
    run.post("session_end")
    run.post("pre_call", RECORDS)
    session = run.wait_for_events(3)
    assert session["state"] == "closed"
    assert session["context"] == MERGED


@pytest.mark.parametrize("client_type", ["claude_code", "flightdeck_sensor"])
def test_another_clients_context_is_written_once(client_type: str) -> None:
    run = _Run(client_type)
    run.post("session_start", {"working_dir": "/first"})
    run.post("pre_call", RECORDS)
    run.post("session_start", HOOKS)
    assert run.wait_for_events(3)["context"] == {"working_dir": "/first"}
