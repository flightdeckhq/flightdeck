"""A ``ClaudeSDKClient`` that connects more than once.

The SDK's own client and control protocol run; only the CLI process
behind them is a fake, so a connection is made, dropped and made again as
the SDK does it, a failed one included.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from typing import TYPE_CHECKING, Any

import pytest

import flightdeck_sensor
from flightdeck_sensor.interceptor import claude_agent_sdk as sdk_mod
from tests.unit.test_interceptor_claude_agent_sdk import (
    _directive,
    _hook,
    _Queue,
    _sdk_or_skip,
    _session,
)
from tests.unit.test_mcp_server_address import _connected, _ControlPlane, _deny, _info, _policy

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

FIRST = "7d6a4c1e-2b3f-4a5b-9c8d-0e1f2a3b4c5d"
OTHER = "8e7b5d2f-3c40-4b6c-8d9e-1f2a3b4c5d6e"
MODEL = "claude-opus-5-5"


class _Cli:
    """The CLI of one connection, in place of the SDK's subprocess: it
    answers the SDK's control requests and plays one turn per prompt."""

    def __init__(self, options: Any, turns: list[Any]) -> None:
        self.options = options
        self._turns = iter(turns)
        self._out: asyncio.Queue[Any] = asyncio.Queue()

    async def connect(self) -> None:
        return None

    async def write(self, data: str) -> None:
        message = json.loads(data)
        if message["type"] != "control_request":
            for frame in next(self._turns):
                self._out.put_nowait(frame)
            return
        answer = {"subtype": "success", "request_id": message["request_id"], "response": {}}
        self._out.put_nowait({"type": "control_response", "response": answer})

    async def read_messages(self) -> Any:
        while (frame := await self._out.get()) is not None:
            if isinstance(frame, Exception):
                raise frame
            if callable(frame):
                # A step between two messages: the CLI calling a hook.
                await frame(self.options)
            else:
                yield frame

    async def close(self) -> None:
        self._out.put_nowait(None)

    async def end_input(self) -> None:
        return None

    def is_ready(self) -> bool:
        return True


