"""A direct call to OpenAI's legacy completions endpoint
(``client.completions.create``) is policed and metered like a chat call:
one ``pre_call`` and one ``post_call`` with the provider's tokens, the
policy checked before the request, its ``prompt`` and response stored
only with capture on, and the caller reads what it reads without the
sensor.

Driven through the installed SDK against a fake server behind an
``httpx.MockTransport``, for every way to make the call (plain and
streamed, through the raw and streaming views on the resource and on the
client), on a sync and an async client, class-patched and wrapped. Needs
the OpenAI SDK alone, so the lane on the oldest supported openai runs it.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx
import openai
import pytest

import flightdeck_sensor
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.interceptor.openai import (
    SensorLegacyCompletions,
    patch_openai_classes,
    unpatch_openai_classes,
)
from flightdeck_sensor.providers.openai import OpenAILegacyCompletionsProvider

from ._stream_parity_fakes import (
    OPENAI_USAGE,
    SSE_HEADERS,
    OpenAIServer,
    events_of,
    full_dump,
    make_session,
    openai_usage_body,
    set_dump,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from flightdeck_sensor.core.session import Session

MODEL = "gpt-3.5-turbo-instruct"
SERVED_MODEL = "gpt-4o-mini-2024-07-18"  # what the fake server answers with
PROMPT = "fd-legacy-secret-prompt"
REPLY = "Hello"  # the text both the plain and the streamed answer carry


class Server(OpenAIServer):
    """The fake OpenAI server, answering a request that does not stream
    with a whole ``text_completion`` too."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("stream"):
            return super().__call__(request)
        self.bodies.append(json.loads(request.content))
        choice = {"text": REPLY, "index": 0, "logprobs": None, "finish_reason": "stop"}
        body = {
            "id": "cmpl-parity",
            "object": "text_completion",
            "created": 1700000000,
            "model": SERVED_MODEL,
            "choices": [choice],
            "usage": openai_usage_body(),
        }
        return httpx.Response(200, json=body, headers={"x-request-id": "req_legacy"})


class Way(NamedTuple):
    """One way to make the call: through which of the SDK's views, taken
    from the client or from the resource, streamed or not."""

    view: str | None = None
    on_client: bool = False
    stream: bool = False


RAW, STREAMING = "with_raw_response", "with_streaming_response"
WAYS = {
    "create": Way(),
    "create-stream": Way(stream=True),
    "raw": Way(RAW),
    "raw-stream": Way(RAW, stream=True),
    "streaming": Way(STREAMING),
    "streaming-stream": Way(STREAMING, stream=True),
    "client-raw": Way(RAW, on_client=True),
    "client-raw-stream": Way(RAW, on_client=True, stream=True),
    "client-streaming": Way(STREAMING, on_client=True),
    "client-streaming-stream": Way(STREAMING, on_client=True, stream=True),
}
every_way = pytest.mark.parametrize("way", list(WAYS.values()), ids=list(WAYS))
sync_and_async = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
patched_and_wrapped = pytest.mark.parametrize("wrapped", [False, True], ids=["patched", "wrapped"])


def _client(
    server: Callable[[httpx.Request], httpx.Response], is_async: bool, base_url: str | None = None
) -> Any:
    transport = httpx.MockTransport(server)
    options: dict[str, Any] = {"api_key": "test", "max_retries": 0, "base_url": base_url}
    if is_async:
        return openai.AsyncOpenAI(http_client=httpx.AsyncClient(transport=transport), **options)
    return openai.OpenAI(http_client=httpx.Client(transport=transport), **options)


def _create_of(client: Any, way: Way) -> Any:
    if way.view is None:
        return client.completions.create
    if way.on_client:
        return getattr(client, way.view).completions.create
    return getattr(client.completions, way.view).create


def _read(client: Any, way: Way, is_async: bool, **kwargs: Any) -> list[Any]:
    """Make the call and read its answer as a caller does: the chunks of a
    streamed call, or the one completion."""
    request = {"model": MODEL, "prompt": PROMPT, **kwargs}
    if way.stream:
        request["stream"] = True
    if is_async:
        return asyncio.run(_aread(client, way, request))
    answer = _create_of(client, way)(**request)
    if way.view == STREAMING:
        with answer as response:
            parsed = response.parse()
            return list(parsed) if way.stream else [parsed]
    parsed = answer.parse() if way.view == RAW else answer
    return list(parsed) if way.stream else [parsed]


