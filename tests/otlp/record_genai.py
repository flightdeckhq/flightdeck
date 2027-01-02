"""Record OpenTelemetry GenAI exports of agent frameworks as test fixtures.

Runs each scenario's framework runner (tests/otlp/genai/run_*.py) with
its OTLP exporters pointed at a local recorder (recorder.py), then
writes the requests, scrubbed, to
``tests/fixtures/otlp/<framework>-<version>/<scenario>/`` with a
``manifest.json`` naming the files in the order they arrived and what
the run was recorded with.

The runners make real model calls (OpenAI's gpt-4o-mini, Anthropic's
claude-haiku-4-5, Google's gemini-3.1-flash-lite, a few short calls each) with the provider keys in the
environment, so this is run by hand, never in CI. Each framework needs
its own venv, from requirements-genai.txt (Pydantic AI, Strands Agents,
the OpenAI Agents SDK) and requirements-genai-adk.txt (Google ADK), and
this driver runs in the first:

    python tests/otlp/record_genai.py [scenario-or-framework ...]

``FD_GENAI_PYTHON`` and ``FD_GENAI_ADK_PYTHON`` name the two venvs'
interpreters (default: ``~/.cache/fd-genai-capture-venv`` and
``~/.cache/fd-genai-capture-adk-venv``). Named scenarios (``pydantic-ai/
tool-protobuf``) or frameworks (``strands``) are recorded alone, replacing
their directories; with no names every scenario is recorded.

A scenario states what its spans must name (its tools, its agents) and,
where it matters, what they or the provider must have sent; a run that did
not do that is not written, run it again.

A provider's ids of its requests and answers are replaced by numbers, equal
ids staying equal, and its encrypted blobs (a Gemini thought's signature)
by ``[opaque]``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from recorder import (  # noqa: E402
    REPO,
    Recorder,
    json_value,
    log_records,
    scrubber,
    without_blobs,
    without_provider_ids,
    write_scenario,
)

FIXTURES = REPO / "tests" / "fixtures" / "otlp"
RUNNERS = Path(__file__).resolve().parent / "genai"
RESULT_MARKER = "FD_GENAI_CAPTURE_RESULT "
# A scenario is a few model calls; this bounds a stuck one.
SCENARIO_TIMEOUT_SECS = 240
# The runners flush every provider before they exit; a recording is
# complete once no request has arrived for this long.
QUIET_SECS = 2.0
QUIET_DEADLINE_SECS = 20.0
# Anthropic's ids of a request and an answer. OpenAI's are recorder.py's.
_ANTHROPIC_ID = re.compile(r"\b(req|msg)_01[A-Za-z0-9]{20,}\b")
_RESPONSE_ID = "gen_ai.response.id"

_HOME = Path.home()
PYTHON = os.environ.get(
    "FD_GENAI_PYTHON", str(_HOME / ".cache/fd-genai-capture-venv/bin/python")
)
ADK_PYTHON = os.environ.get(
    "FD_GENAI_ADK_PYTHON", str(_HOME / ".cache/fd-genai-capture-adk-venv/bin/python")
)

CONTENT_ON = {"OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "true"}
CONTENT_OFF = {"OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "false"}
STRANDS_LATEST = {"OTEL_SEMCONV_STABILITY_OPT_IN": "gen_ai_latest_experimental"}
# Strands redacts every content attribute when the opt-in names an empty
# list of attributes to leave unredacted.
STRANDS_REDACTED = {
    "OTEL_SEMCONV_STABILITY_OPT_IN": "gen_ai_latest_experimental,gen_ai_unredacted_attributes="
}
# ADK's content off sets the OTel switch and ADK's own switch for its
# legacy spans (on by default) together: its recording does not isolate
# what the OTel switch does alone.
ADK_CONTENT_OFF = {
    **CONTENT_OFF,
    "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS": "false",
}

GEMINI = "google gemini-3.1-flash-lite"

FRAMEWORKS: dict[str, dict[str, Any]] = {
    "pydantic-ai": {
        "package": "pydantic-ai-slim",
        "runner": "run_pydantic_ai.py",
        "python": PYTHON,
        "instrumentation": "built in (Agent.instrument_all, InstrumentationSettings version 5)",
        "model": "anthropic claude-haiku-4-5",
    },
    "strands-agents": {
        "package": "strands-agents",
        "runner": "run_strands.py",
        "python": PYTHON,
        "instrumentation": "built in (StrandsTelemetry)",
        "model": "openai gpt-4o-mini",
    },
    "openai-agents": {
        "package": "openai-agents",
        "runner": "run_openai_agents.py",
        "python": PYTHON,
        "instrumentation": "opentelemetry-instrumentation-openai-agents-v2 (OpenTelemetry contrib)",
        "model": "openai gpt-4o-mini",
    },
    "google-adk": {
        "package": "google-adk",
        "runner": "run_adk.py",
        "python": ADK_PYTHON,
        "instrumentation": "built in (maybe_set_otel_providers, telemetry schema 2)",
        "model": "openai gpt-4o-mini through LiteLLM",
    },
}

# Content on a tool's own span as well, where CONTENT_ON puts it only in the
# log records of the model calls.
ADK_CONTENT_IN_SPANS = {
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "SPAN_AND_EVENT"
}

# What a scenario's spans must show: an execute_tool span for each tool
# and an invoke_agent span for each agent.
TOOL = ["get_weather"]
ERROR = ["lookup_order"]
TWO_TOOLS = ["get_weather", "find_order"]
SUBAGENTS = ["assistant", "weather_agent"]
HANDOFF = ["triage_agent", "weather_agent"]
# What a model call's span has when its answer was streamed: Pydantic AI's
# own, and the Anthropic SDK's beside it.
FIRST_CHUNK = "gen_ai.response.time_to_first_chunk"
# The metric that says the same for Google ADK, whose spans do not.
ADK_FIRST_CHUNK = "gen_ai.client.inference.time_to_first_chunk"
# A scenario whose run must end with the framework raising, whatever the
# exception's name.
FAILED = "<failed>"


def _cache_read(calls: list[dict[str, Any]]) -> str:
    """The run's last successful provider call read from the prompt cache;
    the problem when it did not."""
    ok = [c for c in calls if c["status"] < 400]
    if len(ok) < 2:
        return f"{len(ok)} successful provider calls, not 2"
    usage = ok[-1].get("usage", {})
    read = (
        usage.get("cache_read_input_tokens")
        or (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        or (usage.get("input_tokens_details") or {}).get("cached_tokens")
    )
    return "" if read else "the second call read nothing from the prompt cache"


def _google_thought(calls: list[dict[str, Any]]) -> str:
    """Google answered two calls or more and counted thinking tokens for one;
    the problem when it did not."""
    ok = [c for c in calls if ":" in c["path"] and c["status"] < 400]
    if len(ok) < 2:
        return f"{len(ok)} successful calls to Google, not 2"
    if not any(c.get("usage", {}).get("thoughtsTokenCount") for c in ok):
        return "no call has thinking tokens"
    return ""


def _one_turn_of_tools(calls: list[dict[str, Any]]) -> str:
    """The run made two provider calls, the one that asked for its tools and
    the one that answered; the problem when it asked in more turns."""
    ok = [c for c in calls if c["status"] < 400]
    return "" if len(ok) == 2 else f"{len(ok)} successful provider calls, not 2"


def _provider_error(calls: list[dict[str, Any]]) -> str:
    """The provider refused a call; the problem when none was refused."""
    if any(c["status"] >= 400 for c in calls):
        return ""
    return "the provider refused no call"


SCENARIOS: list[dict[str, Any]] = [
    # Pydantic AI: content is its own InstrumentationSettings switch.
    {
        "framework": "pydantic-ai",
        "name": "tool-protobuf",
        "about": "one agent run: a model call, a get_weather tool call, a final model call; content on",
        "args": ["tool"],
        "expect": {"tools": TOOL},
    },
    {
        "framework": "pydantic-ai",
        "name": "tool-json",
        "about": "the same run over http/json",
        "args": ["tool"],
        "protocol": "http/json",
        "expect": {"tools": TOOL},
    },
    {
        "framework": "pydantic-ai",
        "name": "tool-no-content-protobuf",
        "about": "the same run with InstrumentationSettings(include_content=False)",
        "args": ["tool", "--no-content"],
        "expect": {"tools": TOOL},
    },
    {
        "framework": "pydantic-ai",
        "name": "tool-error-protobuf",
        "about": "a tool that raises ValueError, which ends the run",
        "args": ["tool-error"],
        "expect": {"tools": ERROR},
        "outcome": "ValueError",
    },
    {
        "framework": "pydantic-ai",
        "name": "subagent-protobuf",
        "about": "an agent whose tool runs a second agent (agent delegation), which calls get_weather",
        "args": ["subagent"],
        "expect": {"tools": ["ask_weather_agent", *TOOL], "agents": SUBAGENTS},
    },
    {
        "framework": "pydantic-ai",
        "name": "stream-protobuf",
        "about": "the same run with its answers streamed (Agent.run_stream)",
        "args": ["stream"],
        "expect": {"tools": TOOL, "model_attributes": [FIRST_CHUNK]},
    },
    {
        "framework": "pydantic-ai",
        "name": "gemini-protobuf",
        "about": "the same run on a Gemini model that thinks (GoogleModel)",
        "args": ["gemini"],
        "model": GEMINI,
        "expect": {"tools": TOOL},
        "check": _google_thought,
    },
    # Strands: conventions and content from OTEL_SEMCONV_STABILITY_OPT_IN.
    {
        "framework": "strands-agents",
        "name": "tool-protobuf",
        "about": "one agent run with a get_weather tool call, default conventions (content in span events)",
        "args": ["tool"],
        "expect": {"tools": TOOL},
    },
    {
        "framework": "strands-agents",
        "name": "tool-latest-json",
        "about": "the same run under gen_ai_latest_experimental, over http/json",
        "args": ["tool"],
        "env": STRANDS_LATEST,
        "protocol": "http/json",
        "expect": {"tools": TOOL},
    },
    {
        "framework": "strands-agents",
        "name": "tool-redacted-protobuf",
        "about": "the same run under gen_ai_latest_experimental with every content attribute redacted",
        "args": ["tool"],
        "env": STRANDS_REDACTED,
        "expect": {"tools": TOOL},
    },
    {
        "framework": "strands-agents",
        "name": "tool-error-protobuf",
        "about": "a tool that raises ValueError; Strands returns the error to the model",
        "args": ["tool-error"],
        "expect": {"tools": ERROR},
    },
    {
        "framework": "strands-agents",
        "name": "subagent-protobuf",
        "about": "an agent whose tool is a second agent (Agent.as_tool), which calls get_weather",
        "args": ["subagent"],
        "expect": {"tools": ["ask_weather_agent", *TOOL], "agents": SUBAGENTS},
    },
    {
        "framework": "strands-agents",
        "name": "gemini-protobuf",
        "about": "one agent run with a get_weather tool call on a Gemini model that thinks (GeminiModel)",
        "args": ["gemini"],
        "model": GEMINI,
        "expect": {"tools": TOOL},
        "check": _google_thought,
    },
    # OpenAI Agents SDK: content from OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT.
    {
        "framework": "openai-agents",
        "name": "tool-protobuf",
        "about": "one agent run with a get_weather tool call; content on",
        "args": ["tool"],
        "env": CONTENT_ON,
        "expect": {"tools": TOOL},
    },
    {
        "framework": "openai-agents",
        "name": "tool-json",
        "about": "the same run over http/json",
        "args": ["tool"],
        "env": CONTENT_ON,
        "protocol": "http/json",
        "expect": {"tools": TOOL},
    },
    {
        "framework": "openai-agents",
        "name": "tool-no-content-protobuf",
        "about": "the same run with OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false",
        "args": ["tool"],
        "env": CONTENT_OFF,
        "expect": {"tools": TOOL},
    },
    {
        "framework": "openai-agents",
        "name": "tool-error-protobuf",
        "about": "a tool that raises ValueError; the SDK returns the error to the model",
        "args": ["tool-error"],
        "env": CONTENT_ON,
        "expect": {"tools": ERROR},
    },
    {
        "framework": "openai-agents",
        "name": "subagent-protobuf",
        "about": "an agent whose tool is a second agent (Agent.as_tool), which calls get_weather",
        "args": ["subagent"],
        "env": CONTENT_ON,
        "expect": {"tools": ["ask_weather_agent", *TOOL], "agents": SUBAGENTS},
    },
    {
        "framework": "openai-agents",
        "name": "handoff-protobuf",
        "about": "a triage agent that hands off to the weather agent, which calls get_weather",
        "args": ["handoff"],
        "env": CONTENT_ON,
        "expect": {"tools": TOOL, "agents": HANDOFF},
    },
    # Google ADK: content from OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT.
    {
        "framework": "google-adk",
        "name": "tool-protobuf",
        "about": "one agent run with a get_weather tool call; content on (=true)",
        "args": ["tool"],
        "env": CONTENT_ON,
        "expect": {"tools": TOOL},
    },
    {
        "framework": "google-adk",
        "name": "tool-no-content-protobuf",
        "about": "the same run with content capture off",
        "args": ["tool"],
        "env": ADK_CONTENT_OFF,
        "expect": {"tools": TOOL},
    },
    {
        "framework": "google-adk",
        "name": "tool-error-protobuf",
        "about": "a tool that raises ValueError, which ends the run",
        "args": ["tool-error"],
        "env": CONTENT_ON,
        "expect": {"tools": ERROR},
        "outcome": "ValueError",
    },
    {
        "framework": "google-adk",
        "name": "two-tools-protobuf",
        "about": "two tools in one turn, one of which answers with an error that goes to the model; content on",
        "args": ["two-tools"],
        "env": CONTENT_ON,
        "expect": {"tools": TWO_TOOLS},
        "check": _one_turn_of_tools,
    },
    {
        "framework": "google-adk",
        "name": "two-tools-span-content-protobuf",
        "about": "the same run with content on the spans too (=SPAN_AND_EVENT)",
        "args": ["two-tools"],
        "env": ADK_CONTENT_IN_SPANS,
        "expect": {"tools": TWO_TOOLS},
        "check": _one_turn_of_tools,
    },
    {
        "framework": "google-adk",
        "name": "subagent-protobuf",
        "about": "an agent whose tool is a second agent (AgentTool), which calls get_weather",
        "args": ["subagent"],
        "env": CONTENT_ON,
        "expect": {"tools": ["weather_agent", *TOOL], "agents": SUBAGENTS},
    },
    {
        "framework": "google-adk",
        "name": "handoff-protobuf",
        "about": "a triage agent that transfers to its sub-agent (transfer_to_agent), which calls get_weather",
        "args": ["handoff"],
        "env": CONTENT_ON,
        "expect": {"tools": ["transfer_to_agent", *TOOL], "agents": HANDOFF},
    },
    {
        "framework": "google-adk",
        "name": "stream-protobuf",
        "about": "the tool run with its answers streamed (StreamingMode.SSE); content on",
        "args": ["stream"],
        "env": CONTENT_ON,
        "expect": {"tools": TOOL, "metrics": [ADK_FIRST_CHUNK]},
    },
    {
        "framework": "google-adk",
        "name": "gemini-protobuf",
        "about": "the tool run on a Gemini model that thinks, called by ADK itself; content on",
        "args": ["gemini"],
        "env": CONTENT_ON,
        "model": GEMINI,
        "expect": {"tools": TOOL},
        "check": _google_thought,
    },
    # Prompt caching and a refused model call. The cache runs make two
    # calls with the same long instructions; the second must read the
    # prefix from the provider's cache.
    {
        "framework": "pydantic-ai",
        "name": "cache-no-content-protobuf",
        "about": "two runs with the same long instructions under anthropic_cache_instructions: the first writes the prompt cache, the second reads it; content off",
        "args": ["cache", "--no-content"],
        "expect": {"agents": ["cached_agent"]},
        "check": _cache_read,
    },
    {
        "framework": "pydantic-ai",
        "name": "model-error-protobuf",
        "about": "a run on a model Anthropic does not have: the provider refuses the call",
        "args": ["model-error"],
        "expect": {"agents": ["missing_model_agent"]},
        "outcome": FAILED,
        "check": _provider_error,
    },
    {
        "framework": "pydantic-ai",
        "name": "model-error-json",
        "about": "the same over http/json",
        "args": ["model-error"],
        "protocol": "http/json",
        "expect": {"agents": ["missing_model_agent"]},
        "outcome": FAILED,
        "check": _provider_error,
    },
    {
        "framework": "strands-agents",
        "name": "cache-protobuf",
        "about": "two agents with the same long system prompt, one call each: OpenAI caches the second call's prefix by itself",
        "args": ["cache"],
        "expect": {"agents": ["cached_agent"]},
        "check": _cache_read,
    },
    {
        "framework": "strands-agents",
        "name": "model-error-protobuf",
        "about": "a run on a model OpenAI does not have: the provider refuses the call",
        "args": ["model-error"],
        "expect": {"agents": ["missing_model_agent"]},
        "outcome": FAILED,
        "check": _provider_error,
    },
    {
        "framework": "strands-agents",
        "name": "model-error-json",
        "about": "the same over http/json",
        "args": ["model-error"],
        "protocol": "http/json",
        "expect": {"agents": ["missing_model_agent"]},
        "outcome": FAILED,
        "check": _provider_error,
    },
    {
        "framework": "openai-agents",
        "name": "cache-no-content-protobuf",
        "about": "two runs with the same long instructions: OpenAI caches the second call's prefix by itself; content off",
        "args": ["cache"],
        "env": CONTENT_OFF,
        "expect": {"agents": ["cached_agent"]},
        "check": _cache_read,
    },
    {
        "framework": "openai-agents",
        "name": "model-error-protobuf",
        "about": "a run on a model OpenAI does not have: the provider refuses the call",
        "args": ["model-error"],
        "env": CONTENT_ON,
        "expect": {},
        "outcome": FAILED,
        "check": _provider_error,
    },
    {
        "framework": "openai-agents",
        "name": "model-error-json",
        "about": "the same over http/json",
        "args": ["model-error"],
        "env": CONTENT_ON,
        "protocol": "http/json",
        "expect": {},
        "outcome": FAILED,
        "check": _provider_error,
    },
    {
        "framework": "google-adk",
        "name": "cache-no-content-protobuf",
        "about": "two sessions with the same long instruction: OpenAI caches the second call's prefix by itself; content off",
        "args": ["cache"],
        "env": ADK_CONTENT_OFF,
        "expect": {"agents": ["cached_agent"]},
        "check": _cache_read,
    },
    {
        "framework": "google-adk",
        "name": "model-error-protobuf",
        "about": "a run on a model OpenAI does not have, through LiteLLM: the provider refuses the call",
        "args": ["model-error"],
        "env": CONTENT_ON,
        "expect": {},
        "outcome": FAILED,
        "check": _provider_error,
    },
]


def trace_spans(requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every span of a recording's trace exports, as OTLP JSON objects."""
    from google.protobuf.json_format import MessageToDict
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    out = []
    for req in requests:
        if req["path"] != "/v1/traces":
            continue
        if req["content_type"] == "application/json":
            doc = json.loads(req["body"])
        else:
            msg = ExportTraceServiceRequest()
            msg.ParseFromString(req["body"])
            doc = MessageToDict(msg)
        out.extend(
            span
            for rs in doc.get("resourceSpans", [])
            for ss in rs.get("scopeSpans", [])
            for span in ss.get("spans", [])
        )
    return out


