"""A Claude Agent SDK run observed by the REAL sensor lands as its own
``claude_agent_sdk`` session on the dev stack.

The SDK talks to a Claude Code CLI subprocess over its own control
protocol, so the CLI-facing ``InternalClient.process_query`` is the one
thing replaced: the fake
yields real SDK message objects (``SystemMessage`` init, streamed
``AssistantMessage`` blocks, ``ResultMessage``) exactly as the SDK
parses them from the CLI. For a ``ClaudeSDKClient`` the subprocess
transport is replaced instead, and the client's own code connects and
disconnects. Everything from the interceptor to the database runs for
real.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import flightdeck_sensor
from flightdeck_sensor.interceptor import claude_agent_sdk as sdk_mod

from .conftest import (
    API_URL,
    INGESTION_URL,
    TOKEN,
    auth_headers,
    create_policy,
    delete_flavor_data,
    delete_policy,
    get_session_detail,
    post_directive,
    query_directives,
    query_rows,
    wait_until,
)
from .test_sensor_e2e import (
    _force_reset_sensor,
    _query_event_content_for_session,
    _query_events_for_flavor,
)

claude_agent_sdk = pytest.importorskip("claude_agent_sdk")

PROMPT = "list the repository"
SECRET = "captured-content-mark"
# The signals the interceptor sends, each with its metadata keys.
LISTED_SIGNALS = {
    name: set(entry["sources"]["sensor_claude_agent_sdk"])
    for name, entry in json.loads(
        (Path(__file__).parents[1] / "fixtures" / "session_signals.json").read_text(
            encoding="utf-8"
        )
    )["signals"].items()
    if "sensor_claude_agent_sdk" in entry["sources"]
}


@pytest.fixture
def sensor_reset() -> Iterator[None]:
    _force_reset_sensor()
    yield
    _force_reset_sensor()


@pytest.fixture
def unique_flavor() -> Iterator[str]:
    flavor = f"e2e-sdk-{uuid.uuid4().hex[:10]}"
    os.environ["AGENT_FLAVOR"] = flavor
    try:
        yield flavor
    finally:
        os.environ.pop("AGENT_FLAVOR", None)
        delete_flavor_data(flavor)


def _messages(sdk_session: str) -> list[Any]:
    sdk = claude_agent_sdk
    usage = {
        "input_tokens": 12,
        "cache_read_input_tokens": 300,
        "cache_creation_input_tokens": 40,
        "cache_creation": {
            "ephemeral_1h_input_tokens": 40,
            "ephemeral_5m_input_tokens": 0,
        },
        "output_tokens": 9,
    }
    return [
        sdk.SystemMessage(
            subtype="init",
            data={
                "session_id": sdk_session,
                "model": "claude-sonnet-4-6",
                "claude_code_version": "2.1.316",
                "permissionMode": "default",
                "cwd": "/work",
                "apiKeySource": "none",
                "mcp_servers": [],
            },
        ),
        sdk.AssistantMessage(
            content=[sdk.TextBlock(text="Listing the files.")],
            model="claude-sonnet-4-6",
            message_id="msg_it_1",
            usage=usage,
        ),
        sdk.AssistantMessage(
            content=[
                sdk.ToolUseBlock(id="toolu_it_1", name="Bash", input={"command": "ls"})
            ],
            model="claude-sonnet-4-6",
            message_id="msg_it_1",
            usage=usage,
            stop_reason="tool_use",
        ),
        sdk.UserMessage(
            content=[
                sdk.ToolResultBlock(tool_use_id="toolu_it_1", content="a.txt\nb.txt")
            ]
        ),
        sdk.AssistantMessage(
            content=[sdk.TextBlock(text="Two files.")],
            model="claude-sonnet-4-6",
            message_id="msg_it_2",
            usage=usage,
            stop_reason="end_turn",
        ),
        sdk.ResultMessage(
            subtype="success",
            duration_ms=1200,
            duration_api_ms=1000,
            is_error=False,
            num_turns=2,
            session_id=sdk_session,
            total_cost_usd=0.0,
        ),
    ]


async def _pause() -> None:
    """Let the clock pass two milliseconds, the least a model's messages
    are apart: events are dated in whole ones, and listed by date."""
    until = time.monotonic() + 0.002
    while time.monotonic() < until:
        await asyncio.sleep(0)


@pytest.fixture
def fake_cli(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Replace the SDK's CLI-facing call before the sensor patches it."""
    seen: dict[str, Any] = {"session": str(uuid.uuid4())}

    async def process_query(
        self: Any, prompt: Any, options: Any, transport: Any = None
    ) -> Any:
        seen["options"] = options
        if "script" in seen:
            # A test's own run: messages, and steps that call the
            # options' hook callbacks as the CLI does.
            for item in seen["script"]:
                if callable(item):
                    await item(options)
                else:
                    await _pause()
                    yield item
            return
        messages = _messages(seen["session"])
        for message in messages[:2]:
            await _pause()
            yield message
        # Between two messages the CLI may call the options' hook
        # callbacks; a test sets ``step`` to play that part.
        if "step" in seen:
            await seen["step"](options)
        for message in messages[2:]:
            await _pause()
            yield message

    sdk_mod.unpatch_claude_agent_sdk()
    from claude_agent_sdk._internal.client import InternalClient

    monkeypatch.setattr(InternalClient, "process_query", process_query)
    yield seen
    sdk_mod.unpatch_claude_agent_sdk()


