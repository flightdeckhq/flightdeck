"""The SQL helpers of ``tests/shared/fixtures.py`` on SQLite.

The suite reads and writes the database of the stack under test through
``exec_sql`` and ``query_rows``. On Postgres they run psql; on SQLite
they translate the psql statement, or run the statement the caller gave
for SQLite, on the binary's database file. These tests pin the
translation (what it rewrites, what it refuses) and run the SQLite path
of every helper on a database built from the SQLite migrations, so that
path is covered whichever backend the stack itself uses. The tests of a
refused statement run on the stack's own database, because each backend
refuses in its own way. None touches a row of the stack.
"""

from __future__ import annotations

import os
import pathlib
import sqlite3
import subprocess
import traceback
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

import pytest

from ..shared import fixtures

MIGRATIONS = (
    pathlib.Path(__file__).resolve().parents[2] / "storage" / "migrations" / "sqlite"
)
NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now'"
# What a statement the database refused raises, on Postgres and on SQLite.
REFUSED = (subprocess.CalledProcessError, sqlite3.Error)


@pytest.mark.parametrize(
    ("psql", "bindings", "statement", "params"),
    [
        (
            "UPDATE sessions SET state = :'state' WHERE session_id = :'sid'::uuid",
            {"state": "lost", "sid": "s-1"},
            "UPDATE sessions SET state = :state WHERE session_id = :sid",
            {"state": "lost", "sid": "s-1"},
        ),
        (
            "SELECT COUNT(*) FROM sessions WHERE tokens_used = :tokens",
            {"tokens": "25"},
            "SELECT COUNT(*) FROM sessions WHERE tokens_used = :tokens",
            {"tokens": 25},
        ),
        (
            (
                "SELECT COALESCE(context::text, 'NULL'), token_id::text, x::int, y::bigint,"
                " '[]'::json, z::jsonb FROM sessions"
            ),
            {},
            "SELECT COALESCE(context, 'NULL'), token_id, x, y, '[]', z FROM sessions",
            {},
        ),
        (
            "UPDATE sessions SET started_at = :'ts'::timestamptz WHERE flavor = :'f'",
            {"ts": "2026-11-07T14:34:56.789999+02:00", "f": "a"},
            "UPDATE sessions SET started_at = :ts__ts WHERE flavor = :f",
            {"ts__ts": "2026-11-07T12:34:56.789Z", "f": "a"},
        ),
        (
            (
                "UPDATE sessions SET ended_at = NOW(), last_seen_at = NOW() - INTERVAL"
                " '24 hours' + INTERVAL '10.5 seconds'"
            ),
            {},
            (
                f"UPDATE sessions SET ended_at = {NOW}), last_seen_at = {NOW},"
                " '-24 hours', '+10.5 seconds')"
            ),
            {},
        ),
        (
            "SELECT payload->>'close_reason', 'a :b ::uuid NOW()' FROM events",
            {},
            "SELECT payload->>'close_reason', 'a :b ::uuid NOW()' FROM events",
            {},
        ),
    ],
    ids=["bindings", "raw-number", "casts", "timestamp", "now", "literals"],
)
def test_translation_rewrites(
    psql: str, bindings: dict[str, object], statement: str, params: dict[str, object]
) -> None:
    assert fixtures.translate_to_sqlite(psql, bindings) == (statement, params)


