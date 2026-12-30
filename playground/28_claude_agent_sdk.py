"""Claude Agent SDK -- each run lands as its own ``claude_agent_sdk``
session, takes a stop and the MCP policy, and a Claude Code plugin
loaded into the run stays silent.

The SDK runs the Claude Code CLI as a subprocess that calls the model
itself, so ``flightdeck_sensor.patch()`` reports the run from the SDK's
message stream: the ``init`` message opens a session keyed by the
Claude Code session id, every assistant message is a ``post_call``, every
tool it asked for is a ``tool_call`` (``mcp_tool_call`` for an MCP tool)
with its result, its failure and its time, every turn's result is a
``turn_ended`` signal, and the end of the run (or the client's
disconnect) closes it.

Sixteen sections:

1. ``query()`` -- one run that lists a scratch directory with Bash.
2. ``ClaudeSDKClient`` -- two turns on one connection, one session.
3. Stop -- a shutdown issued from the API for a running ``query()``
   denies its next tool call; the session closes as
   ``directive_shutdown``.
4. MCP policy -- a flavor policy blocks the in-tree reference MCP
   server; the run's call to it is denied and ``policy_mcp_block`` lands.
5. Tool outcomes -- a command that works, one that fails and one Claude
   Code refuses: a time and an output, an error, and a
   ``permission_denied`` signal without an error.
6. An allowed MCP call lands as ``mcp_tool_call`` under its server.
7. Sub-agent -- a command that fails inside a sub-agent lands with its
   error and its time.
8. Refusals over two turns -- one by the script's own ``PreToolUse`` hook,
   one by Claude Code. Each is one signal, and each result lists its own
   turn's only.
9. One-hour cache writes -- a run with a sub-agent under
   ``ENABLE_PROMPT_CACHING_1H=1`` states them, those of the calls the
   stream does not show included.
10. Partial messages -- each call has its own output count, no estimate.
11. Resumed run -- its session is not billed the first run's tokens again.
12. A client that connects again -- with ``resume`` and then with
    ``continue_conversation`` each connection re-opens the session, adds
    its own calls and closes it; with ``fork_session`` it has a session of
    its own, which is not billed what came before.
13. The ends of turns -- one that answers, one that compacts the
    conversation, one the script interrupts, and one more: their
    outcomes and durations, the ``context_compacted`` signal, and
    Flightdeck's estimate printed beside the cost the SDK states.
14. A model that does not exist -- the turn's failed call is an
    ``llm_error``, and the ``session_end`` quotes the result.
15. Capture off -- the same tokens, and no content on any event.
16. Failed runs with capture off -- a model that does not exist, and a run
    out of turns: the ``session_end`` says what failed, and what the SDK
    said of it is on no event.

Sections 1, 2, 9, 10, 12 (its first connection) and 15 also hold the run's
events, summed per model, to the ``model_usage`` of the last
``ResultMessage`` the script itself read: input and cache counts are equal,
and output is equal or high by no more than the counts marked
``estimated``. The other connections of section 12 are held to what they
add to those totals. They, and section 13, hold the turns' reported costs
to the SDK's total (a run on a Claude login reports none), and sections 1,
2 and 10 each call's latency to its turn's duration.

Each run loads this repository's Claude Code plugin with the dev stack's
address in its environment, then checks that no ``claude_code`` session
names the run's Claude Code session id: the plugin reads
``FLIGHTDECK_SDK_OBSERVED`` and sends nothing, so the run is not counted
twice. ``setting_sources=[]`` keeps any plugin the user installed out of
the run, since an installed release may predate that variable.

Needs a Claude login (``claude auth login``) or an ``ANTHROPIC_API_KEY``
the CLI accepts; the run uses whichever the CLI picks. Exits 2 when the
SDK is not installed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import claude_agent_sdk as sdk
except ImportError:
    print("SKIP: pip install 'flightdeck-sensor[claude-agent-sdk]' to run this example")
    sys.exit(2)

import flightdeck_sensor
from flightdeck_sensor import Provider

from _helpers import (
    API_TOKEN,
    API_URL,
    INGESTION_URL,
    fetch_event_content,
    fetch_events_for_session,
    init_sensor,
    print_result,
    wait_for_dev_stack,
)

MODEL = "claude-haiku-5-5"
FLAVOR = "playground-claude-agent-sdk"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
MCP_SERVER_NAME = "flightdeck-mcp-reference"
MCP_SERVER_MODULE = "playground._mcp_reference_server"
# The policy identity of the reference server as the run's options name
# it: the command and its arguments joined by spaces.
MCP_SERVER_URL = f"{sys.executable} -m {MCP_SERVER_MODULE}"
# A second server, which no policy names.
SECOND_SERVER_NAME = "flightdeck-mcp-secondary"
SECOND_SERVER_MODULE = "playground._secondary_mcp_server"
PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugin"
# The plugin takes the server root; the sensor's ingestion URL ends in /ingest.
PLUGIN_SERVER = INGESTION_URL.removesuffix("/ingest")
# Each run is a few model turns; a cap keeps a confused run cheap.
MAX_TURNS = 4
# How far the turns' costs may add up from the SDK's total, in USD: the
# noise of adding them, far below the price of a token.
COST_TOLERANCE = 1e-6
# What a call's latency may read over its turn's own duration: the call
# ends when this script reads its last message, a moment after Claude Code
# wrote it.
READ_DELAY_MS = 250
# How much of a failure's text is looked for in the events: enough to know
# it by, and less than the sensor cuts any text to.
OPENING_CHARS = 40


def _options(cwd: str) -> Any:
    return sdk.ClaudeAgentOptions(
        model=MODEL,
        cwd=cwd,
        allowed_tools=["Bash(ls:*)"],
        max_turns=MAX_TURNS,
        setting_sources=[],
        plugins=[{"type": "local", "path": str(PLUGIN_DIR)}],
        env={"FLIGHTDECK_SERVER": PLUGIN_SERVER, "FLIGHTDECK_TOKEN": API_TOKEN},
    )


def _mcp_server(module: str) -> dict[str, Any]:
    return {
        "type": "stdio",
        "command": sys.executable,
        "args": ["-m", module],
        "env": {"PYTHONPATH": str(PROJECT_ROOT)},
    }


def _tool_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in events if e["event_type"] in ("tool_call", "mcp_tool_call")]


def _refusals(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``signal_data`` of the run's ``permission_denied`` signals."""
    payloads = [e.get("payload") or {} for e in events if e["event_type"] == "session_signal"]
    return [p.get("signal_data") or {} for p in payloads if p.get("signal") == "permission_denied"]


