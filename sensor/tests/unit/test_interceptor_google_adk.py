"""The Google ADK wrap.

Driven with ADK's own runners, agents, workflow agents and ``AgentTool``
over a scripted model (a ``BaseLlm`` subclass that answers from a list),
so the plugin callbacks, the task layout of each runtime and the nested
runs under test are ADK's own. The sensor's child sessions and signals
are read from the control-plane client's posts. No request leaves the
process.

ADK is imported lazily (``adk`` fixture): importing it at module load
would put it in ``sys.modules`` for the framework-attribution tests
collected after this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import weakref
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

import flightdeck_sensor
from flightdeck_sensor.core.exceptions import DirectiveError
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import SensorConfig
from flightdeck_sensor.interceptor import google_adk as wrap
from flightdeck_sensor.transport.client import ControlPlaneClient
from tests.unit._child_process import run_python

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Iterator

ROOT = "22222222-2222-4222-8222-222222222222"
# The sensor session of a second init() after a teardown.
SECOND_ROOT = "33333333-3333-4333-8333-333333333333"
PARENT_NAME = "adk-parent"
APP = "adk_test"
USER = "tester"
# How long a test waits for the posts a run's end queued (they run in the
# loop's executor and take microseconds against the mocked client).
POSTS_SETTLED_S = 5.0
# The bound on a child Python process (a sensor import, init() and
# patch(), an ADK import): seconds normally; past this it has hung, and
# the test fails with its output rather than holding the run.
SUBPROCESS_TIMEOUT_S = 120
# The bound on a parallel branch's wait for the others at a _Meet: the
# branches start within milliseconds of each other, so one still alone
# after this ran them one after another, and the test fails instead of
# hanging.
MEET_BOUND_S = 30.0
# The bound on a live run whose consumer leaves: tens of milliseconds
# normally; past this it waits on something that never came.
LIVE_BOUND_S = 30.0
# What the scripted model answers when its script is used up.
DEFAULT_ANSWER = "done"


# ----------------------------------------------------------------------
# Scaffolding
# ----------------------------------------------------------------------


def _session(*, capture_prompts: bool = True, session_id: str = ROOT) -> tuple[Session, MagicMock]:
    config = SensorConfig(
        server="http://localhost:4000/ingest",
        token="tok",
        agent_id="44444444-4444-4444-4444-444444444444",
        agent_name=PARENT_NAME,
        user_name="tester",
        hostname="host1",
        client_type="flightdeck_sensor",
        agent_flavor="playground-test",
        agent_type="coding",
        session_id=session_id,
        capture_prompts=capture_prompts,
        quiet=True,
    )
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.return_value = (None, False)
    session = Session(config=config, client=client, event_queue=MagicMock())
    session.policy = PolicyCache(token_limit=None, block_at_pct=100)
    return session, client


class _Hold:
    """A scripted model step that holds its call until the call is
    cancelled, and says when it has started."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()

    async def hold(self) -> None:
        self.entered.set()
        await asyncio.Event().wait()


