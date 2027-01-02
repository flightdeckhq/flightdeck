"""How a tool a LangGraph ``ToolNode`` ran ended, on its ``tool_call``.

Real graphs (``create_agent``, and a model node and a ``ToolNode`` put
together by hand) over ``ChatOpenAI`` with the chat completions endpoint
mocked by respx, so the calls, their ids and the events are the ones an
application gets. No request leaves the process.

The frameworks are imported in the tests: importing them at module load
would put them in ``sys.modules`` for the framework-attribution tests
collected after this module.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import sys
from typing import TYPE_CHECKING, Annotated, Any
from unittest.mock import MagicMock

import pytest

import flightdeck_sensor
from flightdeck_sensor.core import tool_runs
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import SensorConfig
from flightdeck_sensor.interceptor import langgraph as _langgraph_mod
from flightdeck_sensor.interceptor import langgraph_tools
from flightdeck_sensor.transport.client import ControlPlaneClient

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

ROOT = "11111111-1111-4111-8111-111111111111"
MODEL = "gpt-4o-mini"
BASE_URL = "https://api.openai.com/v1"
SECRET = "sesame"
QUESTION = {"messages": [{"role": "user", "content": "go"}]}

_BOTH_WAYS = pytest.mark.parametrize("is_async", [False, True], ids=["invoke", "ainvoke"])
_BOTH_GRAPHS = pytest.mark.parametrize("built", ["create_agent", "by_hand"])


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
        agent_name="parent-langgraph",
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
def session(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    from flightdeck_sensor.interceptor.openai import patch_openai_classes, unpatch_openai_classes

    pytest.importorskip("langchain_openai")
    if not _langgraph_mod._ensure_imported():
        pytest.skip("langgraph not installed")
    session = _session(capture_prompts=getattr(request, "param", True))
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    patch_openai_classes(quiet=True)
    _langgraph_mod.patch_langgraph_classes(quiet=True)
    try:
        yield session
    finally:
        _langgraph_mod.unpatch_langgraph_classes()
        unpatch_openai_classes()


@pytest.fixture
def chat() -> Iterator[Any]:
    """Answers the chat completions endpoint with what ``chat.says`` was
    given, in order, as JSON or as server-sent events."""
    respx = pytest.importorskip("respx")
    import httpx

    replies: list[dict[str, Any]] = []

    def respond(request: Any) -> Any:
        body = json.loads(request.content)
        message = replies.pop(0)
        finish = "tool_calls" if message.get("tool_calls") else "stop"
        head = {"id": "chatcmpl-1", "created": 1, "model": MODEL}
        usage = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
        if not body.get("stream"):
            choice = {"index": 0, "finish_reason": finish, "message": message}
            return httpx.Response(
                200,
                json={**head, "object": "chat.completion", "choices": [choice], "usage": usage},
            )
        calls = [{"index": i, **c} for i, c in enumerate(message.get("tool_calls") or [])]
        delta = {**message, "tool_calls": calls} if calls else message
        head["object"] = "chat.completion.chunk"
        chunks = [
            {**head, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {**head, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {**head, "choices": [], "usage": usage},
        ]
        text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})

    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.post("/chat/completions").mock(side_effect=respond)
        router.says = lambda *messages: replies.extend(messages)
        yield router


def _asks(*calls: tuple[str, str]) -> dict[str, Any]:
    """An assistant message asking for tools, each an (id, name)."""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": tool_id, "type": "function", "function": {"name": name, "arguments": "{}"}}
            for tool_id, name in calls
        ],
    }


def _answers(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _model(**kwargs: Any) -> Any:
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(model=MODEL, api_key="sk-test", max_retries=0, **kwargs)


def _tool(name: str, body: Any, *, is_async: bool = False, **kwargs: Any) -> Any:
    """A tool running ``body``, with an async implementation as well when
    ``is_async``."""
    from langchain_core.tools import StructuredTool

    def run() -> Any:
        return body()

    async def arun() -> Any:
        return body()

    if is_async:
        kwargs["coroutine"] = arun
    return StructuredTool.from_function(run, name=name, description="A tool.", **kwargs)


def _raises(error: BaseException) -> Any:
    def body() -> Any:
        raise error

    return body


def _agent(built: str, tools: list[Any], **node: Any) -> Any:
    """An agent on ``tools``: LangChain's, or a model node and a ToolNode
    wired by hand, which answers the model for any tool that raises."""
    if built == "create_agent":
        from langchain.agents import create_agent

        return create_agent(_model(), tools, **node)
    from langgraph.graph import START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode, tools_condition

    bound = _model().bind_tools(tools)
    graph = StateGraph(MessagesState)
    graph.add_node("model", lambda state: {"messages": [bound.invoke(state["messages"])]})
    graph.add_node("tools", ToolNode(tools, **{"handle_tool_errors": True, **node}))
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", tools_condition)
    graph.add_edge("tools", "model")
    return graph.compile()


def _run(graph: Any, *, is_async: bool, **kwargs: Any) -> Any:
    if is_async:
        return asyncio.run(graph.ainvoke(QUESTION, **kwargs))
    return graph.invoke(QUESTION, **kwargs)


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


@_BOTH_GRAPHS
@_BOTH_WAYS
def test_a_tools_call_says_how_long_it_ran(
    session: Session, chat: Any, clock: _Clock, built: str, is_async: bool
) -> None:
    def slow() -> str:
        clock.now += 30.5
        return "done"

    tools = [
        _tool("quick", lambda: "here", is_async=is_async),
        _tool("slow", slow, is_async=is_async),
    ]
    chat.says(_asks(("c1", "quick")), _asks(("c2", "slow")), _answers("ok"))
    _run(_agent(built, tools), is_async=is_async)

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
@pytest.mark.parametrize("handler", ["default", "custom"])
def test_a_tool_the_node_answers_for_is_a_failed_call(
    session: Session, chat: Any, clock: _Clock, is_async: bool, handler: str
) -> None:
    def broken() -> str:
        clock.now += 2
        raise LookupError(f"no row for {SECRET}")

    def custom(error: LookupError) -> str:
        return f"sorry: {error}"

    chat.says(_asks(("c1", "broken")), _answers("I could not."))
    node = {"handle_tool_errors": custom} if handler == "custom" else {}
    graph = _agent("by_hand", [_tool("broken", broken, is_async=is_async)], **node)
    result = _run(graph, is_async=is_async)

    assert result["messages"][-1].content == "I could not."
    (call,) = _tool_calls(session)
    assert call["error"] == {
        "error_type": "other",
        "error_class": "LookupError",
        "message": f"no row for {SECRET}",
    }
    assert call["duration_ms"] == call["latency_ms"] == 2000
    output = call["content"]["tool_output"]
    assert output == f"sorry: no row for {SECRET}" if handler == "custom" else SECRET in output


@_BOTH_WAYS
def test_a_tool_whose_exception_ends_the_run_is_a_failed_call(
    session: Session, chat: Any, is_async: bool
) -> None:
    chat.says(_asks(("c1", "broken")))
    graph = _agent("create_agent", [_tool("broken", _raises(LookupError("gone")))])
    with pytest.raises(LookupError):
        _run(graph, is_async=is_async)
    (call,) = _tool_calls(session)
    assert call["error"]["error_class"] == "LookupError"
    assert isinstance(call["duration_ms"], int)
    assert call["content"]["tool_output"] is None


@_BOTH_WAYS
def test_an_exception_the_tool_answers_for_itself_is_named(
    session: Session, chat: Any, is_async: bool
) -> None:
    """``handle_tool_error`` and ``handle_validation_error`` keep the
    exception inside the tool: the node sees an error message alone."""
    from langchain_core.tools import StructuredTool, ToolException

    class NoSuchOrder(ToolException):
        pass

    def count(items: int) -> str:
        """Count."""
        return str(items)

    tools = [
        _tool("find", _raises(NoSuchOrder("A-17")), handle_tool_error=True),
        StructuredTool.from_function(count, name="count", handle_validation_error=True),
    ]
    chat.says(_asks(("c1", "find"), ("c2", "count")), _answers("ok"))
    _run(_agent("create_agent", tools), is_async=is_async)

    calls = {c["tool_name"]: c for c in _tool_calls(session)}
    assert calls["find"]["error"]["error_class"] == "NoSuchOrder"
    assert calls["find"]["content"]["tool_output"] == "A-17"
    assert calls["count"]["error"]["error_class"] == "ValidationError"


@_BOTH_WAYS
def test_a_tool_a_middleware_ran_again_with_success_did_not_fail(
    session: Session, chat: Any, clock: _Clock, is_async: bool
) -> None:
    from langchain.agents.middleware import ToolRetryMiddleware

    attempts = iter([ValueError("flaky"), None])

    def flaky() -> str:
        clock.now += 1
        error = next(attempts)
        if error is not None:
            raise error
        return "at last"

    retry = ToolRetryMiddleware(max_retries=1, initial_delay=0.0, jitter=False)
    chat.says(_asks(("c1", "flaky")), _answers("ok"))
    graph = _agent("create_agent", [_tool("flaky", flaky)], middleware=[retry])
    _run(graph, is_async=is_async)

    (call,) = _tool_calls(session)
    assert "error" not in call
    assert call["duration_ms"] == 2000
    assert call["content"]["tool_output"] == "at last"


@_BOTH_WAYS
def test_a_middleware_that_answers_for_the_exception_leaves_it_named(
    session: Session, chat: Any, is_async: bool
) -> None:
    from langchain.agents.middleware import ToolRetryMiddleware

    retry = ToolRetryMiddleware(
        max_retries=1, initial_delay=0.0, jitter=False, on_failure="continue"
    )
    chat.says(_asks(("c1", "broken")), _answers("ok"))
    graph = _agent(
        "create_agent", [_tool("broken", _raises(ValueError("boom")))], middleware=[retry]
    )
    _run(graph, is_async=is_async)
    (call,) = _tool_calls(session)
    assert call["error"]["error_class"] == "ValueError"
    assert call["error"]["message"] == "boom"


def test_an_error_message_with_no_exception_is_a_failed_call(session: Session, chat: Any) -> None:
    from langchain.agents.middleware import wrap_tool_call
    from langchain_core.messages import ToolMessage

    @wrap_tool_call
    def refuse(request: Any, handler: Any) -> Any:
        return ToolMessage("not today", tool_call_id=request.tool_call["id"], status="error")

    chat.says(_asks(("c1", "broken")), _answers("ok"))
    _run(
        _agent("create_agent", [_tool("broken", lambda: "never")], middleware=[refuse]),
        is_async=False,
    )
    (call,) = _tool_calls(session)
    assert call["error"] == {
        "error_type": "other",
        "error_class": "LangGraphToolError",
        "message": "not today",
    }


@_BOTH_WAYS
def test_a_node_run_again_by_its_retry_policy_is_one_call(
    session: Session, chat: Any, clock: _Clock, is_async: bool
) -> None:
    from langgraph.graph import START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode, tools_condition
    from langgraph.types import RetryPolicy

    attempts = iter([ConnectionError("down"), None])

    def flaky() -> str:
        clock.now += 1
        error = next(attempts)
        if error is not None:
            raise error
        return "up"

    tools = [_tool("flaky", flaky)]
    bound = _model().bind_tools(tools)
    graph = StateGraph(MessagesState)
    graph.add_node("model", lambda state: {"messages": [bound.invoke(state["messages"])]})
    graph.add_node(
        "tools",
        ToolNode(tools, handle_tool_errors=False),
        retry_policy=RetryPolicy(initial_interval=0.0, jitter=False, retry_on=ConnectionError),
    )
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", tools_condition)
    graph.add_edge("tools", "model")
    chat.says(_asks(("c1", "flaky")), _answers("ok"))
    _run(graph.compile(), is_async=is_async)

    (call,) = _tool_calls(session)
    assert "error" not in call
    assert call["duration_ms"] == 2000
    assert call["content"]["tool_output"] == "up"


@_BOTH_GRAPHS
@_BOTH_WAYS
def test_parallel_tools_end_each_on_its_own(
    session: Session, chat: Any, built: str, is_async: bool
) -> None:
    from langchain_core.tools import ToolException

    tools = [
        _tool("lookup", lambda: "found", is_async=is_async),
        _tool("broken", _raises(ToolException("boom")), is_async=is_async, handle_tool_error=True),
    ]
    chat.says(_asks(("c1", "lookup"), ("c2", "broken"), ("c3", "lookup")), _answers("ok"))
    _run(_agent(built, tools), is_async=is_async)
    calls = _tool_calls(session)
    assert sorted(c["tool_name"] for c in calls) == ["broken", "lookup", "lookup"]
    for call in calls:
        assert isinstance(call["duration_ms"], int)
        assert ("error" in call) is (call["tool_name"] == "broken")


@pytest.mark.parametrize("session", [False], indirect=True, ids=["capture_off"])
@_BOTH_WAYS
def test_capture_off_sends_a_failed_tools_class_without_its_text(
    session: Session, chat: Any, is_async: bool
) -> None:
    tools = [
        _tool("broken", _raises(ValueError(f"bad {SECRET}")), is_async=is_async),
        _tool("fine", lambda: f"the word is {SECRET}", is_async=is_async),
    ]
    chat.says(_asks(("c1", "broken"), ("c2", "fine")), _answers("ok"))
    _run(_agent("by_hand", tools), is_async=is_async)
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


def test_cancelling_a_run_leaves_the_call_the_model_asked_for(session: Session, chat: Any) -> None:
    from langchain_core.tools import StructuredTool

    chat.says(_asks(("c1", "wait_forever")))

    async def go() -> None:
        started = asyncio.Event()

        async def wait_forever() -> str:
            """Waits until cancelled."""
            started.set()
            await asyncio.Event().wait()
            return "never"

        tool = StructuredTool.from_function(coroutine=wait_forever, name="wait_forever")
        task = asyncio.create_task(_agent("create_agent", [tool]).ainvoke(QUESTION))
        await started.wait()
        assert _tool_calls(session) == []
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    (call,) = _tool_calls(session)
    assert "duration_ms" not in call
    assert "error" not in call


@_BOTH_WAYS
def test_a_tool_that_interrupts_the_run_has_not_ended(
    session: Session, chat: Any, is_async: bool
) -> None:
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command, interrupt

    config: Any = {"configurable": {"thread_id": "t"}}
    chat.says(_asks(("c1", "ask_human")), _answers("ok"))
    graph = _agent(
        "create_agent",
        [_tool("ask_human", lambda: interrupt("sure?"), is_async=is_async)],
        checkpointer=InMemorySaver(),
    )
    if is_async and sys.version_info < (3, 11):
        pytest.skip("interrupt() in async code needs Python 3.11")
    _run(graph, is_async=is_async, config=config)
    (call,) = _tool_calls(session)
    assert "duration_ms" not in call
    assert "error" not in call

    # The resumed run runs the tool again; the call is stored already.
    resume: Any = Command(resume="yes")
    if is_async:
        asyncio.run(graph.ainvoke(resume, config))
    else:
        graph.invoke(resume, config)
    assert len(_tool_calls(session)) == 1


@_BOTH_WAYS
def test_an_agent_used_as_a_tool_and_its_own_tools_have_their_outcomes(
    session: Session, chat: Any, clock: _Clock, is_async: bool
) -> None:
    from langchain_core.tools import StructuredTool, ToolException

    def dig() -> str:
        clock.now += 1
        raise ToolException("nothing there")

    expert = _agent("create_agent", [_tool("dig", dig, handle_tool_error=True)])

    def ask() -> str:
        """Ask the expert."""
        return str(expert.invoke(QUESTION)["messages"][-1].content)

    async def aask() -> str:
        """Ask the expert."""
        return str((await expert.ainvoke(QUESTION))["messages"][-1].content)

    lead = _agent("create_agent", [StructuredTool.from_function(ask, aask, name="ask_expert")])
    chat.says(
        _asks(("c1", "ask_expert")), _asks(("c2", "dig")), _answers("unknown"), _answers("nobody")
    )
    _run(lead, is_async=is_async)

    dig_call, ask_call = _tool_calls(session)
    assert (dig_call["tool_name"], ask_call["tool_name"]) == ("dig", "ask_expert")
    assert dig_call["error"]["error_class"] == "ToolException"
    assert "error" not in ask_call
    assert ask_call["duration_ms"] == 1000
    assert ask_call["content"]["tool_output"] == "unknown"


def test_a_tool_that_answers_with_a_command_has_its_output(session: Session, chat: Any) -> None:
    from langchain_core.messages import ToolMessage
    from langchain_core.tools import InjectedToolCallId, tool
    from langgraph.types import Command

    def remember(tool_call_id: str) -> Any:
        """Remember something."""
        return Command(update={"messages": [ToolMessage("noted", tool_call_id=tool_call_id)]})

    # Set here: a written annotation would be looked up in this module.
    remember.__annotations__["tool_call_id"] = Annotated[str, InjectedToolCallId]
    chat.says(_asks(("c1", "remember")), _answers("ok"))
    _run(_agent("create_agent", [tool(remember)]), is_async=False)
    (call,) = _tool_calls(session)
    assert call["content"]["tool_output"] == "noted"
    assert "error" not in call


@pytest.mark.parametrize("streaming", [False, True], ids=["json", "sse"])
def test_streamed_runs_follow_their_tools(session: Session, chat: Any, streaming: bool) -> None:
    from langchain.agents import create_agent

    tools = [_tool("quick", lambda: "here")]

    async def drain(graph: Any) -> None:
        async for _ in graph.astream(QUESTION, stream_mode="messages"):
            pass

    chat.says(*[_asks(("c1", "quick")), _answers("ok")] * 2)
    for _ in create_agent(_model(streaming=streaming), tools).stream(QUESTION):
        pass
    asyncio.run(drain(create_agent(_model(streaming=streaming), tools)))
    calls = _tool_calls(session)
    assert len(calls) == 2
    assert all(isinstance(c["duration_ms"], int) for c in calls)


def _each_step_in_its_own_context(graph: Any) -> Iterator[Any]:
    """The chunks of a sync stream as Starlette's ``StreamingResponse`` takes
    them: each ``next()`` in a new copy of the server's context."""
    stream = graph.stream(QUESTION)
    done = object()
    while (chunk := contextvars.copy_context().run(next, stream, done)) is not done:
        yield chunk


