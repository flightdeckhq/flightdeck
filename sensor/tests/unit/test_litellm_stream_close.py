"""A litellm stream the caller closes before reading it to its end is
reported when it closes: ``close()`` (litellm 1.113), ``aclose()`` (every
release, on the chat stream) and the ``with`` block 1.113 gives its chat
stream. litellm's own close still runs, once, and the call is one
``post_call``. A method the installed litellm lacks skips its row.
"""

from __future__ import annotations

import asyncio
import gc
from typing import TYPE_CHECKING, Any

import pytest

litellm = pytest.importorskip("litellm")

import httpx  # noqa: E402
import openai  # noqa: E402

import flightdeck_sensor  # noqa: E402
from flightdeck_sensor.interceptor import base  # noqa: E402
from flightdeck_sensor.interceptor.litellm import (  # noqa: E402
    patch_litellm_functions,
    unpatch_litellm_functions,
)
from flightdeck_sensor.interceptor.openai import (  # noqa: E402
    patch_openai_classes,
    unpatch_openai_classes,
)

from ._stream_parity_fakes import (  # noqa: E402
    MESSAGES,
    OPENAI_USAGE,
    OpenAIServer,
    events_of,
    make_session,
)
from .test_interceptor_litellm import requires_litellm_responses  # noqa: E402
from .test_interceptor_litellm_routes import (  # noqa: E402
    _async_handler,
    _handler,
    _HttpRoutes,
)
from .test_litellm_first_read import _make as _make_unsent  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterator

    from flightdeck_sensor.core.session import Session


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    active = make_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", active)
    patch_litellm_functions(quiet=True)
    patch_openai_classes(quiet=True)
    # A stream let go is settled by the next call or collection: none of
    # either may stand in for the close.
    gc.disable()
    try:
        yield active
    finally:
        gc.enable()
        unpatch_litellm_functions(quiet=True)
        unpatch_openai_classes()


def _needs(stream: Any, name: str) -> None:
    if not hasattr(type(stream), name):
        pytest.skip(f"this litellm's {type(stream).__name__} has no {name}")


def _chat(server: OpenAIServer, *, is_async: bool) -> Any:
    transport = httpx.MockTransport(server)
    client: Any = (
        openai.AsyncOpenAI(api_key="test", http_client=httpx.AsyncClient(transport=transport))
        if is_async
        else openai.OpenAI(api_key="test", http_client=httpx.Client(transport=transport))
    )
    call = litellm.acompletion if is_async else litellm.completion
    return call(model="gpt-4o-mini", messages=MESSAGES, stream=True, client=client)


def _left_early(session: Session) -> dict[str, Any]:
    """The one report of the call, an early leave."""
    (event,) = events_of(session, "post_call")
    assert event["streaming"]["final_outcome"] == "aborted"
    assert len(events_of(session, "pre_call")) == 1
    assert events_of(session, "llm_error") == []
    return event


@pytest.mark.parametrize("how", ["close", "with"])
def test_a_sync_chat_stream_closed_early_is_reported_at_once(session: Session, how: str) -> None:
    stream = _chat(OpenAIServer(), is_async=False)
    _needs(stream, "close" if how == "close" else "__exit__")
    if how == "close":
        next(stream)
        assert events_of(session, "post_call") == []
        stream.close()
    else:
        with stream as entered:
            next(entered)
            assert events_of(session, "post_call") == []
    assert _left_early(session)["streaming"]["chunk_count"] == 1
    assert base.guard_of(stream)._stream._closed, "litellm's own close ran"
    assert list(stream) == [], "closed, as litellm's is"
    stream.close()
    del stream
    base.drain_deferred_settles(session)
    _left_early(session)


@pytest.mark.parametrize("how", ["aclose", "async with"])
async def test_an_async_chat_stream_closed_early_is_reported_at_once(
    session: Session, how: str
) -> None:
    stream = await _chat(OpenAIServer(), is_async=True)
    _needs(stream, "aclose" if how == "aclose" else "__aexit__")
    if how == "aclose":
        await anext(stream)
        assert events_of(session, "post_call") == []
        await stream.aclose()
    else:
        async with stream as entered:
            await anext(entered)
            assert events_of(session, "post_call") == []
    assert _left_early(session)["streaming"]["chunk_count"] == 1
    assert stream.completion_stream is None, "litellm's own close ran"


def test_a_stream_read_to_its_end_and_closed_is_one_completed_call(session: Session) -> None:
    stream = _chat(OpenAIServer(), is_async=False)
    _needs(stream, "close")
    assert list(stream)
    stream.close()
    (event,) = events_of(session, "post_call")
    assert event["streaming"]["final_outcome"] == "completed"
    assert (event["tokens_input"], event["tokens_output"]) == OPENAI_USAGE


@requires_litellm_responses
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_a_responses_stream_closed_early_is_reported_at_once(
    session: Session, is_async: bool
) -> None:
    kwargs: dict[str, Any] = {"model": "gpt-4o-mini", "input": "hi", "stream": True, "api_key": "k"}
    if is_async:

        async def _go() -> None:
            stream = await litellm.aresponses(client=_async_handler(_HttpRoutes()), **kwargs)
            _needs(stream, "aclose")
            await anext(stream)
            await stream.aclose()
            _left_early(session)
            assert stream.response.is_closed, "litellm's own close ran"

        asyncio.run(_go())
        return
    stream = litellm.responses(client=_handler(_HttpRoutes()), **kwargs)
    _needs(stream, "close")
    next(stream)
    stream.close()
    _left_early(session)
    assert stream.response.is_closed, "litellm's own close ran"


@pytest.mark.parametrize("with_session", [True, False], ids=["session", "no session"])
def test_a_stream_closed_before_it_sent_its_request_reports_nothing(
    session: Session, monkeypatch: pytest.MonkeyPatch, with_session: bool
) -> None:
    if not with_session:
        monkeypatch.setattr(flightdeck_sensor, "_session", None)
    stream, server = _make_unsent("gemini completion", False)
    _needs(stream, "close")
    stream.close()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    assert list(stream) == []
    assert server.bodies == []
    assert events_of(session, "pre_call") == events_of(session, "post_call") == []


def test_a_stream_that_found_its_session_at_its_first_read_is_reported_when_closed(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(flightdeck_sensor, "_session", None)
    stream, _server = _make_unsent("gemini completion", False)
    _needs(stream, "close")
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    next(stream)
    stream.close()
    _left_early(session)
