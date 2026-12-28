"""Integration tests for session attachment.

Covers the full end-to-end loop: sensor-facing POST /v1/events
envelope, Postgres state under session_attachments, worker
re-processing of session_start on a terminal row, the attachments of
the GET /v1/sessions/:id response and of the run rows on
GET /v1/sessions and GET /v1/fleet, and the end_reason of those rows
across a run's ends and resumes.

Requires the live stack (`make dev`).
"""

from __future__ import annotations

import json
import logging
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from .conftest import (
    API_URL,
    auth_headers,
    get_session_detail,
    instant,
    make_event,
    post_event,
    wait_for_state,
    wait_until,
)


def _new_session_id() -> str:
    """Produce a unique UUID v4 per test call."""
    return str(uuid.uuid4())


def _start(session_id: str, flavor: str) -> dict:
    """POST a session_start event and return the envelope."""
    return post_event(make_event(session_id, flavor, "session_start"))


def _end(session_id: str, flavor: str) -> None:
    post_event(make_event(session_id, flavor, "session_end"))


def test_session_attachment_new() -> None:
    """First session_start for a brand-new UUID returns attached=false
    and the session exists as active. No session_attachments rows."""
    sid = _new_session_id()
    flavor = "attach-new-flavor"

    resp = _start(sid, flavor)
    assert resp["attached"] is False

    detail = wait_for_state(sid, "active", timeout=10.0)
    assert detail["session"]["state"] == "active"
    # attachments field is present and empty for a fresh session.
    assert detail.get("attachments") == []


def test_session_attachment_reattach() -> None:
    """After session_end, re-posting session_start with the same UUID
    returns attached=true, session_attachments has one row, and the
    session state is back to active."""
    sid = _new_session_id()
    flavor = "attach-reattach-flavor"

    # First run.
    resp1 = _start(sid, flavor)
    assert resp1["attached"] is False
    wait_for_state(sid, "active", timeout=10.0)

    # Close it and wait for the worker to commit closed.
    _end(sid, flavor)
    wait_for_state(sid, "closed", timeout=10.0)

    # Re-attach.
    resp2 = _start(sid, flavor)
    assert resp2["attached"] is True

    # State must flip back to active (ingestion-side revive).
    detail = wait_for_state(sid, "active", timeout=10.0)
    assert len(detail["attachments"]) == 1, (
        f"expected 1 attachment row, got {detail['attachments']}"
    )


def test_session_attachment_multiple() -> None:
    """Three start/end cycles → two attachment rows (the first start
    is the initial create, not an attach). Timestamps are chronological
    and all surface through the API."""
    sid = _new_session_id()
    flavor = "attach-multi-flavor"

    # Three executions: create + attach + attach.
    _start(sid, flavor)
    wait_for_state(sid, "active", timeout=10.0)
    _end(sid, flavor)
    wait_for_state(sid, "closed", timeout=10.0)

    resp2 = _start(sid, flavor)
    assert resp2["attached"] is True
    wait_for_state(sid, "active", timeout=10.0)
    _end(sid, flavor)
    wait_for_state(sid, "closed", timeout=10.0)

    resp3 = _start(sid, flavor)
    assert resp3["attached"] is True
    wait_for_state(sid, "active", timeout=10.0)

    # Poll until both attachment rows are visible -- ingestion writes
    # synchronously but there's still a small DB visibility window.
    def _two_attachments() -> bool:
        detail = get_session_detail(sid)
        return len(detail.get("attachments", [])) == 2

    wait_until(
        _two_attachments,
        timeout=5.0,
        msg=f"expected 2 attachments for {sid}",
    )

    detail = get_session_detail(sid)
    attachments = detail["attachments"]
    assert len(attachments) == 2
    # Chronological: first attachment strictly before second, compared
    # as times (instant: the API trims the fraction's trailing zeros).
    assert instant(attachments[0]) < instant(attachments[1]), attachments


def test_run_rows_carry_the_attachment_times() -> None:
    """The run's row on GET /v1/sessions and on GET /v1/fleet carries the
    same attachment times as the session detail: an empty array before a
    re-attach, the recorded time after it. The run has an agent of its
    own, so its row is among the agent's recent sessions whatever the
    other tests post."""
    sid = _new_session_id()
    flavor = "attach-rows-flavor"
    hostname = f"attach-rows-{sid[:8]}"

    def post(event_type: str) -> dict:
        return post_event(make_event(sid, flavor, event_type, hostname=hostname))

    post("session_start")
    detail = wait_for_state(sid, "active", timeout=10.0)
    agent_id = detail["session"]["agent_id"]
    assert _row_attachments(sid, agent_id) == {"sessions": [], "fleet": []}

    post("session_end")
    wait_for_state(sid, "closed", timeout=10.0)
    assert post("session_start")["attached"] is True

    recorded = get_session_detail(sid)["attachments"]
    assert len(recorded) == 1, recorded
    assert _row_attachments(sid, agent_id) == {"sessions": recorded, "fleet": recorded}