def _metric_names(requests: list[dict[str, Any]]) -> set[str]:
    """The name of every metric in a recording's metric exports."""
    from google.protobuf.json_format import MessageToDict
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
        ExportMetricsServiceRequest,
    )

    out = set()
    for req in requests:
        if req["path"] != "/v1/metrics":
            continue
        if req["content_type"] == "application/json":
            doc = json.loads(req["body"])
        else:
            doc = MessageToDict(ExportMetricsServiceRequest.FromString(req["body"]))
        out.update(
            metric["name"]
            for rm in doc.get("resourceMetrics", [])
            for sm in rm.get("scopeMetrics", [])
            for metric in sm.get("metrics", [])
        )
    return out


def framework_call(attrs: dict[str, Any]) -> bool:
    """Whether a span with these attributes is a framework's own span of a
    model call. The Anthropic SDK writes one of its own beside it, for the
    same call; its request id tells the two apart."""
    return (
        attrs.get("gen_ai.operation.name") in ("chat", "generate_content")
        and "anthropic.request.id" not in attrs
    )


def _operations(spans: list[dict[str, Any]], operation: str, key: str) -> set[str]:
    """What the spans of one GenAI operation name, by their attribute
    (``gen_ai.tool.name``, ``gen_ai.agent.name``) or the ``<operation>
    <name>`` span name the conventions give them."""
    out = set()
    for span in spans:
        attrs = {
            a["key"]: json_value(a.get("value")) for a in span.get("attributes", [])
        }
        name = span.get("name", "")
        if attrs.get("gen_ai.operation.name") == operation or name.startswith(
            f"{operation} "
        ):
            if attrs.get(key):
                out.add(str(attrs[key]))
            if name.startswith(f"{operation} "):
                out.add(name[len(operation) + 1 :])
    return out