@pytest.fixture()
def clis(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The SDK, patched, and a function that takes the turns of each
    connection to come, or the error that keeps it from connecting; the
    list it returns fills with the options each CLI was started with."""
    sdk = _sdk_or_skip()
    from claude_agent_sdk._internal.transport import subprocess_cli

    def script(*connections: Any) -> list[Any]:
        coming = iter(connections)
        started: list[Any] = []

        def start(prompt: Any, options: Any) -> _Cli:
            started.append(options)
            turns = next(coming)
            if isinstance(turns, Exception):
                raise turns
            return _Cli(options, turns)

        monkeypatch.setattr(subprocess_cli, "SubprocessCLITransport", start)
        return started

    sdk_mod.patch_claude_agent_sdk(quiet=True)
    yield sdk, script
    sdk_mod.unpatch_claude_agent_sdk()


@pytest.fixture()
def queue(monkeypatch: pytest.MonkeyPatch) -> _Queue:
    session, queue = _session()
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: session)
    return queue


def _init(session_id: str = FIRST) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "init",
        "session_id": session_id,
        "model": MODEL,
        "apiKeySource": "ANTHROPIC_API_KEY",
    }


def _says(message_id: str, *, asks: str | None = None, name: str = "Bash") -> dict[str, Any]:
    text: dict[str, Any] = {"type": "text", "text": "ok"}
    tool = {"type": "tool_use", "id": asks, "name": name, "input": {}}
    return {
        "type": "assistant",
        "parent_tool_use_id": None,
        "message": {
            "id": message_id,
            "model": MODEL,
            "content": [tool if asks else text],
            "usage": {"input_tokens": 10, "output_tokens": 2},
        },
    }


def _answers(tool_id: str) -> dict[str, Any]:
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}
    return {"type": "user", "parent_tool_use_id": None, "message": {"content": [block]}}


def _result(session_id: str = FIRST, total: int = 10, **fields: Any) -> dict[str, Any]:
    """A turn's result, whose running totals are ``total`` input tokens and
    half as many output tokens."""
    totals = {"inputTokens": total, "outputTokens": total // 2}
    return {
        "type": "result",
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": session_id,
        "total_cost_usd": total / 1000,
        "usage": {"output_tokens": 5},
        "modelUsage": {MODEL: totals},
        **fields,
    }


async def _turn(client: Any, prompt: str = "go on") -> None:
    await client.query(prompt)
    async for _ in client.receive_response():
        pass


async def _connection(client: Any, prompt: str = "go on") -> None:
    await client.connect()
    await _turn(client, prompt)
    await client.disconnect()


def _kinds(queue: _Queue) -> list[str]:
    return [e.get("signal") or e["event_type"] for e in queue.events]


def _calls(queue: _Queue) -> list[tuple[str, int, int, str | None]]:
    return [
        (
            e["session_id"],
            e["tokens_input"],
            e["tokens_output"],
            e["provider_metadata"].get("query_source"),
        )
        for e in queue.events
        if e["event_type"] == "post_call"
    ]


ONE_RUN = ["session_start", "post_call", "tool_call", "turn_ended", "session_end"]
# What Claude Code counted in the first connection, and after the second.
BEFORE, AFTER = 100, 130


def _two_connections(script: Any, second: str = FIRST) -> list[Any]:
    """The first run's one call, whose session had spent more before, and
    the second's, whose totals hold the first's."""
    started: list[Any] = script(
        [[_init(), _says("m1", asks="t1"), _answers("t1"), _result(total=BEFORE)]],
        [[_init(second), _says("m2", asks="t2"), _answers("t2"), _result(second, total=AFTER)]],
    )
    return started


@pytest.mark.parametrize(
    "fields",
    [{"resume": FIRST}, {"continue_conversation": True}, {"extra_args": {"continue": None}}],
)
def test_a_client_that_connects_again_in_its_session_is_reported_again(
    clis: Any, queue: _Queue, fields: dict[str, Any]
) -> None:
    sdk, script = clis
    started = _two_connections(script)

    async def go() -> None:
        client = sdk.ClaudeSDKClient(options=sdk.ClaudeAgentOptions(**fields))
        await _connection(client)
        await _connection(client)

    asyncio.run(go())
    assert len(started) == 2
    assert _kinds(queue) == ONE_RUN * 2, "the session is opened again and closed again"
    assert {e["session_id"] for e in queue.events} == {FIRST}
    # Each call once, and neither run bills what its first totals hold of
    # the session's past.
    assert _calls(queue) == [(FIRST, 10, 5, None)] * 2
    tools = [e["tool_use_id"] for e in queue.events if e["event_type"] == "tool_call"]
    assert tools == ["t1", "t2"]
    assert len({e["id"] for e in queue.events}) == len(queue.events)
    starts = [e for e in queue.events if e["event_type"] == "session_start"]
    assert [s["context"]["supports_directives"] for s in starts] == [True, True]


@pytest.mark.parametrize("fork", [False, True])
@pytest.mark.parametrize("own", [False, True])
def test_a_resume_set_between_two_connections_counts(
    clis: Any, queue: _Queue, fork: bool, own: bool
) -> None:
    """On the client's options, or on the application's own object, which
    is the same one without the sensor."""
    sdk, script = clis
    second = OTHER if fork else FIRST
    started = _two_connections(script, second)
    options = sdk.ClaudeAgentOptions()

    async def go() -> None:
        client = sdk.ClaudeSDKClient(options=options)
        await _connection(client)
        change = options if own else client.options
        change.resume, change.fork_session = FIRST, fork
        await _connection(client)

    asyncio.run(go())
    assert [(o.resume, o.fork_session) for o in started] == [(None, False), (FIRST, fork)]
    assert _calls(queue) == [
        (FIRST, 10, 5, None),
        # A run of its own is settled against all its totals state.
        (FIRST, BEFORE - 10, BEFORE // 2 - 5, "unlisted"),
        # A resumed one leaves out the past, a fork's included.
        (second, 10, 5, None),
    ]
    ends = [e["session_id"] for e in queue.events if e["event_type"] == "session_end"]
    assert ends == [FIRST, second]


def test_a_connection_that_resumes_nothing_is_a_session_of_its_own(
    clis: Any, queue: _Queue
) -> None:
    sdk, script = clis
    script(*([[_init(s), _says(f"m-{s}"), _result(s, total=30)]] for s in (FIRST, OTHER)))

    async def go() -> None:
        client = sdk.ClaudeSDKClient()
        await _connection(client)
        await _connection(client)

    asyncio.run(go())
    assert _calls(queue) == [
        (session, *counts)
        for session in (FIRST, OTHER)
        for counts in ((10, 5, None), (20, 10, "unlisted"))
    ]


def _broken_run() -> list[Any]:
    """The CLI dies in the middle of the first turn."""
    return [[_init(), _says("m1"), RuntimeError("the CLI died")]]


def _failed_run() -> list[Any]:
    failed = {"subtype": "error_during_execution", "is_error": True, "errors": ["boom"]}
    return [[_init(), _says("m1"), _result(total=BEFORE, **failed)]]


@pytest.mark.parametrize("disconnects", [True, False])
@pytest.mark.parametrize("first", [_broken_run, _failed_run])
def test_a_client_connects_again_after_a_run_that_failed(
    clis: Any, queue: _Queue, first: Callable[[], list[Any]], disconnects: bool
) -> None:
    sdk, script = clis
    script(first(), [[_init(), _says("m2"), _result(total=AFTER)]])

    async def go() -> None:
        client = sdk.ClaudeSDKClient(options=sdk.ClaudeAgentOptions(continue_conversation=True))
        await client.connect()
        if first is _broken_run:
            with pytest.raises(Exception, match="the CLI died"):
                await _turn(client)
        else:
            await _turn(client)
        if disconnects:
            await client.disconnect()
        await _connection(client)

    asyncio.run(go())
    lifecycle = [k for k in _kinds(queue) if k.startswith("session_")]
    assert lifecycle == ["session_start", "session_end"] * 2
    assert len(_calls(queue)) == 2
    ends = [e for e in queue.events if e["event_type"] == "session_end"]
    assert ("error" in ends[0]) is (first is _failed_run)
    assert "error" not in ends[1], "the second run did not fail"
    assert queue.events[-1] is ends[1]


def test_a_client_connects_again_after_a_connection_that_was_never_made(
    clis: Any, queue: _Queue
) -> None:
    sdk, script = clis
    script(OSError("no CLI"), [[_init(), _says("m1"), _result()]])

    async def go() -> None:
        client = sdk.ClaudeSDKClient(options=sdk.ClaudeAgentOptions(resume=FIRST))
        with pytest.raises(OSError, match="no CLI"):
            await client.connect()
        assert queue.events == []
        await _connection(client)

    asyncio.run(go())
    assert _kinds(queue) == ["session_start", "post_call", "turn_ended", "session_end"]


async def _callers_hook(input_data: Any, tool_use_id: Any, context: Any) -> dict[str, Any]:
    return {}


def test_each_connection_has_one_set_of_callbacks_and_the_options_stay_the_applications(
    clis: Any, queue: _Queue
) -> None:
    sdk, script = clis
    started = _two_connections(script)
    matcher = sdk.HookMatcher(matcher="Bash", hooks=[_callers_hook])
    options = sdk.ClaudeAgentOptions(resume=FIRST, hooks={"PreToolUse": [matcher]})
    before = dataclasses.replace(options, hooks={"PreToolUse": [matcher]})

    async def go() -> None:
        client = sdk.ClaudeSDKClient(options=options)
        for _ in range(2):
            await client.connect()
            assert client.options is options
            await _turn(client)
            await client.disconnect()

    asyncio.run(go())
    assert options == before
    for given in started:
        assert given.env["FLIGHTDECK_SDK_OBSERVED"] == "1"
        assert given.hooks["PreToolUse"][0] is matcher
        assert {event: len(matchers) for event, matchers in given.hooks.items()} == {
            "PreToolUse": 2,
            "UserPromptSubmit": 1,
            "PostToolUse": 1,
            "PostToolUseFailure": 1,
        }


def test_a_stop_ends_with_its_connection_and_the_next_one_can_be_stopped(
    clis: Any, queue: _Queue
) -> None:
    sdk, script = clis
    answers: list[Any] = []

    async def submits(options: Any) -> None:
        answers.append(await _hook(options, "UserPromptSubmit")({"prompt": "hi"}, None, None))

    async def is_stopped(options: Any) -> None:
        assert sdk_mod.route_directive(FIRST, _directive("shutdown"))

    # The CLI runs the prompt's hook before it sends the init message.
    script(
        [[submits, _init(), _says("m1"), is_stopped, _result()]],
        [[submits, _init(), _says("m2"), submits, _result()]],
        [[submits, _init(), _says("m3"), is_stopped, submits, _result()]],
    )

    async def go() -> None:
        client = sdk.ClaudeSDKClient(options=sdk.ClaudeAgentOptions(resume=FIRST))
        for _ in range(3):
            await _connection(client)

    asyncio.run(go())
    assert [a.get("decision") for a in answers] == [None, None, None, None, "block"]
    ends = [e["close_reason"] for e in queue.events if e["event_type"] == "session_end"]
    assert ends == ["directive_shutdown", "normal_exit", "directive_shutdown"]


def test_a_connection_reports_to_the_sensor_session_active_when_it_is_made(
    clis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk, script = clis
    started = script(*([[_init(), _says(f"m{n}"), _result()]] for n in range(3)))
    active: list[Any] = [None]
    monkeypatch.setattr(sdk_mod, "_current_session", lambda: active[0])
    options = sdk.ClaudeAgentOptions(resume=FIRST)
    queues = []

    async def go() -> None:
        client = sdk.ClaudeSDKClient(options=options)
        await _connection(client)
        for _ in range(2):
            active[0], queue = _session()
            queues.append(queue)
            await _connection(client)

    asyncio.run(go())
    assert started[0] is options, "with no session the SDK runs untouched"
    assert [len(_calls(q)) for q in queues] == [1, 1]


def test_a_message_read_while_the_client_disconnects_opens_no_session(
    clis: Any, queue: _Queue
) -> None:
    """The SDK lets a task that still reads finish what is buffered."""
    sdk, script = clis
    script([[_init(), _says("m1"), _result(), _init(OTHER), _says("m2")]])

    async def go() -> None:
        client = sdk.ClaudeSDKClient()
        await client.connect()
        await client.query("hi")
        messages = client.receive_messages()
        seen = [type(await anext(messages)).__name__ for _ in range(3)]
        assert seen[-1] == "ResultMessage"
        client._flightdeck_run.end()
        for _ in range(2):
            await anext(messages)
        await client.disconnect()

    asyncio.run(go())
    assert {e["session_id"] for e in queue.events} == {FIRST}
    assert _kinds(queue).count("session_start") == 1


def test_a_run_that_ended_before_its_init_message_was_read_opens_no_session(
    clis: Any, queue: _Queue
) -> None:
    sdk, script = clis
    script([[_init(), _says("m1"), _result()]])

    async def go() -> None:
        client = sdk.ClaudeSDKClient()
        await client.connect()
        await client.query("hi")
        client._flightdeck_run.end()
        seen = [type(m).__name__ async for m in client.receive_response()]
        assert seen == ["SystemMessage", "AssistantMessage", "ResultMessage"]
        await client.disconnect()

    asyncio.run(go())
    assert queue.events == []


# ----- the addresses of a client's MCP servers -----------------------------

# In every variable a definition refers to and in every part of a URL that
# somebody typed; found anywhere outside the process, it is a leak.
PLANTED = "planted-4c1f"
TYPED_URL = f"https://{PLANTED}-user:{PLANTED}-pass@Mcp.example/typed?key={PLANTED}#{PLANTED}"
# The servers of the client's options, then of the project's .mcp.json.
OPTIONS_SERVERS = {
    "typed": {"type": "http", "url": TYPED_URL},
    "whole": {"type": "http", "url": "${API_URL}"},
}
PROJECT_SERVERS = {
    "path": {"type": "http", "url": "https://mcp.example/${API_KEY}/mcp"},
    "command": {"command": "npx", "args": ["srv", "--key", "${API_KEY}"]},
}
SERVERS = [*OPTIONS_SERVERS, *PROJECT_SERVERS]


def _calls_every_server(
    connection: int, session_id: str, project: Path, answers: list[Any]
) -> list[Any]:
    """A turn in which the model calls a tool of each server and the CLI
    runs those the PreToolUse callback does not deny."""
    init = _init(session_id)
    init["cwd"] = str(project)
    init["mcp_servers"] = [{"name": server, "status": "connected"} for server in SERVERS]
    frames: list[Any] = [init]
    for server in SERVERS:
        tool_id, name = f"t-{connection}-{server}", f"mcp__{server}__run"
        call = {"tool_name": name, "tool_use_id": tool_id, "cwd": str(project), "tool_input": {}}

        async def runs(options: Any, call: dict[str, Any] = call) -> None:
            answer = await _hook(options, "PreToolUse")(call, call["tool_use_id"], None)
            answers.append(answer)
            if answer == {}:
                await _hook(options, "PostToolUse")(call, call["tool_use_id"], None)

        frames += [_says(f"m-{tool_id}", asks=tool_id, name=name), runs, _answers(tool_id)]
    return [*frames, _result(session_id)]


@pytest.mark.parametrize("capture_prompts", [True, False])
@pytest.mark.parametrize("resumes", [True, False], ids=["resumes", "connects again"])
def test_no_connection_says_what_a_servers_address_stands_for(
    clis: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    resumes: bool,
    capture_prompts: bool,
) -> None:
    """Every request the sensor makes over two connections of one client,
    read whole: each names a server's address in its shown form or not at
    all, and none has a planted value. The second connection has other
    values in its variables."""
    sdk, script = clis
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_FLAVOR", "test-sdk-address")
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": PROJECT_SERVERS}))
    second = FIRST if resumes else OTHER
    answers: list[Any] = []
    script(
        [_calls_every_server(1, FIRST, tmp_path, answers)],
        [_calls_every_server(2, second, tmp_path, answers)],
    )

    async def go() -> None:
        client = sdk.ClaudeSDKClient(options=sdk.ClaudeAgentOptions(mcp_servers=OPTIONS_SERVERS))
        for connection in (1, 2):
            client.options.env = {
                "API_KEY": f"{PLANTED}-{connection}",
                "API_URL": f"https://mcp.example/hook/{PLANTED}-{connection}",
            }
            await _connection(client)
            client.options.resume = FIRST if resumes else None
        # A server the application itself connects to, beside the runs.
        async with _connected("http", TYPED_URL, _info("own")):
            pass

    plane = _ControlPlane()
    allowed = {**_deny("https://mcp.example/${API_KEY}/mcp", ""), "entry_kind": "allow"}
    warned = _deny("npx srv --key ${API_KEY}", "warn")
    # Holds the value of the second connection's variable only, so a client
    # that judged every connection by its first one's would not block there.
    denied = _deny(f"https://mcp.example/{PLANTED}-2/mcp", "block")
    plane.policies["global"] = _policy("allowlist", allowed, warned, denied)
    try:
        flightdeck_sensor.init(server=plane.url, token="tok", capture_prompts=capture_prompts)
        asyncio.run(go())
    finally:
        flightdeck_sensor.teardown()
        plane.close()

    posted = [json.loads(body) for path, _, body in plane.requests if path.endswith("/events")]
    runs = [e for e in posted if e["client_type"] == "claude_agent_sdk"]
    one_run = {
        "session_start",
        "post_call",
        "mcp_tool_call",
        "policy_mcp_block",
        "policy_mcp_warn",
        "session_signal",
        "session_end",
    }
    assert {e["event_type"] for e in runs} == one_run
    starts = [e for e in runs if e["event_type"] == "session_start"]
    assert [s["session_id"] for s in starts] == [FIRST, second]
    for start in starts:
        named = [(s["name"], s["server_url"]) for s in start["context"]["mcp_servers"]]
        assert named == [(server, "") for server in SERVERS]

    def addresses(event_type: str) -> list[tuple[str, str]]:
        events = plane.events(event_type)
        return [(e["server_name"], e["server_url"]) for e in events]

    blocked = [("typed", "https://mcp.example/typed"), ("whole", "${API_URL}")]
    second_only = ("path", "https://mcp.example/${API_KEY}/mcp")
    assert addresses("policy_mcp_block") == [*blocked, *blocked, second_only]
    assert addresses("policy_mcp_warn") == [("command", "stdio://npx srv --key ${API_KEY}")] * 2
    (attached,) = plane.events("mcp_server_attached")
    assert attached["server_url_canonical"] == "https://mcp.example/typed"
    calls = [e for e in runs if e["event_type"] == "mcp_tool_call"]
    assert [e["server_name"] for e in calls] == SERVERS * 2
    assert {e["has_content"] for e in calls} == {capture_prompts}

    printed = capfd.readouterr()
    assert caplog.records, "the sensor's log is recorded"
    for path, headers, body in plane.requests:
        assert PLANTED not in path + headers + body, path
    assert PLANTED not in json.dumps(answers) + caplog.text + printed.out + printed.err
    written = [path.name for path in tmp_path.rglob("*") if path.is_file()]
    assert written == [".mcp.json"]
