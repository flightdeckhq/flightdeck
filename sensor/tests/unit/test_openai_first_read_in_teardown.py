"""An OpenAI client whose resource is first read inside ``teardown()``,
after the session has ended and before the class patch comes off: what it
hands out then, and everything made from it, finds its session when each
request leaves. Under a later session it is policed and reported like any
other call; with no session, or with the class unpatched, it goes to the
SDK untouched.

Driven through the real ``patch()`` and ``teardown()``, the client read
where ``teardown()`` takes the patches off, over a fake OpenAI server
behind an ``httpx.MockTransport``. Needs the OpenAI SDK alone, so the lane
on the oldest supported openai, whose clients build their resources in the
constructor, runs it too.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx
import openai
import pytest

import flightdeck_sensor
from flightdeck_sensor import Provider
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.interceptor.openai import unpatch_openai_classes

from ._stream_parity_fakes import SSE_HEADERS, make_session

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from flightdeck_sensor.core.session import Session

MODEL = "gpt-4o-mini"
USAGE = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
CHAT = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
RESPONSES = {"model": MODEL, "input": "hi"}
EMBEDDINGS = {"model": "text-embedding-3-small", "input": "hi"}
LEGACY = {"model": "gpt-3.5-turbo-instruct", "prompt": "hi"}

MESSAGE = {"role": "assistant", "content": "Hello"}
CHAT_BODY: dict[str, Any] = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": MODEL,
    "choices": [{"index": 0, "message": MESSAGE, "finish_reason": "stop"}],
    "usage": USAGE,
}
CHAT_EVENTS: list[dict[str, Any]] = [
    {
        **CHAT_BODY,
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": MESSAGE, "finish_reason": "stop"}],
        "usage": None,
    },
    {**CHAT_BODY, "object": "chat.completion.chunk", "choices": []},
]
LEGACY_BODY: dict[str, Any] = {
    "id": "cmpl-1",
    "object": "text_completion",
    "created": 1,
    "model": MODEL,
    "choices": [{"index": 0, "text": "Hello", "logprobs": None, "finish_reason": "stop"}],
    "usage": USAGE,
}
LEGACY_EVENTS = [{**LEGACY_BODY, "usage": None}, {**LEGACY_BODY, "choices": []}]
EMBEDDINGS_BODY = {
    "object": "list",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.1]}],
    "model": "text-embedding-3-small",
    "usage": {"prompt_tokens": 4, "total_tokens": 4},
}
RESPONSE: dict[str, Any] = {
    "id": "resp_1",
    "object": "response",
    "created_at": 1,
    "model": MODEL,
    "status": "completed",
    "output": [],
    "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
    "parallel_tool_calls": True,
    "tool_choice": "auto",
    "tools": [],
}
RESPONSE_EVENTS = [
    {"type": "response.created", "sequence_number": 0, "response": RESPONSE},
    {"type": "response.completed", "sequence_number": 1, "response": RESPONSE},
]


class Server:
    """Answers each endpoint, streamed when asked to; counts requests."""

    def __init__(self) -> None:
        self.requests = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        path = request.url.path
        if path.endswith("/embeddings"):
            return httpx.Response(200, json=EMBEDDINGS_BODY)
        body, events = (
            (RESPONSE, RESPONSE_EVENTS)
            if path.endswith("/responses")
            else (CHAT_BODY, CHAT_EVENTS)
            if path.endswith("/chat/completions")
            else (LEGACY_BODY, LEGACY_EVENTS)
        )
        if not json.loads(request.content).get("stream"):
            return httpx.Response(200, json=body)
        stream = "".join(
            f"event: {event.get('type', 'message')}\ndata: {json.dumps(event)}\n\n"
            for event in events
        )
        return httpx.Response(
            200, content=(stream + "data: [DONE]\n\n").encode(), headers=SSE_HEADERS
        )


def _client(server: Server, is_async: bool) -> Any:
    transport = httpx.MockTransport(server)
    if is_async:
        return openai.AsyncOpenAI(
            api_key="test", max_retries=0, http_client=httpx.AsyncClient(transport=transport)
        )
    return openai.OpenAI(
        api_key="test", max_retries=0, http_client=httpx.Client(transport=transport)
    )


class Read(NamedTuple):
    """What the caller reads of the client inside ``teardown()`` and keeps,
    and the request it later makes with it."""

    read: Callable[[Any], Any]
    send: Callable[[Any], Any]


# The calls made on a resource, by the resource each is made on.
READS: dict[str, Read] = {
    "chat": Read(lambda c: c.chat, lambda o: o.completions.create(**CHAT)),
    "chat.completions": Read(lambda c: c.chat.completions, lambda o: o.create(**CHAT)),
    "chat.completions.create": Read(lambda c: c.chat.completions.create, lambda o: o(**CHAT)),
    "chat.completions streamed": Read(
        lambda c: c.chat.completions, lambda o: o.create(**CHAT, stream=True)
    ),
    "chat raw view": Read(
        lambda c: c.chat.completions.with_raw_response, lambda o: o.create(**CHAT)
    ),
    "chat streaming view": Read(
        lambda c: c.chat.completions.with_streaming_response, lambda o: o.create(**CHAT)
    ),
    "a chat stream manager": Read(lambda c: c.chat.completions.stream(**CHAT), lambda o: o),
    "chat.completions.parse": Read(lambda c: c.chat.completions.parse, lambda o: o(**CHAT)),
    "beta.chat": Read(lambda c: c.beta.chat, lambda o: o.completions.parse(**CHAT)),
    "responses": Read(lambda c: c.responses, lambda o: o.create(**RESPONSES)),
    "responses raw view": Read(
        lambda c: c.responses.with_raw_response, lambda o: o.create(**RESPONSES)
    ),
    "responses streaming view": Read(
        lambda c: c.responses.with_streaming_response, lambda o: o.create(**RESPONSES)
    ),
    "a responses stream manager": Read(lambda c: c.responses.stream(**RESPONSES), lambda o: o),
    "embeddings": Read(lambda c: c.embeddings, lambda o: o.create(**EMBEDDINGS)),
    "embeddings raw view": Read(
        lambda c: c.embeddings.with_raw_response, lambda o: o.create(**EMBEDDINGS)
    ),
    "completions": Read(lambda c: c.completions, lambda o: o.create(**LEGACY)),
    "completions streaming view": Read(
        lambda c: c.completions.with_streaming_response, lambda o: o.create(**LEGACY)
    ),
    "the client's raw view": Read(
        lambda c: c.with_raw_response.chat, lambda o: o.completions.create(**CHAT)
    ),
    "the client's streaming view": Read(
        lambda c: c.with_streaming_response.completions, lambda o: o.create(**LEGACY)
    ),
    "the client": Read(lambda c: c.chat and c, lambda c: c.chat.completions.create(**CHAT)),
}


def _consume(made: Any) -> None:
    """Send and read a sync call to its end, whatever it returned."""
    if hasattr(made, "__enter__"):
        with made as opened:
            _consume_opened(opened)
        return
    _consume_opened(made)


def _consume_opened(opened: Any) -> None:
    if hasattr(type(opened), "parse"):
        opened.parse()
    elif hasattr(type(opened), "__next__"):
        for _ in opened:
            pass


async def _aconsume(made: Any) -> None:
    if inspect.isawaitable(made):
        made = await made
    if hasattr(made, "__aenter__"):
        async with made as opened:
            await _aconsume_opened(opened)
        return
    await _aconsume_opened(made)


async def _aconsume_opened(opened: Any) -> None:
    if hasattr(type(opened), "parse"):
        parsed = opened.parse()
        if inspect.isawaitable(parsed):
            await parsed
    elif hasattr(type(opened), "__anext__"):
        async for _ in opened:
            pass


def _send(read: Read, kept: Any, is_async: bool) -> None:
    if not is_async:
        _consume(read.send(kept))
        return

    async def _go() -> None:
        await _aconsume(read.send(kept))

    asyncio.run(_go())


@pytest.fixture(autouse=True)
def _torn_down_afterwards() -> Iterator[None]:
    yield
    flightdeck_sensor._session = None
    flightdeck_sensor.unpatch()
    unpatch_openai_classes()


def _start() -> Session:
    """A session active, and the OpenAI SDK patched, as after ``init()``
    and ``patch()``."""
    session = make_session()
    flightdeck_sensor._session = session
    flightdeck_sensor.patch(quiet=True, providers=[Provider.OPENAI])
    return session


def _read_inside_teardown(monkeypatch: pytest.MonkeyPatch, read: Callable[[], Any]) -> Any:
    """``teardown()``, with ``read`` run between the session's end and the
    patches coming off; what ``read`` returned."""
    found: list[Any] = []
    unpatch = flightdeck_sensor.unpatch

    def _reading_first() -> None:
        assert flightdeck_sensor._session is None
        assert hasattr(openai.OpenAI, "_flightdeck_patched")
        found.append(read())
        unpatch()

    with monkeypatch.context() as patched:
        patched.setattr(flightdeck_sensor, "unpatch", _reading_first)
        flightdeck_sensor.teardown()
    assert not hasattr(openai.OpenAI, "_flightdeck_patched")
    (kept,) = found
    return kept


def _kept_from_teardown(
    monkeypatch: pytest.MonkeyPatch, name: str, is_async: bool
) -> tuple[Read, Any, Server]:
    """The object ``READS[name]`` reads from a fresh client inside
    ``teardown()``; skips where the installed SDK has no such resource."""
    read = READS[name]
    server = Server()
    try:
        kept_by_the_sdk = read.read(_client(server, is_async))
    except AttributeError:
        pytest.skip(f"openai {openai.__version__} has no {name}")
    if inspect.iscoroutine(kept_by_the_sdk):
        kept_by_the_sdk.close()
    _start()
    kept = _read_inside_teardown(monkeypatch, lambda: read.read(_client(server, is_async)))
    return read, kept, server


def _kinds(session: Session) -> list[str]:
    queue: Any = session.event_queue
    return [call.args[0]["event_type"] for call in queue.enqueue.call_args_list]


sync_and_async = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])


@sync_and_async
@pytest.mark.parametrize("name", list(READS))
def test_what_is_read_inside_teardown_is_policed_by_the_next_session(
    monkeypatch: pytest.MonkeyPatch, name: str, is_async: bool
) -> None:
    read, kept, server = _kept_from_teardown(monkeypatch, name, is_async)
    session = _start()
    session.policy = PolicyCache(token_limit=1, block_at_pct=1)

    with pytest.raises(flightdeck_sensor.BudgetExceededError):
        _send(read, kept, is_async)

    assert server.requests == 0
    assert _kinds(session) == ["pre_call", "policy_block"]


@sync_and_async
@pytest.mark.parametrize("name", list(READS))
def test_what_is_read_inside_teardown_is_reported_once_to_the_next_session(
    monkeypatch: pytest.MonkeyPatch, name: str, is_async: bool
) -> None:
    read, kept, server = _kept_from_teardown(monkeypatch, name, is_async)
    session = _start()

    _send(read, kept, is_async)

    assert server.requests == 1
    reported = "embeddings" if name.startswith("embeddings") else "post_call"
    assert _kinds(session) == ["pre_call", reported]


@sync_and_async
@pytest.mark.parametrize("name", list(READS))
def test_what_is_read_inside_teardown_is_the_sdks_while_torn_down(
    monkeypatch: pytest.MonkeyPatch, name: str, is_async: bool
) -> None:
    """After ``teardown()``, and under a new session that has not patched
    the SDK, its requests go out with nothing policed or reported."""
    read, kept, server = _kept_from_teardown(monkeypatch, name, is_async)
    unpatched = make_session()
    unpatched.policy = PolicyCache(token_limit=1, block_at_pct=1)
    flightdeck_sensor._session = unpatched

    _send(read, kept, is_async)

    assert server.requests == 1
    assert _kinds(unpatched) == []


@sync_and_async
def test_a_client_built_inside_teardown_is_policed_by_the_next_session(
    monkeypatch: pytest.MonkeyPatch, is_async: bool
) -> None:
    """On openai before 1.78 the constructor reads every resource for the
    client's raw view, so building the client is the first read."""
    server = Server()
    _start()
    client = _read_inside_teardown(monkeypatch, lambda: _client(server, is_async))
    session = _start()
    session.policy = PolicyCache(token_limit=1, block_at_pct=1)

    for resource in (client, client.with_raw_response):
        with pytest.raises(flightdeck_sensor.BudgetExceededError):
            _send(
                Read(lambda c: c, lambda c: c.chat.completions.create(**CHAT)), resource, is_async
            )
    assert server.requests == 0


def test_the_capture_setting_is_the_session_the_request_leaves_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = Server()
    _start()
    kept = _read_inside_teardown(monkeypatch, lambda: _client(server, False).chat)
    session = make_session(capture_prompts=True)
    flightdeck_sensor._session = session
    flightdeck_sensor.patch(quiet=True, providers=[Provider.OPENAI])
    kept.completions.create(**CHAT)

    queue: Any = session.event_queue
    (_, post_call) = [call.args[0] for call in queue.enqueue.call_args_list]
    assert post_call["content"]["messages"] == CHAT["messages"]
