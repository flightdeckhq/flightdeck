"""Integration tests for the kill switch and directive delivery pipeline.

Tests the full flow: dashboard POST /v1/directives → Postgres → ingestion
delivers in response envelope → session transitions to closed.
Requires `make dev` to be running.
"""

from __future__ import annotations

import json
import time
import urllib.error
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from .conftest import (
    create_policy,
    delete_policy,
    directive_has_delivered_at,
    exec_sql,
    get_session_detail,
    make_event,
    post_directive,
    post_event,
    post_heartbeat,
    session_exists_in_fleet,
    wait_until,
    worker_log_lines,
)


def test_single_agent_kill() -> None:
    """POST /v1/directives with session_id → directive delivered → session closed."""
    sid = str(uuid.uuid4())
    flavor = f"killswitch-single-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid, flavor, "session_start"))
    wait_until(
        lambda: session_exists_in_fleet(sid),
        timeout=10,
        msg=f"session {sid} did not appear in fleet after session_start",
    )

    # Issue shutdown directive via API
    directive = post_directive(
        action="shutdown",
        session_id=sid,
        reason="test_kill",
    )
    assert directive.get("id") is not None, (
        f"directive POST did not return id: {directive}"
    )

    # Post event via ingestion to trigger directive delivery
    envelope = post_event(make_event(sid, flavor, "post_call", tokens_total=10))
    assert envelope.get("directive") is not None, (
        f"directive missing from response envelope for session {sid}: {envelope}"
    )
    assert envelope["directive"]["action"] == "shutdown", (
        f"expected action=shutdown, got {envelope['directive'].get('action')}"
    )

    # Verify directive was marked delivered in DB
    directive_id = directive["id"]
    wait_until(
        lambda: directive_has_delivered_at(directive_id),
        timeout=5,
        msg=f"directive {directive_id} not marked delivered after pickup",
    )


def test_fleet_wide_kill() -> None:
    """POST /v1/directives with flavor → all sessions of that flavor receive shutdown."""
    sid_a = str(uuid.uuid4())
    sid_b = str(uuid.uuid4())
    flavor = f"killswitch-fleet-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid_a, flavor, "session_start"))
    post_event(make_event(sid_b, flavor, "session_start"))
    wait_until(
        lambda: session_exists_in_fleet(sid_a) and session_exists_in_fleet(sid_b),
        timeout=10,
        msg=f"sessions {sid_a} and {sid_b} did not appear in fleet",
    )

    # Issue fleet-wide shutdown
    directive = post_directive(
        action="shutdown_flavor",
        flavor=flavor,
        reason="test_fleet_kill",
    )
    assert directive.get("id") is not None, (
        f"fleet directive POST did not return id: {directive}"
    )

    # Post events for both sessions to trigger delivery
    envelope_a = post_event(make_event(sid_a, flavor, "post_call", tokens_total=10))
    envelope_b = post_event(make_event(sid_b, flavor, "post_call", tokens_total=10))

    assert envelope_a.get("directive") is not None, (
        f"session A ({sid_a}) did not receive directive: {envelope_a}"
    )
    assert envelope_b.get("directive") is not None, (
        f"session B ({sid_b}) did not receive directive: {envelope_b}"
    )


def test_a_sessions_directive_never_reaches_another_session_of_its_flavor() -> None:
    """A shutdown addressed to session A is delivered to A only, even
    when another session of the same flavor asks first and the row
    names the flavor too."""
    sid_a = str(uuid.uuid4())
    sid_b = str(uuid.uuid4())
    flavor = f"killswitch-scoped-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid_a, flavor, "session_start"))
    post_event(make_event(sid_b, flavor, "session_start"))
    wait_until(
        lambda: session_exists_in_fleet(sid_a) and session_exists_in_fleet(sid_b),
        timeout=10,
        msg=f"sessions {sid_a} and {sid_b} did not appear in fleet",
    )

    # The worker's token-budget shutdown names the session and its
    # flavor (workers/internal/processor/policy.go).
    exec_sql(
        "INSERT INTO directives (session_id, flavor, action, reason, issued_by) "
        "VALUES (:'sid'::uuid, :'flavor', 'shutdown', 'test_scoped', 'policy_evaluator')",
        sid=sid_a,
        flavor=flavor,
    )

    envelope_b = post_event(make_event(sid_b, flavor, "post_call", tokens_total=10))
    assert envelope_b.get("directive") is None, (
        f"session B ({sid_b}) took session A's directive: {envelope_b}"
    )
    envelope_a = post_event(make_event(sid_a, flavor, "post_call", tokens_total=10))
    assert (envelope_a.get("directive") or {}).get("reason") == "test_scoped", (
        f"session A ({sid_a}) did not receive its directive: {envelope_a}"
    )