async def _each_step_in_its_own_task(graph: Any) -> AsyncIterator[Any]:
    """The chunks of an async stream as a consumer with a heartbeat or a
    timeout takes them: each ``__anext__()`` in a task, so in a copy of the
    consumer's context."""
    stream = graph.astream(QUESTION)
    done = object()

    async def step() -> Any:
        return await anext(stream, done)

    while (chunk := await asyncio.create_task(step())) is not done:
        yield chunk


@_BOTH_GRAPHS
@pytest.mark.parametrize("is_async", [False, True], ids=["stream", "astream"])
def test_a_stream_whose_steps_run_in_contexts_of_their_own_follows_its_tools(
    session: Session, chat: Any, clock: _Clock, built: str, is_async: bool
) -> None:
    from langchain_core.tools import ToolException

    def slow() -> str:
        clock.now += 1
        return "done"

    tools = [
        _tool("slow", slow, is_async=is_async),
        _tool("broken", _raises(ToolException("boom")), is_async=is_async, handle_tool_error=True),
    ]
    chat.says(_asks(("c1", "slow")), _asks(("c2", "broken")), _answers("ok"))
    graph = _agent(built, tools)
    # How many calls were sent by the time of each chunk.
    sent: list[int] = []

    async def drain() -> None:
        async for _ in _each_step_in_its_own_task(graph):
            sent.append(len(_tool_calls(session)))

    if is_async:
        asyncio.run(drain())
    else:
        for _ in _each_step_in_its_own_context(graph):
            sent.append(len(_tool_calls(session)))

    slow_call, broken_call = _tool_calls(session)
    assert slow_call["duration_ms"] == slow_call["latency_ms"] == 1000
    assert "error" not in slow_call
    assert broken_call["duration_ms"] == 0
    assert broken_call["error"]["error_class"] == "ToolException"
    # Each call is sent when its tool ends: model, tools, model, tools, model.
    assert sent == [0, 1, 1, 2, 2]
    assert session.open_tool_runs == set()