def _missing(requests: list[dict[str, Any]], expect: dict[str, list[str]]) -> list[str]:
    """The tools with no execute_tool span, the agents with no invoke_agent
    span, the attributes none of the framework's model call spans has and the
    metrics that were not sent."""
    spans = trace_spans(requests)
    tools = _operations(spans, "execute_tool", "gen_ai.tool.name")
    agents = _operations(spans, "invoke_agent", "gen_ai.agent.name")
    missing = [f"tool {t}" for t in expect.get("tools", []) if t not in tools] + [
        f"agent {a}" for a in expect.get("agents", []) if a not in agents
    ]
    on_calls: set[str] = set()
    for span in spans:
        attrs = {
            a["key"]: json_value(a.get("value")) for a in span.get("attributes", [])
        }
        if framework_call(attrs):
            on_calls.update(attrs)
    metrics = _metric_names(requests)
    return (
        missing
        + [
            f"attribute {k}"
            for k in expect.get("model_attributes", [])
            if k not in on_calls
        ]
        + [f"metric {m}" for m in expect.get("metrics", []) if m not in metrics]
    )


def cleaner(
    scrub: Callable[[str], str], requests: list[dict[str, Any]]
) -> Callable[[str], str]:
    """``scrub``, then a provider's ids of its requests and answers replaced
    by the number each was first seen as, and its encrypted blobs by
    ``[opaque]``. An answer's id that no pattern recognises is read off the
    attribute that holds it, because it can stand in other places too."""
    numbered = without_provider_ids(scrub)
    ids: dict[str, str] = {}

    def number(old: str, prefix: str) -> str:
        seen = sum(1 for new in ids.values() if new.startswith(f"{prefix}_"))
        return ids.setdefault(old, f"{prefix}_{seen + 1:032d}")

    def known(text: str) -> str:
        return numbered(
            _ANTHROPIC_ID.sub(lambda m: number(m.group(0), m.group(1)), text)
        )

    records = log_records(requests) + [
        {a["key"]: json_value(a.get("value")) for a in span.get("attributes", [])}
        for span in trace_spans(requests)
    ]
    others = []
    for attrs in records:
        found = attrs.get(_RESPONSE_ID)
        if isinstance(found, str) and found and known(found) == found:
            number(found, "response")
            others.append(found)

    def clean(text: str) -> str:
        for old in others:
            text = text.replace(old, ids[old])
        return without_blobs(known(text))

    return clean


