"""A stream that fails partway is reported with what prices its tokens.

The provider bills what a failed stream delivered. Its ``llm_error`` names
those tokens as a ``post_call`` names a call's: the input with its cache
reads and writes (and the one-hour share of the writes), the output, the
billing mode and the platform. Each row below drives one streamed path of a
real SDK client whose response body is cut, as a dropped connection cuts it,
once the provider has said what it bills, and compares the ``llm_error`` with
the ``post_call`` of the same stream read to its end.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx
import litellm
import openai
import pytest
from google import genai
from google.genai import types

import flightdeck_sensor
from flightdeck_sensor.interceptor.anthropic import (
    patch_anthropic_classes,
    unpatch_anthropic_classes,
)
from flightdeck_sensor.interceptor.google_genai import patch_google_genai, unpatch_google_genai
from flightdeck_sensor.interceptor.litellm import (
    patch_litellm_functions,
    unpatch_litellm_functions,
)
from flightdeck_sensor.interceptor.openai import patch_openai_classes, unpatch_openai_classes

from ._stream_parity_fakes import SSE_HEADERS, events_of, make_session
from .test_anthropic_resource_patch import (
    _bedrock_streams_as_sse,  # noqa: F401 - autouse: Bedrock's framing served as SSE
    _build,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from flightdeck_sensor.core.session import Session

CLAUDE = "claude-sonnet-4-5"
GPT = "gpt-5.1"
GEMINI = "gemini-2.5-flash"
MESSAGES = [{"role": "user", "content": "hi"}]
AZURE = {"api_version": "2024-10-21", "azure_endpoint": "https://fd-cut.openai.azure.com"}

# The tokens each provider says it bills, by what of the input was cached.
# ``input`` is the whole input, cached parts included, as the events carry it.
UNCACHED, READS, WRITES, ONE_HOUR, OUTPUT = 100, 2000, 600, 400, 7


class Cached(NamedTuple):
    reads: int
    writes: int
    one_hour: int


CACHED = Cached(READS, WRITES, ONE_HOUR)
NOTHING_CACHED = Cached(0, 0, 0)


class _Body(httpx.SyncByteStream, httpx.AsyncByteStream):
    """Server-sent events, whole or cut: after the last of them the read
    fails as it does on a dropped connection."""

    def __init__(self, events: list[dict[str, Any]], *, cut: bool) -> None:
        self._events = events
        self._cut = cut

    def _frames(self) -> Iterator[bytes]:
        for event in self._events:
            name = f"event: {event['type']}\n" if "type" in event else ""
            yield f"{name}data: {json.dumps(event)}\n\n".encode()

    def __iter__(self) -> Iterator[bytes]:
        yield from self._frames()
        if self._cut:
            raise httpx.ReadError("connection reset")

    async def __aiter__(self) -> Any:
        for frame in self._frames():
            yield frame
        if self._cut:
            raise httpx.ReadError("connection reset")


# ----- what each API streams --------------------------------------------------
#
# ``(events up to the cut, the rest of the stream)``.

Events = tuple[list[dict[str, Any]], list[dict[str, Any]]]


def _anthropic_events(cached: Cached) -> Events:
    usage = {
        "input_tokens": UNCACHED,
        "cache_read_input_tokens": cached.reads,
        "cache_creation_input_tokens": cached.writes,
        "cache_creation": {
            "ephemeral_5m_input_tokens": cached.writes - cached.one_hour,
            "ephemeral_1h_input_tokens": cached.one_hour,
        },
        "output_tokens": OUTPUT,
    }
    message = {
        "id": "msg_cut",
        "type": "message",
        "role": "assistant",
        "model": CLAUDE,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": usage,
    }
    text = {"type": "text", "text": ""}
    delta = {"type": "text_delta", "text": "Hel"}
    return (
        [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": text},
            {"type": "content_block_delta", "index": 0, "delta": delta},
        ],
        [
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": OUTPUT},
            },
            {"type": "message_stop"},
        ],
    )


def _openai_usage(cached: Cached) -> dict[str, Any]:
    prompt = UNCACHED + cached.reads + cached.writes
    return {
        "prompt_tokens": prompt,
        "completion_tokens": OUTPUT,
        "total_tokens": prompt + OUTPUT,
        "prompt_tokens_details": {
            "cached_tokens": cached.reads,
            "cache_write_tokens": cached.writes,
        },
    }


def _chat_events(cached: Cached, *, usage_on_every_chunk: bool = False) -> Events:
    """OpenAI says what it bills in the last chunk, which a stream can
    still be cut after; some compatible servers say it in every chunk."""
    head = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": GPT}
    usage = _openai_usage(cached)
    said = {"usage": usage} if usage_on_every_chunk else {}
    text = [{"index": 0, "delta": {"role": "assistant", "content": "Hel"}, "finish_reason": None}]
    stop = [{"index": 0, "delta": {}, "finish_reason": "stop"}]
    if usage_on_every_chunk:
        return [{**head, "choices": text, **said}], [{**head, "choices": stop, **said}]
    return [
        {**head, "choices": text},
        {**head, "choices": stop},
        {**head, "choices": [], "usage": usage},
    ], []


def _legacy_events(cached: Cached) -> Events:
    head = {"id": "c", "object": "text_completion", "created": 1, "model": GPT}
    choice = {"index": 0, "text": "Hel", "logprobs": None, "finish_reason": "stop"}
    usage = _openai_usage(cached)
    return [{**head, "choices": [choice]}, {**head, "choices": [], "usage": usage}], []


def _responses_events(cached: Cached) -> Events:
    usage = _openai_usage(cached)
    response = {
        "id": "resp_cut",
        "object": "response",
        "created_at": 1,
        "model": GPT,
        "status": "in_progress",
        "output": [],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
    }
    completed = {
        **response,
        "status": "completed",
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": OUTPUT,
            "total_tokens": usage["total_tokens"],
            "input_tokens_details": usage["prompt_tokens_details"],
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }
    return [
        {"type": "response.created", "sequence_number": 0, "response": response},
        {"type": "response.completed", "sequence_number": 1, "response": completed},
    ], []


def _gemini_events(cached: Cached) -> Events:
    def chunk(text: str, **fields: Any) -> dict[str, Any]:
        content = {"role": "model", "parts": [{"text": text}]}
        return {
            "candidates": [{"content": content, "index": 0, **fields}],
            "usageMetadata": {
                "promptTokenCount": UNCACHED + cached.reads,
                "cachedContentTokenCount": cached.reads,
                "candidatesTokenCount": OUTPUT,
            },
            "modelVersion": GEMINI,
        }

    return [chunk("Hel")], [chunk("lo", finishReason="STOP")]


# ----- the clients ------------------------------------------------------------

Server = Any  # an httpx handler


def _claude(name: str) -> Callable[[Server, bool], Any]:
    def call(server: Server, is_async: bool) -> Any:
        client = _build(f"Async{name}" if is_async else name, server)
        return client.messages.create(model=CLAUDE, max_tokens=9, messages=MESSAGES, stream=True)

    return call


def _claude_helper(server: Server, is_async: bool) -> Any:
    client = _build("AsyncAnthropic" if is_async else "Anthropic", server)
    return client.messages.stream(model=CLAUDE, max_tokens=9, messages=MESSAGES)


def _http(server: Server, is_async: bool) -> Any:
    transport = httpx.MockTransport(server)
    return (httpx.AsyncClient if is_async else httpx.Client)(transport=transport)


def _openai_client(server: Server, is_async: bool, **options: Any) -> Any:
    azure = "azure_endpoint" in options
    cls: Any
    if is_async:
        cls = openai.AsyncAzureOpenAI if azure else openai.AsyncOpenAI
    else:
        cls = openai.AzureOpenAI if azure else openai.OpenAI
    http = _http(server, is_async)
    return cls(api_key="k", max_retries=0, http_client=http, **options)


def _chat(**options: Any) -> Callable[[Server, bool], Any]:
    return lambda server, is_async: _openai_client(
        server, is_async, **options
    ).chat.completions.create(model=GPT, messages=MESSAGES, stream=True)


def _responses(**options: Any) -> Callable[[Server, bool], Any]:
    return lambda server, is_async: _openai_client(server, is_async, **options).responses.create(
        model=GPT, input="hi", stream=True
    )


def _legacy(**options: Any) -> Callable[[Server, bool], Any]:
    return lambda server, is_async: _openai_client(server, is_async, **options).completions.create(
        model=GPT, prompt="hi", stream=True
    )


def _litellm_chat(server: Server, is_async: bool) -> Any:
    send: Any = litellm.acompletion if is_async else litellm.completion
    client = _openai_client(server, is_async)
    return send(model=f"openai/{GPT}", messages=MESSAGES, stream=True, client=client)


def _gemini(**options: Any) -> Callable[[Server, bool], Any]:
    def call(server: Server, is_async: bool) -> Any:
        http = types.HttpOptions(
            httpx_client=_http(server, False), httpx_async_client=_http(server, True)
        )
        client = genai.Client(api_key="k", http_options=http, **options)
        models: Any = client.aio.models if is_async else client.models
        return models.generate_content_stream(model=GEMINI, contents="hi")

    return call


class Path(NamedTuple):
    call: Callable[[Server, bool], Any]
    events: Callable[[Cached], Events]
    # ``provider_metadata.platform``; None: the path cannot tell, on a
    # post_call either.
    platform: str | None
    billing: str = "metered"
    # What of CACHED the API has a count for.
    counts: Cached = Cached(READS, WRITES, 0)
    # Whether the API reports a one-hour share at all.
    says_one_hour: bool = False


CLAUDE_SAYS: dict[str, Any] = {"counts": CACHED, "says_one_hour": True}
PATHS = {
    "anthropic": Path(_claude("Anthropic"), _anthropic_events, "anthropic", **CLAUDE_SAYS),
    "anthropic-helper": Path(_claude_helper, _anthropic_events, "anthropic", **CLAUDE_SAYS),
    "bedrock": Path(_claude("AnthropicBedrock"), _anthropic_events, "bedrock", **CLAUDE_SAYS),
    "vertex": Path(_claude("AnthropicVertex"), _anthropic_events, "vertex", **CLAUDE_SAYS),
    "foundry": Path(_claude("AnthropicFoundry"), _anthropic_events, "foundry", **CLAUDE_SAYS),
    "openai-chat": Path(_chat(), _chat_events, "openai"),
    "azure-chat": Path(_chat(**AZURE), _chat_events, "azure"),
    "gateway-chat": Path(
        _chat(base_url="https://llm.example.com/v1"), _chat_events, "llm.example.com"
    ),
    "local-chat": Path(
        _chat(base_url="http://127.0.0.1:11434/v1"), _chat_events, "localhost", "local"
    ),
    "openai-responses": Path(_responses(), _responses_events, "openai"),
    "azure-responses": Path(_responses(**AZURE), _responses_events, "azure"),
    "openai-legacy": Path(_legacy(), _legacy_events, "openai"),
    "azure-legacy": Path(_legacy(**AZURE), _legacy_events, "azure"),
    "litellm-chat": Path(
        _litellm_chat, lambda cached: _chat_events(cached, usage_on_every_chunk=True), None
    ),
    "gemini": Path(_gemini(), _gemini_events, "gemini-api", counts=Cached(READS, 0, 0)),
    "gemini-vertex": Path(
        _gemini(vertexai=True), _gemini_events, "vertex", counts=Cached(READS, 0, 0)
    ),
}


# ----- the sensor ---------------------------------------------------------------


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch, tiktoken_unavailable: None) -> Iterator[Session]:
    """An active session with every SDK below patched."""
    made = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", made)
    patch_anthropic_classes(quiet=True)
    patch_openai_classes(quiet=True)
    patch_litellm_functions(quiet=True)
    patch_google_genai(quiet=True)
    yield made
    unpatch_google_genai()
    unpatch_litellm_functions(quiet=True)
    unpatch_openai_classes()
    unpatch_anthropic_classes()


def _read(path: Path, cached: Cached, is_async: bool, *, cut: bool) -> None:
    until_cut, rest = path.events(cached)
    events = until_cut if cut else until_cut + rest

    def serve(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=SSE_HEADERS, stream=_Body(events, cut=cut))

    async def serve_async(request: httpx.Request) -> httpx.Response:
        return serve(request)

    async def drain() -> None:
        # ``messages.stream()`` gives a context manager, every other call
        # an awaitable of the stream.
        made = path.call(serve_async, True)
        if hasattr(made, "__aenter__"):
            async with made as stream:
                async for _ in stream:
                    pass
            return
        async for _ in await made:
            pass

    if is_async:
        asyncio.run(drain())
        return
    made = path.call(serve, False)
    with made if path.call is _claude_helper else contextlib.nullcontext(made) as stream:
        for _ in stream:
            pass


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("cached", [CACHED, NOTHING_CACHED], ids=["cached", "uncached"])
@pytest.mark.parametrize("path", list(PATHS.values()), ids=list(PATHS))
def test_a_failed_stream_names_its_tokens_as_a_call_does(
    session: Session, path: Path, cached: Cached, is_async: bool
) -> None:
    """The counts, the billing mode and the platform of the ``llm_error``
    are those the provider reported, and those the ``post_call`` of the
    same stream carries when it is read to its end."""
    with pytest.raises(Exception, match="connection reset|Connection error"):
        _read(path, cached, is_async, cut=True)
    assert events_of(session, "post_call") == []
    (failed,) = events_of(session, "llm_error")

    error = failed["error"]
    assert (error["error_type"], error["abort_reason"]) == ("stream_error", "error_mid_stream")
    reads, writes = min(cached.reads, path.counts.reads), min(cached.writes, path.counts.writes)
    expected = {
        "partial_tokens_input": UNCACHED + reads + writes,
        "partial_tokens_output": OUTPUT,
        "partial_tokens_cache_read": reads,
        "partial_tokens_cache_creation": writes,
    }
    if path.says_one_hour:
        expected["partial_tokens_cache_creation_1h"] = cached.one_hour
    assert {k: v for k, v in error.items() if k.startswith("partial_tokens_")} == expected
    assert failed["billing_mode"] == path.billing
    if path.platform is None:
        assert "provider_metadata" not in failed
    else:
        assert failed["provider_metadata"] == {"platform": path.platform}

    _read(path, cached, is_async, cut=False)
    (call,) = events_of(session, "post_call")
    assert {
        f"partial_{key}": call[key]
        for key in (
            "tokens_input",
            "tokens_output",
            "tokens_cache_read",
            "tokens_cache_creation",
            "tokens_cache_creation_1h",
        )
        if key in call
    } == expected
    assert call["billing_mode"] == failed["billing_mode"]
    assert (call.get("provider_metadata") or {}).get("platform") == path.platform


def test_a_stream_that_fails_before_any_usage_reports_no_counts(session: Session) -> None:
    """OpenAI had not said what it bills: no count is made up, and the
    platform and billing mode still say what the call was."""
    path = PATHS["azure-chat"]._replace(events=lambda cached: (_chat_events(cached)[0][:1], []))
    with pytest.raises(Exception, match="connection reset|Connection error"):
        _read(path, CACHED, False, cut=True)
    (failed,) = events_of(session, "llm_error")
    assert [key for key in failed["error"] if key.startswith("partial_")] == ["partial_chunks"]
    assert failed["provider_metadata"] == {"platform": "azure"}
    assert failed["billing_mode"] == "metered"


def test_a_one_hour_share_larger_than_the_cache_writes_is_left_out(session: Session) -> None:
    """Ingestion refuses an event whose one-hour share exceeds its cache
    writes, and the tokens with it; a ``post_call`` leaves such a share out
    too."""
    path = PATHS["anthropic"]
    malformed = Cached(READS, WRITES, WRITES + 1)
    with pytest.raises(Exception, match="connection reset|Connection error"):
        _read(path, malformed, False, cut=True)
    (failed,) = events_of(session, "llm_error")
    assert failed["error"]["partial_tokens_cache_creation"] == WRITES
    assert "partial_tokens_cache_creation_1h" not in failed["error"]


def test_an_error_that_is_not_a_failed_stream_names_no_platform(session: Session) -> None:
    """A refused request has no tokens to price: its ``llm_error`` stays as
    it was."""

    def refuse(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"type": "rate_limit_error", "message": "no"}})

    client = _build("Anthropic", refuse)
    with pytest.raises(Exception, match="429"):
        client.messages.create(model=CLAUDE, max_tokens=9, messages=MESSAGES)
    (failed,) = events_of(session, "llm_error")
    assert "provider_metadata" not in failed
    assert "billing_mode" not in failed
