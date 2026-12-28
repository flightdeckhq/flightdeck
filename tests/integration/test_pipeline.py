"""Integration tests for the full event pipeline.

These tests exercise the real stack: sensor → ingestion → NATS → workers → Postgres → API.
Requires `make dev` to be running.
"""

from __future__ import annotations

import uuid

from .conftest import (
    get_session,
    get_session_event_count,
    instant,
    make_event,
    post_event,
    post_heartbeat,
    session_exists_in_fleet,
    wait_for_session_in_fleet,
    wait_until,
)


def test_post_event_session_appears_in_fleet() -> None:
    """POST event → session appears in GET /v1/fleet within 3 seconds."""
    sid = str(uuid.uuid4())
    flavor = f"test-pipeline-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid, flavor, "session_start"))
    sess = wait_for_session_in_fleet(sid, timeout=5.0)
    assert sess is not None, (
        f"session {sid} did not appear in fleet after session_start"
    )
    assert sess["flavor"] == flavor, (
        f"expected flavor={flavor}, got {sess.get('flavor')}"
    )
    assert sess["state"] == "active", (
        f"expected state=active for new session {sid}, got {sess.get('state')}"
    )


def test_multiple_events_returned_in_order() -> None:
    """POST multiple events → GET /v1/sessions/:id returns them in chronological order."""
    sid = str(uuid.uuid4())
    flavor = f"test-order-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid, flavor, "session_start"))
    wait_until(
        lambda: session_exists_in_fleet(sid),
        timeout=10,
        msg=f"session {sid} did not appear after session_start",
    )

    post_event(make_event(sid, flavor, "post_call", tokens_total=100))
    wait_until(
        lambda: get_session_event_count(sid) >= 2,
        timeout=10,
        msg=f"second event not processed for session {sid}",
    )

    post_event(make_event(sid, flavor, "post_call", tokens_total=200))
    wait_until(
        lambda: get_session_event_count(sid) >= 3,
        timeout=10,
        msg=f"third event not processed for session {sid}",
    )

    detail = get_session(sid)
    events = detail.get("events", [])
    assert len(events) >= 3, (
        f"expected >= 3 events for session {sid}, got {len(events)}"
    )

    # Events should be in chronological order
    timestamps = [e["occurred_at"] for e in events]
    assert timestamps == sorted(timestamps, key=instant), (
        f"events not in chronological order: {timestamps}"
    )


def test_turn_id_is_stored_with_the_event() -> None:
    """turn_id comes back in the payload; an event sent without one has no key."""
    sid = str(uuid.uuid4())
    child = str(uuid.uuid4())
    flavor = f"test-turn-{uuid.uuid4().hex[:6]}"
    turn = str(uuid.uuid4())
    call_id, tool_id, bare_id, child_start_id = (str(uuid.uuid4()) for _ in range(4))

    post_event(make_event(sid, flavor, "session_start"))
    wait_for_session_in_fleet(sid, timeout=10)
    post_event(
        make_event(sid, flavor, "post_call", id=call_id, turn_id=turn, tokens_total=100)
    )
    post_event(
        make_event(
            sid,
            flavor,
            "tool_call",
            id=tool_id,
            tool_name="Agent",
            turn_id=turn,
            originating_event_id=call_id,
        )
    )
    post_event(make_event(sid, flavor, "post_call", id=bare_id, tokens_total=50))
    post_event(
        make_event(
            child,
            flavor,
            "session_start",
            id=child_start_id,
            parent_session_id=sid,
            agent_role="Explore",
            turn_id=turn,
            originating_event_id=tool_id,
        )
    )

    wait_until(
        lambda: get_session_event_count(sid) >= 4,
        timeout=10,
        msg=f"events not processed for session {sid}",
    )
    wait_until(
        lambda: session_exists_in_fleet(child) and get_session_event_count(child) >= 1,
        timeout=10,
        msg=f"start not processed for sub-agent session {child}",
    )

    events = {
        e["id"]: e.get("payload") or {}
        for run in (sid, child)
        for e in get_session(run)["events"]
    }
    assert events[call_id]["turn_id"] == turn
    assert events[tool_id]["turn_id"] == turn
    assert events[tool_id]["originating_event_id"] == call_id
    assert events[child_start_id]["turn_id"] == turn
    assert events[child_start_id]["originating_event_id"] == tool_id
    assert "turn_id" not in events[bare_id]


def test_heartbeat_updates_last_seen() -> None:
    """POST heartbeat → last_seen_at updates in the session detail response."""
    sid = str(uuid.uuid4())
    flavor = f"test-heartbeat-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid, flavor, "session_start"))
    wait_for_session_in_fleet(sid, timeout=5.0)

    initial = get_session(sid)["session"]
    initial_last_seen = initial.get("last_seen_at")
    assert initial_last_seen is not None, (
        f"session {sid} has no last_seen_at after session_start"
    )

    post_heartbeat(sid)

    def _last_seen_updated() -> bool:
        cur = get_session(sid)["session"].get("last_seen_at")
        return cur is not None and instant(cur) > instant(initial_last_seen)

    wait_until(
        _last_seen_updated,
        timeout=10,
        msg=f"last_seen_at did not update for session {sid} after heartbeat",
    )

    updated = get_session(sid)["session"]
    updated_last_seen = updated.get("last_seen_at")
    assert updated_last_seen is not None, (
        f"session {sid} detail missing last_seen_at after heartbeat"
    )
    assert instant(updated_last_seen) >= instant(initial_last_seen), (
        f"expected last_seen_at to increase after heartbeat, "
        f"initial={initial_last_seen}, updated={updated_last_seen}"
    )


# test_session_end_sets_closed -- removed.
# Exact duplicate of test_session_states.py::test_session_transitions_to_closed
# which already verifies session_end → state=closed AND ended_at is set.
