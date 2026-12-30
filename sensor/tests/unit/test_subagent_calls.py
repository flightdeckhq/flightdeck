"""Calls made in a child's scope (``Session.enter_subagent_scope`` with
``carries_calls``) are reported on the child: which session each event
goes on, whose tokens it counts, what a late or in-flight call does when
the running child changes or ends, and what a directive for a child does
(ARCHITECTURE.md, "Which session a sub-agent's calls land on").

The provider calls go through the real SDK clients over fake transports;
no request leaves the process.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import contextvars
import dataclasses
import gc
import inspect
import json
import threading
import types
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import anthropic
import httpx
import openai
import pytest
from pydantic import BaseModel, ValidationError

import flightdeck_sensor
from flightdeck_sensor.core.exceptions import BudgetExceededError, DirectiveError
from flightdeck_sensor.core.session import MAX_DIRECTIVE_SESSION_IDS, Session
from flightdeck_sensor.core.types import (
    Directive,
    DirectiveAction,
    DirectiveRegistration,
    EventType,
    MCPServerFingerprint,
    SensorConfig,
    SubagentScope,
    SubagentScopeCell,
    TokenUsage,
)
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.interceptor import mcp as mcp_interceptor
from flightdeck_sensor.interceptor.anthropic import (
    patch_anthropic_classes,
    unpatch_anthropic_classes,
)
from flightdeck_sensor.interceptor.litellm import (
    patch_litellm_functions,
    unpatch_litellm_functions,
)
from flightdeck_sensor.interceptor.openai import patch_openai_classes, unpatch_openai_classes
from flightdeck_sensor.providers.anthropic import AnthropicProvider
from flightdeck_sensor.providers.openai import OpenAIProvider
from flightdeck_sensor.transport.client import (
    _MAX_QUEUE_SIZE,
    CHILD_DIRECTIVES_FEATURE,
    ControlPlaneClient,
)

from ._stream_parity_fakes import OPENAI_USAGE, AnthropicServer, OpenAIServer

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

ROOT = "11111111-1111-1111-1111-111111111111"
POLICY_ID = "eda44fda-d00b-4b1a-923c-8f5f28cf6641"
MODEL = "gpt-4o-mini"
ASK: dict[str, Any] = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
CLAUDE_ASK: dict[str, Any] = {**ASK, "model": "claude-haiku-4-5", "max_tokens": 16}
# What one plain call to the fake server is billed.
CALL_TOKENS = 15
STREAM_TOKENS = sum(OPENAI_USAGE)


class City(BaseModel):
    city: str


class _Queue:
    """Every event in the order it was queued."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def enqueue(self, payload: dict[str, Any]) -> None:
        self.events.append(payload)

    def flush(self, timeout: float = 0.0) -> None:
        """Nothing to wait for."""

    def close(self) -> None:
        """No thread to stop."""


class _Run:
    """A session, its queue, and what the tests do with them. With
    ``own_queue`` the session builds its own, as in an application, and
    ``queue`` holds what that one posted."""

    def __init__(
        self,
        *,
        capture: bool = False,
        features: bool = True,
        limit: int | None = None,
        own_queue: bool = False,
    ) -> None:
        client = MagicMock(spec=ControlPlaneClient)
        client.post_event.return_value = (None, False)
        client.server_features = frozenset({CHILD_DIRECTIVES_FEATURE} if features else ())
        self.client = client
        self.queue = _Queue()
        self.session = Session(
            config=SensorConfig(
                server="http://localhost:9999",
                token="tok",
                agent_id="22222222-2222-2222-2222-222222222222",
                agent_name="parent-agent",
                agent_flavor="test",
                quiet=True,
                session_id=ROOT,
                capture_prompts=capture,
                limit=limit,
                warn_at=0.5,
            ),
            client=client,
            event_queue=None if own_queue else self.queue,  # type: ignore[arg-type]
        )

    def child(self, role: str, parent: SubagentScope | None = None) -> SubagentScope:
        return self.session.new_subagent_scope(
            child_session_id=str(uuid.uuid4()),
            child_agent_id=str(uuid.uuid4()),
            child_agent_name=f"parent-agent/{role}",
            agent_role=role,
            parent=parent,
            carries_calls=True,
        )

    def end(self, child: SubagentScope) -> None:
        self.session.emit_subagent_session_end(**child.identity())

    def on(self, child: SubagentScope | None, *types_: str) -> list[dict[str, Any]]:
        """The events queued on ``child`` (None: the sensor's session)."""
        session_id = ROOT if child is None else child.child_session_id
        return [
            e
            for e in self.queue.events
            if e["session_id"] == session_id and (not types_ or e["event_type"] in types_)
        ]

    def types_on(self, child: SubagentScope | None) -> list[str]:
        return [e["event_type"] for e in self.on(child)]


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., _Run]]:
    """Make a :class:`_Run` the active one, with both SDKs patched."""
    runs: list[_Run] = []

    def _install(**options: Any) -> _Run:
        run = _Run(**options)
        runs.append(run)
        monkeypatch.setattr(flightdeck_sensor, "_session", run.session)
        patch_openai_classes(quiet=True)
        patch_anthropic_classes(quiet=True)
        return run

    yield _install
    unpatch_openai_classes()
    unpatch_anthropic_classes()
    for run in runs:
        run.session.event_queue.close()


def _completion(
    content: str | None = "ok", tool_id: str | None = "call_1", finish: str = "stop"
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_id is not None:
        message["tool_calls"] = [
            {
                "id": tool_id,
                "type": "function",
                "function": {"name": "look_up", "arguments": '{"q": 1}'},
            }
        ]
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": MODEL,
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": CALL_TOKENS},
    }


class _Server:
    """Answers a chat completion, streamed when asked, or refuses it with
    ``status``; ``in_flight`` runs while a request is being answered."""

    def __init__(
        self,
        reply: dict[str, Any] | None = None,
        in_flight: Callable[[], None] | None = None,
        status: int = 200,
    ) -> None:
        self.reply = reply or _completion()
        self.in_flight = in_flight
        self.status = status
        self.streamed = OpenAIServer()
        self.models: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        asked = json.loads(request.content)
        self.models.append(asked["model"])
        if self.in_flight is not None:
            self.in_flight()
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "no"}})
        if asked.get("stream"):
            return self.streamed(request)
        return httpx.Response(200, json=self.reply)


def _openai(server: Any = None) -> openai.OpenAI:
    transport = httpx.MockTransport(server or _Server())
    return openai.OpenAI(api_key="k", max_retries=0, http_client=httpx.Client(transport=transport))


def _async_openai(server: Any = None) -> openai.AsyncOpenAI:
    transport = httpx.MockTransport(server or _Server())
    return openai.AsyncOpenAI(
        api_key="k", max_retries=0, http_client=httpx.AsyncClient(transport=transport)
    )


