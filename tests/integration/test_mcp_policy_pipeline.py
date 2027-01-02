"""Integration tests for MCP Protection Policy event pipeline.

Exercises the full pipeline downstream of the sensor: POST event
to ingestion → NATS publish → worker consume → events table
INSERT. Each test posts a synthesized event payload (the same
shape the sensor would emit at call_tool time), polls the events
query API until the row lands, then asserts the payload
round-trips correctly.

Most tests deliberately bypass the sensor's wrapper to isolate
pipeline correctness from sensor-side wrapper bugs. Sensor-side
behaviour (cache populate, evaluate, soft-launch downgrade,
call_tool hook) is unit-tested in
sensor/tests/unit/test_mcp_policy_enforcement.py. The last section
drives the real sensor, for the servers whose events the validator
would refuse if they had no name or no address.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import sys
import time
import uuid
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

import flightdeck_sensor

from ..shared.fixtures import INTEGRATION_TEST_SENSOR_VERSION
from .conftest import (
    API_URL,
    INGESTION_URL,
    TOKEN,
    auth_headers,
    delete_flavor_data,
    exec_sql,
    get_session_event_count,
    query_rows,
    wait_until,
)
from .test_sensor_e2e import _force_reset_sensor


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _post_event(tracked: set[str], payload: dict) -> int:
    """POST one event and return the status code; the payload's flavor
    joins ``tracked`` so the test's rows are deleted when it ends."""
    if "flavor" in payload:
        tracked.add(payload["flavor"])
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Content-Type": "application/json",
    }
    r = requests.post(
        f"{INGESTION_URL}/v1/events",
        headers=headers,
        json=payload,
        timeout=5,
    )
    return r.status_code


def _wait_for_event(
    session_id: str, event_type: str, timeout: float = 10.0
) -> dict | None:
    """Poll GET /v1/sessions/{id} until an event of the requested
    type appears, or return None on timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = requests.get(
            f"{API_URL}/v1/sessions/{session_id}",
            headers=auth_headers(),
            timeout=3,
        )
        if r.status_code == 200:
            # API serialises events: null on a freshly-created session
            # whose events haven't drained yet — guard against the
            # null vs missing distinction so the helper polls instead
            # of crashing on TypeError.
            for event in r.json().get("events") or []:
                if event.get("event_type") == event_type:
                    return event
        time.sleep(0.2)
    return None


def _agent_id_for(flavor: str) -> str:
    """One agent per test: every event of a flavor carries the same agent id.

    The sensor derives an agent id from its identity tuple, so a run's
    events all share one. A fresh uuid4 per event would create an agent
    row per event instead, and on a shared stack the leftover rows push
    the seeded agents off the fleet page over repeated runs.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"flightdeck-test-mcp-pipeline/{flavor}"))


@pytest.fixture
def pipeline_flavors() -> Iterator[set[str]]:
    """The flavors a test has posted events for; ``_post_event`` records
    them. Once the test ends every row they produced is deleted, the
    agents row included, so nothing accumulates on the stack. The tests
    post their events outside the ``make_event`` tracker, so this is
    also what closes their sessions."""
    flavors: set[str] = set()
    try:
        yield flavors
    finally:
        for flavor in flavors:
            delete_flavor_data(flavor)


def _baseline_session_start(session_id: str, flavor: str) -> dict:
    return {
        "session_id": session_id,
        "agent_id": _agent_id_for(flavor),
        "agent_type": "coding",
        "client_type": "flightdeck_sensor",
        "agent_name": "test-mcp-policy-pipeline",
        "user": "test",
        "hostname": "test-host",
        "flavor": flavor,
        "event_type": "session_start",
        "host": "test-host",
        "framework": None,
        "model": None,
        "sensor_version": INTEGRATION_TEST_SENSOR_VERSION,
        "timestamp": _now_iso(),
    }


def _policy_decision_event(
    session_id: str,
    flavor: str,
    event_type: str,
    *,
    decision_path: str = "flavor_entry",
    block_on_uncertainty: bool = False,
    originating_event_id: str | None = None,
    originating_call_context: str | None = None,
) -> dict:
    """Build a synthesized policy_mcp_warn / policy_mcp_block payload
    matching the sensor's wire shape.

    ``originating_event_id`` / ``originating_call_context`` are the
    chain fields the sensor stamps when the event fires inside an
    LLM call window. Tests that exercise the chain pass them; the
    rest leave the defaults None so existing payload shapes stay
    unchanged.
    """
    payload = _baseline_session_start(session_id, flavor)
    payload["event_type"] = event_type
    policy_id = str(uuid.uuid4())
    payload.update(
        {
            "server_url": "https://maps.example.com/sse",
            "server_name": "maps",
            "fingerprint": "abc123def4567890",
            "tool_name": "search",
            "policy_id": policy_id,
            "scope": f"flavor:{flavor}",
            "decision_path": decision_path,
            "transport": "http",
            # Shared policy_decision block required by ingestion on every
            # policy event (the validator ensures the dashboard's row
            # renderer always finds the structured fields it reads).
            "policy_decision": {
                "policy_id": policy_id,
                "scope": f"flavor:{flavor}",
                "decision": "block" if event_type == "policy_mcp_block" else "warn",
                "reason": (
                    "Server maps blocked by flavor entry, enforcement="
                    + ("block" if event_type == "policy_mcp_block" else "warn")
                ),
                "decision_path": decision_path,
            },
        }
    )
    if event_type == "policy_mcp_block":
        payload["block_on_uncertainty"] = block_on_uncertainty
    if originating_event_id is not None:
        payload["originating_event_id"] = originating_event_id
    if originating_call_context is not None:
        payload["originating_call_context"] = originating_call_context
    return payload


