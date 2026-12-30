"""The cost a streamed litellm call reports: zero for an answer from
litellm's cache; else the cost its last chunk carries; else zero for a free
call, and none for any other, which leaves the price to the server's
estimate.

litellm prices a stream object when the stream opens, before any token of
the answer, so the figure on it (zero on a chat stream) says nothing about
the call. The cost of the whole answer is on the chunk that shows the usage
in litellm 1.113, and nowhere in 1.106 and older.

The answers come from litellm's ``mock_response`` or from a fake provider
behind an ``httpx.MockTransport``, which reports the same usage streamed and
whole. Nothing leaves the process.
"""

from __future__ import annotations

import asyncio
import functools
import importlib.metadata
import json
import logging
import socket
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import litellm
import openai
import pytest
from litellm.integrations.custom_logger import CustomLogger
from litellm.llms.custom_httpx.http_handler import HTTPHandler

import flightdeck_sensor
from flightdeck_sensor.core.types import CallDetails
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.interceptor.litellm import (
    patch_litellm_functions,
    unpatch_litellm_functions,
)
from flightdeck_sensor.interceptor.openai import patch_openai_classes, unpatch_openai_classes
from flightdeck_sensor.providers.litellm import LitellmProvider

from ._stream_parity_fakes import SSE_HEADERS, events_of, litellm_callback, make_session
from .test_interceptor_litellm import requires_litellm_responses

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from flightdeck_sensor.core.session import Session

litellm.suppress_debug_info = True

# Its Routers register callbacks with litellm.
pytestmark = pytest.mark.usefixtures("litellm_callbacks_restored")

MESSAGES = [{"role": "user", "content": "hi"}]
A_CHUNK_SHOWS_THE_COST = tuple(
    int(part) for part in importlib.metadata.version("litellm").split(".")[:2]
) >= (1, 113)
ASK_FOR_USAGE = {"stream_options": {"include_usage": True}}
ENTRIES = ["completion", "acompletion", "router", "router-async"]
FREE = {"input_cost_per_token": 0, "output_cost_per_token": 0}
OWN_PRICE = {"input_cost_per_token": 1e-5, "output_cost_per_token": 2e-5}
# Free in litellm's catalogue, and served through the OpenAI handler, which
# names "openai" as the provider on every stream it returns.
FREE_BEHIND_ANOTHER_NAME = "zai/glm-4.5-flash"
# Not in litellm's catalogue: litellm prices every Ollama model at zero.
LOCAL_MODEL = "ollama_chat/fd-local:8b"
HUGGING_FACE_MODEL = "huggingface/org/fd-model"
# The model a deployment or an inference provider with names of its own
# says it served.
SERVED = "gpt-4o-mini-2024-07-18"
_RENAMED = {"fd-own-name": SERVED, "org/fd-model": "fd-served"}
# How long a test waits for litellm's logging thread.
LOGGING_DEADLINE_S = 20.0


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    """The active session, with litellm and the OpenAI SDK patched as
    ``flightdeck_sensor.patch()`` patches them."""
    made = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", made)
    patch_litellm_functions(quiet=True)
    patch_openai_classes(quiet=True)
    yield made
    unpatch_litellm_functions(quiet=True)
    unpatch_openai_classes()


def _reported(session: Session) -> tuple[float | None, str | None]:
    """The cost and its source on the one ``post_call`` sent since the last
    read."""
    (call,) = events_of(session, "post_call")
    session.event_queue.enqueue.reset_mock()  # type: ignore[attr-defined]
    return call.get("cost_reported"), call.get("cost_source")


def _router(model: str, model_info: dict[str, Any] | None = None) -> Any:
    deployment = {
        "model_name": "group",
        "litellm_params": {"model": model, "api_key": "k"},
        "model_info": model_info or {},
    }
    return litellm.Router(model_list=[deployment])


# ----- against the whole call ---------------------------------------------------

_PROMPT, _CACHED, _ANSWER, _REASONING = 3000, 1200, 500, 100
_CHAT_USAGE = {
    "prompt_tokens": _PROMPT,
    "completion_tokens": _ANSWER,
    "total_tokens": _PROMPT + _ANSWER,
    "prompt_tokens_details": {"cached_tokens": _CACHED},
    "completion_tokens_details": {"reasoning_tokens": _REASONING},
}
_CLAUDE_USAGE = {
    "input_tokens": 800,
    "cache_read_input_tokens": _CACHED,
    "cache_creation_input_tokens": 1000,
    "output_tokens": _ANSWER,
}