def _in(scope: Any, work: Callable[[], Any]) -> Any:
    token = Session.enter_subagent_scope(scope)
    try:
        return work()
    finally:
        Session.exit_subagent_scope(token)


# ----- which session an event goes on ---------------------------------------


STAYS_ON_THE_SENSORS_SESSION = {
    EventType.SESSION_START,
    EventType.SESSION_END,
    EventType.MCP_SERVER_ATTACHED,
    EventType.MCP_SERVER_NAME_CHANGED,
}


@pytest.mark.parametrize("event_type", list(EventType), ids=lambda e: e.value)
def test_an_event_built_in_a_child_goes_on_the_child(event_type: EventType) -> None:
    run = _Run()
    child = run.child("Researcher")
    payload = _in(child, lambda: run.session._build_payload(event_type))
    if event_type in STAYS_ON_THE_SENSORS_SESSION:
        assert payload["session_id"] == ROOT
        assert payload["agent_id"] == run.session.config.agent_id
        for key in ("parent_session_id", "agent_role", "directive_session_ids"):
            assert key not in payload
        return
    assert payload["session_id"] == child.child_session_id
    assert payload["agent_id"] == child.child_agent_id
    assert payload["agent_name"] == "parent-agent/Researcher"
    assert payload["parent_session_id"] == ROOT
    assert payload["agent_role"] == "Researcher"
    assert payload["directive_session_ids"] == [ROOT]


@pytest.mark.parametrize("capture", [False, True])
def test_a_call_and_its_tool_call_are_the_childs(
    installed: Callable[..., _Run], capture: bool
) -> None:
    run = installed(capture=capture)
    child = run.child("Researcher")
    client = _openai()
    client.chat.completions.create(**ASK)
    _in(child, lambda: client.chat.completions.create(**ASK))

    assert run.types_on(child) == ["pre_call", "post_call", "tool_call"]
    _, post, tool = run.on(child)
    assert post["tokens_used_session"] == CALL_TOKENS
    assert tool["originating_event_id"] == post["id"]
    (own_post,), (own_tool,) = run.on(None, "post_call"), run.on(None, "tool_call")
    assert own_tool["originating_event_id"] == own_post["id"]
    for event in (post, tool):
        assert event["has_content"] is capture
        if capture:
            assert event["content"]["session_id"] == child.child_session_id
        else:
            assert event["content"] is None
    # The whole process, for the application and the run's budget.
    assert run.session.get_status().tokens_used == 2 * CALL_TOKENS
    assert own_post["tokens_used_session"] == CALL_TOKENS
    later = run.session._build_payload(EventType.PRE_CALL)
    assert later["tokens_used_session"] == CALL_TOKENS


def test_children_in_parallel_threads_keep_their_own_totals(
    installed: Callable[..., _Run],
) -> None:
    run = installed()
    children = [run.child(f"agent-{i}") for i in range(4)]
    client = _openai()

    def work(child: SubagentScope) -> None:
        def calls() -> None:
            for _ in range(5):
                client.chat.completions.create(**ASK)

        _in(child, calls)

    threads = [threading.Thread(target=work, args=(child,)) for child in children]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    for child in children:
        posts = run.on(child, "post_call")
        assert [p["tokens_used_session"] for p in posts] == [CALL_TOKENS * n for n in range(1, 6)]
        origins = [t["originating_event_id"] for t in run.on(child, "tool_call")]
        assert origins == [p["id"] for p in posts]
    assert run.on(None) == []
    assert run.session.tokens_used == 20 * CALL_TOKENS


async def test_children_in_parallel_tasks_keep_their_own_calls(
    installed: Callable[..., _Run],
) -> None:
    run = installed()
    children = [run.child(f"agent-{i}") for i in range(3)]
    client = _async_openai()

    async def work(child: SubagentScope) -> None:
        token = Session.enter_subagent_scope(child)
        try:
            for _ in range(3):
                await client.chat.completions.create(**ASK)
        finally:
            Session.exit_subagent_scope(token)

    await asyncio.gather(*(work(child) for child in children))
    for child in children:
        assert [p["tokens_used_session"] for p in run.on(child, "post_call")] == [15, 30, 45]
    assert run.on(None) == []


def test_a_grandchilds_event_names_the_chain_it_runs_in() -> None:
    run = _Run()
    outer = run.child("outer")
    inner = _in(
        outer,
        lambda: run.session.new_subagent_scope(
            child_session_id=str(uuid.uuid4()),
            child_agent_id="a",
            child_agent_name="n",
            agent_role="inner",
            carries_calls=True,
        ),
    )
    payload = _in(inner, lambda: run.session._build_payload(EventType.PRE_CALL))
    assert payload["parent_session_id"] == outer.child_session_id
    assert payload["directive_session_ids"] == [outer.child_session_id, ROOT]


def test_a_chain_past_the_limit_names_the_nearest_ancestors_and_the_root() -> None:
    run = _Run()
    chain: list[SubagentScope] = []
    for depth in range(MAX_DIRECTIVE_SESSION_IDS + 4):
        chain.append(run.child(f"d{depth}", parent=chain[-1] if chain else None))
    payload = _in(chain[-1], lambda: run.session._build_payload(EventType.PRE_CALL))
    nearest = [c.child_session_id for c in reversed(chain[:-1])]
    assert payload["directive_session_ids"] == [*nearest[: MAX_DIRECTIVE_SESSION_IDS - 1], ROOT]


def test_a_thread_without_the_context_reports_on_the_sensors_session(
    installed: Callable[..., _Run],
) -> None:
    run = installed()
    child = run.child("Researcher")
    client = _openai()

    def bare_thread() -> None:
        # An explicit empty context: 3.14 can be built to inherit it.
        thread = threading.Thread(
            target=lambda: contextvars.Context().run(client.chat.completions.create, **ASK)
        )
        thread.start()
        thread.join(timeout=30)

    _in(child, bare_thread)
    assert run.on(child) == []
    assert run.types_on(None) == ["pre_call", "post_call", "tool_call"]


# ----- calls reported later than they were made ------------------------------


def _stream(client: Any) -> Any:
    return client.chat.completions.create(**ASK, stream=True)


def test_a_stream_read_after_its_child_ended_is_the_parents(
    installed: Callable[..., _Run],
) -> None:
    run = installed()
    parent = run.child("parent")
    child = run.child("child", parent=parent)
    stream = _in(child, lambda: _stream(_openai()))
    run.end(child)
    for _ in stream:
        pass
    assert run.types_on(child) == ["pre_call", "session_end"]
    (post,) = run.on(parent, "post_call")
    assert post["tokens_used_session"] == STREAM_TOKENS == parent.tokens_used
    assert post["parent_session_id"] == ROOT
    assert post["agent_role"] == "parent"
    assert child.tokens_used == 0


