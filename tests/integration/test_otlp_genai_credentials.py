"""The credentials a request gives hosted tools, over OpenTelemetry GenAI.

An agent framework can hand its model's provider a credential so that a tool
the provider runs can reach something (ARCHITECTURE.md, Content Capture >
Credentials for hosted tools). With capture on the receiver stores what the
framework exports of a call, so such a credential could come to rest in
Flightdeck in two ways, and does in neither:

* in the call's tool definitions: they are stored with the credentials
  replaced, as the sensor stores a request's tools
  (``contracts/tool_credentials_vectors.json``, which both pass);
* in the text of the provider's refusal, which quotes the request: the four
  mapped instrumentations put it on every failed agent and tool span above
  the failed model call. ``genai_refused_calls.json`` holds real runs of all
  four; each is exported here as the framework did, what the call's agent
  waits for first, then its root.

Everything the server keeps is searched: the staged records while the trace
waits, then the events, their content and the sessions, and the server's log.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from ..shared.fixtures import worker_log_lines
from .conftest import query_rows, wait_until
from .test_otlp_genai import (
    ASSEMBLE_TIMEOUT_SECS,
    FIXTURES,
    JSON,
    REPLAY_LEAD_NS,
    delete_replay,
    fetch_content,
    post,
    stored_event_rows,
    stored_sessions,
)

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "contracts" / "tool_credentials_vectors.json").read_text())
REFUSED = json.loads((FIXTURES / "genai_refused_calls.json").read_text())
REDACTED = "<redacted>"
FAILED = 2  # OTLP's status code of a failed span
ADK_SCOPE = "gcp.vertex.agent"


def _text(key: str, value: str) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": value}}


def _resource(flavor: str) -> dict[str, Any]:
    return {
        "attributes": [
            _text("flightdeck.flavor", flavor),
            _text("flightdeck.agent_type", "coding"),
            _text("flightdeck.capture_prompts", "true"),
        ]
    }


def _export(flavor: str, spans: list[tuple[dict[str, Any], dict[str, Any]]]) -> None:
    """POST spans, each with its scope, as one request."""
    scopes = [{"scope": scope, "spans": [span]} for scope, span in spans]
    doc = {"resourceSpans": [{"resource": _resource(flavor), "scopeSpans": scopes}]}
    answer = post("/v1/traces", JSON, json.dumps(doc).encode())
    assert answer == (200, 0, ""), answer


def _stored(flavor: str, trace_hex: str) -> dict[str, str]:
    """Everything the database holds of a run, as text, by table."""
    staged = {
        table: query_rows(
            f"SELECT {column} FROM {table} WHERE trace_id = decode(:'tid', 'hex')",
            sqlite=f"SELECT {column} FROM {table} WHERE trace_id = unhex(:tid)",
            tid=trace_hex,
        )
        for table, column in (("otlp_spans", "meta"), ("otlp_span_content", "content"))
    }
    content = query_rows(
        "SELECT c.system_prompt, c.system_blocks, c.messages, c.tools, c.response, c.input,"
        " c.tool_input, c.tool_output FROM event_content c"
        " JOIN events e ON e.id = c.event_id WHERE e.flavor = :'flavor'",
        flavor=flavor,
    )
    rows = {
        **staged,
        "event_content": content,
        "events": stored_event_rows(flavor),
        "sessions": stored_sessions(flavor),
    }
    return {table: json.dumps(found, default=str) for table, found in rows.items()}


def _check_nothing_kept(
    flavor: str, trace_hex: str, secrets: list[str]
) -> dict[str, str]:
    stored = _stored(flavor, trace_hex)
    kept = {table: [s for s in secrets if s in text] for table, text in stored.items()}
    assert not any(kept.values()), kept
    return stored


def _check_log(secrets: list[str]) -> None:
    assert not [s for s in secrets if worker_log_lines(s)]


def _moved(
    case: dict[str, Any], trace_hex: str
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """A case's spans, with their scopes, in the order they ended, moved to
    a moment ago and under a trace id of their own."""
    spans = [
        (ss["scope"], dict(span)) for ss in case["scopeSpans"] for span in ss["spans"]
    ]
    ended = max(int(span["endTimeUnixNano"]) for _, span in spans)
    offset = time.time_ns() - REPLAY_LEAD_NS - ended
    for _, span in spans:
        span["traceId"] = trace_hex
        for key in ("startTimeUnixNano", "endTimeUnixNano"):
            span[key] = str(int(span[key]) + offset)
    return sorted(spans, key=lambda s: int(s[1]["endTimeUnixNano"]))


def _attribute(span: dict[str, Any], key: str) -> str:
    values = [
        a["value"].get("stringValue", "") for a in span["attributes"] if a["key"] == key
    ]
    return values[0] if values else ""


@pytest.mark.parametrize(
    "case",
    REFUSED["cases"],
    ids=[f"{c['framework']}: {c['case']}" for c in REFUSED["cases"]],
)
def test_a_providers_refusal_is_not_stored(case: dict[str, Any]) -> None:
    flavor = f"test-otlp-refused-{uuid.uuid4().hex[:10]}"
    trace_hex = os.urandom(16).hex()
    secrets = REFUSED["secrets"]
    spans = _moved(case, trace_hex)
    root = next(i for i, (_, span) in enumerate(spans) if not span.get("parentSpanId"))
    failed_agents = sum(
        span.get("status", {}).get("code") == FAILED
        and _attribute(span, "gen_ai.operation.name") == "invoke_agent"
        and bool(_attribute(span, "gen_ai.agent.name"))
        for _, span in spans
    )
    try:
        # Everything but the root: it waits staged.
        _export(flavor, spans[:root] + spans[root + 1 :])
        if records := case.get("logRecords"):
            logs = [
                {
                    **r,
                    "traceId": trace_hex,
                    "timeUnixNano": spans[-1][1]["endTimeUnixNano"],
                }
                for r in records
            ]
            scope_logs = [
                {"scope": {"name": ADK_SCOPE, "version": ""}, "logRecords": logs}
            ]
            doc = {
                "resourceLogs": [
                    {"resource": _resource(flavor), "scopeLogs": scope_logs}
                ]
            }
            answer = post("/v1/logs", JSON, json.dumps(doc).encode())
            assert answer == (200, 0, ""), answer
        waiting = _check_nothing_kept(flavor, trace_hex, secrets)
        assert waiting["otlp_spans"] != "[]" and waiting["events"] == "[]", waiting
        _export(flavor, [spans[root]])
        _check_nothing_kept(flavor, trace_hex, secrets)

        def ended() -> list[dict[str, Any]]:
            return [
                r for r in stored_event_rows(flavor) if r["event_type"] == "session_end"
            ]

        def closed() -> bool:
            sessions = stored_sessions(flavor)
            return (
                bool(sessions)
                and all(s["ended_us"] for s in sessions)
                and len(ended()) == len(sessions)
            )

        wait_until(
            closed,
            timeout=ASSEMBLE_TIMEOUT_SECS,
            interval=0.5,
            msg=f"{flavor} assembled",
        )
        _check_nothing_kept(flavor, trace_hex, secrets)
        _check_log(secrets)
        errors = [r["payload"]["error"] for r in ended() if r["payload"].get("error")]
        assert len(errors) == failed_agents
        assert all(e["message"] == REDACTED for e in errors), errors
        if "openai-agents" not in case["framework"]:  # it names no class
            assert all(e["error_class"] for e in errors), errors
    finally:
        delete_replay(flavor, {trace_hex})


def test_tool_definitions_are_stored_without_credentials() -> None:
    """One model call per shared case, its tool definitions the case's: each
    is stored and served as the case says, a tool without a credential as it
    was sent."""
    flavor = f"test-otlp-tools-{uuid.uuid4().hex[:10]}"
    trace_hex, agent_id = os.urandom(16).hex(), os.urandom(8).hex()
    end_ns = time.time_ns() - REPLAY_LEAD_NS
    scope = {"name": "pydantic-ai", "version": "2.81.0"}
    question = [{"role": "user", "parts": [{"type": "text", "content": "hello"}]}]
    times = {
        "startTimeUnixNano": str(end_ns - 2_000_000),
        "endTimeUnixNano": str(end_ns - 1_000_000),
    }
    calls = [
        (
            scope,
            {
                "traceId": trace_hex,
                "spanId": os.urandom(8).hex(),
                "parentSpanId": agent_id,
                "name": "chat",
                **times,
                "attributes": [
                    _text("gen_ai.operation.name", "chat"),
                    _text("gen_ai.request.model", case["id"]),
                    _text("gen_ai.input.messages", json.dumps(question)),
                    _text("gen_ai.tool.definitions", json.dumps(case["sent"])),
                ],
            },
        )
        for case in VECTORS["cases"]
    ]
    agent = {
        "traceId": trace_hex,
        "spanId": agent_id,
        "name": "invoke_agent hosted_agent",
        **times,
        "attributes": [
            _text("gen_ai.operation.name", "invoke_agent"),
            _text("gen_ai.agent.name", "hosted_agent"),
        ],
    }
    want = {case["id"]: case["stored"] for case in VECTORS["cases"]}
    try:
        _export(flavor, calls)
        waiting = _check_nothing_kept(flavor, trace_hex, VECTORS["secrets"])
        assert REDACTED in waiting["otlp_span_content"]
        _export(flavor, [(scope, agent)])

        def rows() -> list[dict[str, Any]]:
            return query_rows(
                "SELECT e.id, c.model, c.tools FROM event_content c"
                " JOIN events e ON e.id = c.event_id WHERE e.flavor = :'flavor'",
                flavor=flavor,
            )

        wait_until(
            lambda: len(rows()) == len(want),
            timeout=ASSEMBLE_TIMEOUT_SECS,
            interval=0.5,
            msg=f"{flavor} assembled",
        )
        assert {row["model"]: row["tools"] for row in rows()} == want
        for row in rows():
            code, body = fetch_content(row["id"])
            assert (
                code == 200 and body is not None and body["tools"] == want[row["model"]]
            ), body
        _check_nothing_kept(flavor, trace_hex, VECTORS["secrets"])
        _check_log(VECTORS["secrets"])
    finally:
        delete_replay(flavor, {trace_hex})