def _sse(events: list[dict[str, Any]]) -> httpx.Response:
    lines = [f"event: {e.get('type', 'message')}\ndata: {json.dumps(e)}\n\n" for e in events]
    return httpx.Response(200, content="".join(lines).encode(), headers=SSE_HEADERS)


def _openai_answer(asked: dict[str, Any]) -> httpx.Response:
    head = {"id": "c1", "created": 1, "model": _RENAMED.get(asked["model"], asked["model"])}
    if not asked.get("stream"):
        message = {"role": "assistant", "content": "ok"}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        body = {**head, "object": "chat.completion", "choices": [choice], "usage": _CHAT_USAGE}
        return httpx.Response(200, json=body)
    head["object"] = "chat.completion.chunk"
    events = [
        {**head, "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]},
        {**head, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    if (asked.get("stream_options") or {}).get("include_usage"):
        events.append({**head, "choices": [], "usage": _CHAT_USAGE})
    return _sse(events)


def _responses_answer(asked: dict[str, Any]) -> httpx.Response:
    text = {"type": "output_text", "text": "ok", "annotations": []}
    done = {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "model": asked["model"],
        "output": [
            {
                "type": "message",
                "id": "m1",
                "status": "completed",
                "role": "assistant",
                "content": [text],
            }
        ],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": _PROMPT,
            "output_tokens": _ANSWER,
            "total_tokens": _PROMPT + _ANSWER,
            "input_tokens_details": {"cached_tokens": _CACHED},
            "output_tokens_details": {"reasoning_tokens": _REASONING},
        },
    }
    if not asked.get("stream"):
        return httpx.Response(200, json=done)
    created = {**done, "status": "in_progress", "output": [], "usage": None}
    return _sse(
        [
            {"type": "response.created", "sequence_number": 0, "response": created},
            {"type": "response.completed", "sequence_number": 1, "response": done},
        ]
    )


def _claude_answer(asked: dict[str, Any]) -> httpx.Response:
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-4-5-20251001",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": _CLAUDE_USAGE,
    }
    if not asked.get("stream"):
        return httpx.Response(200, json=message)
    opened = {**message, "content": [], "stop_reason": None}
    opened["usage"] = {**_CLAUDE_USAGE, "output_tokens": 1}
    text = {"type": "text_delta", "text": "ok"}
    block = {"type": "text", "text": ""}
    end = {"stop_reason": "end_turn", "stop_sequence": None}
    return _sse(
        [
            {"type": "message_start", "message": opened},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": text},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": end, "usage": {"output_tokens": _ANSWER}},
            {"type": "message_stop"},
        ]
    )


def _ollama_answer(asked: dict[str, Any]) -> httpx.Response:
    last = {
        "model": asked["model"],
        "created_at": "2026-01-01T00:00:00Z",
        "message": {"role": "assistant", "content": "ok"},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 30,
        "eval_count": 5,
    }
    lines = [{**last, "done": False}, last] if asked.get("stream") else [last]
    return httpx.Response(200, content="\n".join(json.dumps(line) for line in lines).encode())


# The path of every request the fake provider answered.
_ASKED: list[str] = []


def _provider(request: httpx.Request) -> httpx.Response:
    _ASKED.append(request.url.path)
    asked = json.loads(request.content or b"{}")
    if request.url.path.endswith("/responses"):
        return _responses_answer(asked)
    if request.url.path.endswith("/messages"):
        return _claude_answer(asked)
    if request.url.path.endswith("/api/chat"):
        return _ollama_answer(asked)
    return _openai_answer(asked)


def _http() -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(_provider))


def _sdk() -> openai.OpenAI:
    return openai.OpenAI(api_key="k", base_url="http://fake/v1", http_client=_http())


def _azure() -> openai.AzureOpenAI:
    return openai.AzureOpenAI(
        api_key="k", azure_endpoint="http://fake", api_version="2024-10-21", http_client=_http()
    )


def _handler() -> HTTPHandler:
    handler = HTTPHandler()
    handler.client = _http()
    return handler


def _chat(model: str, client: Callable[[], Any], **own: Any) -> Callable[..., Any]:
    def call(**options: Any) -> Any:
        return litellm.completion(
            model=model, messages=MESSAGES, client=client(), api_key="k", **own, **options
        )

    return call