async def _aread(client: Any, way: Way, request: dict[str, Any]) -> list[Any]:
    answer = _create_of(client, way)(**request)
    if way.view == STREAMING:
        async with answer as response:
            parsed = await response.parse()
            return [chunk async for chunk in parsed] if way.stream else [parsed]
    parsed = await answer
    if way.view == RAW:
        parsed = parsed.parse()
        if inspect.isawaitable(parsed):
            parsed = await parsed
    return [chunk async for chunk in parsed] if way.stream else [parsed]


@pytest.fixture(autouse=True)
def _unpatched_afterwards() -> Iterator[None]:
    yield
    unpatch_openai_classes()


class _Sensed(NamedTuple):
    client: Any
    server: Server
    session: Session


def _sensed(
    monkeypatch: pytest.MonkeyPatch, *, is_async: bool, wrapped: bool = False, capture: bool = False
) -> _Sensed:
    """A client the sensor intercepts, by the class patch or ``wrap()``."""
    session = make_session(capture_prompts=capture)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    server = Server()
    if wrapped:
        client = flightdeck_sensor.wrap(_client(server, is_async), quiet=True)
    else:
        patch_openai_classes(quiet=True)
        client = _client(server, is_async)
    return _Sensed(client, server, session)


def _enqueued(session: Session) -> list[dict[str, Any]]:
    return [c.args[0] for c in session.event_queue.enqueue.call_args_list]  # type: ignore[attr-defined]


def _kinds(session: Session) -> list[str]:
    return [event["event_type"] for event in _enqueued(session)]


# ----- metered once, and the caller sees what it sees without the sensor -----


@every_way
@sync_and_async
@patched_and_wrapped
def test_the_call_is_metered_once_and_reads_as_without_the_sensor(
    monkeypatch: pytest.MonkeyPatch, way: Way, is_async: bool, wrapped: bool
) -> None:
    plain_server = Server()
    plain = _read(_client(plain_server, is_async), way, is_async)
    sensed = _sensed(monkeypatch, is_async=is_async, wrapped=wrapped, capture=True)

    read = _read(sensed.client, way, is_async)

    assert [full_dump(c) for c in read] == [full_dump(c) for c in plain]
    assert [set_dump(c) for c in read] == [set_dump(c) for c in plain]
    # The one difference in the request: a stream's usage is asked for.
    (sent,) = sensed.server.bodies
    (unsensored,) = plain_server.bodies
    asked = {"stream_options": {"include_usage": True}} if way.stream else {}
    assert sent == {**unsensored, **asked}

    assert _kinds(sensed.session) == ["pre_call", "post_call"]
    pre_call, post_call = _enqueued(sensed.session)
    assert pre_call["model"] == MODEL
    assert pre_call["tokens_input"] > 0
    assert (post_call["tokens_input"], post_call["tokens_output"]) == OPENAI_USAGE
    assert (post_call["model_requested"], post_call["model_served"]) == (MODEL, SERVED_MODEL)
    assert post_call["stop_reason"] == "stop"
    assert ("streaming" in post_call) is way.stream
    if way.stream:
        assert post_call["streaming"]["final_outcome"] == "completed"
        assert post_call["streaming"]["chunk_count"] == len(plain)


@every_way
@sync_and_async
def test_with_capture_on_the_prompt_and_the_response_are_stored_as_the_provider_has_them(
    monkeypatch: pytest.MonkeyPatch, way: Way, is_async: bool
) -> None:
    """The ``prompt`` under its own slot, never as a chat message, and the
    ``text_completion`` a plain call returns, for a streamed one too."""
    sensed = _sensed(monkeypatch, is_async=is_async, capture=True)
    _read(sensed.client, way, is_async)

    pre_call, post_call = _enqueued(sensed.session)
    assert pre_call.get("content") is None
    assert post_call["has_content"] is True
    content = post_call["content"]
    assert content["input"] == PROMPT
    assert (content["messages"], content["system"], content["tools"]) == ([], None, None)
    assert (content["provider"], content["model"]) == ("openai", MODEL)
    response = content["response"]
    assert response["object"] == "text_completion"
    assert response["model"] == SERVED_MODEL
    (choice,) = response["choices"]
    assert (choice["text"], choice["finish_reason"]) == (REPLY, "stop")
    assert response["usage"]["prompt_tokens"] == OPENAI_USAGE[0]
    assert response["usage"]["completion_tokens"] == OPENAI_USAGE[1]