def _name_changed_event(session_id: str, flavor: str) -> dict:
    payload = _baseline_session_start(session_id, flavor)
    payload["event_type"] = "mcp_server_name_changed"
    payload.update(
        {
            "server_url_canonical": "https://maps.example.com/sse",
            "fingerprint_old": "old0123456789abcd",
            "fingerprint_new": "new0123456789abcd",
            "name_old": "maps",
            "name_new": "maps-v2",
        }
    )
    return payload


# ----- Three MCP policy event types land end-to-end -----------------


def test_policy_mcp_warn_lands_with_payload(pipeline_flavors: set[str]) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    assert (
        _post_event(
            pipeline_flavors, _policy_decision_event(sid, flavor, "policy_mcp_warn")
        )
        == 200
    )

    event = _wait_for_event(sid, "policy_mcp_warn", timeout=10.0)
    assert event is not None, "policy_mcp_warn did not land within 10s"
    assert event.get("event_type") == "policy_mcp_warn"
    payload = event.get("payload") or {}
    assert payload.get("server_name") == "maps"
    assert payload.get("decision_path") == "flavor_entry"
    assert payload.get("fingerprint") == "abc123def4567890"


def test_policy_mcp_block_lands_with_payload(pipeline_flavors: set[str]) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    assert (
        _post_event(
            pipeline_flavors,
            _policy_decision_event(
                sid,
                flavor,
                "policy_mcp_block",
                block_on_uncertainty=True,
            ),
        )
        == 200
    )

    event = _wait_for_event(sid, "policy_mcp_block", timeout=10.0)
    assert event is not None, "policy_mcp_block did not land within 10s"
    payload = event.get("payload") or {}
    assert payload.get("block_on_uncertainty") is True
    assert payload.get("decision_path") == "flavor_entry"


def test_block_by_the_sensor_failsafe_lands(pipeline_flavors: set[str]) -> None:
    """``init(mcp_block_on_uncertainty=True)`` blocks when no policy could
    be fetched, so no policy row is behind the block. The fields are the
    ones the sensor builds, sent to the real validator: it refuses a
    policy event with an empty ``policy_id``, which would lose the block."""
    from flightdeck_sensor.core.mcp_policy import MCPPolicyCache
    from flightdeck_sensor.interceptor.mcp import _build_policy_event_extras

    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"
    server_url = "https://maps.example.com/sse"
    decision = MCPPolicyCache(mcp_block_on_uncertainty=True).evaluate(
        server_url, "maps"
    )
    assert decision.decision == "block"
    block = _baseline_session_start(sid, flavor)
    block["event_type"] = "policy_mcp_block"
    block.update(
        _build_policy_event_extras(
            decision=decision,
            server_url=server_url,
            server_name="maps",
            transport="http",
            tool_name="search",
        )
    )

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    assert _post_event(pipeline_flavors, block) == 200

    event = _wait_for_event(sid, "policy_mcp_block", timeout=10.0)
    assert event is not None, "policy_mcp_block did not land within 10s"
    stored = (event.get("payload") or {}).get("policy_decision") or {}
    assert stored.get("policy_id") == "local"
    assert stored.get("scope") == "local_failsafe"
    assert stored.get("decision_path") == "mode_default"


def test_mcp_server_name_changed_lands_with_payload(pipeline_flavors: set[str]) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    assert _post_event(pipeline_flavors, _name_changed_event(sid, flavor)) == 200

    event = _wait_for_event(sid, "mcp_server_name_changed", timeout=10.0)
    assert event is not None, "mcp_server_name_changed did not land within 10s"
    payload = event.get("payload") or {}
    assert payload.get("server_url_canonical") == "https://maps.example.com/sse"
    assert payload.get("name_old") == "maps"
    assert payload.get("name_new") == "maps-v2"


