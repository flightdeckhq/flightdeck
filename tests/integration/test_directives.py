"""Integration tests for the custom directives pipeline.

Exercises the full sensor → ingestion → API directive flow:
- /v1/directives/sync (sensor handshake, returns unknown fingerprints)
- /v1/directives/register (sensor uploads full schemas for unknowns)
- /v1/directives/custom (dashboard list view)
- /v1/directives action="custom" (dashboard issues a custom directive)
- directive_result events appearing in the session timeline

Requires `make dev` to be running.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from typing import Any

import pytest

from .conftest import (
    API_URL,
    TOKEN,
    exec_sql,
    get_session,
    instant,
    make_event,
    post_event,
    query_rows,
    session_events,
    session_exists_in_fleet,
    wait_until,
)


# ----------------------------------------------------------------------
# Helpers (mirror conftest.py patterns -- no shared mutable state)
# ----------------------------------------------------------------------


_UNSET = object()


def _post_json(
    path: str,
    body: dict[str, Any],
    *,
    bearer: Any = _UNSET,
) -> tuple[int, dict[str, Any]]:
    """POST JSON to the API and return (status, body). Never raises on 4xx.

    Defaults to sending the shared ``TOKEN`` bearer. Pass ``bearer=None``
    to omit the Authorization header entirely (used by the auth
    regression test to verify a 401 without credentials).
    """
    data = json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    token = TOKEN if bearer is _UNSET else bearer
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{API_URL}{path}",
        data=data,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read())
        except Exception:
            payload = {}
        return exc.code, payload


def _get_json(path: str) -> tuple[int, dict[str, Any]]:
    """GET JSON from the API and return (status, body)."""
    req = urllib.request.Request(
        f"{API_URL}{path}",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read())
        except Exception:
            payload = {}
        return exc.code, payload


def _sync_directives(
    flavor: str,
    fingerprints: list[str],
) -> tuple[int, dict[str, Any]]:
    """POST /v1/directives/sync with the given flavor and fingerprints.

    The query API requires a bearer token on this endpoint.
    """
    body = {
        "flavor": flavor,
        "directives": [
            {"name": f"name-{i}", "fingerprint": fp}
            for i, fp in enumerate(fingerprints)
        ],
    }
    return _post_json("/v1/directives/sync", body, bearer=TOKEN)


def _register_directive(
    flavor: str,
    fingerprint: str,
    name: str,
    description: str = "test directive",
    parameters: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /v1/directives/register with a single directive."""
    body = {
        "flavor": flavor,
        "directives": [
            {
                "fingerprint": fingerprint,
                "name": name,
                "description": description,
                "flavor": flavor,
                "parameters": parameters or {},
            }
        ],
    }
    return _post_json("/v1/directives/register", body, bearer=TOKEN)


def _list_custom_directives(flavor: str | None = None) -> tuple[int, dict[str, Any]]:
    """GET /v1/directives/custom optionally filtered by flavor."""
    path = "/v1/directives/custom"
    if flavor is not None:
        path = f"{path}?flavor={flavor}"
    return _get_json(path)