@every_way
@sync_and_async
def test_with_capture_off_nothing_of_the_prompt_or_the_response_is_stored_or_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    way: Way,
    is_async: bool,
) -> None:
    sensed = _sensed(monkeypatch, is_async=is_async)
    with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"):
        read = _read(sensed.client, way, is_async)

    assert "".join(chunk.choices[0].text for chunk in read if chunk.choices) == REPLY
    (post_call,) = events_of(sensed.session, "post_call")
    assert (post_call["tokens_input"], post_call["tokens_output"]) == OPENAI_USAGE
    assert not post_call.get("has_content")
    sent = json.dumps(_enqueued(sensed.session), default=repr)
    logged = "\n".join(
        f"{r.getMessage()} {r.exc_text or ''}"
        for r in caplog.records
        if r.name.startswith("flightdeck_sensor")
    )
    for text in (PROMPT, REPLY):
        assert text not in sent
        assert text not in logged


# ----- policed before the request --------------------------------------------


@every_way
@sync_and_async
@patched_and_wrapped
def test_a_blocking_policy_refuses_the_call_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch, way: Way, is_async: bool, wrapped: bool
) -> None:
    sensed = _sensed(monkeypatch, is_async=is_async, wrapped=wrapped)
    sensed.session.policy = PolicyCache(token_limit=1, block_at_pct=1)

    with pytest.raises(flightdeck_sensor.BudgetExceededError):
        _read(sensed.client, way, is_async)

    assert sensed.server.bodies == []
    assert _kinds(sensed.session) == ["pre_call", "policy_block"]


@sync_and_async
def test_with_no_session_the_call_is_the_sdks_own(
    monkeypatch: pytest.MonkeyPatch, is_async: bool
) -> None:
    patch_openai_classes(quiet=True)
    monkeypatch.setattr(flightdeck_sensor, "_session", None)
    server = Server()
    client = _client(server, is_async)
    _read(client, WAYS["create-stream"], is_async)
    assert server.bodies == [{"model": MODEL, "prompt": PROMPT, "stream": True}]


# ----- the prompt's forms -----------------------------------------------------


@pytest.mark.parametrize(
    "prompt",
    ["one prompt", ["first", "second"], [1212, 318, 257], [[1212, 318], [257]]],
    ids=["text", "texts", "token-ids", "token-id-lists"],
)
def test_every_form_of_the_prompt_is_estimated_and_stored_as_sent(
    monkeypatch: pytest.MonkeyPatch, prompt: Any
) -> None:
    sensed = _sensed(monkeypatch, is_async=False, capture=True)
    _read(sensed.client, WAYS["create"], False, prompt=prompt)

    (sent,) = sensed.server.bodies
    assert sent["prompt"] == prompt
    pre_call, post_call = _enqueued(sensed.session)
    assert pre_call["tokens_input"] > 0
    assert post_call["content"]["input"] == prompt


def test_token_ids_are_estimated_as_the_tokens_they_are() -> None:
    estimate = OpenAILegacyCompletionsProvider().estimate_tokens
    assert estimate({"model": MODEL, "prompt": [1212, 318, 257]}) == (3, "tiktoken")
    assert estimate({"model": MODEL, "prompt": [[1212, 318], [257]]}) == (3, "tiktoken")
    assert estimate({"model": MODEL, "prompt": None}) == (0, "none")


def test_a_prompt_left_out_with_the_sdks_sentinel_is_stored_as_none() -> None:
    provider = OpenAILegacyCompletionsProvider(capture_prompts=True)
    request = {"model": MODEL, "prompt": openai.NOT_GIVEN}
    assert provider.estimate_tokens(request) == (0, "none")
    content = provider.extract_content(request, None)
    assert content is not None
    assert content.input is None


