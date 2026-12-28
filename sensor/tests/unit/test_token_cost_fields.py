"""The token, model and cost fields a post_call carries.

Each provider reads what its responses report beyond the basic token
counts (reasoning and one-hour cache shares, the served model, service
tier, speed, data residency, server-tool counters, a reported cost), the
endpoint settles the provider and the billing mode, and the interceptor
puts them on the wire only when known (ARCHITECTURE.md, POST /v1/events).
Responses are built from the real SDK types.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import litellm
import pytest
from anthropic.types import Message, RawMessageDeltaEvent, RawMessageStartEvent
from litellm import ModelResponse
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from openai.types.responses import Response
from pydantic import BaseModel, ConfigDict

import flightdeck_sensor
from flightdeck_sensor.core.exceptions import ConfigurationError
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import CallDetails, SensorConfig, TokenUsage
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.interceptor.anthropic import SensorMessages, _vertex_scope
from flightdeck_sensor.interceptor.litellm import (
    patch_litellm_functions,
    unpatch_litellm_functions,
)
from flightdeck_sensor.interceptor.platform import (
    endpoint_of,
    is_loopback_host,
    platform_for_host,
)
from flightdeck_sensor.providers.anthropic import AnthropicProvider
from flightdeck_sensor.providers.litellm import LitellmProvider
from flightdeck_sensor.providers.openai import OpenAIProvider
from flightdeck_sensor.transport.client import ControlPlaneClient

if TYPE_CHECKING:
    from collections.abc import Iterator

KW = {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "hi"}]}
OPENAI_KW = {"model": "gpt-5.1", "messages": [{"role": "user", "content": "hi"}]}


def _session(billing_mode: str | None = None) -> Session:
    config = SensorConfig(
        server="http://localhost:9999",
        token="tok",
        agent_flavor="test",
        agent_type="production",
        quiet=True,
        billing_mode=billing_mode,
    )
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.return_value = (None, False)
    session = Session(config=config, client=client, event_queue=MagicMock())
    session.policy = PolicyCache(token_limit=None)
    return session


def _post_call(session: Session) -> dict[str, Any]:
    queue = session.event_queue
    assert isinstance(queue, MagicMock)
    (payload,) = [
        c.args[0]
        for c in queue.enqueue.call_args_list
        if c.args[0].get("event_type") == "post_call"
    ]
    return payload


def _anthropic_usage(**overrides: Any) -> dict[str, Any]:
    usage: dict[str, Any] = {
        "input_tokens": 100,
        "output_tokens": 400,
        "cache_read_input_tokens": 2000,
        "cache_creation_input_tokens": 600,
        "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 400},
        "output_tokens_details": {"thinking_tokens": 150},
        "server_tool_use": {"web_search_requests": 2, "web_fetch_requests": 0},
        "service_tier": "standard",
        "speed": "fast",
        "inference_geo": "us",
    }
    usage.update(overrides)
    return usage


def _anthropic_message(**usage_overrides: Any) -> Message:
    return Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-5-20250929",
            "content": [{"type": "text", "text": "Hello"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": _anthropic_usage(**usage_overrides),
        }
    )


class _FakeStream:
    """Iterable context manager with ``close()``, the shape of
    ``anthropic.Stream``."""

    def __init__(self, events: list[Any]) -> None:
        self._events = events

    def __enter__(self) -> _FakeStream:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __iter__(self) -> Any:
        return iter(self._events)

    def close(self) -> None:
        pass


# ----- Anthropic ---------------------------------------------------------


def test_anthropic_call_carries_every_reported_field() -> None:
    session = _session()
    real = MagicMock()
    real.create = MagicMock(return_value=_anthropic_message())
    provider = AnthropicProvider(platform="bedrock", inference_scope="regional")
    SensorMessages(real, session, provider).create(**KW)

    pc = _post_call(session)
    assert pc["model_requested"] == "claude-sonnet-4-5"
    assert pc["model_served"] == "claude-sonnet-4-5-20250929"
    assert pc["provider"] == "anthropic"
    assert pc["billing_mode"] == "metered"
    assert pc["tokens_reasoning"] == 150
    assert pc["tokens_cache_creation"] == 600
    assert pc["tokens_cache_creation_1h"] == 400
    assert pc["service_tier"] == "standard"
    assert pc["speed"] == "fast"
    assert pc["inference_geo"] == "us"
    assert pc["inference_scope"] == "regional"
    assert pc["server_tool_use"] == {"web_search_requests": 2}
    assert pc["stop_reason"] == "end_turn"
    assert pc["provider_metadata"]["platform"] == "bedrock"
    assert "cost_reported" not in pc and "cost_source" not in pc


def test_anthropic_stream_folds_fields_from_its_events() -> None:
    start = _anthropic_message(
        output_tokens=1,
        output_tokens_details=None,
        server_tool_use=None,
    ).model_dump()
    start["content"] = []
    start["stop_reason"] = None
    events = [
        RawMessageStartEvent.model_validate({"type": "message_start", "message": start}),
        RawMessageDeltaEvent.model_validate(
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {
                    "output_tokens": 400,
                    "output_tokens_details": {"thinking_tokens": 150},
                    "server_tool_use": {"web_search_requests": 3, "web_fetch_requests": 0},
                },
            }
        ),
    ]
    session = _session()
    real = MagicMock()
    real.create = MagicMock(return_value=_FakeStream(events))
    list(SensorMessages(real, session, AnthropicProvider()).create(stream=True, **KW))

    pc = _post_call(session)
    assert pc["model_served"] == "claude-sonnet-4-5-20250929"
    assert pc["tokens_output"] == 400
    assert pc["tokens_reasoning"] == 150
    assert pc["tokens_cache_creation_1h"] == 400
    assert pc["service_tier"] == "standard"
    assert pc["speed"] == "fast"
    assert pc["server_tool_use"] == {"web_search_requests": 3}
    assert pc["stop_reason"] == "end_turn"


def test_unreported_fields_stay_off_the_wire() -> None:
    message = Message.model_validate(
        {
            "id": "msg_2",
            "type": "message",
            "role": "assistant",
            "model": "claude-haiku-4-5",
            "content": [{"type": "text", "text": "Hi"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
    )
    session = _session()
    real = MagicMock()
    real.create = MagicMock(return_value=message)
    SensorMessages(real, session, AnthropicProvider()).create(**KW)

    pc = _post_call(session)
    for key in (
        "tokens_reasoning",
        "tokens_cache_creation_1h",
        "service_tier",
        "speed",
        "inference_geo",
        "inference_scope",
        "server_tool_use",
        "cost_reported",
    ):
        assert key not in pc, key


def test_a_share_larger_than_its_total_is_left_out() -> None:
    # Ingestion rejects reasoning > output and 1h > cache writes; the
    # sensor drops such a share rather than lose the whole event.
    session = _session()
    real = MagicMock()
    real.create = MagicMock(
        return_value=_anthropic_message(
            output_tokens=10,
            cache_creation_input_tokens=100,
        )
    )
    SensorMessages(real, session, AnthropicProvider()).create(**KW)

    pc = _post_call(session)
    assert pc["tokens_output"] == 10
    assert "tokens_reasoning" not in pc
    assert "tokens_cache_creation_1h" not in pc


class _UndeclaredUsage(BaseModel):
    """An Anthropic usage object from an SDK release that declares only the
    plain counts: pydantic keeps every other field the API sends as an
    extra, and a nested extra stays a plain dict (anthropic 0.91 has no
    ``output_tokens_details`` field, for one)."""

    model_config = ConfigDict(extra="allow")

    input_tokens: int
    output_tokens: int


def test_breakdowns_an_older_sdk_keeps_as_dicts_are_still_read() -> None:
    usage = _UndeclaredUsage.model_validate(_anthropic_usage())
    assert isinstance(usage.model_extra, dict)
    assert isinstance(usage.model_extra["output_tokens_details"], dict)
    message = SimpleNamespace(model="claude-sonnet-4-5-20250929", usage=usage)
    provider = AnthropicProvider()

    tokens = provider.extract_usage(message)
    assert tokens.reasoning_tokens == 150
    assert tokens.cache_creation_1h_tokens == 400
    details = provider.call_details(message)
    assert details is not None
    assert details.server_tool_use == {"web_search_requests": 2}
    assert (details.service_tier, details.speed, details.inference_geo) == (
        "standard",
        "fast",
        "us",
    )

    delta = SimpleNamespace(type="message_delta", usage=usage)
    streamed = provider.usage_from_stream_chunk(delta)
    assert streamed is not None and streamed.reasoning_tokens == 150


def test_litellm_reads_usage_details_handed_over_as_dicts() -> None:
    usage = SimpleNamespace(
        prompt_tokens=120,
        completion_tokens=40,
        prompt_tokens_details={"cached_tokens": 80, "cache_creation_tokens": 30},
        completion_tokens_details={"reasoning_tokens": 25},
    )
    tokens = LitellmProvider().extract_usage(SimpleNamespace(usage=usage))
    assert (tokens.input_tokens, tokens.output_tokens) == (120, 40)
    assert (tokens.cache_read_tokens, tokens.cache_creation_tokens) == (80, 30)
    assert tokens.reasoning_tokens == 25


def test_vertex_scope_follows_the_client_region() -> None:
    assert _vertex_scope(MagicMock(region="global"), "vertex") == "global"
    assert _vertex_scope(MagicMock(region="us-east5"), "vertex") == "regional"
    assert _vertex_scope(MagicMock(region=None), "vertex") is None
    assert _vertex_scope(MagicMock(region="us-east5"), "bedrock") is None


# ----- OpenAI -------------------------------------------------------------


def _chat_completion(model: str = "gpt-5.1-2025-11-13") -> ChatCompletion:
    return ChatCompletion.model_validate(
        {
            "id": "chatcmpl_1",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "service_tier": "flex",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "ok"},
                }
            ],
            "usage": {
                "prompt_tokens": 50,
                "completion_tokens": 30,
                "total_tokens": 80,
                "completion_tokens_details": {"reasoning_tokens": 12},
            },
        }
    )


@pytest.mark.parametrize(
    ("platform", "local", "provider", "billing"),
    [
        ("openai", False, "openai", "metered"),
        ("azure", False, "openai", "metered"),
        ("api.x.ai", False, None, "metered"),
        ("localhost", True, None, "local"),
    ],
)
def test_openai_call_fields_follow_the_endpoint(
    platform: str, local: bool, provider: str | None, billing: str
) -> None:
    session = _session()
    base._post_call(
        session,
        OpenAIProvider(platform=platform, local=local),
        _chat_completion(),
        10,
        5,
        OPENAI_KW,
    )
    pc = _post_call(session)
    assert pc.get("provider") == provider
    assert pc["billing_mode"] == billing
    assert pc["provider_metadata"]["platform"] == platform
    assert pc["model_requested"] == "gpt-5.1"
    assert pc["model_served"] == "gpt-5.1-2025-11-13"
    assert pc["service_tier"] == "flex"
    assert pc["tokens_reasoning"] == 12
    assert pc["stop_reason"] == "stop"


def test_openai_stream_chunk_details() -> None:
    chunk = ChatCompletionChunk.model_validate(
        {
            "id": "chatcmpl_1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-5.1-2025-11-13",
            "service_tier": "priority",
            "choices": [],
        }
    )
    details = OpenAIProvider().call_details_from_stream_chunk(chunk)
    assert details == CallDetails(model_served="gpt-5.1-2025-11-13", service_tier="priority")


class _FailingStream(_FakeStream):
    """A stream that delivers its events and then breaks, as a dropped
    connection does mid-response."""

    def __iter__(self) -> Any:
        yield from self._events
        raise ConnectionError("connection reset mid-stream")


def _stream_error(session: Session) -> dict[str, Any]:
    queue = session.event_queue
    assert isinstance(queue, MagicMock)
    (payload,) = [
        c.args[0]
        for c in queue.enqueue.call_args_list
        if c.args[0].get("event_type") == "llm_error"
    ]
    return payload


@pytest.mark.parametrize(
    ("configured", "local", "billing"),
    [
        (None, False, "metered"),
        (None, True, "local"),
        ("subscription", False, "subscription"),
        ("subscription", True, "subscription"),
    ],
)
def test_failed_stream_error_carries_the_calls_billing_mode(
    configured: str | None, local: bool, billing: str
) -> None:
    """The provider bills a failed stream's partial tokens as it would
    the call, so the llm_error carries the billing mode a post_call of the
    same client would: the configured one, else local for a loopback
    client, else metered."""
    start = _anthropic_message(output_tokens=7, output_tokens_details=None).model_dump()
    start["content"] = []
    start["stop_reason"] = None
    events = [RawMessageStartEvent.model_validate({"type": "message_start", "message": start})]
    session = _session(billing_mode=configured)
    real = MagicMock()
    real.create = MagicMock(return_value=_FailingStream(events))
    provider = AnthropicProvider(local=local)
    with pytest.raises(ConnectionError):
        list(SensorMessages(real, session, provider).create(stream=True, **KW))

    err = _stream_error(session)
    assert err["billing_mode"] == billing
    assert err["error"]["abort_reason"] == "error_mid_stream"
    assert err["error"]["partial_tokens_input"] > 0
    assert not [
        c
        for c in session.event_queue.enqueue.call_args_list  # type: ignore[attr-defined]
        if c.args[0].get("event_type") == "post_call"
    ]


def test_an_error_that_is_not_a_stream_failure_carries_no_billing_mode() -> None:
    """Only a failed stream's llm_error carries tokens to price; an error
    raised by the request itself stays as before."""
    session = _session(billing_mode="subscription")
    real = MagicMock()
    real.create = MagicMock(side_effect=ConnectionError("refused"))
    with pytest.raises(ConnectionError):
        SensorMessages(real, session, AnthropicProvider()).create(**KW)
    assert "billing_mode" not in _stream_error(session)


def test_configured_billing_mode_wins() -> None:
    session = _session(billing_mode="subscription")
    base._post_call(
        session,
        OpenAIProvider(platform="localhost", local=True),
        _chat_completion(),
        10,
        5,
        OPENAI_KW,
    )
    assert _post_call(session)["billing_mode"] == "subscription"


# ----- litellm ------------------------------------------------------------


def _litellm_response(cost: Any) -> ModelResponse:
    response = ModelResponse(
        model="claude-sonnet-4-5",
        choices=[{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    )
    response._hidden_params = {"response_cost": cost, "api_base": "https://user:pw@gw.example"}
    return response


@pytest.mark.parametrize("cost", [0.0042, 0.0])
def test_litellm_reports_its_computed_cost(cost: float) -> None:
    """A whole response's zero is a price like any other (a free model, an
    answer from litellm's cache)."""
    details = LitellmProvider().call_details(_litellm_response(cost))
    assert details == CallDetails(
        model_served="claude-sonnet-4-5", cost_reported=cost, cost_source="agent"
    )


