"""How a tool a CrewAI agent ran ended, on its ``tool_call``.

Real crews on CrewAI's own OpenAI provider, with the chat completions
endpoint mocked by respx, so the calls, their ids and the events are the
ones an application gets. No request leaves the process.

CrewAI is imported in the tests: importing it at module load would put it
in ``sys.modules`` for the framework-attribution tests collected after this
module.
"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

import flightdeck_sensor
from flightdeck_sensor.core import tool_runs
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import EventType, SensorConfig
from flightdeck_sensor.interceptor import crewai as _crewai_mod
from flightdeck_sensor.interceptor import crewai_tools
from flightdeck_sensor.interceptor._replaced import is_replaced
from flightdeck_sensor.transport.client import ControlPlaneClient

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

ROOT = "11111111-1111-4111-8111-111111111111"
MODEL = "gpt-4o-mini"
BASE_URL = "https://api.openai.com/v1"
SECRET = "sesame"
# An in-process wait on a crew's worker thread.
THREAD_WAIT_SECS = 10.0

_BOTH_WAYS = pytest.mark.parametrize("is_async", [False, True], ids=["kickoff", "akickoff"])


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(tool_runs, "time", clock)
    return clock


def _session(*, capture_prompts: bool = True) -> Session:
    config = SensorConfig(
        server="http://localhost:9999",
        token="tok",
        agent_id="33333333-3333-3333-3333-333333333333",
        agent_name="parent-crewai",
        user_name="tester",
        hostname="host1",
        client_type="flightdeck_sensor",
        agent_flavor="playground-test",
        agent_type="production",
        session_id=ROOT,
        capture_prompts=capture_prompts,
        quiet=True,
    )
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.return_value = (None, False)
    session = Session(config=config, client=client, event_queue=MagicMock())
    session.policy = PolicyCache(token_limit=None, block_at_pct=100)
    return session


@pytest.fixture
def session(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Session]:
    from flightdeck_sensor.interceptor.openai import patch_openai_classes, unpatch_openai_classes

    # CrewAI's own tracing and its store stay out of the test. Its telemetry
    # is off for the whole run (tests/conftest.py).
    monkeypatch.setenv("CREWAI_TRACING_ENABLED", "false")
    monkeypatch.setenv("CREWAI_STORAGE_DIR", str(tmp_path))
    if not _crewai_mod._ensure_imported():
        pytest.skip("crewai not installed")
    session = _session(capture_prompts=getattr(request, "param", True))
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    patch_openai_classes(quiet=True)
    _crewai_mod.patch_crewai_classes(quiet=True)
    try:
        yield session
    finally:
        _crewai_mod.unpatch_crewai_classes()
        unpatch_openai_classes()


@pytest.fixture
def chat() -> Iterator[Any]:
    """Answers the chat completions endpoint with what ``chat.says`` was
    given, in order."""
    respx = pytest.importorskip("respx")
    import httpx

    replies: list[dict[str, Any]] = []

    def respond(_request: Any) -> Any:
        message = replies.pop(0)
        finish = "tool_calls" if message.get("tool_calls") else "stop"
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": MODEL,
                "choices": [{"index": 0, "finish_reason": finish, "message": message}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
        )

    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.post("/chat/completions").mock(side_effect=respond)
        # CrewAI asks how long a prompt is before it sends it, and would
        # retry, and wait, for an answer.
        router.post("/responses/input_tokens").mock(
            return_value=httpx.Response(
                200, json={"object": "response.input_tokens", "input_tokens": 5}
            )
        )
        router.says = lambda *messages: replies.extend(messages)
        yield router


def _asks(*calls: tuple[str, str], arguments: str = "{}") -> dict[str, Any]:
    """An assistant message asking for tools, each an (id, name)."""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": tool_id, "type": "function", "function": {"name": name, "arguments": arguments}}
            for tool_id, name in calls
        ],
    }


def _answers(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _tool(name: str, body: Any, *, is_async: bool = False) -> Any:
    from crewai.tools import tool

    if is_async:

        async def run() -> Any:
            """A tool."""
            return body()
    else:

        def run() -> Any:
            """A tool."""
            return body()

    return tool(name)(run)


def _raises(error: BaseException) -> Any:
    def body() -> Any:
        raise error

    return body


def _agent(role: str, tools: list[Any], **kwargs: Any) -> Any:
    from crewai import LLM, Agent

    return Agent(
        role=role,
        goal="Answer.",
        backstory="A clerk.",
        tools=tools,
        llm=LLM(model=f"openai/{MODEL}", api_key="sk-test"),
        verbose=False,
        **kwargs,
    )


def _crew(*agents: Any, **kwargs: Any) -> Any:
    from crewai import Crew, Task

    task = Task(description="Do it.", expected_output="A word.", agent=agents[0])
    return Crew(agents=list(agents), tasks=[task], verbose=False, **kwargs)


def _run(*agents: Any, is_async: bool = False) -> str:
    crew = _crew(*agents)
    return str(asyncio.run(crew.akickoff()) if is_async else crew.kickoff())


def _sent(session: Session, event_type: str | None = None) -> list[dict[str, Any]]:
    queue = session.event_queue
    assert isinstance(queue, MagicMock)
    return [
        c.args[0]
        for c in queue.enqueue.call_args_list
        if event_type is None or c.args[0]["event_type"] == event_type
    ]


def _tool_calls(session: Session) -> list[dict[str, Any]]:
    return _sent(session, "tool_call")


def test_crewais_own_telemetry_never_starts() -> None:
    """CrewAI sets its exporter up once in a process, when it is imported, by
    what the environment says then (see ``tests/conftest.py``)."""
    telemetry = pytest.importorskip("crewai.telemetry")
    assert telemetry.Telemetry().ready is False


@_BOTH_WAYS
@pytest.mark.parametrize("async_tool", [False, True], ids=["sync_tool", "async_tool"])
def test_a_tools_call_says_how_long_it_ran(
    session: Session, chat: Any, clock: _Clock, is_async: bool, async_tool: bool
) -> None:
    def slow() -> str:
        clock.now += 30.5
        return "done"

    tools = [
        _tool("quick", lambda: "here", is_async=async_tool),
        _tool("slow", slow, is_async=async_tool),
    ]
    chat.says(_asks(("c1", "quick")), _asks(("c2", "slow")), _answers("ok"))
    assert _run(_agent("clerk", tools), is_async=is_async) == "ok"

    quick, slow_call = _tool_calls(session)
    assert quick["tool_name"] == "quick"
    assert quick["duration_ms"] == quick["latency_ms"] == 0
    assert quick["content"]["tool_output"] == "here"
    assert slow_call["tool_name"] == "slow"
    assert slow_call["duration_ms"] == slow_call["latency_ms"] == 30_500
    assert slow_call["content"]["tool_output"] == "done"
    for call, post in zip((quick, slow_call), _sent(session, "post_call"), strict=False):
        assert "error" not in call
        assert call["session_id"] == ROOT
        assert call["originating_event_id"] == post["id"]


@_BOTH_WAYS
def test_parallel_tools_end_each_on_its_own(session: Session, chat: Any, is_async: bool) -> None:
    """CrewAI runs the calls of one response on threads, and gives the model
    the text of what a tool raised."""
    tools = [
        _tool("lookup", lambda: "found"),
        _tool("broken", _raises(LookupError(f"no row for {SECRET}"))),
    ]
    chat.says(_asks(("c1", "lookup"), ("c2", "broken")), _answers("ok"))
    assert _run(_agent("clerk", tools), is_async=is_async) == "ok"

    calls = {c["tool_name"]: c for c in _tool_calls(session)}
    assert set(calls) == {"lookup", "broken"}
    assert len(_tool_calls(session)) == 2
    assert "error" not in calls["lookup"]
    assert calls["broken"]["error"] == {
        "error_type": "other",
        "error_class": "LookupError",
        "message": f"no row for {SECRET}",
    }
    assert SECRET in calls["broken"]["content"]["tool_output"]
    assert all(isinstance(c["duration_ms"], int) for c in calls.values())


@pytest.mark.parametrize("session", [False], indirect=True, ids=["capture_off"])
def test_capture_off_sends_a_failed_tools_class_without_its_text(
    session: Session, chat: Any
) -> None:
    tools = [
        _tool("broken", _raises(ValueError(f"bad {SECRET}"))),
        _tool("fine", lambda: f"the word is {SECRET}"),
    ]
    chat.says(_asks(("c1", "broken"), ("c2", "fine")), _answers("ok"))
    _run(_agent("clerk", tools))
    calls = {c["tool_name"]: c for c in _tool_calls(session)}
    assert calls["broken"]["error"] == {
        "error_type": "other",
        "error_class": "ValueError",
        "message": "<redacted>",
    }
    assert "error" not in calls["fine"]
    for call in calls.values():
        assert isinstance(call["duration_ms"], int)
        assert call["content"] is None
    client = session.client
    assert isinstance(client, MagicMock)
    posted = [c.args[0] for c in client.post_event.call_args_list]
    assert SECRET not in json.dumps(_sent(session) + posted)


def test_a_tool_that_reports_a_failure_is_a_failed_call(session: Session, chat: Any) -> None:
    tool_failure = pytest.importorskip("crewai.tools.tool_failure")
    failure = tool_failure.ToolFailure(message="channel not found", code="404")
    chat.says(_asks(("c1", "post")), _answers("ok"))
    _run(_agent("clerk", [_tool("post", lambda: failure)]))
    (call,) = _tool_calls(session)
    assert call["error"] == {
        "error_type": "other",
        "error_class": "CrewAIToolError",
        "message": "channel not found",
    }


def test_a_failure_that_ends_the_run_is_a_failed_call(session: Session, chat: Any) -> None:
    tool_failure = pytest.importorskip("crewai.tools.tool_failure")
    chat.says(_asks(("c1", "broken")))
    agent = _agent("clerk", [_tool("broken", _raises(LookupError("gone")))], max_retry_limit=0)
    agent.tool_failure_policy = tool_failure.ToolFailurePolicy.RAISE
    with pytest.raises(tool_failure.ToolExecutionFailedError):
        _run(agent)
    (call,) = _tool_calls(session)
    assert call["error"]["error_class"] == "LookupError"
    assert isinstance(call["duration_ms"], int)


def test_the_applications_hooks_are_not_the_tools_time(
    session: Session, chat: Any, clock: _Clock
) -> None:
    from crewai.hooks import (
        register_after_tool_call_hook,
        register_before_tool_call_hook,
        unregister_after_tool_call_hook,
        unregister_before_tool_call_hook,
    )

    def before(context: Any) -> bool | None:
        clock.now += 60
        return False if context.tool_name == "blocked" else None

    def after(_context: Any) -> None:
        clock.now += 60

    def body() -> str:
        clock.now += 2
        return "here"

    register_before_tool_call_hook(before)
    register_after_tool_call_hook(after)
    try:
        chat.says(_asks(("c1", "quick")), _asks(("c2", "blocked")), _answers("ok"))
        _run(_agent("clerk", [_tool("quick", body), _tool("blocked", body)]))
    finally:
        unregister_before_tool_call_hook(before)
        unregister_after_tool_call_hook(after)

    quick, blocked = _tool_calls(session)
    assert quick["duration_ms"] == 2000
    # The hook refused it, so the tool never ran.
    assert blocked["tool_name"] == "blocked"
    assert "duration_ms" not in blocked
    assert "error" not in blocked


def test_calls_whose_tool_does_not_run_have_no_outcome(session: Session, chat: Any) -> None:
    """Arguments that do not parse, and a call CrewAI answers from its
    cache."""
    ran: list[str] = []
    tool = _tool("quick", lambda: ran.append("ran") or "here")
    chat.says(
        _asks(("c1", "quick"), arguments="{not json"),
        _asks(("c2", "quick")),
        _asks(("c3", "quick")),
        _answers("ok"),
    )
    _crew(_agent("clerk", [tool]), cache=True).kickoff()
    unparsed, first, second = _tool_calls(session)
    assert ran == ["ran"]
    assert "duration_ms" not in unparsed
    assert isinstance(first["duration_ms"], int)
    assert "duration_ms" not in second


def test_a_coworkers_tools_and_the_delegation_have_their_outcomes(
    session: Session, chat: Any, clock: _Clock
) -> None:
    def dig() -> str:
        clock.now += 1
        raise ValueError("nothing there")

    lead = _agent("lead", [], allow_delegation=True)
    expert = _agent("expert", [_tool("dig", dig)])
    delegate = json.dumps({"coworker": "expert", "task": "dig", "context": "none"})
    chat.says(
        _asks(("c1", "delegate_work_to_coworker"), arguments=delegate),
        _asks(("c2", "dig")),
        _answers("unknown"),
        _answers("nobody knows"),
    )
    assert _run(lead, expert) == "nobody knows"

    dig_call, delegation = _tool_calls(session)
    assert dig_call["tool_name"] == "dig"
    assert dig_call["error"]["error_class"] == "ValueError"
    assert delegation["tool_name"] == "delegate_work_to_coworker"
    assert "error" not in delegation
    assert delegation["duration_ms"] == 1000
    assert delegation["content"]["tool_output"] == "unknown"


def test_cancelling_a_crew_leaves_the_call_the_model_asked_for(session: Session, chat: Any) -> None:
    release = threading.Event()
    chat.says(_asks(("c1", "wait")), *[_answers("late")] * 3)

    async def go() -> None:
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def wait() -> str:
            loop.call_soon_threadsafe(started.set)
            release.wait(THREAD_WAIT_SECS)
            return "late"

        task = asyncio.create_task(_crew(_agent("clerk", [_tool("wait", wait)])).akickoff())
        await started.wait()
        assert _tool_calls(session) == []
        task.cancel()
        try:
            await asyncio.wait([task])
            # The tool's thread still runs, and its call is sent already.
            (call,) = _tool_calls(session)
            assert "duration_ms" not in call
            assert "error" not in call
        finally:
            release.set()

    asyncio.run(go())
    assert len(_tool_calls(session)) == 1


def test_an_mcp_servers_tool_is_left_to_its_own_event(session: Session, chat: Any) -> None:
    from crewai.tools import BaseTool

    class Remote(BaseTool):
        name: str = "remote"
        description: str = "A tool of a server."

        def _run(self) -> str:
            return "from the server"

    Remote.__module__ = "mcpadapt.crewai_adapter"
    chat.says(_asks(("c1", "remote")), _answers("ok"))
    _run(_agent("clerk", [Remote()]))
    (call,) = _tool_calls(session)
    assert "duration_ms" not in call
    kinds = [e["event_type"] for e in _sent(session)]
    assert kinds == ["pre_call", "post_call", "tool_call", "pre_call", "post_call"]


def _kept(session: Session, tool_id: str, name: str) -> tool_runs.ToolRuns:
    runs = tool_runs.ToolRuns(session, lambda _name: True)
    assert runs.hold(tool_id, name, session._build_payload(EventType.TOOL_CALL, tool_name=name))
    return runs


def test_a_planning_agents_steps_are_followed(session: Session) -> None:
    """The step executor runs its tools with a function of its own module."""
    from crewai.agents import step_executor

    tool = _tool("broken", _raises(LookupError("gone")))
    runs = _kept(session, "c1", "broken")
    token = runs.enter()
    try:
        step_executor.execute_single_native_tool_call(
            SimpleNamespace(id="c1", function=SimpleNamespace(name="broken", arguments="{}")),
            available_functions={"broken": tool.run},
            original_tools=[tool],
            structured_tools=None,
            tools_handler=None,
            agent=None,
            task=None,
            crew=None,
            event_source=None,
        )
    finally:
        runs.leave(token)
    (call,) = _tool_calls(session)
    assert call["error"]["error_class"] == "LookupError"
    assert isinstance(call["duration_ms"], int)


def test_an_executor_given_the_calls_id_is_followed(session: Session) -> None:
    """The shape of the executor's method before CrewAI 1.15.5x."""
    tool = _tool("quick", lambda: "here")

    def older(
        _self: Any, *, call_id: str, func_name: str, available_functions: dict[str, Any]
    ) -> dict[str, Any]:
        return {"call_id": call_id, "result": available_functions[func_name]()}

    runs = _kept(session, "c1", "quick")
    token = runs.enter()
    try:
        crewai_tools._wrap_execute(older)(
            None, call_id="c1", func_name="quick", available_functions={"quick": tool.run}
        )
    finally:
        runs.leave(token)
    (call,) = _tool_calls(session)
    assert isinstance(call["duration_ms"], int)