def _deployment(name: str, price: dict[str, Any]) -> Callable[..., Any]:
    # Built once: litellm 1.83 forgets the price of a deployment that a
    # second Router registers.
    router = functools.cache(lambda: _router(f"openai/{name}", {**price, "id": name}))

    def call(**options: Any) -> Any:
        return router().completion(model="group", messages=MESSAGES, client=_sdk(), **options)

    return call


def _shared_azure_deployment(**options: Any) -> Any:
    """Routers registered it more than once, for which litellm 1.83 writes a
    price of zero into its catalogue."""
    routers = [_router("azure/fd-own-name") for _ in range(3)]
    return routers[-1].completion(model="group", messages=MESSAGES, client=_azure(), **options)


def _responses(model: str) -> Callable[..., Any]:
    def call(**options: Any) -> Any:
        options.pop("stream_options", None)
        return litellm.responses(model=model, input="hi", client=_handler(), api_key="k", **options)

    return call


# A price of its own for the model, and whether the call is free.
_CALLS: dict[str, tuple[Callable[..., Any], bool]] = {
    "catalogue price": (_chat("gpt-4o-mini", _sdk), False),
    "another provider's": (_chat("anthropic/claude-haiku-4-5", _handler), False),
    "own price": (_chat("openai/fd-own-price", _sdk, **OWN_PRICE), False),
    "local model with a price": (_chat("ollama_chat/fd-priced", _handler, **OWN_PRICE), False),
    "only the input priced, at zero": (_chat("gpt-4o-mini", _sdk, input_cost_per_token=0), False),
    "deployment's price": (_deployment("fd-priced-deployment", OWN_PRICE), False),
    "azure deployment, own name": (
        _chat("azure/fd-own-name", _azure, api_base="http://fake", api_version="2024-10-21"),
        False,
    ),
    "azure deployment, shared": (_shared_azure_deployment, False),
    "free, the stream names another provider": (_chat(FREE_BEHIND_ANOTHER_NAME, _sdk), True),
    "free, local": (_chat(LOCAL_MODEL, _handler), True),
    "free deployment": (_deployment("fd-free-deployment", FREE), True),
}


def _read(stream: Any) -> float | None:
    """Read a stream to its end: the cost its last chunk carries, taken as
    the chunk arrives (litellm writes to the first one again once the stream
    has ended)."""
    shown = None
    for chunk in stream:
        carrier = getattr(chunk, "response", None) or chunk
        hidden = getattr(carrier, "_hidden_params", None)
        shown = hidden.get("response_cost") if isinstance(hidden, dict) else None
    return shown


def _assert_streamed(
    session: Session, call: Callable[..., Any], *, free: bool, asked: dict[str, Any], shows: bool
) -> None:
    """``shows``: the last chunk must carry a cost."""
    call()
    whole = _reported(session)
    shown = _read(call(stream=True, **asked))
    streamed = _reported(session)
    if shown is None:
        assert not shows
        assert streamed == ((0, "agent") if free else (None, None))
    else:
        assert streamed == (shown, "agent")
        assert streamed == (pytest.approx(whole[0], rel=1e-9), whole[1])
    assert (streamed[0] == 0) is free


@pytest.mark.parametrize("asked", [{}, ASK_FOR_USAGE], ids=["plain", "usage"])
@pytest.mark.parametrize("name", _CALLS)
def test_a_stream_reports_its_last_chunks_cost_or_zero_when_free(
    session: Session, name: str, asked: dict[str, Any]
) -> None:
    call, free = _CALLS[name]
    shows = A_CHUNK_SHOWS_THE_COST and asked is ASK_FOR_USAGE and not free
    _assert_streamed(session, call, free=free, asked=asked, shows=shows)


@requires_litellm_responses
@pytest.mark.parametrize("model", ["gpt-4o-mini", "anthropic/claude-haiku-4-5", LOCAL_MODEL])
def test_a_responses_stream_reports_by_the_same_rule(session: Session, model: str) -> None:
    free = model == LOCAL_MODEL
    shows = A_CHUNK_SHOWS_THE_COST and not free
    _assert_streamed(session, _responses(model), free=free, asked={}, shows=shows)


def test_a_streamed_text_completion_of_a_local_model_is_free(session: Session) -> None:
    list(
        litellm.text_completion(
            model=LOCAL_MODEL, prompt="hi", stream=True, client=_handler(), api_key="k"
        )
    )
    assert _reported(session) == (0, "agent")