def _post_directive_action(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /v1/directives with the given body (no auth)."""
    return _post_json("/v1/directives", body)


def _query_directives_for_session(session_id: str) -> list[dict[str, Any]]:
    """Query the directives table directly for a given session_id."""
    return query_rows(
        "SELECT * FROM directives d WHERE d.session_id = :'sid'::uuid",
        sid=session_id,
    )


def _delete_custom_directive_by_fingerprint(fingerprint: str) -> None:
    """Clean up a custom_directives row after a test."""
    exec_sql(
        "DELETE FROM custom_directives WHERE fingerprint = :'fp'",
        fp=fingerprint,
    )


def _start_session(flavor: str, parent: str | None = None) -> str:
    """Create a new active session, a sub-agent of ``parent`` when one is
    given, by POSTing session_start. Returns sid."""
    sid = str(uuid.uuid4())
    link = {"parent_session_id": parent, "agent_role": "helper"} if parent else {}
    post_event(make_event(sid, flavor, "session_start", **link))
    wait_until(
        lambda: session_exists_in_fleet(sid),
        timeout=10,
        msg=f"session {sid} did not appear after session_start",
    )
    return sid


def _unique_fingerprint(prefix: str = "fp") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------


def test_custom_directive_register_and_sync() -> None:
    """sync → register → sync → list happy path.

    The directive name is unique-per-run (UUID-suffixed) rather
    than the bare ``test_action`` so concurrent / sibling tests in
    this file (``test_custom_directive_trigger_session``,
    ``test_custom_directive_flavor_fanout``) and stale rows from
    aborted prior runs cannot collide on the same name. The list
    endpoint returns every custom directive in the DB; the prior
    bare-``test_action`` form let the dict-comprehension pick the
    wrong row when sibling rows existed, violating qa.md's "no
    order-dependent tests" rule.
    """
    flavor = f"test-dir-sync-{uuid.uuid4().hex[:6]}"
    fp = _unique_fingerprint()
    name = f"test_action_{uuid.uuid4().hex[:8]}"

    # Step 1: sync with a brand-new fingerprint
    code, body = _sync_directives(flavor, [fp])
    assert code == 200, f"sync returned {code}: {body}"
    assert fp in body.get("unknown_fingerprints", []), (
        f"expected {fp} in unknown_fingerprints, got {body}"
    )

    try:
        # Step 2: register the full schema
        code, body = _register_directive(
            flavor, fp, name=name, description="register test"
        )
        assert code == 200, f"register returned {code}: {body}"
        assert body.get("registered") == 1, f"expected registered=1, got {body}"

        # Step 3: sync again -- the fingerprint is now known
        code, body = _sync_directives(flavor, [fp])
        assert code == 200, f"second sync returned {code}: {body}"
        assert fp not in body.get("unknown_fingerprints", []), (
            f"expected {fp} NOT in unknown_fingerprints after register, got {body}"
        )

        # Step 4: GET /v1/directives/custom -- the directive is in the list.
        # Filter by our unique name rather than dict-keying on it: this
        # way sibling test_action_* rows from other tests are inert
        # to our assertion.
        code, body = _list_custom_directives()
        assert code == 200
        matches = [d for d in body.get("directives", []) if d["name"] == name]
        assert len(matches) == 1, (
            f"expected exactly one {name!r} in directive list, got {matches!r}"
        )
        assert matches[0]["flavor"] == flavor
        assert matches[0]["fingerprint"] == fp
    finally:
        _delete_custom_directive_by_fingerprint(fp)


def test_custom_directive_trigger_session() -> None:
    """POST /v1/directives action=custom on a single session creates one row."""
    flavor = f"test-dir-trig-{uuid.uuid4().hex[:6]}"
    fp = _unique_fingerprint()

    sid = _start_session(flavor)

    code, _ = _register_directive(flavor, fp, name="test_action")
    assert code == 200

    try:
        code, body = _post_directive_action(
            {
                "action": "custom",
                "directive_name": "test_action",
                "fingerprint": fp,
                "session_id": sid,
            }
        )
        assert code == 201, f"create directive returned {code}: {body}"

        rows = _query_directives_for_session(sid)
        custom_rows = [r for r in rows if r.get("action") == "custom"]
        assert len(custom_rows) == 1, (
            f"expected 1 custom directive for session, got {len(custom_rows)}"
        )
    finally:
        _delete_custom_directive_by_fingerprint(fp)


def test_custom_directive_flavor_fanout() -> None:
    """action=custom with flavor (no session_id) fans out one row per active session."""
    flavor = f"test-dir-fanout-{uuid.uuid4().hex[:6]}"
    fp = _unique_fingerprint()

    sids = [_start_session(flavor) for _ in range(3)]

    code, _ = _register_directive(flavor, fp, name="test_action")
    assert code == 200

    try:
        code, body = _post_directive_action(
            {
                "action": "custom",
                "directive_name": "test_action",
                "fingerprint": fp,
                "flavor": flavor,
            }
        )
        assert code == 201, f"create flavor directive returned {code}: {body}"

        # One directive row per active session
        per_session_counts = []
        for sid in sids:
            rows = _query_directives_for_session(sid)
            custom_rows = [r for r in rows if r.get("action") == "custom"]
            per_session_counts.append(len(custom_rows))
        assert sum(per_session_counts) == 3, (
            f"expected 3 directives total across 3 sessions, got {per_session_counts}"
        )
    finally:
        _delete_custom_directive_by_fingerprint(fp)


def test_custom_directive_by_flavor_skips_sub_agents() -> None:
    """action=custom with a flavor reaches the root alone, and answers 404
    when only a sub-agent is live; shutdown_flavor still stops sub-agents."""
    flavor = f"test-dir-subagent-{uuid.uuid4().hex[:6]}"
    fp = _unique_fingerprint()
    root = _start_session(flavor)
    child = _start_session(flavor, parent=root)
    code, _ = _register_directive(flavor, fp, name="test_action")
    assert code == 200
    custom = {
        "action": "custom",
        "directive_name": "test_action",
        "fingerprint": fp,
        "flavor": flavor,
    }

    def actions(sid: str) -> list[str]:
        return [r["action"] for r in _query_directives_for_session(sid)]

    try:
        code, body = _post_directive_action(custom)
        assert code == 201, f"create flavor directive returned {code}: {body}"
        assert (actions(root), actions(child)) == (["custom"], [])

        post_event(make_event(root, flavor, "session_end"))
        wait_until(
            lambda: get_session(root)["session"]["state"] == "closed",
            timeout=10,
            msg=f"session {root} did not close",
        )
        code, body = _post_directive_action(custom)
        assert code == 404, f"expected 404, got {code}: {body}"
        assert actions(child) == []

        code, body = _post_directive_action(
            {"action": "shutdown_flavor", "flavor": flavor}
        )
        assert code == 201, f"flavor stop returned {code}: {body}"
        assert actions(child) == ["shutdown"]
    finally:
        _delete_custom_directive_by_fingerprint(fp)


def test_pending_stop_marks_only_the_session_it_is_for() -> None:
    """has_pending_directive follows delivery: two runs of a flavor each get
    their own row from shutdown_flavor, and collecting one run's stop
    clears that run's flag and not the other's."""
    flavor = f"test-dir-pending-{uuid.uuid4().hex[:6]}"
    first, second = _start_session(flavor), _start_session(flavor)

    def pending() -> tuple[bool, bool]:
        return tuple(
            get_session(sid)["session"]["has_pending_directive"]
            for sid in (first, second)
        )

    assert pending() == (False, False)
    code, body = _post_directive_action({"action": "shutdown_flavor", "flavor": flavor})
    assert code == 201, f"flavor stop returned {code}: {body}"
    assert pending() == (True, True)

    envelope = post_event(make_event(first, flavor, "post_call", tokens_total=10))
    assert envelope["directive"]["action"] == "shutdown"
    assert pending() == (False, True)


def test_a_directive_for_an_unknown_session_is_refused() -> None:
    """A well-formed session id that no session has: 404, and no row that
    a session started under that id later would receive."""
    flavor = f"test-dir-unknown-{uuid.uuid4().hex[:6]}"
    fp = _unique_fingerprint("unknown")
    assert _register_directive(flavor, fp, "reload")[0] == 200
    unknown = str(uuid.uuid4())
    try:
        for request in (
            {"action": "shutdown"},
            {"action": "custom", "directive_name": "reload", "fingerprint": fp},
        ):
            code, body = _post_directive_action({**request, "session_id": unknown})
            assert (code, body) == (404, {"error": "session not found"})
        assert _query_directives_for_session(unknown) == []
    finally:
        _delete_custom_directive_by_fingerprint(fp)


def test_custom_directive_unknown_fingerprint() -> None:
    """action=custom with an unregistered fingerprint returns 422 and creates no rows."""
    flavor = f"test-dir-422-{uuid.uuid4().hex[:6]}"
    sid = _start_session(flavor)

    bogus_fp = _unique_fingerprint("bogus")

    code, body = _post_directive_action(
        {
            "action": "custom",
            "directive_name": "ghost",
            "fingerprint": bogus_fp,
            "session_id": sid,
        }
    )
    assert code == 422, f"expected 422, got {code}: {body}"
    assert "unknown directive fingerprint" in body.get("error", "")

    rows = _query_directives_for_session(sid)
    custom_rows = [r for r in rows if r.get("action") == "custom"]
    assert len(custom_rows) == 0, (
        f"expected 0 directive rows on 422 path, got {len(custom_rows)}"
    )


def test_directive_result_appears_in_timeline() -> None:
    """A directive_result event posted via ingestion shows up in the
    session timeline AND its directive metadata fields land in the
    events.payload column so the dashboard can render them.
    """
    flavor = f"test-dir-result-{uuid.uuid4().hex[:6]}"
    sid = _start_session(flavor)

    post_event(
        make_event(
            sid,
            flavor,
            "directive_result",
            directive_name="clear_cache",
            directive_action="custom",
            directive_status="success",
            result={"cleared": True},
        )
    )

    def _has_directive_result_with_payload() -> bool:
        try:
            detail = get_session(sid)
        except Exception:
            return False
        for ev in session_events(detail):
            if ev.get("event_type") != "directive_result":
                continue
            payload = ev.get("payload") or {}
            if payload.get("directive_status") == "success":
                return True
        return False

    wait_until(
        _has_directive_result_with_payload,
        timeout=10,
        msg=(
            f"directive_result event with non-empty payload did not "
            f"appear for session {sid}"
        ),
    )

    detail = get_session(sid)
    result_events = [
        ev
        for ev in session_events(detail)
        if ev.get("event_type") == "directive_result"
    ]
    assert len(result_events) >= 1, (
        f"expected at least one directive_result event, got {result_events}"
    )

    # Find the event we just posted (newest) and assert payload fields
    latest = result_events[-1]
    payload = latest.get("payload") or {}
    assert payload.get("directive_name") == "clear_cache", (
        f"expected payload.directive_name=clear_cache, got {payload}"
    )
    assert payload.get("directive_status") == "success", (
        f"expected payload.directive_status=success, got {payload}"
    )
    assert payload.get("directive_action") == "custom", (
        f"expected payload.directive_action=custom, got {payload}"
    )
    result = payload.get("result")
    assert isinstance(result, dict) and result.get("cleared") is True, (
        f"expected payload.result.cleared=True, got {result}"
    )


# test_shutdown_directive_delivered -- removed.
# Duplicate of test_killswitch.py::test_single_agent_kill, which already
# verifies the same flow: POST shutdown → POST event → directive in
# envelope → directive marked delivered.


def test_directive_last_seen_updated() -> None:
    """Re-syncing a known fingerprint bumps last_seen_at."""
    flavor = f"test-dir-seen-{uuid.uuid4().hex[:6]}"
    fp = _unique_fingerprint()

    code, _ = _register_directive(flavor, fp, name="seen_test")
    assert code == 200

    try:
        code, body = _list_custom_directives(flavor)
        assert code == 200
        match = next(
            (d for d in body["directives"] if d["fingerprint"] == fp),
            None,
        )
        assert match is not None, "registered directive missing from list"
        first_last_seen = match["last_seen_at"]

        # Poll-and-resync until last_seen_at advances. Replaces a fixed
        # time.sleep(1.1) -- we want to wait JUST long enough for the
        # NOW() value inside the SyncDirectives transaction to be
        # strictly greater than first_last_seen, and no longer. This
        # is much faster than the worst case of the old fixed sleep,
        # and removes a flake source from the suite.
        latest: dict[str, Any] = {}

        def _resync_and_check() -> bool:
            nonlocal latest
            code_, _body = _sync_directives(flavor, [fp])
            if code_ != 200:
                return False
            code_, body_ = _list_custom_directives(flavor)
            if code_ != 200:
                return False
            for d in body_.get("directives", []):
                if d["fingerprint"] == fp:
                    latest = d
                    return instant(d["last_seen_at"]) > instant(first_last_seen)
            return False

        wait_until(
            _resync_and_check,
            timeout=5,
            interval=0.2,
            msg="last_seen_at did not advance after re-sync",
        )

        match2 = latest
        assert match2 is not None
        assert instant(match2["last_seen_at"]) > instant(first_last_seen), (
            f"expected last_seen_at to advance after sync, "
            f"first={first_last_seen} second={match2['last_seen_at']}"
        )
    finally:
        _delete_custom_directive_by_fingerprint(fp)


def test_directive_filter_by_flavor() -> None:
    """GET /v1/directives/custom?flavor=X returns only that flavor's directives."""
    flavor_a = f"test-dir-fa-{uuid.uuid4().hex[:6]}"
    flavor_b = f"test-dir-fb-{uuid.uuid4().hex[:6]}"
    fp_a = _unique_fingerprint("a")
    fp_b = _unique_fingerprint("b")

    code, _ = _register_directive(flavor_a, fp_a, name="action_a")
    assert code == 200
    code, _ = _register_directive(flavor_b, fp_b, name="action_b")
    assert code == 200

    try:
        code, body = _list_custom_directives(flavor_a)
        assert code == 200
        fingerprints = {d["fingerprint"] for d in body["directives"]}
        assert fp_a in fingerprints
        assert fp_b not in fingerprints, (
            f"flavor=a filter leaked flavor=b: {fingerprints}"
        )

        code, body = _list_custom_directives(flavor_b)
        assert code == 200
        fingerprints = {d["fingerprint"] for d in body["directives"]}
        assert fp_b in fingerprints
        assert fp_a not in fingerprints, (
            f"flavor=b filter leaked flavor=a: {fingerprints}"
        )
    finally:
        _delete_custom_directive_by_fingerprint(fp_a)
        _delete_custom_directive_by_fingerprint(fp_b)


@pytest.mark.parametrize(
    "path, body_factory",
    [
        (
            "/v1/directives/sync",
            lambda: {
                "flavor": "test-noauth",
                "directives": [
                    {"name": "x", "fingerprint": _unique_fingerprint()},
                ],
            },
        ),
        (
            "/v1/directives/register",
            lambda: {
                "flavor": "test-noauth",
                "directives": [
                    {
                        "fingerprint": _unique_fingerprint(),
                        "name": "x",
                        "flavor": "test-noauth",
                        "parameters": {},
                    }
                ],
            },
        ),
    ],
    ids=["sync", "register"],
)
def test_sensor_endpoint_requires_auth(
    path: str,
    body_factory: Any,
) -> None:
    """Both sensor-facing endpoints (/v1/directives/sync and
    /v1/directives/register) reject requests without a bearer token.
    Merged from
    test_sync_endpoint_requires_auth + test_register_endpoint_requires_auth.
    """
    code, resp = _post_json(path, body_factory(), bearer=None)
    assert code == 401, f"expected 401 without bearer token, got {code}: {resp}"
