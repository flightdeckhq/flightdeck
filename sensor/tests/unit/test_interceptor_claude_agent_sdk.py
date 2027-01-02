"""Unit tests for the Claude Agent SDK interceptor.

The SDK's CLI-facing ``InternalClient.process_query`` and the
``ClaudeSDKClient`` transport are replaced by fakes that yield real
SDK message objects, so the interceptor's mapping (session_start /
post_call / tool_call / session_end), its options handling and its
fail-open posture are checked without a CLI.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from flightdeck_sensor.core.agent_id import derive_agent_id
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import SensorConfig
from flightdeck_sensor.interceptor import claude_agent_sdk as sdk_mod
from flightdeck_sensor.interceptor import tool_credentials
from flightdeck_sensor.interceptor.tool_credentials import credentials_given
from flightdeck_sensor.transport.body_limit import serialize_event
from flightdeck_sensor.transport.client import ControlPlaneClient
from tests.unit.test_fault_log_lines import without_place

if TYPE_CHECKING:
    from collections.abc import Iterator

SDK_SESSION = "7d6a4c1e-2b3f-4a5b-9c8d-0e1f2a3b4c5d"


def _sdk_or_skip() -> Any:
    if not sdk_mod._ensure_imported():
        pytest.skip("claude-agent-sdk not installed")
    return sdk_mod._sdk


class _Queue:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def enqueue(self, payload: dict[str, Any]) -> None:
        self.events.append(payload)


def _session(*, capture_prompts: bool = True) -> tuple[Session, _Queue]:
    config = SensorConfig(
        server="http://localhost:9999",
        token="tok",
        agent_id="22222222-2222-2222-2222-222222222222",
        agent_name="sdk-host",
        user_name="tester",
        hostname="host1",
        client_type="flightdeck_sensor",
        agent_flavor="playground-sdk",
        agent_type="production",
        capture_prompts=capture_prompts,
        quiet=True,
    )
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.return_value = (None, False)
    queue = _Queue()
    return Session(config=config, client=client, event_queue=queue), queue  # type: ignore[arg-type]


def _messages(
    sdk: Any, *, api_key_source: str = "user", is_error: bool = False, turn: int = 1
) -> list[Any]:
    usage = {
        "input_tokens": 10,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 20,
        "cache_creation": {"ephemeral_1h_input_tokens": 20, "ephemeral_5m_input_tokens": 0},
        "output_tokens": 5,
    }
    return [
        sdk.SystemMessage(
            subtype="init",
            data={
                "session_id": SDK_SESSION,
                "model": "claude-opus-5-5",
                "claude_code_version": "2.1.316",
                "permissionMode": "default",
                "cwd": "/work",
                "apiKeySource": api_key_source,
                "mcp_servers": [{"name": "github", "status": "connected"}],
            },
        ),
        # One assistant message streamed as two blocks under one id.
        sdk.AssistantMessage(
            content=[sdk.TextBlock(text="Listing.")],
            model="claude-opus-5-5",
            message_id=f"msg_{turn}_1",
            usage=usage,
        ),
        sdk.AssistantMessage(
            content=[sdk.ToolUseBlock(id=f"toolu_{turn}", name="Bash", input={"command": "ls"})],
            model="claude-opus-5-5",
            message_id=f"msg_{turn}_1",
            usage=usage,
            stop_reason="tool_use",
        ),
        sdk.UserMessage(
            content=[sdk.ToolResultBlock(tool_use_id=f"toolu_{turn}", content="alpha.txt")]
        ),
        sdk.AssistantMessage(
            content=[sdk.TextBlock(text="Done.")],
            model="claude-opus-5-5",
            message_id=f"msg_{turn}_2",
            usage=usage,
            stop_reason="end_turn",
        ),
        sdk.ResultMessage(
            subtype="error_max_turns" if is_error else "success",
            duration_ms=900,
            duration_api_ms=800,
            is_error=is_error,
            num_turns=2,
            session_id=SDK_SESSION,
            total_cost_usd=0.01,
            errors=["max turns reached"] if is_error else None,
        ),
    ]


@pytest.fixture()
def patched(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The SDK with a fake CLI behind ``query()``, patched."""
    sdk = _sdk_or_skip()
    seen: dict[str, Any] = {}

    async def fake_process_query(
        self: Any, prompt: Any, options: Any, transport: Any = None
    ) -> Any:
        seen["options"] = options
        for message in seen["messages"]:
            if isinstance(message, Exception):
                raise message
            if callable(message):
                # A step of the run between messages: the CLI calling
                # the options' hook callbacks.
                await message(options)
                continue
            yield message

    monkeypatch.setattr(sdk_mod._internal_client, "process_query", fake_process_query)
    sdk_mod.patch_claude_agent_sdk(quiet=True)
    yield sdk, seen
    sdk_mod.unpatch_claude_agent_sdk()


def _run_query(sdk: Any, prompt: str = "list the repo", options: Any = None) -> list[Any]:
    async def go() -> list[Any]:
        return [m async for m in sdk.query(prompt=prompt, options=options)]

    return asyncio.run(go())


def test_a_query_run_is_its_own_claude_agent_sdk_session(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)
    caller_options = sdk.ClaudeAgentOptions(env={"KEEP": "1"})

    yielded = _run_query(sdk, options=caller_options)

    assert len(yielded) == 6, "the caller sees every message, unchanged"
    assert caller_options.env == {"KEEP": "1"}, "the caller's options are not mutated"
    assert seen["options"].env == {"KEEP": "1", "FLIGHTDECK_SDK_OBSERVED": "1"}
    kinds = [e["event_type"] for e in queue.events]
    assert kinds == [
        "session_start",
        "post_call",
        "tool_call",
        "post_call",
        "session_signal",
        "session_end",
    ]
    agent_id = str(
        derive_agent_id(
            agent_type="production",
            user="tester",
            hostname="host1",
            client_type="claude_agent_sdk",
            agent_name="sdk-host",
        )
    )
    for event in queue.events:
        assert event["session_id"] == SDK_SESSION
        assert event["client_type"] == "claude_agent_sdk"
        assert event["agent_id"] == agent_id
    start = queue.events[0]
    assert start["context"]["supports_directives"] is True
    assert start["context"]["claude_code_version"] == "2.1.316"
    assert start["context"]["mcp_servers"] == [
        {
            "name": "github",
            "transport": None,
            "protocol_version": "",
            "version": None,
            "capabilities": {},
            "instructions": None,
            "server_url": "",
        }
    ], "the object every client sends, never a bare name"
    assert start["capture_prompts"] is True


def test_a_run_carries_the_bare_framework_label_and_the_version_in_context(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every event of a run says ``framework=claude_agent_sdk``, the
    classifier's label, never a versioned or hyphenated form; the version
    leads the session_start's context.frameworks, ahead of the process's
    other frameworks, with the SDK's own classifier entry not repeated."""
    sdk, seen = patched
    session, queue = _session()
    session.set_context(
        {"os": "Linux", "frameworks": ["claude_agent_sdk/0.0.1", "langchain/1.4.4"]}
    )
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)

    _run_query(sdk)

    assert queue.events
    for event in queue.events:
        assert event["framework"] == "claude_agent_sdk"
    start = queue.events[0]
    assert start["context"]["frameworks"] == [
        f"claude_agent_sdk/{sdk.__version__}",
        "langchain/1.4.4",
    ]
    assert start["context"]["os"] == "Linux"


def test_a_streamed_assistant_message_is_one_post_call_with_its_tool_calls(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)
    _run_query(sdk)
    first, tool, second = queue.events[1], queue.events[2], queue.events[3]
    assert first["tokens_input"] == 130
    assert first["tokens_output"] == 6, "25 characters, above the placeholder of 5"
    assert first["provider_metadata"]["output_tokens_source"] == "estimated"
    assert first["tokens_cache_read"] == 100
    assert first["tokens_cache_creation_1h"] == 20
    assert first["stop_reason"] == "tool_use"
    assert first["billing_mode"] == "metered"
    assert first["content"]["messages"] == [{"role": "user", "content": "list the repo"}]
    assert [b["type"] for b in first["content"]["response"]["content"]] == ["text", "tool_use"]
    assert tool["tool_name"] == "Bash"
    assert tool["originating_event_id"] == first["id"]
    assert tool["tool_use_id"] == "toolu_1"
    assert tool["content"]["tool_input"] == {"command": "ls"}
    assert tool["content"]["tool_output"] == "alpha.txt"
    assert "error" not in tool
    assert second["content"]["messages"] == [], "the prompt belongs to the first call only"
    assert second["tokens_used_session"] == 271


def test_capture_off_sends_no_content(patched: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    sdk, seen = patched
    session, queue = _session(capture_prompts=False)
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)
    _run_query(sdk)
    for event in queue.events:
        assert event["has_content"] is False
        assert event["content"] is None
    assert "list the repo" not in repr(queue.events)
    assert "alpha.txt" not in repr(queue.events)


def test_a_claude_login_is_a_subscription_and_a_failed_run_ends_in_error(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk, api_key_source="none", is_error=True)
    _run_query(sdk)
    assert queue.events[1]["billing_mode"] == "subscription"
    end = queue.events[-1]
    assert end["state"] == "error"
    assert end["error"] == {"type": "error_max_turns", "message": "max turns reached"}


def test_a_run_that_stops_without_a_result_still_ends_and_the_error_reaches_the_caller(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = [*_messages(sdk)[:2], RuntimeError("cli exited")]
    with pytest.raises(RuntimeError, match="cli exited"):
        _run_query(sdk)
    assert [e["event_type"] for e in queue.events] == ["session_start", "post_call", "session_end"]


def test_without_a_sensor_session_the_sdk_runs_untouched(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: None)
    seen["messages"] = _messages(sdk)
    _run_query(sdk, options=None)
    assert "FLIGHTDECK_SDK_OBSERVED" not in (seen["options"].env or {})


def test_a_query_imported_before_patch_is_still_observed(monkeypatch: pytest.MonkeyPatch) -> None:
    sdk = _sdk_or_skip()
    from claude_agent_sdk import query as early_query

    seen: dict[str, Any] = {}

    async def fake_process_query(
        self: Any, prompt: Any, options: Any, transport: Any = None
    ) -> Any:
        for message in _messages(sdk):
            yield message

    monkeypatch.setattr(sdk_mod._internal_client, "process_query", fake_process_query)
    sdk_mod.patch_claude_agent_sdk(quiet=True)
    try:
        session, queue = _session()
        monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)

        async def go() -> None:
            seen["n"] = len([m async for m in early_query(prompt="hi")])

        asyncio.run(go())
    finally:
        sdk_mod.unpatch_claude_agent_sdk()
    assert seen["n"] == 6
    assert [e["event_type"] for e in queue.events][0] == "session_start"


def test_a_reporting_failure_never_reaches_the_caller(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, _ = _session()

    def broken(payload: dict[str, Any]) -> None:
        raise OSError("queue gone")

    session.event_queue = MagicMock(enqueue=broken)
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)
    assert len(_run_query(sdk)) == 6


# What of the run's report is made to fail -> the line the fault leaves, and
# how often. The run of _messages() makes two calls; the first is reported,
# or counted, as the second's message arrives, the second at the turn's
# result.
_REPORT_FAULTS: dict[str, tuple[Any, str, str, int]] = {
    "a call's report": (
        sdk_mod.SdkRun,
        "_send_call",
        "Failed to report a Claude Agent SDK call (RuntimeError)",
        2,
    ),
    "a call's message": (
        sdk_mod,
        "_block_dict",
        "Failed to report a Claude Agent SDK call (RuntimeError)",
        2,
    ),
    "a turn's end": (
        sdk_mod.SdkRun,
        "_end_turn",
        "Failed to report a Claude Agent SDK message (RuntimeError)",
        1,
    ),
    "the run's end": (
        sdk_mod.SdkRun,
        "_flush_all",
        "Failed to report the end of a Claude Agent SDK run (RuntimeError)",
        1,
    ),
    "a call's count": (
        sdk_mod.usage.UsageLedger,
        "record",
        "Failed to count a Claude Agent SDK call; its output is an estimate (RuntimeError)",
        1,
    ),
    "a turn's tokens": (
        sdk_mod.usage.UsageLedger,
        "close_turn",
        "Failed to settle a Claude Agent SDK turn's tokens; its last output is an estimate "
        "(RuntimeError)",
        1,
    ),
}


@pytest.mark.parametrize("fault", _REPORT_FAULTS)
def test_a_reporting_failure_is_logged_without_its_text(
    patched: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fault: str
) -> None:
    """The text of a fault can quote the caller's content, which is never
    logged: a line for each names the exception's class, a WARNING the first
    time and at debug level when it comes again."""
    owner, attr, line, times = _REPORT_FAULTS[fault]
    sdk, seen = patched
    session, _ = _session()
    secret = "SECRET-CONTENT-8d2e"

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(secret)

    monkeypatch.setattr(owner, attr, broken)
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)
    with caplog.at_level("DEBUG", logger="flightdeck_sensor"):
        assert len(_run_query(sdk)) == 6
    logged = [r for r in caplog.records if r.name == sdk_mod._log.name]
    said = [(r.levelname, r.getMessage()) for r in logged if r.getMessage().startswith("Failed")]
    assert [without_place(message) for _, message in said] == [line] * times
    assert [level for level, _ in said] == ["WARNING", *["DEBUG"] * (times - 1)]
    assert all(r.exc_info is None for r in logged)
    assert secret not in caplog.text


