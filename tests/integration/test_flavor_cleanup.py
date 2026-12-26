"""``delete_flavor_data`` beside a worker that is still writing.

Most tests delete what they stored through ``delete_flavor_data``. The
worker writes a session's row before it stores the event that changed it,
so a cleanup can start with an insert still to come. An event that lands
after the cleanup deleted the flavor's events keeps its session from being
deleted, on SQLite with an error and on Postgres with nothing but the rows
left behind. The first test puts the worker's insert exactly there. The
second covers the one event a flavor alone does not find. Requires the dev
stack.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from ..shared import fixtures
from .conftest import exec_sql, make_event, post_event, post_heartbeat, wait_until

if TYPE_CHECKING:
    import pytest

# Room for the worker to store one event on a loaded runner (milliseconds
# on the dev stack).
PROCESSING_TIMEOUT_SECS = 15.0


def _wait_until_stored(session_id: str, event_type: str) -> None:
    wait_until(
        lambda: (
            exec_sql(
                "SELECT COUNT(*) FROM events WHERE session_id = :'sid'::uuid "
                "AND event_type = :'type'",
                sid=session_id,
                type=event_type,
            )
            == "1"
        ),
        timeout=PROCESSING_TIMEOUT_SECS,
        msg=f"{event_type} of session {session_id} stored",
    )


def _start_run() -> tuple[str, str, str]:
    """A stored session: its id, its flavor and the id of its agent, both
    the session's own."""
    sid = str(uuid.uuid4())
    flavor = f"test-flavor-cleanup-{uuid.uuid4().hex[:8]}"
    start = make_event(sid, flavor, "session_start", agent_name=flavor)
    post_event(start)
    _wait_until_stored(sid, "session_start")
    return sid, flavor, start["agent_id"]


def _rows_left(session_id: str, agent_id: str) -> dict[str, int]:
    return {
        table: int(
            exec_sql(
                f"SELECT COUNT(*) FROM {table} WHERE {column} = :'id'::uuid", id=value
            )
        )
        for table, column, value in (
            ("events", "session_id", session_id),
            ("sessions", "session_id", session_id),
            ("agents", "agent_id", agent_id),
        )
    }


def test_an_event_stored_between_the_deletes_does_not_keep_its_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, flavor, agent_id = _start_run()
    ends: list[str] = []

    def exec_sql_then_end(sql: str, **kwargs: Any) -> str:
        out = exec_sql(sql, **kwargs)
        if sql.startswith("DELETE FROM events") and not ends:
            ends.append(sid)
            post_event(make_event(sid, flavor, "session_end", agent_name=flavor))
            _wait_until_stored(sid, "session_end")
        return out

    monkeypatch.setattr(fixtures, "exec_sql", exec_sql_then_end)
    fixtures.delete_flavor_data(flavor)

    assert ends == [sid], "the end was not stored between the deletes"
    assert _rows_left(sid, agent_id) == {"events": 0, "sessions": 0, "agents": 0}


def test_a_heartbeat_does_not_keep_its_session() -> None:
    """A heartbeat names its session only, so its event has no flavor."""
    sid, flavor, agent_id = _start_run()
    post_heartbeat(sid)
    _wait_until_stored(sid, "heartbeat")

    fixtures.delete_flavor_data(flavor)

    assert _rows_left(sid, agent_id) == {"events": 0, "sessions": 0, "agents": 0}