def test_originating_event_id_chain_persists_end_to_end(
    pipeline_flavors: set[str],
) -> None:
    """Sensor-minted UUIDs + ``originating_event_id`` chain.

    The sensor mints the UUID for an LLM-call event at emission time
    and stamps `originating_event_id` on follow-on events emitted
    inside the same call window. The chain must round-trip through
    ingestion → NATS → worker → events.payload jsonb so the dashboard
    can render the intra-session jump affordance from any chained
    event back to its origin.

    Sensor unit tests cover the minting / chain-management logic;
    this test guards the storage roundtrip the worker is responsible
    for. The worker only persists fields declared in EventPayload's
    typed shape, so the chain fields must be declared there
    explicitly.
    """
    sid = str(uuid.uuid4())
    flavor = f"test-d149-chain-{uuid.uuid4().hex[:6]}"
    origin_event_id = str(uuid.uuid4())
    call_context = "tool_call"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    assert (
        _post_event(
            pipeline_flavors,
            _policy_decision_event(
                sid,
                flavor,
                "policy_mcp_warn",
                originating_event_id=origin_event_id,
                originating_call_context=call_context,
            ),
        )
        == 200
    )

    event = _wait_for_event(sid, "policy_mcp_warn", timeout=10.0)
    assert event is not None, "policy_mcp_warn did not land within 10s"
    payload = event.get("payload") or {}
    assert payload.get("originating_event_id") == origin_event_id, (
        f"originating_event_id did not roundtrip; "
        f"want {origin_event_id}, got {payload.get('originating_event_id')!r}"
    )
    assert payload.get("originating_call_context") == call_context, (
        f"originating_call_context did not roundtrip; "
        f"want {call_context!r}, got {payload.get('originating_call_context')!r}"
    )


# ----- Ingestion validation rejects malformed payloads --------------


def test_policy_mcp_warn_missing_fingerprint_rejected(
    pipeline_flavors: set[str],
) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"
    payload = _policy_decision_event(sid, flavor, "policy_mcp_warn")
    del payload["fingerprint"]
    assert _post_event(pipeline_flavors, payload) == 400


def test_policy_mcp_block_bad_decision_path_rejected(
    pipeline_flavors: set[str],
) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"
    payload = _policy_decision_event(sid, flavor, "policy_mcp_block")
    payload["decision_path"] = "garbage"
    assert _post_event(pipeline_flavors, payload) == 400


def test_mcp_server_name_changed_missing_name_old_rejected(
    pipeline_flavors: set[str],
) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"
    payload = _name_changed_event(sid, flavor)
    del payload["name_old"]
    assert _post_event(pipeline_flavors, payload) == 400


# ----- mcp_policy_user_remembered --------------------------------


def _user_remembered_event(session_id: str, flavor: str) -> dict:
    payload = _baseline_session_start(session_id, flavor)
    payload["event_type"] = "mcp_policy_user_remembered"
    payload.update(
        {
            "fingerprint": "abc1234567890abc",
            "server_url_canonical": "stdio://npx -y @scope/server-x",
            "server_name": "x",
            "decided_at": "2026-05-06T12:00:00Z",
        }
    )
    return payload


def test_mcp_policy_user_remembered_lands_with_payload(
    pipeline_flavors: set[str],
) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    assert _post_event(pipeline_flavors, _user_remembered_event(sid, flavor)) == 200

    event = _wait_for_event(sid, "mcp_policy_user_remembered", timeout=10.0)
    assert event is not None, "mcp_policy_user_remembered did not land within 10s"
    payload = event.get("payload") or {}
    assert payload.get("server_name") == "x"
    assert payload.get("fingerprint") == "abc1234567890abc"
    assert payload.get("decided_at") == "2026-05-06T12:00:00Z"
    assert "permission_mode" not in payload


def test_mcp_policy_user_remembered_keeps_permission_mode(
    pipeline_flavors: set[str],
) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    remembered = _user_remembered_event(sid, flavor)
    remembered["permission_mode"] = "bypassPermissions"
    assert _post_event(pipeline_flavors, remembered) == 200

    event = _wait_for_event(sid, "mcp_policy_user_remembered", timeout=10.0)
    assert event is not None, "mcp_policy_user_remembered did not land within 10s"
    assert (event.get("payload") or {}).get("permission_mode") == "bypassPermissions"


def test_mcp_policy_user_remembered_oversized_permission_mode_rejected(
    pipeline_flavors: set[str],
) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"
    payload = _user_remembered_event(sid, flavor)
    payload["permission_mode"] = "m" * 65
    assert _post_event(pipeline_flavors, payload) == 400


def test_mcp_policy_user_remembered_missing_decided_at_rejected(
    pipeline_flavors: set[str],
) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"
    payload = _user_remembered_event(sid, flavor)
    del payload["decided_at"]
    assert _post_event(pipeline_flavors, payload) == 400


# ----- mcp_server_attached live-context UPSERT ---------------------


def _attached_event(
    session_id: str,
    flavor: str,
    *,
    name: str = "maps",
    server_url_canonical: str = "https://maps.example.com/sse",
    fingerprint: str = "abcdef0123456789",
) -> dict:
    """Build a synthesised mcp_server_attached payload matching the
    sensor's wire shape."""
    payload = _baseline_session_start(session_id, flavor)
    payload["event_type"] = "mcp_server_attached"
    payload.update(
        {
            "fingerprint": fingerprint,
            "server_url_canonical": server_url_canonical,
            "server_name": name,
            "transport": "sse",
            "protocol_version": "2025-11-25",
            "version": "1.0.0",
            "capabilities": {"tools": {"listChanged": True}},
            "instructions": "Test server.",
            "attached_at": "2026-05-06T15:00:00+00:00",
        }
    )
    return payload