@pytest.mark.parametrize("is_async", [False, True], ids=["stream", "astream"])
def test_a_run_is_not_current_between_its_chunks(
    session: Session, chat: Any, is_async: bool
) -> None:
    """A model call the application makes between two chunks asks for tools
    of its own, which the run does not execute."""
    graph = _agent("create_agent", [_tool("quick", lambda: "here")])
    chat.says(_asks(("c1", "quick")), _asks(("mine", "quick")), _answers("ok"))

    def call_a_model() -> None:
        _model().invoke("go")
        (call,) = _tool_calls(session)
        assert "duration_ms" not in call

    async def drain() -> None:
        stream = graph.astream(QUESTION)
        await anext(stream)
        call_a_model()
        async for _ in stream:
            pass

    if is_async:
        asyncio.run(drain())
    else:
        stream = graph.stream(QUESTION)
        next(stream)
        call_a_model()
        for _ in stream:
            pass
    _mine, followed = _tool_calls(session)
    assert isinstance(followed["duration_ms"], int)


def test_a_stream_left_early_sends_the_call_of_a_tool_that_never_ran(
    session: Session, chat: Any
) -> None:
    graph = _agent("create_agent", [_tool("quick", lambda: "here")])
    chat.says(_asks(("c1", "quick")))
    stream = graph.stream(QUESTION)
    next(stream)
    assert _tool_calls(session) == []
    stream.close()
    (call,) = _tool_calls(session)
    assert "duration_ms" not in call
    assert session.open_tool_runs == set()