def test_directive_delivered_exactly_once() -> None:
    """Directive appears in first response envelope but not in subsequent ones."""
    sid = str(uuid.uuid4())
    flavor = f"killswitch-once-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid, flavor, "session_start"))
    wait_until(
        lambda: session_exists_in_fleet(sid),
        timeout=10,
        msg=f"session {sid} did not appear in fleet",
    )

    post_directive(action="shutdown", session_id=sid, reason="test_once")

    # First event should receive the directive
    first_envelope = post_event(make_event(sid, flavor, "post_call", tokens_total=5))
    assert first_envelope.get("directive") is not None, (
        f"directive missing from first response for session {sid}"
    )

    # Second event should NOT receive the directive (already delivered)
    second_envelope = post_event(make_event(sid, flavor, "post_call", tokens_total=5))
    assert second_envelope.get("directive") is None, (
        f"directive re-delivered in second response: {second_envelope.get('directive')}"
    )


# test_directive_not_redelivered_after_acknowledged -- removed as a
# duplicate. Subset of test_directive_delivered_exactly_once
# (which already verifies the second envelope is null) plus
# test_single_agent_kill (which already verifies delivered_at via
# directive_has_delivered_at). No unique coverage was being added.


def _tree(flavor: str) -> tuple[str, str, str]:
    """Start a root, its sub-agent and that one's sub-agent; return their ids."""
    root, child, grandchild = (str(uuid.uuid4()) for _ in range(3))
    post_event(make_event(root, flavor, "session_start"))
    post_event(
        make_event(
            child,
            flavor,
            "session_start",
            agent_role="researcher",
            parent_session_id=root,
        )
    )
    post_event(
        make_event(
            grandchild,
            flavor,
            "session_start",
            agent_role="reader",
            parent_session_id=child,
        )
    )
    wait_until(
        lambda: all(session_exists_in_fleet(s) for s in (root, child, grandchild)),
        timeout=10,
        msg=f"the tree under {root} did not appear in fleet",
    )
    return root, child, grandchild


def test_a_roots_stop_arrives_on_a_sub_agents_event_that_asks_for_it() -> None:
    """A Stop on the root reaches the client on a child's event, and on a
    grandchild's, when the event lists the root; the response names the
    root, and the child's own later directive comes on the next event."""
    flavor = f"killswitch-ancestor-{uuid.uuid4().hex[:6]}"
    root, child, grandchild = _tree(flavor)

    post_directive(action="shutdown", session_id=root, reason="stop_root_1")
    post_directive(action="shutdown", session_id=child, reason="stop_child")

    def child_call() -> dict[str, Any]:
        return post_event(
            make_event(
                child,
                flavor,
                "post_call",
                tokens_total=10,
                agent_role="researcher",
                parent_session_id=root,
                directive_session_ids=[root],
            )
        )

    first, second, third = child_call(), child_call(), child_call()
    assert (first["directive"]["session_id"], first["directive"]["reason"]) == (
        root,
        "stop_root_1",
    )
    assert (second["directive"]["session_id"], second["directive"]["reason"]) == (
        child,
        "stop_child",
    )
    assert third["directive"] is None
    assert third["features"] == ["child_directives"]

    post_directive(action="shutdown", session_id=root, reason="stop_root_2")
    envelope = post_event(
        make_event(
            grandchild,
            flavor,
            "post_call",
            tokens_total=10,
            agent_role="reader",
            parent_session_id=child,
            directive_session_ids=[child, root],
        )
    )
    assert envelope["directive"]["session_id"] == root
    assert envelope["directive"]["reason"] == "stop_root_2"
    assert post_event(make_event(root, flavor, "post_call"))["directive"] is None