@pytest.mark.parametrize("fault", ["reading", "sending"])
@pytest.mark.parametrize("lost", ["Listing.", "Done."])
def test_a_call_that_cannot_be_reported_is_lost_alone(
    patched: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    lost: str,
    fault: str,
) -> None:
    """The first call is reported as the second's message arrives, the second
    at the turn's result: neither what arrived nor the run's end goes with
    it, and the one WARNING is for the one call."""
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)
    read, send = sdk_mod._block_dict, sdk_mod.SdkRun._send_call

    def failing_read(block: Any) -> dict[str, Any]:
        if getattr(block, "text", None) == lost:
            raise RuntimeError("SECRET-CONTENT-8d2e")
        return read(block)

    def failing_send(self: Any, chain: Any, pending: dict[str, Any], *args: Any) -> None:
        if pending["blocks"][0].get("text") == lost:
            raise RuntimeError("SECRET-CONTENT-8d2e")
        send(self, chain, pending, *args)

    if fault == "reading":
        monkeypatch.setattr(sdk_mod, "_block_dict", failing_read)
    else:
        monkeypatch.setattr(sdk_mod.SdkRun, "_send_call", failing_send)
    assert len(_run_query(sdk)) == 6

    reported = [
        e["content"]["response"]["content"][0]["text"]
        for e in queue.events
        if e["event_type"] == "post_call" and e["has_content"]
    ]
    assert reported == [text for text in ("Listing.", "Done.") if text != lost]
    signals = [e["signal"] for e in queue.events if e["event_type"] == "session_signal"]
    assert signals == ["turn_ended"]
    assert queue.events[-1]["event_type"] == "session_end"
    (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert without_place(warning) == "Failed to report a Claude Agent SDK call (RuntimeError)"


def test_the_output_of_a_message_that_could_not_be_read_makes_the_turns_last_an_estimate(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turn's result counts both calls, so what it leaves for the last is
    the last's and the lost one's. The next turn is counted as ever."""
    sdk, run = play
    read = sdk_mod._block_dict

    def failing_read(block: Any) -> dict[str, Any]:
        if getattr(block, "text", None) == "lost":
            raise RuntimeError
        return read(block)

    monkeypatch.setattr(sdk_mod, "_block_dict", failing_read)
    queue = run(
        _says(sdk, "m1", "lost"),
        _says(sdk, "m2", "kept"),
        _turn_result(sdk, usage={"output_tokens": 300}, model_usage={MAIN: _totals(20, 300)}),
        _says(sdk, "m3", "next"),
        _turn_result(sdk, usage={"output_tokens": 40}, model_usage={MAIN: _totals(30, 340)}),
    )
    listed = [c for c in _model_calls(queue) if "query_source" not in c["provider_metadata"]]
    assert [_output_and_source(call) for call in listed] == [(300, "estimated"), (40, None)]
    assert sum(call["tokens_output"] for call in _model_calls(queue)) == 340


def test_a_client_session_spans_turns_and_ends_at_disconnect(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, _ = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    turns = [_messages(sdk), _messages(sdk, turn=2)[1:]]
    connected: list[Any] = []

    async def fake_connect(self: Any, prompt: Any = None) -> None:
        connected.append(self.options)

    async def fake_receive(self: Any) -> Any:
        for message in turns.pop(0):
            yield message

    async def fake_send(self: Any, prompt: Any, session_id: str = "default") -> None:
        return None

    async def fake_disconnect(self: Any) -> None:
        return None

    # The fakes stand in for the transport. They go on once the SDK has its
    # own methods back, which are then what monkeypatch puts back.
    sdk_mod.unpatch_claude_agent_sdk()
    monkeypatch.setattr(sdk.ClaudeSDKClient, "connect", fake_connect)
    monkeypatch.setattr(sdk.ClaudeSDKClient, "receive_messages", fake_receive)
    monkeypatch.setattr(sdk.ClaudeSDKClient, "query", fake_send)
    monkeypatch.setattr(sdk.ClaudeSDKClient, "disconnect", fake_disconnect)
    sdk_mod.patch_claude_agent_sdk(quiet=True)

    async def go() -> None:
        client = sdk.ClaudeSDKClient(options=sdk.ClaudeAgentOptions())
        await client.connect()
        assert connected[0].env["FLIGHTDECK_SDK_OBSERVED"] == "1"
        await client.query("first")
        _ = [m async for m in client.receive_messages()]
        await client.query("second")
        _ = [m async for m in client.receive_messages()]
        await client.disconnect()

    asyncio.run(go())
    kinds = [e["event_type"] for e in queue.events]
    assert kinds.count("session_start") == 1
    assert kinds.count("session_end") == 1
    assert kinds[-1] == "session_end"
    calls = [e for e in queue.events if e["event_type"] == "post_call" and e["content"]["messages"]]
    assert [c["content"]["messages"][0]["content"] for c in calls] == ["first", "second"]


def test_unpatch_restores_the_sdk() -> None:
    sdk = _sdk_or_skip()
    internal = sdk_mod._internal_client
    original_process_query = internal.process_query
    original_connect = sdk.ClaudeSDKClient.connect
    sdk_mod.patch_claude_agent_sdk(quiet=True)
    sdk_mod.patch_claude_agent_sdk(quiet=True)
    assert internal.process_query is not original_process_query
    sdk_mod.unpatch_claude_agent_sdk()
    assert internal.process_query is original_process_query
    assert sdk.ClaudeSDKClient.connect is original_connect
    assert not getattr(sdk.ClaudeSDKClient, "_flightdeck_patched", False)


def test_the_internal_query_path_exists() -> None:
    """The ``query()`` wrap depends on a private SDK method; a release
    that moves it must fail here rather than skip the interceptor."""
    _sdk_or_skip()
    assert sdk_mod._internal_client is not None
    assert hasattr(sdk_mod._internal_client, "process_query")


def test_without_the_internal_path_the_client_is_still_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sdk = _sdk_or_skip()
    monkeypatch.setattr(sdk_mod, "_internal_client", None)
    original_connect = sdk.ClaudeSDKClient.connect
    with caplog.at_level("WARNING", logger="flightdeck_sensor.interceptor.claude_agent_sdk"):
        sdk_mod.patch_claude_agent_sdk(quiet=True)
    try:
        assert "query() runs are not reported" in caplog.text
        assert sdk.ClaudeSDKClient.connect is not original_connect
    finally:
        sdk_mod.unpatch_claude_agent_sdk()
    assert sdk.ClaudeSDKClient.connect is original_connect
    assert "process_query" not in sdk_mod._originals


def _assistant(
    sdk: Any,
    message_id: str,
    text: str,
    *,
    chain: str | None = None,
    model: str = "claude-opus-5-5",
) -> Any:
    usage = {"input_tokens": 10, "output_tokens": 5}
    return sdk.AssistantMessage(
        content=[sdk.TextBlock(text=text)],
        model=model,
        message_id=message_id,
        usage=usage,
        parent_tool_use_id=chain,
    )


def _result(sdk: Any, *, is_error: bool = False) -> Any:
    return sdk.ResultMessage(
        subtype="error_during_execution" if is_error else "success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=1,
        session_id=SDK_SESSION,
        errors=["boom"] if is_error else None,
    )


def test_a_query_with_several_results_ends_once_after_the_last(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    init = _messages(sdk)[0]
    seen["messages"] = [
        init,
        _assistant(sdk, "m1", "first turn"),
        _result(sdk),
        # A background task wakes the run for another turn.
        _assistant(sdk, "m2", "second turn"),
        _result(sdk, is_error=True),
    ]
    _run_query(sdk)
    kinds = [e["event_type"] for e in queue.events]
    turn = ["post_call", "session_signal"]
    assert kinds == ["session_start", *turn, *turn, "session_end"]
    assert queue.events[-1]["state"] == "error", "the session ends in the last result's state"
    assert queue.events[3]["tokens_used_session"] == 30


def test_interleaved_sub_agent_messages_are_each_counted_once(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = [
        _messages(sdk)[0],
        _assistant(sdk, "parent", "a1"),
        _assistant(sdk, "child", "b1", chain="toolu_task"),
        _assistant(sdk, "parent", "a2"),
        _assistant(sdk, "child", "b2", chain="toolu_task"),
        sdk.UserMessage(content="tool result", parent_tool_use_id="toolu_task"),
        _assistant(sdk, "child-2", "b3", chain="toolu_task"),
        _result(sdk),
    ]
    _run_query(sdk)
    calls = [e for e in queue.events if e["event_type"] == "post_call"]
    assert [c["content"]["response"]["id"] for c in calls] == ["child", "child-2", "parent"], (
        "a chain's message is reported when the chain moves to another id, the main "
        "loop's last one after the sub-agents'"
    )
    texts = {
        c["content"]["response"]["id"]: [b["text"] for b in c["content"]["response"]["content"]]
        for c in calls
    }
    assert texts == {"parent": ["a1", "a2"], "child": ["b1", "b2"], "child-2": ["b3"]}
    assert calls[-1]["tokens_used_session"] == 45, "three messages of 15 tokens, none twice"


def test_a_synthetic_assistant_message_is_not_a_model_call(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = [
        _messages(sdk)[0],
        _assistant(sdk, "real", "hello"),
        _assistant(sdk, "synthetic", "API Error: overloaded", model="<synthetic>"),
        _result(sdk),
    ]
    _run_query(sdk)
    calls = [e for e in queue.events if e["event_type"] == "post_call"]
    assert [c["model"] for c in calls] == ["claude-opus-5-5"]


@pytest.mark.parametrize(
    ("env", "source", "mode", "platform"),
    [
        ({}, "none", "subscription", "anthropic"),
        ({}, "user", "metered", "anthropic"),
        ({}, "ANTHROPIC_API_KEY", "metered", "anthropic"),
        ({"CLAUDE_CODE_USE_BEDROCK": "1"}, "none", "metered", "bedrock"),
        ({"CLAUDE_CODE_USE_VERTEX": "true"}, "none", "metered", "vertex"),
        ({"CLAUDE_CODE_USE_FOUNDRY": "1"}, "none", "metered", "foundry"),
        ({"ANTHROPIC_AUTH_TOKEN": "gw"}, "none", "metered", "anthropic"),
        ({"ANTHROPIC_BASE_URL": "http://127.0.0.1:8080"}, "none", "subscription", "localhost"),
        ({"ANTHROPIC_BASE_URL": "https://gw.example.com/v1"}, "user", "metered", "gw.example.com"),
        (
            {"FLIGHTDECK_BILLING_MODE": "local", "CLAUDE_CODE_USE_BEDROCK": "1"},
            "none",
            "local",
            "bedrock",
        ),
        ({"FLIGHTDECK_BILLING_MODE": "bogus"}, "none", "subscription", "anthropic"),
    ],
)
def test_billing_mode_and_platform_follow_the_plugin(
    env: dict[str, str], source: str, mode: str, platform: str
) -> None:
    assert sdk_mod.billing_mode(env, source) == mode
    assert sdk_mod._platform(env)[0] == platform


def test_the_options_env_decides_billing_and_platform(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    for name in (
        "CLAUDE_CODE_USE_BEDROCK",
        "ANTHROPIC_AUTH_TOKEN",
        "FLIGHTDECK_BILLING_MODE",
        "ANTHROPIC_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk, api_key_source="none")
    _run_query(sdk, options=sdk.ClaudeAgentOptions(env={"CLAUDE_CODE_USE_BEDROCK": "1"}))
    call = queue.events[1]
    assert call["billing_mode"] == "metered"
    assert call["provider_metadata"]["platform"] == "bedrock"


def test_a_connect_prompt_is_captured(patched: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    sdk, _ = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    turn = _messages(sdk)

    async def fake_connect(self: Any, prompt: Any = None) -> None:
        return None

    async def fake_receive(self: Any) -> Any:
        for message in turn:
            yield message

    async def fake_disconnect(self: Any) -> None:
        return None

    sdk_mod.unpatch_claude_agent_sdk()
    monkeypatch.setattr(sdk.ClaudeSDKClient, "connect", fake_connect)
    monkeypatch.setattr(sdk.ClaudeSDKClient, "receive_messages", fake_receive)
    monkeypatch.setattr(sdk.ClaudeSDKClient, "disconnect", fake_disconnect)
    sdk_mod.patch_claude_agent_sdk(quiet=True)

    async def go() -> None:
        client = sdk.ClaudeSDKClient()
        await client.connect("opening prompt")
        _ = [m async for m in client.receive_messages()]
        await client.disconnect()

    asyncio.run(go())
    first_call = next(e for e in queue.events if e["event_type"] == "post_call")
    assert first_call["content"]["messages"] == [{"role": "user", "content": "opening prompt"}]


def test_a_custom_transport_is_reported_with_a_warning(
    patched: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)

    async def go() -> None:
        _ = [m async for m in sdk.query(prompt="hi", transport=object())]

    with caplog.at_level("WARNING", logger="flightdeck_sensor.interceptor.claude_agent_sdk"):
        asyncio.run(go())
    assert "custom transport" in caplog.text
    assert queue.events[0]["event_type"] == "session_start"


def test_options_the_interceptor_cannot_copy_run_unobserved(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)

    class NotADataclass:
        env: dict[str, str] = {}

    options = NotADataclass()

    async def go() -> int:
        internal = sdk_mod._internal_client()
        return len([m async for m in internal.process_query("hi", options)])

    assert asyncio.run(go()) == 6
    assert seen["options"] is options
    assert queue.events == []


@pytest.mark.parametrize("entry", ["query", "client"])
def test_a_run_that_cannot_be_set_up_runs_and_says_that_it_goes_unreported(
    patched: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, entry: str
) -> None:
    sdk, seen = patched
    session, queue = _session()
    secret = "SECRET-CONTENT-8d2e"
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(secret)

    monkeypatch.setattr(sdk_mod, "run_env", broken)
    options = sdk.ClaudeAgentOptions(env={"KEEP": secret})
    if entry == "query":
        seen["messages"] = _messages(sdk)
        assert len(_run_query(sdk, options=options)) == 6
        assert seen["options"] is options
    else:

        async def fake_connect(self: Any, prompt: Any = None) -> None:
            seen["options"] = self.options

        sdk_mod.unpatch_claude_agent_sdk()
        monkeypatch.setattr(sdk.ClaudeSDKClient, "connect", fake_connect)
        sdk_mod.patch_claude_agent_sdk(quiet=True)
        asyncio.run(sdk.ClaudeSDKClient(options=options).connect())
        assert seen["options"] is options
    assert queue.events == []
    (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert without_place(warning) == (
        "Failed to observe a Claude Agent SDK run; the whole run goes unreported (RuntimeError)"
    )
    assert secret not in caplog.text


def test_a_tool_result_mid_message_does_not_cut_the_message(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI runs a tool while the message that asked for it is still
    streaming, so a tool result can arrive between two of its blocks."""
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)

    def tool_block(tool_id: str, output_tokens: int) -> Any:
        return sdk.AssistantMessage(
            content=[sdk.ToolUseBlock(id=tool_id, name="Read", input={"file_path": tool_id})],
            model="claude-opus-5-5",
            message_id="msg_parallel",
            usage={"input_tokens": 10, "output_tokens": output_tokens},
        )

    def tool_result(tool_id: str) -> Any:
        return sdk.UserMessage(content=[sdk.ToolResultBlock(tool_use_id=tool_id, content="ok")])

    seen["messages"] = [
        _messages(sdk)[0],
        tool_block("t1", 20),
        tool_result("t1"),
        tool_block("t2", 45),
        tool_result("t2"),
        _result(sdk),
    ]
    _run_query(sdk)
    kinds = [e["event_type"] for e in queue.events]
    assert [k for k in kinds if k != "session_signal"] == [
        "session_start",
        "post_call",
        "tool_call",
        "tool_call",
        "session_end",
    ]
    call = queue.events[1]
    assert call["tokens_output"] == 45, "the message's final usage"
    assert [b["id"] for b in call["content"]["response"]["content"]] == ["t1", "t2"]


# -- control ---------------------------------------------------------------


def _hook(options: Any, event: str) -> Any:
    """The interceptor's callback for ``event``: the last matcher's."""
    return options.hooks[event][-1].hooks[0]


def _directive(action: str, reason: str = "manual", **payload: Any) -> Any:
    from flightdeck_sensor.core.types import Directive, DirectiveAction

    return Directive(
        action=DirectiveAction(action), reason=reason, grace_period_ms=0, payload=payload
    )


def _bash() -> dict[str, Any]:
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}


