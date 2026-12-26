"""Recorded Claude Code OTLP exports land as the OTLP ingest contract says.

Each test replays one recorded scenario (tests/fixtures/otlp/
claude-code-2.1.358, and 2.1.316 for a signed-in user, whom the newer
recordings do not have) into the live stack, as Claude Code sent it
(protobuf gzipped, or OTLP JSON), with a fresh Claude Code session id,
timestamps moved to the moment of the replay and a flavor of its own
(``flightdeck.flavor``, as an operator sets it), then reads the sessions
and events back through the query API: the session ids derived from the
Claude Code session, the parent/child link of a sub-agent, tokens and
the agent-reported cost, the capture contract of
``GET /v1/events/:id/content`` and the dedupe of a session the plugin
already reports. Expected values come from the fixtures, not from the
receiver.
"""

from __future__ import annotations

import gzip
import json
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ..otlp.replay import is_mapped, latest_time_ns, record_attributes, rewrite_logs
from .conftest import (
    API_URL,
    INGESTION_URL,
    TOKEN,
    auth_headers,
    delete_flavor_data,
    get_session_detail,
    make_event,
    post_event,
    session_events,
    wait_until,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "otlp"
VERSION = "claude-code-2.1.358"
# Recorded on a login: its records name the user.
SIGNED_IN_VERSION = "claude-code-2.1.316"
NAMESPACE_FLIGHTDECK = uuid.UUID("ee22ab58-26fc-54ef-91b4-b5c0a97f9b61")
JSON = "application/json"
PROTOBUF = "application/x-protobuf"

# How long a replayed session may take to show all its events: the
# worker drains the bus in well under a second on an idle stack; the
# ceiling absorbs a loaded CI runner.
LAND_TIMEOUT_SECS = 30.0


def otlp_session_id(claude_code_session_id: str, agent_id: str = "") -> str:
    name = f"flightdeck://otlp/claude-code/session/{claude_code_session_id}"
    if agent_id:
        name += f"/{agent_id}"
    return str(uuid.uuid5(NAMESPACE_FLIGHTDECK, name))


def _log_requests(scenario: str, version: str) -> list[dict[str, Any]]:
    folder = FIXTURES / version / scenario
    manifest = json.loads((folder / "manifest.json").read_text())
    return [
        {**r, "body": (folder / r["file"]).read_bytes()}
        for r in manifest["requests"]
        if r["path"] == "/v1/logs"
    ]


def _post_logs(
    body: bytes, content_type: str, gzipped: bool, declared: str | None = None
) -> tuple[int, bytes]:
    headers = {"Content-Type": content_type, "Authorization": f"Bearer {TOKEN}"}
    if declared is not None:
        headers["X-Flightdeck-Attributes"] = declared
    if gzipped:
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    req = urllib.request.Request(
        f"{INGESTION_URL}/v1/logs", data=body, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _rejected(content_type: str, body: bytes) -> tuple[int, str]:
    """(rejected log records, message) of an export response."""
    if content_type == JSON:
        ps = json.loads(body).get("partialSuccess", {})
        return int(ps.get("rejectedLogRecords", 0)), ps.get("errorMessage", "")
    from ..otlp.fixture_checks import _fields

    rejected, message = 0, ""
    for n, _w, partial in _fields(body):
        if n != 1:
            continue
        for n2, _w2, value in _fields(partial):
            if n2 == 1:
                rejected = value
            elif n2 == 2:
                message = bytes(value).decode()
    return rejected, message


class Replay:
    """One replay of a scenario under a fresh Claude Code session id."""

    def __init__(
        self,
        scenario: str,
        flavor: str,
        *,
        version: str = VERSION,
        **resource_attrs: str,
    ) -> None:
        self.scenario = scenario
        self.claude_code_session_id = str(uuid.uuid4())
        self.session_id = otlp_session_id(self.claude_code_session_id)
        self.requests = _log_requests(scenario, version)
        self.attrs = {"flightdeck.flavor": flavor, **resource_attrs}
        records = [
            a
            for r in self.requests
            for a in record_attributes(r["content_type"], r["body"])
        ]
        self.mapped = [a for a in records if is_mapped(a)]
        self.unmapped = len(records) - len(self.mapped)
        self.declared: str | None = None  # X-Flightdeck-Attributes
        self.rejected = 0
        self.messages: list[str] = []
        self.shift_ns: int | None = None

    def send(self, first: int = 0, last: int | None = None) -> Replay:
        """POST the scenario's log requests ``[first:last]``. Every send
        of one replay moves the records by the same shift, taken at the
        first send so the last record lands a second before it, inside
        the validation window."""
        if self.shift_ns is None:
            latest = latest_time_ns(
                [(r["content_type"], r["body"]) for r in self.requests]
            )
            self.shift_ns = time.time_ns() - latest - 1_000_000_000
        for r in self.requests[first:last]:
            self.post(r["content_type"], r["body"], r.get("sent_encoding") == "gzip")
        return self

    def post(self, content_type: str, body: bytes, gzipped: bool = False) -> None:
        """POST one log export of the scenario, rewritten as send does."""
        assert self.shift_ns is not None, "send the replay first"
        body = rewrite_logs(
            content_type,
            body,
            session_id=self.claude_code_session_id,
            shift_ns=self.shift_ns,
            resource_attrs=self.attrs,
        )
        status, resp = _post_logs(body, content_type, gzipped, self.declared)
        assert status == 200, resp
        rejected, message = _rejected(content_type, resp)
        self.rejected += rejected
        if message:
            self.messages.append(message)

    def count(self, name: str) -> int:
        return sum(1 for a in self.mapped if a.get("event.name") == name)


def _events_when(session_id: str, ready: Any) -> list[dict[str, Any]]:
    """The session's events once ``ready(events)`` holds."""
    found: list[dict[str, Any]] = []

    def check() -> bool:
        try:
            found[:] = session_events(get_session_detail(session_id))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise
        return bool(ready(found))

    wait_until(check, timeout=LAND_TIMEOUT_SECS, msg=f"events of {session_id}")
    return found


def _of(events: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [e for e in events if e["event_type"] == event_type]


def _content_status(event_id: str) -> tuple[int, dict[str, Any] | None]:
    req = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content", headers=auth_headers()
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, None


@pytest.fixture
def flavor() -> Iterator[str]:
    name = f"otlp-it-{uuid.uuid4().hex[:10]}"
    yield name
    delete_flavor_data(name)


def test_bash_export_lands_as_a_claude_code_session(flavor: str) -> None:
    replay = Replay("bash-json-prompts", flavor).send()
    assert replay.rejected == replay.unmapped, replay.messages
    posts = replay.count("api_request")
    events = _events_when(
        replay.session_id, lambda ev: len(_of(ev, "post_call")) == posts
    )

    session = get_session_detail(replay.session_id)["session"]
    assert session["client_type"] == "claude_code"
    assert session["agent_type"] == "coding"
    assert session["flavor"] == flavor
    assert session["capture_enabled"] is False
    ctx = session["context"]
    assert ctx["claude_code_session_id"] == replay.claude_code_session_id
    assert ctx["telemetry"] == "otlp"
    assert ctx["supports_directives"] is False

    assert [e["event_type"] for e in events].count("session_start") == 1
    assert len(_of(events, "pre_call")) == replay.count("user_prompt")
    assert len(_of(events, "tool_call")) == replay.count("tool_result")
    denied = _of(events, "session_signal")
    assert len(denied) == 1
    assert denied[0]["payload"]["signal"] == "permission_denied"
    assert set(denied[0]["payload"]["signal_data"]) == {
        "tool_name",
        "tool_use_id",
        "reason",
    }

    first = next(a for a in replay.mapped if a.get("event.name") == "api_request")
    call = next(
        e
        for e in _of(events, "post_call")
        if e["payload"]["provider_metadata"]["request_id"] == first["request_id"]
    )
    # The bash recording's first model call: 2 uncached input tokens,
    # 12026 cache reads, 6425 cache writes, 78 output.
    assert call["tokens_input"] == 2 + 12026 + 6425
    assert call["tokens_output"] == 78
    assert call["tokens_total"] == 2 + 12026 + 6425 + 78
    assert call["tokens_cache_read"] == 12026
    assert call["tokens_cache_creation"] == 6425
    assert call["cost_source"] == "agent"
    # The client reports 0.000962585; a cost is stored to eight places,
    # a half rounded away from zero, on both databases.
    assert call["cost_reported"] == 0.00096259
    assert call["billing_mode"] == "subscription"
    assert call["provider"] == "anthropic"
    assert call["payload"]["speed"] == "standard"
    assert call["payload"]["effort"] == "medium"
    assert call["payload"]["streaming"] == {
        "ttft_ms": 593,
        "final_outcome": "completed",
    }

    # Capture is off unless the exporter declares it: no event stores
    # content and the content endpoint answers 404.
    for event in events:
        assert event["has_content"] is False
    assert _content_status(_of(events, "pre_call")[0]["id"])[0] == 404


def test_protobuf_gzip_export_lands_the_same(flavor: str) -> None:
    replay = Replay("bash-protobuf-gzip", flavor).send()
    assert replay.rejected == replay.unmapped, replay.messages
    events = _events_when(
        replay.session_id,
        lambda ev: len(_of(ev, "post_call")) == replay.count("api_request"),
    )
    assert len(_of(events, "pre_call")) == 1
    assert len(_of(events, "tool_call")) == replay.count("tool_result")
    assert len(_of(events, "session_signal")) == 1
    assert all(e["cost_source"] == "agent" for e in _of(events, "post_call"))


def test_an_older_version_with_a_signed_in_user_lands(flavor: str) -> None:
    """A client that has not been updated is mapped as before, one-hour
    cache writes included, under the user its records name."""
    replay = Replay("bash-json-prompts", flavor, version=SIGNED_IN_VERSION).send()
    assert replay.rejected == replay.unmapped, replay.messages
    events = _events_when(
        replay.session_id,
        lambda ev: len(_of(ev, "post_call")) == replay.count("api_request"),
    )
    session = get_session_detail(replay.session_id)["session"]
    assert session["agent_name"] == "user@example.com@unknown"
    assert session["context"]["claude_code_version"] == "2.1.316"
    first = min(_of(events, "post_call"), key=lambda e: e["occurred_at"])
    assert first["tokens_input"] == 10 + 14595 + 7474
    assert first["payload"]["tokens_cache_creation_1h"] == 7474


def test_a_renamed_service_is_a_flavor(flavor: str) -> None:
    """Claude Code is recognised by its scope: with a ``service.name`` of
    the user's own its session lands under that name."""
    replay = Replay("effort-json", flavor)
    del replay.attrs["flightdeck.flavor"]
    for r in replay.requests:
        assert b'"claude-code"' in r["body"], r["file"]
        r["body"] = r["body"].replace(b'"claude-code"', json.dumps(flavor).encode())
    replay.send()
    assert replay.rejected == replay.unmapped, replay.messages
    events = _events_when(
        replay.session_id,
        lambda ev: len(_of(ev, "post_call")) == replay.count("api_request"),
    )
    session = get_session_detail(replay.session_id)["session"]
    assert session["flavor"] == flavor
    assert session["client_type"] == "claude_code"
    assert session["context"]["claude_code_version"] == "2.1.358"
    assert {e["payload"]["effort"] for e in _of(events, "post_call")} == {"high"}


@pytest.mark.parametrize(
    ("scenario", "outcomes"),
    [
        (
            "stream-broken-json",
            [("aborted", "error_mid_stream"), ("completed", None)],
        ),
        ("stream-cancelled-json", [("aborted", "client_aborted")]),
    ],
)
def test_a_reply_cut_short_stays_a_metered_call(
    scenario: str, outcomes: list[tuple[str, str | None]], flavor: str
) -> None:
    replay = Replay(scenario, flavor).send()
    events = _events_when(
        replay.session_id, lambda ev: len(_of(ev, "post_call")) == len(outcomes)
    )
    calls = sorted(_of(events, "post_call"), key=lambda e: e["occurred_at"])
    streams = [c["payload"]["streaming"] for c in calls]
    assert [(s["final_outcome"], s.get("abort_reason")) for s in streams] == outcomes
    assert all(c["tokens_output"] > 0 and c["cost_reported"] > 0 for c in calls)
    assert _of(events, "llm_error") == []


def test_startup_checks_open_no_session(flavor: str) -> None:
    """The scenario's first export holds only start-up checks, the rest a
    prompt and its reply (its manifest says the checks are edited
    records)."""
    replay = Replay("startup-checks-json", flavor)
    replay.send(last=1)
    # Every record is rejected in the answer, so none was published.
    assert replay.rejected == 6, replay.messages
    assert "start-up check" in replay.messages[0]
    assert not _session_exists(replay.session_id)

    replay.send(first=1)
    events = _events_when(replay.session_id, lambda ev: len(_of(ev, "post_call")) == 1)
    assert sorted(e["event_type"] for e in events) == [
        "post_call",
        "pre_call",
        "session_start",
    ]


def test_a_background_request_does_not_name_the_session_s_model(flavor: str) -> None:
    """The scenario's background requests (edited records) run on another
    model than its conversation. The first gives the session a model until
    the conversation names its own; the last two, which come after it,
    leave that one."""
    small, main = "claude-haiku-4-5-20251001", "claude-haiku-5-5"
    replay = Replay("background-calls-json", flavor)

    def model_once(ready: Any) -> tuple[list[dict[str, Any]], Any]:
        events = _events_when(replay.session_id, ready)
        return events, get_session_detail(replay.session_id)["session"]["model"]

    # The worker writes the session row before the event's own row, so a
    # stored event has already had its say on the model.
    replay.send(last=1)
    assert model_once(lambda ev: len(_of(ev, "post_call")) == 1)[1] == small
    replay.send(first=1, last=2)
    assert model_once(lambda ev: len(_of(ev, "post_call")) == 3)[1] == main
    replay.send(first=2)
    events, model = model_once(
        lambda ev: len(_of(ev, "post_call")) == 4 and len(_of(ev, "llm_error")) == 1
    )
    assert model == main
    assert replay.rejected == replay.unmapped, replay.messages

    # Each is still an event of its own, on its own model, and counted.
    calls = _of(events, "post_call")
    assert (
        sorted(
            (c["payload"]["provider_metadata"]["query_source"], c["model"])
            for c in calls
        )
        == [("compact", small)] * 2 + [("sdk", main)] * 2
    )
    error = _of(events, "llm_error")[0]
    assert error["model"] == small
    assert "terminal" not in error["payload"]
    session = get_session_detail(replay.session_id)["session"]
    assert session["tokens_used"] == sum(c["tokens_total"] for c in calls)


def test_subagent_is_a_child_session_ended_by_subagent_completed(flavor: str) -> None:
    replay = Replay("subagent-json", flavor).send()
    agent_id = next(a["agent_id"] for a in replay.mapped if a.get("agent_id"))
    child_id = otlp_session_id(replay.claude_code_session_id, agent_id)

    child_events = _events_when(child_id, lambda ev: len(_of(ev, "session_end")) == 1)
    child = get_session_detail(child_id)["session"]
    assert child["parent_session_id"] == replay.session_id
    assert child["agent_role"] == "general-purpose"
    wait_until(
        lambda: get_session_detail(child_id)["session"]["state"] == "closed",
        timeout=LAND_TIMEOUT_SECS,
        msg="child closed by subagent_completed",
    )
    child_calls = [
        a
        for a in replay.mapped
        if a.get("agent_id") and a.get("event.name") == "api_request"
    ]
    assert len(_of(child_events, "post_call")) == len(child_calls)
    assert len(_of(child_events, "tool_call")) == 1

    root_calls = replay.count("api_request") - len(child_calls)
    parent_events = _events_when(
        replay.session_id, lambda ev: len(_of(ev, "post_call")) == root_calls
    )
    # The Agent tool's own result stays a tool_call on the parent.
    assert [e["tool_name"] for e in _of(parent_events, "tool_call")] == ["Agent"]
    parent = get_session_detail(replay.session_id)["session"]
    assert parent["state"] != "closed"
    assert parent.get("parent_session_id") in (None, "")


def test_capture_on_serves_prompt_and_tool_input(flavor: str) -> None:
    replay = Replay("mcp-json", flavor, **{"flightdeck.capture_prompts": "true"}).send()
    events = _events_when(
        replay.session_id, lambda ev: len(_of(ev, "mcp_tool_call")) == 1
    )
    assert get_session_detail(replay.session_id)["session"]["capture_enabled"] is True

    pre = _of(events, "pre_call")[0]
    status, content = _content_status(pre["id"])
    assert status == 200, content
    assert content is not None
    prompt = next(
        a["prompt"] for a in replay.mapped if a.get("event.name") == "user_prompt"
    )
    assert content["messages"] == [{"role": "user", "content": prompt}]

    mcp = _of(events, "mcp_tool_call")[0]
    assert mcp["tool_name"] == "echo"
    assert mcp["payload"]["server_name"] == "flightdeck-mcp-reference"
    status, content = _content_status(mcp["id"])
    assert status == 200, content
    assert content is not None
    assert content["tool_input"] == {"text": "hi"}


def test_attributes_declared_in_the_request_header(flavor: str) -> None:
    """The header declares capture and names the user and the host, over the
    resource's; ``false`` on either side, or a header that does not parse,
    keeps content out (the content endpoint answers 404)."""
    capture = "flightdeck.capture_prompts"
    kept = f"{capture}=true,flightdeck.user=ana%20b,host.name=ana-laptop"
    for on_resource, header, captured, warned in (
        ({"host.name": "other"}, kept, True, False),
        ({capture: "true"}, kept.replace("true", "false"), False, False),
        ({capture: "false"}, kept, False, False),
        ({capture: "true"}, "oops", False, True),
    ):
        replay = Replay("mcp-json", flavor, **on_resource)
        replay.declared = header
        replay.send()
        events = _events_when(
            replay.session_id, lambda ev: len(_of(ev, "mcp_tool_call")) == 1
        )
        case = (on_resource, header)
        session = get_session_detail(replay.session_id)["session"]
        assert session["capture_enabled"] is captured, case
        if not warned:
            assert session["agent_name"] == "ana b@ana-laptop", case
        ignored = [m for m in replay.messages if "X-Flightdeck-Attributes ignored" in m]
        assert bool(ignored) is warned, (case, replay.messages)
        for event in (*_of(events, "pre_call"), *_of(events, "mcp_tool_call")):
            status, content = _content_status(event["id"])
            assert status == (200 if captured else 404), (case, event["event_type"])
            assert (content is not None) is captured, case


def test_api_error_is_an_llm_error_without_its_text(flavor: str) -> None:
    replay = Replay("api-error-json", flavor).send()
    events = _events_when(replay.session_id, lambda ev: len(_of(ev, "llm_error")) == 1)
    error = _of(events, "llm_error")[0]["payload"]["error"]
    assert error["error_type"] == "not_found"
    assert error["http_status"] == 404
    assert error["error_message"] == "Claude Code API error (HTTP 404)"
    # The request of the prompt itself, which Claude Code gave up on.
    payload = _of(events, "llm_error")[0]["payload"]
    assert payload["terminal"] is True
    assert payload["provider_metadata"] == {"query_source": "sdk"}


def test_session_the_plugin_reports_is_not_reported_again(flavor: str) -> None:
    replay = Replay("bash-json-prompts", flavor)
    plugin_session = str(uuid.uuid4())
    post_event(
        make_event(
            plugin_session,
            flavor,
            "session_start",
            agent_type="coding",
            client_type="claude_code",
            context={"claude_code_session_id": replay.claude_code_session_id},
        )
    )
    # Wait for the session_start event row, not just the session row:
    # the worker writes the session row first and the event row after
    # it, so a read in between sees the session with no events.
    before = _events_when(plugin_session, lambda events: len(events) >= 1)
    assert [e["event_type"] for e in before] == ["session_start"]

    replay.send()
    mapped = len(replay.mapped)
    # Every record is rejected in the export response, so the ingestion
    # API published none of them: the plugin session's events can only
    # be the ones it already had, with no later arrival to wait for.
    assert replay.rejected == replay.unmapped + mapped
    assert any("reported by another Flightdeck client" in m for m in replay.messages)
    assert not _session_exists(replay.session_id)
    after = session_events(get_session_detail(plugin_session))
    assert [e["id"] for e in after] == [e["id"] for e in before]


def _session_exists(session_id: str) -> bool:
    try:
        get_session_detail(session_id)
        return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def _state(session_id: str) -> str:
    """The session's state, or "" while it has no row."""
    try:
        return str(get_session_detail(session_id)["session"]["state"])
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return ""
        raise


def _typed_records(replay: Replay) -> list[dict[str, Any]]:
    """Every attribute of each log record of a JSON scenario, typed as the
    fixture holds it (Claude Code sends token counts as numbers), with the
    record's recorded time as ``timeUnixNano``."""
    out = []
    for r in replay.requests:
        assert r["content_type"] == JSON, r["file"]
        for rl in json.loads(r["body"]).get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                for rec in sl.get("logRecords", []):
                    attrs: dict[str, Any] = {
                        kv["key"]: next(iter(kv["value"].values()), None)
                        if kv.get("value")
                        else None
                        for kv in rec.get("attributes", [])
                    }
                    attrs["timeUnixNano"] = int(rec["timeUnixNano"])
                    out.append(attrs)
    return out


def _call_tokens(call: dict[str, Any]) -> int:
    """A recorded model call's tokens as the contract counts them: its
    input (uncached, cache reads and cache writes) plus its output."""
    return sum(
        int(call[k])
        for k in (
            "input_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "output_tokens",
        )
    )


def _sub_agent(records: list[dict[str, Any]], event_name: str) -> list[dict[str, Any]]:
    return [
        a for a in records if a.get("agent_id") and a.get("event.name") == event_name
    ]


def _child_call_export(
    replay: Replay, agent_id: str, at_ns: int, sequence: int
) -> bytes:
    """A JSON log export holding a copy of the sub-agent's last recorded
    model call, dated ``at_ns`` (recorded time, before the replay's shift)
    under a new ``event.sequence``, so it is a record of its own."""
    for r in reversed(replay.requests):
        for rl in json.loads(r["body"])["resourceLogs"]:
            for sl in rl["scopeLogs"]:
                for rec in reversed(sl["logRecords"]):
                    attrs = {kv["key"]: kv["value"] for kv in rec["attributes"]}
                    if attrs.get("agent_id") == {"stringValue": agent_id} and attrs.get(
                        "event.name"
                    ) == {"stringValue": "api_request"}:
                        rec["timeUnixNano"] = rec["observedTimeUnixNano"] = str(at_ns)
                        for kv in rec["attributes"]:
                            if kv["key"] == "event.sequence":
                                kv["value"] = {"intValue": sequence}
                        export = {
                            "resourceLogs": [
                                {
                                    "resource": rl["resource"],
                                    "scopeLogs": [
                                        {"scope": sl["scope"], "logRecords": [rec]}
                                    ],
                                }
                            ]
                        }
                        return json.dumps(export).encode()
    raise AssertionError(f"no model call of {agent_id} in {replay.scenario}")


def _children(parent_session_id: str) -> list[str]:
    req = urllib.request.Request(
        f"{API_URL}/v1/sessions?parent_session_id={parent_session_id}",
        headers=auth_headers(),
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return [s["session_id"] for s in json.loads(resp.read())["sessions"]]


def test_resumed_subagent_re_attaches_its_child_and_counts_its_tokens(
    flavor: str,
) -> None:
    """The recorded SendMessage resume: the sub-agent's second run, dated
    after the subagent_completed that closed its child session,
    re-attaches that same row, and the worker adds the second run's
    tokens to tokens_used. Claude Code exports the resumed run seconds
    after the end (4.5 s in the recording), by when the worker has stored
    that end, so the replay waits for it before sending the rest. A late
    copy of a call, dated before the end, then leaves the child closed;
    the same call dated after the end re-attaches it."""
    replay = Replay("subagent-resume-json", flavor)
    records = _typed_records(replay)
    calls = _sub_agent(records, "api_request")
    ends = _sub_agent(records, "subagent_completed")
    agent_id = calls[0]["agent_id"]
    assert len(ends) == 2 and len(calls) == 4
    assert {a["agent_id"] for a in calls + ends} == {agent_id}
    child_id = otlp_session_id(replay.claude_code_session_id, agent_id)

    first_end = next(
        i
        for i, r in enumerate(replay.requests)
        if any(
            a.get("event.name") == "subagent_completed"
            for a in record_attributes(r["content_type"], r["body"])
        )
    )
    replay.send(last=first_end + 1)
    # The worker closes the row a moment before it stores the end's
    # event, and until then the receiver judges records against the
    # row's ended_at (the worker's clock), so the replay waits for the
    # stored end, as Claude Code's own pacing would.
    _events_when(child_id, lambda ev: len(_of(ev, "session_end")) == 1)
    replay.send(first=first_end + 1)
    assert replay.rejected == replay.unmapped, replay.messages

    events = _events_when(
        child_id,
        lambda ev: len(_of(ev, "session_end")) == 2 and len(_of(ev, "post_call")) == 4,
    )
    wait_until(
        lambda: _state(child_id) == "closed",
        timeout=LAND_TIMEOUT_SECS,
        msg="second run's end closes the child",
    )
    detail = get_session_detail(child_id)
    both_runs = sum(_call_tokens(c) for c in calls)
    assert detail["session"]["tokens_used"] == both_runs, (
        f"tokens_used {detail['session']['tokens_used']}, the two runs' calls "
        f"hold {both_runs} (first run alone: {sum(_call_tokens(c) for c in calls[:2])})"
    )
    assert len(_of(events, "session_start")) == 2
    assert len(detail["attachments"]) == 1, detail["attachments"]
    assert _children(replay.session_id) == [child_id]
    assert detail["session"]["parent_session_id"] == replay.session_id
    assert detail["session"]["agent_role"] == "general-purpose"

    # A late record, dated before the second end, does not reopen it.
    second_end = int(ends[1]["timeUnixNano"])
    replay.post(
        JSON, _child_call_export(replay, agent_id, second_end - 2 * 10**9, 9001)
    )
    events = _events_when(child_id, lambda ev: len(_of(ev, "post_call")) == 5)
    detail = get_session_detail(child_id)
    assert detail["session"]["state"] == "closed"
    assert len(detail["attachments"]) == 1
    assert detail["session"]["tokens_used"] == both_runs
    assert len(_of(events, "session_start")) == 2

    # The same call dated after the end resumes the sub-agent again.
    replay.post(
        JSON, _child_call_export(replay, agent_id, second_end + 5 * 10**9, 9002)
    )
    wait_until(
        lambda: len(get_session_detail(child_id)["attachments"]) == 2,
        timeout=LAND_TIMEOUT_SECS,
        msg="a record after the end re-attaches the child",
    )
    wait_until(
        lambda: (
            get_session_detail(child_id)["session"]["tokens_used"]
            == both_runs + _call_tokens(calls[-1])
        ),
        timeout=LAND_TIMEOUT_SECS,
        msg="the resumed call's tokens count",
    )
    assert get_session_detail(child_id)["session"]["state"] != "closed"


def test_resume_in_the_export_that_ends_the_run(flavor: str) -> None:
    """Claude Code's 5 s default export interval can put a run's
    subagent_completed and the resumed run's records in one export: the
    receiver publishes the end, then a start, then the resumed run, and
    the worker closes the child and reopens it in that order."""
    replay = Replay("subagent-resume-json", flavor)
    records = _typed_records(replay)
    calls = _sub_agent(records, "api_request")
    merged = {
        "resourceLogs": [
            rl for r in replay.requests for rl in json.loads(r["body"])["resourceLogs"]
        ]
    }
    replay.requests = [
        {
            "file": "merged",
            "path": "/v1/logs",
            "content_type": JSON,
            "sent_encoding": None,
            "body": json.dumps(merged).encode(),
        }
    ]
    replay.send()
    assert replay.rejected == replay.unmapped, replay.messages

    child_id = otlp_session_id(replay.claude_code_session_id, calls[0]["agent_id"])
    events = _events_when(
        child_id,
        lambda ev: len(_of(ev, "session_end")) == 2 and len(_of(ev, "post_call")) == 4,
    )
    assert len(_of(events, "session_start")) == 2
    wait_until(
        lambda: (
            _state(child_id) == "closed"
            and get_session_detail(child_id)["session"]["tokens_used"]
            == sum(_call_tokens(c) for c in calls)
        ),
        timeout=LAND_TIMEOUT_SECS,
        msg="both runs' tokens count and the second end closes the child",
    )
    assert _children(replay.session_id) == [child_id]
