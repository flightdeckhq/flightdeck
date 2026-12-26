"""GET /v1/sessions/:id/turns on events posted over HTTP: the turn a
``turn_id`` names, the links ``originating_event_id`` makes, a sub-agent
that works in two turns, costs, paging by key, and that no captured text
travels with the rows.

Requires the dev stack (``make dev``).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from .conftest import (
    API_URL,
    auth_headers,
    get_session_event_count,
    make_event,
    post_event,
    session_exists_in_fleet,
    wait_until,
)

# Ingestion -> NATS -> worker for a dozen events on the dev stack.
LANDING_TIMEOUT_SECS = 15.0

# Every field below that can hold what a user typed or a tool was given
# holds this, so one search of an answer finds a leak.
MARKER = "captured-text-marker"

# A priced model, and tokens per call that tell the calls apart in a sum.
MODEL = "claude-sonnet-4-5"

# The second turn's id holds what a query string gives a meaning to.
FIRST = "turn-one"
SECOND = "a&b=100%#;+/two"

# What a source that is told a turn's figures sends when the turn ends.
TURN_FIGURES = {
    "outcome": "completed",
    "is_error": False,
    "duration_ms": 25000,
    "model_turns": 2,
    "cost_reported": 0.0125,
}


@dataclass
class Run:
    parent: str
    child: str
    ids: dict[str, str]


def _get(path: str) -> dict[str, Any]:
    req = urllib.request.Request(f"{API_URL}{path}", headers=auth_headers())
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())  # type: ignore[no-any-return]


def _turns(session_id: str, **params: Any) -> dict[str, Any]:
    query = urllib.parse.urlencode(params)
    return _get(f"/v1/sessions/{session_id}/turns?{query}")


def _refused(path: str, headers: dict[str, str] | None = None) -> int:
    req = urllib.request.Request(
        f"{API_URL}{path}", headers=auth_headers() if headers is None else headers
    )
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=10)
    return err.value.code


@pytest.fixture
def run() -> Run:
    """A run of two prompts. The first makes a call that starts a sub-agent;
    the second wakes that sub-agent, which has no second start."""
    parent, child = str(uuid.uuid4()), str(uuid.uuid4())
    flavor = f"test-run-turns-{uuid.uuid4().hex[:6]}"
    base = time.time() - 600
    ids: dict[str, str] = {}

    def send(
        name: str, session_id: str, event_type: str, sec: int, **extra: Any
    ) -> None:
        ids[name] = str(uuid.uuid4())
        post_event(
            make_event(
                session_id,
                flavor,
                event_type,
                id=ids[name],
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base + sec)),
                **extra,
            )
        )

    def call(
        name: str, session_id: str, sec: int, tokens: int, turn: str, **extra: Any
    ) -> None:
        send(
            name,
            session_id,
            "post_call",
            sec,
            turn_id=turn,
            model=MODEL,
            billing_mode="metered",
            tokens_input=tokens,
            tokens_output=0,
            tokens_total=tokens,
            latency_ms=1500,
            **extra,
        )

    as_child = {"parent_session_id": parent, "agent_role": "Explore"}
    send("start", parent, "session_start", 0)
    call("call 1", parent, 10, 1000, FIRST)
    send(
        "agent tool",
        parent,
        "tool_call",
        12,
        turn_id=FIRST,
        tool_name="Agent",
        originating_event_id=ids["call 1"],
        tool_input=json.dumps({"prompt": MARKER}),
    )
    send(
        "child start",
        child,
        "session_start",
        13,
        turn_id=FIRST,
        originating_event_id=ids["agent tool"],
        incoming_message={"body": MARKER},
        **as_child,
    )
    call("child call 1", child, 20, 100, FIRST, **as_child)
    send(
        "denied",
        parent,
        "session_signal",
        22,
        turn_id=FIRST,
        signal="permission_denied",
        signal_data={"tool_name": "Bash", "command": MARKER, "file_path": MARKER},
    )
    send(
        "error",
        parent,
        "llm_error",
        25,
        turn_id=FIRST,
        model=MODEL,
        error={
            "error_type": "rate_limit",
            "provider": "anthropic",
            "http_status": 429,
            "error_message": MARKER,
        },
    )
    send(
        "ended",
        parent,
        "session_signal",
        26,
        turn_id=FIRST,
        signal="turn_ended",
        signal_data={**TURN_FIGURES, "result": MARKER},
    )
    call("call 2", parent, 100, 2000, SECOND)
    call("child call 2", child, 110, 300, SECOND, **as_child)

    def landed(session_id: str, want: int) -> bool:
        return (
            session_exists_in_fleet(session_id)
            and get_session_event_count(session_id) >= want
        )

    for session_id, want in ((parent, 7), (child, 3)):
        wait_until(
            lambda s=session_id, n=want: landed(s, n),  # type: ignore[misc]
            timeout=LANDING_TIMEOUT_SECS,
            msg=f"the events of {session_id} never landed",
        )
    return Run(parent, child, ids)


def test_events_are_arranged_by_turn_and_link(run: Run) -> None:
    got = _turns(run.parent)
    assert got["session_id"] == run.parent
    assert [t["key"] for t in got["turns"]] == [f"turn:{SECOND}", f"turn:{FIRST}"]
    assert [t["number"] for t in got["turns"]] == [2, 1]
    assert (got["turn_count"], got["has_more"]) == (2, False)
    assert got["events_cut_before"] is None

    first = got["turns"][1]
    assert first["source"] == "reported"
    assert (first["model_calls"], first["tool_calls"], first["errors"]) == (1, 1, 1)
    nodes = {n["id"]: n for n in first["nodes"]}
    child_row = f"run:{run.child}:turn:{FIRST}"
    assert set(nodes) == {
        run.ids[name] for name in ("call 1", "agent tool", "denied", "error", "ended")
    } | {child_row}
    assert nodes[run.ids["call 1"]]["parent_id"] is None
    assert nodes[run.ids["call 1"]]["latency_ms"] == 1500
    assert nodes[run.ids["agent tool"]]["parent_id"] == run.ids["call 1"]
    assert nodes[child_row]["parent_id"] == run.ids["agent tool"]
    assert nodes[run.ids["denied"]]["signal_data"] == {"tool_name": "Bash"}
    assert nodes[run.ids["error"]]["error_type"] == "rate_limit"
    assert nodes[run.ids["ended"]]["signal_data"] == TURN_FIGURES


def test_a_sub_agent_is_counted_in_each_turn_it_worked_in(run: Run) -> None:
    second, first = _turns(run.parent)["turns"]
    price = second["totals"]["cost_usd"] / 2000
    assert price > 0
    for turn, own, sub, continued in (
        (first, 1000, 100, False),
        (second, 2000, 300, True),
    ):
        (row,) = [n for n in turn["nodes"] if n["kind"] == "run"]
        assert turn["totals"]["tokens_total"] == own
        assert turn["sub_agent_totals"]["tokens_total"] == sub
        assert turn["sub_agent_totals"] == row["run"]["totals"]
        assert turn["totals"]["cost_usd"] == pytest.approx(own * price)
        assert turn["sub_agent_totals"]["cost_usd"] == pytest.approx(sub * price)
        assert row["run"]["continued"] is continued
        assert row["run"]["agent_role"] == "Explore"

        # The row's key opens that turn, and no other, of the sub-agent.
        own_turn = _turns(run.child, turn=row["run"]["turn_key"])["turns"]
        assert [t["key"] for t in own_turn] == [turn["key"]]
        assert own_turn[0]["totals"]["tokens_total"] == sub


def test_turns_page_and_open_by_key(run: Run) -> None:
    page = _turns(run.parent, limit=1)
    assert [t["key"] for t in page["turns"]] == [f"turn:{SECOND}"]
    assert page["has_more"] is True
    older = _turns(run.parent, limit=1, before=page["turns"][0]["key"])
    assert [t["key"] for t in older["turns"]] == [f"turn:{FIRST}"]
    assert older["has_more"] is False
    one = _turns(run.parent, turn=f"turn:{SECOND}")
    assert one["turns"] == page["turns"]


def test_no_captured_text_travels_with_the_turns(run: Run) -> None:
    # The marker was stored, so its absence below says something.
    assert MARKER in json.dumps(_get(f"/v1/sessions/{run.parent}"))
    for session_id in (run.parent, run.child):
        assert MARKER not in json.dumps(_turns(session_id))


def test_refusals(run: Run) -> None:
    path = f"/v1/sessions/{run.parent}/turns"
    assert _refused("/v1/sessions/not-a-uuid/turns") == 400
    assert _refused(f"{path}?limit=51") == 400
    assert _refused(f"{path}?turn=none&before=none") == 400
    assert _refused(f"{path}?turn=turn:no-such-turn") == 400
    # Not encoded, the key does not decode; it must not read as "no key".
    assert _refused(f"{path}?turn=turn:100%") == 400
    assert _refused(f"/v1/sessions/{uuid.uuid4()}/turns") == 404
    assert _refused(path, headers={}) == 401