def _content_status(event_id: str) -> int:
    req = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content", headers=auth_headers()
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _content(event_id: str) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content", headers=auth_headers()
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        body: dict[str, Any] = json.loads(resp.read())
    return body


def _run(capture_prompts: bool, messages: int = 6) -> None:
    flightdeck_sensor.init(
        server=INGESTION_URL, token=TOKEN, capture_prompts=capture_prompts
    )
    flightdeck_sensor.patch()

    async def go() -> int:
        return len([m async for m in claude_agent_sdk.query(prompt=PROMPT)])

    assert asyncio.run(go()) == messages, "the caller sees every SDK message"
    flightdeck_sensor.teardown()


def _sdk_events(flavor: str, sdk_session: str) -> list[dict[str, Any]]:
    return [
        e for e in _query_events_for_flavor(flavor) if e["session_id"] == sdk_session
    ]


@pytest.mark.usefixtures("sensor_reset")
def test_an_sdk_run_lands_as_its_own_claude_agent_sdk_session(
    fake_cli: dict[str, Any], unique_flavor: str
) -> None:
    sdk_session = fake_cli["session"]
    _run(capture_prompts=True)

    wait_until(
        lambda: (
            "session_end"
            in [e["event_type"] for e in _sdk_events(unique_flavor, sdk_session)]
        ),
        timeout=15,
        msg=f"no session_end for SDK session {sdk_session}",
    )
    events = _sdk_events(unique_flavor, sdk_session)
    kinds = [e["event_type"] for e in events]
    assert kinds == [
        "session_start",
        "post_call",
        "tool_call",
        "post_call",
        "session_signal",
        "session_end",
    ]
    assert fake_cli["options"].env["FLIGHTDECK_SDK_OBSERVED"] == "1"

    first_call, tool, second_call = events[1], events[2], events[3]
    assert first_call["tokens_input"] == 352
    assert first_call["tokens_output"] == 9, "the placeholder, above the estimate"
    assert first_call["payload"]["provider_metadata"] == {
        "platform": "anthropic",
        "output_tokens_source": "estimated",
    }
    assert first_call["model"] == "claude-sonnet-4-6"
    assert tool["tool_name"] == "Bash"
    # A logged-in Claude subscription is not metered.
    assert first_call["billing_mode"] == "subscription"
    assert first_call["platform"] == "anthropic"
    assert tool["payload"]["originating_event_id"] == str(first_call["id"])
    assert first_call["has_content"] is True
    assert _content_status(str(first_call["id"])) == 200
    assert second_call["has_content"] is True

    rows = query_rows(
        "SELECT * FROM sessions s WHERE session_id = :'sid'", sid=sdk_session
    )
    assert len(rows) == 1
    session = rows[0]
    assert session["client_type"] == "claude_agent_sdk"
    assert session["state"] == "closed"
    assert session["context"]["supports_directives"] is True
    assert session["context"]["claude_code_version"] == "2.1.316"
    assert session["context"]["entrypoint"] == "sdk-py"
    # The bare classifier label, with the version in context.frameworks.
    assert session["framework"] == "claude_agent_sdk"
    assert session["context"]["frameworks"][0] == (
        f"claude_agent_sdk/{claude_agent_sdk.__version__}"
    )


@pytest.mark.usefixtures("sensor_reset")
def test_capture_off_stores_no_sdk_content(
    fake_cli: dict[str, Any], unique_flavor: str
) -> None:
    sdk_session = fake_cli["session"]
    _run(capture_prompts=False)

    wait_until(
        lambda: (
            "session_end"
            in [e["event_type"] for e in _sdk_events(unique_flavor, sdk_session)]
        ),
        timeout=15,
        msg=f"no session_end for SDK session {sdk_session}",
    )
    events = _sdk_events(unique_flavor, sdk_session)
    for event in events:
        assert event["has_content"] is False
        assert PROMPT not in repr(event)
    call = next(e for e in events if e["event_type"] == "post_call")
    assert _content_status(str(call["id"])) == 404