@pytest.mark.parametrize(
    "psql",
    [
        "SELECT COUNT(*) FROM sessions WHERE session_id = ANY(:'ids'::uuid[])",
        "SELECT id FROM events WHERE event_type = ANY(string_to_array(:'ids', ','))",
        "SELECT COALESCE(json_agg(row_to_json(d)), '[]'::json) FROM directives d",
        "SELECT EXTRACT(EPOCH FROM (ended_at - last_seen_at)) FROM sessions",
        "SELECT to_char(occurred_at, 'YYYY') FROM events",
        "SELECT clock_timestamp()",
        "SELECT count(*) FROM otlp_spans WHERE trace_id = decode(:'ids', 'hex')",
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint",
        "UPDATE sessions SET last_seen_at = NOW() - CAST(:'ids' AS interval)",
        "SELECT NOW() - last_seen_at FROM sessions",
        "SELECT last_seen_at + INTERVAL '1 hour' FROM sessions",
        "SELECT started_at::date FROM sessions",
        "SELECT 1 FROM sessions o WHERE o.flavor IS DISTINCT FROM :'ids'",
        "DELETE FROM agents a USING sessions s WHERE a.agent_id = s.agent_id",
        "WITH gone AS (DELETE FROM sessions RETURNING agent_id) DELETE FROM agents",
        "SELECT 1 FROM sessions WHERE session_id = :'ids' FOR NO KEY UPDATE",
        "INSERT INTO sessions (session_id) VALUES (gen_random_uuid())",
        "DELETE FROM events; DELETE FROM sessions",
    ],
)
def test_translation_refuses_what_it_does_not_cover(psql: str) -> None:
    with pytest.raises(ValueError, match="sqlite="):
        fixtures.translate_to_sqlite(psql, {"ids": "a,b"})


def test_translation_refuses_a_boolean_where_a_number_is_bound() -> None:
    with pytest.raises(TypeError, match="must be a number"):
        fixtures.translate_to_sqlite("SELECT 1 WHERE tokens_used = :n", {"n": True})


def test_translation_names_a_missing_binding() -> None:
    with pytest.raises(ValueError, match="no binding for :sid"):
        fixtures.translate_to_sqlite("SELECT 1 WHERE 'x' = :'sid'", {})


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ("2026-11-07T12:34:56.789999Z", "2026-11-07T12:34:56.789Z"),
        ("2026-11-07 12:34:56.7+00", "2026-11-07T12:34:56.700Z"),
        ("2026-11-07T12:34:56", "2026-11-07T12:34:56.000Z"),
        (
            datetime(2026, 11, 7, 14, 34, 56, 1999, tzinfo=UTC),
            "2026-11-07T14:34:56.001Z",
        ),
    ],
)
def test_sqlite_timestamp_cuts_to_the_stored_layout(
    value: str | datetime, stored: str
) -> None:
    assert fixtures.sqlite_timestamp(value) == stored