@pytest.mark.parametrize("cost", [None, -1, "0.1", True, 1_000_000])
def test_litellm_ignores_a_cost_ingestion_would_reject(cost: Any) -> None:
    details = LitellmProvider().call_details(_litellm_response(cost))
    assert details == CallDetails(model_served="claude-sonnet-4-5")


def test_litellm_never_sends_a_provider() -> None:
    session = _session()
    base._post_call(session, LitellmProvider(), _litellm_response(0.01), 10, 5, KW)
    pc = _post_call(session)
    assert "provider" not in pc
    assert pc["cost_reported"] == 0.01
    assert pc["cost_source"] == "agent"
    assert "gw.example" not in repr(pc)


# litellm prices its stream object when the stream opens, before any token,
# so a chat stream carries a cost of 0.0 for every model litellm has a price
# for. The call's own cost is on the chunk that shows the usage in litellm
# 1.113, and nowhere in 1.106 and older; a mocked answer has that chunk only
# when the caller asked for usage.
LITELLM_SHOWS_A_STREAMS_COST = tuple(
    int(part) for part in importlib.metadata.version("litellm").split(".")[:2]
) >= (1, 113)
ASK_FOR_USAGE = {"stream_options": {"include_usage": True}}
STREAM_ENTRIES = ["completion", "acompletion", "router", "router-async"]
FREE = {"input_cost_per_token": 0, "output_cost_per_token": 0}
# How long the test waits for litellm's logging thread to store an answer.
CACHE_DEADLINE_S = 20.0


