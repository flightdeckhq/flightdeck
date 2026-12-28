"""The cost a streamed litellm call reports: the one the same call reports
when it is not streamed, whatever litellm shows on the stream.

litellm prices a stream object when the stream opens, before any token of
the answer, so the figure on it (zero on a chat stream) says nothing about
the call. The cost of the whole answer is on the chunk that shows the usage
in litellm 1.113, and nowhere in 1.106 and older; where no chunk shows one,
the sensor asks litellm's own calculator.

The answers come from litellm's ``mock_response`` or from a fake provider
behind an ``httpx.MockTransport``, which reports the same usage streamed and
whole. Nothing leaves the process.
"""

from __future__ import annotations

import asyncio
import functools
import importlib.metadata
import json
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import litellm
import openai
import pytest
from litellm.llms.custom_httpx.http_handler import HTTPHandler

import flightdeck_sensor
from flightdeck_sensor.core.types import CallDetails, TokenUsage
from flightdeck_sensor.interceptor.litellm import (
    patch_litellm_functions,
    unpatch_litellm_functions,
)
from flightdeck_sensor.interceptor.openai import patch_openai_classes, unpatch_openai_classes
from flightdeck_sensor.providers.litellm import LitellmProvider

from ._stream_parity_fakes import SSE_HEADERS, events_of, make_session
from .test_interceptor_litellm import requires_litellm_responses

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from flightdeck_sensor.core.session import Session

litellm.suppress_debug_info = True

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
# How long a test waits for litellm's logging thread to store an answer.
CACHE_DEADLINE_S = 20.0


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
# A thousand tokens written to the one-hour cache, which costs more than
# the five-minute one.
_CLAUDE_USAGE = {
    "input_tokens": 800,
    "cache_read_input_tokens": _CACHED,
    "cache_creation_input_tokens": 1000,
    "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1000},
    "output_tokens": _ANSWER,
}


def _sse(events: list[dict[str, Any]]) -> httpx.Response:
    lines = [f"event: {e.get('type', 'message')}\ndata: {json.dumps(e)}\n\n" for e in events]
    return httpx.Response(200, content="".join(lines).encode(), headers=SSE_HEADERS)


def _openai_answer(asked: dict[str, Any]) -> httpx.Response:
    head = {"id": "c1", "created": 1, "model": asked["model"]}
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


def _provider(request: httpx.Request) -> httpx.Response:
    asked = json.loads(request.content or b"{}")
    if request.url.path.endswith("/messages"):
        return _claude_answer(asked)
    if request.url.path.endswith("/api/chat"):
        return _ollama_answer(asked)
    return _openai_answer(asked)


def _http() -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(_provider))


def _sdk() -> openai.OpenAI:
    return openai.OpenAI(api_key="k", base_url="http://fake/v1", http_client=_http())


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


def _bridged_responses(**options: Any) -> Any:
    """A Responses call litellm serves through a chat stream of its own."""
    options.pop("stream_options", None)
    return litellm.responses(
        model="anthropic/claude-haiku-4-5", input="hi", client=_handler(), api_key="k", **options
    )


_CALLS: dict[str, tuple[Callable[..., Any], bool]] = {
    # name: (the call, whether it is free)
    "catalogue price": (_chat("gpt-4o-mini", _sdk), False),
    "free, the stream names another provider": (_chat(FREE_BEHIND_ANOTHER_NAME, _sdk), True),
    "free, not in the catalogue": (_chat(LOCAL_MODEL, _handler), True),
    "a price of its own": (_chat("openai/fd-own-price", _sdk, **OWN_PRICE), False),
    "a local model with a price": (_chat("ollama_chat/fd-priced", _handler, **OWN_PRICE), False),
    "only the input priced, at zero": (_chat("gpt-4o-mini", _sdk, input_cost_per_token=0), False),
    "one-hour cache writes": (_chat("anthropic/claude-haiku-4-5", _handler), False),
    "a deployment's price": (_deployment("fd-priced-deployment", OWN_PRICE), False),
    "a free deployment": (_deployment("fd-free-deployment", FREE), True),
}


def _assert_streamed_costs_what_whole_does(
    session: Session, call: Callable[..., Any], *, free: bool, asked: dict[str, Any]
) -> None:
    call()
    whole, source = _reported(session)
    assert source == "agent"
    assert whole is not None
    assert (whole == 0) is free
    for _chunk in call(stream=True, **asked):
        pass
    assert _reported(session) == (pytest.approx(whole, rel=1e-9), "agent")


@pytest.mark.parametrize("asked", [{}, ASK_FOR_USAGE], ids=["plain", "usage"])
@pytest.mark.parametrize("name", _CALLS)
def test_a_streamed_call_costs_what_it_costs_whole(
    session: Session, name: str, asked: dict[str, Any]
) -> None:
    call, free = _CALLS[name]
    _assert_streamed_costs_what_whole_does(session, call, free=free, asked=asked)