def _redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "<secret>")
    return text


def _record(scenario: dict[str, Any]) -> Path:
    from recorder import secret_values

    framework = FRAMEWORKS[scenario["framework"]]
    protocol = scenario.get("protocol", "http/protobuf")
    rec = Recorder()
    rec.start()
    work = Path(tempfile.mkdtemp(prefix="fd-otlp-genai-"))
    try:
        # Nothing of Flightdeck, of an OTel setup, or of a Claude Code
        # session the recorder runs inside reaches the run.
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("FLIGHTDECK_", "OTEL_", "CLAUDE_CODE_"))
        }
        env.update(
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": rec.endpoint,
                "OTEL_EXPORTER_OTLP_PROTOCOL": protocol,
                "PYTHONDONTWRITEBYTECODE": "1",
                # Pydantic AI: no banner, no look for a newer version.
                "PYDANTIC_AI_NO_BANNER": "1",
                "PYDANTIC_AI_NO_VERSION_CHECK": "1",
                # LiteLLM (ADK's model wrapper): the bundled price map, no
                # fetch, no telemetry of its own.
                "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                "LITELLM_TELEMETRY": "False",
            }
        )
        env.update(scenario.get("env", {}))
        run = subprocess.run(
            [
                framework["python"],
                str(RUNNERS / framework["runner"]),
                *scenario["args"],
            ],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=SCENARIO_TIMEOUT_SECS,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        secrets = secret_values()
        results = [
            json.loads(line[len(RESULT_MARKER) :])
            for line in run.stdout.splitlines()
            if line.startswith(RESULT_MARKER)
        ]
        if run.returncode != 0 or not results:
            tail = _redact((run.stderr or run.stdout)[-3000:], secrets)
            raise SystemExit(
                f"{scenario['framework']}/{scenario['name']} failed ({run.returncode}): {tail}"
            )
        result = results[-1]
        expected = scenario.get("outcome", "completed")
        ended = result["outcome"]
        if ended != expected and not (expected == FAILED and ended != "completed"):
            raise SystemExit(
                f"{scenario['framework']}/{scenario['name']} not written: the run ended with {ended}: {_redact(result.get('detail', ''), secrets)}"
            )
        problem = (
            scenario["check"](result["provider_calls"]) if "check" in scenario else ""
        )
        if problem:
            raise SystemExit(
                f"{scenario['framework']}/{scenario['name']} not written: {problem}; run it again"
            )
        rec.wait_quiet(QUIET_SECS, QUIET_DEADLINE_SECS)
        missing = _missing(rec.requests, scenario["expect"])
        if missing:
            raise SystemExit(
                f"{scenario['framework']}/{scenario['name']} not written: the run did not send {missing}; run it again, and if they stay missing the framework no longer does what the scenario needs"
            )
        version = result["versions"][framework["package"]]
        out_dir = FIXTURES / f"{scenario['framework']}-{version}" / scenario["name"]
        shutil.rmtree(out_dir, ignore_errors=True)
        write_scenario(
            rec.requests,
            out_dir,
            {
                "scenario": scenario["name"],
                "about": scenario["about"],
                "framework": scenario["framework"],
                "instrumentation": framework["instrumentation"],
                "model": scenario.get("model", framework["model"]),
                "protocol": protocol,
                "env": scenario.get("env", {}),
                "runner_args": scenario["args"],
                "outcome": result["outcome"],
                "provider_calls": result["provider_calls"],
                "versions": result["versions"],
            },
            cleaner(scrubber(work, framework["python"]), rec.requests),
        )
        return out_dir
    finally:
        rec.shutdown()
        shutil.rmtree(work, ignore_errors=True)


def main(names: list[str]) -> None:
    """Record the named scenarios or frameworks, or every scenario."""
    chosen = [
        s
        for s in SCENARIOS
        if not names
        or s["framework"] in names
        or f"{s['framework']}/{s['name']}" in names
    ]
    known = set(FRAMEWORKS) | {f"{s['framework']}/{s['name']}" for s in SCENARIOS}
    unknown = sorted(set(names) - known)
    if unknown:
        raise SystemExit(f"unknown scenarios {unknown}; known: {sorted(known)}")
    for scenario in chosen:
        out_dir = _record(scenario)
        count = len(json.loads((out_dir / "manifest.json").read_text())["requests"])
        print(f"recorded {out_dir.relative_to(FIXTURES)}: {count} requests")


if __name__ == "__main__":
    main(sys.argv[1:])
