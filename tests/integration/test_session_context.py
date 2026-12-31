"""Integration tests for runtime context round-trip.

The sensor collects a runtime ``context`` dict (os, hostname,
python_version, git_*, orchestration, frameworks ...) at ``init()``
time and attaches it to the ``session_start`` event payload. The
control plane stores it once in ``sessions.context`` (JSONB) and
exposes it via:

  * ``GET /v1/sessions/{id}``  -> session.context
  * ``GET /v1/sessions``       -> session-list-item.context

These tests POST a synthetic context (the conftest's
``DEFAULT_TEST_CONTEXT`` is auto-attached to every ``session_start``)
and verify that both endpoints return it intact. Requires
``make dev`` to be running.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from .conftest import (
    API_URL,
    DEFAULT_TEST_CONTEXT,
    auth_headers,
    get_session_detail,
    make_event,
    post_event,
    wait_for_session_in_fleet,
    wait_until,
)


def _get_session_from_list(session_id: str, flavor: str) -> dict | None:
    """Fetch one session from the paginated /v1/sessions list.

    The listing has no session_id filter, so the request narrows to the
    test's own flavor and the row is picked by id; the newest ten rows
    on a shared stack belong to whichever tests posted last.
    """
    url = f"{API_URL}/v1/sessions?flavor={flavor}&limit=10"
    req = urllib.request.Request(url, headers=auth_headers())
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read())
    for s in data.get("sessions", []):
        if s.get("session_id") == session_id:
            return s  # type: ignore[no-any-return]
    return None


def test_context_round_trips_via_session_detail() -> None:
    """POST session_start with context -> GET /v1/sessions/{id} returns it."""
    sid = str(uuid.uuid4())
    flavor = f"test-ctx-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid, flavor, "session_start"))
    wait_for_session_in_fleet(sid, timeout=5.0)

    detail = get_session_detail(sid)
    ctx = detail.get("session", {}).get("context") or {}
    for key, expected in DEFAULT_TEST_CONTEXT.items():
        assert ctx.get(key) == expected, (
            f"session detail context[{key}]: expected {expected!r}, "
            f"got {ctx.get(key)!r} (full ctx={ctx})"
        )


def test_context_round_trips_via_sessions_list() -> None:
    """POST session_start with context -> GET /v1/sessions includes it."""
    sid = str(uuid.uuid4())
    flavor = f"test-ctx-list-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid, flavor, "session_start"))
    wait_for_session_in_fleet(sid, timeout=5.0)

    item: dict | None = None

    def _found() -> bool:
        nonlocal item
        item = _get_session_from_list(sid, flavor)
        return item is not None and bool(item.get("context"))

    wait_until(
        _found,
        timeout=10,
        msg=f"session {sid} did not appear in /v1/sessions with context",
    )

    assert item is not None
    ctx = item.get("context") or {}
    for key in ("os", "hostname", "python_version", "git_branch", "orchestration"):
        assert ctx.get(key) == DEFAULT_TEST_CONTEXT[key], (
            f"sessions-list context[{key}]: expected "
            f"{DEFAULT_TEST_CONTEXT[key]!r}, got {ctx.get(key)!r}"
        )


def test_context_not_overwritten_by_later_event() -> None:
    """Later events in the same session must not change sessions.context.

    ARCHITECTURE.md guarantees the control plane stores context once
    on session_start and never updates it on conflict. Verify that a
    second session_start with a different context payload leaves the
    original intact.
    """
    sid = str(uuid.uuid4())
    flavor = f"test-ctx-immut-{uuid.uuid4().hex[:6]}"

    post_event(make_event(sid, flavor, "session_start"))
    wait_for_session_in_fleet(sid, timeout=5.0)

    # Second session_start with a deliberately different context.
    other = dict(DEFAULT_TEST_CONTEXT)
    other["hostname"] = "should-be-ignored"
    other["os"] = "Plan9"
    post_event(make_event(sid, flavor, "session_start", context=other))

    # Give the worker a moment to (not) update.
    def _has_original() -> bool:
        ctx = get_session_detail(sid).get("session", {}).get("context") or {}
        return ctx.get("hostname") == DEFAULT_TEST_CONTEXT["hostname"]

    wait_until(
        _has_original,
        timeout=5,
        msg="original context was overwritten by later session_start",
    )

    ctx = get_session_detail(sid).get("session", {}).get("context") or {}
    assert ctx.get("os") == DEFAULT_TEST_CONTEXT["os"], (
        f"context.os should not have been overwritten, got {ctx.get('os')!r}"
    )


def test_non_session_start_event_populates_context_when_session_start_was_empty() -> (
    None
):
    """A later event's context fills in sessions.context when session_start
    arrived with an empty dict.

    Plugin repro: Claude Code was started before ``make dev``. The
    plugin's SessionStart hook POSTed a session_start with the full
    runtime context but the stack was down, so the POST failed; the
    plugin's on-disk ``started-*.txt`` marker was written anyway so no
    retry ever happens. The user's first UserPromptSubmit lands later
    once the stack is up -- in the guarded regression that event carried no context and
    the session row stayed with NULL context forever.

    Fix path exercised here:
      1. POST session_start with ``context={}`` to mimic the (very
         different) case where collectContext returned empty but the
         POST itself succeeded. The row now has context=``{}`` (the
         "I tried, there was nothing" sentinel).
      2. POST a pre_call carrying real context. handleSessionGuard
         calls UpgradeSessionContext; NULLIF treats ``{}`` as enrichable
         and the COALESCE promotes the pre_call's context onto the row.
    """
    sid = str(uuid.uuid4())
    flavor = f"test-ctx-upgrade-{uuid.uuid4().hex[:6]}"

    # Step 1: session_start with an explicitly empty context.
    post_event(make_event(sid, flavor, "session_start", context={}))
    wait_for_session_in_fleet(sid, timeout=5.0)

    # Step 2: non-session_start event carrying real context.
    real_ctx = dict(DEFAULT_TEST_CONTEXT)
    real_ctx["hostname"] = "Build-01"
    real_ctx["os"] = "Windows"
    post_event(make_event(sid, flavor, "pre_call", context=real_ctx))

    def _has_real_context() -> bool:
        ctx = get_session_detail(sid).get("session", {}).get("context") or {}
        return ctx.get("hostname") == "Build-01" and ctx.get("os") == "Windows"

    wait_until(
        _has_real_context,
        timeout=10,
        msg=f"pre_call context never upgraded empty session_start context for {sid}",
    )

    ctx = get_session_detail(sid).get("session", {}).get("context") or {}
    assert ctx.get("hostname") == "Build-01", (
        f"expected hostname='Build-01' after upgrade, got {ctx.get('hostname')!r}"
    )
    assert ctx.get("os") == "Windows", (
        f"expected os='Windows' after upgrade, got {ctx.get('os')!r}"
    )


def test_non_session_start_event_populates_context_on_lazy_created_session() -> None:
    """An event on a never-before-seen session_id that carries context
    gets context on the lazy-created row.

    This is the live-production repro: the plugin's session_start POST
    failed (e.g. connection refused at startup), the on-disk dedup
    marker blocks a retry, and the first event that actually reaches
    the server is a pre_call or tool_call. The worker lazy-creates the row
    with context=NULL; UpgradeSessionContext then promotes the event's
    context onto that fresh row.
    """
    sid = str(uuid.uuid4())
    flavor = f"test-ctx-lazy-{uuid.uuid4().hex[:6]}"

    ctx_on_wire = dict(DEFAULT_TEST_CONTEXT)
    ctx_on_wire["hostname"] = "Build-01"
    ctx_on_wire["os"] = "Windows"

    # No session_start. First event is a pre_call carrying context.
    post_event(make_event(sid, flavor, "pre_call", context=ctx_on_wire))
    wait_for_session_in_fleet(sid, timeout=10.0)

    def _has_context() -> bool:
        ctx = get_session_detail(sid).get("session", {}).get("context") or {}
        return ctx.get("hostname") == "Build-01"

    wait_until(
        _has_context,
        timeout=10,
        msg=f"lazy-created session {sid} never picked up pre_call context",
    )

    ctx = get_session_detail(sid).get("session", {}).get("context") or {}
    assert ctx.get("os") == "Windows", (
        f"expected os='Windows' on lazy-created row after upgrade, got {ctx.get('os')!r}"
    )


# What a client could send as ``context.mcp_servers`` (ingestion does not
# check the context's values) and the server names each lists.
CLIENT_MCP_SERVERS: dict[str, tuple[Any, list[str]]] = {
    "names, as the Claude Agent SDK interceptor sends": (
        ["alpha", "beta"],
        ["alpha", "beta"],
    ),
    "objects": ([{"name": "alpha", "transport": "stdio"}], ["alpha"]),
    "numbers, booleans and null": ([5, 1.5, True, None], []),
    "nested arrays": ([["alpha"], [{"name": "alpha"}], "gamma"], ["gamma"]),
    "names that are not strings": (
        [{"name": 5}, {"name": None}, {"name": ["n"]}],
        ["5", '["n"]'],
    ),
    "an object": ({"name": "alpha"}, []),
    "a string": ("alpha", []),
    "a number": (7, []),
    "null": (None, []),
}


def _get_status(path: str, **params: str) -> tuple[int, Any]:
    """GET an API path; the status and, for a 200, the decoded body."""
    url = f"{API_URL}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers=auth_headers())
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, None


def test_lists_and_facets_answer_for_any_mcp_servers_shape() -> None:
    """Sessions with every shape of ``context.mcp_servers`` a client could
    send fail no list or facet endpoint; a string element is the server's
    name; and a server attached later joins whatever was stored."""
    flavor = f"test-ctx-mcp-{uuid.uuid4().hex[:6]}"
    sids = {label: str(uuid.uuid4()) for label in CLIENT_MCP_SERVERS}
    for label, sid in sids.items():
        context = {**DEFAULT_TEST_CONTEXT, "mcp_servers": CLIENT_MCP_SERVERS[label][0]}
        post_event(make_event(sid, flavor, "session_start", context=context))
    for sid in sids.values():
        wait_for_session_in_fleet(sid, timeout=10.0)

    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
    for path, params in (
        ("/v1/sessions", {}),
        ("/v1/sessions", {"flavor": flavor, "mcp_server": "alpha"}),
        ("/v1/sessions", {"flavor": flavor, "framework": "langchain"}),
        ("/v1/sessions", {"flavor": flavor, "q": "langchain"}),
        ("/v1/fleet", {}),
        ("/v1/agents", {}),
        ("/v1/events", {"flavor": flavor, "from": since}),
        ("/v1/events", {"flavor": flavor, "from": since, "facets": "true"}),
        ("/v1/search", {"q": flavor}),
        ("/v1/analytics", {"metric": "sessions", "group_by": "framework"}),
    ):
        status, _ = _get_status(path, **params)
        assert status == 200, f"GET {path} {params} answered {status}"

    def names() -> dict[str, list[str]]:
        status, body = _get_status("/v1/sessions", flavor=flavor, limit="100")
        assert status == 200, f"the session list answered {status}"
        listed = {s["session_id"]: s["mcp_server_names"] for s in body["sessions"]}
        return {label: listed.get(sid, []) for label, sid in sids.items()}

    want = {
        label: sorted(servers) for label, (_, servers) in CLIENT_MCP_SERVERS.items()
    }
    assert names() == want

    _, filtered = _get_status("/v1/sessions", flavor=flavor, mcp_server="beta")
    assert [s["session_id"] for s in filtered["sessions"]] == [
        sids["names, as the Claude Agent SDK interceptor sends"]
    ]

    for sid in sids.values():
        post_event(
            make_event(
                sid,
                flavor,
                "mcp_server_attached",
                fingerprint="0123456789abcdef",
                server_url_canonical="https://late.example.com/mcp",
                server_name="late",
                transport="http",
                protocol_version="2025-11-25",
                version="1.0.0",
                capabilities={},
                instructions="",
                attached_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )
        )
    attached = {label: sorted([*servers, "late"]) for label, servers in want.items()}
    wait_until(
        lambda: names() == attached,
        timeout=10,
        msg="a server attached later did not join every stored mcp_servers shape",
    )