# ----- a server that refuses ``stream_options`` --------------------------------

# An OpenAI-compatible server's address, which is not OpenAI's own API.
COMPATIBLE = "https://llm.internal.example/v1"
NAMED = "Unrecognized request argument supplied: stream_options"
UNNAMED = "Extra inputs are not permitted"


class StrictServer(Server):
    """Refuses a request that carries ``stream_options``, with ``status``
    and ``message``; streams any other, with usage on its last chunk
    unasked when ``usage_unasked``."""

    def __init__(
        self, status: int = 400, message: str = NAMED, *, usage_unasked: bool = False
    ) -> None:
        super().__init__()
        self.status = status
        self.message = message
        self.usage_unasked = usage_unasked

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "stream_options" in body:
            self.bodies.append(body)
            return _refusal(self.status, self.message)
        answer = super().__call__(request)
        if not self.usage_unasked:
            return answer
        choice = {"text": "", "index": 0, "logprobs": None, "finish_reason": "stop"}
        last = {
            "id": "cmpl-parity",
            "object": "text_completion",
            "created": 1700000000,
            "model": SERVED_MODEL,
            "choices": [choice],
            "usage": openai_usage_body(),
        }
        stream = answer.content.replace(
            b"data: [DONE]", f"data: {json.dumps(last)}\n\ndata: [DONE]".encode()
        )
        return httpx.Response(200, content=stream, headers=SSE_HEADERS)


def _refusal(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, "type": "invalid"}})


STREAMED_WAYS = {name: way for name, way in WAYS.items() if way.stream}
every_streamed_way = pytest.mark.parametrize(
    "way", list(STREAMED_WAYS.values()), ids=list(STREAMED_WAYS)
)


def _sensed_at(
    monkeypatch: pytest.MonkeyPatch,
    server: Any,
    *,
    is_async: bool,
    wrapped: bool = False,
    base_url: str | None = COMPATIBLE,
) -> tuple[Any, Session]:
    """A client of ``server`` the sensor intercepts, capture on."""
    session = make_session(capture_prompts=True)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    if wrapped:
        client = flightdeck_sensor.wrap(_client(server, is_async, base_url), quiet=True)
        return client, session
    patch_openai_classes(quiet=True)
    return _client(server, is_async, base_url), session


@every_streamed_way
@sync_and_async
@patched_and_wrapped
@pytest.mark.parametrize(("status", "message"), [(400, NAMED), (422, UNNAMED)])
def test_a_server_that_refuses_the_ask_gets_the_callers_own_request(
    monkeypatch: pytest.MonkeyPatch,
    way: Way,
    is_async: bool,
    wrapped: bool,
    status: int,
    message: str,
) -> None:
    """The caller reads what it reads without the sensor; the call is
    reported once, on the pre-call estimate, since no chunk carries usage."""
    plain_server = StrictServer(status, message)
    plain = _read(_client(plain_server, is_async, COMPATIBLE), way, is_async)
    server = StrictServer(status, message)
    client, session = _sensed_at(monkeypatch, server, is_async=is_async, wrapped=wrapped)

    read = _read(client, way, is_async)

    assert [full_dump(c) for c in read] == [full_dump(c) for c in plain]
    assert [set_dump(c) for c in read] == [set_dump(c) for c in plain]
    (written,) = plain_server.bodies
    assert server.bodies == [{**written, "stream_options": {"include_usage": True}}, written]

    assert _kinds(session) == ["pre_call", "post_call"]
    pre_call, post_call = _enqueued(session)
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (pre_call["tokens_input"], 0)
    assert post_call["streaming"]["final_outcome"] == "completed"
    assert post_call["content"]["input"] == PROMPT
    assert post_call["content"]["response"]["choices"][0]["text"] == REPLY


@every_streamed_way
@sync_and_async
def test_usage_such_a_server_sends_unasked_is_reported_and_left_to_the_caller(
    monkeypatch: pytest.MonkeyPatch, way: Way, is_async: bool
) -> None:
    plain_server = StrictServer(usage_unasked=True)
    plain = _read(_client(plain_server, is_async, COMPATIBLE), way, is_async)
    assert plain[-1].usage is not None
    client, session = _sensed_at(monkeypatch, StrictServer(usage_unasked=True), is_async=is_async)

    read = _read(client, way, is_async)

    assert [set_dump(c) for c in read] == [set_dump(c) for c in plain]
    (post_call,) = events_of(session, "post_call")
    assert (post_call["tokens_input"], post_call["tokens_output"]) == OPENAI_USAGE