def test_a_sub_agents_budget_stop_arrives_on_the_runs_heartbeat() -> None:
    """The worker writes the stop of a budget a sub-agent used up to the
    sub-agent's session. The root's plain heartbeat does not carry it; one
    with include_sub_agents does, once and naming the sub-agent."""
    flavor = f"killswitch-run-{uuid.uuid4().hex[:6]}"
    root, _, grandchild = _tree(flavor)
    # Ingestion looks for a directive after it has published the event, so a
    # worker that is done by then has its stop delivered in the answer to
    # the very call that used the budget up. An answer carries one directive,
    # the oldest: this older one is what the call's answer takes, and the
    # stop stays pending however quick the worker is.
    exec_sql(
        "INSERT INTO directives (session_id, flavor, action, reason, issued_by) "
        "VALUES (:'sid'::uuid, :'flavor', 'warn', 'older', 'policy_evaluator')",
        sid=grandchild,
        flavor=flavor,
    )
    policy = create_policy("session", grandchild, 100, block_at_pct=100)
    try:
        answer = post_event(
            make_event(
                grandchild,
                flavor,
                "post_call",
                tokens_total=250,
                agent_role="reader",
            )
        )
        assert answer["directive"]["reason"] == "older"
        wait_until(
            lambda: _has_pending_stop(grandchild),
            timeout=10,
            msg=f"no budget stop is pending for {grandchild}",
        )
    finally:
        delete_policy(policy["id"])

    assert post_heartbeat(root)["directive"] is None
    assert post_heartbeat(root, include_sub_agents=False)["directive"] is None
    delivered = post_heartbeat(root, include_sub_agents=True)["directive"]
    assert (delivered["session_id"], delivered["action"], delivered["reason"]) == (
        grandchild,
        "shutdown",
        "token_budget_exceeded",
    )
    assert post_heartbeat(root, include_sub_agents=True)["directive"] is None


def test_an_ended_sub_agents_stop_does_not_reach_the_run() -> None:
    """A stop still pending for a sub-agent when it ends is not handed to
    the run, while its open sub-agent's is."""
    flavor = f"killswitch-ended-{uuid.uuid4().hex[:6]}"
    root, child, grandchild = _tree(flavor)
    # Written after the end, as the worker writes one it was still
    # working out: an event of the child would take an earlier one.
    post_event(make_event(child, flavor, "session_end", agent_role="researcher"))
    wait_until(
        lambda: get_session_detail(child)["session"]["state"] == "closed",
        timeout=10,
        msg=f"{child} did not close",
    )
    exec_sql(
        "INSERT INTO directives (session_id, flavor, action, reason, issued_by) "
        "VALUES (:'sid'::uuid, :'flavor', 'shutdown', 'too_late', 'policy_evaluator')",
        sid=child,
        flavor=flavor,
    )
    assert _has_pending_stop(child)
    assert post_heartbeat(root, include_sub_agents=True)["directive"] is None

    post_directive(action="shutdown", session_id=grandchild, reason="still_open")
    delivered = post_heartbeat(root, include_sub_agents=True)["directive"]
    assert (delivered["session_id"], delivered["reason"]) == (grandchild, "still_open")
    assert _has_pending_stop(child)