@pytest.mark.parametrize("finish", ["read in another", "dropped", "session end"])
def test_a_stream_is_reported_on_the_child_that_opened_it(
    installed: Callable[..., _Run], finish: str
) -> None:
    run = installed()
    a, b = run.child("a"), run.child("b")
    stream = _in(a, lambda: _stream(_openai()))
    if finish == "read in another":
        _in(b, lambda: list(stream))
    elif finish == "dropped":
        next(stream)
        del stream
        gc.collect()
        run.end(a)
        assert run.types_on(a)[-1] == "session_end"
    else:
        run.session.end()
    (post,) = run.on(a, "post_call")
    outcome = post["streaming"]["final_outcome"]
    assert outcome == ("completed" if finish == "read in another" else "aborted")
    assert run.on(b) == []
    assert run.on(None, "post_call") == []


def test_a_stream_that_fails_midway_in_another_child_is_the_openers(
    installed: Callable[..., _Run],
) -> None:
    run = installed()
    a, b = run.child("a"), run.child("b")

    def chunks() -> Iterator[Any]:
        yield types.SimpleNamespace(usage=None, choices=[])
        raise httpx.ReadTimeout("slow")

    guard = _in(
        a,
        lambda: base.call_stream(lambda **_: chunks(), dict(ASK), run.session, OpenAIProvider()),
    )
    with pytest.raises(httpx.ReadTimeout):
        _in(b, lambda: list(guard))
    assert run.types_on(a) == ["pre_call", "llm_error"]
    assert run.on(b) == []


@pytest.mark.parametrize("finish", ["parsed", "dropped", "closed", "session end"])
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_a_raw_streaming_response_is_the_child_that_sent_it(
    installed: Callable[..., _Run], finish: str, is_async: bool
) -> None:
    run = installed()
    a, b = run.child("a"), run.child("b")

    async def scenario() -> None:
        completions = (_async_openai() if is_async else _openai()).chat.completions
        ask = {**ASK, "stream": True}
        view: Any = None
        token = Session.enter_subagent_scope(a)
        if finish == "closed":
            # The view whose response has a close(), run as its block ends.
            view = completions.with_streaming_response.create(**ask)
            await view.__aenter__() if is_async else view.__enter__()
        else:
            response: Any = completions.with_raw_response.create(**ask)
            if inspect.isawaitable(response):
                response = await response
        Session.exit_subagent_scope(token)
        token = Session.enter_subagent_scope(b)
        if finish == "parsed":
            stream = response.parse()
            if is_async:
                async for _ in stream:
                    pass
            else:
                list(stream)
        elif finish == "closed":
            end = (None, None, None)
            await view.__aexit__(*end) if is_async else view.__exit__(*end)
        elif finish == "dropped":
            del response
            gc.collect()
            base.drain_deferred_settles(run.session)
        else:
            run.session.end()
        Session.exit_subagent_scope(token)

    asyncio.run(scenario())
    assert run.types_on(a) == ["pre_call", "post_call"]
    assert run.on(b) == []
    if finish == "parsed":
        assert run.on(a, "post_call")[0]["tokens_total"] == STREAM_TOKENS


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_a_stream_manager_belongs_to_the_child_that_made_it(
    installed: Callable[..., _Run], is_async: bool
) -> None:
    run = installed()
    a, b = run.child("a"), run.child("b")
    transport = httpx.MockTransport(AnthropicServer())

    async def async_scenario() -> None:
        client = anthropic.AsyncAnthropic(
            api_key="k", http_client=httpx.AsyncClient(transport=transport)
        )
        manager = _in(a, lambda: client.messages.stream(**CLAUDE_ASK))
        token = Session.enter_subagent_scope(b)
        async with manager as stream:
            async for _ in stream:
                pass
        Session.exit_subagent_scope(token)

    def scenario() -> None:
        client = anthropic.Anthropic(api_key="k", http_client=httpx.Client(transport=transport))
        manager = _in(a, lambda: client.messages.stream(**CLAUDE_ASK))

        def enter() -> None:
            with manager as stream:
                list(stream)

        _in(b, enter)

    asyncio.run(async_scenario()) if is_async else scenario()
    assert run.types_on(a) == ["pre_call", "post_call"]
    assert run.on(b) == []


def test_a_whole_response_to_a_streamed_call_is_the_childs() -> None:
    run = _Run()
    a, b = run.child("a"), run.child("b")
    whole = openai.types.chat.ChatCompletion.model_validate(_completion(tool_id=None))
    guard = _in(
        a, lambda: base.call_stream(lambda **_: whole, dict(ASK), run.session, OpenAIProvider())
    )
    assert _in(b, lambda: guard.open().whole_response()) is whole
    assert run.types_on(a) == ["pre_call", "post_call"]
    assert run.on(b) == []


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_a_litellm_stream_answered_whole_is_the_childs(
    monkeypatch: pytest.MonkeyPatch, is_async: bool
) -> None:
    """litellm answers a mocked ``responses(stream=True)`` with a whole
    response, which is reported as the call returns."""
    litellm = pytest.importorskip("litellm")
    run = _Run()
    child = run.child("child")
    monkeypatch.setattr(flightdeck_sensor, "_session", run.session)
    ask: dict[str, Any] = {
        "model": f"openai/{MODEL}",
        "input": "hi",
        "stream": True,
        "mock_response": "ok",
    }
    patch_litellm_functions(quiet=True)
    try:
        if is_async:
            whole = _in(child, lambda: asyncio.run(litellm.aresponses(**ask)))
        else:
            whole = _in(child, lambda: litellm.responses(**ask))
    finally:
        unpatch_litellm_functions()
    assert type(whole).__name__ == "ResponsesAPIResponse"
    assert run.types_on(child) == ["pre_call", "post_call"]
    assert run.on(None) == []


# ----- the running agent changes while a call is in flight -------------------