def _turns(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``signal_data`` of the run's ``turn_ended`` signals."""
    payloads = [e.get("payload") or {} for e in events if e["event_type"] == "session_signal"]
    return [p.get("signal_data") or {} for p in payloads if p.get("signal") == "turn_ended"]


def _cost_problems(events: list[dict[str, Any]], result: Any) -> list[str]:
    """The turns' costs add up to the total the run's last result states,
    and no call carries one."""
    costs = [t.get("cost_reported") for t in _turns(events)]
    problems = []
    if any((e.get("payload") or {}).get("cost_reported") is not None for e in _calls(events)):
        problems.append("a post_call carries a reported cost")
    if {c.get("billing_mode") for c in _calls(events)} != {"metered"}:
        if any(c is not None for c in costs):
            problems.append(f"a run that is not metered reports costs: {costs}")
    elif abs(sum(c or 0 for c in costs) - result.total_cost_usd) > COST_TOLERANCE:
        problems.append(f"turns cost {costs}, Claude Code states {result.total_cost_usd}")
    return problems


def _latency_problems(events: list[dict[str, Any]]) -> list[str]:
    """Every call of a run without sub-agents is timed, within its turn."""
    problems = []
    waiting: list[Any] = []
    for event in events:
        if event["event_type"] == "post_call" and not _is_unlisted(event):
            waiting.append(event.get("latency_ms"))
        elif (event.get("payload") or {}).get("signal") == "turn_ended":
            longest = event["payload"]["signal_data"]["duration_ms"] + READ_DELAY_MS
            if any(ms is None or not 0 < ms <= longest for ms in waiting):
                problems.append(f"latencies {waiting} in a turn of {longest - READ_DELAY_MS} ms")
            waiting = []
    if waiting:
        problems.append("calls after the last turn_ended")
    return problems


def _times_line(events: list[dict[str, Any]]) -> str:
    latencies = [e.get("latency_ms") for e in _calls(events)]
    keys = ("outcome", "duration_ms", "duration_api_ms", "cost_reported")
    return f"latencies={latencies} turns={[[t.get(k) for k in keys] for t in _turns(events)]}"


def _misdated(events: list[dict[str, Any]]) -> list[str]:
    """Tools dated before the call that asked for them, or naming none."""
    calls = {e["id"]: e["occurred_at"] for e in events if e["event_type"] == "post_call"}
    return [
        f"{t['tool_name']} is not dated after its post_call"
        for t in _tool_events(events)
        if not _before(calls.get((t.get("payload") or {}).get("originating_event_id")), t)
    ]


def _before(call_at: str | None, tool: dict[str, Any]) -> bool:
    if call_at is None:
        return False
    return datetime.fromisoformat(call_at) < datetime.fromisoformat(tool["occurred_at"])


def _plugin_sessions_for(sdk_session: str, since: str) -> list[str]:
    """``claude_code`` sessions the plugin opened for this SDK run. The
    plugin keeps its own session id and records the Claude Code one as
    ``context.claude_code_session_id``."""
    req = urllib.request.Request(
        f"{API_URL}/v1/sessions?client_type=claude_code&from={since}&limit=100",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        sessions = json.loads(r.read()).get("sessions", [])
    return [
        s["session_id"]
        for s in sessions
        if (s.get("context") or {}).get("claude_code_session_id") == sdk_session
    ]


def _metadata(call: dict[str, Any]) -> dict[str, Any]:
    return (call.get("payload") or {}).get("provider_metadata") or {}


def _is_unlisted(call: dict[str, Any]) -> bool:
    """An event for calls the SDK's stream did not show: no content, and
    it can carry output only."""
    return _metadata(call).get("query_source") == "unlisted"


# The event's name of each count, and model_usage's.
_COUNTS = {
    "input": "inputTokens",
    "read": "cacheReadInputTokens",
    "write": "cacheCreationInputTokens",
    "write_1h": "cacheCreationEphemeral1hInputTokens",
    "output": "outputTokens",
}


def _stated(result: Any) -> dict[str, dict[str, int]]:
    """The run's totals per model as Claude Code states them, without the
    context-window tag a model's name can carry."""
    return {
        re.sub(r"\[\w+\]$", "", model): {k: entry.get(v, 0) for k, v in _COUNTS.items()}
        for model, entry in (result.model_usage or {}).items()
    }


def _reported(events: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """The run's events, summed per model, with the output that is an
    estimate."""
    out: dict[str, dict[str, int]] = {}
    for call in (e for e in events if e["event_type"] == "post_call"):
        read, write = call.get("tokens_cache_read") or 0, call.get("tokens_cache_creation") or 0
        output = call.get("tokens_output") or 0
        estimated = _metadata(call).get("output_tokens_source") == "estimated"
        counts = {
            "input": (call.get("tokens_input") or 0) - read - write,
            "read": read,
            "write": write,
            "write_1h": (call.get("payload") or {}).get("tokens_cache_creation_1h") or 0,
            "output": output,
            "estimated": output if estimated else 0,
        }
        so_far = out.setdefault(call["model"], dict.fromkeys(counts, 0))
        for key, count in counts.items():
            so_far[key] += count
    return out


def _token_problems(events: list[dict[str, Any]], result: Any) -> list[str]:
    stated, reported = _stated(result), _reported(events)
    problems = []
    if set(stated) != set(reported):
        problems.append(f"models {sorted(reported)}, Claude Code states {sorted(stated)}")
    for model in set(stated) & set(reported):
        want, got = stated[model], reported[model]
        wrong = [k for k in ("input", "read", "write", "write_1h") if got[k] != want[k]]
        if wrong or not 0 <= got["output"] - want["output"] <= got["estimated"]:
            problems.append(f"{model}: reported {got}, Claude Code states {want}")
    return problems


def _tokens_line(events: list[dict[str, Any]], result: Any) -> str:
    marks = [
        "unlisted" if _is_unlisted(e) else _metadata(e).get("output_tokens_source") or "exact"
        for e in events
        if e["event_type"] == "post_call"
    ]
    return f"reported={_reported(events)} stated={_stated(result)} calls={marks}"


def _check_session(
    label: str, result: Any, started: float, *, since: str, min_calls: int, turns: int = 1
) -> None:
    sdk_session = result.session_id
    events = fetch_events_for_session(
        sdk_session,
        timeout_s=30.0,
        expect_event_types=["session_start", "post_call", "session_end"],
    )
    kinds = [e["event_type"] for e in events]
    starts = [e for e in events if e["event_type"] == "session_start"]
    calls = [e for e in events if e["event_type"] == "post_call"]
    tools = [e for e in events if e["event_type"] == "tool_call"]
    problems = _misdated(events) + _token_problems(events, result)
    problems += _cost_problems(events, result) + _latency_problems(events)
    ended = _turns(events)
    if [t.get("outcome") for t in ended] != ["success"] * turns:
        problems.append(f"turn_ended signals {ended}, want {turns} that succeeded")
    # A running total would count the first turn twice.
    elapsed = (time.monotonic() - started) * 1000
    if sum(t["duration_ms"] for t in ended) > elapsed:
        problems.append(f"the turns' durations add up to more than the {elapsed:.0f} ms they took")
    listed = [c for c in calls if not _is_unlisted(c)]
    if len(starts) != 1:
        problems.append(f"{len(starts)} session_start events")
    # Checked after the sensor's events landed; the plugin would have
    # sent its session_start before the first model call.
    plugin_sessions = _plugin_sessions_for(sdk_session, since)
    if plugin_sessions:
        problems.append(f"the plugin also reported the run: {plugin_sessions}")
    if "session_end" not in kinds:
        problems.append("no session_end")
    if len(listed) < min_calls:
        problems.append(f"{len(listed)} post_call events, want >= {min_calls}")
    if any(not c.get("has_content") for c in listed):
        problems.append("a post_call without captured content")
    if any(not c.get("tokens_input") for c in listed):
        problems.append("a post_call without input tokens")
    if not any(t.get("tool_name") == "Bash" for t in tools):
        problems.append(f"no Bash tool_call (tools: {[t.get('tool_name') for t in tools]})")
    billing = {c.get("billing_mode") for c in calls}
    # The bare framework label, with the SDK's version in context.frameworks.
    row = _api("GET", f"/v1/sessions/{sdk_session}").get("session") or {}
    frameworks = (row.get("context") or {}).get("frameworks") or []
    entrypoint = (row.get("context") or {}).get("entrypoint")
    if entrypoint != "sdk-py":
        problems.append(f"context.entrypoint={entrypoint!r}, want 'sdk-py'")
    if row.get("framework") != "claude_agent_sdk":
        problems.append(f"framework={row.get('framework')!r}, want 'claude_agent_sdk'")
    if not frameworks or frameworks[0] != f"claude_agent_sdk/{sdk.__version__}":
        problems.append(f"context.frameworks={frameworks}, want claude_agent_sdk/<version> first")
    print_result(
        label,
        not problems,
        int((time.monotonic() - started) * 1000),
        f"session={sdk_session} events={kinds} billing={sorted(b or '' for b in billing)} "
        f"framework={row.get('framework')} frameworks={frameworks} "
        f"{_tokens_line(events, result)} {_times_line(events)}",
    )
    if problems:
        raise AssertionError(f"{label}: {problems}")


def _require_plugin_loaded(message: Any) -> None:
    """The silence check proves nothing unless the plugin was loaded."""
    plugins = [p.get("name") for p in message.data.get("plugins") or []]
    if "flightdeck" not in plugins:
        raise AssertionError(f"the repository plugin did not load (plugins: {plugins})")


async def _query_run(cwd: str) -> Any:
    result = None
    async for message in sdk.query(
        prompt="List the files in the current directory with `ls`, then say how many there are.",
        options=_options(cwd),
    ):
        if isinstance(message, sdk.SystemMessage) and message.subtype == "init":
            _require_plugin_loaded(message)
        if isinstance(message, sdk.ResultMessage):
            result = message
    return result


def _api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    req = urllib.request.Request(
        f"{API_URL}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {API_TOKEN}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def _stop_when_landed(sdk_session: str) -> None:
    """Issue a shutdown for the run once its session row exists."""
    deadline = time.monotonic() + 15
    while True:
        try:
            _api("GET", f"/v1/sessions/{sdk_session}")
            break
        except urllib.error.HTTPError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.3)
    _api(
        "POST",
        "/v1/directives",
        {
            "action": "shutdown",
            "session_id": sdk_session,
            "reason": "playground stop",
            "grace_period_ms": 0,
        },
    )


def _denials(message: Any) -> list[str]:
    """The text of the tool results in ``message`` that report an error."""
    out = []
    for block in getattr(message, "content", None) or []:
        if isinstance(block, sdk.ToolResultBlock) and block.is_error:
            out.append(str(block.content))
    return out


async def _stopped_run(cwd: str) -> tuple[str, list[str]]:
    sdk_session = ""
    denials: list[str] = []
    options = _options(cwd)
    options.max_turns = 10
    async for message in sdk.query(
        prompt=(
            "Run these four commands with the Bash tool, strictly one at a time: "
            "issue one tool call, wait for its result, then issue the next. "
            "Commands: `ls`, `ls -a`, `ls -l`, `ls -la`. Then summarise."
        ),
        options=options,
    ):
        if isinstance(message, sdk.SystemMessage) and message.subtype == "init":
            sdk_session = message.data["session_id"]
            await asyncio.to_thread(_stop_when_landed, sdk_session)
        denials.extend(_denials(message))
    return sdk_session, denials


async def _mcp_run(cwd: str) -> tuple[str, list[str]]:
    sdk_session = ""
    denials: list[str] = []
    options = _options(cwd)
    options.allowed_tools = [f"mcp__{MCP_SERVER_NAME}__echo"]
    options.mcp_servers = {MCP_SERVER_NAME: _mcp_server(MCP_SERVER_MODULE)}
    async for message in sdk.query(
        prompt=(
            f"Call the echo tool of the {MCP_SERVER_NAME} MCP server with the text hi, then stop."
        ),
        options=options,
    ):
        if isinstance(message, sdk.SystemMessage) and message.subtype == "init":
            sdk_session = message.data["session_id"]
        denials.extend(_denials(message))
    return sdk_session, denials


def _provision_mcp_block() -> None:
    try:
        _api("DELETE", f"/v1/mcp-policies/{FLAVOR}")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    _api(
        "POST",
        f"/v1/mcp-policies/{FLAVOR}",
        {
            "block_on_uncertainty": False,
            "entries": [
                {
                    "server_url": MCP_SERVER_URL,
                    "server_name": MCP_SERVER_NAME,
                    "entry_kind": "deny",
                    "enforcement": "block",
                }
            ],
        },
    )


def _remove_mcp_policy() -> None:
    with contextlib.suppress(urllib.error.HTTPError):
        _api("DELETE", f"/v1/mcp-policies/{FLAVOR}")


def _check_stop(sdk_session: str, denials: list[str], started: float) -> None:
    events = fetch_events_for_session(
        sdk_session,
        timeout_s=30.0,
        expect_event_types=["directive_result", "session_end"],
    )
    end = next((e for e in events if e["event_type"] == "session_end"), None)
    close_reason = ((end or {}).get("payload") or {}).get("close_reason")
    stopped = [d for d in denials if "Stopped by Flightdeck" in d]
    problems = []
    if close_reason != "directive_shutdown":
        problems.append(f"close_reason={close_reason!r}")
    if not any(e["event_type"] == "directive_result" for e in events):
        problems.append("no directive_result")
    if not stopped:
        problems.append(f"no tool call was denied (denials: {denials})")
    outcomes = [t.get("outcome") for t in _turns(events)]
    if outcomes != ["interrupted"]:
        problems.append(f"turn outcomes {outcomes}, want one that was interrupted")
    print_result(
        "a stop from the API denies the run's next tool call",
        not problems,
        int((time.monotonic() - started) * 1000),
        f"session={sdk_session} close_reason={close_reason} denied={len(stopped)}",
    )
    if problems:
        raise AssertionError(f"stop: {problems}")


def _check_mcp_block(sdk_session: str, denials: list[str], started: float) -> None:
    events = fetch_events_for_session(
        sdk_session,
        timeout_s=30.0,
        expect_event_types=["policy_mcp_block", "session_end"],
    )
    blocks = [e for e in events if e["event_type"] == "policy_mcp_block"]
    payload = (blocks[0].get("payload") or {}) if blocks else {}
    problems = []
    if not blocks:
        problems.append(f"no policy_mcp_block (events: {[e['event_type'] for e in events]})")
    elif (
        payload.get("server_url") != f"stdio://{MCP_SERVER_URL}"
        or payload.get("decision_path") != "flavor_entry"
    ):
        problems.append(f"unexpected block payload: {payload}")
    if not any(MCP_SERVER_NAME in d and "blocked" in d for d in denials):
        problems.append(
            f"the MCP call was not denied with the policy's reason (denials: {denials})"
        )
    # The policy's own event reports the refusal: no error, no signal.
    tools = [t for t in _tool_events(events) if t["event_type"] == "mcp_tool_call"]
    if not tools or any((t.get("payload") or {}).get("error") for t in tools):
        problems.append(f"the denied call is missing or an error: {tools}")
    if _refusals(events):
        problems.append(f"a permission_denied signal repeats the policy: {_refusals(events)}")
    print_result(
        "the MCP policy blocks the run's MCP call",
        not problems,
        int((time.monotonic() - started) * 1000),
        f"session={sdk_session} blocks={len(blocks)}",
    )
    if problems:
        raise AssertionError(f"mcp policy: {problems}")


async def _result_of(prompt: str, options: Any) -> Any:
    """The run's last ``ResultMessage``."""
    result = None
    async for message in sdk.query(prompt=prompt, options=options):
        if isinstance(message, sdk.ResultMessage):
            result = message
    return result


async def _run(prompt: str, options: Any) -> str:
    result = await _result_of(prompt, options)
    return str(result.session_id)


async def _outcomes_run(cwd: str) -> str:
    options = _options(cwd)
    options.allowed_tools = ["Bash(ls:*)", "Bash(cat:*)"]
    options.max_turns = 8
    return await _run(
        "Run these Bash commands one at a time, each in its own tool call, and go on "
        "whatever happens: `ls`, then `cat missing.txt`, then `mkfifo pipe`. Then stop.",
        options,
    )


async def _allowed_mcp_run(cwd: str) -> str:
    options = _options(cwd)
    options.allowed_tools = [f"mcp__{SECOND_SERVER_NAME}__reverse"]
    options.mcp_servers = {SECOND_SERVER_NAME: _mcp_server(SECOND_SERVER_MODULE)}
    return await _run(
        f"Call the reverse tool of the {SECOND_SERVER_NAME} MCP server with the text "
        "flight, then stop.",
        options,
    )


async def _sub_agent_run(cwd: str) -> str:
    options = _options(cwd)
    options.allowed_tools = ["Agent", "Bash(cat:*)"]
    options.agents = {
        "reader": sdk.AgentDefinition(
            description="Runs one command",
            prompt="Run exactly `cat missing.txt` with the Bash tool once, then say done.",
            tools=["Bash"],
            # Without it the sub-agent takes the CLI's default model.
            model="inherit",
        )
    }
    return await _run(
        "Use the Agent tool once with subagent_type reader and the prompt "
        "'run cat missing.txt', in the foreground. Then stop.",
        options,
    )


async def _deny_cat(input_data: Any, tool_use_id: Any, context: Any) -> dict[str, Any]:
    if "cat" not in str(input_data.get("tool_input")):
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "the script's own hook refuses cat",
        }
    }


async def _refused_twice_run(cwd: str) -> tuple[str, list[list[str]]]:
    """The run's session, and the tool ids each result lists as refused."""
    sdk_session = ""
    listed: list[list[str]] = []
    options = _options(cwd)
    options.allowed_tools = ["Bash(cat:*)"]
    options.hooks = {"PreToolUse": [sdk.HookMatcher(hooks=[_deny_cat])]}
    async with sdk.ClaudeSDKClient(options=options) as client:
        for prompt in (
            "Run `cat alpha.txt` with Bash once. If it is refused, stop.",
            "Now run `mkfifo pipe` with Bash once, although the last command was refused. "
            "If it is refused, stop.",
        ):
            await client.query(prompt)
            async for message in client.receive_response():
                if isinstance(message, sdk.ResultMessage):
                    sdk_session = message.session_id
                    listed.append([d["tool_use_id"] for d in message.permission_denials or []])
    return sdk_session, listed


def _ended_events(sdk_session: str) -> list[dict[str, Any]]:
    return fetch_events_for_session(
        sdk_session, timeout_s=30.0, expect_event_types=["session_start", "session_end"]
    )


def _report(label: str, problems: list[str], started: float, detail: str) -> None:
    print_result(label, not problems, int((time.monotonic() - started) * 1000), detail)
    if problems:
        raise AssertionError(f"{label}: {problems}")


def _command(tool: dict[str, Any]) -> str:
    content = fetch_event_content(tool["id"])
    return str((content.get("tool_input") or {}).get("command", ""))


def _check_outcomes(sdk_session: str, started: float) -> None:
    events = _ended_events(sdk_session)
    problems = _misdated(events)
    by_command = {_command(t): t for t in _tool_events(events)}
    found = {
        name: next((t for c, t in by_command.items() if c.startswith(name)), None)
        for name in ("ls", "cat", "mkfifo")
    }
    ls, cat, refused = ((found[n] or {}).get("payload") or {} for n in ("ls", "cat", "mkfifo"))
    if found["ls"] is None or "alpha.txt" not in str(
        fetch_event_content(found["ls"]["id"]).get("tool_output")
    ):
        problems.append("ls has no output naming alpha.txt")
    if ls.get("duration_ms") is None or ls.get("error"):
        problems.append(f"ls: duration_ms={ls.get('duration_ms')} error={ls.get('error')}")
    if (cat.get("error") or {}).get("error_class") != "AgentSdkToolError":
        problems.append(f"cat missing.txt is not a failure: {cat}")
    if cat.get("duration_ms") is None:
        problems.append("the failed cat has no time")
    if found["mkfifo"] is None or refused.get("error"):
        problems.append(f"the refused mkfifo is missing or an error: {refused}")
    signals = [r.get("tool_use_id") for r in _refusals(events)]
    if signals != [refused.get("tool_use_id")]:
        problems.append(f"permission_denied signals {signals}, want the mkfifo call once")
    _report(
        "a tool's output, failure, refusal and time",
        problems,
        started,
        f"session={sdk_session} ls={ls.get('duration_ms')}ms cat={cat.get('duration_ms')}ms",
    )


def _check_allowed_mcp(sdk_session: str, started: float) -> None:
    events = _ended_events(sdk_session)
    problems = _misdated(events)
    calls = [t for t in _tool_events(events) if t["event_type"] == "mcp_tool_call"]
    payload = (calls[0].get("payload") or {}) if calls else {}
    want = {"server_name": SECOND_SERVER_NAME, "transport": "stdio"}
    if {k: payload.get(k) for k in want} != want or payload.get("duration_ms") is None:
        problems.append(f"no timed mcp_tool_call of {want}: {payload}")
    if calls and calls[0].get("tool_name") != "reverse":
        problems.append(f"tool_name={calls[0].get('tool_name')!r}")
    if calls and "thgilf" not in str(fetch_event_content(calls[0]["id"]).get("tool_output")):
        problems.append("the call has no captured output")
    row = _api("GET", f"/v1/sessions/{sdk_session}").get("session") or {}
    servers = (row.get("context") or {}).get("mcp_servers") or []
    if [s.get("name") for s in servers if isinstance(s, dict)] != [SECOND_SERVER_NAME]:
        problems.append(f"context.mcp_servers={servers}")
    listing = _api("GET", f"/v1/sessions?mcp_server={SECOND_SERVER_NAME}&from=2020-01-01T00:00:00Z")
    if sdk_session not in [s["session_id"] for s in listing.get("sessions", [])]:
        problems.append("the session list's MCP server filter misses the run")
    _report(
        "an MCP call lands as mcp_tool_call",
        problems,
        started,
        f"session={sdk_session} mcp_server={payload.get('mcp_server')}",
    )


def _check_sub_agent(sdk_session: str, started: float) -> None:
    events = _ended_events(sdk_session)
    problems = _misdated(events)
    failed = [
        t["payload"]
        for t in _tool_events(events)
        if t.get("tool_name") == "Bash" and (t.get("payload") or {}).get("error")
    ]
    if not failed or failed[0].get("duration_ms") is None:
        problems.append(f"no timed, failed Bash call from the sub-agent: {failed}")
    if not any(t.get("tool_name") == "Agent" for t in _tool_events(events)):
        problems.append("no Agent tool_call")
    latencies = [c.get("latency_ms") for c in _calls(events) if not _is_unlisted(c)]
    if not all(latencies):
        problems.append(f"a call without a latency, the sub-agent's included: {latencies}")
    _report(
        "a tool that fails inside a sub-agent",
        problems,
        started,
        f"session={sdk_session} failed={[f.get('duration_ms') for f in failed]}ms "
        f"latencies={latencies}",
    )


def _check_refused_twice(sdk_session: str, listed: list[list[str]], started: float) -> None:
    events = _ended_events(sdk_session)
    problems = []
    if [len(ids) for ids in listed] != [1, 1] or listed[0] == listed[1]:
        problems.append(f"each result should list its own turn's refusal: {listed}")
    signals = sorted(str(r.get("tool_use_id")) for r in _refusals(events))
    if signals != sorted(i for ids in listed for i in ids):
        problems.append(f"permission_denied signals {signals}, results listed {listed}")
    errors = [t for t in _tool_events(events) if (t.get("payload") or {}).get("error")]
    if errors:
        problems.append(f"a refused call is an error: {errors}")
    _report(
        "a refusal by the script's hook and one by Claude Code",
        problems,
        started,
        f"session={sdk_session} signals={len(signals)}",
    )


def _calls(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in events if e["event_type"] == "post_call"]


async def _one_hour_run(cwd: str) -> Any:
    options = _options(cwd)
    options.allowed_tools = ["Agent", "Bash(ls:*)"]
    options.env["ENABLE_PROMPT_CACHING_1H"] = "1"
    options.agents = {
        "lister": sdk.AgentDefinition(
            description="Lists files and reports on them",
            prompt="Run `ls` once with Bash, then report on the files in four sentences.",
            tools=["Bash"],
            model="inherit",
        )
    }
    return await _result_of(
        "Use the Agent tool once with subagent_type lister and the prompt 'list the "
        "files', in the foreground. Then stop.",
        options,
    )


def _check_one_hour(result: Any, started: float) -> None:
    events = _ended_events(result.session_id)
    problems = _token_problems(events, result) + _cost_problems(events, result)
    if not sum(counts["write_1h"] for counts in _stated(result).values()):
        problems.append("Claude Code states no one-hour cache writes")
    # The sub-agent's report is text only, which the stream leaves out.
    if not any(_is_unlisted(c) for c in _calls(events)):
        problems.append("no unlisted call for the sub-agent's report")
    _report(
        "a sub-agent's hidden calls and one-hour cache writes",
        problems,
        started,
        f"session={result.session_id} {_tokens_line(events, result)}",
    )


async def _partial_run(cwd: str) -> Any:
    options = _options(cwd)
    options.include_partial_messages = True
    return await _result_of("Run `ls` with Bash, then describe the files.", options)


def _check_partial(result: Any, started: float) -> None:
    events = _ended_events(result.session_id)
    problems = _token_problems(events, result) + _cost_problems(events, result)
    problems += _latency_problems(events)
    marked = [c["id"] for c in _calls(events) if _metadata(c).get("output_tokens_source")]
    if marked:
        problems.append(f"calls with a mark although the stream stated their output: {marked}")
    _report(
        "partial messages give each call its own output",
        problems,
        started,
        f"session={result.session_id} {_tokens_line(events, result)}",
    )


async def _resumed_run(cwd: str) -> tuple[Any, Any]:
    first = await _result_of("Say hello in five words.", _options(cwd))
    options = _options(cwd)
    options.resume = first.session_id
    return first, await _result_of("Now say goodbye in five words.", options)


def _check_resumed(first: Any, second: Any, started: float) -> None:
    """Both runs are one Flightdeck session, whose events may not exceed
    the running totals, and add the second run's calls to the first's."""
    deadline = time.monotonic() + 30
    events: list[dict[str, Any]] = []
    while sum(e["event_type"] == "session_end" for e in events) < 2:
        if time.monotonic() > deadline:
            break
        time.sleep(0.3)
        events = _ended_events(second.session_id)
    problems = []
    if first.session_id != second.session_id:
        problems.append("the resumed run has another session id")
    before, after, got = _stated(first), _stated(second), _reported(events)
    for model, counts in got.items():
        for key in ("input", "read", "write", "output"):
            low, high = before.get(model, {}).get(key, 0), after.get(model, {}).get(key, 0)
            if not low <= counts[key] <= high:
                problems.append(f"{model} {key}: {counts[key]} is outside {low}..{high}")
    if sum(c["output"] for c in got.values()) <= sum(c["output"] for c in before.values()):
        problems.append("the resumed run added no output")
    _report(
        "a resumed run does not repeat the session's tokens",
        problems,
        started,
        f"session={second.session_id} first={before} {_tokens_line(events, second)}",
    )


async def _connected_turn(client: Any, prompt: str) -> Any:
    """The result of one turn on a connection of its own."""
    result = None
    await client.connect()
    await client.query(prompt)
    async for message in client.receive_response():
        if isinstance(message, sdk.ResultMessage):
            result = message
    await client.disconnect()
    return result


async def _reconnecting_run(cwd: str) -> list[Any]:
    """The results of one client's four connections: a new session,
    ``resume``, ``continue_conversation`` and a fork of what it became."""
    client = sdk.ClaudeSDKClient(options=_options(cwd))
    results = [await _connected_turn(client, "Run `ls` with Bash, then name the files.")]
    session = client.options.resume = results[0].session_id
    results.append(await _connected_turn(client, "Run `ls -a` with Bash, then count the lines."))
    client.options.resume, client.options.continue_conversation = None, True
    results.append(await _connected_turn(client, "Say goodbye in five words."))
    client.options.resume, client.options.continue_conversation = session, False
    client.options.fork_session = True
    results.append(await _connected_turn(client, "Say hello again in five words."))
    return results


def _runs_of(sdk_session: str, count: int) -> list[list[dict[str, Any]]]:
    """The session's events, one list per run, once ``count`` have ended."""
    deadline = time.monotonic() + 30
    while True:
        events = _ended_events(sdk_session)
        ended = sum(e["event_type"] == "session_end" for e in events)
        if ended >= count or time.monotonic() > deadline:
            break
        time.sleep(0.3)
    runs: list[list[dict[str, Any]]] = []
    for event in events:
        if event["event_type"] == "session_start":
            runs.append([])
        runs[-1].append(event)
    return runs


def _check_reconnected(results: list[Any], started: float, *, since: str) -> None:
    fork = results[-1]
    session = results[0].session_id
    problems = []
    if [r.session_id == session for r in results] != [True, True, True, False]:
        problems.append(f"session ids {[r.session_id for r in results]}")
    runs = [*_runs_of(session, 3), *_runs_of(fork.session_id, 1)]
    if len(runs) != len(results):
        raise AssertionError(f"{len(runs)} runs reported of {len(results)} connections")
    problems += _token_problems(runs[0], results[0]) + _cost_problems(runs[0], results[0])
    added = []
    for before, result, events in zip(results, results[1:], runs[1:], strict=False):
        # Claude Code goes on from the session's totals, a fork's included.
        past, now, got = _stated(before), _stated(result), _reported(events)
        added.append({m: {k: n - past[m][k] for k, n in now[m].items()} for m in now if m in past})
        for model, counts in got.items():
            over = [k for k, n in added[-1].get(model, {}).items() if not 0 <= counts[k] <= n]
            if over or not counts["output"]:
                problems.append(f"{model}: a run reports {counts}, Claude Code adds {added[-1]}")
    for events in runs:
        ends = (events[0]["event_type"], events[-1]["event_type"])
        if ends != ("session_start", "session_end") or not _calls(events):
            problems.append(f"a run is {[e['event_type'] for e in events]}")
        if [t.get("outcome") for t in _turns(events)] != ["success"]:
            problems.append(f"turn_ended signals {_turns(events)}, want one that succeeded")
    if not [t for t in _tool_events(runs[1]) if t.get("tool_name") == "Bash"]:
        problems.append("the second connection's Bash call is missing")
    row = _api("GET", f"/v1/sessions/{session}")
    billed = sum(c.get("tokens_total") or 0 for events in runs[:3] for c in _calls(events))
    state, used = (row["session"].get(k) for k in ("state", "tokens_used"))
    if (state, used, len(row["attachments"])) != ("closed", billed, 2):
        problems.append(f"state={state} tokens_used={used} want {billed}, {row['attachments']}")
    for result in results:
        if _plugin_sessions_for(result.session_id, since):
            problems.append(f"the plugin also reported {result.session_id}")
    _report(
        "a client that connects again is reported again",
        problems,
        started,
        f"session={session} fork={fork.session_id} tokens_used={used} "
        f"first={_tokens_line(runs[0], results[0])} "
        f"reported={[_reported(events) for events in runs[1:]]} added={added}",
    )


async def _turns_run(cwd: str) -> list[Any]:
    """The results of four turns on one connection."""
    results = []
    async with sdk.ClaudeSDKClient(options=_options(cwd)) as client:
        for prompt in (
            "Run `ls` with Bash, then name the files.",
            "/compact",
            "Write 400 words about files.",
            "Say goodbye in five words.",
        ):
            await client.query(prompt)
            async for message in client.receive_response():
                if isinstance(message, sdk.AssistantMessage) and len(results) == 2:
                    await client.interrupt()
                if isinstance(message, sdk.ResultMessage):
                    results.append(message)
    return results


def _flavor_estimate() -> float:
    """Flightdeck's estimate of this flavor's cost in the last hour."""
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
    until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
    answer = _api(
        "GET",
        "/v1/analytics?metric=estimated_cost&group_by=model&granularity=day&range=custom"
        f"&from={since}&to={until}&filter_flavor={FLAVOR}",
    )
    return float(answer["totals"]["grand_total"])


def _check_turns(results: list[Any], estimated_before: float, started: float) -> None:
    events = _ended_events(results[-1].session_id)
    problems = _cost_problems(events, results[-1]) + _latency_problems(events)
    ended = _turns(events)
    outcomes = [t.get("outcome") for t in ended]
    if outcomes != ["success", "success", "interrupted", "success"]:
        problems.append(f"turn outcomes {outcomes}")
    if [t.get("duration_ms") for t in ended] != [r.duration_ms for r in results]:
        problems.append("the turns' durations are not the results'")
    compacted = [
        e["payload"].get("signal_data") or {}
        for e in events
        if (e.get("payload") or {}).get("signal") == "context_compacted"
    ]
    if [c.get("trigger") for c in compacted] != ["manual"] or not compacted[0]["context_tokens"]:
        problems.append(f"context_compacted signals {compacted}")
    # Two tables priced it, so the figures are printed and not compared.
    _report(
        "how each turn ended",
        problems,
        started,
        f"session={results[-1].session_id} compacted={compacted} {_times_line(events)} "
        f"flightdeck_estimate=${_flavor_estimate() - estimated_before:.6f} "
        f"sdk_total=${results[-1].total_cost_usd:.6f}",
    )


async def _failed_run(prompt: str, options: Any) -> Any:
    result = None
    # The SDK raises after the result of a run that failed.
    with contextlib.suppress(Exception):
        async for message in sdk.query(prompt=prompt, options=options):
            if isinstance(message, sdk.ResultMessage):
                result = message
    return result


async def _no_model_run(cwd: str) -> Any:
    options = _options(cwd)
    options.model = "claude-that-does-not-exist"
    return await _failed_run("hi", options)


async def _out_of_turns_run(cwd: str) -> Any:
    options = _options(cwd)
    options.max_turns = 1
    return await _failed_run("Run `ls` with Bash, then name the files.", options)


def _run_error(events: list[dict[str, Any]]) -> Any:
    """``error`` of the run's stored ``session_end``."""
    end = next(e for e in events if e["event_type"] == "session_end")
    return (end.get("payload") or {}).get("error")


def _check_failed(result: Any, started: float) -> None:
    events = _ended_events(result.session_id)
    errors = [e.get("payload") or {} for e in events if e["event_type"] == "llm_error"]
    problems = []
    want = {
        "error_type": "not_found",
        "http_status": 404,
        "provider_error_code": "model_not_found",
        "is_retryable": False,
    }
    if len(errors) != 1 or {k: errors[0]["error"].get(k) for k in want} != want:
        problems.append(f"llm_error events {errors}, want one of {want}")
    if [t.get("api_error_status") for t in _turns(events)] != [404]:
        problems.append(f"turn_ended signals {_turns(events)}")
    want_end = {"type": "api_error", "http_status": 404, "message": result.result}
    if _run_error(events) != want_end:
        problems.append(f"session_end error {_run_error(events)}, want {want_end}")
    _report(
        "a turn a failed model call ended",
        problems,
        started,
        f"session={result.session_id} error={[e.get('error') for e in errors]}",
    )


def _check_capture_off(result: Any, started: float) -> None:
    events = _ended_events(result.session_id)
    problems = _token_problems(events, result) + _cost_problems(events, result)
    held = [e["event_type"] for e in events if e.get("has_content")]
    if held:
        problems.append(f"events with content: {held}")
    # The tool's output, the prompt and the model's reply name the files.
    for word in ("alpha", "current directory"):
        if word in json.dumps(events):
            problems.append(f"{word!r} left the process")
    _report(
        "capture off reports the same tokens and no content",
        problems,
        started,
        f"session={result.session_id} {_tokens_line(events, result)}",
    )


def _check_failed_capture_off(result: Any, started: float) -> None:
    events = _ended_events(result.session_id)
    problems = []
    want = {"type": result.terminal_reason or result.subtype}
    if result.api_error_status is not None:
        want["http_status"] = result.api_error_status
    if _run_error(events) != want:
        problems.append(f"session_end error {_run_error(events)}, want {want}")
    said = [text for text in (result.result, *(result.errors or [])) if text]
    if not said:
        problems.append("the SDK said nothing of the failure, so nothing is proved")
    stored = json.dumps(events)
    problems += [
        f"{text!r} left the process"
        for text in said
        if json.dumps(text[:OPENING_CHARS])[1:-1] in stored
    ]
    held = [e["event_type"] for e in events if e.get("has_content")]
    if held:
        problems.append(f"events with content: {held}")
    _report(
        f"a failed run with capture off ({want['type']})",
        problems,
        started,
        f"session={result.session_id} said={said} stored={_run_error(events)}",
    )


async def _client_run(cwd: str) -> Any:
    result = None
    async with sdk.ClaudeSDKClient(options=_options(cwd)) as client:
        for prompt in (
            "Run `ls` here and tell me the first file name.",
            "Now say the last file name, without running anything.",
        ):
            await client.query(prompt)
            async for message in client.receive_response():
                if isinstance(message, sdk.ResultMessage):
                    result = message
    return result


def main() -> None:
    wait_for_dev_stack()
    # The sensor loads its flavor's MCP policy at init, so the policy
    # section's block entry goes in first.
    _provision_mcp_block()
    try:
        _main()
    finally:
        _remove_mcp_policy()


def _main() -> None:
    init_sensor(str(uuid.uuid4()), flavor=FLAVOR)
    flightdeck_sensor.patch(quiet=True, providers=[Provider.CLAUDE_AGENT_SDK])
    print("Claude Agent SDK")

    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
    with tempfile.TemporaryDirectory(prefix="fd-sdk-") as cwd:
        for name in ("alpha.txt", "beta.txt", "gamma.txt"):
            Path(cwd, name).write_text(name)

        started = time.monotonic()
        result = asyncio.run(_query_run(cwd))
        _check_session(
            "query() run is one claude_agent_sdk session",
            result,
            started,
            since=since,
            min_calls=1,
        )

        started = time.monotonic()
        result = asyncio.run(_client_run(cwd))
        _check_session(
            "ClaudeSDKClient turns share one session",
            result,
            started,
            since=since,
            min_calls=2,
            turns=2,
        )

        started = time.monotonic()
        sdk_session, denials = asyncio.run(_stopped_run(cwd))
        _check_stop(sdk_session, denials, started)

        started = time.monotonic()
        sdk_session, denials = asyncio.run(_mcp_run(cwd))
        _check_mcp_block(sdk_session, denials, started)

        started = time.monotonic()
        _check_outcomes(asyncio.run(_outcomes_run(cwd)), started)

        started = time.monotonic()
        _check_allowed_mcp(asyncio.run(_allowed_mcp_run(cwd)), started)

        started = time.monotonic()
        _check_sub_agent(asyncio.run(_sub_agent_run(cwd)), started)

        started = time.monotonic()
        sdk_session, listed = asyncio.run(_refused_twice_run(cwd))
        _check_refused_twice(sdk_session, listed, started)

        started = time.monotonic()
        _check_one_hour(asyncio.run(_one_hour_run(cwd)), started)

        started = time.monotonic()
        _check_partial(asyncio.run(_partial_run(cwd)), started)

        started = time.monotonic()
        first, second = asyncio.run(_resumed_run(cwd))
        _check_resumed(first, second, started)

        started = time.monotonic()
        _check_reconnected(asyncio.run(_reconnecting_run(cwd)), started, since=since)

        started = time.monotonic()
        before = _flavor_estimate()
        _check_turns(asyncio.run(_turns_run(cwd)), before, started)

        started = time.monotonic()
        _check_failed(asyncio.run(_no_model_run(cwd)), started)

        # Last, on a sensor of their own: what runs report without capture.
        flightdeck_sensor.teardown()
        init_sensor(str(uuid.uuid4()), flavor=FLAVOR, capture_prompts=False)
        flightdeck_sensor.patch(quiet=True, providers=[Provider.CLAUDE_AGENT_SDK])
        started = time.monotonic()
        _check_capture_off(asyncio.run(_query_run(cwd)), started)

        for failed_run in (_no_model_run, _out_of_turns_run):
            started = time.monotonic()
            _check_failed_capture_off(asyncio.run(failed_run(cwd)), started)

    flightdeck_sensor.teardown()


if __name__ == "__main__":
    main()