@pytest.fixture
def sqlite_db(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[pathlib.Path]:
    """A database with the binary's SQLite schema that the helpers treat
    as the stack's for the duration of the test."""
    path = tmp_path / "flightdeck.db"
    conn = sqlite3.connect(path)
    try:
        for migration in sorted(MIGRATIONS.glob("*.up.sql")):
            conn.executescript(migration.read_text())
    finally:
        conn.close()
    monkeypatch.setattr(fixtures, "SQLITE_DB", str(path))
    monkeypatch.setattr(fixtures, "_sqlite_schema_cache", None)
    yield path


def _session_ids(agent_id: str) -> list[str]:
    rows = fixtures.query_rows(
        "SELECT session_id FROM sessions WHERE agent_id = :'aid'::uuid ORDER BY started_at",
        aid=agent_id,
    )
    return [row["session_id"] for row in rows]


def test_exec_sql_prints_rows_the_way_psql_does(sqlite_db: pathlib.Path) -> None:
    agent_id = fixtures.create_drifted_agent(
        agent_name=f"sql-helpers-{uuid.uuid4().hex[:8]}", actual_sessions=2
    )
    out = fixtures.exec_sql(
        "SELECT state, ended_at, tokens_used FROM sessions "
        "WHERE agent_id = :'aid'::uuid AND tokens_used = :tokens ORDER BY started_at",
        aid=agent_id,
        tokens=100,
    )
    # One line per row, columns joined by "|", NULL as the empty string.
    assert out == "closed||100\nclosed||100"
    assert fixtures.exec_sql("SELECT 1 WHERE 1 = 0") == ""


def test_query_rows_decodes_json_and_boolean_columns(sqlite_db: pathlib.Path) -> None:
    agent_id = fixtures.create_drifted_agent(
        agent_name=f"sql-helpers-{uuid.uuid4().hex[:8]}", actual_sessions=1
    )
    (sid,) = _session_ids(agent_id)
    fixtures.exec_sql(
        "UPDATE sessions SET capture_prompts = TRUE, last_seen_at = NOW() - INTERVAL '31 minutes'"
        " WHERE session_id = :'sid'::uuid",
        sid=sid,
    )
    fixtures.exec_sql(
        "INSERT INTO events (session_id, flavor, event_type, has_content, payload)"
        " VALUES (:'sid'::uuid, 'drift-test-flavor', 'session_end', FALSE,"
        ' \'{"close_reason": "orphan_timeout"}\')',
        sid=sid,
    )

    (session,) = fixtures.query_rows(
        "SELECT session_id, context, capture_prompts, started_at, last_seen_at,"
        " ended_at IS NOT NULL AS ended FROM sessions WHERE session_id = :'sid'::uuid",
        sid=sid,
    )
    assert session["session_id"] == sid
    assert session["context"] == {}
    assert session["capture_prompts"] is True
    assert not session["ended"]
    silent = datetime.fromisoformat(session["started_at"]) - datetime.fromisoformat(
        session["last_seen_at"]
    )
    assert timedelta(minutes=29) < silent < timedelta(minutes=31)

    (event,) = fixtures.query_rows(
        "SELECT * FROM events WHERE session_id = :'sid'::uuid", sid=sid
    )
    assert event["has_content"] is False
    assert event["payload"] == {"close_reason": "orphan_timeout"}
    reason = fixtures.exec_sql(
        "SELECT payload->>'close_reason' FROM events WHERE session_id = :'sid'::uuid",
        sid=sid,
    )
    assert reason == "orphan_timeout"


def test_directive_helpers_read_the_directives_table(sqlite_db: pathlib.Path) -> None:
    sid = str(uuid.uuid4())
    fixtures.exec_sql(
        "INSERT INTO directives (session_id, flavor, action, reason, issued_by)"
        " VALUES (:'sid'::uuid, :'flavor', 'shutdown', 'test', 'policy_evaluator')",
        sid=sid,
        flavor="sql-helpers",
    )
    (directive,) = fixtures.query_directives(sid)
    assert directive["action"] == "shutdown"
    assert directive["delivered_at"] is None
    assert not fixtures.directive_has_delivered_at(directive["id"])
    fixtures.exec_sql(
        "UPDATE directives SET delivered_at = NOW() WHERE id = :'id'::uuid",
        id=directive["id"],
    )
    assert fixtures.directive_has_delivered_at(directive["id"])


def test_drifted_agent_round_trip(sqlite_db: pathlib.Path) -> None:
    agent_id = fixtures.create_drifted_agent(
        agent_name=f"sql-helpers-{uuid.uuid4().hex[:8]}",
        actual_sessions=3,
        actual_tokens_per_session=7,
        counter_overrides={
            "total_sessions": 99,
            "first_seen_at": "2026-01-02T03:04:05Z",
        },
        last_seen_in_future=True,
    )
    rollup = fixtures.get_agent_rollup(agent_id)
    assert rollup is not None
    assert rollup["total_sessions"] == 99
    assert rollup["total_tokens"] == 3 * 7 + 999_999
    assert rollup["first_seen_at"] == "2026-01-02T03:04:05.000Z"
    assert datetime.fromisoformat(rollup["last_seen_at"]) > datetime.now(UTC)
    assert len(_session_ids(agent_id)) == 3

    fixtures.delete_drifted_agent(agent_id)
    assert fixtures.get_agent_rollup(agent_id) is None
    assert _session_ids(agent_id) == []


def test_flavor_cleanup_removes_only_the_flavors_agents(
    sqlite_db: pathlib.Path,
) -> None:
    """The agent whose every session carries the flavor goes with them;
    one that another flavor's session still references stays."""
    only = fixtures.create_drifted_agent(
        agent_name=f"sql-helpers-only-{uuid.uuid4().hex[:8]}", actual_sessions=2
    )
    shared = fixtures.create_drifted_agent(
        agent_name=f"sql-helpers-shared-{uuid.uuid4().hex[:8]}", actual_sessions=2
    )
    kept_session = _session_ids(shared)[0]
    fixtures.exec_sql(
        "UPDATE sessions SET flavor = 'sql-helpers-other' WHERE session_id = :'sid'::uuid",
        sid=kept_session,
    )

    fixtures.delete_flavor_data("drift-test-flavor")

    assert fixtures.get_agent_rollup(only) is None
    assert fixtures.get_agent_rollup(shared) is not None
    assert _session_ids(shared) == [kept_session]
    assert _session_ids(only) == []


def _insert_event(session_id: str, flavor: str, event_type: str) -> None:
    fixtures.exec_sql(
        "INSERT INTO events (session_id, flavor, event_type)"
        " VALUES (:'sid'::uuid, :'flavor', :'type')",
        sid=session_id,
        flavor=flavor,
        type=event_type,
    )


def test_flavor_cleanup_finds_events_that_carry_no_flavor(
    sqlite_db: pathlib.Path,
) -> None:
    """A heartbeat's event has an empty flavor; it goes with its session."""
    agent_id = fixtures.create_drifted_agent(
        agent_name=f"sql-helpers-{uuid.uuid4().hex[:8]}", actual_sessions=1
    )
    (sid,) = _session_ids(agent_id)
    _insert_event(sid, "", "heartbeat")

    fixtures.delete_flavor_data("drift-test-flavor")

    assert _session_ids(agent_id) == []
    assert fixtures.exec_sql("SELECT COUNT(*) FROM events") == "0"


def test_flavor_cleanup_warns_about_sessions_it_cannot_delete(
    sqlite_db: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session that another flavor's session names as its parent stays,
    and the cleanup says so instead of failing the test that called it."""
    agent_id = fixtures.create_drifted_agent(
        agent_name=f"sql-helpers-{uuid.uuid4().hex[:8]}", actual_sessions=2
    )
    parent, child = _session_ids(agent_id)
    fixtures.exec_sql(
        "UPDATE sessions SET flavor = 'sql-helpers-child',"
        " parent_session_id = :'parent'::uuid WHERE session_id = :'child'::uuid",
        parent=parent,
        child=child,
    )
    monkeypatch.setattr(fixtures, "FLAVOR_CLEANUP_TIMEOUT_SECS", 0.1)

    with pytest.warns(RuntimeWarning, match="drift-test-flavor could not be deleted"):
        fixtures.delete_flavor_data("drift-test-flavor")

    assert _session_ids(agent_id) == [parent, child]


def test_a_refused_statement_raises_and_says_why() -> None:
    with pytest.raises(REFUSED) as refused:
        fixtures.exec_sql("SELECT no_such_column FROM sessions")
    # The text pytest prints for the failure, notes included.
    assert "no_such_column" in "".join(traceback.format_exception_only(refused.value))


@pytest.mark.postgres_only("SQLite keeps an id as text and refuses none")
@pytest.mark.parametrize(
    "read",
    [
        fixtures.query_directives,
        fixtures.directive_has_delivered_at,
        fixtures.get_agent_rollup,
    ],
)
def test_a_reader_does_not_take_a_refusal_for_an_empty_answer(
    read: Callable[[str], object],
) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        read("not-a-uuid")


def test_flavor_cleanup_raises_on_a_statement_the_schema_does_not_take(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the refusal the worker causes is repeated; this one would stay
    refused, and leave rows behind in every run."""
    monkeypatch.setattr(
        fixtures,
        "FLAVOR_CLEANUP_SQL",
        ("DELETE FROM no_such_table WHERE flavor = :'flavor'",),
    )
    with pytest.raises(REFUSED):
        fixtures.delete_flavor_data(f"sql-helpers-{uuid.uuid4().hex[:8]}")


def test_flavor_cleanup_raises_when_the_database_cannot_be_reached(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if fixtures.SQLITE_DB:
        monkeypatch.setattr(fixtures, "SQLITE_DB", str(tmp_path / "absent.db"))
    else:
        monkeypatch.setattr(fixtures, "POSTGRES_DB", "no_such_database")
    with pytest.raises(REFUSED):
        fixtures.delete_flavor_data(f"sql-helpers-{uuid.uuid4().hex[:8]}")


def test_several_sqlite_statements_apply_together_or_not_at_all(
    sqlite_db: pathlib.Path,
) -> None:
    agent_id = fixtures.create_drifted_agent(
        agent_name=f"sql-helpers-{uuid.uuid4().hex[:8]}", actual_sessions=1
    )
    with pytest.raises(sqlite3.IntegrityError):
        fixtures.exec_sql(
            "SELECT 1",
            sqlite=(
                "UPDATE agents SET total_tokens = 1 WHERE agent_id = :aid",
                # Refused: the agent's session still references it.
                "DELETE FROM agents WHERE agent_id = :aid",
            ),
            aid=agent_id,
        )
    rollup = fixtures.get_agent_rollup(agent_id)
    assert rollup is not None and rollup["total_tokens"] != 1


def test_row_locks_are_refused(sqlite_db: pathlib.Path) -> None:
    with (
        pytest.raises(RuntimeError, match="postgres_only"),
        fixtures.session_row_locked(str(uuid.uuid4())),
    ):
        pass


def test_a_stack_on_sqlite_names_no_postgres_container() -> None:
    """The seeder's psql calls have no SQLite path; with the container
    name blank docker refuses them, so they cannot reach the dev
    stack's database."""
    if fixtures.SQLITE_DB:
        assert fixtures.POSTGRES_CONTAINER == ""
    else:
        assert fixtures.POSTGRES_CONTAINER


@pytest.mark.parametrize(
    ("base_url", "test_db", "sqlite_db", "container", "refused_for"),
    [
        # The dev stack, its database named (by the state file or the
        # environment), however the address is spelled.
        ("http://localhost:4000", "flightdeck", "", "docker-postgres-1", None),
        ("http://localhost:4000/", "flightdeck", "", "docker-postgres-1", None),
        ("http://127.0.0.1:4000", "flightdeck", "", "docker-postgres-1", None),
        ("http://localhost:4000", "", "/tmp/fd/data/flightdeck.db", "", None),
        # The dev stack's address with no database named: nothing says
        # which database whatever listens there uses.
        ("http://localhost:4000", "", "", "docker-postgres-1", "no dev stack state"),
        ("http://127.0.0.1:4000/", "", "", "docker-postgres-1", "no dev stack state"),
        # A stack of its own with its database named.
        ("http://localhost:4100", "fd_my_db", "", "docker-postgres-1", None),
        ("http://localhost:4100", "", "/tmp/fd/data/flightdeck.db", "", None),
        # A stack of its own with a Postgres container of its own may
        # call its database flightdeck too.
        ("http://localhost:4410", "flightdeck", "", "fd2-postgres-1", None),
        # A stack of its own with no database named.
        ("http://localhost:4100", "", "", "docker-postgres-1", "neither"),
        ("http://127.0.0.1:4110/", "", "", "docker-postgres-1", "neither"),
        ("http://example.test:4000", "", "", "docker-postgres-1", "neither"),
        # A stack of its own pointed at the dev stack's own database.
        (
            "http://localhost:4100",
            "flightdeck",
            "",
            "docker-postgres-1",
            "dev stack's own database",
        ),
        (
            "http://127.0.0.1:4110/",
            "flightdeck",
            "",
            "docker-postgres-1",
            "dev stack's own database",
        ),
        # Two databases named for one stack.
        (
            "http://localhost:4100",
            "fd_my_db",
            "/tmp/fd/data/flightdeck.db",
            "docker-postgres-1",
            "both set",
        ),
    ],
)
def test_a_stack_must_name_its_database(
    base_url: str, test_db: str, sqlite_db: str, container: str, refused_for: str | None
) -> None:
    error = fixtures.stack_configuration_error(base_url, test_db, sqlite_db, container)
    if refused_for is None:
        assert error is None
        return
    assert error is not None
    assert refused_for in error
    assert "FLIGHTDECK_TEST_DB" in error
    assert "FLIGHTDECK_TEST_SQLITE_DB" in error


def test_the_state_file_holds_the_dev_stacks_settings(tmp_path: pathlib.Path) -> None:
    state_file = tmp_path / "stack.env"
    state_file.write_text(
        "# The running dev stack\n"
        "FLIGHTDECK_DEV_MODE=sqlite\n"
        "FLIGHTDECK_TEST_BASE_URL=http://localhost:4000\n"
        "FLIGHTDECK_TEST_WORKER_LOG=/repo/.dev/flightdeck.log\n"
        "FLIGHTDECK_TEST_WORKER_CONTAINER=\n"
        "FLIGHTDECK_TEST_SQLITE_DB=/state/a=b/flightdeck.db\n",
        encoding="utf-8",
    )
    assert fixtures.read_stack_state(str(state_file)) == {
        "FLIGHTDECK_TEST_BASE_URL": "http://localhost:4000",
        "FLIGHTDECK_TEST_WORKER_LOG": "/repo/.dev/flightdeck.log",
        "FLIGHTDECK_TEST_WORKER_CONTAINER": "",
        # Only the first "=" separates the name from the value.
        "FLIGHTDECK_TEST_SQLITE_DB": "/state/a=b/flightdeck.db",
    }
    assert fixtures.read_stack_state(str(tmp_path / "absent.env")) == {}


def test_the_state_file_describes_the_dev_stack_only() -> None:
    """A run against a stack of its own must not pick up the dev
    stack's database, and the environment wins over the state file."""
    state = {
        "FLIGHTDECK_TEST_SQLITE_DB": "/state/flightdeck.db",
        "FLIGHTDECK_TEST_WORKER_LOG": "/repo/.dev/flightdeck.log",
    }
    on_dev = fixtures.stack_settings("http://localhost:4000/", {"HOME": "/h"}, state)
    assert on_dev == state
    overridden = fixtures.stack_settings(
        "http://127.0.0.1:4000",
        {"FLIGHTDECK_TEST_WORKER_LOG": "/elsewhere.log", "PATH": "/bin"},
        state,
    )
    assert overridden == {
        "FLIGHTDECK_TEST_SQLITE_DB": "/state/flightdeck.db",
        "FLIGHTDECK_TEST_WORKER_LOG": "/elsewhere.log",
    }
    elsewhere = fixtures.stack_settings(
        "http://localhost:4100", {"FLIGHTDECK_TEST_DB": "fd_my_db"}, state
    )
    assert elsewhere == {"FLIGHTDECK_TEST_DB": "fd_my_db"}


def test_no_worker_container_is_assumed() -> None:
    """The flightdeck binary has no worker container. Only a stack that
    names one (the split test stack) has its worker paused; a default
    would pause a container some other stack depends on."""
    # The dev stack's state file names none, so only the environment can.
    named = os.environ.get("FLIGHTDECK_TEST_WORKER_CONTAINER", "")
    assert fixtures.WORKER_CONTAINER == named


def test_reading_the_worker_log_needs_a_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fixtures, "WORKER_LOG_FILE", "")
    monkeypatch.setattr(fixtures, "WORKER_CONTAINER", "")
    with pytest.raises(RuntimeError, match="FLIGHTDECK_TEST_WORKER_LOG"):
        fixtures.worker_log_lines("anything")


def test_a_missing_database_file_is_not_created(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "absent.db"
    monkeypatch.setattr(fixtures, "SQLITE_DB", str(missing))
    with pytest.raises(sqlite3.OperationalError):
        fixtures.exec_sql("SELECT 1")
    assert not missing.exists()
