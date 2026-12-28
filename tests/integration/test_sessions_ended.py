"""``sessions_ended`` beside the worker that ends the sessions.

A test that reads what a run stored last waits for ``sessions_ended``. The
worker closes a session's row before it stores the ``session_end`` event
that closed it, so the closed row alone is not yet an answer. The test puts
a row in that state itself, whatever the worker's timing. Requires the dev
stack.
"""

from __future__ import annotations

import uuid

from .conftest import (
    delete_flavor_data,
    exec_sql,
    get_session_event_count,
    make_event,
    post_event,
    sessions_ended,
    wait_until,
)

# Room for the worker to store one event on a loaded runner (milliseconds
# on the dev stack).
PROCESSING_TIMEOUT_SECS = 15.0


def test_a_closed_session_has_ended_once_its_end_is_stored() -> None:
    sid = str(uuid.uuid4())
    flavor = f"test-sessions-ended-{uuid.uuid4().hex[:8]}"
    try:
        assert not sessions_ended(flavor, 1)
        post_event(make_event(sid, flavor, "session_start", agent_name=flavor))
        wait_until(
            lambda: get_session_event_count(sid) == 1,
            timeout=PROCESSING_TIMEOUT_SECS,
            msg=f"session_start of session {sid} stored",
        )
        assert not sessions_ended(flavor, 1)

        exec_sql(
            "UPDATE sessions SET state = 'closed', ended_at = NOW() "
            "WHERE session_id = :'sid'::uuid",
            sid=sid,
        )
        assert not sessions_ended(flavor, 1)

        post_event(make_event(sid, flavor, "session_end", agent_name=flavor))
        wait_until(
            lambda: sessions_ended(flavor, 1),
            timeout=PROCESSING_TIMEOUT_SECS,
            msg=f"session {sid} ended",
        )
        assert get_session_event_count(sid) == 2
        assert not sessions_ended(flavor, 2)
    finally:
        delete_flavor_data(flavor)