def test_a_renamed_deployment_is_left_to_the_servers_estimate_of_the_served_model(
    session: Session,
) -> None:
    call, _ = _CALLS["azure deployment, own name"]
    assert _read(call(stream=True)) is None
    (event,) = events_of(session, "post_call")
    assert "cost_reported" not in event
    assert (event["model"], event["model_served"]) == (SERVED, SERVED)
    assert event["model_requested"] == "azure/fd-own-name"
    assert (event["tokens_input"], event["tokens_output"]) == (_PROMPT, _ANSWER)


# ----- what a stream shows, on every entry point ----------------------------------


def _read_mocked(entry: str, model: str, **options: Any) -> tuple[float | None, list[float]]:
    """Read one mocked stream to its end through ``entry``: the figure on
    the stream object, and the costs its chunks show as they arrive (litellm
    writes to the first chunk again once the stream has ended)."""
    call = {"messages": MESSAGES, "stream": True, "mock_response": "hello", **options}
    target: Any = litellm
    if entry.startswith("router"):
        target, model = _router(model), "group"
    if entry in ("completion", "router"):
        stream = target.completion(model=model, **call)
        costs = [chunk._hidden_params.get("response_cost") for chunk in stream]
        return stream._hidden_params.get("response_cost"), [c for c in costs if c is not None]

    async def read() -> tuple[float | None, list[float]]:
        stream = await target.acompletion(model=model, **call)
        costs = [chunk._hidden_params.get("response_cost") async for chunk in stream]
        return stream._hidden_params["response_cost"], [c for c in costs if c is not None]

    return asyncio.run(read())


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_stream_reports_the_cost_its_last_chunk_shows(session: Session, entry: str) -> None:
    opened, shown = _read_mocked(entry, "gpt-4o-mini", **ASK_FOR_USAGE)
    assert opened == 0
    if not A_CHUNK_SHOWS_THE_COST:
        assert shown == []
        assert _reported(session) == (None, None)
        return
    (cost,) = shown
    assert cost > 0
    assert _reported(session) == (cost, "agent")


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_stream_that_shows_no_cost_reports_none(session: Session, entry: str) -> None:
    """The figure on the stream object is not taken for one."""
    assert _read_mocked(entry, "gpt-4o-mini") == (0, [])
    assert _reported(session) == (None, None)


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("model", [FREE_BEHIND_ANOTHER_NAME, LOCAL_MODEL])
def test_a_free_stream_reports_zero(session: Session, model: str, entry: str) -> None:
    _read_mocked(entry, model)
    assert _reported(session) == (0, "agent")


# ----- litellm's cache --------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(_chat("gpt-4o-mini", _sdk), id="chat"),
        pytest.param(_responses("gpt-4o-mini"), id="responses", marks=requires_litellm_responses),
        pytest.param(
            _responses("anthropic/claude-haiku-4-5"),
            id="bridged-responses",
            marks=requires_litellm_responses,
        ),
    ],
)
def test_a_stream_answered_from_litellms_cache_costs_nothing(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    call: Callable[..., Any],
) -> None:
    from litellm.caching.caching import Cache

    if not A_CHUNK_SHOWS_THE_COST and request.node.callspec.id == "responses":
        pytest.skip("litellm 1.83 does not cache a streamed Responses call")
    # Building a Cache adds "cache" to these lists.
    for name in ("input_callback", "success_callback", "_async_success_callback"):
        monkeypatch.setattr(litellm, name, list(getattr(litellm, name)))
    monkeypatch.setattr(litellm, "cache", Cache(type="local"))
    # litellm stores a streamed answer on its logging thread, after the
    # stream's end.
    deadline = time.monotonic() + LOGGING_DEADLINE_S
    while True:
        assert time.monotonic() < deadline, "litellm never answered from its cache"
        _ASKED.clear()
        _read(call(stream=True, caching=True, **ASK_FOR_USAGE))
        reported = _reported(session)
        if not _ASKED:
            break
    assert reported == (0, "agent")


def test_a_cached_answer_costs_nothing_whatever_its_last_chunk_shows() -> None:
    """litellm puts the price of a fresh call on the last chunk of a stream
    it answers from its cache asynchronously."""
    cached = SimpleNamespace(_hidden_params={"cache_hit": True, "response_cost": 0.0})
    shown = CallDetails(cost_reported=3.15e-06, cost_source="agent")
    assert LitellmProvider().cost_of_stream(cached, shown) == 0


# ----- what makes a call free ---------------------------------------------------------