# What each kind of call reports, and what it raises.
_IN_FLIGHT: dict[str, tuple[list[str], type[Exception] | None]] = {
    "plain": (["pre_call", "post_call"], None),
    "stream": (["pre_call", "post_call"], None),
    "raw": (["pre_call", "post_call"], None),
    "raw stream": (["pre_call", "post_call"], None),
    "refused": (["pre_call", "llm_error"], openai.InternalServerError),
    "refused stream": (["pre_call", "llm_error"], openai.InternalServerError),
    "refused raw": (["pre_call", "llm_error"], openai.InternalServerError),
    "refused raw stream": (["pre_call", "llm_error"], openai.InternalServerError),
    # Answered and billed, and then no City.
    "failed parse": (["pre_call", "post_call", "llm_error"], ValidationError),
}


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("kind", _IN_FLIGHT)
def test_a_call_in_flight_stays_with_the_agent_that_made_it(
    installed: Callable[..., _Run], kind: str, is_async: bool
) -> None:
    run = installed()
    a, b = run.child("a"), run.child("b")
    cell = SubagentScopeCell(current=a)

    def move() -> None:
        cell.current = b

    server = _Server(
        _completion(content="not json", tool_id=None),
        in_flight=move,
        status=500 if "refused" in kind else 200,
    )
    client = (_async_openai if is_async else _openai)(server)

    async def call() -> None:
        completions = client.chat.completions
        if kind == "failed parse":
            made = client.beta.chat.completions.parse(**ASK, response_format=City)
        else:
            create = (completions.with_raw_response if "raw" in kind else completions).create
            made = create(**ASK, stream="stream" in kind)
        answer = await made if inspect.isawaitable(made) else made
        if "raw" in kind:
            answer = answer.parse()
        if "stream" in kind and is_async:
            async for _ in answer:
                pass
        elif "stream" in kind:
            list(answer)

    expected, raised = _IN_FLIGHT[kind]
    with pytest.raises(raised) if raised is not None else contextlib.nullcontext():
        _in(cell, lambda: asyncio.run(call()))
    assert run.types_on(a) == expected
    assert run.on(b) == []
    # The cell itself has moved on.
    assert _in(cell, run.session.current_session_id) == b.child_session_id


@pytest.mark.parametrize("intercept", [base.call_stream, base.call_stream_async])
def test_a_stream_requested_at_the_call_belongs_to_the_agent_that_made_it(
    intercept: Callable[..., Any],
) -> None:
    run = _Run()
    a, b = run.child("a"), run.child("b")
    cell = SubagentScopeCell(current=a)

    def send(**_kwargs: Any) -> Any:
        cell.current = b
        return iter(())

    guard = _in(
        cell, lambda: intercept(send, dict(ASK), run.session, OpenAIProvider(), call_now=True)
    )
    assert cell.current is b
    assert guard._scope is a


def test_a_stream_manager_the_sdk_refuses_is_reported_on_the_agent_that_asked() -> None:
    run = _Run()
    a, b = run.child("a"), run.child("b")
    cell = SubagentScopeCell(current=a)

    def refuse(**_kwargs: Any) -> Any:
        cell.current = b
        raise TypeError("no such argument")

    with pytest.raises(TypeError):
        _in(
            cell,
            lambda: base.call_stream_helper(
                refuse,
                dict(CLAUDE_ASK),
                (run.session, AnthropicProvider()),
                lambda: None,
                receiver="anthropic",
                is_async=False,
            ),
        )
    assert run.types_on(a) == ["pre_call", "llm_error"]
    assert run.on(b) == []


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("taken_over", [False, True], ids=["now", "later"])
def test_a_deferred_call_is_counted_when_it_is_settled(taken_over: bool, is_async: bool) -> None:
    """``defer`` may take over a call's report, or leave it. ``counted_on``
    is told a child only for a call that was counted."""
    run = _Run()
    a, b = run.child("a"), run.child("b")
    answer = openai.types.chat.ChatCompletion.model_validate(_completion(tool_id=None))
    held: list[tuple[Any, base.Settle]] = []
    counted: list[SubagentScope | None] = []

    def defer(call_kwargs: dict[str, Any], _answer: Any, settle: base.Settle) -> bool:
        held.append((call_kwargs, settle))
        return taken_over

    async def send(**_kwargs: Any) -> Any:
        return answer

    def call() -> Any:
        options: dict[str, Any] = {"defer": defer, "counted_on": counted.append}
        ask = (dict(ASK), run.session, OpenAIProvider())
        if is_async:
            return asyncio.run(base.call_async(send, *ask, **options))
        return base.call(lambda **_: answer, *ask, **options)

    assert _in(a, call) is answer
    if taken_over:
        assert run.types_on(a) == ["pre_call"]
        assert counted == []
        assert a.tokens_used == 0
        ((call_kwargs, settle),) = held

        def finish() -> None:
            with run.session.pinned_scope(a):
                settle(call_kwargs, answer, None)

        _in(b, finish)
    else:
        assert counted == [a]
    assert run.types_on(a) == ["pre_call", "post_call"]
    assert a.tokens_used == CALL_TOKENS
    assert run.on(b) == run.on(None) == []


async def test_an_mcp_call_in_flight_stays_with_the_agent_that_made_it(
    installed: Callable[..., _Run],
) -> None:
    run = installed(capture=True)
    run.session.mcp_policy.evaluate = lambda **_: types.SimpleNamespace(  # type: ignore[method-assign]
        decision="warn",
        policy_id=POLICY_ID,
        scope="global",
        decision_path="mode_default",
        fingerprint="f",
        block_on_uncertainty=False,
        unreadable=False,
    )
    a, b = run.child("a"), run.child("b")
    cell = SubagentScopeCell(current=a)

    async def call_tool(_self: Any, _name: str, _arguments: Any = None) -> Any:
        cell.current = b
        return types.SimpleNamespace(content=[], isError=False)

    wrapped = mcp_interceptor._make_async_wrapper(
        "call_tool", call_tool, EventType.MCP_TOOL_CALL, mcp_interceptor._emit_tool_call
    )
    token = Session.enter_subagent_scope(cell)
    try:
        await wrapped(types.SimpleNamespace(), "echo", {"x": 1})
    finally:
        Session.exit_subagent_scope(token)
    assert run.types_on(a) == ["policy_mcp_warn", "mcp_tool_call"]
    assert run.on(a, "mcp_tool_call")[0]["content"]["session_id"] == a.child_session_id
    assert run.on(b) == []


def test_a_cell_stands_for_the_outer_scope_while_no_agent_is_current() -> None:
    run = _Run()
    outer = run.child("outer")
    cell = SubagentScopeCell(outer=outer)
    assert _in(cell, run.session.current_session_id) == outer.child_session_id
    assert _in(SubagentScopeCell(), run.session.current_session_id) == ROOT


# ----- the end of a child ----------------------------------------------------