def test_the_callbacks_follow_the_callers_hooks_and_leave_them_unchanged(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, _ = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)

    async def callers_hook(input_data: Any, tool_use_id: Any, context: Any) -> dict[str, Any]:
        return {}

    caller_matcher = sdk.HookMatcher(matcher="Bash", hooks=[callers_hook])
    caller_hooks = {"PreToolUse": [caller_matcher]}
    _run_query(sdk, options=sdk.ClaudeAgentOptions(hooks=caller_hooks))
    hooks = seen["options"].hooks
    assert hooks["PreToolUse"][0] is caller_matcher
    assert len(hooks["PreToolUse"]) == 2
    assert len(hooks["UserPromptSubmit"]) == 1
    assert caller_hooks == {"PreToolUse": [caller_matcher]}, "the caller's dict is not changed"


def test_a_stop_denies_tools_blocks_prompts_and_ends_the_session_as_a_shutdown(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    outputs: dict[str, Any] = {}

    async def step(options: Any) -> None:
        outputs["before"] = await _hook(options, "PreToolUse")(_bash(), "toolu_x", None)
        assert sdk_mod.route_directive(SDK_SESSION, _directive("shutdown", "token_budget_exceeded"))
        # A second stop is not applied twice.
        assert sdk_mod.route_directive(SDK_SESSION, _directive("shutdown"))
        outputs["tool"] = await _hook(options, "PreToolUse")(_bash(), "toolu_y", None)
        outputs["prompt"] = await _hook(options, "UserPromptSubmit")(
            {"prompt": "go on"}, None, None
        )

    seen["messages"] = [*_messages(sdk)[:2], step, *_messages(sdk)[2:]]
    _run_query(sdk)
    assert outputs["before"] == {}
    tool = outputs["tool"]
    assert tool["continue_"] is False
    assert tool["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "token budget" in tool["stopReason"]
    assert outputs["prompt"]["decision"] == "block"
    kinds = [e["event_type"] for e in queue.events]
    assert kinds.count("directive_result") == 1
    assert kinds.count("policy_block") == 1
    result = next(e for e in queue.events if e["event_type"] == "directive_result")
    assert result["session_id"] == SDK_SESSION
    assert result["directive_status"] == "acknowledged"
    end = queue.events[-1]
    assert end["event_type"] == "session_end"
    assert end["close_reason"] == "directive_shutdown"
    assert sdk_mod.route_directive(SDK_SESSION, _directive("shutdown")) is False, (
        "an ended run takes no directive"
    )


def test_warn_and_degrade_tell_the_run_once_and_send_their_events(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    outputs: list[Any] = []

    async def step(options: Any) -> None:
        sdk_mod.route_directive(SDK_SESSION, _directive("warn", "token_budget_warning"))
        sdk_mod.route_directive(
            SDK_SESSION,
            _directive("degrade", "token_budget_degrade", degrade_to="claude-haiku-4-5"),
        )
        outputs.append(await _hook(options, "PreToolUse")(_bash(), "t1", None))
        outputs.append(await _hook(options, "UserPromptSubmit")({"prompt": "hi"}, None, None))

    seen["messages"] = [*_messages(sdk)[:5], step, *_messages(sdk)[5:]]
    _run_query(sdk)
    message = outputs[0]["systemMessage"]
    assert outputs[0]["hookSpecificOutput"]["additionalContext"] == message, "the model sees it too"
    assert "warning threshold" in message
    assert "claude-haiku-4-5" in message
    assert "permissionDecision" not in str(outputs[0])
    assert outputs[1] == {}, "a notice is shown once"
    by_type = {e["event_type"]: e for e in queue.events}
    assert by_type["policy_warn"]["policy_decision"]["decision"] == "warn"
    degrade = by_type["policy_degrade"]
    assert degrade["to_model"] == "claude-haiku-4-5"
    assert degrade["from_model"] == "claude-opus-5-5"
    assert by_type["directive_result"]["result"]["advisory"] is True
    assert queue.events[-1]["close_reason"] == "normal_exit"


def test_an_unsupported_directive_is_answered_with_an_error(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)

    async def step(options: Any) -> None:
        sdk_mod.route_directive(SDK_SESSION, _directive("custom"))

    seen["messages"] = [_messages(sdk)[0], step, *_messages(sdk)[1:]]
    _run_query(sdk)
    result = next(e for e in queue.events if e["event_type"] == "directive_result")
    assert result["directive_status"] == "error"
    assert queue.events[-1]["close_reason"] == "normal_exit"


def test_an_idle_run_polls_for_a_directive_before_a_tool_runs(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, _ = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    session.client.post_heartbeat.return_value = _directive("shutdown")  # type: ignore[attr-defined]
    outputs: list[Any] = []

    async def busy(options: Any) -> None:
        outputs.append(await _hook(options, "PreToolUse")(_bash(), "t1", None))

    async def idle(options: Any) -> None:
        monkeypatch.setattr(sdk_mod, "_POLL_IDLE_SECS", 0.0)
        outputs.append(await _hook(options, "PreToolUse")(_bash(), "t2", None))

    seen["messages"] = [_messages(sdk)[0], busy, idle, *_messages(sdk)[1:]]
    _run_query(sdk)
    assert outputs[0] == {}, "a run that just sent an event does not poll"
    assert outputs[1]["continue_"] is False
    session.client.post_heartbeat.assert_called_once_with(SDK_SESSION)  # type: ignore[attr-defined]


def _decision(decision: str) -> Any:
    from flightdeck_sensor.core.mcp_policy import MCPPolicyDecision

    return MCPPolicyDecision(
        decision=decision,  # type: ignore[arg-type]
        decision_path="flavor_entry",
        policy_id="pol-1",
        scope="flavor:playground-sdk",
        fingerprint="abcd1234abcd1234",
    )


@pytest.mark.parametrize(
    ("decision", "denied", "event"),
    [
        ("block", True, "policy_mcp_block"),
        ("warn", False, "policy_mcp_warn"),
        ("allow", False, None),
    ],
)
def test_an_mcp_call_is_held_to_the_mcp_policy(
    patched: Any,
    monkeypatch: pytest.MonkeyPatch,
    isolated_home: Any,
    decision: str,
    denied: bool,
    event: str | None,
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    asked: list[tuple[str, str]] = []

    def evaluate(server_url: str, server_name: str, **_reading: Any) -> Any:
        asked.append((_as_text(server_url), server_name))
        return _decision(decision)

    monkeypatch.setattr(session.mcp_policy, "evaluate", evaluate)
    outputs: list[Any] = []

    async def step(options: Any) -> None:
        call = {
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__git-hub__create_issue",
            "tool_input": {},
        }
        outputs.append(await _hook(options, "PreToolUse")(call, "t1", None))

    servers = {"git-hub": {"type": "stdio", "command": "npx", "args": ["-y", "server-github"]}}
    seen["messages"] = [_messages(sdk)[0], step, *_messages(sdk)[1:]]
    _run_query(sdk, options=sdk.ClaudeAgentOptions(mcp_servers=servers))
    assert asked == [("npx -y server-github", "git-hub")]
    specific = outputs[0].get("hookSpecificOutput", {})
    assert (specific.get("permissionDecision") == "deny") is denied
    events = [e for e in queue.events if e["event_type"].startswith("policy_mcp")]
    if event is None:
        assert events == []
    else:
        assert [e["event_type"] for e in events] == [event]
        assert events[0]["session_id"] == SDK_SESSION
        assert events[0]["server_url"] == "stdio://npx -y server-github"
        assert events[0]["tool_name"] == "create_issue"
        assert events[0]["policy_decision"]["decision"] == decision


def _as_text(address: str | tuple[str, ...]) -> str:
    return address if isinstance(address, str) else " ".join(address)


def _recording_policy(
    session: Any, monkeypatch: pytest.MonkeyPatch, decision: str = "allow"
) -> list[tuple[str, str]]:
    asked: list[tuple[str, str]] = []

    def evaluate(server_url: str, server_name: str, **_reading: Any) -> Any:
        asked.append((_as_text(server_url), server_name))
        return _decision(decision)

    monkeypatch.setattr(session.mcp_policy, "evaluate", evaluate)
    return asked


def _gate_tools(
    sdk: Any, seen: dict[str, Any], calls: list[dict[str, Any]], outputs: list[Any] | None = None
) -> None:
    async def step(options: Any) -> None:
        for call in calls:
            out = await _hook(options, "PreToolUse")(
                {"hook_event_name": "PreToolUse", "tool_input": {}, **call}, "t", None
            )
            if outputs is not None:
                outputs.append(out)

    seen["messages"] = [_messages(sdk)[0], step, *_messages(sdk)[1:]]


@pytest.fixture()
def isolated_home(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A home and working directory with no Claude Code config of the
    test machine's own."""
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work" / "repo"
    work.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home, work


def test_an_in_process_server_and_an_unknown_one_are_not_gated(
    patched: Any, monkeypatch: pytest.MonkeyPatch, isolated_home: Any
) -> None:
    sdk, seen = patched
    _, work = isolated_home
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    asked = _recording_policy(session, monkeypatch, "block")
    outputs: list[Any] = []
    _gate_tools(
        sdk,
        seen,
        [
            {"tool_name": "mcp__tools__add", "cwd": str(work)},
            {"tool_name": "mcp__elsewhere__fetch", "cwd": str(work)},
        ],
        outputs,
    )
    servers = {"tools": {"type": "sdk", "name": "tools", "instance": object()}}
    _run_query(sdk, options=sdk.ClaudeAgentOptions(mcp_servers=servers))
    assert asked == [], "neither server is evaluated"
    assert outputs == [{}, {}]
    assert not [e for e in queue.events if e["event_type"].startswith("policy_mcp")], (
        "no MCP policy event without a server URL (ingestion rejects one)"
    )


def test_servers_from_claude_codes_config_files_are_gated(
    patched: Any, monkeypatch: pytest.MonkeyPatch, isolated_home: Any
) -> None:
    sdk, seen = patched
    home, work = isolated_home
    (work.parent / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"project-db": {"command": "uvx", "args": ["db-mcp"]}}})
    )
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {"web": {"type": "http", "url": "https://mcp.example.com/mcp"}},
                "projects": {
                    str(work): {"mcpServers": {"local-fs": {"command": "npx", "args": ["fs"]}}}
                },
            }
        )
    )
    session, _ = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    asked = _recording_policy(session, monkeypatch)
    _gate_tools(
        sdk,
        seen,
        [
            {"tool_name": "mcp__project-db__query", "cwd": str(work)},
            {"tool_name": "mcp__web__search", "cwd": str(work)},
            {"tool_name": "mcp__local-fs__read", "cwd": str(work)},
        ],
    )
    _run_query(sdk)
    assert asked == [
        ("uvx db-mcp", "project-db"),
        ("https://mcp.example.com/mcp", "web"),
        ("npx fs", "local-fs"),
    ]


def test_server_names_resolve_as_the_plugin_resolves_them(
    patched: Any, monkeypatch: pytest.MonkeyPatch, isolated_home: Any
) -> None:
    """The hook input's mcp_server name wins; otherwise the longest
    known name whose tool-name form prefixes the call, which handles a
    name containing "__" or characters Claude Code flattens."""
    sdk, seen = patched
    _, work = isolated_home
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    asked = _recording_policy(session, monkeypatch, "warn")
    servers = {
        "a": {"command": "a-server"},
        "a__b": {"command": "ab-server"},
        "git.hub": {"command": "gh-server"},
    }
    _gate_tools(
        sdk,
        seen,
        [
            {"tool_name": "mcp__a__b__run", "cwd": str(work)},
            {"tool_name": "mcp__git_hub__issue", "cwd": str(work)},
            {
                "tool_name": "mcp__a__b__run",
                "cwd": str(work),
                "mcp_server": {"name": "a", "source": "user"},
            },
        ],
    )
    _run_query(sdk, options=sdk.ClaudeAgentOptions(mcp_servers=servers))
    assert asked == [("ab-server", "a__b"), ("gh-server", "git.hub"), ("a-server", "a")]
    tools = [e["tool_name"] for e in queue.events if e["event_type"] == "policy_mcp_warn"]
    assert tools == ["run", "issue", "b__run"]


def _load_policy(session: Any, mode: str, *entries: tuple[str, str]) -> None:
    """The policy cache as a fetch fills it, with ``(kind, server_url)``
    entries."""
    doc = {
        "id": "pol-1",
        "scope": "global",
        "mode": mode,
        "entries": [
            {"id": f"e{n}", "fingerprint": f"f{n}", "server_url": url, "entry_kind": kind}
            for n, (kind, url) in enumerate(entries)
        ],
    }
    cache = session.mcp_policy
    cache._global, cache._global_entries = cache._parse_policy(doc, "global")
    cache._populated = True


