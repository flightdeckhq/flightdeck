"""The sensor's Google ADK wrap lands in the database as designed.

The real sensor (``flightdeck_sensor.init`` + ``patch``) wraps the real
ADK runner, whose agents call ``LiteLlm`` against a fake OpenAI-compatible
endpoint: an HTTP server on this machine answering chat completions as
api.openai.com does, picking each answer by the agent that asks (named in
its instruction) and by how many turns that agent has had. One test runs
ADK's own ``Gemini`` model in its interactions mode against the same
server, which answers Gemini's Interactions API too. Everything
from the sensor to the database runs against the dev stack. The tests read
the stored ``sessions`` and ``events`` rows: the child sessions, their
parents and roles, the ``agent_handoff`` signal, an error state, and the
model and tool calls on the sensor's own session.

Runs from the sensor ADK venv (``make test-integration-google-adk``):
Google ADK holds websockets and OpenTelemetry below the dev venv's.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest

import flightdeck_sensor

from .conftest import (
    API_URL,
    INGESTION_URL,
    TOKEN,
    auth_headers,
    delete_flavor_data,
    query_rows,
    wait_until,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

pytest.importorskip("google.adk.runners")
pytest.importorskip("litellm")

MODEL = "openai/gpt-4o-mini"
GEMINI_MODEL = "gemini-3.1-flash-lite"
APP = "adk_integration"
USER = "tester"
# Time for the sensor's posts to be written by the worker.
STORED_TIMEOUT_SECS = 20.0
# One read of the stack's API: milliseconds normally.
API_TIMEOUT_SECS = 5.0
# The token counts every fake answer reports.
PROMPT_TOKENS = 20
COMPLETION_TOKENS = 5
# What an interaction reports beside them: thoughts, billed as output.
THOUGHT_TOKENS = 3


# ---- the fake OpenAI-compatible endpoint ---------------------------------


def _answer(step: Any) -> dict[str, Any]:
    """A chat completion for one scripted step: text, or a function call
    given as (name, arguments)."""
    if isinstance(step, tuple):
        name, arguments = step
        message: dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        }
        finish = "tool_calls"
    else:
        message, finish = {"role": "assistant", "content": step}, "stop"
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": PROMPT_TOKENS,
            "completion_tokens": COMPLETION_TOKENS,
            "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
        },
    }


def _interaction(step: Any, request: dict[str, Any]) -> dict[str, Any]:
    """An interaction for one scripted step, as :func:`_answer`."""
    if isinstance(step, tuple):
        name, arguments = step
        call_id = f"call_{uuid.uuid4().hex[:8]}"
        answer = {"type": "function_call", "id": call_id, "name": name, "arguments": arguments}
        status = "requires_action"
    else:
        answer = {"type": "model_output", "content": [{"type": "text", "text": step}]}
        status = "completed"
    return {
        "id": f"int_{uuid.uuid4().hex[:8]}",
        "object": "interaction",
        "model": request["model"],
        "status": status,
        "steps": [answer],
        "usage": {
            "total_input_tokens": PROMPT_TOKENS,
            "total_output_tokens": COMPLETION_TOKENS,
            "total_thought_tokens": THOUGHT_TOKENS,
            "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS + THOUGHT_TOKENS,
        },
    }


def _event_stream(interaction: dict[str, Any]) -> bytes:
    """The events of a streamed interaction."""
    whole = {name: value for name, value in interaction.items() if name != "steps"}
    (step,) = interaction["steps"]
    if step["type"] == "function_call":
        start = {**step, "arguments": {}}
        delta = {"type": "arguments_delta", "arguments": json.dumps(step["arguments"])}
    else:
        start, delta = {"type": step["type"]}, step["content"][0]
    events: list[dict[str, Any]] = [
        {"event_type": "interaction.created", "interaction": {**whole, "status": "in_progress"}},
        {"event_type": "step.start", "index": 0, "step": start},
        {"event_type": "step.delta", "index": 0, "delta": delta},
        {"event_type": "step.stop", "index": 0},
        {"event_type": "interaction.completed", "interaction": whole},
    ]
    return b"".join(f"event: {e['event_type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


class _Endpoint:
    """Chat completions and Gemini interactions scripted per agent: each
    agent's instruction says "You are <name>.", and its n-th request gets
    its n-th step."""

    def __init__(self, scripts: dict[str, list[Any]]) -> None:
        self.scripts = {name: list(steps) for name, steps in scripts.items()}
        self.lock = threading.Lock()
        # The interaction requests, in the order they came.
        self.interactions: list[dict[str, Any]] = []
        # The answers of the background runs, each read by its id.
        self.runs: dict[str, dict[str, Any]] = {}
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                is_interaction = self.path.endswith("/interactions")
                text = json.dumps(body.get("system_instruction" if is_interaction else "messages"))
                agent = next((n for n in endpoint.scripts if f"You are {n}." in text), None)
                with endpoint.lock:
                    steps = endpoint.scripts.get(agent) if agent else None
                    step = steps.pop(0) if steps else None
                if step is None:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error": {"message": "no scripted answer"}}')
                    return
                content_type = "application/json"
                if is_interaction:
                    endpoint.interactions.append(body)
                    interaction = _interaction(step, body)
                    if body.get("background"):
                        endpoint.runs[interaction["id"]] = interaction
                        interaction = {
                            name: interaction[name] for name in ("id", "object", "model")
                        } | {"status": "queued"}
                    payload = json.dumps(interaction).encode()
                    if body.get("stream"):
                        content_type, payload = "text/event-stream", _event_stream(interaction)
                else:
                    payload = json.dumps(_answer(step)).encode()
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                run = endpoint.runs.get(self.path.partition("?")[0].rsplit("/", 1)[1])
                payload = json.dumps(run or {}).encode()
                self.send_response(200 if run else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def base_url(self) -> str:
        return f"{self.origin}/v1"

    def __enter__(self) -> _Endpoint:
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


# ---- the ADK app --------------------------------------------------------


def get_weather(city: str) -> dict[str, str]:
    """The weather in a city."""
    return {"city": city, "weather": "sunny"}


def broken_tool(item: str) -> dict[str, str]:
    """A tool that fails."""
    raise ValueError("the tool failed")


def _agent(name: str, base_url: str, *, model: Any = None, **kwargs: Any) -> Any:
    from google.adk.agents import LlmAgent
    from google.adk.models.lite_llm import LiteLlm

    if model is None:
        model = LiteLlm(model=MODEL, api_base=base_url, api_key="sk-test")
    kwargs.setdefault("description", name)
    return LlmAgent(name=name, model=model, instruction=f"You are {name}.", **kwargs)


async def _run(root: Any, text: str, run_config: Any = None) -> list[Any]:
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    runner = InMemoryRunner(agent=root, app_name=APP)
    adk_session = await runner.session_service.create_session(app_name=APP, user_id=USER)
    message = types.Content(role="user", parts=[types.Part.from_text(text=text)])
    return [
        event
        async for event in runner.run_async(
            user_id=USER,
            session_id=adk_session.id,
            new_message=message,
            run_config=run_config,
        )
    ]


# ---- the stored rows -------------------------------------------------------


def _sessions(flavor: str) -> list[dict[str, Any]]:
    return query_rows(
        "SELECT session_id::text, parent_session_id::text, agent_role, state,"
        " ended_at IS NOT NULL AS ended FROM sessions WHERE flavor = :'flavor'"
        " ORDER BY started_at",
        flavor=flavor,
    )


def _events(flavor: str) -> list[dict[str, Any]]:
    return query_rows(
        "SELECT id::text, session_id::text, event_type, provider, model, tool_name, has_content,"
        " tokens_input, tokens_output, tokens_total, payload"
        " FROM events WHERE flavor = :'flavor' ORDER BY occurred_at",
        flavor=flavor,
    )


def _stored_input(event_id: str) -> Any:
    """The request input ``GET /v1/events/:id/content`` serves."""
    request = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content", headers=auth_headers()
    )
    with urllib.request.urlopen(request, timeout=API_TIMEOUT_SECS) as response:
        return json.loads(response.read())["input"]


@pytest.fixture
def flavor() -> Iterator[str]:
    name = f"test-google-adk-{uuid.uuid4().hex[:10]}"
    _reset()
    os.environ["AGENT_FLAVOR"] = name
    try:
        yield name
    finally:
        os.environ.pop("AGENT_FLAVOR", None)
        _reset()
        delete_flavor_data(name)


def _reset() -> None:
    # teardown() of a sensor never initialised, or one a test left half
    # set up, must not stop the reset.
    with contextlib.suppress(Exception):
        flightdeck_sensor.teardown()
    flightdeck_sensor._session = None
    flightdeck_sensor._client = None


def test_sub_agents_hand_off_and_error_land_as_designed(flavor: str) -> None:
    root = str(uuid.uuid4())
    flightdeck_sensor.init(
        server=INGESTION_URL,
        token=TOKEN,
        session_id=root,
        agent_type="coding",
        capture_prompts=True,
        quiet=True,
    )
    flightdeck_sensor.patch(
        providers=[flightdeck_sensor.Provider.LITELLM, flightdeck_sensor.Provider.GOOGLE_ADK],
        quiet=True,
    )
    from google.adk.tools.agent_tool import AgentTool

    scripts = {
        "triage_agent": [
            ("get_weather", {"city": "Paris"}),
            ("expert_agent", {"request": "why?"}),
            ("transfer_to_agent", {"agent_name": "booking_agent"}),
        ],
        "expert_agent": ["because"],
        "booking_agent": ["booked"],
        "lead_agent": [("failing_agent", {"request": "go"})],
        "failing_agent": [("broken_tool", {"item": "x"})],
    }
    with _Endpoint(scripts) as endpoint:
        url = endpoint.base_url
        expert = _agent("expert_agent", url)
        booking = _agent("booking_agent", url)
        triage = _agent(
            "triage_agent", url, tools=[get_weather, AgentTool(expert)], sub_agents=[booking]
        )
        events = asyncio.run(_run(triage, "plan my day"))
        assert events[-1].author == "booking_agent"
        assert events[-1].content.parts[0].text == "booked"
        failing = _agent("failing_agent", url, tools=[broken_tool])
        lead = _agent("lead_agent", url, tools=[AgentTool(failing)])
        with pytest.raises(ValueError, match="the tool failed"):
            asyncio.run(_run(lead, "go"))
    flightdeck_sensor.teardown()

    def ended() -> bool:
        rows = _sessions(flavor)
        return len(rows) >= 4 and all(r["ended"] for r in rows)

    wait_until(ended, timeout=STORED_TIMEOUT_SECS, msg=f"{flavor}: 4 sessions ended")
    rows = _sessions(flavor)
    by_role = {r["agent_role"]: r for r in rows if r["agent_role"]}
    # The root agents are the sensor's session: no child of their own.
    assert set(by_role) == {"expert_agent", "booking_agent", "failing_agent"}
    assert {r["parent_session_id"] for r in by_role.values()} == {root}
    assert [r["session_id"] for r in rows if not r["agent_role"]] == [root]

    def stored() -> bool:
        events = _events(flavor)
        return (
            any(e["event_type"] == "session_signal" for e in events)
            and sum(e["event_type"] == "post_call" for e in events) >= 7
        )

    wait_until(stored, timeout=STORED_TIMEOUT_SECS, msg="signal and model calls stored")
    events = _events(flavor)
    (handoff,) = [e for e in events if e["event_type"] == "session_signal"]
    assert handoff["session_id"] == root
    assert handoff["payload"]["signal"] == "agent_handoff"
    assert handoff["payload"]["signal_data"] == {"from": "triage_agent", "to": "booking_agent"}
    assert handoff["model"] is None and handoff["has_content"] is False
    failing_end = [
        e
        for e in events
        if e["session_id"] == by_role["failing_agent"]["session_id"]
        and e["event_type"] == "session_end"
    ]
    assert len(failing_end) == 1
    assert failing_end[0]["payload"].get("state") == "error"
    assert failing_end[0]["payload"]["error"]["type"] == "ValueError"
    booking_end = [
        e
        for e in events
        if e["session_id"] == by_role["booking_agent"]["session_id"]
        and e["event_type"] == "session_end"
    ]
    assert len(booking_end) == 1 and "state" not in booking_end[0]["payload"]
    # The model calls are LiteLlm's, metered on the sensor's session.
    posts = [e for e in events if e["event_type"] == "post_call"]
    assert {p["session_id"] for p in posts} == {root}
    assert all(p["tokens_total"] == PROMPT_TOKENS + COMPLETION_TOKENS for p in posts)
    # One tool_call per function call the model made, on the sensor's
    # session; the wrap adds none.
    tool_calls = [e for e in events if e["event_type"] == "tool_call"]
    assert sorted(e["tool_name"] for e in tool_calls) == [
        "broken_tool",
        "expert_agent",
        "failing_agent",
        "get_weather",
        "transfer_to_agent",
    ]
    assert {e["session_id"] for e in tool_calls} == {root}


def test_interactions_mode_is_metered(flavor: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """ADK's ``Gemini(use_interactions_api=True)``: whole, streamed, and on
    the deferred tier, whose requests are background runs ADK polls."""
    root = str(uuid.uuid4())
    # A key for the client ADK builds, and nothing that sends it elsewhere.
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    for name in ("GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE"):
        monkeypatch.delenv(name, raising=False)
    flightdeck_sensor.init(
        server=INGESTION_URL,
        token=TOKEN,
        session_id=root,
        agent_type="coding",
        capture_prompts=True,
        quiet=True,
    )
    flightdeck_sensor.patch(
        providers=[flightdeck_sensor.Provider.GOOGLE_GENAI, flightdeck_sensor.Provider.GOOGLE_ADK],
        quiet=True,
    )
    from google.adk.agents.run_config import RunConfig, StreamingMode
    from google.adk.models import interactions_utils
    from google.adk.models.google_llm import Gemini
    from google.adk.tools.agent_tool import AgentTool

    # ADK waits 5 s before its first poll.
    monkeypatch.setattr(interactions_utils, "_POLL_INITIAL_DELAY_SECONDS", 0)
    modes = (
        RunConfig(streaming_mode=StreamingMode.NONE),
        RunConfig(streaming_mode=StreamingMode.SSE),
        RunConfig(service_tier="deferred"),
    )
    scripts = {
        "triage_agent": [("expert_agent", {"request": "why?"}), "so it is"] * len(modes),
        "expert_agent": ["because"] * len(modes),
    }
    with _Endpoint(scripts) as endpoint:

        def agent(name: str, **kwargs: Any) -> Any:
            model = Gemini(model=GEMINI_MODEL, use_interactions_api=True, base_url=endpoint.origin)
            return _agent(name, endpoint.origin, model=model, **kwargs)

        triage = agent("triage_agent", tools=[AgentTool(agent("expert_agent"))])
        for mode in modes:
            events = asyncio.run(_run(triage, "why?", mode))
            assert events[-1].content.parts[0].text == "so it is"
        sent = endpoint.interactions
    flightdeck_sensor.teardown()
    # Each run: the root's call to the expert, the expert's answer, and the
    # root's answer, which continues its first interaction.
    assert len(sent) == 9
    assert [bool(body.get("stream")) for body in sent[::3]] == [False, True, False]
    assert [bool(body.get("background")) for body in sent[::3]] == [False, False, True]
    assert ["previous_interaction_id" in body for body in sent] == [False, False, True] * 3

    def landed() -> bool:
        rows = _sessions(flavor)
        return (
            len(rows) >= 1 + len(modes)
            and all(r["ended"] for r in rows)
            and sum(e["event_type"] == "post_call" for e in _events(flavor)) >= len(sent)
        )

    wait_until(landed, timeout=STORED_TIMEOUT_SECS, msg=f"{flavor}: 4 sessions and 9 calls")
    children = [r for r in _sessions(flavor) if r["session_id"] != root]
    assert [(r["agent_role"], r["parent_session_id"]) for r in children] == [
        ("expert_agent", root)
    ] * len(modes)
    events = _events(flavor)
    assert not [e for e in events if e["event_type"] == "llm_error"]
    assert sum(e["event_type"] == "pre_call" for e in events) == len(sent)
    # In the order the calls were made, streamed or not: a streamed call is
    # reported before the agent it asked for runs.
    posts = [e for e in events if e["event_type"] == "post_call"]
    assert [p["payload"]["stop_reason"] for p in posts] == [
        "requires_action",
        "completed",
        "completed",
    ] * len(modes)
    assert ["streaming" in p["payload"] for p in posts] == [bool(b.get("stream")) for b in sent]
    assert {(p["session_id"], p["provider"], p["model"]) for p in posts} == {
        (root, "google", GEMINI_MODEL)
    }
    assert {(p["tokens_input"], p["tokens_output"]) for p in posts} == {
        (PROMPT_TOKENS, COMPLETION_TOKENS + THOUGHT_TOKENS)
    }
    assert [_stored_input(p["id"]) for p in posts] == [body["input"] for body in sent]
    tool_calls = [e for e in events if e["event_type"] == "tool_call"]
    assert [(e["tool_name"], e["session_id"]) for e in tool_calls] == [
        ("expert_agent", root)
    ] * len(modes)


def _live_caller_of(tool_agent: Any) -> Any:
    """An agent on a scripted live connection that calls ``tool_agent`` as
    a tool and then waits, as a model that hears nothing does."""
    from google.adk.agents import LlmAgent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.base_llm_connection import BaseLlmConnection
    from google.adk.models.llm_response import LlmResponse
    from google.adk.tools.agent_tool import AgentTool
    from google.genai import types

    class Connection(BaseLlmConnection):
        async def send_history(self, history: list[Any]) -> None: ...

        async def send_content(self, content: Any) -> None: ...

        async def send_realtime(self, blob: Any) -> None: ...

        async def close(self) -> None: ...

        async def receive(self) -> Any:
            part = types.Part.from_function_call(name=tool_agent.name, args={"request": "go"})
            yield LlmResponse(content=types.Content(role="model", parts=[part]))
            await asyncio.Event().wait()

    class Live(BaseLlm):
        async def generate_content_async(self, llm_request: Any, stream: bool = False) -> Any:
            raise NotImplementedError("a live-only model")
            yield

        @contextlib.asynccontextmanager
        async def connect(self, llm_request: Any) -> Any:
            yield Connection()

    return LlmAgent(
        name="live_agent", model=Live(model="live-scripted"), tools=[AgentTool(tool_agent)]
    )


@pytest.mark.parametrize("cancelled", [False, True], ids=["chose to leave", "cancelled"])
def test_an_agent_tool_in_a_live_run_ends_as_its_consumer_left(
    flavor: str, cancelled: bool
) -> None:
    root = str(uuid.uuid4())
    flightdeck_sensor.init(
        server=INGESTION_URL, token=TOKEN, session_id=root, agent_type="coding", quiet=True
    )
    flightdeck_sensor.patch(providers=[flightdeck_sensor.Provider.GOOGLE_ADK], quiet=True)
    from google.adk.agents import LlmAgent
    from google.adk.agents.live_request_queue import LiveRequestQueue
    from google.adk.models.base_llm import BaseLlm
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    async def main() -> None:
        thinking = asyncio.Event()

        class Thinking(BaseLlm):
            async def generate_content_async(self, llm_request: Any, stream: bool = False) -> Any:
                thinking.set()
                await asyncio.Event().wait()
                yield

        expert = LlmAgent(name="expert_agent", model=Thinking(model="scripted"))
        runner = InMemoryRunner(agent=_live_caller_of(expert), app_name=APP)
        adk_session = await runner.session_service.create_session(app_name=APP, user_id=USER)
        queue = LiveRequestQueue()
        queue.send_content(types.Content(role="user", parts=[types.Part.from_text(text="hi")]))
        handling = asyncio.Event()

        async def consume() -> None:
            async with contextlib.aclosing(
                runner.run_live(user_id=USER, session_id=adk_session.id, live_request_queue=queue)
            ) as events:
                async for event in events:
                    if event.get_function_calls():
                        await thinking.wait()
                        handling.set()
                        if cancelled:
                            await asyncio.Event().wait()
                        break

        async with asyncio.timeout(STORED_TIMEOUT_SECS):
            task = asyncio.create_task(consume())
            await handling.wait()
            if cancelled:
                task.cancel()
            await asyncio.wait({task})
            assert task.cancelled() is cancelled

    asyncio.run(main())
    flightdeck_sensor.teardown()

    def end() -> list[dict[str, Any]]:
        return [
            e
            for e in _events(flavor)
            if e["event_type"] == "session_end" and e["session_id"] != root
        ]

    wait_until(lambda: bool(end()), timeout=STORED_TIMEOUT_SECS, msg="the tool agent's end")
    (stored,) = end()
    (row,) = [r for r in _sessions(flavor) if r["agent_role"]]
    assert (row["agent_role"], row["parent_session_id"]) == ("expert_agent", root)
    if cancelled:
        assert stored["payload"]["state"] == "error"
        assert stored["payload"]["error"]["type"] == "CancelledError"
    else:
        assert "state" not in stored["payload"]
