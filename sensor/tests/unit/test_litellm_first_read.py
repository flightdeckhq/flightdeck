"""litellm streams whose request leaves at their first read (Gemini's
routes; ``text_completion`` on a legacy completions model): the sensor
reports a request only when it is sent.

- With a session at the call, the policy check runs at the call, before
  anything can be sent, so a BLOCK refuses the call there; the
  ``pre_call`` and ``post_call`` are reported when the request leaves, at
  the first read, and a stream never read reports nothing.
- Made with no session active, the stream finds its session at its first
  read, which is the call: a blocking session refuses it with nothing
  sent, a session reports it, and with none it is litellm's own.
- A copy of an unread stream that sends a request of its own when read is
  a call of its own; one that shares the original's request is not.
- A stream never read, once collected, raises the warnings it raises
  without the sensor.

Also here: the reader of the usage litellm keeps on its stream.
"""

from __future__ import annotations

import asyncio
import copy
import gc
import sys
import types
from typing import TYPE_CHECKING, Any

import pytest

litellm = pytest.importorskip("litellm")

import httpx  # noqa: E402
import openai  # noqa: E402
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler  # noqa: E402

import flightdeck_sensor  # noqa: E402
from flightdeck_sensor.core.exceptions import BudgetExceededError  # noqa: E402
from flightdeck_sensor.core.policy import PolicyCache  # noqa: E402
from flightdeck_sensor.interceptor import base  # noqa: E402
from flightdeck_sensor.interceptor.litellm import (  # noqa: E402
    patch_litellm_functions,
    unpatch_litellm_functions,
)
from flightdeck_sensor.interceptor.openai import (  # noqa: E402
    patch_openai_classes,
    unpatch_openai_classes,
)
from flightdeck_sensor.providers.litellm import LitellmProvider  # noqa: E402

from ._stream_parity_fakes import (  # noqa: E402
    GEMINI_USAGE,
    MESSAGES,
    OPENAI_USAGE,
    GeminiServer,
    OpenAIServer,
    collected,
    events_of,
    make_session,
    only_new_objects_collected,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from flightdeck_sensor.core.session import Session

litellm.suppress_debug_info = True


@pytest.fixture(scope="module", autouse=True)
def _collections_scan_what_the_tests_made() -> Iterator[None]:
    with only_new_objects_collected():
        yield


@pytest.fixture(autouse=True)
def _nothing_left_for_a_later_test() -> Iterator[None]:
    """What a test made is collected before it ends (``collected``): a
    test that leaves anything that warns when collected fails here rather
    than a later test that turns warnings into errors."""
    with collected() as left:
        yield
    assert not left, left


# (entry, model, fake server, client kind, the counts it reports)
ROUTES = {
    "gemini completion": (
        "completion",
        "gemini/gemini-2.0-flash",
        GeminiServer,
        "litellm-http",
        GEMINI_USAGE,
    ),
    "legacy text_completion": (
        "text_completion",
        "gpt-3.5-turbo-instruct",
        OpenAIServer,
        "openai-sdk",
        OPENAI_USAGE,
    ),
}
_ROUTES = pytest.mark.parametrize("route", list(ROUTES))
_CLIENTS = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])


@pytest.fixture
def patched() -> Iterator[None]:
    patch_litellm_functions(quiet=True)
    patch_openai_classes(quiet=True)
    yield
    unpatch_litellm_functions(quiet=True)
    unpatch_openai_classes()


def _blocking(session: Session) -> None:
    session.policy = PolicyCache(token_limit=1, block_at_pct=1)
    session._tokens_used = 10


def _make(route: str, is_async: bool) -> tuple[Any, Any]:
    """Make the stream (awaiting an async call), without reading it."""
    entry, model, server_cls, client_kind, _usage = ROUTES[route]
    server = server_cls()
    transport = httpx.MockTransport(server)
    if client_kind == "openai-sdk":
        client: Any = (
            openai.AsyncOpenAI(api_key="test", http_client=httpx.AsyncClient(transport=transport))
            if is_async
            else openai.OpenAI(api_key="test", http_client=httpx.Client(transport=transport))
        )
    else:
        client = AsyncHTTPHandler() if is_async else HTTPHandler()
        client.client = (httpx.AsyncClient if is_async else httpx.Client)(transport=transport)
    kwargs: dict[str, Any] = {"model": model, "stream": True, "client": client, "api_key": "test"}
    if entry == "text_completion":
        kwargs["prompt"] = "hi"
    else:
        kwargs["messages"] = MESSAGES
    if is_async:

        async def _call() -> Any:
            return await getattr(litellm, f"a{entry}")(**kwargs)

        return asyncio.run(_call()), server
    return getattr(litellm, entry)(**kwargs), server