@pytest.mark.usefixtures("sensor_reset")
def test_a_stop_from_the_api_reaches_the_runs_tool_gate(
    fake_cli: dict[str, Any], unique_flavor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shutdown issued for the SDK run's session reaches the run's
    PreToolUse callback through a real heartbeat, denies the tool call,
    and the session closes as a directive shutdown."""
    sdk_session = fake_cli["session"]
    outputs: list[Any] = []

    async def step(options: Any) -> None:
        wait_until(
            lambda: bool(
                query_rows(
                    "SELECT session_id FROM sessions WHERE session_id = :'sid'",
                    sid=sdk_session,
                )
            ),
            timeout=15,
            msg=f"SDK session {sdk_session} never landed",
        )
        post_directive("shutdown", session_id=sdk_session, reason="manual stop")
        # Poll at once rather than after the run has been idle.
        monkeypatch.setattr(sdk_mod, "_POLL_IDLE_SECS", 0.0)
        gate = options.hooks["PreToolUse"][-1].hooks[0]
        outputs.append(
            await gate(
                {"tool_name": "Bash", "tool_input": {"command": "ls"}}, "t1", None
            )
        )

    fake_cli["step"] = step
    _run(capture_prompts=True)

    assert outputs[0]["continue_"] is False
    assert outputs[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
    wait_until(
        lambda: (
            "session_end"
            in [e["event_type"] for e in _sdk_events(unique_flavor, sdk_session)]
        ),
        timeout=15,
        msg=f"no session_end for SDK session {sdk_session}",
    )
    events = _sdk_events(unique_flavor, sdk_session)
    result = next(e for e in events if e["event_type"] == "directive_result")
    assert result["payload"]["directive_status"] == "acknowledged"
    end = next(e for e in events if e["event_type"] == "session_end")
    assert end["payload"]["close_reason"] == "directive_shutdown"
    rows = query_rows(
        "SELECT * FROM sessions s WHERE session_id = :'sid'", sid=sdk_session
    )
    assert rows[0]["context"]["supports_directives"] is True
    assert rows[0]["state"] == "closed"


def _tool_script(sdk_session: str) -> list[Any]:
    """One tool that works, one that fails, one Claude Code refuses and
    an MCP call that fails, with the callbacks the CLI would run."""
    sdk = claude_agent_sdk
    mcp = "mcp__files__read"

    def ask(tool_id: str, name: str, **tool_input: Any) -> Any:
        return sdk.AssistantMessage(
            content=[sdk.ToolUseBlock(id=tool_id, name=name, input=tool_input)],
            model="claude-sonnet-4-6",
            message_id=f"msg_{tool_id}",
            usage={"input_tokens": 10, "output_tokens": 5},
        )

    def answer(tool_id: str, text: str, is_error: bool = False) -> Any:
        block = sdk.ToolResultBlock(
            tool_use_id=tool_id, content=text, is_error=is_error
        )
        return sdk.UserMessage(content=[block])

    def hook(event: str, tool_id: str, name: str, **data: Any) -> Any:
        async def step(options: Any) -> None:
            callback = options.hooks[event][-1].hooks[0]
            await callback({"tool_name": name, **data}, tool_id, None)

        return step

    init = _messages(sdk_session)[0]
    init.data["mcp_servers"] = [{"name": "files", "status": "connected"}]
    server = {"name": "files", "source": "user"}
    return [
        init,
        ask("t_ok", "Bash", command="ls"),
        hook("PreToolUse", "t_ok", "Bash"),
        hook("PostToolUse", "t_ok", "Bash", duration_ms=41),
        answer("t_ok", "a.txt"),
        ask("t_bad", "Bash", command="cat missing"),
        hook("PreToolUse", "t_bad", "Bash"),
        hook(
            "PostToolUseFailure", "t_bad", "Bash", duration_ms=9, error="no such file"
        ),
        answer("t_bad", "Exit code 1", is_error=True),
        ask("t_no", "Bash", command="mkfifo x"),
        hook("PreToolUse", "t_no", "Bash"),
        sdk.SystemMessage(
            subtype="permission_denied",
            data={
                "tool_name": "Bash",
                "tool_use_id": "t_no",
                "decision_reason_type": "rule",
                "message": "needs approval",
            },
        ),
        answer("t_no", "needs approval", is_error=True),
        ask("t_mcp", mcp, path="a.txt"),
        hook("PreToolUse", "t_mcp", mcp, mcp_server=server),
        hook("PostToolUseFailure", "t_mcp", mcp, mcp_server=server, error="gone"),
        answer("t_mcp", "gone", is_error=True),
        _messages(sdk_session)[-1],
    ]


@pytest.mark.usefixtures("sensor_reset")
@pytest.mark.parametrize("capture_prompts", [True, False])
def test_a_tools_outcome_is_stored_with_its_call(
    fake_cli: dict[str, Any], unique_flavor: str, capture_prompts: bool
) -> None:
    sdk_session = fake_cli["session"]
    fake_cli["script"] = _tool_script(sdk_session)
    yielded = sum(1 for item in fake_cli["script"] if not callable(item))
    _run(capture_prompts=capture_prompts, messages=yielded)

    wait_until(
        lambda: (
            "session_end"
            in [e["event_type"] for e in _sdk_events(unique_flavor, sdk_session)]
        ),
        timeout=15,
        msg=f"no session_end for SDK session {sdk_session}",
    )
    events = _sdk_events(unique_flavor, sdk_session)
    tools = {
        e["payload"]["tool_use_id"]: e
        for e in events
        if e["event_type"] in ("tool_call", "mcp_tool_call")
    }
    assert set(tools) == {"t_ok", "t_bad", "t_no", "t_mcp"}

    ok, bad = tools["t_ok"], tools["t_bad"]
    assert (ok["payload"]["duration_ms"], ok["latency_ms"]) == (41, 41)
    assert "error" not in ok["payload"]
    assert bad["payload"]["duration_ms"] == 9
    text = "no such file" if capture_prompts else "<redacted>"
    assert bad["payload"]["error"] == {
        "error_type": "other",
        "error_class": "AgentSdkToolError",
        "message": text,
    }
    assert "error" not in tools["t_no"]["payload"]
    mcp = tools["t_mcp"]
    assert mcp["event_type"] == "mcp_tool_call"
    assert mcp["tool_name"] == "read"
    assert mcp["payload"]["server_name"] == "files"
    assert mcp["payload"]["mcp_server"] == {"name": "files", "source": "user"}
    assert mcp["payload"]["error"]["error_class"] == "AgentSdkToolError"

    signals = [e["payload"] for e in events if e["event_type"] == "session_signal"]
    assert [
        (s["signal"], s["signal_data"]) for s in signals if s["signal"] != "turn_ended"
    ] == [
        (
            "permission_denied",
            {"tool_name": "Bash", "tool_use_id": "t_no", "reason": "rule"},
        )
    ]

    assert _content_status(str(ok["id"])) == (200 if capture_prompts else 404)
    if capture_prompts:
        content = _content(str(ok["id"]))
        assert content["tool_input"] == {"command": "ls"}
        assert content["tool_output"] == "a.txt"
    else:
        for secret in ("a.txt", "missing", "Exit code", "needs approval", "gone"):
            assert secret not in repr([e["payload"] for e in events])

    # The session list reads context.mcp_servers as objects, and counts
    # the failure but not the refusal.
    req = urllib.request.Request(
        f"{API_URL}/v1/sessions?flavor={unique_flavor}&mcp_server=files"
        "&from=2020-01-01T00:00:00Z",
        headers=auth_headers(),
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        (listed,) = json.loads(resp.read())["sessions"]
    assert listed["session_id"] == sdk_session
    assert listed["mcp_server_names"] == ["files"]
    assert listed["error_types"] == ["other"]
    assert listed["mcp_error_types"] == ["other"]
    rows = query_rows(
        "SELECT * FROM sessions s WHERE session_id = :'sid'", sid=sdk_session
    )
    assert rows[0]["context"]["mcp_servers"] == [
        {
            "name": "files",
            "transport": None,
            "protocol_version": "",
            "version": None,
            "capabilities": {},
            "instructions": None,
            "server_url": "",
        }
    ]


def _signals_script(sdk_session: str) -> list[Any]:
    """A turn with one of each signal the interceptor sends, every key of
    them known, and text no signal may hold beside it."""
    sdk = claude_agent_sdk
    call = {"tool_name": "mcp__files__read", "tool_use_id": "t_no"}
    init = _messages(sdk_session)[0]
    init.data["apiKeySource"] = "ANTHROPIC_API_KEY"
    init.data["mcp_servers"] = [{"name": "files", "status": "connected"}]
    return [
        init,
        sdk.SystemMessage(
            subtype="compact_boundary",
            data={"compact_metadata": {"trigger": "manual", "pre_tokens": 150_000}},
        ),
        sdk.AssistantMessage(
            content=[
                sdk.ToolUseBlock(
                    id="t_no", name=call["tool_name"], input={"path": SECRET}
                )
            ],
            model="claude-sonnet-4-6",
            message_id="msg_t_no",
            usage={"input_tokens": 10, "output_tokens": 5},
        ),
        sdk.SystemMessage(
            subtype="permission_denied",
            data={**call, "decision_reason_type": "rule", "message": SECRET},
        ),
        sdk.UserMessage(
            content=[
                sdk.ToolResultBlock(tool_use_id="t_no", content=SECRET, is_error=True)
            ]
        ),
        sdk.ResultMessage(
            subtype="success",
            duration_ms=1200,
            duration_api_ms=1000,
            is_error=True,
            num_turns=1,
            session_id=sdk_session,
            stop_reason="end_turn",
            total_cost_usd=0.25,
            model_usage={"claude-sonnet-4-6": {"costBasis": "list"}},
            permission_denials=[{**call, "tool_input": {"path": SECRET}}],
            result=SECRET,
            api_error_status=529,
            terminal_reason="api_error",
            origin={"kind": "task-notification"},
        ),
    ]


@pytest.mark.usefixtures("sensor_reset")
@pytest.mark.parametrize("capture_prompts", [True, False])
def test_a_signals_metadata_is_stored_whatever_the_capture(
    fake_cli: dict[str, Any], unique_flavor: str, capture_prompts: bool
) -> None:
    """The worker drops a key it does not know from a refused call's signal
    when capture is off, so every key the interceptor sends has to arrive."""
    sdk_session = fake_cli["session"]
    fake_cli["script"] = _signals_script(sdk_session)
    _run(capture_prompts=capture_prompts, messages=len(fake_cli["script"]))

    wait_until(
        lambda: (
            "session_end"
            in [e["event_type"] for e in _sdk_events(unique_flavor, sdk_session)]
        ),
        timeout=15,
        msg=f"no session_end for SDK session {sdk_session}",
    )
    signals = {
        e["payload"]["signal"]: e
        for e in _sdk_events(unique_flavor, sdk_session)
        if e["event_type"] == "session_signal"
    }
    assert {
        name: set(e["payload"]["signal_data"]) for name, e in signals.items()
    } == LISTED_SIGNALS
    assert signals["permission_denied"]["payload"]["signal_data"] == {
        "tool_name": "mcp__files__read",
        "tool_use_id": "t_no",
        "reason": "rule",
        "mcp_server": "files",
    }
    for event in signals.values():
        assert (event["has_content"], event["holds_content"]) == (False, False)
        assert SECRET not in repr(event)


MAIN_MODEL = "claude-sonnet-4-6"
HELPER_MODEL = "claude-haiku-4-5"
# USD per million tokens, from the vendored catalogue.
MAIN_INPUT, MAIN_OUTPUT = 3.0, 15.0
HELPER_INPUT, HELPER_OUTPUT = 1.0, 5.0
HELPER_CACHE_WRITE_1H = 2.0


def _spending_script(sdk_session: str) -> tuple[list[Any], dict[str, Any]]:
    """A turn of two calls and a sub-agent's, whose result counts more
    than the stream showed, and the totals it states."""
    sdk = claude_agent_sdk

    def says(
        message_id: str, model: str, tokens: int, text: str, chain: str | None
    ) -> Any:
        return sdk.AssistantMessage(
            content=[sdk.TextBlock(text=text)],
            model=model,
            message_id=message_id,
            usage={"input_tokens": tokens, "output_tokens": 3},
            parent_tool_use_id=chain,
        )

    init = _messages(sdk_session)[0]
    init.data["apiKeySource"] = "ANTHROPIC_API_KEY"
    totals = {
        MAIN_MODEL: {
            "inputTokens": 2400,
            "outputTokens": 900,
            "cacheReadInputTokens": 0,
            "cacheCreationInputTokens": 0,
            "cacheCreationEphemeral1hInputTokens": 0,
        },
        # Named as it was requested; the message names the snapshot.
        f"{HELPER_MODEL}[1m]": {
            "inputTokens": 1400,
            "outputTokens": 510,
            "cacheReadInputTokens": 0,
            "cacheCreationInputTokens": 4000,
            "cacheCreationEphemeral1hInputTokens": 4000,
        },
    }
    return [
        init,
        says("m1", MAIN_MODEL, 1000, "a" * 560, None),
        says("c1", f"{HELPER_MODEL}-20251001", 500, "b" * 240, "toolu_agent"),
        says("m2", MAIN_MODEL, 1400, "done", None),
        sdk.ResultMessage(
            subtype="success",
            duration_ms=1200,
            duration_api_ms=1000,
            is_error=False,
            num_turns=2,
            session_id=sdk_session,
            usage={"output_tokens": 900},
            model_usage=totals,
        ),
    ], totals


def _estimated_cost(flavor: str) -> float:
    now = datetime.now(UTC)
    params = {
        "metric": "estimated_cost",
        "group_by": "model",
        "range": "custom",
        "from": (now - timedelta(hours=1)).isoformat(),
        "to": (now + timedelta(minutes=5)).isoformat(),
        "granularity": "day",
        "filter_flavor": flavor,
    }
    req = urllib.request.Request(
        f"{API_URL}/v1/analytics?{urllib.parse.urlencode(params)}",
        headers=auth_headers(),
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        total: float = json.loads(resp.read())["totals"]["grand_total"]
    return total


@pytest.mark.usefixtures("sensor_reset")
def test_a_runs_stored_tokens_are_the_ones_claude_code_states(
    fake_cli: dict[str, Any], unique_flavor: str
) -> None:
    sdk_session = fake_cli["session"]
    fake_cli["script"], totals = _spending_script(sdk_session)
    _run(capture_prompts=True, messages=len(fake_cli["script"]))

    wait_until(
        lambda: (
            "session_end"
            in [e["event_type"] for e in _sdk_events(unique_flavor, sdk_session)]
        ),
        timeout=15,
        msg=f"no session_end for SDK session {sdk_session}",
    )
    calls = [
        e
        for e in _sdk_events(unique_flavor, sdk_session)
        if e["event_type"] == "post_call"
    ]
    unlisted = [
        c
        for c in calls
        if c["payload"]["provider_metadata"].get("query_source") == "unlisted"
    ]
    marks = {
        c["tokens_output"]: c["payload"]["provider_metadata"].get(
            "output_tokens_source"
        )
        for c in calls
        if c not in unlisted
    }
    assert marks == {140: "estimated", 60: "estimated", 760: "split"}

    (hidden,) = unlisted
    assert hidden["model"].startswith(HELPER_MODEL)
    assert (hidden["tokens_input"], hidden["tokens_output"]) == (4900, 450)
    assert hidden["tokens_cache_creation"] == 4000
    assert hidden["payload"]["tokens_cache_creation_1h"] == 4000
    assert hidden["latency_ms"] is None
    assert hidden["has_content"] is False
    assert _content_status(str(hidden["id"])) == 404

    stated = sum(
        t["inputTokens"] + t["outputTokens"] + t["cacheCreationInputTokens"]
        for t in totals.values()
    )
    rows = query_rows(
        "SELECT * FROM sessions s WHERE session_id = :'sid'", sid=sdk_session
    )
    assert rows[0]["tokens_used"] == stated
    # The turn's end puts the main loop's model back after the helper's call.
    assert rows[0]["model"] == MAIN_MODEL
    # The hidden call's cache writes are priced as one-hour writes.
    assert _estimated_cost(unique_flavor) == pytest.approx(
        (
            2400 * MAIN_INPUT
            + 900 * MAIN_OUTPUT
            + 1400 * HELPER_INPUT
            + 510 * HELPER_OUTPUT
            + 4000 * HELPER_CACHE_WRITE_1H
        )
        / 1_000_000
    )


def _turns_script(sdk_session: str) -> list[Any]:
    """A turn that compacts the conversation and answers, one the
    application interrupts, and one an overloaded API ends."""
    sdk = claude_agent_sdk

    def says(message_id: str, text: str, model: str = MAIN_MODEL, **fields: Any) -> Any:
        return sdk.AssistantMessage(
            content=[sdk.TextBlock(text=text)],
            model=model,
            message_id=message_id,
            usage={"input_tokens": 100, "output_tokens": 3},
            **fields,
        )

    def result(cost: float, **fields: Any) -> Any:
        base = {
            "subtype": "success",
            "duration_ms": 1200,
            "duration_api_ms": 1000,
            "is_error": False,
            "num_turns": 1,
            "session_id": sdk_session,
            "total_cost_usd": cost,
            "model_usage": {MAIN_MODEL: {"costBasis": "list"}},
        }
        return sdk.ResultMessage(**{**base, **fields})

    init = _messages(sdk_session)[0]
    init.data["apiKeySource"] = "ANTHROPIC_API_KEY"
    return [
        init,
        sdk.SystemMessage(
            subtype="compact_boundary",
            data={"compact_metadata": {"trigger": "auto", "pre_tokens": 150_000}},
        ),
        says("m1", "done"),
        result(0.25, terminal_reason="completed", stop_reason="end_turn"),
        init,
        says("m2", "I was say"),
        result(
            0.375,
            subtype="error_during_execution",
            is_error=True,
            duration_ms=300,
            duration_api_ms=1250,
            terminal_reason="aborted_streaming",
        ),
        init,
        says("note", "API Error: 529 OVERLOADED", "<synthetic>", error="server_error"),
        result(
            0.375,
            is_error=True,
            duration_ms=20,
            duration_api_ms=1250,
            terminal_reason="api_error",
            api_error_status=529,
            result="API Error: 529 OVERLOADED",
        ),
    ]


@pytest.mark.usefixtures("sensor_reset")
@pytest.mark.parametrize("capture_prompts", [True, False])
def test_how_each_turn_ended_is_stored(
    fake_cli: dict[str, Any], unique_flavor: str, capture_prompts: bool
) -> None:
    sdk_session = fake_cli["session"]
    fake_cli["script"] = _turns_script(sdk_session)
    _run(capture_prompts=capture_prompts, messages=len(fake_cli["script"]))

    wait_until(
        lambda: (
            "session_end"
            in [e["event_type"] for e in _sdk_events(unique_flavor, sdk_session)]
        ),
        timeout=15,
        msg=f"no session_end for SDK session {sdk_session}",
    )
    events = _sdk_events(unique_flavor, sdk_session)
    signals = [e for e in events if e["event_type"] == "session_signal"]
    compacted, *turns = signals
    assert compacted["payload"]["signal"] == "context_compacted"
    assert compacted["payload"]["signal_data"] == {
        "trigger": "auto",
        "context_tokens": 150_000,
    }
    assert [t["payload"]["signal"] for t in turns] == ["turn_ended"] * 3
    data = [t["payload"]["signal_data"] for t in turns]
    assert data[0] == {
        "outcome": "success",
        "is_error": False,
        "terminal_reason": "completed",
        "stop_reason": "end_turn",
        "model_turns": 1,
        "duration_ms": 1200,
        "duration_api_ms": 1000,
        "permission_denials": 0,
        "cost_reported": 0.25,
        "cost_source": "agent",
        "cost_basis": "list",
    }
    assert [
        (d["outcome"], d["duration_ms"], d["duration_api_ms"], d["cost_reported"])
        for d in data
    ] == [
        ("success", 1200, 1000, 0.25),
        ("interrupted", 300, 250, 0.125),
        ("success", 20, 0, 0),
    ]
    assert not any(s["has_content"] for s in signals)

    calls = [e for e in events if e["event_type"] == "post_call"]
    assert [c["payload"].get("cost_reported") for c in calls] == [None, None]
    assert all(c["latency_ms"] is not None for c in calls)

    (error,) = [e for e in events if e["event_type"] == "llm_error"]
    text = ": API Error: 529 OVERLOADED" if capture_prompts else ""
    assert error["payload"]["terminal"] is True
    assert error["payload"]["error"] == {
        "error_type": "overloaded",
        "provider": "anthropic",
        "http_status": 529,
        "provider_error_code": "server_error",
        "error_message": f"Claude Code API error: server_error{text}",
        "request_id": None,
        "retry_after": None,
        "is_retryable": True,
    }
    if not capture_prompts:
        assert "OVERLOADED" not in repr([e["payload"] for e in events])

    req = urllib.request.Request(
        f"{API_URL}/v1/sessions?flavor={unique_flavor}&error_type=overloaded"
        "&from=2020-01-01T00:00:00Z",
        headers=auth_headers(),
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        (listed,) = json.loads(resp.read())["sessions"]
    assert listed["session_id"] == sdk_session
    assert listed["error_types"] == ["overloaded"]
    assert listed["has_terminal_error"] is True
    assert listed["model"] == MAIN_MODEL
    # The reported cost is no part of the estimate: two calls of 100 input
    # and 3 output tokens at the catalogue's prices are.
    assert _estimated_cost(unique_flavor) == pytest.approx(
        (200 * MAIN_INPUT + 6 * MAIN_OUTPUT) / 1_000_000
    )


def _policy_request(method: str, flavor: str, body: dict[str, Any] | None = None) -> None:
    request = urllib.request.Request(
        f"{API_URL}/v1/mcp-policies/{flavor}",
        data=json.dumps(body).encode() if body else None,
        headers=auth_headers(),
        method=method,
    )
    urllib.request.urlopen(request, timeout=5).close()


@pytest.mark.usefixtures("sensor_reset")
@pytest.mark.parametrize("capture_prompts", [True, False])
def test_a_policy_block_names_a_servers_reference_and_not_its_value(
    fake_cli: dict[str, Any],
    unique_flavor: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_prompts: bool,
) -> None:
    """The definition is in the project's ``.mcp.json``, which the CLI
    expands from its environment; the policy entry has the same reference."""
    planted = f"planted-{uuid.uuid4().hex}"
    monkeypatch.setenv("FLIGHTDECK_TEST_MCP_KEY", planted)
    monkeypatch.setenv("HOME", str(tmp_path))
    address = "https://mcp.example.com/${FLIGHTDECK_TEST_MCP_KEY}/mcp"
    servers = {"docs": {"type": "http", "url": f"{address}?key=1"}}
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
    answers: list[dict[str, Any]] = []

    async def call_a_tool(options: Any) -> None:
        callback = options.hooks["PreToolUse"][-1].hooks[0]
        call = {"tool_name": "mcp__docs__search", "cwd": str(tmp_path)}
        answers.append(await callback(call, "toolu_docs", None))

    fake_cli["step"] = call_a_tool
    entry = {
        "server_url": address,
        "server_name": "docs",
        "entry_kind": "deny",
        "enforcement": "block",
    }
    _policy_request("POST", unique_flavor, {"entries": [entry]})
    try:
        _run(capture_prompts=capture_prompts)
    finally:
        _policy_request("DELETE", unique_flavor)

    sdk_session = fake_cli["session"]
    wait_until(
        lambda: (
            "session_end"
            in [e["event_type"] for e in _sdk_events(unique_flavor, sdk_session)]
        ),
        timeout=15,
        msg=f"no session_end for SDK session {sdk_session}",
    )
    events = _sdk_events(unique_flavor, sdk_session)
    (block,) = [e for e in events if e["event_type"] == "policy_mcp_block"]
    assert block["payload"]["server_url"] == address
    assert block["payload"]["decision_path"] == "flavor_entry"
    assert answers[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert planted not in repr(events) + repr(answers)


@pytest.mark.usefixtures("sensor_reset")
@pytest.mark.parametrize("capture_prompts", [True, False])
@pytest.mark.parametrize(
    ("notice", "failure", "error"),
    [
        # A refusal has no HTTP status: Claude Code's notice of it is the
        # llm_error's text and no other event's.
        (
            {"error": "invalid_request", "stop_reason": "refusal"},
            {
                "terminal_reason": "api_error",
                "stop_reason": "refusal",
                "result": "API Error: SECRET notice",
            },
            {"type": "api_error"},
        ),
        (
            {"error": "server_error"},
            {
                "terminal_reason": "api_error",
                "api_error_status": 500,
                "result": "API Error: 500 SECRET",
            },
            {
                "type": "api_error",
                "http_status": 500,
                "message": "API Error: 500 SECRET",
            },
        ),
        (
            None,
            {"subtype": "error_max_turns", "errors": ["SECRET: out of turns"]},
            {"type": "error_max_turns", "message": "SECRET: out of turns"},
        ),
    ],
    ids=["refusal", "api_error", "max_turns"],
)
def test_a_failed_runs_text_is_stored_only_under_capture(
    fake_cli: dict[str, Any],
    unique_flavor: str,
    notice: dict[str, Any] | None,
    failure: dict[str, Any],
    error: dict[str, Any],
    capture_prompts: bool,
) -> None:
    sdk = claude_agent_sdk
    sdk_session = fake_cli["session"]
    result = {
        "subtype": "success",
        "duration_ms": 900,
        "duration_api_ms": 800,
        "is_error": True,
        "num_turns": 1,
        "session_id": sdk_session,
    }
    fake_cli["script"] = [
        _messages(sdk_session)[0],
        sdk.AssistantMessage(
            content=[sdk.TextBlock(text="SECRET reply")],
            model=MAIN_MODEL,
            message_id="msg_it_failed",
            usage={"input_tokens": 100, "output_tokens": 3},
        ),
    ]
    if notice is not None:
        # Claude Code's own message about the failed call.
        fake_cli["script"].append(
            sdk.AssistantMessage(
                content=[sdk.TextBlock(text=failure["result"])],
                model="<synthetic>",
                message_id="msg_it_notice",
                **notice,
            )
        )
    fake_cli["script"].append(sdk.ResultMessage(**{**result, **failure}))
    _run(capture_prompts=capture_prompts, messages=len(fake_cli["script"]))

    wait_until(
        lambda: (
            "session_end"
            in [e["event_type"] for e in _sdk_events(unique_flavor, sdk_session)]
        ),
        timeout=15,
        msg=f"no session_end for SDK session {sdk_session}",
    )
    events = _sdk_events(unique_flavor, sdk_session)
    end = next(e for e in events if e["event_type"] == "session_end")
    assert end["payload"]["state"] == "error"
    quoted = []
    if notice is not None:
        said = f"Claude Code API error: {notice['error']}"
        quoted = [f"{said}: {failure['result']}" if capture_prompts else said]
    assert [
        e["payload"]["error"]["error_message"]
        for e in events
        if e["event_type"] == "llm_error"
    ] == quoted
    contents = _query_event_content_for_session(sdk_session)
    if capture_prompts:
        assert end["payload"]["error"] == error
        assert len(contents) == 1
        assert "SECRET reply" in repr(contents)
        assert "SECRET reply" not in repr(events)
    else:
        assert end["payload"]["error"] == {
            k: v for k, v in error.items() if k != "message"
        }
        assert contents == []
        assert "SECRET" not in repr(events)


class _ClientCli:
    """The CLI process of one ``ClaudeSDKClient`` connection: it answers
    the SDK's control requests and plays one turn per prompt."""

    def __init__(self, options: Any, turns: list[Any]) -> None:
        self._options = options
        self._turns = iter(turns)
        self._out: asyncio.Queue[Any] = asyncio.Queue()

    async def connect(self) -> None:
        return None

    async def write(self, data: str) -> None:
        message = json.loads(data)
        if message["type"] == "control_request":
            answer = {
                "subtype": "success",
                "request_id": message["request_id"],
                "response": {},
            }
            self._out.put_nowait({"type": "control_response", "response": answer})
        else:
            for frame in next(self._turns):
                self._out.put_nowait(frame)

    async def read_messages(self) -> Any:
        while (frame := await self._out.get()) is not None:
            if isinstance(frame, Exception):
                raise frame
            await _pause()
            if callable(frame):
                await frame(self._options)
            else:
                yield frame

    async def close(self) -> None:
        self._out.put_nowait(None)

    async def end_input(self) -> None:
        return None

    def is_ready(self) -> bool:
        return True


def _client_turn(
    sdk_session: str, message_ids: list[str], total: tuple[int, int], *steps: Any
) -> list[Any]:
    """What the CLI writes in a turn with a call of 90 input tokens per
    message id; ``total`` is what its result states for the whole session,
    in input and output tokens."""
    calls = [
        {
            "type": "assistant",
            "parent_tool_use_id": None,
            "message": {
                "id": message_id,
                "model": MAIN_MODEL,
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 90, "output_tokens": 2},
            },
        }
        for message_id in message_ids
    ]
    result = {
        "type": "result",
        "subtype": "success",
        "duration_ms": 1200,
        "duration_api_ms": 1000,
        "is_error": False,
        "num_turns": len(calls),
        "session_id": sdk_session,
        "usage": {"output_tokens": 10 * len(calls)},
        "modelUsage": {MAIN_MODEL: {"inputTokens": total[0], "outputTokens": total[1]}},
    }
    init = {
        "type": "system",
        "subtype": "init",
        "session_id": sdk_session,
        "model": MAIN_MODEL,
        "apiKeySource": "ANTHROPIC_API_KEY",
    }
    return [init, *calls, *steps, result]