class _Waiting:
    """A scripted live-connection step that sends nothing: it says that the
    agent has taken what the script sent before it and is back waiting on
    its connection, and the connection stays open there."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()

    async def wait(self) -> None:
        self.reached.set()
        await asyncio.Event().wait()


class _Meet:
    """A scripted model step shared by concurrent calls: each waits until
    all ``parties`` have arrived, so every one is under way before any
    ends."""

    def __init__(self, parties: int) -> None:
        self.parties = parties
        self.arrived = 0
        self.all_here = asyncio.Event()

    async def meet(self) -> None:
        self.arrived += 1
        if self.arrived >= self.parties:
            self.all_here.set()
        try:
            await asyncio.wait_for(self.all_here.wait(), MEET_BOUND_S)
        except TimeoutError as exc:
            raise AssertionError(
                f"{self.arrived} of {self.parties} branches ran: not at the same time"
            ) from exc


class _Call:
    """A scripted model step that calls a function (a tool, an AgentTool,
    ``transfer_to_agent``)."""

    def __init__(self, name: str, **args: Any) -> None:
        self.name = name
        self.args = args


class ADK:
    """The ADK names the tests use, imported once ADK is available."""

    def __init__(self) -> None:
        from google.adk.agents import LlmAgent, LoopAgent, ParallelAgent, SequentialAgent
        from google.adk.agents.live_request_queue import LiveRequestQueue
        from google.adk.apps import App
        from google.adk.models.base_llm import BaseLlm
        from google.adk.models.base_llm_connection import BaseLlmConnection
        from google.adk.models.llm_response import LlmResponse
        from google.adk.plugins.base_plugin import BasePlugin
        from google.adk.runners import InMemoryRunner, Runner
        from google.adk.sessions.in_memory_session_service import InMemorySessionService
        from google.adk.tools.agent_tool import AgentTool
        from google.genai import types

        self.LlmAgent, self.LoopAgent = LlmAgent, LoopAgent
        self.ParallelAgent, self.SequentialAgent = ParallelAgent, SequentialAgent
        self.App, self.BasePlugin, self.AgentTool = App, BasePlugin, AgentTool
        self.InMemoryRunner, self.Runner = InMemoryRunner, Runner
        self.InMemorySessionService = InMemorySessionService
        self.LiveRequestQueue = LiveRequestQueue
        self.types = types

        class Scripted(BaseLlm):
            """Answers each model call with the next scripted step: text,
            a function call, an exception to raise, or a wait."""

            model: str = "scripted"
            script: list[Any] = []

            async def generate_content_async(  # type: ignore[override]
                self, llm_request: Any, stream: bool = False
            ) -> Any:
                step = self.script.pop(0) if self.script else DEFAULT_ANSWER
                if isinstance(step, _Hold):
                    await step.hold()
                if isinstance(step, _Meet):
                    await step.meet()
                    step = DEFAULT_ANSWER
                if isinstance(step, BaseException):
                    raise step
                if isinstance(step, _Call):
                    part = types.Part.from_function_call(name=step.name, args=step.args)
                else:
                    part = types.Part.from_text(text=step)
                yield LlmResponse(content=types.Content(role="model", parts=[part]))

        self.Scripted = Scripted

        def part(step: Any) -> Any:
            if isinstance(step, _Call):
                return types.Part.from_function_call(name=step.name, args=step.args)
            return types.Part.from_text(text=step)

        class Connection(BaseLlmConnection):
            """A live connection that answers the first user content with its
            script, then completes the turn and stays open until the run
            closes it."""

            def __init__(self, script: list[Any]) -> None:
                self.script = script
                self.asked = asyncio.Event()

            async def send_history(self, history: list[Any]) -> None:
                if history and history[-1].role == "user":
                    self.asked.set()

            async def send_content(self, content: Any) -> None:
                self.asked.set()

            async def send_realtime(self, blob: Any) -> None:
                return None

            async def receive(self) -> Any:
                await self.asked.wait()
                for step in self.script:
                    if isinstance(step, _Hold):
                        await step.hold()
                    if isinstance(step, _Waiting):
                        await step.wait()
                    yield LlmResponse(content=types.Content(role="model", parts=[part(step)]))
                yield LlmResponse(turn_complete=True)
                await asyncio.Event().wait()

            async def close(self) -> None:
                return None

        class LiveScripted(BaseLlm):
            """A model with a scripted live connection (``connect``) and no
            request-response calls."""

            model: str = "live-scripted"
            script: list[Any] = []

            async def generate_content_async(  # type: ignore[override]
                self, llm_request: Any, stream: bool = False
            ) -> Any:
                raise NotImplementedError("a live-only model")
                yield

            @contextlib.asynccontextmanager
            async def connect(self, llm_request: Any) -> Any:  # type: ignore[override]
                yield Connection(list(self.script))

        self.LiveScripted = LiveScripted

    def agent(self, name: str, *script: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("description", name)
        return self.LlmAgent(name=name, model=self.Scripted(script=list(script)), **kwargs)

    def live_agent(self, name: str, *script: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("description", name)
        return self.LlmAgent(name=name, model=self.LiveScripted(script=list(script)), **kwargs)

    def message(self, text: str) -> Any:
        return self.types.Content(role="user", parts=[self.types.Part.from_text(text=text)])


@pytest.fixture
def adk() -> ADK:
    pytest.importorskip("google.adk.runners")
    return ADK()


@pytest.fixture
def patched(adk: ADK, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Session, MagicMock]]:
    """The wrap installed, a sensor session active."""
    session, client = _session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    wrap.patch_google_adk(quiet=True)
    try:
        yield session, client
    finally:
        wrap.unpatch_google_adk()


async def _consume(
    runner: Any,
    adk: ADK,
    *,
    text: str = "hello",
    close_after: int | None = None,
    run_config: Any = None,
) -> list[Any]:
    session = await runner.session_service.create_session(app_name=APP, user_id=USER)
    events = []
    agen = runner.run_async(
        user_id=USER,
        session_id=session.id,
        new_message=adk.message(text),
        run_config=run_config,
    )
    try:
        async for event in agen:
            events.append(event)
            if close_after is not None and len(events) >= close_after:
                break
    finally:
        await agen.aclose()
    return events


def _run(adk: ADK, root: Any, **kwargs: Any) -> list[Any]:
    runner = adk.InMemoryRunner(agent=root, app_name=APP)
    return asyncio.run(_consume(runner, adk, **kwargs))


async def _until_held(hold: _Hold, task: asyncio.Task[Any]) -> None:
    """Wait until the run's held model call is under way; a run that ends
    first fails the test instead of leaving it waiting."""
    entered = asyncio.create_task(hold.entered.wait())
    await asyncio.wait({entered, task}, return_when=asyncio.FIRST_COMPLETED)
    if not entered.done():
        entered.cancel()
        raise AssertionError(f"the run ended before its held call: {task!r}")


def _posted(session: Session, client: MagicMock) -> list[dict[str, Any]]:
    assert session.wait_child_posts(POSTS_SETTLED_S)
    return [c.args[0] for c in client.post_event.call_args_list]


def _children(posts: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Each child's start and end, by role, in the order they started:
    {role: [{"id", "parent", "start", "end"}, ...]}."""
    out: dict[str, list[dict[str, Any]]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for p in posts:
        if p["session_id"] == ROOT:
            continue
        if p["event_type"] == "session_start":
            entry = {"id": p["session_id"], "parent": p["parent_session_id"], "start": p}
            entry["end"] = None
            by_id[p["session_id"]] = entry
            out.setdefault(p["agent_role"], []).append(entry)
        elif p["event_type"] == "session_end":
            by_id[p["session_id"]]["end"] = p
    return out


def _one(children: dict[str, list[dict[str, Any]]], role: str) -> dict[str, Any]:
    entries = children[role]
    assert len(entries) == 1, entries
    return entries[0]


def _handoffs(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        p for p in posts if p["event_type"] == "session_signal" and p["signal"] == "agent_handoff"
    ]


def _order(posts: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """The child posts in order, each as (kind, role)."""
    out = []
    for p in posts:
        if p["session_id"] == ROOT and p["event_type"] != "session_signal":
            continue
        kind = p["event_type"] if p["event_type"] != "session_signal" else p["signal"]
        out.append((kind, p.get("agent_role") or ""))
    return out


def _closed(entry: dict[str, Any]) -> bool:
    end = entry["end"]
    return end is not None and "state" not in end


def _errored(entry: dict[str, Any], error_type: str) -> bool:
    end = entry["end"]
    return end is not None and end.get("state") == "error" and end["error"]["type"] == error_type


def get_weather(city: str) -> dict[str, str]:
    """The weather in a city."""
    return {"city": city, "weather": "sunny"}


def broken_tool(x: str) -> dict[str, str]:
    """A tool that fails."""
    raise ValueError("the tool failed")


# ----------------------------------------------------------------------
# Session trees
# ----------------------------------------------------------------------


def test_transfer_opens_a_child_and_reports_the_hand_off_on_the_root(
    adk: ADK, patched: Any
) -> None:
    session, client = patched
    b = adk.agent("b_agent", "from b")
    root = adk.agent("root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b])
    _run(adk, root)
    posts = _posted(session, client)
    children = _children(posts)
    assert set(children) == {"b_agent"}, "the root agent is the sensor's session"
    b_child = _one(children, "b_agent")
    assert b_child["parent"] == ROOT
    assert _closed(b_child)
    (handoff,) = _handoffs(posts)
    assert handoff["session_id"] == ROOT
    assert handoff["signal_data"] == {"from": "root_agent", "to": "b_agent"}


def test_a_transferring_child_is_closed_when_the_run_ends(adk: ADK, patched: Any) -> None:
    session, client = patched
    d = adk.agent("d_agent", "from d")
    b = adk.agent("b_agent", _Call("transfer_to_agent", agent_name="d_agent"), sub_agents=[d])
    root = adk.agent("root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b])
    _run(adk, root)
    posts = _posted(session, client)
    children = _children(posts)
    b_child, d_child = _one(children, "b_agent"), _one(children, "d_agent")
    assert b_child["parent"] == ROOT
    assert d_child["parent"] == b_child["id"], "the nearest ancestor with an open child"
    assert _closed(b_child) and _closed(d_child)
    handoffs = _handoffs(posts)
    assert [(h["session_id"], h["signal_data"]) for h in handoffs] == [
        (ROOT, {"from": "root_agent", "to": "b_agent"}),
        (b_child["id"], {"from": "b_agent", "to": "d_agent"}),
    ]
    order = _order(posts)
    # b gets no after_agent once it transfers: its end comes at the run's
    # end, after its hand-off and after d's own end.
    assert order.index(("agent_handoff", "b_agent")) < order.index(("session_end", "b_agent"))
    assert order.index(("session_end", "d_agent")) < order.index(("session_end", "b_agent"))


def test_agent_tool_nests_under_the_caller(adk: ADK, patched: Any) -> None:
    session, client = patched
    c = adk.agent("c_agent", "from c")
    root = adk.agent(
        "root_agent",
        _Call("c_agent", request="q"),
        _Call("get_weather", city="Paris"),
        "final",
        tools=[adk.AgentTool(c), get_weather],
    )
    _run(adk, root)
    posts = _posted(session, client)
    children = _children(posts)
    assert set(children) == {"c_agent"}, "a function tool opens no child"
    assert _one(children, "c_agent")["parent"] == ROOT
    assert _closed(_one(children, "c_agent"))
    assert not _handoffs(posts)


def test_nested_agent_tools_nest_under_each_caller(adk: ADK, patched: Any) -> None:
    session, client = patched
    inner = adk.agent("inner_agent", "from inner")
    mid = adk.agent(
        "mid_agent", _Call("inner_agent", request="q"), "mid done", tools=[adk.AgentTool(inner)]
    )
    root = adk.agent(
        "root_agent", _Call("mid_agent", request="q"), "final", tools=[adk.AgentTool(mid)]
    )
    _run(adk, root)
    children = _children(_posted(session, client))
    mid_child, inner_child = _one(children, "mid_agent"), _one(children, "inner_agent")
    assert mid_child["parent"] == ROOT
    assert inner_child["parent"] == mid_child["id"]
    assert _closed(mid_child) and _closed(inner_child)


def test_agent_tool_without_plugins_is_still_observed(adk: ADK, patched: Any) -> None:
    session, client = patched
    c = adk.agent("c_agent", "from c")
    root = adk.agent(
        "root_agent",
        _Call("c_agent", request="q"),
        "final",
        tools=[adk.AgentTool(c, include_plugins=False)],
    )
    _run(adk, root)
    children = _children(_posted(session, client))
    assert _one(children, "c_agent")["parent"] == ROOT


def test_sequential_sub_agents_are_children_and_the_workflow_is_not(adk: ADK, patched: Any) -> None:
    session, client = patched
    a, b = adk.agent("a_agent", "from a"), adk.agent("b_agent", "from b")
    _run(adk, adk.SequentialAgent(name="pipeline", sub_agents=[a, b]))
    posts = _posted(session, client)
    children = _children(posts)
    assert set(children) == {"a_agent", "b_agent"}
    assert {_one(children, r)["parent"] for r in children} == {ROOT}
    assert _order(posts) == [
        ("session_start", "a_agent"),
        ("session_end", "a_agent"),
        ("session_start", "b_agent"),
        ("session_end", "b_agent"),
    ]


def test_parallel_branches_are_open_at_once_under_the_same_parent(adk: ADK, patched: Any) -> None:
    session, client = patched
    meet = _Meet(2)
    a, b = adk.agent("a_agent", meet), adk.agent("b_agent", meet)
    _run(adk, adk.ParallelAgent(name="fan_out", sub_agents=[a, b]))
    posts = _posted(session, client)
    children = _children(posts)
    assert set(children) == {"a_agent", "b_agent"}
    assert {_one(children, r)["parent"] for r in children} == {ROOT}
    kinds = [kind for kind, _ in _order(posts)]
    assert kinds[:2] == ["session_start", "session_start"], "both open before either ends"


def test_a_parallel_inside_an_agent_tool_nests_under_the_tool_agent(adk: ADK, patched: Any) -> None:
    session, client = patched
    a, b = adk.agent("a_agent", "from a"), adk.agent("b_agent", "from b")
    fan_out = adk.ParallelAgent(name="fan_out", sub_agents=[a, b], description="fan out")
    lead = adk.agent(
        "lead_agent", _Call("fan_out", request="q"), "done", tools=[adk.AgentTool(fan_out)]
    )
    outer = adk.agent(
        "outer_agent", _Call("lead_agent", request="q"), "final", tools=[adk.AgentTool(lead)]
    )
    _run(adk, outer)
    children = _children(_posted(session, client))
    lead_child = _one(children, "lead_agent")
    assert "fan_out" not in children
    assert _one(children, "a_agent")["parent"] == lead_child["id"]
    assert _one(children, "b_agent")["parent"] == lead_child["id"]


def test_each_loop_iteration_is_a_new_child(adk: ADK, patched: Any) -> None:
    session, client = patched
    a = adk.agent("a_agent", "one", "two")
    _run(adk, adk.LoopAgent(name="loop", sub_agents=[a], max_iterations=2))
    posts = _posted(session, client)
    entries = _children(posts)["a_agent"]
    assert len(entries) == 2
    assert entries[0]["id"] != entries[1]["id"]
    assert all(_closed(e) and e["parent"] == ROOT for e in entries)
    assert _order(posts) == [
        ("session_start", "a_agent"),
        ("session_end", "a_agent"),
        ("session_start", "a_agent"),
        ("session_end", "a_agent"),
    ]


def test_the_consumer_never_runs_in_a_child_scope(adk: ADK, patched: Any) -> None:
    """A workflow agent runs its sub-agents on the consumer's own task:
    the child's scope is set around each step of the run and left before
    each event reaches the consumer."""
    session, _ = patched
    a, b = adk.agent("a_agent", "from a"), adk.agent("b_agent", "from b")
    root = adk.SequentialAgent(name="pipeline", sub_agents=[a, b])
    seen: list[Any] = []

    async def main() -> None:
        runner = adk.InMemoryRunner(agent=root, app_name=APP)
        adk_session = await runner.session_service.create_session(app_name=APP, user_id=USER)
        async for _ in runner.run_async(
            user_id=USER, session_id=adk_session.id, new_message=adk.message("hi")
        ):
            seen.append(session.active_subagent_scope())
        seen.append(session.active_subagent_scope())

    asyncio.run(main())
    assert len(seen) > 1
    assert seen == [None] * len(seen)


def test_a_workflow_opens_no_child_and_its_agents_do(adk: ADK, patched: Any) -> None:
    """ADK 2's graph Workflow is not an agent: it opens no child, and each
    agent it runs as a node opens one under the sensor's session."""
    from google.adk.workflow import START, Workflow

    session, client = patched
    w1, w2 = adk.agent("w1_agent", "one"), adk.agent("w2_agent", "two")
    runner = adk.Runner(
        node=Workflow(name="flow", edges=[(START, w1, w2)]),
        app_name=APP,
        session_service=adk.InMemorySessionService(),
    )
    asyncio.run(_consume(runner, adk))
    posts = _posted(session, client)
    children = _children(posts)
    assert set(children) == {"w1_agent", "w2_agent"}
    assert {_one(children, r)["parent"] for r in children} == {ROOT}
    assert all(_closed(_one(children, r)) for r in children)


# ----------------------------------------------------------------------
# run_live, over a scripted live connection
# ----------------------------------------------------------------------


def _live_tree(adk: ADK, *b_script: Any) -> Any:
    b = adk.live_agent("b_agent", *b_script)
    return adk.live_agent(
        "root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b]
    )


def _live_view(event: Any) -> tuple[str, str | None, bool]:
    text = event.content.parts[0].text if event.content and event.content.parts else None
    return event.author, text, bool(event.get_function_calls())


async def _consume_live(runner: Any, adk: ADK, *, until_text_from: str) -> list[Any]:
    """A live run's events until ``until_text_from`` says something; the
    request queue is closed then and the run's stream with it."""
    adk_session = await runner.session_service.create_session(app_name=APP, user_id=USER)
    queue = adk.LiveRequestQueue()
    queue.send_content(adk.message("hi"))
    seen = []
    async with contextlib.aclosing(
        runner.run_live(user_id=USER, session_id=adk_session.id, live_request_queue=queue)
    ) as agen:
        async for event in agen:
            seen.append(_live_view(event))
            if event.author == until_text_from and seen[-1][1]:
                queue.close()
                break
    return seen


def test_run_live_is_watched_and_its_events_unchanged(
    adk: ADK, monkeypatch: pytest.MonkeyPatch
) -> None:
    unpatched = asyncio.run(
        _consume_live(
            adk.InMemoryRunner(agent=_live_tree(adk, "from b"), app_name=APP),
            adk,
            until_text_from="b_agent",
        )
    )
    session, client = _session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    wrap.patch_google_adk(quiet=True)
    try:
        runner = adk.InMemoryRunner(agent=_live_tree(adk, "from b"), app_name=APP)
        patched = asyncio.run(_consume_live(runner, adk, until_text_from="b_agent"))
    finally:
        wrap.unpatch_google_adk()
    assert patched == unpatched
    assert unpatched[-1] == ("b_agent", "from b", False)
    posts = _posted(session, client)
    b_child = _one(_children(posts), "b_agent")
    assert b_child["parent"] == ROOT and _closed(b_child)
    (handoff,) = _handoffs(posts)
    assert handoff["signal_data"] == {"from": "root_agent", "to": "b_agent"}


@pytest.mark.parametrize("closes", [True, False], ids=["aclosing", "plain loop"])
@pytest.mark.parametrize(
    "leaves", ["cancelled", "a sibling fails", "timed out", "breaks", "raises"]
)
def test_a_live_consumer_that_leaves_while_handling_an_event(
    adk: ADK, patched: Any, leaves: str, closes: bool
) -> None:
    """The consumer awaits something of its own for an event (a websocket
    send) while the agent waits on its live connection, and leaves from
    there. ADK closes the run by cancelling the agent either way: the child
    ends in error when the consumer's task was cancelled, and normally when
    the consumer chose to leave. A plain loop's stream is closed by the
    event loop in another task, once the consumer is gone: a cancelled
    consumer is known there too, but ``asyncio.timeout`` has taken its
    cancellation back by then, so that one ends normally."""
    session, client = patched
    waiting = _Waiting()
    runner = adk.InMemoryRunner(agent=_live_tree(adk, "from b", waiting), app_name=APP)
    handling = asyncio.Event()
    deadlines: list[Any] = []

    async def on_b_event() -> bool:
        handling.set()
        if leaves in ("cancelled", "a sibling fails", "timed out"):
            await asyncio.Event().wait()
        await waiting.reached.wait()
        if leaves == "raises":
            raise LookupError("the application's own")
        return True

    async def consume() -> None:
        adk_session = await runner.session_service.create_session(app_name=APP, user_id=USER)
        queue = adk.LiveRequestQueue()
        queue.send_content(adk.message("hi"))
        run = {"user_id": USER, "session_id": adk_session.id, "live_request_queue": queue}
        async with asyncio.timeout(None) as deadline:
            deadlines.append(deadline)
            if closes:
                async with contextlib.aclosing(runner.run_live(**run)) as events:
                    async for event in events:
                        if event.author == "b_agent" and await on_b_event():
                            break
            else:
                async for event in runner.run_live(**run):
                    if event.author == "b_agent" and await on_b_event():
                        break

    async def leave() -> None:
        await handling.wait()
        await waiting.reached.wait()
        raise ConnectionError("the sibling's own")

    async def in_a_group() -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(consume())
            group.create_task(leave())

    async def main() -> None:
        async with asyncio.timeout(LIVE_BOUND_S):
            await consumed()
            # The event loop closes the stream a plain loop dropped in a
            # task of its own, and ADK's tasks end with it.
            while adks := asyncio.all_tasks() - {asyncio.current_task()}:
                await asyncio.wait(adks)

    async def consumed() -> None:
        if leaves == "a sibling fails":
            with pytest.raises(ExceptionGroup):
                await in_a_group()
            return
        task = asyncio.create_task(consume())
        await handling.wait()
        if leaves in ("cancelled", "timed out"):
            await waiting.reached.wait()
        if leaves == "cancelled":
            task.cancel()
        elif leaves == "timed out":
            deadlines[0].reschedule(asyncio.get_running_loop().time())
        (result,) = await asyncio.gather(task, return_exceptions=True)
        expected = {
            "cancelled": asyncio.CancelledError,
            "timed out": TimeoutError,
            "breaks": type(None),
            "raises": LookupError,
        }[leaves]
        assert type(result) is expected

    asyncio.run(main())
    child = _one(_children(_posted(session, client)), "b_agent")
    cancelled = leaves in ("cancelled", "a sibling fails") or (leaves == "timed out" and closes)
    if cancelled:
        assert _errored(child, "CancelledError")
    else:
        assert _closed(child)


@pytest.mark.parametrize("closes", [True, False], ids=["aclosing", "plain loop"])
@pytest.mark.parametrize("leaves", ["breaks", "raises", "cancelled"])
@pytest.mark.parametrize("depth", [1, 2], ids=["an AgentTool", "an AgentTool in an AgentTool"])
def test_a_live_consumer_that_leaves_while_an_agent_tool_runs(
    adk: ADK, patched: Any, leaves: str, closes: bool, depth: int
) -> None:
    """ADK runs the tool's agent in a run of its own, inside the live run,
    and cancels it with the live run: it ends as the live run's own agents
    do, normally when the consumer chose to leave and in error when the
    consumer was cancelled."""
    session, client = patched
    hold = _Hold()
    agent = adk.agent("inner_agent", hold)
    if depth == 2:
        agent = adk.agent(
            "mid_agent", _Call("inner_agent", request="q"), tools=[adk.AgentTool(agent)]
        )
    root = adk.live_agent(
        "root_agent", _Call(agent.name, request="q"), tools=[adk.AgentTool(agent)]
    )
    runner = adk.InMemoryRunner(agent=root, app_name=APP)
    nested_runs = asyncio.Event()

    async def on_event(event: Any) -> bool:
        if not event.get_function_calls():
            return False
        await hold.entered.wait()
        nested_runs.set()
        if leaves == "cancelled":
            await asyncio.Event().wait()
        if leaves == "raises":
            raise LookupError("the application's own")
        return True

    async def consume() -> None:
        adk_session = await runner.session_service.create_session(app_name=APP, user_id=USER)
        queue = adk.LiveRequestQueue()
        queue.send_content(adk.message("hi"))
        run = {"user_id": USER, "session_id": adk_session.id, "live_request_queue": queue}
        if closes:
            async with contextlib.aclosing(runner.run_live(**run)) as events:
                async for event in events:
                    if await on_event(event):
                        break
        else:
            async for event in runner.run_live(**run):
                if await on_event(event):
                    break

    async def main() -> None:
        async with asyncio.timeout(LIVE_BOUND_S):
            task = asyncio.create_task(consume())
            await nested_runs.wait()
            if leaves == "cancelled":
                task.cancel()
            (result,) = await asyncio.gather(task, return_exceptions=True)
            expected = {
                "cancelled": asyncio.CancelledError,
                "breaks": type(None),
                "raises": LookupError,
            }[leaves]
            assert type(result) is expected
            while adks := asyncio.all_tasks() - {asyncio.current_task()}:
                await asyncio.wait(adks)

    asyncio.run(main())
    children = _children(_posted(session, client))
    assert set(children) == {"inner_agent", agent.name}
    for role in children:
        child = _one(children, role)
        if leaves == "cancelled":
            assert _errored(child, "CancelledError"), role
        else:
            assert _closed(child), role


def test_a_run_that_outlived_the_run_around_it_is_not_ended_by_its_close() -> None:
    """Only while the outer run closes is a cancellation inside it the
    consumer's choice: one that comes later is the nested run's own."""

    def run(outer: Any = None) -> Any:
        return wrap._Run(
            _session()[0], root_name="r", nested=False, parent=None, incoming=None, outer=outer
        )

    outer = run()
    nested = run(run(outer))
    assert not nested.left_by_choice()
    outer.closing = True
    assert nested.left_by_choice()
    outer.close_all(None)
    assert not nested.left_by_choice()


def test_noting_the_consumer_does_not_keep_its_task() -> None:
    """A stream that notes its consumer, as a run does, is not what keeps a
    failed consumer alive: with the stream in one of the frames the failure
    keeps, the task is freed once nobody holds it, without a garbage
    collection. (A stream of its own: ADK's tasks can hold the consumer's.)"""

    async def stream() -> Any:
        consumer = wrap._Consumer()
        while True:
            consumer.reading()
            yield "event"

    async def fails(events: Any) -> None:
        async for _ in events:
            raise LookupError("the application's own")

    async def main() -> bool:
        task = asyncio.create_task(fails(stream()))
        await asyncio.wait({task})
        task.exception()
        gone = weakref.ref(task)
        gc.disable()
        try:
            del task
            return gone() is None
        finally:
            gc.enable()

    assert asyncio.run(main())


def test_a_run_that_ended_leaves_no_callback_on_its_consumers_task(adk: ADK, patched: Any) -> None:
    def noted() -> int:
        callbacks = getattr(asyncio.current_task(), "_callbacks", None) or ()
        owners = [getattr(callback, "__self__", None) for callback, _context in callbacks]
        return sum(isinstance(owner, wrap._Consumer) for owner in owners)

    async def main() -> tuple[set[int], int]:
        runner = adk.InMemoryRunner(agent=adk.agent("root_agent", "hi"), app_name=APP)
        adk_session = await runner.session_service.create_session(app_name=APP, user_id=USER)
        during = {
            noted()
            async for _ in runner.run_async(
                user_id=USER, session_id=adk_session.id, new_message=adk.message("hi")
            )
        }
        return during, noted()

    assert asyncio.run(main()) == ({1}, 0)


def test_a_live_run_that_times_out_ends_the_open_child_in_error(adk: ADK, patched: Any) -> None:
    session, client = patched
    hold = _Hold()
    runner = adk.InMemoryRunner(agent=_live_tree(adk, hold), app_name=APP)
    deadlines: list[Any] = []

    async def consume() -> None:
        async with asyncio.timeout(None) as deadline:
            deadlines.append(deadline)
            await _consume_live(runner, adk, until_text_from="nobody")

    async def main() -> None:
        task = asyncio.create_task(consume())
        await _until_held(hold, task)
        # The deadline passes now: the run is timed out as asyncio.timeout
        # times anything out, by cancelling it.
        deadlines[0].reschedule(asyncio.get_running_loop().time())
        with pytest.raises(TimeoutError):
            await task

    asyncio.run(main())
    assert _errored(_one(_children(_posted(session, client)), "b_agent"), "CancelledError")


# ----------------------------------------------------------------------
# A run reported twice
# ----------------------------------------------------------------------


@pytest.fixture
def exports_to(adk: ADK, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Give the process a tracer provider that sends its spans, ADK's among
    them, to OTLP exporters with these endpoints, in batches as ADK's own
    setup does unless ``batched`` is false."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import (
        BatchSpanProcessor,
        SimpleSpanProcessor,
        SpanExporter,
        SpanExportResult,
    )

    monkeypatch.setattr(wrap, "_double_count_checked", False)
    providers: list[Any] = []

    def _set(
        *endpoints: Any,
        module: str = "opentelemetry.exporter.otlp.proto.http",
        batched: bool = True,
    ) -> None:
        provider = TracerProvider(shutdown_on_exit=False)
        providers.append(provider)
        processor = BatchSpanProcessor if batched else SimpleSpanProcessor
        for endpoint in endpoints:
            cls = type(
                "OTLPSpanExporter",
                (SpanExporter,),
                {"__module__": module, "export": lambda _self, _spans: SpanExportResult.SUCCESS},
            )
            exporter = cls()
            exporter._endpoint = endpoint
            provider.add_span_processor(processor(exporter))
        monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)

    try:
        yield _set
    finally:
        for provider in providers:
            provider.shutdown()


def _double_count_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and "counted twice" in r.getMessage()
    ]


@pytest.mark.parametrize(
    "endpoints",
    [
        ["http://localhost:4000/ingest/v1/traces"],
        ["http://127.0.0.1:4000/ingest/v1/traces"],
        ["https://otel.example.com/v1/traces", "http://localhost:4000/ingest/v1/traces"],
        [None],
    ],
    ids=["this server", "its loopback address", "a second exporter", "unreadable"],
)
def test_a_run_adk_also_exports_to_this_server_warns_once(
    adk: ADK, patched: Any, exports_to: Any, caplog: pytest.LogCaptureFixture, endpoints: list[Any]
) -> None:
    exports_to(*endpoints)
    with caplog.at_level(logging.WARNING):
        _run(adk, adk.agent("root_agent", "one"))
        _run(adk, adk.agent("root_agent", "two"))
    (warning,) = _double_count_warnings(caplog)
    assert "issues/279" in warning
    assert (endpoints[-1] or "an endpoint the sensor cannot read") in warning


@pytest.mark.parametrize("host", ["localhost:4000", "collector.example:4318"])
def test_the_log_has_no_credential_of_an_exporters_endpoint(
    adk: ADK, patched: Any, exports_to: Any, caplog: pytest.LogCaptureFixture, host: str
) -> None:
    exports_to(f"http://otel:PLANTED@{host}/v1/traces?key=PLANTED")
    with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"):
        _run(adk, adk.agent("root_agent", "one"))
    assert f"http://{host}/v1/traces" in caplog.text
    assert "PLANTED" not in caplog.text


def test_an_exporter_that_sends_each_span_at_once_is_seen(
    adk: ADK, patched: Any, exports_to: Any, caplog: pytest.LogCaptureFixture
) -> None:
    exports_to("http://localhost:4000/ingest/v1/traces", batched=False)
    with caplog.at_level(logging.WARNING):
        _run(adk, adk.agent("root_agent", "one"))
    assert len(_double_count_warnings(caplog)) == 1


def test_a_wrap_installed_again_warns_again(
    adk: ADK, patched: Any, exports_to: Any, caplog: pytest.LogCaptureFixture
) -> None:
    exports_to("http://localhost:4000/ingest/v1/traces")
    with caplog.at_level(logging.WARNING):
        _run(adk, adk.agent("root_agent", "one"))
        wrap.unpatch_google_adk()
        wrap.patch_google_adk(quiet=True)
        _run(adk, adk.agent("root_agent", "two"))
    assert len(_double_count_warnings(caplog)) == 2


@pytest.mark.parametrize("case", ["another host", "no exporter", "another exporter"])
def test_a_run_not_exported_to_this_server_does_not_warn(
    adk: ADK, patched: Any, exports_to: Any, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    here = "http://localhost:4000/ingest/v1/traces"
    if case == "another host":
        exports_to("https://otel.example.com/v1/traces")
    elif case == "no exporter":
        exports_to()
    else:
        exports_to(here, module="my_app.tracing")
    with caplog.at_level(logging.WARNING):
        _run(adk, adk.agent("root_agent", "one"))
    assert _double_count_warnings(caplog) == []


def test_a_double_count_check_that_fails_leaves_the_run(
    adk: ADK, patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wrap, "_double_count_checked", False)
    monkeypatch.setattr(wrap, "_otlp_exporters", _raising)
    assert _texts(_run(adk, adk.agent("root_agent", "one"))) == [("root_agent", "one")]


# ----------------------------------------------------------------------
# Errors, cancellation, early close
# ----------------------------------------------------------------------


def test_a_tool_error_ends_the_agent_child_in_error(adk: ADK, patched: Any) -> None:
    session, client = patched
    worker = adk.agent("worker_agent", _Call("broken_tool", x="1"), tools=[broken_tool])
    root = adk.agent(
        "root_agent", _Call("worker_agent", request="q"), tools=[adk.AgentTool(worker)]
    )
    with pytest.raises(ValueError, match="the tool failed"):
        _run(adk, root)
    worker_child = _one(_children(_posted(session, client)), "worker_agent")
    assert _errored(worker_child, "ValueError")
    assert worker_child["end"]["error"]["message"] == "the tool failed"


def test_a_model_error_in_a_transferred_agent_ends_its_child_in_error(
    adk: ADK, patched: Any
) -> None:
    session, client = patched
    b = adk.agent("b_agent", RuntimeError("model down"))
    root = adk.agent("root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b])
    with pytest.raises(RuntimeError, match="model down"):
        _run(adk, root)
    assert _errored(_one(_children(_posted(session, client)), "b_agent"), "RuntimeError")


@pytest.mark.parametrize("workflow", [False, True], ids=["node-runtime", "workflow-runtime"])
def test_a_cancelled_run_ends_the_open_child_in_error(
    adk: ADK, patched: Any, workflow: bool
) -> None:
    session, client = patched
    hold = _Hold()
    b = adk.agent("b_agent", hold)
    if workflow:
        root = adk.SequentialAgent(name="pipeline", sub_agents=[b])
    else:
        root = adk.agent(
            "root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b]
        )

    async def main() -> None:
        runner = adk.InMemoryRunner(agent=root, app_name=APP)
        task = asyncio.create_task(_consume(runner, adk))
        await _until_held(hold, task)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert _errored(_one(_children(_posted(session, client)), "b_agent"), "CancelledError")


def test_an_early_close_closes_the_open_child(adk: ADK, patched: Any) -> None:
    session, client = patched
    a, b = adk.agent("a_agent", "from a"), adk.agent("b_agent", "from b")
    _run(adk, adk.SequentialAgent(name="pipeline", sub_agents=[a, b]), close_after=1)
    children = _children(_posted(session, client))
    assert set(children) == {"a_agent"}
    assert _closed(_one(children, "a_agent")), "closed by the run's end, without after_agent"


def test_a_directive_error_from_the_model_reaches_the_caller_unwrapped(
    adk: ADK, patched: Any
) -> None:
    session, client = patched
    b = adk.agent("b_agent", DirectiveError("shutdown", "stopped"))
    root = adk.agent("root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b])
    with pytest.raises(DirectiveError):
        _run(adk, root)
    assert _errored(_one(_children(_posted(session, client)), "b_agent"), "DirectiveError")


def test_a_run_started_after_a_shutdown_raises_before_any_child(adk: ADK, patched: Any) -> None:
    session, client = patched
    session._shutdown_requested = True
    b = adk.agent("b_agent", "from b")
    root = adk.agent("root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b])
    with pytest.raises(DirectiveError):
        _run(adk, root)
    assert not _children(_posted(session, client))


# ----------------------------------------------------------------------
# Plugins, patching
# ----------------------------------------------------------------------


def _recording_plugin(adk: ADK, name: str, seen: list[str]) -> Any:
    class Recorder(adk.BasePlugin):  # type: ignore[misc, name-defined]
        async def before_agent_callback(self, *, agent: Any, callback_context: Any) -> None:
            seen.append(f"{name}:{agent.name}")

    return Recorder(name=name)


def test_user_plugins_are_kept_on_the_app_path(adk: ADK, patched: Any) -> None:
    session, client = patched
    seen: list[str] = []
    user = _recording_plugin(adk, "user_plugin", seen)
    b = adk.agent("b_agent", "from b")
    root = adk.agent("root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b])
    app = adk.App(name=APP, root_agent=root, plugins=[user])
    runner = adk.Runner(app=app, session_service=adk.InMemorySessionService())
    asyncio.run(_consume(runner, adk))
    assert [p.name for p in runner.plugin_manager.plugins] == [wrap.PLUGIN_NAME, "user_plugin"]
    assert app.plugins == [user], "the App's own list is left as given"
    assert seen == ["user_plugin:root_agent", "user_plugin:b_agent"]
    assert _one(_children(_posted(session, client)), "b_agent")["parent"] == ROOT


def test_user_plugins_are_kept_on_the_deprecated_runner_path(adk: ADK, patched: Any) -> None:
    session, client = patched
    seen: list[str] = []
    user = _recording_plugin(adk, "user_plugin", seen)
    b = adk.agent("b_agent", "from b")
    root = adk.agent("root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b])
    runner = adk.InMemoryRunner(agent=root, app_name=APP, plugins=[user])
    asyncio.run(_consume(runner, adk))
    assert [p.name for p in runner.plugin_manager.plugins] == [wrap.PLUGIN_NAME, "user_plugin"]
    assert seen == ["user_plugin:root_agent", "user_plugin:b_agent"]
    assert set(_children(_posted(session, client))) == {"b_agent"}


def test_patch_is_idempotent_and_unpatch_restores_the_runner(adk: ADK) -> None:
    runner_cls = adk.Runner
    originals = {name: runner_cls.__dict__[name] for name in ("__init__", "run_async", "run_live")}
    wrap.patch_google_adk(quiet=True)
    once = {name: runner_cls.__dict__[name] for name in originals}
    wrap.patch_google_adk(quiet=True)
    try:
        assert {name: runner_cls.__dict__[name] for name in originals} == once
        assert all(once[name] is not originals[name] for name in originals)
        b = adk.agent("b_agent", "from b")
        assert wrap._has_plugin(adk.InMemoryRunner(agent=b, app_name=APP))
    finally:
        wrap.unpatch_google_adk()
    assert {name: runner_cls.__dict__[name] for name in originals} == originals
    wrap.unpatch_google_adk()
    b = adk.agent("b_agent", "from b")
    assert not wrap._has_plugin(adk.InMemoryRunner(agent=b, app_name=APP))


def test_a_runner_built_before_patch_is_not_observed(
    adk: ADK, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, client = _session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    b = adk.agent("b_agent", "from b")
    root = adk.agent("root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b])
    runner = adk.InMemoryRunner(agent=root, app_name=APP)
    wrap.patch_google_adk(quiet=True)
    try:
        asyncio.run(_consume(runner, adk))
    finally:
        wrap.unpatch_google_adk()
    assert not _posted(session, client), "the documented limit: no plugin, no children"


def test_the_plugin_does_nothing_without_a_session(
    adk: ADK, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, client = _session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    wrap.patch_google_adk(quiet=True)
    try:
        b = adk.agent("b_agent", "from b")
        root = adk.agent(
            "root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b]
        )
        runner = adk.InMemoryRunner(agent=root, app_name=APP)
        monkeypatch.setattr(flightdeck_sensor, "_session", None)
        events = asyncio.run(_consume(runner, adk))
    finally:
        wrap.unpatch_google_adk()
    assert events[-1].content.parts[0].text == "from b"
    assert not client.post_event.called


def test_a_runner_reports_to_the_session_active_at_each_run(
    adk: ADK, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runner built in one session, the sensor torn down and initialised
    again: its runs report to the session active when each run starts, and
    to none while there is none, the run unaffected."""
    first, first_client = _session()
    monkeypatch.setattr(flightdeck_sensor, "_session", first)
    wrap.patch_google_adk(quiet=True)
    try:
        transfer = _Call("transfer_to_agent", agent_name="b_agent")
        b = adk.agent("b_agent", "from b", "from b", "from b")
        root = adk.agent("root_agent", transfer, transfer, transfer, sub_agents=[b])
        runner = adk.InMemoryRunner(agent=root, app_name=APP)
        asyncio.run(_consume(runner, adk))
        monkeypatch.setattr(flightdeck_sensor, "_session", None)
        torn_down = asyncio.run(_consume(runner, adk))
        second, second_client = _session(session_id=SECOND_ROOT)
        monkeypatch.setattr(flightdeck_sensor, "_session", second)
        asyncio.run(_consume(runner, adk))
    finally:
        wrap.unpatch_google_adk()
    assert torn_down[-1].content.parts[0].text == "from b"
    first_posts = _posted(first, first_client)
    assert [p["parent_session_id"] for p in first_posts if p["event_type"] == "session_start"] == [
        ROOT
    ]
    second_posts = _posted(second, second_client)
    starts = [p for p in second_posts if p["event_type"] == "session_start"]
    assert [(p["agent_role"], p["parent_session_id"]) for p in starts] == [("b_agent", SECOND_ROOT)]
    (handoff,) = _handoffs(second_posts)
    assert handoff["session_id"] == SECOND_ROOT
    # Nothing from the torn-down run reached either session.
    assert len([p for p in first_posts if p["event_type"] == "session_start"]) == 1


def test_a_runner_kept_across_teardown_and_a_new_patch_reports_to_the_next_session(
    adk: ADK, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``teardown()`` unpatches ``Runner`` and the next ``patch()`` installs
    new run wrappers: a runner built in the first session keeps the
    sensor's plugin, its run with the SDK unpatched is the SDK's own, and
    its run after the new patch reports to the second session."""
    first, first_client = _session()
    monkeypatch.setattr(flightdeck_sensor, "_session", first)
    wrap.patch_google_adk(quiet=True)
    transfer = _Call("transfer_to_agent", agent_name="b_agent")
    b = adk.agent("b_agent", "from b", "from b", "from b")
    root = adk.agent("root_agent", transfer, transfer, transfer, sub_agents=[b])
    runner = adk.InMemoryRunner(agent=root, app_name=APP)
    try:
        asyncio.run(_consume(runner, adk))
    finally:
        wrap.unpatch_google_adk()
    monkeypatch.setattr(flightdeck_sensor, "_session", None)
    torn_down = asyncio.run(_consume(runner, adk))

    second, second_client = _session(session_id=SECOND_ROOT)
    monkeypatch.setattr(flightdeck_sensor, "_session", second)
    wrap.patch_google_adk(quiet=True)
    try:
        asyncio.run(_consume(runner, adk))
    finally:
        wrap.unpatch_google_adk()

    assert torn_down[-1].content.parts[0].text == "from b"
    first_starts = [p for p in _posted(first, first_client) if p["event_type"] == "session_start"]
    assert [p["parent_session_id"] for p in first_starts] == [ROOT]
    second_posts = _posted(second, second_client)
    starts = [p for p in second_posts if p["event_type"] == "session_start"]
    assert [(p["agent_role"], p["parent_session_id"]) for p in starts] == [("b_agent", SECOND_ROOT)]
    (handoff,) = _handoffs(second_posts)
    assert handoff["session_id"] == SECOND_ROOT


# ----------------------------------------------------------------------
# Fail open
# ----------------------------------------------------------------------


def _texts(events: list[Any]) -> list[tuple[str, str | None]]:
    return [
        (e.author, e.content.parts[0].text if e.content and e.content.parts else None)
        for e in events
    ]


def _scenario(adk: ADK) -> Any:
    c = adk.agent("c_agent", "from c")
    d = adk.agent("d_agent", _Call("c_agent", request="q"), "from d", tools=[adk.AgentTool(c)])
    return adk.agent("root_agent", _Call("transfer_to_agent", agent_name="d_agent"), sub_agents=[d])


def test_a_sensor_failure_in_every_callback_never_changes_the_run(
    adk: ADK, monkeypatch: pytest.MonkeyPatch
) -> None:
    unpatched = _texts(_run(adk, _scenario(adk)))

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("sensor bug")

    session, client = _session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    for name in ("_agent_started", "_agent_ended", "_event_seen"):
        monkeypatch.setattr(wrap, name, boom)
    wrap.patch_google_adk(quiet=True)
    try:
        assert _texts(_run(adk, _scenario(adk))) == unpatched
    finally:
        wrap.unpatch_google_adk()


def test_a_failing_post_never_changes_the_run_or_its_exception(adk: ADK, patched: Any) -> None:
    session, client = patched
    reported = _texts(_run(adk, _scenario(adk)))
    client.post_event.side_effect = RuntimeError("control plane down")
    assert _texts(_run(adk, _scenario(adk))) == reported
    b = adk.agent("b_agent", ValueError("model failed"))
    root = adk.agent("root_agent", _Call("transfer_to_agent", agent_name="b_agent"), sub_agents=[b])
    with pytest.raises(ValueError, match="model failed"):
        _run(adk, root)


def _raising_after(calls: int) -> Any:
    """A stand-in that answers None ``calls`` times, then raises."""
    seen = [0]

    def method(*args: Any, **kwargs: Any) -> Any:
        seen[0] += 1
        if seen[0] > calls:
            raise RuntimeError("sensor bug")
        return None

    return method


@pytest.mark.parametrize(
    ("method", "calls"),
    [("raise_if_shutdown", 0), ("active_subagent_scope", 1)],
    ids=["shutdown-check", "scope-read"],
)
def test_a_failure_in_the_run_wrapper_s_own_work_never_reaches_the_caller(
    adk: ADK, patched: Any, monkeypatch: pytest.MonkeyPatch, method: str, calls: int
) -> None:
    """Only the shutdown's DirectiveError leaves the run wrapper; any other
    failure of its own checks before and between steps leaves the run as
    unpatched."""
    session, _ = patched
    reported = _texts(_run(adk, _scenario(adk)))
    monkeypatch.setattr(session, method, _raising_after(calls))
    assert _texts(_run(adk, _scenario(adk))) == reported


def _raising(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("sensor bug")


def test_a_failing_scope_reset_still_takes_the_run_off_the_consumer(
    adk: ADK, patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step's scope reset and run reset are separate: one failing
    leaves the other done, so the consumer never runs inside the run."""
    reported = _texts(_run(adk, _scenario(adk)))
    monkeypatch.setattr(Session, "exit_subagent_scope", staticmethod(_raising))
    seen: list[Any] = []

    async def main() -> list[Any]:
        runner = adk.InMemoryRunner(agent=_scenario(adk), app_name=APP)
        adk_session = await runner.session_service.create_session(app_name=APP, user_id=USER)
        events = []
        async with contextlib.aclosing(
            runner.run_async(user_id=USER, session_id=adk_session.id, new_message=adk.message("hi"))
        ) as agen:
            async for event in agen:
                seen.append(wrap._RUN.get())
                events.append(event)
        return events

    assert _texts(asyncio.run(main())) == reported
    assert seen and seen == [None] * len(seen)


def test_a_failing_scope_restore_still_closes_the_child(
    adk: ADK, patched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent's end is queued before its caller's scope is restored, so
    a restore that fails leaves no child open."""
    session, client = patched

    def pipeline() -> Any:
        a, b = adk.agent("a_agent", "from a"), adk.agent("b_agent", "from b")
        return adk.SequentialAgent(name="pipeline", sub_agents=[a, b])

    reported = _texts(_run(adk, pipeline()))
    assert session.wait_child_posts(POSTS_SETTLED_S)
    client.post_event.reset_mock()
    monkeypatch.setattr(Session, "enter_subagent_scope", staticmethod(_raising))
    assert _texts(_run(adk, pipeline())) == reported
    children = _children(_posted(session, client))
    assert set(children) == {"a_agent", "b_agent"}
    assert all(_closed(_one(children, role)) for role in children)


# ----------------------------------------------------------------------
# Capture
# ----------------------------------------------------------------------


def test_capture_on_carries_the_messages(adk: ADK, patched: Any) -> None:
    session, client = patched
    a, b = adk.agent("a_agent", "answer a"), adk.agent("b_agent", "answer b")
    _run(adk, adk.SequentialAgent(name="pipeline", sub_agents=[a, b]), text="the question")
    children = _children(_posted(session, client))
    a_child, b_child = _one(children, "a_agent"), _one(children, "b_agent")
    assert a_child["start"]["incoming_message"]["body"] == "the question"
    assert "incoming_message" not in b_child["start"], "only a run's first child takes it"
    assert a_child["end"]["outgoing_message"]["body"] == "answer a"
    assert b_child["end"]["outgoing_message"]["body"] == "answer b"


def test_capture_off_sends_no_content(adk: ADK, monkeypatch: pytest.MonkeyPatch) -> None:
    session, client = _session(capture_prompts=False)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    wrap.patch_google_adk(quiet=True)
    try:
        worker = adk.agent("worker_agent", _Call("broken_tool", x="secret"), tools=[broken_tool])
        a = adk.agent("a_agent", "the secret answer")
        root = adk.agent(
            "root_agent",
            _Call("transfer_to_agent", agent_name="a_agent"),
            sub_agents=[a],
        )
        _run(adk, root, text="the secret question")
        lead = adk.agent(
            "lead_agent", _Call("worker_agent", request="secret"), tools=[adk.AgentTool(worker)]
        )
        with pytest.raises(ValueError):
            _run(adk, lead, text="the secret question")
    finally:
        wrap.unpatch_google_adk()
    posts = _posted(session, client)
    assert posts
    for p in posts:
        assert "incoming_message" not in p and "outgoing_message" not in p
        assert not p.get("has_content") and p.get("content") is None
    worker_end = _one(_children(posts), "worker_agent")["end"]
    assert worker_end["error"] == {"type": "ValueError"}
    assert "secret" not in repr(posts)


def test_the_plugin_reports_no_tool_calls(adk: ADK, patched: Any) -> None:
    session, client = patched
    c = adk.agent("c_agent", "from c")
    root = adk.agent(
        "root_agent",
        _Call("c_agent", request="q"),
        _Call("get_weather", city="Paris"),
        "final",
        tools=[adk.AgentTool(c), get_weather],
    )
    _run(adk, root)
    posts = _posted(session, client)
    queue = session.event_queue
    assert isinstance(queue, MagicMock)
    queued = [c.args[0]["event_type"] for c in queue.enqueue.call_args_list]
    assert "tool_call" not in queued
    assert {p["event_type"] for p in posts} <= {"session_start", "session_end", "session_signal"}


# ----------------------------------------------------------------------
# ADK's default Gemini model, through the google-genai patch
# ----------------------------------------------------------------------


def test_adk_gemini_calls_are_metered_once_each_in_the_agents_scope(
    adk: ADK, patched: tuple[Session, MagicMock]
) -> None:
    """ADK's ``Gemini`` model calls google-genai's ``aio.models``, which the
    google-genai patch meters: one ``post_call`` per request, on the
    sensor's session, made in the scope of the agent's child (an
    ``AgentTool``'s agent here), with its function calls as tool calls."""
    import json

    import httpx
    from google import genai
    from google.adk.models.google_llm import Gemini

    from flightdeck_sensor.interceptor import google_genai

    session, client = patched
    scopes: list[str | None] = []

    def gemini_api(request: httpx.Request) -> httpx.Response:
        scope = session.active_subagent_scope()
        scopes.append(scope.agent_role if scope is not None else None)
        body = json.loads(request.content)
        names = [
            d["name"] for t in body.get("tools", []) for d in t.get("functionDeclarations", [])
        ]
        last = body["contents"][-1]["parts"]
        if "c_agent" in names and not any("functionResponse" in p for p in last):
            parts: list[dict[str, Any]] = [
                {"functionCall": {"id": "call-c", "name": "c_agent", "args": {"request": "q"}}}
            ]
        else:
            parts = [{"text": "from c" if not names else "final"}]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2},
                "modelVersion": "gemini-3.1-flash-lite",
            },
        )

    transport = httpx.MockTransport(gemini_api)
    genai_client = genai.Client(
        api_key="test-key",
        http_options=adk.types.HttpOptions(
            httpx_async_client=httpx.AsyncClient(transport=transport)
        ),
    )

    def model() -> Any:
        return Gemini(model="gemini-3.1-flash-lite", client=genai_client)

    c = adk.LlmAgent(name="c_agent", description="c_agent", model=model())
    root = adk.LlmAgent(
        name="root_agent", description="root", model=model(), tools=[adk.AgentTool(c)]
    )
    google_genai.patch_google_genai(quiet=True)
    try:
        _run(adk, root)
    finally:
        google_genai.unpatch_google_genai()

    # Three requests: the root's call to the tool, the tool agent's answer,
    # the root's answer to the tool's result; each metered once.
    assert scopes == [None, "c_agent", None]
    queue = session.event_queue
    assert isinstance(queue, MagicMock)
    queued = [c.args[0] for c in queue.enqueue.call_args_list]
    post_calls = [p for p in queued if p["event_type"] == "post_call"]
    assert [p["session_id"] for p in post_calls] == [ROOT] * 3
    assert [p["provider"] for p in post_calls] == ["google"] * 3
    assert [(p["tokens_input"], p["tokens_output"]) for p in post_calls] == [(10, 2)] * 3
    assert [p["tool_name"] for p in queued if p["event_type"] == "tool_call"] == ["c_agent"]
    child = _one(_children(_posted(session, client)), "c_agent")
    assert child["parent"] == ROOT


def _interaction_events(answer: dict[str, Any]) -> bytes:
    """The event stream of an interaction of one step, a text or a
    function call, whose piece comes in one delta."""
    import json

    whole = {name: value for name, value in answer.items() if name != "steps"}
    (step,) = answer["steps"]
    if step["type"] == "function_call":
        start = {**step, "arguments": {}}
        delta = {"type": "arguments_delta", "arguments": json.dumps(step["arguments"])}
    else:
        start, delta = {"type": step["type"]}, step["content"][0]
    started = {**whole, "status": "in_progress", "usage": None}
    events: list[dict[str, Any]] = [
        {"event_type": "interaction.created", "interaction": started},
        {"event_type": "step.start", "index": 0, "step": start},
        {"event_type": "step.delta", "index": 0, "delta": delta},
        {"event_type": "step.stop", "index": 0},
        {"event_type": "interaction.completed", "interaction": whole},
    ]
    return b"".join(f"event: {e['event_type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
def test_adk_interactions_are_metered_once_each_in_the_agents_scope(
    adk: ADK, patched: tuple[Session, MagicMock], stream: bool
) -> None:
    """ADK's ``Gemini`` model with ``use_interactions_api`` calls
    google-genai's ``aio.interactions``: metered like its ``aio.models``
    calls, in both of ADK's streaming modes, with the content each request
    carried (a continued conversation sends its new turn only)."""
    import json

    import httpx
    from google import genai
    from google.adk.agents.run_config import RunConfig, StreamingMode
    from google.adk.models.google_llm import Gemini

    from flightdeck_sensor.interceptor import google_interactions

    session, client = patched
    scopes: list[str | None] = []
    bodies: list[dict[str, Any]] = []

    def gemini_api(request: httpx.Request) -> httpx.Response:
        scope = session.active_subagent_scope()
        scopes.append(scope.agent_role if scope is not None else None)
        body = json.loads(request.content)
        bodies.append(body)
        step: dict[str, Any]
        if body.get("tools") and "previous_interaction_id" not in body:
            step = {
                "type": "function_call",
                "id": "call-c",
                "name": "c_agent",
                "arguments": {"request": "q"},
            }
        else:
            text = "final" if body.get("tools") else "from c"
            step = {"type": "model_output", "content": [{"type": "text", "text": text}]}
        answer = {
            "id": f"int_{len(bodies)}",
            "object": "interaction",
            "model": body["model"],
            "status": "requires_action" if step["type"] == "function_call" else "completed",
            "steps": [step],
            "usage": {
                "total_input_tokens": 10,
                "total_output_tokens": 2,
                "total_thought_tokens": 3,
                "total_tokens": 15,
            },
        }
        if not body.get("stream"):
            return httpx.Response(200, json=answer)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_interaction_events(answer)
        )

    genai_client = genai.Client(
        api_key="test-key",
        http_options=adk.types.HttpOptions(
            httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(gemini_api))
        ),
    )

    def model() -> Any:
        return Gemini(model="gemini-3.1-flash-lite", client=genai_client, use_interactions_api=True)

    c = adk.LlmAgent(name="c_agent", description="c_agent", model=model())
    root = adk.LlmAgent(
        name="root_agent", description="root", model=model(), tools=[adk.AgentTool(c)]
    )
    mode = StreamingMode.SSE if stream else StreamingMode.NONE
    google_interactions.patch_google_interactions(quiet=True)
    try:
        events = _run(adk, root, run_config=RunConfig(streaming_mode=mode))
    finally:
        google_interactions.unpatch_google_interactions()

    assert events[-1].content.parts[0].text == "final"
    # The root's call to the tool, the tool agent's answer, the root's
    # answer to the tool's result.
    assert scopes == [None, "c_agent", None]
    assert bool(bodies[0].get("stream")) is stream
    queue = session.event_queue
    assert isinstance(queue, MagicMock)
    queued = [c.args[0] for c in queue.enqueue.call_args_list]
    # The root's first call is reported before the tool it asked for runs,
    # though ADK reads that call's stream to its end only afterwards.
    assert [p["event_type"] for p in queued] == [
        *("pre_call", "post_call", "tool_call"),
        *("pre_call", "post_call"),
        *("pre_call", "post_call"),
    ]
    post_calls = [p for p in queued if p["event_type"] == "post_call"]
    assert [p["session_id"] for p in post_calls] == [ROOT] * 3
    assert [p["provider"] for p in post_calls] == ["google"] * 3
    assert [p["model"] for p in post_calls] == ["gemini-3.1-flash-lite"] * 3
    assert [(p["tokens_input"], p["tokens_output"]) for p in post_calls] == [(10, 5)] * 3
    assert [p["stop_reason"] for p in post_calls] == ["requires_action", "completed", "completed"]
    assert ["streaming" in p for p in post_calls] == [bool(b.get("stream")) for b in bodies]
    assert [p["content"]["input"] for p in post_calls] == [b["input"] for b in bodies]
    assert bodies[2]["previous_interaction_id"] == "int_1"
    assert [step["type"] for step in bodies[2]["input"]] == ["function_result"]
    assert [p["tool_name"] for p in queued if p["event_type"] == "tool_call"] == ["c_agent"]
    child = _one(_children(_posted(session, client)), "c_agent")
    assert child["parent"] == ROOT and _closed(child)


def test_adk_s_deferred_tier_is_one_call_reported_by_its_last_poll(
    adk: ADK, patched: tuple[Session, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``RunConfig(service_tier="deferred")`` creates a background run and
    polls it: one call, with the tokens of the poll that finds it finished."""
    import json

    import httpx
    from google import genai
    from google.adk.agents.run_config import RunConfig
    from google.adk.models import interactions_utils
    from google.adk.models.google_llm import Gemini

    from flightdeck_sensor.interceptor import google_interactions

    if not hasattr(interactions_utils, "_POLL_INITIAL_DELAY_SECONDS"):
        pytest.skip("this Google ADK does not poll a deferred interaction")
    monkeypatch.setattr(interactions_utils, "_POLL_INITIAL_DELAY_SECONDS", 0)
    session, _client = patched
    created: list[dict[str, Any]] = []
    polls: list[str] = []

    def gemini_api(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            created.append(json.loads(request.content))
            run_id = f"int_{len(created)}"
            state: dict[str, Any] = {"status": "queued"}
        else:
            run_id = request.url.path.rsplit("/", 1)[1]
            polls.append(run_id)
            state = {"status": "in_progress"}
            if polls.count(run_id) > 1:
                state = {
                    "status": "completed",
                    "steps": [
                        {"type": "model_output", "content": [{"type": "text", "text": "ok"}]}
                    ],
                    "usage": {
                        "total_input_tokens": 10,
                        "total_output_tokens": 2,
                        "total_thought_tokens": 3,
                        "total_tokens": 15,
                    },
                    "updated": "2026-12-25T10:00:01Z",
                }
        body = {
            "id": run_id,
            "object": "interaction",
            "model": "gemini-3.1-flash-lite",
            "service_tier": "deferred",
            "created": "2026-12-25T10:00:00Z",
            **state,
        }
        return httpx.Response(200, json=body)

    model = Gemini(
        model="gemini-3.1-flash-lite",
        use_interactions_api=True,
        client=genai.Client(
            api_key="test-key",
            http_options=adk.types.HttpOptions(
                httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(gemini_api))
            ),
        ),
    )
    root = adk.LlmAgent(name="root_agent", description="root", model=model)
    google_interactions.patch_google_interactions(quiet=True)
    try:
        events = _run(adk, root, run_config=RunConfig(service_tier="deferred"))
    finally:
        google_interactions.unpatch_google_interactions()

    assert events[-1].content.parts[0].text == "ok"
    assert [body["background"] for body in created] == [True]
    assert polls == ["int_1"] * 2
    queue = session.event_queue
    assert isinstance(queue, MagicMock)
    queued = [c.args[0] for c in queue.enqueue.call_args_list]
    assert [p["event_type"] for p in queued] == ["pre_call", "post_call"]
    post_call = queued[1]
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (10, 5)
    assert (post_call["stop_reason"], post_call["service_tier"]) == ("completed", "deferred")
    # It waited in a queue: how long it ran is not known.
    assert post_call["latency_ms"] is None
    assert post_call["content"]["input"] == created[0]["input"]


# ----------------------------------------------------------------------
# Lazy import
# ----------------------------------------------------------------------


def _python(code: str) -> subprocess.CompletedProcess[str]:
    """``code`` in a fresh interpreter, under the network guard."""
    return run_python(code, timeout=SUBPROCESS_TIMEOUT_S)


def test_importing_the_sensor_imports_no_adk() -> None:
    result = _python(
        """
        import sys
        import flightdeck_sensor
        from flightdeck_sensor import Provider
        assert Provider.GOOGLE_ADK == "google_adk"
        loaded = [m for m in sys.modules if m.startswith("google.adk")]
        assert not loaded, loaded
        """
    )
    assert result.returncode == 0, result.stderr


def test_patch_and_unpatch_without_any_google_package() -> None:
    """With no ``google`` package at all (no ADK, no google-genai), patch()
    and unpatch() for Google ADK do nothing and raise nothing."""
    result = _python(
        """
        import sys
        # Every google.* import fails, as on a lane that installs none.
        sys.modules["google"] = None
        import flightdeck_sensor
        from flightdeck_sensor.interceptor import google_adk
        flightdeck_sensor.init(server="http://127.0.0.1:9/ingest", token="tok", quiet=True)
        flightdeck_sensor.patch(providers=["google_adk"], quiet=True)
        flightdeck_sensor.patch(quiet=True)
        google_adk.patch_google_adk(quiet=False)
        google_adk.unpatch_google_adk()
        flightdeck_sensor.unpatch()
        flightdeck_sensor.teardown()
        assert not [m for m in sys.modules if m.startswith("google.")]
        """
    )
    assert result.returncode == 0, result.stderr


def test_patch_before_import_patches_the_runner_when_adk_is_imported(adk: ADK) -> None:
    result = _python(
        """
        import sys
        import flightdeck_sensor
        flightdeck_sensor.init(server="http://127.0.0.1:9/ingest", token="tok", quiet=True)
        flightdeck_sensor.patch(providers=["google_adk"], quiet=True)
        assert "google.adk.runners" not in sys.modules
        from google.adk.runners import Runner
        assert Runner.__dict__.get("_flightdeck_google_adk_patched") is True
        flightdeck_sensor.unpatch()
        assert "_flightdeck_google_adk_patched" not in Runner.__dict__
        """
    )
    assert result.returncode == 0, result.stderr