def _read(stream: Any, is_async: bool) -> list[Any]:
    if is_async:

        async def _drain() -> list[Any]:
            return [chunk async for chunk in stream]

        return asyncio.run(_drain())
    return list(stream)


def _kinds(session: Session) -> list[str]:
    base.drain_deferred_settles(session)
    return [
        c.args[0]["event_type"]
        for c in session.event_queue.enqueue.call_args_list  # type: ignore[attr-defined]
        if c.args[0]["event_type"] in ("pre_call", "post_call", "llm_error", "policy_block")
    ]


@_ROUTES
@_CLIENTS
@pytest.mark.usefixtures("patched")
def test_a_stream_never_read_sends_nothing_and_reports_nothing(
    monkeypatch: pytest.MonkeyPatch, route: str, is_async: bool
) -> None:
    session = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    stream, server = _make(route, is_async)
    del stream
    flightdeck_sensor_session_end(session)
    assert (len(server.bodies), _kinds(session)) == (0, [])


@_ROUTES
@_CLIENTS
@pytest.mark.usefixtures("patched")
def test_the_first_read_sends_the_request_and_reports_it_once(
    monkeypatch: pytest.MonkeyPatch, route: str, is_async: bool
) -> None:
    session = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    stream, server = _make(route, is_async)
    assert (len(server.bodies), _kinds(session)) == (0, [])
    _read(stream, is_async)
    assert (len(server.bodies), _kinds(session)) == (1, ["pre_call", "post_call"])
    (post_call,) = events_of(session, "post_call")
    assert (post_call["tokens_input"], post_call["tokens_output"]) == ROUTES[route][4]


@_ROUTES
@_CLIENTS
@pytest.mark.usefixtures("patched")
def test_block_refuses_at_the_call_with_nothing_sent(
    monkeypatch: pytest.MonkeyPatch, route: str, is_async: bool
) -> None:
    session = make_session()
    _blocking(session)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    with pytest.raises(BudgetExceededError):
        _make(route, is_async)
    assert _kinds(session) == ["pre_call", "policy_block"]


@pytest.mark.parametrize("at_read", ["a blocking session", "a session", "no session"])
@_ROUTES
@_CLIENTS
@pytest.mark.usefixtures("patched")
def test_a_stream_made_with_no_session_finds_its_session_at_the_first_read(
    monkeypatch: pytest.MonkeyPatch, route: str, is_async: bool, at_read: str
) -> None:
    session = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", None)
    stream, server = _make(route, is_async)
    assert len(server.bodies) == 0
    if at_read != "no session":
        monkeypatch.setattr(flightdeck_sensor, "_session", session)
    if at_read == "a blocking session":
        _blocking(session)
        with pytest.raises(BudgetExceededError):
            _read(stream, is_async)
        assert (len(server.bodies), _kinds(session)) == (0, ["pre_call", "policy_block"])
        return
    chunks = _read(stream, is_async)
    assert chunks
    if at_read == "a session":
        assert (len(server.bodies), _kinds(session)) == (1, ["pre_call", "post_call"])
    else:
        assert (len(server.bodies), _kinds(session)) == (1, [])