@pytest.fixture
def litellm_session(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    """The active session, with litellm patched as ``patch()`` patches it.
    The tests' answers come from litellm's ``mock_response``: nothing
    leaves the process."""
    session = _session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    patch_litellm_functions(quiet=True)
    yield session
    unpatch_litellm_functions(quiet=True)


def _read_litellm_stream(
    entry: str, model: str, *, model_info: dict[str, Any] | None = None, **kwargs: Any
) -> tuple[float | None, list[float]]:
    """Read one stream to its end through ``entry``: the cost on the stream
    object, and those its chunks show as they arrive (litellm writes to
    the first chunk again once the stream has ended)."""
    call = {"messages": KW["messages"], "stream": True, "mock_response": "hello", **kwargs}
    target: Any = litellm
    if entry.startswith("router"):
        deployment = {
            "model_name": "group",
            "litellm_params": {"model": model, "api_key": "k"},
            "model_info": model_info or {},
        }
        target, model = litellm.Router(model_list=[deployment]), "group"
    if entry in ("completion", "router"):
        stream = target.completion(model=model, **call)
        costs = [chunk._hidden_params.get("response_cost") for chunk in stream]
        return stream._hidden_params["response_cost"], [c for c in costs if c is not None]

    async def _read() -> tuple[float | None, list[float]]:
        stream = await target.acompletion(model=model, **call)
        costs = [chunk._hidden_params.get("response_cost") async for chunk in stream]
        return stream._hidden_params["response_cost"], [c for c in costs if c is not None]

    return asyncio.run(_read())


@pytest.mark.parametrize("entry", STREAM_ENTRIES)
def test_a_litellm_stream_reports_the_cost_its_last_chunk_shows(
    litellm_session: Session, entry: str
) -> None:
    placeholder, shown = _read_litellm_stream(entry, "gpt-4o-mini", **ASK_FOR_USAGE)
    assert placeholder == 0
    pc = _post_call(litellm_session)
    if not LITELLM_SHOWS_A_STREAMS_COST:
        assert shown == []
        assert "cost_reported" not in pc
        return
    (cost,) = shown
    assert cost > 0
    assert (pc["cost_reported"], pc["cost_source"]) == (cost, "agent")


@pytest.mark.parametrize("entry", STREAM_ENTRIES)
def test_a_litellm_stream_that_shows_no_cost_reports_none(
    litellm_session: Session, entry: str
) -> None:
    """The caller asked for no usage, so no chunk shows a cost. The stream
    object's zero is not one: the call is left to the server's estimate."""
    placeholder, shown = _read_litellm_stream(entry, "gpt-4o-mini")
    assert (placeholder, shown) == (0, [])
    pc = _post_call(litellm_session)
    assert "cost_reported" not in pc
    assert "cost_source" not in pc


@pytest.mark.parametrize("asked", [{}, ASK_FOR_USAGE], ids=["plain", "usage"])
@pytest.mark.parametrize("priced_by", ["catalogue", "call", "deployment"])
def test_a_free_litellm_stream_reports_a_cost_of_zero(
    litellm_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    priced_by: str,
    asked: dict[str, Any],
) -> None:
    """A model, a call or a Router deployment the caller priced at nothing
    costs nothing, streamed as not streamed."""
    if priced_by == "catalogue":
        entry = {**FREE, "litellm_provider": "openai", "mode": "chat"}
        monkeypatch.setitem(litellm.model_cost, "openai/fd-free", entry)
        placeholder, _ = _read_litellm_stream("completion", "openai/fd-free", **asked)
    elif priced_by == "call":
        placeholder, _ = _read_litellm_stream("completion", "openai/fd-priced", **FREE, **asked)
    else:
        info = {**FREE, "id": "fd-free-deployment"}
        placeholder, _ = _read_litellm_stream("router", "gpt-4o-mini", model_info=info, **asked)
    assert placeholder == 0
    pc = _post_call(litellm_session)
    assert (pc["cost_reported"], pc["cost_source"]) == (0, "agent")


def test_a_litellm_stream_answered_from_its_cache_reports_a_cost_of_zero(
    litellm_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from litellm.caching.caching import Cache

    # Building a Cache adds "cache" to these lists.
    for name in ("input_callback", "success_callback", "_async_success_callback"):
        monkeypatch.setattr(litellm, name, list(getattr(litellm, name)))
    monkeypatch.setattr(litellm, "cache", Cache(type="local"))
    call = {**KW, "model": "gpt-4o-mini", "stream": True, "mock_response": "hello"}
    # litellm stores a streamed answer on its logging thread, after the
    # stream's end.
    deadline = time.monotonic() + CACHE_DEADLINE_S
    hit = False
    while not hit:
        assert time.monotonic() < deadline, "litellm never answered from its cache"
        litellm_session.event_queue.enqueue.reset_mock()
        stream: Any = litellm.completion(**call, caching=True)
        hit = stream._hidden_params.get("cache_hit") is True
        list(stream)
    pc = _post_call(litellm_session)
    assert (pc["cost_reported"], pc["cost_source"]) == (0, "agent")


# ----- shared pieces ------------------------------------------------------


def test_call_details_merge() -> None:
    first = CallDetails(model_served="m", service_tier="standard", server_tool_use={"a": 2})
    later = CallDetails(speed="fast", server_tool_use={"a": 1, "b": 4})
    assert first.merged(later) == CallDetails(
        model_served="m",
        service_tier="standard",
        speed="fast",
        server_tool_use={"a": 2, "b": 4},
    )


def test_merge_usage_keeps_the_optional_shares() -> None:
    start = TokenUsage(input_tokens=10, cache_creation_tokens=5, cache_creation_1h_tokens=5)
    delta = TokenUsage(output_tokens=20, reasoning_tokens=8)
    merged = base._merge_usage(start, delta)
    assert merged.reasoning_tokens == 8
    assert merged.cache_creation_1h_tokens == 5
    assert base._merge_usage(TokenUsage(), TokenUsage()).reasoning_tokens is None


@pytest.mark.parametrize(
    ("host", "platform"),
    [
        ("api.openai.com", "openai"),
        ("my-resource.openai.azure.com", "azure"),
        ("my-resource.cognitiveservices.azure.com", "azure"),
        ("api.anthropic.com", "anthropic"),
        ("openai.com.evil.example", "openai.com.evil.example"),
        ("localhost", "localhost"),
    ],
)
def test_platform_for_openai_and_azure_hosts(host: str, platform: str) -> None:
    assert platform_for_host(host) == platform


@pytest.mark.parametrize(
    ("host", "local"),
    [
        ("localhost", True),
        ("model.localhost", True),
        ("127.0.0.1", True),
        ("127.8.9.1", True),
        ("::1", True),
        ("[::1]", True),
        ("10.0.0.5", False),
        ("192.168.1.20", False),
        ("api.openai.com", False),
    ],
)
def test_loopback_hosts(host: str, local: bool) -> None:
    assert is_loopback_host(host) is local


def test_endpoint_of_reads_the_client_host() -> None:
    client = MagicMock()
    client.base_url.host = "127.0.0.1"
    assert endpoint_of(client, "openai").local is True
    assert endpoint_of(object(), "openai").platform == "openai"


# ----- init ---------------------------------------------------------------


def test_init_rejects_an_unknown_billing_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLIGHTDECK_BILLING_MODE", raising=False)
    with pytest.raises(ConfigurationError, match="billing_mode"):
        flightdeck_sensor.init(server="http://localhost:9999", token="tok", billing_mode="free")


def test_billing_mode_env_overrides_the_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLIGHTDECK_BILLING_MODE", "bogus")
    with pytest.raises(ConfigurationError, match="bogus"):
        flightdeck_sensor.init(server="http://localhost:9999", token="tok", billing_mode="metered")


# ----- review additions ---------------------------------------------------


def _chunk(body: dict[str, Any]) -> ChatCompletionChunk:
    return ChatCompletionChunk.model_validate(
        {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "gpt-5.1", **body}
    )


def test_streamed_reasoning_larger_than_the_merged_output_is_dropped() -> None:
    # The stream guard merges usage field by field (the larger value
    # wins), so a reasoning count can end up above the output total; the
    # sensor then leaves it out rather than get the event rejected.
    events = [
        _chunk({"choices": [{"index": 0, "delta": {"content": "hi"}}]}),
        _chunk(
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 4,
                    "total_tokens": 14,
                    "completion_tokens_details": {"reasoning_tokens": 9},
                },
            }
        ),
    ]
    session = _session()
    guarded = base.call_stream(
        lambda **kw: _FakeStream(events),
        {**OPENAI_KW, "stream": True},
        session,
        OpenAIProvider(platform="openai"),
    )
    list(guarded)
    pc = _post_call(session)
    assert pc["tokens_output"] == 4
    assert "tokens_reasoning" not in pc
    assert pc["model_served"] == "gpt-5.1"