def _stream_of(provider: str, model: str, given: dict[str, Any]) -> Any:
    record = SimpleNamespace(
        model=model, model_call_details={"custom_llm_provider": provider}, litellm_params=given
    )
    return SimpleNamespace(_hidden_params={"response_cost": 0.0}, logging_obj=record)


@pytest.mark.parametrize(
    ("provider", "given", "cost"),
    [
        ("openai", FREE, 0),
        ("openai", {"metadata": {"model_info": FREE}}, 0),
        ("openai", {"litellm_metadata": {"model_info": FREE}}, 0),
        ("openai", {"input_cost_per_token": 0}, None),
        ("openai", {**FREE, "output_cost_per_second": 0.1}, None),
        ("openai", {}, None),
        ("huggingface", {}, 0),
        ("lemonade", {}, 0),
        ("ollama", {}, 0),
        ("ollama_chat", {}, 0),
        ("ollama_chat", OWN_PRICE, None),
    ],
)
def test_a_call_is_free_by_its_own_price_or_its_provider(
    provider: str, given: dict[str, Any], cost: float | None
) -> None:
    stream = _stream_of(provider, "fd-in-no-catalogue", given)
    assert LitellmProvider().cost_of_stream(stream, CallDetails()) == cost


@pytest.mark.parametrize(
    ("entry", "cost"),
    [
        (FREE, 0),
        ({**FREE, "output_cost_per_image": 0.04}, None),
        ({"input_cost_per_token": 0}, None),
        ({}, None),
        (OWN_PRICE, None),
    ],
)
@pytest.mark.parametrize("name", ["cohere_chat/fd-listed", "fd-listed"])
def test_a_call_is_free_by_its_models_catalogue_entry(
    monkeypatch: pytest.MonkeyPatch, name: str, entry: dict[str, Any], cost: float | None
) -> None:
    listed = {**entry, "litellm_provider": "cohere_chat", "mode": "chat"}
    monkeypatch.setitem(litellm.model_cost, name, listed)
    stream = _stream_of("cohere_chat", "fd-listed", {})
    assert LitellmProvider().cost_of_stream(stream, CallDetails()) == cost


# ----- the end of a stream ------------------------------------------------------------


class _Logged(CustomLogger):
    """Says when litellm's logging thread has priced and logged a call."""

    def __init__(self) -> None:
        super().__init__()
        self.done = threading.Event()

    def log_success_event(self, *_args: Any, **_kwargs: Any) -> None:
        self.done.set()


@pytest.mark.parametrize(
    ("call", "free"),
    [
        pytest.param(
            _chat(HUGGING_FACE_MODEL, _handler, api_base="http://fake/v1"),
            True,
            id="hugging-face-served-under-another-name",
        ),
        pytest.param(*_CALLS["free, local"], id="ollama"),
        pytest.param(*_CALLS["catalogue price"], id="openai"),
        pytest.param(*_CALLS["azure deployment, own name"], id="azure"),
    ],
)
def test_the_sensor_opens_no_connection_when_a_stream_ends(
    session: Session, monkeypatch: pytest.MonkeyPatch, call: Callable[..., Any], free: bool
) -> None:
    """Every connection fails. litellm itself looks a Hugging Face or an
    Ollama model up when the stream opens and on its logging thread; what
    the sensor does as the stream ends must not."""
    ending = threading.local()
    settled: list[Any] = []
    tried: list[Any] = []

    def refuse(*args: Any, **_kwargs: Any) -> None:
        if getattr(ending, "stream", False):
            tried.append(args)
        raise ConnectionRefusedError("no connection in this test")

    real_settle = base._GuardCore._settle

    def settle(guard: Any, *args: Any, **kwargs: Any) -> None:
        ending.stream = True
        try:
            real_settle(guard, *args, **kwargs)
        finally:
            ending.stream = False
            settled.append(guard)

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(base._GuardCore, "_settle", settle)
    logged = _Logged()
    with litellm_callback(logged):
        _read(call(stream=True))
        assert logged.done.wait(LOGGING_DEADLINE_S)
    assert settled
    assert tried == []
    assert (_reported(session)[0] == 0) is free


def test_a_failure_while_reading_a_cost_is_logged_by_its_class_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _Broken:
        @property
        def _hidden_params(self) -> dict[str, Any]:
            raise ValueError("SECRET-ANSWER-TEXT")

    with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"):
        assert LitellmProvider().cost_of_stream(_Broken(), CallDetails()) is None
    assert "ValueError" in caplog.text
    assert "SECRET-ANSWER-TEXT" not in caplog.text