@pytest.mark.parametrize("read_first", ["the original", "the copy", "the original, then copied"])
@pytest.mark.parametrize("sessions", ["session", "none at the call", "none at the first read"])
@_ROUTES
@_CLIENTS
@pytest.mark.usefixtures("patched")
def test_a_copied_stream_reports_as_many_calls_as_it_sends_requests(
    monkeypatch: pytest.MonkeyPatch, route: str, is_async: bool, sessions: str, read_first: str
) -> None:
    """A copy of an unread Gemini stream sends a request of its own; a copy
    of a text stream shares the original's, and so does a copy made once
    the original was read. A request sent with no session active is
    nobody's, and a later read that sends nothing reports nothing."""
    session = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session if sessions == "session" else None)
    stream, server = _make(route, is_async)
    copied = copy.copy(stream) if "copied" not in read_first else None
    if sessions == "none at the call":
        monkeypatch.setattr(flightdeck_sensor, "_session", session)
    first, second = (copied, stream) if read_first == "the copy" else (stream, copied)
    assert _read(first, is_async)
    reported_from = len(server.bodies) if sessions == "none at the first read" else 0
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    if second is None:
        second = copy.copy(stream)
    _read(second, is_async)
    requests = 2 if route == "gemini completion" and copied is not None else 1
    assert len(server.bodies) == requests
    assert _kinds(session) == ["pre_call", "post_call"] * (requests - reported_from)


@_CLIENTS
@pytest.mark.usefixtures("patched")
def test_a_copy_of_an_unread_stream_is_policed_at_its_own_first_read(
    monkeypatch: pytest.MonkeyPatch, is_async: bool
) -> None:
    session = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    stream, server = _make("gemini completion", is_async)
    copied = copy.copy(stream)
    _read(stream, is_async)
    _blocking(session)
    with pytest.raises(BudgetExceededError):
        _read(copied, is_async)
    assert len(server.bodies) == 1
    assert _kinds(session) == ["pre_call", "post_call", "pre_call", "policy_block"]


@pytest.mark.parametrize(
    ("status", "error_type"),
    [(404, "not_found"), (429, "rate_limit"), (500, "api_error"), (503, "overloaded")],
)
@_CLIENTS
@pytest.mark.usefixtures("patched")
def test_a_first_read_the_provider_refuses_is_classified_as_the_providers_error(
    monkeypatch: pytest.MonkeyPatch, is_async: bool, status: int, error_type: str
) -> None:
    """litellm raises what it can fall back from inside an error of its own
    (``MidStreamFallbackError``)."""
    session = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    monkeypatch.setattr(
        GeminiServer,
        "__call__",
        lambda _self, _request: httpx.Response(status, json={"error": {"message": "refused"}}),
    )
    stream, _server = _make("gemini completion", is_async)
    with pytest.raises(Exception, match="refused") as raised:
        _read(stream, is_async)
    (event,) = events_of(session, "llm_error")
    assert event["error"]["error_type"] == error_type
    assert event["error"]["http_status"] == status
    assert event["error"]["error_message"] == type(raised.value).__name__


def _never_read(route: str, is_async: bool) -> tuple[list[str], int]:
    """Make the stream and let it go unread: the warnings collecting it
    raises, and the requests sent."""
    with collected() as left:
        stream, server = _make(route, is_async)
        del stream
    return sorted(left), len(server.bodies)


@pytest.mark.parametrize("with_session", [True, False], ids=["session", "no session"])
@_ROUTES
@_CLIENTS
def test_a_stream_never_read_warns_as_it_does_without_the_sensor(
    monkeypatch: pytest.MonkeyPatch, route: str, is_async: bool, with_session: bool
) -> None:
    """Once collected, a stream the caller never read raises the warnings
    it raises without the sensor, and sends nothing."""
    assert not getattr(litellm, "_flightdeck_patched", False), "litellm left patched"
    unsensored = _never_read(route, is_async)
    session = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session if with_session else None)
    patch_litellm_functions(quiet=True)
    patch_openai_classes(quiet=True)
    try:
        sensored = _never_read(route, is_async)
    finally:
        unpatch_litellm_functions(quiet=True)
        unpatch_openai_classes()
    assert sensored == unsensored
    assert unsensored[1] == 0
    assert _kinds(session) == []


def flightdeck_sensor_session_end(session: Session) -> None:
    """Collect what the test let go and settle what the session holds."""
    gc.collect()
    base.drain_deferred_settles(session)


# ----- the reader of the usage litellm keeps -------------------------------------


def _wrapper(chunks: Any) -> Any:
    cls = type("CustomStreamWrapper", (), {})
    wrapper = cls()
    wrapper.chunks = chunks
    return wrapper


def _usage_chunk(prompt: Any, completion: Any) -> Any:
    return types.SimpleNamespace(
        usage=types.SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)
    )