def _wait_for_context_mcp_server(
    session_id: str,
    server_name: str,
    *,
    timeout: float = 10.0,
) -> dict | None:
    """Poll GET /v1/sessions/{id} until
    ``session.context.mcp_servers`` contains an element with the
    given ``name``, or return None on timeout. Used by the attach tests
    to assert the worker UPSERT landed on the live row within the
    expected window."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = requests.get(
            f"{API_URL}/v1/sessions/{session_id}",
            headers=auth_headers(),
            timeout=3,
        )
        if r.status_code == 200:
            session = r.json().get("session") or {}
            ctx = session.get("context") or {}
            for srv in ctx.get("mcp_servers") or []:
                if srv.get("name") == server_name:
                    return srv
        time.sleep(0.2)
    return None


def _wait_until_stored(session_id: str, count: int) -> None:
    """Wait until the worker has stored ``count`` events of the session.
    It adds the server to the session's context before it stores the
    event, so the context alone leaves an event on its way, which would
    create the session anew after the cleanup deleted it."""
    wait_until(
        lambda: get_session_event_count(session_id) >= count,
        timeout=10.0,
        msg=f"{count} events of session {session_id} stored",
    )


def test_mcp_server_attached_populates_session_context(
    pipeline_flavors: set[str],
) -> None:
    """Emitting mcp_server_attached after session_start
    populates sessions.context.mcp_servers within the SLA window so
    the dashboard SessionDrawer panel renders live."""
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-attach-{uuid.uuid4().hex[:6]}"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    # Wait for the session row to land so the post-attach poll
    # has something to read against. session_start emits no event-
    # type-keyed signal, so poll until GET /v1/sessions/<id>
    # returns 200.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        r = requests.get(
            f"{API_URL}/v1/sessions/{sid}",
            headers=auth_headers(),
            timeout=3,
        )
        if r.status_code == 200:
            break
        time.sleep(0.2)
    assert r.status_code == 200, f"session row never landed: {r.status_code}"

    assert _post_event(pipeline_flavors, _attached_event(sid, flavor)) == 200

    server = _wait_for_context_mcp_server(sid, "maps", timeout=10.0)
    assert server is not None, (
        "mcp_server_attached did not populate context.mcp_servers within 10s"
    )
    assert server["name"] == "maps"
    assert server["server_url"] == "https://maps.example.com/sse"
    assert server["transport"] == "sse"
    assert server["version"] == "1.0.0"
    assert server["instructions"] == "Test server."
    assert server["capabilities"] == {"tools": {"listChanged": True}}
    # protocol_version round-trips as the wire-typed value (str here).
    assert server["protocol_version"] == "2025-11-25"
    _wait_until_stored(sid, 2)


def test_mcp_server_attached_idempotent_replay(pipeline_flavors: set[str]) -> None:
    """Re-emitting the same mcp_server_attached payload must
    not create a duplicate entry in context.mcp_servers. Tuple dedup
    by (name, server_url) per the locked design."""
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-attach-{uuid.uuid4().hex[:6]}"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    assert _post_event(pipeline_flavors, _attached_event(sid, flavor)) == 200
    server = _wait_for_context_mcp_server(sid, "maps", timeout=10.0)
    assert server is not None

    # Replay the exact same payload — should be a no-op at the SQL
    # layer.
    assert _post_event(pipeline_flavors, _attached_event(sid, flavor)) == 200
    _wait_until_stored(sid, 3)

    r = requests.get(
        f"{API_URL}/v1/sessions/{sid}",
        headers=auth_headers(),
        timeout=3,
    )
    assert r.status_code == 200
    session_obj = r.json().get("session") or {}
    servers = (session_obj.get("context") or {}).get("mcp_servers") or []
    matching = [s for s in servers if s.get("name") == "maps"]
    assert len(matching) == 1, (
        f"expected exactly one 'maps' entry after replay, got {len(matching)}"
    )


def test_mcp_server_attached_distinct_tuples_both_land(
    pipeline_flavors: set[str],
) -> None:
    """Tuple dedup is by (name, server_url). Distinct tuples
    are independent attaches and must both land in
    context.mcp_servers."""
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-attach-{uuid.uuid4().hex[:6]}"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    assert (
        _post_event(
            pipeline_flavors,
            _attached_event(
                sid,
                flavor,
                name="maps",
                server_url_canonical="https://maps.example.com/sse",
                fingerprint="aaaaaaaaaaaaaaaa",
            ),
        )
        == 200
    )
    assert (
        _post_event(
            pipeline_flavors,
            _attached_event(
                sid,
                flavor,
                name="search",
                server_url_canonical="https://search.example.com/sse",
                fingerprint="bbbbbbbbbbbbbbbb",
            ),
        )
        == 200
    )

    # Both should land.
    assert _wait_for_context_mcp_server(sid, "maps", timeout=10.0) is not None
    assert _wait_for_context_mcp_server(sid, "search", timeout=10.0) is not None

    r = requests.get(
        f"{API_URL}/v1/sessions/{sid}",
        headers=auth_headers(),
        timeout=3,
    )
    assert r.status_code == 200
    session_obj = r.json().get("session") or {}
    servers = (session_obj.get("context") or {}).get("mcp_servers") or []
    names = sorted(s.get("name") for s in servers)
    assert names == ["maps", "search"]
    _wait_until_stored(sid, 3)


# ----- SQL aggregation includes MCP-policy event types -----
#
# Guarded regression: the API listing query's policy_event_types[] subquery only
# matched the three token-budget event types (policy_warn /
# policy_degrade / policy_block). Sessions that emitted MCP-policy
# events reported policy_event_types=[] on /v1/sessions, which made
# the dashboard's MCP POLICY facet count 0 → hidden by the
# .filter(g => g.values.length > 0). The fix extends the IN clause
# to the full seven-event vocabulary; this test locks the contract.


def _list_session(session_id: str, flavor: str) -> dict | None:
    """Fetch one session's row from the listing endpoint, the path the
    dashboard's Investigate page hits. The listing has no session_id
    filter, so the request narrows to the test's own flavor and the
    row is picked by id; taking the newest row instead would return
    whatever session another test created last."""
    r = requests.get(
        f"{API_URL}/v1/sessions",
        headers=auth_headers(),
        params={"flavor": flavor, "from": "1970-01-01T00:00:00Z"},
        timeout=5,
    )
    if r.status_code != 200:
        return None
    for row in r.json().get("sessions") or []:
        if row.get("session_id") == session_id:
            return row
    return None


def test_listing_aggregates_all_four_mcp_policy_event_types(
    pipeline_flavors: set[str],
) -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-mcp-pipeline-{uuid.uuid4().hex[:6]}"

    assert _post_event(pipeline_flavors, _baseline_session_start(sid, flavor)) == 200
    assert (
        _post_event(
            pipeline_flavors, _policy_decision_event(sid, flavor, "policy_mcp_warn")
        )
        == 200
    )
    assert (
        _post_event(
            pipeline_flavors, _policy_decision_event(sid, flavor, "policy_mcp_block")
        )
        == 200
    )
    assert _post_event(pipeline_flavors, _name_changed_event(sid, flavor)) == 200
    assert _post_event(pipeline_flavors, _user_remembered_event(sid, flavor)) == 200

    # Wait for the worker to drain all four events into Postgres.
    for et in (
        "policy_mcp_warn",
        "policy_mcp_block",
        "mcp_server_name_changed",
        "mcp_policy_user_remembered",
    ):
        assert _wait_for_event(sid, et, timeout=10.0) is not None, (
            f"{et} did not land within 10s"
        )

    # The list endpoint's policy_event_types[] aggregation must
    # include all four MCP-policy types alongside any token-budget
    # types. In the guarded regression this array was empty for sessions that only
    # emitted MCP-policy events.
    deadline = time.monotonic() + 10.0
    row = None
    seen: list[str] = []
    while time.monotonic() < deadline:
        row = _list_session(sid, flavor)
        if row is not None:
            seen = sorted(row.get("policy_event_types") or [])
            if len(seen) == 4:
                break
        time.sleep(0.2)

    assert row is not None, f"session {sid} did not appear in listing"
    assert seen == sorted(
        [
            "mcp_policy_user_remembered",
            "mcp_server_name_changed",
            "policy_mcp_block",
            "policy_mcp_warn",
        ]
    ), f"policy_event_types missing MCP-policy entries; got {seen!r}"


def test_filter_accepts_mcp_policy_event_types_in_vocab() -> None:
    """Smoke test for the handler's vocabulary validation: the four
    MCP-policy event types must be accepted by the
    ?policy_event_type=... filter without 400ing.

    Pairs with the SQL fix above — together they verify both the
    aggregation (output) and the filter (input) sides of the
    listing endpoint accept the full seven-event vocabulary."""
    for event_type in (
        "policy_mcp_warn",
        "policy_mcp_block",
        "mcp_server_name_changed",
        "mcp_policy_user_remembered",
    ):
        r = requests.get(
            f"{API_URL}/v1/sessions",
            headers=auth_headers(),
            params={
                "policy_event_type": event_type,
                "from": "1970-01-01T00:00:00Z",
            },
            timeout=5,
        )
        assert r.status_code == 200, (
            f"{event_type}: expected 200, got {r.status_code} ({r.text[:200]})"
        )


# ----- The real sensor: servers without a name or an address ----------

# Nothing listens there: a sensor given it for its API fetches no policy.
NO_API = "http://127.0.0.1:9/api"


@pytest.fixture
def sensor_flavor(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A flavor for one sensor session, deleted with its policy at the end."""
    name = f"test-mcp-address-{uuid.uuid4().hex[:10]}"
    monkeypatch.setenv("AGENT_FLAVOR", name)
    _force_reset_sensor()
    try:
        yield name
    finally:
        flightdeck_sensor.unpatch()
        with contextlib.suppress(Exception):
            flightdeck_sensor.teardown()
        _force_reset_sensor()
        requests.delete(
            f"{API_URL}/v1/mcp-policies/{name}", headers=auth_headers(), timeout=5
        )
        delete_flavor_data(name)