def test_an_executor_the_wrap_does_not_know_keeps_no_call(session: Session, chat: Any) -> None:
    crewai_tools.unpatch()
    chat.says(_asks(("c1", "quick")), _answers("ok"))
    _run(_agent("clerk", [_tool("quick", lambda: "here")]))
    (call,) = _tool_calls(session)
    assert "duration_ms" not in call
    kinds = [e["event_type"] for e in _sent(session)]
    assert kinds == ["pre_call", "post_call", "tool_call", "pre_call", "post_call"]


def test_unpatch_restores_what_following_the_tools_replaced(session: Session) -> None:
    seams = [(owner, name) for owner, name, _wrap in crewai_tools._seams()]
    assert all(is_replaced(owner, name) for owner, name in seams)
    replaced = [owner.__dict__[name] for owner, name in seams]
    crewai_tools.patch()
    assert [owner.__dict__[name] for owner, name in seams] == replaced
    crewai_tools.unpatch()
    crewai_tools.unpatch()
    assert not any(is_replaced(owner, name) for owner, name in seams)


def test_canary_the_names_the_follower_reads() -> None:
    """Fails when a CrewAI release renames one, which would leave its tools'
    calls without an outcome."""
    if not _crewai_mod._ensure_imported():
        pytest.skip("crewai not installed")
    from crewai.utilities import agent_utils

    names = {name for _owner, name, _wrap in crewai_tools._seams()}
    assert names == {crewai_tools._EXECUTE_METHOD, crewai_tools._EXECUTE_FUNCTION, "run"}
    for owner, name, _wrap in crewai_tools._seams():
        assert callable(owner.__dict__[name]), name
    assert callable(agent_utils.extract_tool_call_info)
