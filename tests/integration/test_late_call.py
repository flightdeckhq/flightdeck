"""Integration tests for a call that is published after its session's end.

Codex CLI and Gemini CLI export their telemetry after their session-end
hook has run, so the last call of a run arrives after the end it
precedes. For these two clients the worker compares the dates of the two;
every other client's call after the end is left out, whatever its date.
Synthetic events go through the ingestion API to the live worker.
Requires the dev stack.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from .conftest import exec_sql, make_event, post_event, wait_until

# Room for the worker to process a handful of events on a loaded runner,
# a call's two redeliveries (after one and two seconds) included.
PROCESSING_TIMEOUT_SECS = 20.0


class _Run:
    """One synthetic session of a client, dated by that client's clock."""

    def __init__(self, client_type: str) -> None:
        self.client_type = client_type
        self.sid = str(uuid.uuid4())
        self.flavor = f"late-call-{uuid.uuid4().hex[:6]}"

    def post(self, event_type: str, ts: datetime, tokens: int | None = None) -> None:
        extra = {} if tokens is None else {"model": "gpt-5.5", "tokens_total": tokens}
        post_event(
            make_event(
                self.sid,
                self.flavor,
                event_type,
                agent_type="coding",
                client_type=self.client_type,
                agent_name=f"late-call/{self.flavor}",
                id=str(uuid.uuid4()),
                timestamp=ts.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                **extra,
            )
        )

    def row(self) -> str:
        return exec_sql(
            "SELECT state, tokens_used FROM sessions WHERE session_id = :'sid'::uuid",
            sid=self.sid,
        )

    def wait_for_calls(self, count: int) -> None:
        """Wait until ``count`` calls are stored: the worker stores a call's
        event after it has decided on its tokens."""
        wait_until(
            lambda: (
                exec_sql(
                    "SELECT COUNT(*) FROM events WHERE session_id = :'sid'::uuid "
                    "AND event_type = 'post_call'",
                    sid=self.sid,
                )
                == str(count)
            ),
            timeout=PROCESSING_TIMEOUT_SECS,
            msg=f"{count} calls of {self.client_type} session {self.sid}",
        )


# Ingestion refuses an event dated more than five minutes ahead, so the
# clock that runs ahead does so by less.
@pytest.mark.parametrize(
    "skew", [timedelta(0), timedelta(hours=-1), timedelta(minutes=4)]
)
@pytest.mark.parametrize("client_type", ["codex", "gemini_cli"])
def test_a_call_after_the_end_counts_by_its_date(
    client_type: str, skew: timedelta
) -> None:
    run = _Run(client_type)
    end = datetime.now(UTC) - timedelta(minutes=1) + skew
    run.post("session_start", end - timedelta(minutes=1))
    run.post("session_end", end)
    run.post("post_call", end + timedelta(seconds=1), tokens=100)
    run.post("post_call", end, tokens=5)
    run.post("post_call", end - timedelta(seconds=1), tokens=10)

    run.wait_for_calls(3)
    assert run.row() == "closed|15"


@pytest.mark.parametrize("client_type", ["codex", "gemini_cli"])
def test_a_call_waits_for_an_end_that_is_not_stored_yet(client_type: str) -> None:
    run = _Run(client_type)
    end = datetime.now(UTC) - timedelta(minutes=1)
    run.post("session_start", end - timedelta(minutes=1))
    wait_until(
        lambda: run.row() == "active|0",
        timeout=PROCESSING_TIMEOUT_SECS,
        msg=f"{client_type} session {run.sid} started",
    )
    # What a release that closed a row before it stored the end's event
    # could leave: the row is closed, the event is not there.
    exec_sql(
        "UPDATE sessions SET state = 'closed' WHERE session_id = :'sid'::uuid",
        sid=run.sid,
    )
    run.post("post_call", end - timedelta(seconds=1), tokens=10)
    run.post("session_end", end)

    run.wait_for_calls(1)
    assert run.row() == "closed|10"


@pytest.mark.parametrize("client_type", ["claude_code", "flightdeck_sensor"])
def test_another_clients_call_after_the_end_is_left_out(client_type: str) -> None:
    run = _Run(client_type)
    end = datetime.now(UTC) - timedelta(minutes=1)
    run.post("session_start", end - timedelta(minutes=1))
    run.post("session_end", end)
    run.post("post_call", end - timedelta(seconds=1), tokens=10)

    run.wait_for_calls(1)
    assert run.row() == "closed|0"