def test_a_call_no_tool_node_runs_is_sent_with_the_response(session: Session, chat: Any) -> None:
    """A graph whose own function runs the tools."""
    from langgraph.graph import START, MessagesState, StateGraph

    bound = _model()
    at_the_tools: list[int] = []

    def own_tools(_state: Any) -> dict[str, Any]:
        at_the_tools.append(len(_tool_calls(session)))
        return {"messages": []}

    graph = StateGraph(MessagesState)
    graph.add_node("model", lambda state: {"messages": [bound.invoke(state["messages"])]})
    graph.add_node("own_tools", own_tools)
    graph.add_edge(START, "model")
    graph.add_edge("model", "own_tools")
    chat.says(_asks(("c1", "anything")))
    _run(graph.compile(), is_async=False)
    assert at_the_tools == [1]
    (call,) = _tool_calls(session)
    assert "duration_ms" not in call


@pytest.mark.parametrize("module", ["langchain_mcp_adapters.tools", "langchain.mcp.tools"])
@_BOTH_WAYS
def test_a_failed_tool_of_an_mcp_server_is_not_a_failed_call_too(
    session: Session, chat: Any, module: str, is_async: bool
) -> None:
    """Its mcp_tool_call says how it ended: the failure would count twice.
    The adapters' tools are StructuredTools over a function of their own
    (``langchain.mcp`` is not importable here: it needs mcp 2)."""
    from langchain_core.tools import ToolException

    remote = _tool(
        "remote", _raises(ToolException("timed out")), is_async=is_async, handle_tool_error=True
    )
    (remote.coroutine if is_async else remote.func).__module__ = module
    local = _tool("local", lambda: "here", is_async=is_async)
    chat.says(_asks(("c1", "remote"), ("c2", "local")), _answers("ok"))
    _run(_agent("create_agent", [remote, local]), is_async=is_async)
    calls = {c["tool_name"]: c for c in _tool_calls(session)}
    assert "error" not in calls["remote"]
    assert "duration_ms" not in calls["remote"]
    assert isinstance(calls["local"]["duration_ms"], int)