def test_an_expired_stop_is_neither_delivered_nor_pending() -> None:
    """A stop the session did not ask for within seven days has ended: no
    event and no heartbeat brings it, and the session no longer waits for
    one. The next stop works as the first would have."""
    sid = str(uuid.uuid4())
    flavor = f"killswitch-expired-{uuid.uuid4().hex[:6]}"
    post_event(make_event(sid, flavor, "session_start"))
    wait_until(
        lambda: session_exists_in_fleet(sid),
        timeout=10,
        msg=f"session {sid} did not appear in fleet",
    )

    def issued(ago: timedelta) -> str:
        directive = post_directive(action="shutdown", session_id=sid, reason="old")
        exec_sql(
            "UPDATE directives SET issued_at = :'at'::timestamptz WHERE id = :'id'::uuid",
            at=(datetime.now(UTC) - ago).isoformat(),
            id=directive["id"],
        )
        return directive["id"]

    week = timedelta(days=7)
    expired = issued(week + timedelta(minutes=5))
    assert not _has_pending_stop(sid)
    assert post_event(make_event(sid, flavor, "pre_call"))["directive"] is None
    assert post_heartbeat(sid)["directive"] is None
    assert post_heartbeat(sid, include_sub_agents=True)["directive"] is None
    assert not directive_has_delivered_at(expired)

    younger = issued(week - timedelta(minutes=5))
    assert _has_pending_stop(sid)
    assert post_heartbeat(sid)["directive"]["id"] == younger
    assert not _has_pending_stop(sid)


def test_a_heartbeat_without_a_timestamp_leaves_no_warning() -> None:
    """A heartbeat is the session's id and no more, as every client sends
    it. It is stored, and the worker has nothing to say about it."""
    sid = str(uuid.uuid4())
    flavor = f"killswitch-heartbeat-{uuid.uuid4().hex[:6]}"
    started = time.time()
    post_event(make_event(sid, flavor, "session_start"))
    wait_until(
        lambda: session_exists_in_fleet(sid),
        timeout=10,
        msg=f"session {sid} did not appear in fleet",
    )
    post_heartbeat(sid)
    wait_until(
        lambda: (
            "heartbeat" in [e["event_type"] for e in get_session_detail(sid)["events"]]
        ),
        timeout=10,
        msg=f"the heartbeat of {sid} was not stored",
    )
    assert not worker_log_lines("not RFC3339", "event_type=heartbeat", since=started)


@pytest.mark.parametrize("value", ["true", 1, [True], {}])
def test_a_heartbeat_with_a_bad_include_sub_agents_is_refused(value: Any) -> None:
    """Not a boolean: 400, and the answer names the field."""
    sid = str(uuid.uuid4())
    with pytest.raises(urllib.error.HTTPError) as refused:
        post_heartbeat(sid, include_sub_agents=value)
    assert refused.value.code == 400
    assert "include_sub_agents" in refused.value.read().decode()


def _has_pending_stop(session_id: str) -> bool:
    detail = get_session_detail(session_id)
    return bool(detail["session"]["has_pending_directive"])


_RECORDED = json.loads(
    (
        Path(__file__).parents[1] / "fixtures" / "directives_clients_0_11.json"
    ).read_text()
)["clients"]


@pytest.mark.parametrize("client", _RECORDED, ids=lambda c: c["client"])
def test_a_0_11_clients_run_still_receives_the_roots_stop(
    client: dict[str, Any],
) -> None:
    """The recorded requests of the 0.11.0 sensor and Claude Code plugin,
    replayed as sent but for their ids and dates: a Stop issued on the
    root before the sub-agent's events is on none of their responses, and
    on the response to the root's own next request."""
    text = json.dumps(client["requests"])
    root, child = str(uuid.uuid4()), str(uuid.uuid4())
    text = text.replace(client["root"], root).replace(client["child"], child)
    requests = json.loads(text)
    stop: dict[str, Any] | None = None
    envelopes = []
    for request in requests:
        body = request["body"]
        if stop is None and body["session_id"] == child:
            wait_until(
                lambda: session_exists_in_fleet(root),
                timeout=10,
                msg=f"session {root} did not appear in fleet",
            )
            stop = post_directive(
                action="shutdown", session_id=root, reason="stop_the_run"
            )
        if request["path"] == "/v1/heartbeat":
            envelopes.append(post_heartbeat(body["session_id"]))
            continue
        if "id" in body:
            body["id"] = str(uuid.uuid4())
        body["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        envelopes.append(post_event(body))
    post_event(make_event(root, requests[0]["body"]["flavor"], "session_end"))

    assert stop is not None, "the recording holds no sub-agent event"
    assert [e.get("directive") for e in envelopes[:-1]] == [None] * (len(envelopes) - 1)
    delivered = envelopes[-1]["directive"]
    assert (delivered["id"], delivered["action"]) == (stop["id"], "shutdown")