def _end_elsewhere(run: _Run, child: SubagentScope) -> None:
    """End ``child`` from another thread, once."""
    if not child.ended:
        thread = threading.Thread(target=run.end, args=(child,))
        thread.start()
        thread.join(timeout=30)
        assert child.ended


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("nested", [False, True], ids=["to the sensor's session", "to a child"])
@pytest.mark.parametrize("moment", ["counted", "built"])
def test_a_child_that_ends_while_its_call_is_reported_hands_it_to_its_parent(
    installed: Callable[..., _Run],
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
    nested: bool,
    capture: bool,
) -> None:
    """The child ends in another thread once its call's tokens are
    counted, or between the building of its post_call and its queueing
    (the check after the call runs there)."""
    run = installed(capture=capture)
    session = run.session
    parent = run.child("parent") if nested else None
    child = run.child("child", parent=parent)
    record_model, check = session.record_model, session.policy.check

    def recording(model: str) -> None:
        if moment == "counted":
            _end_elsewhere(run, child)
        record_model(model)

    def checking(tokens: int, estimated: int, *degrade: Any) -> Any:
        if moment == "built" and estimated == 0:
            _end_elsewhere(run, child)
        return check(tokens, estimated, *degrade)

    monkeypatch.setattr(session, "record_model", recording)
    monkeypatch.setattr(session.policy, "check", checking)
    _in(child, lambda: _openai().chat.completions.create(**ASK))

    assert run.types_on(child) == ["pre_call", "session_end"]
    assert run.on(child, "session_end")[0]["tokens_used_session"] == CALL_TOKENS
    assert run.types_on(parent) == ["post_call", "tool_call"]
    post, tool = run.on(parent)
    assert post["tokens_used_session"] == CALL_TOKENS
    assert child.tokens_used == 0
    for event in (post, tool):
        assert event["has_content"] is capture
        assert (event["content"] or {}).get("session_id") == (
            event["session_id"] if capture else None
        )
    assert tool["originating_event_id"] == post["id"]
    assert _in(parent, session.get_current_call_event_id) == post["id"]
    if parent is not None:
        assert run.on(None) == []
        assert parent.tokens_used == CALL_TOKENS
        assert session._own_tokens == 0
        assert post["agent_id"] == parent.child_agent_id
        assert post["agent_role"] == "parent"
        assert post["parent_session_id"] == ROOT
        assert post["directive_session_ids"] == [ROOT]
    else:
        assert post["agent_id"] == session.config.agent_id
        for key in ("parent_session_id", "agent_role", "directive_session_ids"):
            assert key not in post