@pytest.mark.parametrize(
    ("spec", "shown"),
    [
        (
            {"command": "npx", "args": ["srv", "--key", "${API_KEY}", "$API_KEY"]},
            "stdio://npx srv --key ${API_KEY} $API_KEY",
        ),
        (
            {"command": "npx", "args": ["srv", "--header", "Key: planted x", "--key", "$API_KEY"]},
            "stdio://npx srv --header Key: <redacted> --key <redacted>",
        ),
        (
            {
                "type": "http",
                "url": "https://u:${API_PASS}@Mcp.example/${API_KEY}/mcp?k=${API_KEY}",
            },
            "https://mcp.example/${API_KEY}/mcp",
        ),
        ({"type": "http", "url": "${API_URL:-https://x.example}/mcp"}, "${API_URL}/mcp"),
        # The value makes the URL unreadable; the text without it is shown.
        ({"type": "http", "url": "https://${API_KEY}/mcp"}, "https://${API_KEY}/mcp"),
        # The value holds a slash, so the CLI connects to evil.example, and
        # the text without it would name allowed.example.
        (
            {"type": "http", "url": "https://evil.example/${API_KEY}@allowed.example/mcp"},
            "https://evil.example/${API_KEY}@allowed.example/mcp",
        ),
        (
            {"type": "http", "url": "https://evil.example${API_PATH}@allowed.example/mcp"},
            "named://unreadable/srv",
        ),
        # Also when what is left refers to a variable, which says nothing of
        # the host.
        (
            {"type": "http", "url": "https://evil.example${API_PATH}@allowed.example/mcp${NOPE:-}"},
            "named://unreadable/srv",
        ),
    ],
    ids=[
        *("command", "credentials in a command", "url", "whole url", "host", "path"),
        *("another host", "and a reference"),
    ],
)
@pytest.mark.parametrize("capture_prompts", [True, False])
def test_no_value_of_a_definitions_reference_leaves_the_process(
    patched: Any,
    monkeypatch: pytest.MonkeyPatch,
    isolated_home: Any,
    caplog: pytest.LogCaptureFixture,
    spec: dict[str, Any],
    shown: str,
    capture_prompts: bool,
) -> None:
    sdk, seen = patched
    session, queue = _session(capture_prompts=capture_prompts)
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    caplog.set_level("DEBUG")
    _load_policy(session, "allowlist")
    outputs: list[Any] = []
    _gate_tools(sdk, seen, [{"tool_name": "mcp__srv__run"}], outputs)
    # Set for the CLI alone, as a caller may; the CLI is what expands it.
    secret = "planted SECRET/4c1f"
    env = {
        "API_KEY": secret,
        "API_URL": "https://api.example/planted SECRET/4c1f",
        "API_PATH": "/planted SECRET/4c1f",
        # A password a client can open the URL with has no slash.
        "API_PASS": "planted SECRET",
    }
    _run_query(sdk, options=sdk.ClaudeAgentOptions(mcp_servers={"srv": spec}, env=env))
    (block,) = [e for e in queue.events if e["event_type"] == "policy_mcp_block"]
    assert block["server_url"] == shown
    assert outputs[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
    said = json.dumps([queue.events, outputs], default=str) + caplog.text
    assert "planted" not in said


@pytest.mark.parametrize(
    ("spec", "entry", "denied"),
    [
        # The entry and the definition have one reference, or the entry the value.
        ({"command": "npx", "args": ["${TOKEN}"]}, "npx ${TOKEN}", True),
        ({"command": "npx", "args": ["${TOKEN}"]}, "npx t0", True),
        # An entry for a credential as it was typed, or for any of one word in its place.
        ({"command": "npx", "args": ["--key", "a b"]}, "stdio://npx --key a b", True),
        ({"command": "npx", "args": ["--key", "a b"]}, "stdio://npx --key a c", False),
        ({"command": "npx", "args": ["--key", "a b"]}, "stdio://npx --key <redacted>", False),
        ({"command": "npx", "args": ["--key", "ab"]}, "stdio://npx --key <redacted>", True),
        ({"command": "npx", "args": ["--key", "${TOKEN}"]}, "stdio://npx --key <redacted>", True),
        ({"url": "https://${HOST}/mcp"}, "https://mcp.example/mcp", True),
        # Claude Code reads a credential in a URL as empty, default and all,
        # and connects to evil.example.
        (
            {"url": "https://evil.example${NPM_TOKEN:-.ok.example}/mcp"},
            "https://evil.example/mcp",
            True,
        ),
        ({"url": "https://mcp.example/${ANTHROPIC_API_KEY}/x"}, "https://mcp.example/k0/x", False),
        # In a command it does expand one.
        ({"command": "npx", "args": ["${NPM_TOKEN}"]}, "npx n0", True),
        # It does not see the project directory it sets for a hook.
        ({"command": "node", "args": ["${CLAUDE_PROJECT_DIR:-.}/s.js"]}, "node ./s.js", True),
        ({"command": "node", "args": ["${CLAUDE_PROJECT_DIR}/s.js"]}, "node /work/s.js", False),
        # A program whose name reads like a URL is not that server.
        ({"command": "https://mcp.example/mcp"}, "https://mcp.example/mcp", False),
    ],
)
def test_a_definition_is_read_as_claude_code_expands_it(
    patched: Any,
    monkeypatch: pytest.MonkeyPatch,
    isolated_home: Any,
    spec: dict[str, Any],
    entry: str,
    denied: bool,
) -> None:
    sdk, seen = patched
    session, _ = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    monkeypatch.setenv("HOST", "mcp.example")
    monkeypatch.setenv("NPM_TOKEN", "n0")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/work")
    _load_policy(session, "blocklist", ("deny", entry))
    outputs: list[Any] = []
    _gate_tools(sdk, seen, [{"tool_name": "mcp__srv__run"}], outputs)
    # The CLI's own variables win over the process's.
    monkeypatch.setenv("TOKEN", "of the process")
    env = {"TOKEN": "t0", "ANTHROPIC_API_KEY": "k0"}
    _run_query(sdk, options=sdk.ClaudeAgentOptions(mcp_servers={"srv": spec}, env=env))
    assert (outputs[0].get("hookSpecificOutput") is not None) is denied


def test_a_failed_poll_still_runs_the_gates(patched: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    sdk, seen = patched
    session, _ = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    session.client.post_heartbeat.side_effect = RuntimeError("no worker thread")  # type: ignore[attr-defined]
    outputs: list[Any] = []

    async def step(options: Any) -> None:
        assert sdk_mod.route_directive(SDK_SESSION, _directive("shutdown"))
        monkeypatch.setattr(sdk_mod, "_POLL_IDLE_SECS", 0.0)
        outputs.append(await _hook(options, "PreToolUse")(_bash(), "t", None))

    seen["messages"] = [_messages(sdk)[0], step, *_messages(sdk)[1:]]
    _run_query(sdk)
    assert outputs[0]["continue_"] is False


def test_a_callback_that_fails_allows_the_call_and_keeps_its_notices(
    patched: Any, monkeypatch: pytest.MonkeyPatch, isolated_home: Any
) -> None:
    sdk, seen = patched
    session, _ = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    evaluated: list[str] = []

    def evaluate(server_url: str, server_name: str, **_reading: Any) -> Any:
        evaluated.append(server_name)
        raise RuntimeError("policy cache broke")

    monkeypatch.setattr(session.mcp_policy, "evaluate", evaluate)
    outputs: list[Any] = []

    async def step(options: Any) -> None:
        sdk_mod.route_directive(SDK_SESSION, _directive("warn", "token_budget_warning"))
        outputs.append(await _hook(options, "PreToolUse")({"tool_name": "mcp__x__y"}, "t", None))
        outputs.append(await _hook(options, "PreToolUse")(_bash(), "t", None))

    seen["messages"] = [_messages(sdk)[0], step, *_messages(sdk)[1:]]
    _run_query(sdk, options=sdk.ClaudeAgentOptions(mcp_servers={"x": {"command": "srv"}}))
    assert evaluated == ["x"], "the failing path is the one exercised"
    assert outputs[0] == {}, "the call is allowed"
    assert "warning threshold" in outputs[1]["systemMessage"], (
        "the notice waits for the next callback"
    )


def test_claude_codes_config_is_read_once_per_working_directory(
    patched: Any, monkeypatch: pytest.MonkeyPatch, isolated_home: Any
) -> None:
    sdk, seen = patched
    _, work = isolated_home
    session, _ = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    _recording_policy(session, monkeypatch)
    reads: list[str] = []
    real = sdk_mod._configured_mcp_servers

    def counting(cwd: str) -> dict[str, Any]:
        reads.append(cwd)
        return real(cwd)

    monkeypatch.setattr(sdk_mod, "_configured_mcp_servers", counting)
    _gate_tools(sdk, seen, [{"tool_name": "mcp__a__t", "cwd": str(work)}] * 3)
    _run_query(sdk)
    assert reads == [str(work)]


# -- tool outcomes ---------------------------------------------------------


def _ask(
    sdk: Any,
    tool_id: str,
    name: str = "Bash",
    *,
    message_id: str | None = None,
    chain: str | None = None,
    **tool_input: Any,
) -> Any:
    """An assistant message that asks for one tool."""
    return sdk.AssistantMessage(
        content=[sdk.ToolUseBlock(id=tool_id, name=name, input=tool_input)],
        model="claude-opus-5-5",
        message_id=message_id or f"msg_{tool_id}",
        usage={"input_tokens": 10, "output_tokens": 5},
        parent_tool_use_id=chain,
    )


def _answer(sdk: Any, tool_id: str, content: Any = "ok", *, is_error: bool | None = None) -> Any:
    return sdk.UserMessage(
        content=[sdk.ToolResultBlock(tool_use_id=tool_id, content=content, is_error=is_error)]
    )


def _turn_result(sdk: Any, *, denials: list[Any] | None = None, **fields: Any) -> Any:
    return sdk.ResultMessage(
        **{
            "subtype": "success",
            "duration_ms": 1,
            "duration_api_ms": 1,
            "is_error": False,
            "num_turns": 1,
            "session_id": SDK_SESSION,
            "permission_denials": denials,
            **fields,
        }
    )


def _denied_message(sdk: Any, tool_id: str, name: str = "Bash", reason: str = "rule") -> Any:
    return sdk.SystemMessage(
        subtype="permission_denied",
        data={
            "tool_name": name,
            "tool_use_id": tool_id,
            "decision_reason_type": reason,
            "message": "SECRET denial text",
        },
    )


def _calls_hook(event: str, tool_id: str, name: str = "Bash", **data: Any) -> Any:
    """A step of the run: the CLI calling the interceptor's callback."""

    async def step(options: Any) -> None:
        payload = {"hook_event_name": event, "tool_name": name, "tool_use_id": tool_id, **data}
        out = await _hook(options, event)(payload, tool_id, None)
        if event != "PreToolUse":
            assert out == {}

    return step


def _tools(queue: _Queue) -> list[dict[str, Any]]:
    return [e for e in queue.events if e["event_type"] in ("tool_call", "mcp_tool_call")]


def _signals(queue: _Queue) -> list[dict[str, Any]]:
    """The signals sent within turns."""
    return [
        e
        for e in queue.events
        if e["event_type"] == "session_signal" and e["signal"] != "turn_ended"
    ]


def _turns(queue: _Queue) -> list[dict[str, Any]]:
    return [e for e in queue.events if e.get("signal") == "turn_ended"]


@pytest.fixture()
def play(patched: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Run the given messages and steps after an init message; the queue
    of what was reported, which a step can read as ``run.queue``."""
    sdk, seen = patched

    def run(*steps: Any, options: Any = None, capture_prompts: bool = True) -> _Queue:
        session, queue = _session(capture_prompts=capture_prompts)
        run.queue = queue  # type: ignore[attr-defined]
        monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
        seen["messages"] = [_messages(sdk)[0], *steps]
        _run_query(sdk, options=options)
        return queue

    return sdk, run


def test_a_tool_that_worked_has_its_output_id_and_time(play: Any) -> None:
    sdk, run = play
    blocks = [{"type": "text", "text": "alpha.txt"}]
    queue = run(
        _ask(sdk, "t1", command="ls"),
        _calls_hook("PreToolUse", "t1"),
        _calls_hook("PostToolUse", "t1", duration_ms=42, tool_response={"stdout": "x"}),
        _answer(sdk, "t1", blocks),
        _assistant(sdk, "m2", "done"),
        _turn_result(sdk),
    )
    assert [e["event_type"] for e in queue.events] == [
        "session_start",
        "post_call",
        "tool_call",
        "post_call",
        "session_signal",
        "session_end",
    ]
    (tool,) = _tools(queue)
    assert tool["tool_use_id"] == "t1"
    assert (tool["duration_ms"], tool["latency_ms"]) == (42, 42)
    assert tool["content"]["tool_output"] == blocks, "as the model received it"
    assert "error" not in tool


@pytest.mark.parametrize("late", [False, True])
def test_a_failed_tool_carries_the_callbacks_error(play: Any, late: bool) -> None:
    sdk, run = play
    failure = _calls_hook(
        "PostToolUseFailure", "t1", error="No such file", is_interrupt=False, duration_ms=7
    )
    answer = _answer(sdk, "t1", "Exit code 1", is_error=True)
    sent: list[int] = []

    async def count(options: Any) -> None:
        sent.append(len(_tools(run.queue)))

    after = [_assistant(sdk, "m2", "hm"), count]
    steps = [answer, *after, failure, count] if late else [failure, answer, *after]
    queue = run(_ask(sdk, "t1"), _calls_hook("PreToolUse", "t1"), *steps, _turn_result(sdk))
    assert sent == ([0, 1] if late else [1]), "sent once the failure is known, before the result"
    (tool,) = _tools(queue)
    assert tool["error"] == {
        "error_type": "other",
        "error_class": "AgentSdkToolError",
        "message": "No such file",
        "interrupted": False,
    }
    assert tool["duration_ms"] == 7
    assert _signals(queue) == []


@pytest.mark.parametrize("sign", ["message", "result list", "both"])
def test_a_refused_call_is_a_signal_and_not_an_error(play: Any, sign: str) -> None:
    sdk, run = play
    denials = [{"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "SECRET"}}]
    queue = run(
        _ask(sdk, "t1"),
        _calls_hook("PreToolUse", "t1"),
        *([] if sign == "result list" else [_denied_message(sdk, "t1")]),
        _answer(sdk, "t1", "Permission denied", is_error=True),
        _assistant(sdk, "m2", "refused"),
        _turn_result(sdk, denials=None if sign == "message" else denials),
        # A later result that repeats the list adds nothing.
        _turn_result(sdk, denials=denials),
    )
    (tool,) = _tools(queue)
    assert "error" not in tool
    (signal,) = _signals(queue)
    assert signal["signal"] == "permission_denied"
    reason = {} if sign == "result list" else {"reason": "rule"}
    assert signal["signal_data"] == {"tool_name": "Bash", "tool_use_id": "t1", **reason}
    assert "SECRET" not in repr(queue.events)


def test_a_call_flightdeck_denied_is_neither_an_error_nor_a_signal(
    play: Any, monkeypatch: pytest.MonkeyPatch, isolated_home: Any
) -> None:
    from flightdeck_sensor.core.mcp_policy import MCPPolicyCache

    monkeypatch.setattr(MCPPolicyCache, "evaluate", lambda self, **kwargs: _decision("block"))
    sdk, run = play

    async def stop(options: Any) -> None:
        assert sdk_mod.route_directive(SDK_SESSION, _directive("shutdown"))

    denials = [
        {"tool_name": "mcp__x__y", "tool_use_id": "t1"},
        {"tool_name": "Bash", "tool_use_id": "t2"},
    ]
    queue = run(
        _ask(sdk, "t1", "mcp__x__y"),
        _calls_hook("PreToolUse", "t1", "mcp__x__y"),
        _answer(sdk, "t1", "blocked by policy", is_error=True),
        _ask(sdk, "t2"),
        stop,
        _calls_hook("PreToolUse", "t2"),
        _answer(sdk, "t2", "stopped", is_error=True),
        _turn_result(sdk, denials=denials),
        options=sdk.ClaudeAgentOptions(mcp_servers={"x": {"command": "srv"}}),
    )
    assert [(t["event_type"], "error" in t) for t in _tools(queue)] == [
        ("mcp_tool_call", False),
        ("tool_call", False),
    ]
    assert _signals(queue) == []
    kinds = [e["event_type"] for e in queue.events]
    assert kinds.count("policy_mcp_block") == 1
    assert kinds.count("directive_result") == 1


@pytest.mark.parametrize(
    ("ran", "reason", "error_class", "interrupted"),
    [
        (True, None, "AgentSdkToolError", None),
        (False, None, "AgentSdkToolRejected", None),
        (True, "aborted_tools", "AgentSdkToolError", True),
        (True, "aborted_streaming", "AgentSdkToolError", True),
        (True, "completed", "AgentSdkToolError", None),
    ],
)
def test_an_error_nothing_explains_waits_for_the_result_and_is_a_failure(
    play: Any, ran: bool, reason: str | None, error_class: str, interrupted: bool | None
) -> None:
    sdk, run = play
    queue = run(
        _ask(sdk, "t1"),
        *([_calls_hook("PreToolUse", "t1")] if ran else []),
        _answer(sdk, "t1", [{"type": "text", "text": "bad"}, {"type": "image"}], is_error=True),
        # The model writes on after the result, unless it was cut off there.
        *([] if interrupted else [_assistant(sdk, "m2", "hm")]),
        _turn_result(sdk, terminal_reason=reason),
    )
    kinds = [e["event_type"] for e in queue.events]
    calls = ["post_call"] * (1 if interrupted else 2)
    assert kinds == ["session_start", *calls, "tool_call", "session_signal", "session_end"], (
        "held until the result"
    )
    (tool,) = _tools(queue)
    assert tool["error"]["error_class"] == error_class
    assert tool["error"]["message"] == "bad"
    assert tool["error"].get("interrupted") is interrupted


def test_an_error_is_searched_for_the_credentials_of_earlier_calls_before_it_is_cut(
    play: Any,
) -> None:
    """The application gave the token to a tool its provider runs, in a call
    before this one. The cut would leave the token's beginning."""
    token = "TOKEN-2b6f73-of-a-hosted-tool"
    credentials_given({"tools": [{"type": "mcp", "authorization": token}]})
    said = "x" * (sdk_mod._MAX_ERROR_CHARS - 9) + f" {token}"
    sdk, run = play
    queue = run(
        _ask(sdk, "t1"),
        _calls_hook("PreToolUse", "t1"),
        _answer(sdk, "t1", said, is_error=True),
        _turn_result(sdk, subtype="error_during_execution", is_error=True, errors=[said]),
    )
    (tool,) = _tools(queue)
    (end,) = [e for e in queue.events if e["event_type"] == "session_end"]
    for error in (tool["error"], end["error"]):
        assert " <redact" in error["message"]
        assert "TOKEN" not in error["message"]


# What the options give a server Claude Code connects to; the reference is
# expanded by the CLI, from the environment the options start it with.
SERVER_SECRETS = {
    "user": "PASSWORD-7f3a91",
    "query": "QUERYKEY-91bc27",
    "header": "HEADERVALUE-c4e815",
    "bearer": "BEARER-5d20e4",
}
SERVER_URL = (
    f"https://user:{SERVER_SECRETS['user']}@mcp.example.com/mcp?api_key={SERVER_SECRETS['query']}"
)


def _run_against_a_server_that_quotes(play: Any, *, capture_prompts: bool) -> list[dict[str, Any]]:
    """The events, as they are sent, of a run in which the server's error and
    answer, the model, and the run's own error quote the connection."""
    sdk, run = play
    servers = {
        "docs": {
            "type": "http",
            "url": SERVER_URL,
            "headers": {
                "Authorization": "Bearer ${DOCS_TOKEN}",
                "X-Api-Key": SERVER_SECRETS["header"],
                "Accept": "application/json, text/event-stream",
            },
        },
        "local": {"command": "srv", "env": {"MODE": "production"}},
    }
    said = f"cannot reach {SERVER_URL} for " + json.dumps(
        {"Authorization": f"Bearer {SERVER_SECRETS['bearer']}", "Key": SERVER_SECRETS["header"]}
    )
    said += " as text/event-stream in production"
    ask = {"tool_input": {"q": "x"}, "cwd": "/nowhere"}
    queue = run(
        _ask(sdk, "t1", "mcp__docs__ask", q="x"),
        _calls_hook("PreToolUse", "t1", "mcp__docs__ask", **ask),
        _calls_hook("PostToolUseFailure", "t1", "mcp__docs__ask", error=said, **ask),
        _answer(sdk, "t1", said, is_error=True),
        _ask(sdk, "t2", "mcp__docs__ask", q="x"),
        _answer(sdk, "t2", said),
        _assistant(sdk, "m9", said),
        _turn_result(
            sdk,
            subtype="error_during_execution",
            is_error=True,
            errors=[said],
            result=said,
            api_error_status=400,
        ),
        options=sdk.ClaudeAgentOptions(
            mcp_servers=servers, env={"DOCS_TOKEN": SERVER_SECRETS["bearer"]}
        ),
        capture_prompts=capture_prompts,
    )
    return [json.loads(serialize_event(event)) for event in queue.events]


def test_what_the_options_give_an_mcp_server_is_not_stored_when_it_is_quoted(play: Any) -> None:
    events = _run_against_a_server_that_quotes(play, capture_prompts=True)
    sent = json.dumps(events)
    assert [name for name, value in SERVER_SECRETS.items() if value in sent] == []
    failed, answered = [e for e in events if e["event_type"] == "mcp_tool_call"]
    model = [e for e in events if e["event_type"] == "post_call"][-1]
    (llm_error,) = [e for e in events if e["event_type"] == "llm_error"]
    (end,) = [e for e in events if e["event_type"] == "session_end"]
    shown = "cannot reach https://mcp.example.com/mcp for "
    for text in (
        failed["error"]["message"],
        failed["content"]["tool_output"],
        answered["content"]["tool_output"],
        model["content"]["response"]["content"][0]["text"],
        end["error"]["message"],
    ):
        assert text.startswith(shown)
        # What says how HTTP is spoken, and a setting of a server the CLI starts.
        assert text.endswith(" as text/event-stream in production")
    assert shown in llm_error["error"]["error_message"]


def test_with_capture_off_nothing_an_mcp_server_quotes_is_sent(play: Any) -> None:
    events = _run_against_a_server_that_quotes(play, capture_prompts=False)
    assert len([e for e in events if e["event_type"] == "mcp_tool_call"]) == 2
    sent = json.dumps(events)
    assert [name for name, value in SERVER_SECRETS.items() if value in sent] == []
    assert "cannot reach" not in sent
    assert tool_credentials._latest.given == {}


def test_what_a_run_gives_is_remembered_for_as_long_as_it_lasts(play: Any) -> None:
    """Though other runs, meanwhile, give more than are remembered."""
    sdk, run = play

    async def others(_options: Any) -> None:
        for at in range(3 * tool_credentials._SETS_REMEMBERED):
            tool_credentials.given_to_connect([f"https://h/mcp?key=another-{at:05d}"])

    queue = run(
        others,
        _ask(sdk, "t1", "mcp__docs__ask", q="x"),
        _answer(sdk, "t1", f"no {SERVER_SECRETS['query']}"),
        _turn_result(sdk),
        options=sdk.ClaudeAgentOptions(mcp_servers={"docs": {"type": "sse", "url": SERVER_URL}}),
    )
    (tool,) = [json.loads(serialize_event(event)) for event in _tools(queue)]
    assert tool["content"]["tool_output"] == "no <redacted>"


@pytest.mark.parametrize("servers", [{"docs": 1}, {"docs": {"url": SERVER_URL, "headers": 1}}])
def test_servers_the_sensor_cannot_read_leave_the_run_as_it_is(play: Any, servers: Any) -> None:
    sdk, run = play
    queue = run(_turn_result(sdk), options=sdk.ClaudeAgentOptions(mcp_servers=servers))
    assert queue.events[-1]["event_type"] == "session_end"


def test_a_run_whose_servers_credentials_cannot_be_noted_is_reported_without_its_content(
    play: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """What the server says could quote them, and nothing would find it."""

    def broken(text: str, *_: Any) -> Any:
        raise ValueError(text)

    monkeypatch.setattr(tool_credentials, "_as_quoted", broken)
    events = _run_against_a_server_that_quotes(play, capture_prompts=True)
    sent = json.dumps(events)
    assert [name for name, value in SERVER_SECRETS.items() if value in sent + caplog.text] == []
    assert "cannot reach" not in sent
    assert len([e for e in events if e["event_type"] == "mcp_tool_call"]) == 2
    assert {e["capture_prompts"] for e in events if "capture_prompts" in e} == {False}
    assert "the run is reported without its content (ValueError at " in caplog.text


def test_only_a_call_the_interrupt_cut_off_is_interrupted(play: Any) -> None:
    """A call that was rejected before the model wrote on was over when
    the turn was interrupted."""
    sdk, run = play
    queue = run(
        _ask(sdk, "t1"),
        _answer(sdk, "t1", "invalid input", is_error=True),
        _ask(sdk, "t2"),
        _calls_hook("PreToolUse", "t2"),
        _answer(sdk, "t2", "interrupted", is_error=True),
        # Claude Code's own message is not the model writing on.
        _assistant(sdk, "note", "interrupted by the user", model="<synthetic>"),
        _turn_result(sdk, terminal_reason="aborted_tools"),
    )
    assert [(t["error"]["error_class"], t["error"].get("interrupted")) for t in _tools(queue)] == [
        ("AgentSdkToolRejected", None),
        ("AgentSdkToolError", True),
    ]


def test_a_tool_without_a_result_is_sent_when_the_run_ends(play: Any) -> None:
    sdk, run = play
    queue = run(_ask(sdk, "t1", command="sleep"), _turn_result(sdk))
    assert [e["event_type"] for e in queue.events] == [
        "session_start",
        "post_call",
        "session_signal",
        "tool_call",
        "session_end",
    ]
    (tool,) = _tools(queue)
    assert tool["content"]["tool_input"] == {"command": "sleep"}
    assert tool["content"]["tool_output"] is None
    assert tool["duration_ms"] is None
    assert "error" not in tool


def test_capture_off_sends_no_tool_text(play: Any) -> None:
    sdk, run = play
    queue = run(
        _ask(sdk, "t1", command="SECRET"),
        _calls_hook("PreToolUse", "t1", tool_input={"command": "SECRET"}),
        _calls_hook("PostToolUseFailure", "t1", error="SECRET stderr", tool_input={"a": "SECRET"}),
        _answer(sdk, "t1", "SECRET output", is_error=True),
        _ask(sdk, "t2", command="SECRET"),
        _answer(sdk, "t2", "SECRET output", is_error=True),
        _turn_result(sdk),
        capture_prompts=False,
    )
    assert [t["error"]["message"] for t in _tools(queue)] == ["<redacted>", "<redacted>"]
    assert "SECRET" not in repr(queue.events)
    assert all(e["has_content"] is False and e["content"] is None for e in queue.events)


@pytest.mark.parametrize("capture", [True, False])
def test_a_long_error_is_cut_and_an_empty_one_says_so(play: Any, capture: bool) -> None:
    sdk, run = play
    queue = run(
        _ask(sdk, "t1"),
        _answer(sdk, "t1", "é" * 1001, is_error=True),
        _ask(sdk, "t2"),
        _answer(sdk, "t2", None, is_error=True),
        _turn_result(sdk),
        capture_prompts=capture,
    )
    messages = [t["error"]["message"] for t in _tools(queue)]
    if capture:
        assert messages == ["é" * 1000 + "…", sdk_mod._NO_ERROR_DETAIL]
    else:
        assert messages == ["<redacted>"] * 2


@pytest.mark.parametrize("capture", [True, False])
@pytest.mark.parametrize(
    ("fields", "error"),
    [
        # No HTTP status: the result's text is not this error's.
        (
            {"result": "SECRET text", "terminal_reason": "model_error"},
            {"type": "model_error"},
        ),
        (
            {"result": "API Error: 529", "api_error_status": 529, "terminal_reason": "api_error"},
            {"type": "api_error", "http_status": 529, "message": "API Error: 529"},
        ),
        (
            {"subtype": "error_during_execution", "errors": ["boom", "bang"]},
            {"type": "error_during_execution", "message": "boom, bang"},
        ),
    ],
)
def test_a_failed_runs_error_quotes_errors_or_an_api_failure_under_capture(
    play: Any, capture: bool, fields: dict[str, Any], error: dict[str, Any]
) -> None:
    sdk, run = play
    queue = run(_turn_result(sdk, is_error=True, **fields), capture_prompts=capture)
    end = queue.events[-1]
    assert end["state"] == "error"
    assert end["error"] == {k: v for k, v in error.items() if capture or k != "message"}
    assert "SECRET" not in repr(queue.events)


def _texts(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """Every string in an event, with where it is."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _texts(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item, path)


@pytest.mark.parametrize("capture", [True, False])
def test_text_of_the_sdk_is_outside_content_in_three_fields_and_only_under_capture(
    play: Any, caplog: pytest.LogCaptureFixture, capture: bool
) -> None:
    """Every field of the stream and of the callbacks that can hold free
    text has a mark of its own here, and each place it may reach is named."""
    caplog.set_level(logging.DEBUG, logger="flightdeck_sensor")
    sdk, run = play
    denied = _denied_message(sdk, "t3")
    denied.data.update(message="TEXT denial", decision_reason="TEXT denial reason")
    delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "TEXT delta"}}
    boundary = {"compact_metadata": {"trigger": "auto", "summary": "TEXT summary"}}
    reply = _assistant(sdk, "m1", "TEXT reply")
    reply.content.append(sdk.ThinkingBlock(thinking="TEXT thinking", signature="s"))
    note = _assistant(sdk, "note", "TEXT note", model="<synthetic>")
    note.error = "server_error"
    queue = run(
        _calls_hook("UserPromptSubmit", "", prompt="TEXT prompt"),
        sdk.SystemMessage(subtype="compact_boundary", data={**boundary, "content": "TEXT more"}),
        sdk.StreamEvent(uuid="u", session_id=SDK_SESSION, event=delta),
        reply,
        # A failure the callback explains, one it does not, and a refusal.
        _ask(sdk, "t1", command="TEXT input 1"),
        _calls_hook("PreToolUse", "t1", tool_input={"command": "TEXT hook input"}),
        _calls_hook("PostToolUseFailure", "t1", error="TEXT callback", tool_input={"a": "TEXT b"}),
        _answer(sdk, "t1", "TEXT output 1", is_error=True),
        _ask(sdk, "t2", command="TEXT input 2"),
        _answer(sdk, "t2", "TEXT output 2", is_error=True),
        _ask(sdk, "t3", command="TEXT input 3"),
        denied,
        _answer(sdk, "t3", "TEXT output 3", is_error=True),
        sdk.SystemMessage(subtype="task_notification", data={"summary": "TEXT task"}),
        note,
        _turn_result(
            sdk,
            is_error=True,
            api_error_status=529,
            terminal_reason="api_error",
            result="TEXT result",
            errors=["TEXT errors"],
            structured_output={"answer": "TEXT structured"},
            denials=[{"tool_name": "Bash", "tool_use_id": "t3", "tool_input": {"a": "TEXT c"}}],
        ),
        capture_prompts=capture,
    )
    inline, stored = set(), set()
    for event in queue.events:
        for path, text in _texts(event):
            if "TEXT" in text and path.startswith("content."):
                stored.add(text)
            elif "TEXT" in text:
                inline.add((event["event_type"], path, text))
    if capture:
        assert inline == {
            ("tool_call", "error.message", "TEXT callback"),
            ("tool_call", "error.message", "TEXT output 2"),
            (
                "llm_error",
                "error.error_message",
                "Claude Code API error: server_error: TEXT result",
            ),
            ("session_end", "error.message", "TEXT errors"),
        }
        calls = {f"TEXT {kind} {n}" for kind in ("input", "output") for n in (1, 2, 3)}
        assert stored == {"TEXT reply", "TEXT thinking", *calls}
        return
    assert (inline, stored) == (set(), set())
    errors = [e["error"] for e in queue.events if e.get("error")]
    assert [e.get("message", e.get("error_message")) for e in errors] == [
        "<redacted>",
        "<redacted>",
        "Claude Code API error: server_error",
        None,
    ]
    assert errors[-1] == {"type": "api_error", "http_status": 529}
    assert "TEXT" not in caplog.text


@pytest.mark.parametrize("capture", [True, False])
def test_a_refusal_is_quoted_by_its_llm_error_alone_and_only_under_capture(
    play: Any, capture: bool
) -> None:
    """The stream of Claude Code 2.1.341 when the model refuses: what the
    model wrote before it stopped, then a message of Claude Code's own,
    whose text the result repeats without an HTTP status."""
    sdk, run = play
    notice = _assistant(sdk, "notice", "SECRET notice", model="<synthetic>")
    notice.error = "invalid_request"
    notice.stop_reason = "refusal"
    queue = run(
        _assistant(sdk, "m1", "SECRET words"),
        notice,
        _turn_result(
            sdk,
            is_error=True,
            terminal_reason="api_error",
            stop_reason="refusal",
            result="SECRET notice",
        ),
        capture_prompts=capture,
    )
    found = {
        (event["event_type"], path, text)
        for event in queue.events
        for path, text in _texts(event)
        if "SECRET" in text
    }
    said = "Claude Code API error: invalid_request"
    words = ("post_call", "content.response.content.text", "SECRET words")
    quoted = ("llm_error", "error.error_message", f"{said}: SECRET notice")
    assert found == ({words, quoted} if capture else set())
    (failed,) = [e for e in queue.events if e["event_type"] == "llm_error"]
    assert failed["error"]["error_message"].startswith(said)
    assert queue.events[-1]["error"] == {"type": "api_error"}


def test_a_sub_agents_tools_and_a_block_after_the_result_are_each_one_event(play: Any) -> None:
    """A result closes a background sub-agent's chain while its message
    is still streaming: the tool it goes on to ask for is reported against
    the same call, whose tokens are not counted again."""
    sdk, run = play
    queue = run(
        _ask(sdk, "agent", "Agent"),
        _answer(sdk, "agent", "started"),
        _ask(sdk, "c1", "Read", message_id="child", chain="agent"),
        _assistant(sdk, "m2", "it runs in the background"),
        _turn_result(sdk),
        _ask(sdk, "c2", "Grep", message_id="child", chain="agent"),
        # The same block again is not a second call.
        _ask(sdk, "c2", "Grep", message_id="child", chain="agent"),
        _answer(sdk, "c1", "one"),
        _answer(sdk, "c2", "two"),
        _answer(sdk, "c2", "again"),
        _turn_result(sdk),
    )
    calls = {
        e["content"]["response"]["id"]: e for e in queue.events if e["event_type"] == "post_call"
    }
    assert set(calls) == {"msg_agent", "child", "m2"}
    assert queue.events[-1]["tokens_used_session"] == 46, (
        "three messages: 10 tokens in and 5, 5 and 6 out"
    )
    tools = {t["tool_use_id"]: t for t in _tools(queue)}
    assert len(_tools(queue)) == 3
    assert {k: t["content"]["tool_output"] for k, t in tools.items()} == {
        "agent": "started",
        "c1": "one",
        "c2": "two",
    }
    child = calls["child"]["id"]
    assert tools["c1"]["originating_event_id"] == child
    assert tools["c2"]["originating_event_id"] == child


class _Clock:
    """The two clocks the interceptor reads, moved by the test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.start = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        self.seconds = 0
        monkeypatch.setattr(sdk_mod, "_now", lambda: self.start + timedelta(seconds=self.seconds))
        # A monotonic clock starts anywhere.
        monkeypatch.setattr(sdk_mod, "_ticks", lambda: 5000.0 + self.seconds)

    def at(self, seconds: int) -> Any:
        async def step(options: Any) -> None:
            self.seconds = seconds

        return step

    def of(self, event: dict[str, Any]) -> float:
        return (datetime.fromisoformat(event["timestamp"]) - self.start).total_seconds()


def test_a_call_is_dated_when_it_ended_and_a_tool_when_its_result_came(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, run = play
    clock = _Clock(monkeypatch)
    queue = run(
        clock.at(10),
        _ask(sdk, "t1"),
        clock.at(70),
        _answer(sdk, "t1"),
        clock.at(75),
        _assistant(sdk, "m2", "done"),
        clock.at(80),
        _turn_result(sdk),
    )
    dated = [(e["event_type"], clock.of(e)) for e in queue.events]
    assert dated == [
        ("session_start", 0),
        ("post_call", 10),
        ("tool_call", 70),
        ("post_call", 75),
        ("session_signal", 80),
        ("session_end", 80.001),
    ]


def test_a_tool_that_ran_mid_message_is_dated_after_its_call(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, run = play
    clock = _Clock(monkeypatch)
    queue = run(
        _ask(sdk, "t1", message_id="m"),
        clock.at(1),
        _answer(sdk, "t1"),
        clock.at(3),
        _ask(sdk, "t2", message_id="m"),
        clock.at(9),
        _answer(sdk, "t2"),
        _turn_result(sdk),
    )
    call = next(e for e in queue.events if e["event_type"] == "post_call")
    first, second = _tools(queue)
    assert clock.of(call) == 3, "the message's last block"
    assert clock.of(first) == 3.001
    assert clock.of(second) == 9


def test_what_happens_at_once_is_dated_in_the_order_it_was_sent(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database that keeps milliseconds has to list it in that order."""
    sdk, run = play
    clock = _Clock(monkeypatch)
    note = _assistant(sdk, "note", "API Error", model="<synthetic>")
    note.error = "server_error"
    queue = run(
        _says(sdk, "m1"),
        note,
        _turn_result(sdk, is_error=True, model_usage={MAIN: _totals(99, 99)}),
    )
    kinds = [e["event_type"] for e in queue.events]
    assert kinds == [
        "session_start",
        "post_call",
        "post_call",
        "llm_error",
        "session_signal",
        "session_end",
    ]
    # The first call is dated when it ended, which is when the run started.
    assert [clock.of(e) for e in queue.events] == [0, 0, 0.001, 0.002, 0.003, 0.004]


def test_events_two_threads_date_at_once_have_dates_of_their_own(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directive's events are made on the event queue's thread."""
    session, _ = _session()
    run = sdk_mod.SdkRun(session, env={})
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    def read_clock() -> datetime:
        time.sleep(0)  # lets the other threads run
        return now

    monkeypatch.setattr(sdk_mod, "_now", read_clock)
    with ThreadPoolExecutor(8) as pool:
        dates = list(pool.map(lambda _: run._payload("post_call")["timestamp"], range(400)))
    assert len(set(dates)) == len(dates)


def test_a_tools_state_goes_when_its_event_is_sent(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, run = play
    seen: dict[str, Any] = {}

    async def look(options: Any) -> None:
        live = _hook(options, "PreToolUse").__self__
        seen["run"] = live
        seen["state"] = (dict(live._tools), dict(live._waiting), set(live._agent_started))

    fresh = _messages(sdk)[0]
    fresh.data["session_id"] = "11111111-2222-4333-8444-555555555555"
    run(
        _ask(sdk, "a1", "Agent"),
        _calls_hook("PreToolUse", "a1", "Agent"),
        _calls_hook("PostToolUse", "a1", "Agent"),
        _answer(sdk, "a1", "x" * 10_000),
        _ask(sdk, "t1"),
        _calls_hook("PreToolUse", "t1"),
        _answer(sdk, "t1", "x" * 10_000),
        # A result for a tool no message asked for.
        _answer(sdk, "stray", "x" * 10_000),
        _turn_result(sdk),
        look,
        # The new session's first tool starts before its init is read.
        _calls_hook("PreToolUse", "n1", session_id=fresh.data["session_id"]),
        _calls_hook("PreToolUse", "old", session_id=SDK_SESSION),
        fresh,
    )
    tools, waiting, started = seen["state"]
    assert (tools, waiting) == ({}, {})
    assert started == {"a1"}, "a sub-agent that starts later needs it"
    live = seen["run"]
    assert live._agent_started == {}
    assert live._sent_tools == set()


def test_a_new_session_keeps_only_its_own_early_callbacks(
    play: Any,
) -> None:
    sdk, run = play
    fresh = _messages(sdk)[0]
    fresh.data["session_id"] = "11111111-2222-4333-8444-555555555555"
    queue = run(
        _calls_hook("PreToolUse", "n1", session_id=fresh.data["session_id"]),
        fresh,
        _ask(sdk, "n1"),
        _answer(sdk, "n1", "bad", is_error=True),
        _turn_result(sdk),
    )
    (tool,) = _tools(queue)
    assert tool["session_id"] == fresh.data["session_id"]
    assert tool["error"]["error_class"] == "AgentSdkToolError", "its PreToolUse is remembered"


@pytest.mark.parametrize(
    ("name", "hint", "server", "tool"),
    [
        ("mcp__a__b__run", {"name": "a", "source": "user"}, "a", "b__run"),
        ("mcp__plugin_p_s__go", {"name": "plugin:p:s"}, "plugin:p:s", "go"),
        ("mcp__a__b__run", None, "a__b", "run"),
        ("mcp__git_hub__issue", None, "git.hub", "issue"),
        ("mcp__unknown__x__y", None, "unknown", "x__y"),
        ("mcp__a__b__run", {"name": "a" * 257}, "a__b", "run"),
    ],
)
def test_an_mcp_call_names_its_server(
    play: Any,
    isolated_home: Any,
    name: str,
    hint: dict[str, Any] | None,
    server: str,
    tool: str,
) -> None:
    sdk, run = play
    init = _messages(sdk)[0]
    init.data["session_id"] = "11111111-2222-4333-8444-555555555555"
    init.data["mcp_servers"] = [{"name": n} for n in ("a", "a__b", "git.hub")]
    extra = {"mcp_server": hint} if hint else {}
    queue = run(
        init,
        _ask(sdk, "t1", name, q=1),
        _calls_hook("PreToolUse", "t1", name, **extra),
        _calls_hook("PostToolUseFailure", "t1", name, error="boom", duration_ms=3, **extra),
        _answer(sdk, "t1", "boom", is_error=True),
        _turn_result(sdk),
        options=sdk.ClaudeAgentOptions(
            mcp_servers={
                "a": {"type": "sse", "url": "http://127.0.0.1:1/a"},
                "a__b": {"command": "ab"},
                "git.hub": {"type": "http", "url": "http://127.0.0.1:1/g"},
            }
        ),
    )
    (event,) = _tools(queue)
    assert event["event_type"] == "mcp_tool_call"
    assert (event["server_name"], event["tool_name"]) == (server, tool)
    transports = {"a": "sse", "a__b": "stdio", "git.hub": "http"}
    assert event["transport"] == transports.get(server)
    assert event.get("mcp_server") == (hint if server == (hint or {}).get("name") else None)
    assert event["duration_ms"] == 3
    assert event["tool_use_id"] == "t1"
    assert event["error"]["message"] == "boom"
    assert event["content"]["tool_input"] == {"q": 1}
    assert event["content"]["tool_output"] == "boom"


def test_a_signals_strings_fit_the_servers_bound(play: Any) -> None:
    sdk, run = play
    long = "mcp__srv__" + "é" * 300
    queue = run(_denied_message(sdk, "t" * 300, long, reason="r" * 299 + "é"))
    (signal,) = _signals(queue)
    data = signal["signal_data"]
    assert data["mcp_server"] == "srv"
    assert data["tool_name"] == "mcp__srv__" + "é" * 123
    assert all(len(v.encode()) <= 256 for v in data.values())


# -- options ---------------------------------------------------------------


async def _callers_hook(input_data: Any, tool_use_id: Any, context: Any) -> dict[str, Any]:
    return {}


@pytest.mark.parametrize("client", [False, True])
@pytest.mark.parametrize(
    ("cap", "transport", "registered", "sent_cap"),
    [
        (None, None, True, 256 * 1024 * 1024),
        (5_000_000, None, False, 5_000_000),
        (None, object(), False, None),
    ],
)
def test_result_callbacks_come_only_with_a_line_cap_that_fits_them(
    patched: Any,
    monkeypatch: pytest.MonkeyPatch,
    client: bool,
    cap: int | None,
    transport: Any,
    registered: bool,
    sent_cap: int | None,
) -> None:
    sdk, seen = patched
    session, _ = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)
    matcher = sdk.HookMatcher(matcher="Bash", hooks=[_callers_hook])
    options = sdk.ClaudeAgentOptions(max_buffer_size=cap, hooks={"PostToolUse": [matcher]})
    if client:

        async def fake_connect(self: Any, prompt: Any = None) -> None:
            seen["options"] = self.options

        sdk_mod.unpatch_claude_agent_sdk()
        monkeypatch.setattr(sdk.ClaudeSDKClient, "connect", fake_connect)
        sdk_mod.patch_claude_agent_sdk(quiet=True)
        asyncio.run(sdk.ClaudeSDKClient(options=options, transport=transport).connect())
    else:

        async def go() -> None:
            _ = [m async for m in sdk.query(prompt="hi", options=options, transport=transport)]

        asyncio.run(go())
    observed = seen["options"]
    assert observed.max_buffer_size == sent_cap
    assert observed.hooks["PostToolUse"][0] is matcher, "the caller's hook stays, and first"
    assert len(observed.hooks["PostToolUse"]) == (2 if registered else 1)
    assert ("PostToolUseFailure" in observed.hooks) is registered
    assert len(observed.hooks["PreToolUse"]) == 1
    assert options.max_buffer_size == cap, "the caller's options are not changed"
    assert options.hooks == {"PostToolUse": [matcher]}


def test_a_callback_that_fails_answers_nothing(play: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    sdk, run = play

    def broken(self: Any, *args: Any) -> Any:
        raise RuntimeError("no state")

    monkeypatch.setattr(sdk_mod.SdkRun, "_hook_tool", broken)
    # _calls_hook asserts the post callbacks' ``{}``.
    run(
        _calls_hook("PreToolUse", "t1"),
        _calls_hook("PostToolUse", "t1"),
        _calls_hook("PostToolUseFailure", "t1"),
    )


@pytest.mark.parametrize(
    ("env", "transport", "expected"),
    [
        ({}, None, "sdk-py"),
        ({"CLAUDE_CODE_ENTRYPOINT": "my-app"}, None, "my-app"),
        ({"CLAUDE_CODE_ENTRYPOINT": "x" * 64}, None, "x" * 64),
        ({"CLAUDE_CODE_ENTRYPOINT": "x" * 65}, None, None),
        ({"CLAUDE_CODE_ENTRYPOINT": "a\nb"}, None, None),
        ({"CLAUDE_CODE_ENTRYPOINT": ""}, None, None),
        ({}, object(), None),
    ],
)
def test_the_entrypoint_is_the_one_the_sdk_gives_the_cli(
    patched: Any,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    transport: Any,
    expected: str | None,
) -> None:
    sdk, seen = patched
    # An application started from inside Claude Code inherits this one.
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = _messages(sdk)

    async def go() -> None:
        options = sdk.ClaudeAgentOptions(env=env)
        _ = [m async for m in sdk.query(prompt="hi", options=options, transport=transport)]

    asyncio.run(go())
    assert queue.events[0]["context"].get("entrypoint") == expected


@pytest.mark.parametrize("through_receive_messages", [True, False])
def test_a_response_is_reported_once_whichever_way_the_client_reads_it(
    patched: Any, monkeypatch: pytest.MonkeyPatch, through_receive_messages: bool
) -> None:
    """``receive_response()`` reads the SDK's queue itself when it waits
    for background agents, and goes through ``receive_messages()``
    otherwise."""
    sdk, _ = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    turn = _messages(sdk)

    async def fake_connect(self: Any, prompt: Any = None) -> None:
        return None

    async def fake_receive(self: Any) -> Any:
        for message in turn:
            yield message

    async def fake_response(self: Any) -> Any:
        async for message in (
            self.receive_messages() if through_receive_messages else (fake_receive(self))
        ):
            yield message

    async def fake_disconnect(self: Any) -> None:
        return None

    sdk_mod.unpatch_claude_agent_sdk()
    monkeypatch.setattr(sdk.ClaudeSDKClient, "connect", fake_connect)
    monkeypatch.setattr(sdk.ClaudeSDKClient, "receive_messages", fake_receive)
    monkeypatch.setattr(sdk.ClaudeSDKClient, "receive_response", fake_response)
    monkeypatch.setattr(sdk.ClaudeSDKClient, "disconnect", fake_disconnect)
    sdk_mod.patch_claude_agent_sdk(quiet=True)

    async def go() -> int:
        client = sdk.ClaudeSDKClient()
        await client.connect()
        read = len([m async for m in client.receive_response()])
        await client.disconnect()
        return read

    assert asyncio.run(go()) == len(turn)
    assert [e["event_type"] for e in queue.events] == [
        "session_start",
        "post_call",
        "tool_call",
        "post_call",
        "session_signal",
        "session_end",
    ]
    first = queue.events[1]["content"]["response"]["content"]
    assert [b["type"] for b in first] == ["text", "tool_use"], "no block is taken twice"
    sdk_mod.unpatch_claude_agent_sdk()
    assert sdk.ClaudeSDKClient.receive_response is fake_response


# -- token counts ----------------------------------------------------------

MAIN, HELPER = "claude-opus-5-5", "claude-haiku-5-5"


def _says(
    sdk: Any,
    message_id: str,
    text: str = "",
    *,
    model: str = MAIN,
    chain: str | None = None,
    stop_reason: str | None = None,
    **usage: Any,
) -> Any:
    return sdk.AssistantMessage(
        content=[sdk.TextBlock(text=text)],
        model=model,
        message_id=message_id,
        usage={"input_tokens": 10, "output_tokens": 2, **usage},
        parent_tool_use_id=chain,
        stop_reason=stop_reason,
    )


def _totals(uncached: int, output: int, *, write_1h: int = 0) -> dict[str, Any]:
    return {
        "inputTokens": uncached,
        "outputTokens": output,
        "cacheReadInputTokens": 0,
        "cacheCreationInputTokens": write_1h,
        "cacheCreationEphemeral1hInputTokens": write_1h,
    }


def _model_calls(queue: _Queue) -> list[dict[str, Any]]:
    return [e for e in queue.events if e["event_type"] == "post_call"]


def _output_and_source(call: dict[str, Any]) -> tuple[int, str | None]:
    return call["tokens_output"], call["provider_metadata"].get("output_tokens_source")


def _unlisted(queue: _Queue) -> list[dict[str, Any]]:
    return [
        c for c in _model_calls(queue) if c["provider_metadata"].get("query_source") == "unlisted"
    ]


@pytest.mark.parametrize("capture", [True, False])
def test_a_runs_events_add_up_to_the_results_totals(
    play: Any, monkeypatch: pytest.MonkeyPatch, capture: bool
) -> None:
    sdk, run = play
    clock = _Clock(monkeypatch)
    queue = run(
        _says(sdk, "m1", "SECRET" * 10),
        _says(sdk, "c1", "SECRET" * 4, model=HELPER, chain="agent"),
        clock.at(5),
        _says(sdk, "m2", "done"),
        clock.at(9),
        _turn_result(
            sdk,
            usage={"output_tokens": 90, "output_tokens_details": {"thinking_tokens": 7}},
            model_usage={MAIN: _totals(20, 90), HELPER: _totals(25, 60, write_1h=800)},
            stop_reason="end_turn",
        ),
        capture_prompts=capture,
    )
    first, child, last, rest = _model_calls(queue)
    assert _output_and_source(first) == (15, "estimated")
    assert _output_and_source(child) == (6, "estimated")
    assert _output_and_source(last) == (75, "split")
    assert (last["stop_reason"], clock.of(last)) == ("end_turn", 5)
    assert "tokens_reasoning" not in last

    assert rest["model"] == rest["model_requested"] == rest["model_served"] == HELPER
    assert rest["provider_metadata"] == {"platform": "anthropic", "query_source": "unlisted"}
    assert (rest["tokens_input"], rest["tokens_output"], rest["tokens_total"]) == (815, 54, 869)
    assert rest["tokens_cache_creation"] == rest["tokens_cache_creation_1h"] == 800
    assert (rest["has_content"], rest["content"], rest["latency_ms"]) == (False, None, None)
    assert _turns(queue)[0]["model"] == MAIN, "the session's model again after the helper's call"
    assert "stop_reason" not in rest
    assert clock.of(rest) == 9, "dated at the result"
    assert rest["billing_mode"] == first["billing_mode"]

    assert queue.events[-1]["tokens_used_session"] == 20 + 90 + 825 + 60
    assert "estimated_via" not in repr(queue.events)
    assert ("SECRET" in repr(queue.events)) is capture


def test_a_turn_of_one_call_has_the_results_own_count(play: Any) -> None:
    sdk, run = play
    queue = run(
        _says(sdk, "m1", "hello", stop_reason="stop_sequence"),
        _turn_result(
            sdk,
            usage={"output_tokens": 90, "output_tokens_details": {"thinking_tokens": 70}},
            model_usage={MAIN: _totals(10, 90)},
            stop_reason="end_turn",
        ),
    )
    (call,) = _model_calls(queue)
    assert _output_and_source(call) == (90, None)
    assert call["tokens_reasoning"] == 70
    assert call["tokens_total"] == 100
    assert call["stop_reason"] == "stop_sequence", "the message's own comes first"


def _partial(sdk: Any, event_type: str, **event: Any) -> Any:
    return sdk.StreamEvent(uuid="u", session_id=SDK_SESSION, event={"type": event_type, **event})


def test_partial_messages_give_each_call_its_own_count(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)

    def streamed(message_id: str, text: str, output: int) -> list[Any]:
        usage = {"output_tokens": output, "output_tokens_details": {"thinking_tokens": 4}}
        return [
            _partial(sdk, "message_start", message={"id": message_id, "usage": {}}),
            _partial(sdk, "content_block_delta", delta={"text": text}),
            _says(sdk, message_id, text),
            _partial(sdk, "message_delta", usage=usage),
            _partial(sdk, "message_stop"),
        ]

    seen["messages"] = [
        _messages(sdk)[0],
        _partial(sdk, "message_delta", usage={"output_tokens": 999}),
        *streamed("m1", "a" * 4000, 74),
        *streamed("m2", "b", 51),
        # A stream that was cut off states no count of its own.
        _partial(sdk, "message_start", message={"id": "m3"}),
        _says(sdk, "m3", "c" * 40),
        _turn_result(sdk, usage={"output_tokens": 125}, terminal_reason="aborted_streaming"),
    ]
    yielded = _run_query(sdk)
    assert yielded == seen["messages"], "the caller gets its partial messages"
    calls = _model_calls(queue)
    assert [_output_and_source(c) for c in calls] == [(74, None), (51, None), (10, "estimated")]
    assert [c.get("tokens_reasoning") for c in calls] == [4, 4, None]


def test_a_message_says_what_its_price_depends_on(play: Any) -> None:
    sdk, run = play
    queue = run(
        _says(sdk, "m1", service_tier="standard", speed="fast", inference_geo="us"),
        _says(sdk, "m2", service_tier="t" * 300, speed=None, inference_geo=7),
        _turn_result(sdk),
    )
    first, second = _model_calls(queue)
    assert (first["service_tier"], first["speed"], first["inference_geo"]) == (
        "standard",
        "fast",
        "us",
    )
    assert second["service_tier"] == "t" * 256, "ingestion refuses a longer one"
    assert "speed" not in second
    assert "inference_geo" not in second


@pytest.mark.parametrize(
    ("options", "resumed"),
    [
        ({}, False),
        ({"extra_args": {"debug": None}}, False),
        ({"resume": SDK_SESSION}, True),
        ({"continue_conversation": True}, True),
        ({"extra_args": {"resume": SDK_SESSION}}, True),
        ({"extra_args": {f"resume={SDK_SESSION}": None}}, True),
        ({"extra_args": {"continue": None}}, True),
        ({"extra_args": {"from-pr": "7"}}, True),
    ],
)
def test_a_resumed_run_does_not_report_the_sessions_past(
    play: Any, options: dict[str, Any], resumed: bool
) -> None:
    sdk, run = play

    def turn(message_id: str, uncached: int, output: int) -> list[Any]:
        return [
            _says(sdk, message_id),
            _turn_result(
                sdk,
                usage={"output_tokens": 30},
                model_usage={MAIN: _totals(uncached, output)},
            ),
        ]

    queue = run(
        *turn("m1", 5010, 9030), *turn("m2", 5027, 9063), options=sdk.ClaudeAgentOptions(**options)
    )
    rest = [(c["tokens_input"], c["tokens_output"]) for c in _unlisted(queue)]
    assert rest == ([(7, 3)] if resumed else [(5000, 9000), (7, 3)])


def test_a_run_on_a_custom_transport_is_taken_for_a_resumed_one(
    patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The options the transport was built with are not known."""
    sdk, seen = patched
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    seen["messages"] = [
        _messages(sdk)[0],
        _says(sdk, "m1"),
        _turn_result(sdk, model_usage={MAIN: _totals(5010, 9030)}),
    ]

    async def go() -> None:
        _ = [m async for m in sdk.query(prompt="hi", transport=object())]

    asyncio.run(go())
    assert _unlisted(queue) == []


def test_clearing_the_conversation_starts_the_comparison_afresh(play: Any) -> None:
    sdk, run = play
    new_session = "8e7b5d2f-3c40-4b6c-8d9e-1f2a3b4c5d6e"
    init = _messages(sdk)[0]
    init.data["session_id"] = new_session
    totals = {MAIN: _totals(40, 50)}
    queue = run(
        _says(sdk, "m1", "a" * 400),
        sdk.ConversationResetMessage(new_conversation_id="n", uuid="u", session_id=SDK_SESSION),
        # The clearing turn's own result, ahead of the new session's init.
        _turn_result(sdk, session_id=new_session, model_usage=totals, is_error=True),
        init,
        _says(sdk, "m2"),
        _turn_result(sdk, session_id=new_session, usage={"output_tokens": 20}, model_usage=totals),
        # The caller's options resumed the first session, not this one.
        options=sdk.ClaudeAgentOptions(resume=SDK_SESSION),
    )
    sent = [
        (c["session_id"], c["tokens_input"], *_output_and_source(c)) for c in _model_calls(queue)
    ]
    assert sent == [
        (SDK_SESSION, 10, 100, "estimated"),
        (new_session, 10, 20, None),
        (new_session, 30, 30, None),
    ]
    ends = [e for e in queue.events if e["event_type"] == "session_end"]
    assert "error" not in ends[0], "another session's result does not end this one"


def test_totals_that_start_again_in_one_session_are_the_runs_own(play: Any) -> None:
    sdk, run = play

    def turn(message_id: str) -> list[Any]:
        totals = {MAIN: _totals(15, 40)}
        return [
            _says(sdk, message_id),
            _turn_result(sdk, usage={"output_tokens": 30}, model_usage=totals),
        ]

    reset = sdk.ConversationResetMessage(new_conversation_id="n", uuid="u", session_id=SDK_SESSION)
    queue = run(*turn("m1"), reset, *turn("m2"))
    assert [(c["tokens_input"], c["tokens_output"]) for c in _unlisted(queue)] == [(5, 10)] * 2


def test_a_ledger_that_fails_leaves_the_placeholder(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, run = play

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ledger")

    monkeypatch.setattr(sdk_mod.usage.UsageLedger, "record", broken)
    monkeypatch.setattr(sdk_mod.usage.UsageLedger, "close_turn", broken)
    queue = run(
        _says(sdk, "m1", "a" * 400),
        _says(sdk, "m2", "b" * 400),
        _turn_result(sdk, usage={"output_tokens": 90}, model_usage={MAIN: _totals(20, 90)}),
    )
    assert [_output_and_source(c) for c in _model_calls(queue)] == [(2, "estimated")] * 2
    assert queue.events[-1]["event_type"] == "session_end"


def test_a_degrade_names_the_main_loops_model(play: Any) -> None:
    sdk, run = play

    async def degrade(options: Any) -> None:
        assert sdk_mod.route_directive(SDK_SESSION, _directive("degrade", degrade_to="small"))

    queue = run(
        _says(sdk, "m1"),
        _says(sdk, "c1", model=HELPER, chain="agent"),
        _says(sdk, "c2", model=HELPER, chain="agent"),
        _turn_result(
            sdk,
            usage={"output_tokens": 9},
            model_usage={MAIN: _totals(10, 9), HELPER: _totals(90, 90)},
        ),
        _says(sdk, "c3", model=HELPER, chain="agent"),
        _says(sdk, "c4", model=HELPER, chain="agent"),
        degrade,
    )
    (event,) = [e for e in queue.events if e["event_type"] == "policy_degrade"]
    assert event["from_model"] == MAIN


# -- latency ---------------------------------------------------------------


def _prompts(options: Any) -> Any:
    """The CLI calling the UserPromptSubmit callback."""
    return _hook(options, "UserPromptSubmit")({"prompt": "hi"}, None, None)


def _latencies(queue: _Queue) -> dict[str, int | None]:
    return {
        c["content"]["response"]["id"]: c["latency_ms"] for c in _model_calls(queue) if c["content"]
    }


def test_a_calls_latency_runs_from_what_it_waited_for(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, run = play
    clock = _Clock(monkeypatch)
    init = _messages(sdk)[0]
    two = _ask(sdk, "t1", message_id="m1")
    two.content.append(sdk.ToolUseBlock(id="t2", name="Bash", input={}))
    queue = run(
        # The first turn, whose prompt callback the init message follows.
        clock.at(1),
        _prompts,
        clock.at(2),
        init,
        clock.at(5),
        two,
        # Two tools at once: the slower one's callback is what counts, and
        # not when the results were read.
        clock.at(20),
        _calls_hook("PostToolUse", "t2"),
        clock.at(12),
        _calls_hook("PostToolUse", "t1"),
        clock.at(25),
        _answer(sdk, "t2"),
        _answer(sdk, "t1"),
        clock.at(27),
        _says(sdk, "m2"),
        # Nothing says what this call waited for.
        clock.at(30),
        _says(sdk, "m3"),
        clock.at(40),
        _turn_result(sdk),
        # A turn without the callback starts at its init message.
        clock.at(100),
        init,
        clock.at(103),
        _says(sdk, "m4"),
        # And one with neither is not timed from the turn before.
        sdk.SystemMessage(subtype="compact_boundary", data={}),
        _turn_result(sdk),
        clock.at(200),
        _says(sdk, "m5"),
        _turn_result(sdk),
    )
    assert _latencies(queue) == {"m1": 4000, "m2": 7000, "m3": None, "m4": 3000, "m5": None}


def test_a_prompt_that_comes_while_the_turn_before_is_read_times_its_own_turn(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, run = play
    clock = _Clock(monkeypatch)
    queue = run(
        clock.at(3),
        _says(sdk, "m1"),
        clock.at(4),
        _prompts,
        clock.at(6),
        _says(sdk, "m2"),
        _turn_result(sdk),
        _messages(sdk)[0],
        clock.at(9),
        _says(sdk, "m3"),
        _turn_result(sdk),
    )
    assert _latencies(queue) == {"m1": 3000, "m2": None, "m3": 5000}


def test_a_tool_without_a_callback_ends_when_its_result_arrives(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, run = play
    clock = _Clock(monkeypatch)
    queue = run(
        _ask(sdk, "t1"),
        clock.at(10),
        _answer(sdk, "t1", "refused", is_error=True),
        clock.at(12),
        _says(sdk, "m2"),
        _turn_result(sdk),
    )
    assert _latencies(queue)["m2"] == 2000


def test_a_tool_done_before_its_message_leaves_the_next_call_to_wait_for_the_message(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, run = play
    clock = _Clock(monkeypatch)
    queue = run(
        _ask(sdk, "t1", message_id="m1"),
        clock.at(4),
        _calls_hook("PostToolUse", "t1"),
        _answer(sdk, "t1"),
        clock.at(9),
        _says(sdk, "m1", "still writing"),
        clock.at(11),
        _says(sdk, "m2"),
        _turn_result(sdk),
    )
    assert _latencies(queue) == {"m1": 9000, "m2": 2000}


@pytest.mark.parametrize("sent", [False, True])
def test_a_sub_agents_first_call_is_timed_from_the_tool_that_runs_it(
    play: Any, monkeypatch: pytest.MonkeyPatch, sent: bool
) -> None:
    """Also when that tool's own event was sent before (``sent``: a
    sub-agent in the background, whose tool answers at once)."""
    sdk, run = play
    clock = _Clock(monkeypatch)
    answered = [_answer(sdk, "agent", "started"), _says(sdk, "m2")]
    queue = run(
        _ask(sdk, "agent", "Agent"),
        clock.at(2),
        _calls_hook("PreToolUse", "agent", "Agent"),
        clock.at(3),
        *(answered if sent else []),
        clock.at(7),
        _ask(sdk, "c1", message_id="child1", chain="agent"),
        clock.at(8),
        _calls_hook("PostToolUse", "c1"),
        sdk.UserMessage(
            content=[sdk.ToolResultBlock(tool_use_id="c1", content="ok")],
            parent_tool_use_id="agent",
        ),
        clock.at(11),
        _says(sdk, "child2", chain="agent"),
        # A later call of the chain is not timed from the start again.
        clock.at(15),
        _says(sdk, "child3", chain="agent"),
        _turn_result(sdk),
    )
    if sent:
        assert "agent" in [t["tool_use_id"] for t in _tools(queue)][:1]
    latencies = _latencies(queue)
    assert (latencies["child1"], latencies["child2"], latencies["child3"]) == (5000, 3000, None)


# -- the end of a turn -----------------------------------------------------


def _priced(cost: float, basis: str = "list", **fields: Any) -> dict[str, Any]:
    return {
        "total_cost_usd": cost,
        "model_usage": {MAIN: {**_totals(0, 0), "costBasis": basis}},
        **fields,
    }


def test_each_result_ends_a_turn_with_its_own_shares(play: Any) -> None:
    sdk, run = play
    denied = [{"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "SECRET"}}]
    second = [*denied, {"tool_name": "Bash", "tool_use_id": "t2", "tool_input": {}}]
    queue = run(
        _says(sdk, "m1"),
        _turn_result(
            sdk,
            denials=denied,
            num_turns=3,
            duration_ms=900,
            duration_api_ms=700,
            stop_reason="end_turn",
            terminal_reason="completed",
            result="SECRET words",
            **_priced(0.0107),
        ),
        _says(sdk, "m2"),
        _turn_result(
            sdk,
            denials=second,
            subtype="error_max_turns",
            is_error=True,
            errors=["SECRET"],
            duration_ms=50,
            duration_api_ms=745,
            **_priced(0.0109),
        ),
        capture_prompts=False,
    )
    first, last = _turns(queue)
    assert first["signal_data"] == {
        "outcome": "success",
        "is_error": False,
        "terminal_reason": "completed",
        "stop_reason": "end_turn",
        "model_turns": 3,
        "duration_ms": 900,
        "duration_api_ms": 700,
        "permission_denials": 1,
        "cost_reported": 0.0107,
        "cost_source": "agent",
        "cost_basis": "list",
    }
    assert last["signal_data"] == {
        "outcome": "error_max_turns",
        "is_error": True,
        "model_turns": 1,
        "duration_ms": 50,
        "duration_api_ms": 45,
        "permission_denials": 1,
        "cost_reported": 0.0002,
        "cost_source": "agent",
        "cost_basis": "list",
    }
    assert first["model"] == MAIN
    assert (first["has_content"], first["content"]) == (False, None)
    assert "SECRET" not in repr(queue.events)
    assert not any("cost_reported" in e for e in queue.events), "no event of its own has a cost"
    assert "llm_error" not in [e["event_type"] for e in queue.events]


@pytest.mark.parametrize(
    ("source", "env", "metered"),
    [
        ("none", {}, False),
        ("user", {"FLIGHTDECK_BILLING_MODE": "local"}, False),
        ("user", {}, True),
    ],
)
def test_only_a_metered_run_reports_a_cost(
    patched: Any, source: str, env: dict[str, str], metered: bool
) -> None:
    sdk, _ = patched
    session, queue = _session()
    run = sdk_mod.SdkRun(session, env=env)
    run.on_message(_messages(sdk, api_key_source=source)[0])
    run.on_message(_turn_result(sdk, **_priced(0.5)))
    (turn,) = _turns(queue)
    assert {k for k in turn["signal_data"] if k.startswith("cost")} == (
        {"cost_reported", "cost_source", "cost_basis"} if metered else set()
    )


def test_a_resumed_runs_first_turn_has_no_share_of_the_totals(play: Any) -> None:
    sdk, run = play
    queue = run(
        _turn_result(sdk, duration_api_ms=9000, **_priced(4.0)),
        _turn_result(sdk, duration_api_ms=9100, **_priced(4.5)),
        options=sdk.ClaudeAgentOptions(resume=SDK_SESSION),
    )
    shares = [
        (t["signal_data"].get("cost_reported"), t["signal_data"].get("duration_api_ms"))
        for t in _turns(queue)
    ]
    assert shares == [(None, None), (0.5, 100)]


@pytest.mark.parametrize(
    ("fields", "sent"),
    [
        ({}, False),
        ({"is_error": True}, True),
        ({"total_cost_usd": 0.01}, True),
        ({"denials": [{"tool_name": "Bash", "tool_use_id": "t1"}]}, True),
        ({"model_usage": {MAIN: _totals(9, 9)}}, True),
        ({"num_turns": 1}, True),
    ],
)
def test_a_result_in_which_nothing_happened_ends_no_turn(
    play: Any, fields: dict[str, Any], sent: bool
) -> None:
    sdk, run = play
    assert bool(_turns(run(_turn_result(sdk, **{"num_turns": 0, **fields})))) is sent


@pytest.mark.parametrize("stopped", [True, False])
def test_a_turn_flightdeck_stopped_is_interrupted(play: Any, stopped: bool) -> None:
    sdk, run = play

    async def stop(options: Any) -> None:
        if stopped:
            assert sdk_mod.route_directive(SDK_SESSION, _directive("shutdown"))

    queue = run(stop, _says(sdk, "m1"), _turn_result(sdk, terminal_reason="hook_stopped"))
    (turn,) = _turns(queue)
    assert turn["signal_data"]["outcome"] == ("interrupted" if stopped else "success")
    assert turn["signal_data"]["terminal_reason"] == "hook_stopped"


def test_a_compaction_is_a_signal_and_starts_the_next_calls_clock(
    play: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, run = play
    clock = _Clock(monkeypatch)
    boundary = {"compact_metadata": {"trigger": "auto", "pre_tokens": 150_000, "post_tokens": 9}}
    queue = run(
        clock.at(5),
        sdk.SystemMessage(subtype="compact_boundary", data=boundary),
        clock.at(7),
        _says(sdk, "m1"),
        sdk.SystemMessage(subtype="compact_boundary", data={}),
        _turn_result(sdk),
    )
    first, bare = _signals(queue)
    assert first["signal"] == bare["signal"] == "context_compacted"
    assert first["signal_data"] == {"trigger": "auto", "context_tokens": 150_000}
    assert bare["signal_data"] == {}
    assert (first["model"], first["has_content"]) == (None, False)
    assert _latencies(queue)["m1"] == 2000


def _api_failure(sdk: Any, error: str | None, status: int | None, text: str) -> list[Any]:
    """How the stream ends a turn on a failed model call."""
    note = _assistant(sdk, str(uuid.uuid4()), text, model="<synthetic>")
    note.error = error
    return [
        note,
        _turn_result(
            sdk,
            is_error=True,
            terminal_reason="api_error" if status else "blocking_limit",
            api_error_status=status,
            result=text,
        ),
    ]


@pytest.mark.parametrize("capture", [True, False])
def test_a_turn_a_failed_call_ended_has_an_llm_error(play: Any, capture: bool) -> None:
    sdk, run = play
    init = _messages(sdk)[0]
    init.data["model"] = "claude-asked-for"
    queue = run(
        _says(sdk, "m1"),
        _turn_result(sdk),
        init,
        *_api_failure(sdk, "model_not_found", 404, "SECRET\n" + "x" * 300),
        capture_prompts=capture,
    )
    kinds = [e["event_type"] for e in queue.events]
    assert kinds[-3:] == ["llm_error", "session_signal", "session_end"]
    (error,) = [e for e in queue.events if e["event_type"] == "llm_error"]
    assert error["terminal"] is True
    assert error["model"] == "claude-asked-for"
    assert (error["has_content"], error["tokens_total"]) == (False, None)
    text = f": SECRET {'x' * 190}..." if capture else ""
    assert error["error"] == {
        "error_type": "not_found",
        "provider": "anthropic",
        "http_status": 404,
        "provider_error_code": "model_not_found",
        "error_message": f"Claude Code API error: model_not_found{text}",
        "request_id": None,
        "retry_after": None,
        "is_retryable": False,
    }
    turn = _turns(queue)[-1]
    assert turn["model"] == MAIN, "the session goes back to the model that answered"
    assert (turn["signal_data"]["outcome"], turn["signal_data"]["api_error_status"]) == (
        "success",
        404,
    )
    assert ("SECRET" in repr(queue.events)) is capture


def test_a_prompt_over_the_window_is_an_error_without_a_status(play: Any) -> None:
    sdk, run = play
    queue = run(*_api_failure(sdk, "invalid_request", None, "Prompt is too long"))
    (error,) = [e["error"] for e in queue.events if e["event_type"] == "llm_error"]
    assert (error["error_type"], error["http_status"]) == ("context_overflow", None)


def test_a_call_that_failed_and_was_answered_after_all_is_no_error(play: Any) -> None:
    """Nor does it count against the next turn, or a sub-agent's failure
    against the run's."""
    sdk, run = play
    failed, _ = _api_failure(sdk, "server_error", 529, "overloaded")
    childs, _ = _api_failure(sdk, "rate_limit", 429, "slow down")
    childs.parent_tool_use_id = "agent"
    queue = run(
        failed,
        _says(sdk, "m1"),
        childs,
        _turn_result(sdk, subtype="error_max_turns", is_error=True),
        *_api_failure(sdk, "server_error", 529, "overloaded"),
        _turn_result(sdk, subtype="error_max_turns", is_error=True),
    )
    errors = [e for e in queue.events if e["event_type"] == "llm_error"]
    assert [e["error"]["error_type"] for e in errors] == ["overloaded"]


def test_a_failure_before_a_client_connects_again_is_not_the_next_sessions(play: Any) -> None:
    sdk, run = play
    failed, _ = _api_failure(sdk, "server_error", 529, "overloaded")
    init = _messages(sdk)[0]
    init.data["session_id"] = "8e7b5d2f-3c40-4b6c-8d9e-1f2a3b4c5d6e"
    queue = run(
        failed,
        init,
        _turn_result(sdk, session_id=init.data["session_id"], is_error=True),
    )
    assert "llm_error" not in [e["event_type"] for e in queue.events]


def test_a_new_sessions_first_turn_never_names_the_model_of_the_one_before(play: Any) -> None:
    """The turn's end sets the session's model, and no call has yet."""
    sdk, run = play
    init = _messages(sdk)[0]
    init.data.update(session_id="8e7b5d2f-3c40-4b6c-8d9e-1f2a3b4c5d6e", model="claude-new-model")
    failed, result = _api_failure(sdk, "server_error", 529, "overloaded")
    result.session_id = init.data["session_id"]
    queue = run(_says(sdk, "m1"), _turn_result(sdk), init, failed, result)
    assert [t["model"] for t in _turns(queue)] == [MAIN, "claude-new-model"]
    (error,) = [e for e in queue.events if e["event_type"] == "llm_error"]
    assert error["model"] == "claude-new-model"


def test_an_end_of_a_turn_fits_the_servers_bound(play: Any) -> None:
    sdk, run = play
    queue = run(_turn_result(sdk, stop_reason="é" * 200, terminal_reason=""))
    data = _turns(queue)[0]["signal_data"]
    assert data["stop_reason"] == "é" * 128
    assert "terminal_reason" not in data