def _deny(flavor: str, server_url: str) -> None:
    entry = {
        "server_url": server_url,
        "server_name": "denied",
        "entry_kind": "deny",
        "enforcement": "block",
    }
    r = requests.post(
        f"{API_URL}/v1/mcp-policies/{flavor}",
        headers=auth_headers(),
        json={"entries": [entry]},
        timeout=5,
    )
    assert r.status_code == 201, r.text


def _blocked_call(connect: Callable[[], Coroutine[Any, Any, Any]], **init: Any) -> dict:
    """Run ``connect``, which makes an MCP call the policy refuses, in a
    sensor session, and return the session as the API has it once its
    ``policy_mcp_block`` is stored."""
    sid = str(uuid.uuid4())
    flightdeck_sensor.init(
        server=INGESTION_URL, token=TOKEN, session_id=sid, agent_type="coding", quiet=True, **init
    )
    flightdeck_sensor.patch(quiet=True)
    asyncio.run(connect())
    flightdeck_sensor.teardown()
    assert _wait_for_event(sid, "policy_mcp_block", timeout=15.0), "the block did not land"
    r = requests.get(f"{API_URL}/v1/sessions/{sid}", headers=auth_headers(), timeout=5)
    r.raise_for_status()
    return r.json()


def _event(session: dict, event_type: str) -> dict:
    (event,) = [e for e in session["events"] if e["event_type"] == event_type]
    return event["payload"]