@requires_litellm_responses
def test_a_bridged_responses_stream_costs_what_it_costs_whole(session: Session) -> None:
    _assert_streamed_costs_what_whole_does(session, _bridged_responses, free=False, asked={})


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
        return stream._hidden_params["response_cost"], [c for c in costs if c is not None]

    async def read() -> tuple[float | None, list[float]]:
        stream = await target.acompletion(model=model, **call)
        costs = [chunk._hidden_params.get("response_cost") async for chunk in stream]
        return stream._hidden_params["response_cost"], [c for c in costs if c is not None]

    return asyncio.run(read())


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_stream_reports_the_cost_its_last_chunk_shows(session: Session, entry: str) -> None:
    opened, shown = _read_mocked(entry, "gpt-4o-mini", **ASK_FOR_USAGE)
    assert opened == 0
    cost, source = _reported(session)
    assert source == "agent"
    assert cost is not None
    assert cost > 0
    assert shown == ([cost] if A_CHUNK_SHOWS_THE_COST else [])


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_stream_without_the_providers_usage_reports_no_cost(session: Session, entry: str) -> None:
    """The call's tokens are then the sensor's estimate, and so is a price
    made of them: the server's business."""
    assert _read_mocked(entry, "gpt-4o-mini") == (0, [])
    assert _reported(session) == (None, None)


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("model", [FREE_BEHIND_ANOTHER_NAME, LOCAL_MODEL])
def test_a_free_stream_reports_zero_without_the_providers_usage(
    session: Session, model: str, entry: str
) -> None:
    opened, _ = _read_mocked(entry, model)
    if opened is None:
        # litellm 1.83 has no price, on a whole response either, for a model
        # outside its catalogue the first time a Router names it.
        assert not A_CHUNK_SHOWS_THE_COST
        assert _reported(session) == (None, None)
        return
    assert opened == 0
    assert _reported(session) == (0, "agent")


# ----- litellm's cache --------------------------------------------------------------


def test_a_stream_answered_from_litellms_cache_costs_nothing(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from litellm.caching.caching import Cache

    # Building a Cache adds "cache" to these lists.
    for name in ("input_callback", "success_callback", "_async_success_callback"):
        monkeypatch.setattr(litellm, name, list(getattr(litellm, name)))
    monkeypatch.setattr(litellm, "cache", Cache(type="local"))
    call = {"model": "gpt-4o-mini", "messages": MESSAGES, "mock_response": "hello", **ASK_FOR_USAGE}
    # litellm stores a streamed answer on its logging thread, after the
    # stream's end.
    deadline = time.monotonic() + CACHE_DEADLINE_S
    hit = False
    while not hit:
        assert time.monotonic() < deadline, "litellm never answered from its cache"
        stream: Any = litellm.completion(**call, stream=True, caching=True)
        hit = stream._hidden_params.get("cache_hit") is True
        list(stream)
        reported = _reported(session)
    assert reported == (0, "agent")


def test_a_cached_answer_costs_nothing_whatever_its_last_chunk_shows() -> None:
    """litellm puts the price of a fresh call on the last chunk of a stream
    it answers from its cache asynchronously."""
    cached = SimpleNamespace(_hidden_params={"cache_hit": True, "response_cost": 0.0})
    shown = CallDetails(cost_reported=3.15e-06, cost_source="agent")
    usage = TokenUsage(input_tokens=9, output_tokens=3)
    assert LitellmProvider().cost_of_stream(cached, usage, shown) == 0


# ----- asking the calculator ----------------------------------------------------------


def test_pricing_a_stream_leaves_litellms_record_of_the_call_alone() -> None:
    """litellm's calculator writes its breakdown and its failures to the
    logging object, which litellm's callbacks are handed."""
    stream: Any = litellm.completion(
        model="gpt-4o-mini", messages=MESSAGES, stream=True, mock_response="hello"
    )
    record = stream.logging_obj
    before = dict(vars(record)), dict(record.model_call_details)
    usage = TokenUsage(input_tokens=1000, output_tokens=100)
    cost = LitellmProvider().cost_of_stream(stream, usage, CallDetails())
    assert cost is not None
    assert cost > 0
    assert (dict(vars(record)), dict(record.model_call_details)) == before


@pytest.mark.parametrize("provider", ["ollama", "ollama_chat", "lemonade"])
def test_a_local_model_outside_the_catalogue_is_priced_without_asking_its_server(
    provider: str,
) -> None:
    """litellm's calculator would look the model up on the local server, on
    the caller's thread. The logging object here has none to call."""
    record = SimpleNamespace(
        model="fd-in-no-catalogue:8b",
        model_call_details={"custom_llm_provider": provider},
        litellm_params={},
    )
    stream = SimpleNamespace(_hidden_params={"response_cost": 0.0}, logging_obj=record)
    assert LitellmProvider().cost_of_stream(stream, None, CallDetails()) == 0


def test_a_stream_the_calculator_cannot_price_reports_no_cost() -> None:
    usage = TokenUsage(input_tokens=1000, output_tokens=100)
    stream = SimpleNamespace(_hidden_params={"response_cost": 0.0}, logging_obj=None)
    assert LitellmProvider().cost_of_stream(stream, usage, CallDetails()) is None