def test_a_graph_whose_tools_the_outer_graph_runs(session: Session, chat: Any) -> None:
    """The model in a graph used as a node, the ToolNode in the graph around
    it: the outer run follows the call."""
    from langgraph.graph import START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode, tools_condition

    tools = [_tool("quick", lambda: "here")]
    bound = _model().bind_tools(tools)
    inner = StateGraph(MessagesState)
    inner.add_node("model", lambda state: {"messages": [bound.invoke(state["messages"])]})
    inner.add_edge(START, "model")
    outer = StateGraph(MessagesState)
    outer.add_node("agent", inner.compile())
    outer.add_node("tools", ToolNode(tools))
    outer.add_edge(START, "agent")
    outer.add_conditional_edges("agent", tools_condition)
    outer.add_edge("tools", "agent")
    chat.says(_asks(("c1", "quick")), _answers("ok"))
    _run(outer.compile(), is_async=False)
    (call,) = _tool_calls(session)
    assert isinstance(call["duration_ms"], int)


def test_a_tool_node_that_runs_calls_another_way_keeps_no_call(
    session: Session, chat: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(langgraph_tools, "_patch", lambda _module: False)
    chat.says(_asks(("c1", "quick")), _answers("ok"))
    _run(_agent("create_agent", [_tool("quick", lambda: "here")]), is_async=False)
    (call,) = _tool_calls(session)
    assert "duration_ms" not in call
    assert [e["event_type"] for e in _sent(session)][:3] == ["pre_call", "post_call", "tool_call"]


def test_unpatch_restores_what_following_the_tools_replaced(session: Session, chat: Any) -> None:
    import langchain_core.tools.base as tools_base
    from langgraph.prebuilt.tool_node import ToolNode

    def seams() -> list[Any]:
        return [
            ToolNode.__dict__["_run_one"],
            ToolNode.__dict__["_arun_one"],
            tools_base.BaseTool.__dict__["run"],
            tools_base.BaseTool.__dict__["arun"],
            tools_base._handle_tool_error,
            tools_base._handle_validation_error,
        ]

    originals = seams()
    chat.says(*[_asks(("c1", "quick")), _answers("ok")] * 2)
    graph = _agent("create_agent", [_tool("quick", lambda: "here")])
    _run(graph, is_async=False)
    patched = seams()
    assert all(new is not old for new, old in zip(patched, originals, strict=True))
    _run(graph, is_async=False)
    assert all(a is b for a, b in zip(seams(), patched, strict=True))
    langgraph_tools.unpatch()
    langgraph_tools.unpatch()
    assert all(a is b for a, b in zip(seams(), originals, strict=True))


def test_canary_the_names_the_follower_reads() -> None:
    """Fails when a LangGraph or LangChain release renames one, which would
    leave its tools' calls without an outcome."""
    pytest.importorskip("langgraph.prebuilt")
    for module_name, class_name, name, _wrapper in (
        *langgraph_tools._CALL_SEAMS,
        *langgraph_tools._ERROR_SEAMS,
    ):
        owner = langgraph_tools._owner(module_name, class_name)
        assert callable(owner.__dict__[name]), name