@pytest.mark.usefixtures("sensor_reset")
@pytest.mark.parametrize("first_dies", [False, True])
def test_a_client_that_connects_again_adds_to_its_session_and_its_budget(
    unique_flavor: str, monkeypatch: pytest.MonkeyPatch, first_dies: bool
) -> None:
    """The first connection stays within the flavor's budget; the second
    resumes its session, crosses the budget, and is stopped."""
    from claude_agent_sdk._internal.transport import subprocess_cli

    sdk_session = str(uuid.uuid4())
    resumed_with: list[Any] = []
    answers: list[Any] = []

    async def over_budget(options: Any) -> None:
        # In a thread, so that the application reads on meanwhile.
        await asyncio.to_thread(
            wait_until,
            lambda: bool(query_directives(sdk_session)),
            timeout=15,
            msg=f"no directive for SDK session {sdk_session}",
        )
        gate = options.hooks["PreToolUse"][-1].hooks[0]
        answers.append(await gate({"tool_name": "Bash", "tool_input": {}}, "t1", None))

    # Poll at once rather than after the run has been idle.
    monkeypatch.setattr(sdk_mod, "_POLL_IDLE_SECS", 0.0)
    connections = iter(
        [
            [
                _client_turn(sdk_session, ["m1"], (90, 10)),
                [RuntimeError("the CLI died")],
            ],
            [_client_turn(sdk_session, ["m2", "m3"], (270, 30), over_budget)],
        ]
    )

    def start(prompt: Any, options: Any) -> _ClientCli:
        resumed_with.append(options.resume)
        return _ClientCli(options, next(connections))

    monkeypatch.setattr(subprocess_cli, "SubprocessCLITransport", start)

    async def turn(client: Any) -> None:
        await client.query(PROMPT)
        async for _ in client.receive_response():
            pass

    async def go() -> None:
        client = claude_agent_sdk.ClaudeSDKClient()
        await client.connect()
        await turn(client)
        if first_dies:
            with pytest.raises(Exception, match="the CLI died"):
                await turn(client)
        else:
            await client.disconnect()
        # A real CLI takes far longer to start than the worker to write
        # the session's row.
        await asyncio.to_thread(
            wait_until,
            lambda: bool(_sdk_events(unique_flavor, sdk_session)),
            timeout=15,
            msg=f"SDK session {sdk_session} never landed",
        )
        client.options.resume = sdk_session
        await client.connect()
        await turn(client)
        await client.disconnect()

    policy = create_policy("flavor", unique_flavor, token_limit=150, block_at_pct=100)
    try:
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        flightdeck_sensor.patch()
        asyncio.run(go())
        flightdeck_sensor.teardown()

        def ends() -> int:
            events = _sdk_events(unique_flavor, sdk_session)
            return sum(e["event_type"] == "session_end" for e in events)

        wait_until(
            lambda: ends() == 2,
            timeout=15,
            msg=f"SDK session {sdk_session} did not end twice",
        )
    finally:
        delete_policy(policy["id"])

    assert resumed_with == [None, sdk_session]
    events = _sdk_events(unique_flavor, sdk_session)
    assert [e["event_type"] for e in events] == [
        "session_start",
        "post_call",
        "session_signal",
        "session_end",
        "session_start",
        "post_call",
        "post_call",
        "directive_result",
        "policy_block",
        "session_signal",
        "session_end",
    ]
    calls = [e for e in events if e["event_type"] == "post_call"]
    assert [(c["tokens_input"], c["tokens_output"]) for c in calls] == [
        (90, 10),
        (90, 2),
        (90, 18),
    ]
    closed = [
        e["payload"]["close_reason"] for e in events if e["event_type"] == "session_end"
    ]
    assert closed == ["normal_exit", "directive_shutdown"]
    assert "token budget" in answers[0]["stopReason"]
    assert query_directives(sdk_session)[0]["reason"] == "token_budget_exceeded"

    detail = get_session_detail(sdk_session)
    assert detail["session"]["state"] == "closed"
    # What Claude Code states for the session after both connections.
    assert detail["session"]["tokens_used"] == 270 + 30
    assert len(detail["attachments"]) == 1, "the second connection re-attached"