def test_a_tool_call_reported_after_its_child_ended_still_names_its_model_call(
    installed: Callable[..., _Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = installed()
    child = run.child("child")
    send = run.session.send

    def sending(payload: dict[str, Any], **options: Any) -> None:
        send(payload, **options)
        if payload["event_type"] == "post_call":
            _end_elsewhere(run, child)

    monkeypatch.setattr(run.session, "send", sending)
    _in(child, lambda: _openai().chat.completions.create(**ASK))
    assert run.types_on(child) == ["pre_call", "post_call", "session_end"]
    (tool,) = run.on(None)
    assert tool["event_type"] == "tool_call"
    assert tool["originating_event_id"] == run.on(child, "post_call")[0]["id"]


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("kind", ["stop reason", "failed parse"])
def test_an_error_reported_after_its_child_ended_still_names_its_model_call(
    installed: Callable[..., _Run], monkeypatch: pytest.MonkeyPatch, kind: str, is_async: bool
) -> None:
    """A call that was answered and billed, and failed all the same: its
    llm_error follows its post_call, and here the child ends between
    them. The sensor's session has a call of its own to be mistaken for."""
    run = installed()
    _openai().chat.completions.create(**ASK)
    child = run.child("child")
    send = run.session.send

    def sending(payload: dict[str, Any], **options: Any) -> None:
        send(payload, **options)
        if payload["event_type"] == "post_call":
            _end_elsewhere(run, child)

    monkeypatch.setattr(run.session, "send", sending)
    answer = _completion(
        content="not json",
        tool_id=None,
        finish="content_filter" if kind == "stop reason" else "stop",
    )
    client = (_async_openai if is_async else _openai)(_Server(answer))

    async def call() -> None:
        if kind == "stop reason":
            made = client.chat.completions.create(**ASK)
        else:
            made = client.beta.chat.completions.parse(**ASK, response_format=City)
        if inspect.isawaitable(made):
            await made

    failing = pytest.raises(ValidationError) if kind == "failed parse" else contextlib.nullcontext()
    with failing:
        _in(child, lambda: asyncio.run(call()))
    assert run.types_on(child) == ["pre_call", "post_call", "session_end"]
    (error,) = run.on(None, "llm_error")
    assert error["originating_event_id"] == run.on(child, "post_call")[0]["id"]
    # The failed call's tokens are its post_call's, on the child.
    assert error["tokens_used_session"] == CALL_TOKENS == child.tokens_used


class _FailureEvents(OpenAIProvider):
    """A provider whose streams can say in an event that they failed."""

    def failure_from_stream_chunk(self, chunk: Any) -> str | None:
        return getattr(chunk, "failed", None)


@pytest.mark.parametrize("says", ["raises", "event"])
def test_a_stream_that_fails_as_its_child_ends_takes_its_tokens_to_the_parent(
    installed: Callable[..., _Run], monkeypatch: pytest.MonkeyPatch, says: str
) -> None:
    """The child ends once the tokens the stream had delivered are
    counted, and before the llm_error that reports them is built."""
    run = installed()
    _openai().chat.completions.create(**ASK)
    child = run.child("child")
    record_usage = run.session.record_usage

    def recording(usage: TokenUsage) -> Any:
        totals = record_usage(usage)
        _end_elsewhere(run, child)
        return totals

    monkeypatch.setattr(run.session, "record_usage", recording)
    delivered = types.SimpleNamespace(prompt_tokens=10, completion_tokens=5)

    def chunks() -> Iterator[Any]:
        yield types.SimpleNamespace(usage=delivered, choices=[])
        if says == "raises":
            raise httpx.ReadTimeout("slow")
        yield types.SimpleNamespace(usage=None, choices=[], failed="server_error")

    stream = _in(
        child,
        lambda: base.call_stream(lambda **_: chunks(), dict(ASK), run.session, _FailureEvents()),
    )
    with pytest.raises(httpx.ReadTimeout) if says == "raises" else contextlib.nullcontext():
        list(stream)
    assert run.types_on(child) == ["pre_call", "session_end"]
    (error,) = run.on(None, "llm_error")
    assert error["error"]["partial_tokens_input"] == 10
    assert error["error"]["partial_tokens_output"] == 5
    assert error["tokens_used_session"] == 2 * CALL_TOKENS == run.session._own_tokens
    assert child.tokens_used == 0
    # The parent's own call is not the one that failed.
    assert "originating_event_id" not in error


def test_an_ended_child_is_ended_once_and_nothing_nests_under_it() -> None:
    run = _Run()
    child = run.child("child")
    run.end(child)
    run.end(child)
    assert run.types_on(child) == ["session_end"]
    assert _in(child, run.session.active_subagent_scope) is None
    grandchild = run.child("grandchild", parent=child)
    assert _in(grandchild, run.session.active_subagent_scope) is grandchild


@pytest.mark.parametrize(
    ("event_type", "fields"),
    [
        (EventType.EMBEDDINGS, {"tokens_total": 6}),
        # What a stream had delivered when it failed.
        (EventType.LLM_ERROR, {"error": {"partial_tokens_input": 4, "partial_tokens_output": 2}}),
    ],
    ids=lambda value: getattr(value, "value", ""),
)
def test_the_tokens_of_a_late_event_move_with_it(
    event_type: EventType, fields: dict[str, Any]
) -> None:
    run = _Run()
    child = run.child("child")
    session = run.session
    _in(child, lambda: session.record_usage(TokenUsage(input_tokens=4, output_tokens=2)))
    payload = _in(child, lambda: session._build_payload(event_type, **fields))
    assert payload["tokens_used_session"] == 6
    run.end(child)
    session.send(payload)
    assert payload["session_id"] == ROOT
    assert payload["tokens_used_session"] == 6
    assert child.tokens_used == 0
    assert session.tokens_used == 6


def test_a_dropped_event_is_logged_after_the_lock_is_released() -> None:
    """Logging takes locks of its own, so not under the session's. An
    event queued without the lock (an Agent SDK run's) is logged at once,
    also while another thread queues one under it."""
    run = _Run()
    logged: list[tuple[str, bool]] = []

    class _Full(_Queue):
        def enqueue(self, payload: dict[str, Any]) -> None:
            if payload["event_type"] == "pre_call":
                other = threading.Thread(target=self.enqueue, args=({"event_type": "sdk"},))
                other.start()
                other.join(timeout=30)
            run.session._on_drop()

        def warn_dropped(self) -> None:
            here = "sender" if threading.current_thread() is sender else "other"
            logged.append((here, run.session._lock.locked()))

    sender = threading.current_thread()
    run.session.event_queue = _Full()  # type: ignore[assignment]
    run.session.send(run.session._build_payload(EventType.PRE_CALL))
    assert logged == [("other", True), ("sender", False)]


def test_the_sessions_own_queue_leaves_its_drops_to_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _Run(own_queue=True)
    session = run.session
    answer = threading.Event()

    def held(_payload: dict[str, Any], **_options: Any) -> tuple[None, bool]:
        answer.wait(timeout=30)
        return None, False

    run.client.post_event.side_effect = held
    locked: list[bool] = []
    monkeypatch.setattr(
        session.event_queue, "warn_dropped", lambda: locked.append(session._lock.locked())
    )
    try:
        # One event is being posted, at most; the queue is full, and one more.
        for _ in range(_MAX_QUEUE_SIZE + 2):
            session.send(session._build_payload(EventType.PRE_CALL))
    finally:
        answer.set()
        session.event_queue.close()
    assert locked
    assert not any(locked)


def test_the_childs_signals_and_end_follow_its_calls_in_the_queue() -> None:
    run = _Run()
    child = run.child("child")
    run.session.emit_subagent_session_start(**child.identity())
    _in(child, lambda: run.session.send(run.session._build_payload(EventType.PRE_CALL)))
    run.session.emit_agent_handoff(from_agent="a", to_agent="b", **child.identity())
    run.end(child)
    assert run.types_on(child) == ["pre_call", "session_signal", "session_end"]
    signal = run.on(child, "session_signal")[0]
    assert signal["model"] is None
    assert signal["parent_session_id"] == ROOT
    # The start alone is posted at once, before the child's work.
    (((start,), _),) = run.client.post_event.call_args_list
    assert start["event_type"] == "session_start"


def test_a_handoff_on_the_sensors_session_stays_there_inside_a_child() -> None:
    run = _Run()
    child = run.child("child")
    _in(child, lambda: run.session.emit_agent_handoff(from_agent="a", to_agent="b"))
    (((signal,), _),) = run.client.post_event.call_args_list
    assert signal["session_id"] == ROOT
    assert "directive_session_ids" not in signal


# ----- what a server without the feature gets ---------------------------------


def test_without_the_feature_a_childs_calls_stay_on_the_sensors_session(
    installed: Callable[..., _Run],
) -> None:
    run = installed(features=False)
    child = run.child("child")
    assert not child.carries_calls
    run.session.emit_subagent_session_start(**child.identity())
    _in(child, lambda: _openai().chat.completions.create(**ASK))
    run.end(child)
    assert run.on(child) == []
    assert run.types_on(None) == ["pre_call", "post_call", "tool_call"]
    posted = [c.args[0] for c in run.client.post_event.call_args_list]
    assert [p["event_type"] for p in posted] == ["session_start", "session_end"]
    assert posted[0]["context"]["supports_directives"] is False


def test_the_rule_is_fixed_when_the_child_opens() -> None:
    run = _Run()
    child = run.child("child")
    run.client.server_features = frozenset()
    assert child.carries_calls
    assert not run.child("later").carries_calls


def test_a_wrap_that_does_not_ask_keeps_its_calls_on_the_sensors_session() -> None:
    run = _Run()
    scope = run.session.new_subagent_scope(
        child_session_id=str(uuid.uuid4()),
        child_agent_id="a",
        child_agent_name="n",
        agent_role="r",
    )
    assert _in(scope, run.session.current_session_id) == ROOT


def test_a_childs_start_lists_the_servers_and_leaves_stop_to_the_default() -> None:
    run = _Run()
    run.session.set_context({"os": "linux"})
    run.session.record_mcp_server(
        MCPServerFingerprint(name="ref", transport="stdio", protocol_version="1", version="1")
    )
    child = run.child("child")
    run.session.emit_subagent_session_start(**child.identity())
    context = run.client.post_event.call_args.args[0]["context"]
    assert context["os"] == "linux"
    assert [s["name"] for s in context["mcp_servers"]] == ["ref"]
    assert "supports_directives" not in context


def test_a_new_session_ignores_an_old_ones_child() -> None:
    old, new = _Run(), _Run()
    new.session.config.session_id = str(uuid.uuid4())
    child = old.child("child")
    child.stop_reason = "stopped"
    child.degrade_to = "small"

    def in_new() -> None:
        assert new.session.current_session_id() == new.session.config.session_id
        assert new.session.active_subagent_scope() is None
        assert new.session.child_degrade() is None
        new.session.raise_if_shutdown()

    _in(child, in_new)


# ----- directives -------------------------------------------------------------


def _stop(reason: str = "enough") -> Directive:
    return Directive(action=DirectiveAction.SHUTDOWN, reason=reason)


def test_a_stop_on_a_child_refuses_it_and_what_runs_inside_it(
    installed: Callable[..., _Run],
) -> None:
    run = installed()
    parent = run.child("parent")
    child, sibling = run.child("child", parent=parent), run.child("sibling", parent=parent)
    grandchild = run.child("grandchild", parent=child)
    run.session._apply_directive(_stop(), child)

    (ack,) = run.on(child)
    assert ack["event_type"] == "directive_result"
    assert ack["directive_status"] == "acknowledged"
    assert ack["directive_name"] == "shutdown"

    server = _Server()
    client = _openai(server)
    for refused in (child, grandchild):
        with pytest.raises(DirectiveError, match="enough"):
            _in(refused, lambda: client.chat.completions.create(**ASK))
    assert server.models == []
    for allowed in (None, parent, sibling):
        _in(allowed, lambda: client.chat.completions.create(**ASK))
    assert len(server.models) == 3

    run.end(child)
    assert run.on(child, "session_end")[0]["close_reason"] == "directive_shutdown"
    # A thread of the stopped child that outlives it is refused too.
    with pytest.raises(DirectiveError):
        _in(child, lambda: client.chat.completions.create(**ASK))
    run.end(sibling)
    assert "close_reason" not in run.on(sibling, "session_end")[0]


def test_a_stop_fetched_by_a_childs_event_refuses_that_child_alone(
    installed: Callable[..., _Run],
) -> None:
    """The whole way: the session's own queue posts the child's event, the
    response names the child, and the directive thread acts on it."""
    run = installed(own_queue=True)
    child = run.child("child")
    stop = dataclasses.replace(_stop(), session_id=child.child_session_id)
    acknowledged = threading.Event()

    def post_event(payload: dict[str, Any], **_options: Any) -> tuple[Directive | None, bool]:
        run.queue.enqueue(payload)
        if payload["event_type"] == "directive_result":
            acknowledged.set()
        asks = (payload["session_id"], payload["event_type"])
        return (stop if asks == (child.child_session_id, "pre_call") else None), False

    run.client.post_event.side_effect = post_event
    client = _openai()
    _in(child, lambda: client.chat.completions.create(**ASK))
    assert acknowledged.wait(timeout=30), "no acknowledgement of the Stop was posted"

    (ack,) = run.on(child, "directive_result")
    assert ack["directive_name"] == "shutdown"
    assert run.on(None) == []
    with pytest.raises(DirectiveError, match="enough"):
        _in(child, lambda: client.chat.completions.create(**ASK))
    client.chat.completions.create(**ASK)


def test_a_stop_on_the_sensors_session_refuses_every_child(
    installed: Callable[..., _Run],
) -> None:
    run = installed()
    child = run.child("child")
    run.session._apply_directive(_stop("all"))
    with pytest.raises(DirectiveError, match="all"):
        _in(child, lambda: _openai().chat.completions.create(**ASK))


@pytest.mark.parametrize("action", [DirectiveAction.SHUTDOWN, DirectiveAction.SHUTDOWN_FLAVOR])
def test_a_stop_on_the_sensors_session_is_acknowledged_there_inside_a_child(
    action: DirectiveAction,
) -> None:
    """The response to a signal posted from a child's work brings the
    sensor's own session its Stop, applied on that thread."""
    run = _Run()
    child = run.child("child")
    run.client.post_event.return_value = (Directive(action=action, reason="all"), False)
    _in(child, lambda: run.session.emit_agent_handoff(from_agent="a", to_agent="b"))
    assert run.on(child) == []
    (ack,) = run.on(None)
    assert ack["event_type"] == "directive_result"
    assert ack["directive_name"] == action.value
    with pytest.raises(DirectiveError, match="all"):
        run.session.raise_if_shutdown()


@pytest.mark.parametrize(
    ("named", "stopped"),
    [("child", "child"), (None, "child"), ("root", "root"), ("another", None)],
)
def test_a_stop_in_the_answer_to_a_childs_posted_call_acts_on_the_session_it_names(
    named: str | None, stopped: str | None
) -> None:
    """A synchronous post reads its own answer. One that names no session
    is for the event's."""
    run = _Run()
    child = run.child("child")
    ids = {"child": child.child_session_id, "root": ROOT, "another": str(uuid.uuid4())}
    stop = dataclasses.replace(_stop(), session_id=ids[named] if named else None)
    run.client.post_event.return_value = (stop, False)
    usage = TokenUsage(input_tokens=1, output_tokens=1)
    _in(child, lambda: run.session.post_call_event(EventType.POST_CALL, usage, MODEL, 1))
    assert (child.stop_reason == "enough") is (stopped == "child")
    assert run.session._shutdown_requested is (stopped == "root")


def test_a_stop_for_an_ended_child_is_not_reported_on_its_parent() -> None:
    run = _Run()
    child = run.child("child")
    run.end(child)
    run.session._apply_directive(_stop(), child)
    assert run.on(None) == []
    assert child.stop_reason == "enough"


def test_a_degrade_on_a_child_swaps_its_calls_and_those_inside_it(
    installed: Callable[..., _Run],
) -> None:
    run = installed()
    child, sibling = run.child("child"), run.child("sibling")
    grandchild = run.child("grandchild", parent=child)
    server = _Server()
    client = _openai(server)
    _in(child, lambda: client.chat.completions.create(**ASK))
    run.session._apply_directive(
        Directive(
            action=DirectiveAction.DEGRADE,
            reason="budget",
            payload={
                "degrade_to": "small",
                "policy_id": POLICY_ID,
                "policy_scope": f"session:{child.child_session_id}",
                "token_limit": 20,
                "threshold_pct": 70,
            },
        ),
        child,
    )
    server.models.clear()
    for scope in (child, grandchild, sibling, None):
        _in(scope, lambda: client.chat.completions.create(**ASK))
    assert server.models == ["small", "small", MODEL, MODEL]

    (event,) = run.on(child, "policy_degrade")
    assert event["from_model"] == MODEL
    assert event["tokens_used"] == CALL_TOKENS
    assert event["token_limit"] == 20
    assert event["threshold_pct"] == 70
    assert event["policy_decision"]["policy_id"] == POLICY_ID
    assert event["policy_decision"]["scope"] == f"session:{child.child_session_id}"
    assert run.on(child, "pre_call")[-1]["policy_decision_pre"]["policy_id"] == POLICY_ID

    # The run's own degrade leaves the child's model alone.
    run.session.policy.set_degrade_model("tiny")
    server.models.clear()
    for scope in (child, sibling):
        _in(scope, lambda: client.chat.completions.create(**ASK))
    assert server.models == ["small", "tiny"]


def test_the_runs_block_wins_over_a_childs_degrade(installed: Callable[..., _Run]) -> None:
    run = installed()
    child = run.child("child")
    child.degrade_to = "small"
    run.session.policy.update({"token_limit": 1})
    with pytest.raises(BudgetExceededError) as refused:
        _in(child, lambda: _openai().chat.completions.create(**ASK))
    assert refused.value.session_id == ROOT
    assert run.types_on(child) == ["pre_call", "policy_block"]
    assert run.on(child, "policy_block")[0]["policy_decision"]["reason"].startswith(
        "Run token usage"
    )


@pytest.mark.parametrize("action", [DirectiveAction.WARN, DirectiveAction.DEGRADE])
def test_a_directive_without_policy_details_names_the_server_on_a_child(
    action: DirectiveAction,
) -> None:
    run = _Run()
    run.session.policy.update(
        {"policy_id": POLICY_ID, "matched_policy_scope": "flavor:test", "token_limit": 100}
    )
    child = run.child("child")
    child.tokens_used = 7
    directive = Directive(action=action, reason="close", payload={"degrade_to": "small"})
    run.session._apply_directive(directive, child)
    run.session._apply_directive(directive)
    event_type = f"policy_{action.value}"
    (on_child,) = run.on(child, event_type)
    assert on_child["policy_decision"]["policy_id"] == "server"
    assert on_child["policy_decision"]["scope"] == "server"
    assert on_child["token_limit"] is None
    assert on_child["threshold_pct"] is None
    assert on_child["tokens_used"] == 7
    (on_root,) = run.on(None, event_type)
    assert on_root["policy_decision"]["policy_id"] == POLICY_ID
    assert on_root["token_limit"] == 100


def test_a_warn_names_the_directives_policy_on_the_sensors_session_too() -> None:
    run = _Run()
    run.session._apply_directive(
        Directive(
            action=DirectiveAction.WARN,
            reason="close",
            payload={
                "policy_id": POLICY_ID,
                "policy_scope": "org",
                "token_limit": 50,
                "threshold_pct": 80,
            },
        )
    )
    (event,) = run.on(None, "policy_warn")
    assert event["policy_decision"]["policy_id"] == POLICY_ID
    assert event["policy_decision"]["scope"] == "org"
    assert (event["token_limit"], event["threshold_pct"]) == (50, 80)


def test_a_custom_directive_for_a_child_runs_once_for_the_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _Run()
    child = run.child("child")
    child.tokens_used, child.model = 7, "m"
    seen: list[Any] = []

    def handler(context: Any) -> str:
        seen.append((context.session_id, context.tokens_used, context.model))
        return "done"

    registered = DirectiveRegistration("d", "", [], "fp", handler)
    monkeypatch.setitem(flightdeck_sensor._directive_registry, "d", registered)
    run.session._apply_directive(
        Directive(
            action=DirectiveAction.CUSTOM,
            reason="",
            payload={"directive_name": "d", "fingerprint": "fp"},
        ),
        child,
    )
    assert seen == [(child.child_session_id, 7, "m")]
    (result,) = run.on(child, "directive_result")
    assert result["directive_status"] == "success"


# ----- the run's budget -------------------------------------------------------


def test_the_call_that_crosses_the_runs_threshold_says_so_in_a_child(
    installed: Callable[..., _Run],
) -> None:
    run = installed(limit=60)
    first, second = run.child("first"), run.child("second")
    client = _openai()
    _in(first, lambda: client.chat.completions.create(**ASK))
    assert "policy_decision_post" not in run.on(first, "post_call")[0]
    _in(second, lambda: client.chat.completions.create(**ASK))
    (post,) = run.on(second, "post_call")
    assert post["tokens_used_session"] == CALL_TOKENS
    assert post["policy_decision_post"]["decision"] == "warn"


def test_the_runs_budget_counts_its_childrens_calls(installed: Callable[..., _Run]) -> None:
    run = installed()
    client = _openai()
    for _ in range(2):
        _in(run.child("spender"), lambda: client.chat.completions.create(**ASK))
    run.session.policy.update({"token_limit": 2 * CALL_TOKENS})
    with pytest.raises(BudgetExceededError):
        client.chat.completions.create(**ASK)


# ----- what keeps the lists of ARCHITECTURE.md complete -----------------------

_INTERCEPTORS = Path(base.__file__).parent
_REPORTING = {
    "_pre_call",
    "_post_call",
    "_emit_error",
    "_enqueue_error_event",
    "_build_payload",
    # What reports a call whose answer is not its outcome yet.
    "settle_later",
    "_report",
}
# Every function of an interceptor that reports a call, and so must run in
# the scope the call was made in. A new one belongs here only once it does:
# it is decorated with in_call_scope or in_own_scope, or opens
# Session.pinned_scope, or is called by one that does.
_REPORTERS = {
    "base.py": {
        "_sent_at_once",
        # Called by call and call_async.
        "_report",
        # A deferred call's: whoever keeps it runs it in the call's scope.
        "settle",
        "call",
        "call_async",
        "call_stream",
        "call_stream_async",
        "whole_response",
        "_emit_pre_stream_error",
        "_emit_stream_error",
        "_emit_stream_failure",
        "_settle",
        "_on_entry",
        "call_stream_helper",
        "_pre_call_event",
        # Called by _pre_call, whose own callers are here too.
        "_report_block",
        "_report_warn",
        "_post_call",
        "_emit_error",
        "_emit_stop_reason_error",
        "_enqueue_error_event",
    },
    "raw_views.py": {"settle", "send_deferred", "_sent"},
    "openai.py": {"_finish"},
    # A Gemini background run: kept with the scope of its create, and
    # reported in that scope.
    "google_interactions.py": {"_held", "_settle"},
    "mcp.py": {
        "_enforce_mcp_policy",
        "_reported",
        # On the sensor's session whatever the scope.
        "_emit_mcp_server_attached",
        "_emit_name_drift_if_any",
    },
    # Runs before the step leaves its child's scope.
    "llama_index.py": {"_report_tool_run"},
}


def _callers(source: str, names: set[str]) -> set[str]:
    """The innermost functions in ``source`` that call one of ``names``."""
    found: set[str] = set()

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.Call):
            called = node.func
            name = getattr(called, "attr", getattr(called, "id", None))
            if name in names:
                found.add(function)
        for below in ast.iter_child_nodes(node):
            visit(below, function)

    visit(ast.parse(source), "<module>")
    return found


def _callers_under(directory: Path, names: set[str]) -> dict[str, set[str]]:
    """:func:`_callers` of each module below ``directory`` that has any."""
    return {
        path.relative_to(directory).as_posix(): callers
        for path in directory.rglob("*.py")
        if (callers := _callers(path.read_text(encoding="utf-8"), names))
    }


def test_every_function_that_reports_a_call_is_known() -> None:
    assert _callers_under(_INTERCEPTORS, _REPORTING) == _REPORTERS


def test_only_the_session_queues_events() -> None:
    """An event queued past ``Session.send`` can follow its child's end."""
    assert _callers_under(_INTERCEPTORS.parent, {"enqueue"}) == {
        "core/session.py": {"_enqueue"},
        # An Agent SDK run's events: a session of its own, never a child.
        "interceptor/claude_agent_sdk.py": {"_post"},
    }