def test_run_rows_carry_the_newest_ends_reason() -> None:
    """The run's row on GET /v1/sessions and on GET /v1/fleet carries the
    end_reason of the run's newest session_end: no field before an end,
    the first end's after it and still while the run is resumed, and the
    later end's after that, also once an older end arrives late."""
    sid = _new_session_id()
    hostname = f"end-reason-{sid[:8]}"
    began = datetime.now(timezone.utc) - timedelta(minutes=10)

    def post(event_type: str, minute: int, **extra: str) -> None:
        # Minutes apart: which end is the newest is decided by the
        # client's timestamps, not by the order of arrival.
        at = (began + timedelta(minutes=minute)).isoformat()
        event = make_event(
            sid,
            "end-reason-flavor",
            event_type,
            client_type="claude_code",
            hostname=hostname,
            timestamp=at,
            **extra,
        )
        post_event(event)

    def reasons() -> dict[str, str | None]:
        rows = _run_rows(sid, agent_id)
        # A row without a reason has no field, not a null one.
        assert all(row.get("end_reason", "absent") for row in rows.values()), rows
        return {name: row.get("end_reason") for name, row in rows.items()}

    def expect(reason: str | None) -> None:
        assert reasons() == {"sessions": reason, "fleet": reason}

    def wait_for_ends(count: int) -> None:
        # The reason is read from the stored end, which the worker writes
        # after it has closed the row: a closed row alone may still show
        # the reason from before.
        def stored() -> bool:
            events = get_session_detail(sid)["events"]
            return sum(e["event_type"] == "session_end" for e in events) == count

        wait_until(stored, msg=f"{count} ends of {sid} were not stored")

    post("session_start", 0)
    agent_id = wait_for_state(sid, "active")["session"]["agent_id"]
    expect(None)

    post("session_end", 2, end_reason="interrupted")
    wait_for_ends(1)
    expect("interrupted")

    post("session_start", 3)
    wait_for_state(sid, "active")
    expect("interrupted")

    post("session_end", 5, close_reason="normal_exit", end_reason="clear")
    wait_for_ends(2)
    expect("clear")

    post("session_end", 1, end_reason="logout")
    wait_for_ends(3)
    expect("clear")


# The API's per_page cap on /v1/fleet, which lists the most recently seen
# agents first.
_FLEET_PAGE_MAX = 200


def _run_rows(session_id: str, agent_id: str) -> dict[str, dict[str, Any]]:
    """The run's row on /v1/sessions and on /v1/fleet."""
    listed = _get_json(f"/v1/sessions?agent_id={agent_id}")["sessions"]
    agents = _get_json(f"/v1/fleet?per_page={_FLEET_PAGE_MAX}")["agents"]
    recent = next(a for a in agents if a["agent_id"] == agent_id)["recent_sessions"]
    return {
        name: next(r for r in runs if r["session_id"] == session_id)
        for name, runs in (("sessions", listed), ("fleet", recent))
    }


def _row_attachments(session_id: str, agent_id: str) -> dict[str, list[str]]:
    """The attachments of the run's row on /v1/sessions and on /v1/fleet."""
    rows = _run_rows(session_id, agent_id)
    return {name: row["attachments"] for name, row in rows.items()}


def _get_json(path: str) -> dict:
    req = urllib.request.Request(f"{API_URL}{path}", headers=auth_headers())
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


def test_session_attachment_invalid_uuid_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Sensor init() with a non-UUID session_id must emit the
    invalid-UUID warning and fall back to auto-generation rather
    than try to post the bad string.

    Runs in-process (same as the sensor unit tests) -- it never hits
    the live stack because it exercises a pure sensor-side guard. The
    test sits under tests/integration/ to colocate it with the other
    attachment tests so the `-k attachment` selector picks up every
    piece of attachment coverage at once.
    """
    import flightdeck_sensor

    flightdeck_sensor.teardown()
    with caplog.at_level(logging.WARNING, logger="flightdeck_sensor"):
        try:
            flightdeck_sensor.init(
                server="http://127.0.0.1:1",
                token="tok",
                session_id="not-a-uuid",
                quiet=True,
            )
            assert flightdeck_sensor._session is not None
            fallback_sid = flightdeck_sensor._session.config.session_id
        finally:
            flightdeck_sensor.teardown()

    # Warning text must match the sensor's init() warning exactly.
    assert any(
        "Custom session_id 'not-a-uuid' is not a valid UUID" in r.message
        for r in caplog.records
    )
    # Fallback must be a valid UUID (not the bad string).
    uuid.UUID(fallback_sid)
    assert fallback_sid != "not-a-uuid"
    # And it must not briefly hold the bad string in between: the
    # warning branch zeroes resolved_session_id before the factory
    # runs, so the only possible final value is the generated UUID.
    # Re-scan log to ensure the "Custom session_id provided" line
    # did NOT fire for the bad string.
    assert not any(
        "Custom session_id provided: 'not-a-uuid'" in r.message for r in caplog.records
    )


# Avoid leaving stale docker state: every test above opens and closes
# session rows explicitly. `tests/integration/conftest.py::_session_lifecycle`
# still posts a best-effort session_end for any session_id seen, so
# the _end() calls above are idempotent.