def test_openai_responses_details_from_a_real_response() -> None:
    response = Response.model_validate(
        {
            "id": "resp_1",
            "object": "response",
            "created_at": 1,
            "model": "gpt-5.1-2025-11-13",
            "service_tier": "default",
            "status": "completed",
            "output": [],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "usage": {
                "input_tokens": 20,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": 30,
                "output_tokens_details": {"reasoning_tokens": 18},
                "total_tokens": 50,
            },
        }
    )
    provider = OpenAIProvider()
    assert provider.extract_usage(response).reasoning_tokens == 18
    assert provider.call_details(response) == CallDetails(
        model_served="gpt-5.1-2025-11-13", service_tier="default"
    )


def test_call_details_read_through_a_raw_response_wrapper() -> None:
    raw = MagicMock()
    raw.parse.return_value = _anthropic_message()
    details = AnthropicProvider().call_details(raw)
    assert details is not None
    assert details.model_served == "claude-sonnet-4-5-20250929"
    assert details.server_tool_use == {"web_search_requests": 2}


def test_long_non_ascii_strings_are_clipped_to_256_bytes() -> None:
    clipped = base._clip_utf8("é" * 200, 256)
    assert len(clipped.encode("utf-8")) <= 256
    assert clipped == "é" * 128
    assert base._clip_utf8("short", 256) == "short"


@pytest.mark.parametrize("host", ["::1", "[::1]", "127.0.0.1", "localhost.", "::ffff:127.0.0.1"])
def test_every_loopback_spelling_is_local_and_labelled_localhost(host: str) -> None:
    client = MagicMock()
    client.base_url.host = host
    endpoint = endpoint_of(client, "openai")
    assert endpoint.local is True
    assert endpoint.platform == "localhost"


def test_billing_mode_is_case_and_space_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLIGHTDECK_BILLING_MODE", " Local ")
    captured: dict[str, Any] = {}

    def _fake_session(*, config: SensorConfig, **_: Any) -> MagicMock:
        captured["billing_mode"] = config.billing_mode
        raise RuntimeError("stop after config")

    monkeypatch.setattr(flightdeck_sensor, "Session", _fake_session)
    try:
        with pytest.raises(RuntimeError, match="stop after config"):
            flightdeck_sensor.init(server="http://localhost:9999", token="tok")
    finally:
        flightdeck_sensor._client = None
    assert captured["billing_mode"] == "local"