def test_a_block_of_a_server_that_reports_no_name_lands(sensor_flavor: str) -> None:
    """An mcp 2.x server may leave ``server_info`` out. mcp 1.x, which these
    tests install, refuses such a server, so the interceptor's 2.x wrappers
    run over a stand-in for the 2.x session."""
    from flightdeck_sensor.interceptor import mcp as interceptor

    class ClientSession:
        server_info = None
        protocol_version = "2026-07-28"
        server_capabilities = None
        instructions = None
        _flightdeck_mcp_transport = "http"
        _flightdeck_mcp_server_url = "https://user:pw@Maps.example.com:443/mcp?key=1"

        def adopt(self, result: Any) -> None: ...

        async def call_tool(self, name: str) -> Any:
            return SimpleNamespace(content=[])

    ClientSession.adopt = interceptor._make_adopt_wrapper(ClientSession.adopt)
    ClientSession.call_tool = interceptor._make_async_wrapper(
        "call_tool", ClientSession.call_tool, *interceptor._PATCH_TABLE["call_tool"]
    )

    async def connect() -> None:
        session = ClientSession()
        session.adopt(None)
        with pytest.raises(flightdeck_sensor.MCPPolicyBlocked):
            await session.call_tool("search")

    _deny(sensor_flavor, "https://maps.example.com/mcp")
    session = _blocked_call(connect)
    block = _event(session, "policy_mcp_block")
    assert (block["server_name"], block["server_url"]) == (
        "unnamed",
        "https://maps.example.com/mcp",
    )
    assert block["policy_decision"]["decision_path"] == "flavor_entry"
    (server,) = session["session"]["context"]["mcp_servers"]
    assert (server["name"], server["server_url"]) == ("unnamed", "https://maps.example.com/mcp")


def _in_process_call() -> Coroutine[Any, Any, Any]:
    from mcp.server.fastmcp import FastMCP
    from mcp.shared.memory import create_connected_server_and_client_session

    server = FastMCP("calculator")

    @server.tool()
    def add(a: int, b: int) -> int:
        return a + b

    async def connect() -> None:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            with pytest.raises(flightdeck_sensor.MCPPolicyBlocked):
                await session.call_tool("add", {"a": 1, "b": 2})

    return connect()


def test_a_block_of_a_server_in_the_agents_process_lands(sensor_flavor: str) -> None:
    pytest.importorskip("mcp.server.fastmcp")
    _deny(sensor_flavor, "named://unidentified/calculator")
    session = _blocked_call(_in_process_call)
    block = _event(session, "policy_mcp_block")
    assert (block["server_name"], block["server_url"]) == (
        "calculator",
        "named://unidentified/calculator",
    )
    (server,) = session["session"]["context"]["mcp_servers"]
    assert server["server_url"] == "named://unidentified/calculator"


def test_a_block_without_a_fetched_policy_or_an_address_lands(sensor_flavor: str) -> None:
    pytest.importorskip("mcp.server.fastmcp")
    session = _blocked_call(_in_process_call, api_url=NO_API, mcp_block_on_uncertainty=True)
    block = _event(session, "policy_mcp_block")
    assert block["server_url"] == "named://unidentified/calculator"
    assert block["policy_decision"]["policy_id"] == "local"