@sync_and_async
@pytest.mark.parametrize(
    "given",
    [
        {"stream_options": {"include_usage": True}},
        {"stream_options": {"include_usage": False}},
        {"extra_body": {"stream_options": {"include_usage": True}}},
    ],
    ids=["asked", "not-asked", "in-extra-body"],
)
def test_a_caller_who_set_stream_options_gets_the_servers_refusal(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, Any], is_async: bool
) -> None:
    server = StrictServer()
    client, session = _sensed_at(monkeypatch, server, is_async=is_async)
    with pytest.raises(openai.BadRequestError, match="stream_options"):
        _read(client, WAYS["create-stream"], is_async, **given)
    assert len(server.bodies) == 1
    assert _kinds(session) == ["pre_call", "llm_error"]


def _raised(client: Any, way: Way, is_async: bool) -> tuple[Any, ...]:
    """What a caller can read of the refusal the call raises."""
    with pytest.raises(openai.APIStatusError) as raised:
        _read(client, way, is_async)
    exc = raised.value
    behind = None if exc.__suppress_context__ else exc.__context__
    return type(exc), str(exc), exc.body, json.loads(exc.request.content), exc.__cause__, behind


@every_streamed_way
@sync_and_async
def test_a_request_refused_for_another_reason_raises_what_it_raises_without_the_sensor(
    monkeypatch: pytest.MonkeyPatch, way: Way, is_async: bool
) -> None:
    """The refusal the caller gets is that of their own request."""

    def _refusing(_request: httpx.Request) -> httpx.Response:
        return _refusal(400, "the prompt is too long")

    plain = _raised(_client(_refusing, is_async, COMPATIBLE), way, is_async)
    client, session = _sensed_at(monkeypatch, _refusing, is_async=is_async)
    assert _raised(client, way, is_async) == plain
    assert _kinds(session) == ["pre_call", "llm_error"]