def test_the_kept_usage_is_the_largest_of_each_count() -> None:
    kept = _wrapper([_usage_chunk(13, 1), types.SimpleNamespace(usage=None), _usage_chunk(0, 5)])
    usage = LitellmProvider().kept_usage(kept)
    assert usage is not None and (usage.input_tokens, usage.output_tokens) == (13, 5)


@pytest.mark.parametrize(
    "stream",
    [
        _wrapper(None),
        _wrapper("not a list"),
        _wrapper([_usage_chunk("13", 1)]),
        _wrapper([_usage_chunk(True, 1)]),
        _wrapper([_usage_chunk(13, None)]),
        _wrapper([types.SimpleNamespace()]),
        _wrapper([]),
        types.SimpleNamespace(chunks=[_usage_chunk(13, 5)]),  # not litellm's wrapper
        object(),
    ],
    ids=[
        "no chunks",
        "chunks not a list",
        "a count that is a string",
        "a count that is a bool",
        "a count missing",
        "a chunk with no usage attribute",
        "no chunk with usage",
        "another class",
        "no attributes",
    ],
)
def test_the_kept_usage_reader_gives_nothing_for_anything_else(stream: Any) -> None:
    assert LitellmProvider().kept_usage(stream) is None


def test_the_kept_usage_reader_never_raises() -> None:
    class _Raising:
        def __getattr__(self, name: str) -> Any:
            raise RuntimeError(name)

    wrapper = _wrapper([_Raising()])
    assert LitellmProvider().kept_usage(wrapper) is None


# ----- whether an async generator has started -------------------------------
#
# A text_completion stream over litellm's async legacy completions generator
# sends its request when the generator starts. Python 3.12+ tells an
# unstarted generator by its state; Python 3.11 by its frame (the SDK floors
# lane and the 3.11 jobs run that branch).


async def _plain_agen() -> Any:
    yield 1
    await asyncio.sleep(0)
    yield 2


async def _agen_with_a_cell() -> Any:
    value = 1

    def read() -> int:
        return value

    yield read()
    yield 2


def _agen_closure() -> Any:
    value = 1

    async def closure() -> Any:
        yield value
        yield 2

    return closure()


class _Handler:
    async def streaming(self, prompt: str) -> Any:
        tag = prompt

        def label() -> str:
            return tag

        yield label()
        yield 2


_AGENS = {
    "plain": _plain_agen,
    "with a cell": _agen_with_a_cell,
    "a closure": _agen_closure,
    "a method with a cell": lambda: _Handler().streaming("hi"),
}


@pytest.mark.parametrize("kind", list(_AGENS))
def test_an_async_generator_is_unstarted_only_before_its_first_step(kind: str) -> None:
    """Unstarted when made; started once it yielded, while it runs, and
    once exhausted or closed; a generator closed unstarted is no longer
    unstarted either."""
    from flightdeck_sensor.interceptor.litellm import _async_gen_unstarted

    seen: dict[str, bool] = {}

    async def _go() -> None:
        gen = _AGENS[kind]()
        seen["made"] = _async_gen_unstarted(gen)
        await gen.__anext__()
        seen["suspended"] = _async_gen_unstarted(gen)
        async for _ in gen:
            pass
        seen["exhausted"] = _async_gen_unstarted(gen)
        closed = _AGENS[kind]()
        await closed.aclose()
        seen["closed unstarted"] = _async_gen_unstarted(closed)

        async def _inspecting() -> Any:
            seen["running"] = _async_gen_unstarted(holder[0])
            yield 0

        holder = [_inspecting()]
        await holder[0].__anext__()
        await holder[0].aclose()

    asyncio.run(_go())
    assert seen == {
        "made": True,
        "suspended": False,
        "exhausted": False,
        "closed unstarted": False,
        "running": False,
    }


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="the frame branch is Python 3.11's")
def test_on_python_311_a_generator_without_a_start_instruction_reads_as_started() -> None:
    """A code object with no ``RETURN_GENERATOR`` (not a generator's) gives
    -1, so such a source is reported as a request made at the call."""
    from flightdeck_sensor.interceptor.litellm import _generator_start

    assert _generator_start(_blocking.__code__) == -1
    assert _generator_start(_agen_with_a_cell.__code__) > 0