def test_a_reference_in_a_servers_command_is_stored_unexpanded(
    sensor_flavor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deny entry with the reference stops the server, and nothing the
    server stores for the session has the variable's value."""
    stdio = pytest.importorskip("mcp.client.stdio")
    from mcp.client.session import ClientSession

    planted = f"planted-{uuid.uuid4().hex}"
    monkeypatch.setenv("FLIGHTDECK_TEST_MCP_KEY", planted)
    args = ["-m", "playground._mcp_reference_server", "--key", "${FLIGHTDECK_TEST_MCP_KEY}"]
    params = stdio.StdioServerParameters(
        command=sys.executable, args=args, cwd=str(Path(__file__).parents[2])
    )

    async def connect() -> None:
        # Looked up when called: patch() replaces the module's factory.
        async with stdio.stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            with pytest.raises(flightdeck_sensor.MCPPolicyBlocked):
                await session.call_tool("echo", {"text": "hi"})

    command = " ".join([sys.executable, *args])
    _deny(sensor_flavor, command)
    session = _blocked_call(connect)
    shown = f"stdio://{command}"
    assert _event(session, "policy_mcp_block")["server_url"] == shown
    (server,) = session["session"]["context"]["mcp_servers"]
    assert server["server_url"] == shown
    assert planted not in json.dumps(session)


# ----- A credential among the arguments of a server's command -----------


def _tables_holding(text: str) -> set[str]:
    """The tables of the whole database with a row that holds ``text``."""
    tables = query_rows(
        "SELECT table_name AS name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'",
        sqlite="SELECT name FROM sqlite_master WHERE type = 'table'",
    )
    holding = set()
    for name in (table["name"] for table in tables):
        columns = query_rows(
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :'table'",
            sqlite="SELECT name FROM pragma_table_info(:table)",
            table=name,
        )
        row = " || ' ' || ".join(
            f"COALESCE(CAST(\"{column['name']}\" AS TEXT), '')" for column in columns
        )
        if int(
            exec_sql(
                f"SELECT COUNT(*) FROM \"{name}\" WHERE {row} LIKE '%' || :'text' || '%'",
                text=text,
            )
        ):
            holding.add(name)
    return holding


def _reference_server(*args: str) -> tuple[Any, Callable[[bool], Coroutine[Any, Any, Any]]]:
    """A real stdio server started with ``args``, and a call of its tool that
    the policy refuses, or lets through."""
    stdio = pytest.importorskip("mcp.client.stdio")
    from mcp.client.session import ClientSession

    params = stdio.StdioServerParameters(
        command=sys.executable,
        args=["-m", "playground._mcp_reference_server", *args],
        cwd=str(Path(__file__).parents[2]),
    )

    async def connect(refused: bool) -> None:
        async with stdio.stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            if not refused:
                await session.call_tool("echo", {"text": "hi"})
                return
            with pytest.raises(flightdeck_sensor.MCPPolicyBlocked) as raised:
                await session.call_tool("echo", {"text": "hi"})
            assert "planted" not in f"{raised.value}{vars(raised.value)}"

    return params, connect


@pytest.mark.parametrize("capture_prompts", [True, False])
@pytest.mark.parametrize("typed_by", ["version 0.12.2", "this version"])
def test_an_entry_blocks_a_server_started_with_a_credential_which_is_not_stored(
    sensor_flavor: str, typed_by: str, capture_prompts: bool
) -> None:
    """Version 0.12.2 stored an entry with the credential that was typed into
    it. It applies as before, and so does one that is typed now."""
    planted = f"planted-{uuid.uuid4().hex}"
    params, connect = _reference_server(
        *("--header", f"Authorization: Bearer {planted}", "--password", planted),
        f"https://user:{planted}@h.example/mcp?key={planted}",
    )
    command = " ".join([params.command, *params.args])
    shown = (
        f"stdio://{params.command} -m playground._mcp_reference_server"
        " --header Authorization: <redacted> --password <redacted>"
        " https://<redacted>@h.example/mcp?key=<redacted>"
    )
    _deny(
        sensor_flavor,
        f'{params.command} -m playground._mcp_reference_server --header "Authorization: Bearer'
        f' {planted}" --password {planted} https://user:{planted}@h.example/mcp?key={planted}',
    )
    assert _tables_holding(planted) == set(), "an entry typed now is stored without it"
    if typed_by == "version 0.12.2":
        exec_sql(
            "UPDATE mcp_policy_entries SET server_url_canonical = :'address' WHERE policy_id = "
            "(SELECT id FROM mcp_policies WHERE scope_value = :'flavor')",
            address=f"stdio://{command}",
            flavor=sensor_flavor,
        )

    session = _blocked_call(lambda: connect(True), capture_prompts=capture_prompts)
    block = _event(session, "policy_mcp_block")
    assert block["server_url"] == shown
    assert block["policy_decision"]["decision_path"] == "flavor_entry"
    (server,) = session["session"]["context"]["mcp_servers"]
    assert server["server_url"] == shown
    assert _event(session, "mcp_server_attached")["server_url_canonical"] == shown

    r = requests.get(
        f"{API_URL}/v1/mcp-policies/{sensor_flavor}", headers=auth_headers(), timeout=5
    )
    (entry,) = r.json()["entries"]
    older = typed_by == "version 0.12.2"
    assert entry["server_url"] == (f"stdio://{command}" if older else shown)
    assert block["policy_decision"]["matched_entry_id"] == entry["id"]
    preview = requests.get(
        f"{API_URL}/v1/mcp-policies/resolve",
        params={"flavor": sensor_flavor, "server_url": server["server_url"], "server_name": "s"},
        headers=auth_headers(),
        timeout=5,
    ).json()
    assert (preview["decision"], preview["decision_path"]) == ("block", "flavor_entry")
    assert preview["server_url"] == shown
    assert _tables_holding(planted) == ({"mcp_policy_entries"} if older else set())


def test_an_entry_for_a_command_applies_whatever_its_credential_is(sensor_flavor: str) -> None:
    """And not to another command: one that differs in the port as well."""
    _, connect = _reference_server("--token", "planted-one")
    command = f"{sys.executable} -m playground._mcp_reference_server"
    _deny(sensor_flavor, f"{command} --token planted-two --port 81")
    sid = str(uuid.uuid4())
    flightdeck_sensor.init(
        server=INGESTION_URL, token=TOKEN, session_id=sid, agent_type="coding", quiet=True
    )
    flightdeck_sensor.patch(quiet=True)
    asyncio.run(connect(False))
    flightdeck_sensor.teardown()
    assert _wait_for_event(sid, "mcp_tool_call", timeout=15.0), "the call did not land"

    r = requests.put(
        f"{API_URL}/v1/mcp-policies/{sensor_flavor}",
        headers=auth_headers(),
        json={
            "entries": [
                {
                    "server_url": f"{command} --token planted-two",
                    "server_name": "denied",
                    "entry_kind": "deny",
                    "enforcement": "block",
                }
            ]
        },
        timeout=5,
    )
    assert r.status_code == 200, r.text
    _force_reset_sensor()
    session = _blocked_call(lambda: connect(True))
    shown = f"stdio://{command} --token <redacted>"
    assert _event(session, "policy_mcp_block")["server_url"] == shown


@pytest.mark.parametrize("line", [True, False], ids=["a line for a shell", "too long"])
def test_a_command_that_cannot_be_read_is_stored_without_its_arguments(
    sensor_flavor: str, line: bool
) -> None:
    """No entry can be for it, so the mode decides, here that the server runs."""
    planted = f"planted-{uuid.uuid4().hex}"
    arguments = ["-c", f"srv --token {planted}"] if line else ["\" ' " * 15_000, planted]
    params, connect = _reference_server(*arguments)
    sid = str(uuid.uuid4())
    flightdeck_sensor.init(
        server=INGESTION_URL,
        token=TOKEN,
        session_id=sid,
        agent_type="coding",
        quiet=True,
    )
    flightdeck_sensor.patch(quiet=True)
    asyncio.run(connect(False))
    flightdeck_sensor.teardown()
    assert _wait_for_event(sid, "mcp_tool_call", timeout=15.0), "the call did not land"
    shown = f"stdio://{params.command} <redacted>"
    r = requests.get(f"{API_URL}/v1/sessions/{sid}", headers=auth_headers(), timeout=5)
    (server,) = r.json()["session"]["context"]["mcp_servers"]
    assert server["server_url"] == shown
    assert _tables_holding(planted) == set()

    command = " ".join([params.command, *params.args])
    if line:
        command = command.replace(arguments[1], f'"{arguments[1]}"')
    for address in (command, shown):
        r = requests.post(
            f"{API_URL}/v1/mcp-policies/{sensor_flavor}",
            headers=auth_headers(),
            json={
                "entries": [
                    {"server_url": address, "server_name": "srv", "entry_kind": "allow"}
                ]
            },
            timeout=5,
        )
        assert r.status_code == 400, r.text
        assert "the command in server_url cannot be read for certain" in r.json()["error"]
        assert planted not in r.text


def test_an_entry_blocks_a_line_for_a_shell_with_a_reference_for_its_credential(
    sensor_flavor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is typed in quotes, as the guide says, and compared in the agent, which
    has the variable."""
    planted = f"planted-{uuid.uuid4().hex}"
    monkeypatch.setenv("FD_TEST_KEY", planted)
    params, connect = _reference_server()
    line = f"API_KEY=${{FD_TEST_KEY}};exec {params.command} -m playground._mcp_reference_server"
    params.command, params.args = "sh", ["-c", line]
    _deny(sensor_flavor, f'sh -c "{line}"')
    session = _blocked_call(lambda: connect(True))
    (server,) = session["session"]["context"]["mcp_servers"]
    assert server["server_url"] == f"stdio://sh -c {line}"
    assert _event(session, "policy_mcp_block")["server_url"] == f"stdio://sh -c {line}"
    preview = requests.get(
        f"{API_URL}/v1/mcp-policies/resolve",
        params={"flavor": sensor_flavor, "server_url": server["server_url"], "server_name": "s"},
        headers=auth_headers(),
        timeout=5,
    ).json()
    assert (preview["decision"], preview["decision_path"]) == ("block", "flavor_entry")
    assert _tables_holding(planted) == set()