@sync_and_async
@pytest.mark.parametrize(
    ("message", "requests"), [("the prompt is too long", 1), (NAMED, 2)], ids=["other", "named"]
)
def test_on_openais_own_api_only_a_refusal_that_names_the_field_is_sent_again(
    monkeypatch: pytest.MonkeyPatch, message: str, requests: int, is_async: bool
) -> None:
    bodies: list[dict[str, Any]] = []

    def _refusing(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return _refusal(400, message)

    client, session = _sensed_at(monkeypatch, _refusing, is_async=is_async, base_url=None)
    with pytest.raises(openai.BadRequestError):
        _read(client, WAYS["create-stream"], is_async)
    assert ["stream_options" in body for body in bodies] == [True, False][:requests]
    assert _kinds(session) == ["pre_call", "llm_error"]


@sync_and_async
def test_an_iterator_in_the_prompt_is_sent_whole_the_second_time(
    monkeypatch: pytest.MonkeyPatch, is_async: bool
) -> None:
    """The SDK has read it up for the refused request."""
    server = StrictServer()
    client, session = _sensed_at(monkeypatch, server, is_async=is_async)
    _read(client, WAYS["create-stream"], is_async, prompt=iter([iter([1212, 318]), [257]]))
    assert [body["prompt"] for body in server.bodies] == [[[1212, 318], [257]]] * 2
    (post_call,) = events_of(session, "post_call")
    assert post_call["content"]["input"] == [[1212, 318], [257]]


@pytest.mark.parametrize("value", [None, openai.NOT_GIVEN], ids=["none", "not-given"])
def test_stream_options_left_empty_are_sent_again_as_written(
    monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    server = StrictServer()
    plain_server = Server()
    _read(_client(plain_server, False), WAYS["create-stream"], False, stream_options=value)
    client, _session = _sensed_at(monkeypatch, server, is_async=False)
    if value is None:  # sent as null, which this server refuses too
        with pytest.raises(openai.BadRequestError):
            _read(client, WAYS["create-stream"], False, stream_options=value)
    else:
        _read(client, WAYS["create-stream"], False, stream_options=value)
    assert server.bodies[1:] == plain_server.bodies


# ----- a stream's assembly ----------------------------------------------------

LOGPROBS = [
    {"tokens": ["Hel"], "token_logprobs": [-0.1], "top_logprobs": None, "text_offset": [0]},
    {"tokens": ["lo"], "token_logprobs": [-0.2], "top_logprobs": None, "text_offset": [3]},
]


def _two_choices(_request: httpx.Request) -> httpx.Response:
    """Two choices of one request, their pieces interleaved, one with
    log-probabilities, then the usage. As OpenAI's endpoint answers for
    ``gpt-4o-mini``: ``object`` is ``completion``, where the SDK's type
    says ``text_completion``, and each chunk is padded."""
    head = {
        "id": "cmpl-two",
        "object": "completion",
        "created": 1,
        "model": SERVED_MODEL,
        "obfuscation": "q7Way0XLz8lZd",
    }

    def piece(index: int, text: str, logprobs: Any = None, finish: str | None = None) -> Any:
        choice = {"index": index, "text": text, "logprobs": logprobs, "finish_reason": finish}
        return {**head, "choices": [choice], "usage": None}

    events = [
        piece(1, "Good"),
        piece(0, "Hel", LOGPROBS[0]),
        piece(1, "bye", finish="length"),
        piece(0, "lo", LOGPROBS[1]),
        piece(0, "", finish="stop"),
        {**head, "choices": [], "usage": openai_usage_body()},
    ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    return httpx.Response(200, content=body.encode(), headers=SSE_HEADERS)


def test_a_stream_of_several_choices_is_stored_as_the_plain_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session(capture_prompts=True)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    patch_openai_classes(quiet=True)
    _read(_client(_two_choices, False), WAYS["create-stream"], False, n=2)

    (post_call,) = events_of(session, "post_call")
    response = post_call["content"]["response"]
    choices: Any = [
        {
            "index": 0,
            "text": "Hello",
            "finish_reason": "stop",
            "logprobs": {
                "tokens": ["Hel", "lo"],
                "token_logprobs": [-0.1, -0.2],
                "top_logprobs": None,
                "text_offset": [0, 3],
            },
        },
        {"index": 1, "text": "Goodbye", "finish_reason": "length", "logprobs": None},
    ]
    # Built as the SDK builds a plain answer, from its JSON unvalidated.
    plain = openai.types.Completion.construct(
        id="cmpl-two",
        object="completion",
        created=1,
        model=SERVED_MODEL,
        choices=choices,
        usage=openai_usage_body(),
    ).model_dump(warnings=False)
    assert response == plain


def test_a_stream_left_early_stores_what_was_read(monkeypatch: pytest.MonkeyPatch) -> None:
    sensed = _sensed(monkeypatch, is_async=False, capture=True)
    with sensed.client.completions.create(model=MODEL, prompt=PROMPT, stream=True) as stream:
        first = next(iter(stream))
    assert first.choices[0].text == "Hel"

    (post_call,) = events_of(sensed.session, "post_call")
    assert post_call["streaming"]["final_outcome"] == "aborted"
    response = post_call["content"]["response"]
    assert response["object"] == "text_completion"
    assert response["choices"][0]["text"] == "Hel"


# ----- failures ---------------------------------------------------------------


@sync_and_async
@pytest.mark.parametrize("way", [WAYS["create"], WAYS["create-stream"]], ids=["plain", "stream"])
def test_a_refused_request_raises_the_sdks_error_and_is_reported_once(
    monkeypatch: pytest.MonkeyPatch, way: Way, is_async: bool
) -> None:
    def _refusing(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "slow down", "type": "requests"}})

    session = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    patch_openai_classes(quiet=True)
    with pytest.raises(openai.RateLimitError):
        _read(_client(_refusing, is_async), way, is_async)
    assert _kinds(session) == ["pre_call", "llm_error"]


@sync_and_async
@pytest.mark.parametrize("way", [WAYS["create"], WAYS["create-stream"]], ids=["plain", "stream"])
def test_a_fault_of_the_sensors_own_never_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch, way: Way, is_async: bool
) -> None:
    def _faulty(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("the sensor's own fault")

    for name in (
        "estimate_tokens",
        "extract_usage",
        "extract_content",
        "call_details",
        "response_stop_reason",
        "stream_accumulator",
        "usage_from_stream_chunk",
        "chunk_completes_stream",
    ):
        monkeypatch.setattr(OpenAILegacyCompletionsProvider, name, _faulty)
    sensed = _sensed(monkeypatch, is_async=is_async, capture=True)

    read = _read(sensed.client, way, is_async)

    assert "".join(chunk.choices[0].text for chunk in read if chunk.choices) == REPLY
    assert len(sensed.server.bodies) == 1


# ----- who reports a request --------------------------------------------------


@every_way
@sync_and_async
def test_the_request_an_outer_interceptor_makes_itself_is_handed_to_the_sdk(
    monkeypatch: pytest.MonkeyPatch, way: Way, is_async: bool
) -> None:
    sensed = _sensed(monkeypatch, is_async=is_async)
    with base.outer_intercept():
        _read(sensed.client, way, is_async)
    assert _enqueued(sensed.session) == []
    (sent,) = sensed.server.bodies
    assert "stream_options" not in sent


def test_a_client_wrapped_and_then_patched_is_metered_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sensed = _sensed(monkeypatch, is_async=False, wrapped=True)
    patch_openai_classes(quiet=True)
    _read(sensed.client, WAYS["create"], False)
    assert _kinds(sensed.session) == ["pre_call", "post_call"]


@pytest.mark.parametrize("way", [WAYS["create"], WAYS["client-raw"]], ids=["create", "client-raw"])
@sync_and_async
@pytest.mark.parametrize("later", ["same-session", "next-patched", "next-unpatched"])
@pytest.mark.parametrize(
    "order", ["patched", "wrapped", "wrapped-then-patched", "patched-then-wrapped"]
)
def test_legacy_completions_are_refused_wherever_chat_is(
    monkeypatch: pytest.MonkeyPatch, order: str, later: str, way: Way, is_async: bool
) -> None:
    """However the client came to the sensor, and in a later session with
    or without ``patch()``: a blocking policy holds for its legacy
    completions where it holds for its chat."""
    monkeypatch.setattr(flightdeck_sensor, "_session", make_session())
    server = Server()
    if order.startswith("patched"):
        patch_openai_classes(quiet=True)
    client = _client(server, is_async)
    if "wrapped" in order:
        client = flightdeck_sensor.wrap(client, quiet=True)
    if order == "wrapped-then-patched":
        patch_openai_classes(quiet=True)
    _read(client, way, is_async)  # used in the first session
    if later != "same-session":
        unpatch_openai_classes()
    if later == "next-patched" and order != "wrapped":
        patch_openai_classes(quiet=True)
    session = make_session()
    session.policy = PolicyCache(token_limit=1, block_at_pct=1)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    server.bodies.clear()

    async def _achat() -> None:
        await client.chat.completions.create(model=MODEL, messages=[], stream=True)

    def _refused(call: Callable[[], Any]) -> bool:
        try:
            call()
        except flightdeck_sensor.BudgetExceededError:
            return True
        return False

    chat = _refused(
        lambda: (
            asyncio.run(_achat())
            if is_async
            else client.chat.completions.create(model=MODEL, messages=[], stream=True)
        )
    )
    server.bodies.clear()
    assert _refused(lambda: _read(client, way, is_async)) is chat
    assert len(server.bodies) == (0 if chat else 1)
    # Only the class patch alone lets go of a client in between.
    assert chat or (later == "next-unpatched" and order.startswith("patched"))


@sync_and_async
def test_the_resource_offers_what_the_sdks_does(
    monkeypatch: pytest.MonkeyPatch, is_async: bool
) -> None:
    own = _client(Server(), is_async).completions
    sensed = _sensed(monkeypatch, is_async=is_async)
    resource = sensed.client.completions
    assert isinstance(resource, SensorLegacyCompletions)
    for name in ("parse", "stream"):
        assert hasattr(resource, name) is hasattr(own, name)
    assert inspect.signature(resource.create) == inspect.signature(own.create)
