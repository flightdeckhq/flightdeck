"""The Interactions API interceptor, on the installed google-genai.

Driven through ``client.interactions`` and ``client.aio.interactions``, the
raw and streaming views and the SDK's automatic continuation, over a fake
Gemini API at the HTTP boundary (an ``httpx.MockTransport`` the client is
built with). The session is a real one whose event queue only records. No
request leaves the process.
"""

from __future__ import annotations

import asyncio
import copy
import gc
import importlib.util
import json
import logging
import threading
import time
import warnings
import weakref
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

pytest.importorskip("google.genai")
if importlib.util.find_spec("google.genai._gaos") is None:
    pytest.skip("this google-genai has no Interactions API", allow_module_level=True)

import httpx
from google import genai
from google.genai import errors, types
from google.genai._gaos import _version as gaos_version
from google.genai._gaos import interactions as gaos
from google.genai._gaos.utils.eventstreaming import AsyncStream, Stream
from google.oauth2.credentials import Credentials as OAuthCredentials

import flightdeck_sensor
from flightdeck_sensor.core.exceptions import BudgetExceededError, DirectiveError
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import SensorConfig, SubagentScope, SubagentScopeCell
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.interceptor import google_genai as models_interceptor
from flightdeck_sensor.interceptor import google_interactions as interceptor
from flightdeck_sensor.transport.client import CHILD_DIRECTIVES_FEATURE, ControlPlaneClient

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

MODEL = "gemini-3.1-flash-lite"
CHEAPER = "gemini-3.5-flash-lite"
AGENT = "deep-research-preview-04-2026"
PROMPT = "SECRET-interaction-prompt-41c7"
ANSWER = "SECRET-interaction-answer-9d20"
TOOL_ARG = "SECRET-interaction-arg-77ab"
# 12 + 4 + 5 + 7 = 28. The tool-use tokens are only in the total.
USAGE = {
    "total_input_tokens": 12,
    "total_cached_tokens": 4,
    "total_output_tokens": 5,
    "total_thought_tokens": 7,
    "total_tokens": 28,
}
COUNTS = {
    "tokens_input": 16,
    "tokens_output": 12,
    "tokens_reasoning": 7,
    "tokens_cache_read": 4,
}
TIER = {"x-gemini-service-tier": "flex"}


# ----- the Gemini API, at the HTTP boundary ----------------------------------


class _Body(httpx.SyncByteStream, httpx.AsyncByteStream):
    """A streamed body that counts its closes and, when ``fail`` is set,
    ends as a dropped connection does."""

    def __init__(self, chunks: list[bytes], fail: bool) -> None:
        self._chunks = chunks
        self._fail = fail
        self.closed = 0

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks
        if self._fail:
            raise httpx.ReadError("connection reset")

    async def __aiter__(self) -> Any:
        for chunk in self._chunks:
            yield chunk
        if self._fail:
            raise httpx.ReadError("connection reset")

    def close(self) -> None:
        self.closed += 1

    async def aclose(self) -> None:
        self.closed += 1


class Gemini:
    """Answers ``POST .../interactions`` and records every request. The
    first ``hops`` - 1 answers stop at the decode limit. A ``get`` or
    ``cancel`` is answered with the next of ``later`` (its last, once they
    run out)."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.bodies: list[_Body] = []
        self.answers: list[dict[str, Any]] = []
        self.hops = 1
        self.fields: dict[str, Any] = {}
        self.status = 200
        self.error: dict[str, Any] = {}
        self.fail_mid_stream = False
        self.error_event = False
        self.ignore_stream = False
        self.later: list[dict[str, Any]] = []

    def sent(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json=self.error, headers={"x-should-retry": "false"})
        if not request.url.path.endswith("/interactions"):
            return self._later(request)
        body = json.loads(request.content)
        count = len(self.requests)
        more = count < self.hops
        call = {
            "type": "function_call",
            "id": "call_1",
            "name": "get_weather",
            "arguments": {"city": TOOL_ARG},
        }
        text = {"type": "model_output", "content": [{"type": "text", "text": ANSWER}]}
        answer: dict[str, Any] = {
            "id": f"int_{count}",
            "object": "interaction",
            "status": "requires_continuation" if more else "completed",
            "steps": [call if body.get("tools") else text],
            "usage": USAGE,
            "created": "2026-12-25T10:00:00Z",
            "future_field": 1,
            **({"continuation_token": f"token_{count}"} if more else {}),
            **{name: body[name] for name in ("model", "agent") if name in body},
            **self.fields,
        }
        self.answers.append(answer)
        if not body.get("stream") or self.ignore_stream:
            whole = _Body([json.dumps(answer).encode()], False)
            return httpx.Response(
                200, headers={**TIER, "content-type": "application/json"}, stream=whole
            )
        return self._stream(answer)

    def _later(self, request: httpx.Request) -> httpx.Response:
        answer = self.later.pop(0) if len(self.later) > 1 else self.later[0]
        self.answers.append(answer)
        if request.url.params.get("stream") == "true":
            return self._stream(answer)
        # The Gemini API names no tier in these headers.
        return httpx.Response(200, json=answer)

    def _stream(self, answer: dict[str, Any]) -> httpx.Response:
        whole = {name: value for name, value in answer.items() if name != "steps"}
        started = {**whole, "status": "in_progress"}
        started.pop("usage", None)
        events: list[dict[str, Any]] = [
            {"event_type": "interaction.created", "interaction": started}
        ]
        # The input is repeated in a whole answer only.
        steps = [step for step in answer["steps"] if step["type"] != "user_input"]
        for index, step in enumerate(steps):
            if step["type"] == "function_call":
                start = {**step, "arguments": {}}
                deltas = [
                    {"type": "arguments_delta", "arguments": piece}
                    for piece in ('{"city": "', f'{TOOL_ARG}"}}')
                ]
            else:
                start = {"type": step["type"]}
                deltas = [{"type": "text", "text": piece} for piece in (ANSWER[:7], ANSWER[7:])]
            events.append({"event_type": "step.start", "index": index, "step": start})
            events += [
                {"event_type": "step.delta", "index": index, "delta": delta} for delta in deltas
            ]
            events.append({"event_type": "step.stop", "index": index})
        if self.error_event:
            error = {"code": "service_unavailable", "message": PROMPT}
            events.append({"event_type": "error", "error": error})
        elif not self.fail_mid_stream:
            events.append({"event_type": "interaction.completed", "interaction": whole})
        chunks = [f"event: {e['event_type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events]
        body = _Body(chunks, self.fail_mid_stream)
        self.bodies.append(body)
        return httpx.Response(
            200, headers={**TIER, "content-type": "text/event-stream"}, stream=body
        )


@pytest.fixture
def gemini() -> Gemini:
    return Gemini()


def _client(gemini: Callable[[httpx.Request], httpx.Response], **kwargs: Any) -> genai.Client:
    transport = httpx.MockTransport(gemini)
    kwargs.setdefault("api_key", "test-key")
    return genai.Client(
        http_options=types.HttpOptions(
            httpx_client=httpx.Client(transport=transport),
            httpx_async_client=httpx.AsyncClient(transport=transport),
            **kwargs.pop("http", {}),
        ),
        **kwargs,
    )


# ----- the sensor --------------------------------------------------------------


class Sensor:
    """The active session, whose event queue records what it is given."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.events: list[dict[str, Any]] = []

    def start(self, *, capture: bool = True, session_id: str = "s1") -> Session:
        queue = MagicMock()
        queue.enqueue.side_effect = self.events.append
        queue.lock_is_free.return_value = True
        config = SensorConfig(
            server="https://control-plane.test",
            token="tok",
            session_id=session_id,
            capture_prompts=capture,
        )
        session = Session(config, MagicMock(spec=ControlPlaneClient), queue)
        self._monkeypatch.setattr(flightdeck_sensor, "_session", session)
        return session

    def types(self) -> list[str]:
        return [e["event_type"] for e in self.events]

    def of(self, event_type: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["event_type"] == event_type]


@pytest.fixture
def sensor(monkeypatch: pytest.MonkeyPatch) -> Iterator[Sensor]:
    interceptor.patch_google_interactions(quiet=True)
    yield Sensor(monkeypatch)
    interceptor.unpatch_google_interactions()


# ----- the ways to make a call ------------------------------------------------


def _request_form(**body: Any) -> dict[str, Any]:
    return {"request": {"body": {"model": MODEL, "input": PROMPT, **body}}}


def _typed_request_form(**body: Any) -> dict[str, Any]:
    from google.genai._gaos import models, utils

    return {
        "request": utils.unmarshal(
            _request_form(**body)["request"], models.CreateInteractionRequest
        )
    }


def _plain_form(**body: Any) -> dict[str, Any]:
    return {"model": MODEL, "input": PROMPT, **body}


FORMS = {"keywords": _plain_form, "dict": _request_form, "typed": _typed_request_form}
each_form = pytest.mark.parametrize("form", FORMS.values(), ids=FORMS)
each_client = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
# Before it, the SDK left a second request to the caller.
continues = pytest.mark.skipif(
    not hasattr(errors, "ContinuationInterruptedError"),
    reason="this google-genai does not continue an answer itself",
)
streamed_or_not = pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])


def _create(client: genai.Client, is_async: bool, **kwargs: Any) -> tuple[Any, list[Any]]:
    """One call, read to its end: what the caller got and the events of a
    stream."""
    if not is_async:
        got = client.interactions.create(**kwargs)
        return got, list(got) if isinstance(got, Stream) else []

    async def _run() -> tuple[Any, list[Any]]:
        got = await client.aio.interactions.create(**kwargs)
        return got, [event async for event in got] if isinstance(got, AsyncStream) else []

    return asyncio.run(_run())


# ----- one call -----------------------------------------------------------------


@streamed_or_not
@each_client
@each_form
def test_a_call_is_policed_metered_and_stored(
    sensor: Sensor, gemini: Gemini, form: Callable[..., Any], is_async: bool, stream: bool
) -> None:
    sensor.start()
    fields = {"system_instruction": "Be brief."}
    got, events = _create(
        _client(gemini), is_async, **form(**fields, **({"stream": True} if stream else {}))
    )
    assert sensor.types() == ["pre_call", "post_call"]
    pre_call, post_call = sensor.events
    assert pre_call["model"] == MODEL
    assert {name: post_call.get(name) for name in COUNTS} == COUNTS
    assert (post_call["model"], post_call["model_requested"], post_call["model_served"]) == (
        MODEL,
        MODEL,
        MODEL,
    )
    assert (post_call["provider"], post_call["service_tier"], post_call["stop_reason"]) == (
        "google",
        "flex",
        "completed",
    )
    assert post_call["provider_metadata"] == {"platform": "gemini-api"}
    content = post_call["content"]
    assert (content["input"], content["system"], content["messages"]) == (PROMPT, "Be brief.", [])
    answer = gemini.answers[0]
    if stream:
        # The caller gets the SDK's own stream, every event of it.
        assert type(got) is (AsyncStream if is_async else Stream)
        assert [e.event_type for e in events][-1] == "interaction.completed"
        assert post_call["streaming"]["chunk_count"] == len(events) == 6
        assert post_call["streaming"]["final_outcome"] == "completed"
        assert content["response"]["steps"] == answer["steps"]
    else:
        assert got.output_text == ANSWER
        assert "streaming" not in post_call
        # The body as received, a field the SDK does not know included.
        assert content["response"] == answer


@each_client
@pytest.mark.parametrize(
    "value",
    [PROMPT, {"type": "text", "text": PROMPT}, [{"type": "text", "text": PROMPT}]],
    ids=["string", "object", "list"],
)
def test_the_input_is_stored_as_it_was_sent(
    sensor: Sensor, gemini: Gemini, is_async: bool, value: Any
) -> None:
    sensor.start()
    _create(_client(gemini), is_async, model=MODEL, input=value)
    sent = gemini.sent()[0]["input"]
    if isinstance(value, list):
        # The SDK makes a turn of a list of contents before it sends it.
        value = [{"type": "user_input", "content": value}]
    assert sensor.of("post_call")[0]["content"]["input"] == sent == value


@each_client
@streamed_or_not
def test_capture_off_keeps_nothing_of_the_bodies(
    sensor: Sensor, gemini: Gemini, is_async: bool, stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept: list[Any] = []
    recording = interceptor._recording

    def _recording(resource: Any, session: Session) -> Any:
        view, sent = recording(resource, session)
        kept.append(sent)
        return view, sent

    monkeypatch.setattr(interceptor, "_recording", _recording)
    sensor.start(capture=False)
    tool = {"type": "function", "name": "get_weather", "parameters": {"type": "object"}}
    _create(_client(gemini), is_async, **_plain_form(tools=[tool], stream=stream))
    assert sensor.types() == ["pre_call", "post_call", "tool_call"]
    text = json.dumps(sensor.events)
    assert not any(secret in text for secret in (PROMPT, ANSWER, TOOL_ARG))
    assert not any(event["has_content"] or event["content"] for event in sensor.events)
    assert [(sent.request, sent.body) for sent in kept] == [(None, None)]
    # The tier comes from a header, which is no content.
    assert kept[0].headers["x-gemini-service-tier"] == "flex"


@each_client
@streamed_or_not
def test_a_function_call_is_a_tool_call(
    sensor: Sensor, gemini: Gemini, is_async: bool, stream: bool
) -> None:
    sensor.start()
    gemini.fields = {"status": "requires_action"}
    tool = {"type": "function", "name": "get_weather", "parameters": {"type": "object"}}
    _create(_client(gemini), is_async, **_plain_form(tools=[tool], stream=stream))
    assert sensor.types() == ["pre_call", "post_call", "tool_call"]
    assert sensor.events[1]["stop_reason"] == "requires_action"
    assert sensor.events[1]["content"]["tools"] == gemini.sent()[0]["tools"]
    assert sensor.events[2]["tool_name"] == "get_weather"
    assert sensor.events[2]["content"]["tool_input"] == {"city": TOOL_ARG}


@each_client
def test_an_agent_run_reports_the_agent_as_its_model(
    sensor: Sensor, gemini: Gemini, is_async: bool
) -> None:
    sensor.start()
    _create(_client(gemini), is_async, agent=AGENT, input=PROMPT)
    post_call = sensor.of("post_call")[0]
    assert (post_call["model"], post_call["model_requested"]) == (AGENT, AGENT)
    assert sensor.events[0]["model"] == AGENT


@each_client
def test_a_stream_answered_whole_is_a_plain_call(
    sensor: Sensor, gemini: Gemini, is_async: bool
) -> None:
    sensor.start()
    gemini.ignore_stream = True
    got, _events = _create(_client(gemini), is_async, **_plain_form(stream=True))
    assert got.status == "completed"
    assert sensor.types() == ["pre_call", "post_call"]
    assert "streaming" not in sensor.events[1]
    assert sensor.events[1]["tokens_input"] == COUNTS["tokens_input"]


# ----- background runs ------------------------------------------------------------

RUN = "int_1"
CREATED = "2026-12-25T10:00:00Z"
LATER_TIER = {"service_tier": "standard"}
# The Gemini API repeats the input in every answer about a run.
ASKED = {"type": "user_input", "content": [{"type": "text", "text": PROMPT}]}


def _run_state(status: str, steps: Sequence[dict[str, Any]] = (), **fields: Any) -> dict[str, Any]:
    """An answer about the background run, as the Gemini API gives it."""
    return {
        "id": RUN,
        "object": "interaction",
        "status": status,
        "model": MODEL,
        "created": CREATED,
        "updated": CREATED,
        "steps": [ASKED, *steps],
        **fields,
    }


def _finished(status: str = "completed", **fields: Any) -> dict[str, Any]:
    text = {"type": "model_output", "content": [{"type": "text", "text": ANSWER}]}
    return _run_state(status, **{"steps": [text], "usage": USAGE, **LATER_TIER, **fields})


@pytest.fixture
def started_ago(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Makes the sensor's clock read ``seconds`` later from now on."""
    real = interceptor.time.monotonic

    def _advance(seconds: float) -> None:
        clock = MagicMock(wraps=interceptor.time)
        clock.monotonic = lambda: real() + seconds
        monkeypatch.setattr(interceptor, "time", clock)

    return _advance


def _start_run(client: genai.Client, gemini: Gemini, is_async: bool = False, **body: Any) -> str:
    """A background run the API has accepted; its id."""
    gemini.fields = {"status": "in_progress", "steps": [], "usage": None, "updated": CREATED}
    if "agent" not in body:
        body["model"] = MODEL
    got, _events = _create(client, is_async, input=PROMPT, background=True, **body)
    assert (got.id, got.status) == (RUN, "in_progress")
    return RUN


def _read(client: genai.Client, is_async: bool, name: str, *args: Any, **kwargs: Any) -> Any:
    if not is_async:
        return getattr(client.interactions, name)(*args, **kwargs)

    async def _run() -> Any:
        return await getattr(client.aio.interactions, name)(*args, **kwargs)

    return asyncio.run(_run())


by_id = pytest.mark.parametrize("by_position", [True, False], ids=["position", "keyword"])


def _named(by_position: bool, run_id: str = RUN) -> tuple[tuple[Any, ...], dict[str, Any]]:
    return ((run_id,), {}) if by_position else ((), {"id": run_id})


@by_id
@each_client
@pytest.mark.parametrize("named", [{}, {"agent": AGENT}], ids=["model", "agent"])
def test_a_background_run_is_reported_by_the_get_that_finds_it_finished(
    sensor: Sensor, gemini: Gemini, is_async: bool, by_position: bool, named: dict[str, str]
) -> None:
    session = sensor.start()
    client = _client(gemini)
    _start_run(client, gemini, is_async, system_instruction="Be brief.", **named)
    assert sensor.types() == ["pre_call"]
    done = _finished()
    gemini.later = [_run_state("in_progress"), done, _finished()]
    args, kwargs = _named(by_position)
    assert _read(client, is_async, "get", *args, **kwargs).status == "in_progress"
    assert sensor.types() == ["pre_call"]
    assert _read(client, is_async, "get", *args, **kwargs).output_text == ANSWER
    assert sensor.types() == ["pre_call", "post_call"]
    post_call = sensor.events[1]
    assert {name: post_call.get(name) for name in COUNTS} == COUNTS
    assert post_call["model_requested"] == named.get("agent", MODEL)
    assert (post_call["stop_reason"], post_call["service_tier"]) == ("completed", "standard")
    assert post_call["estimated_via"] == "heuristic"
    assert "streaming" not in post_call
    content = post_call["content"]
    assert (content["input"], content["system"]) == (PROMPT, "Be brief.")
    assert content["response"] == done
    # Once: a later read, and the session's end, add nothing.
    _read(client, is_async, "get", *args, **kwargs)
    base.settle_open_guards(session)
    assert sensor.types() == ["pre_call", "post_call"]


@pytest.mark.parametrize("name", ["get", "cancel"])
def test_the_generated_method_takes_the_id_by_position(
    sensor: Sensor, gemini: Gemini, name: str
) -> None:
    """The public ``get`` and ``cancel`` pass it on by keyword."""
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    gemini.later = [_finished()]
    getattr(gaos.Interactions, name)(client.interactions, RUN)
    assert sensor.types() == ["pre_call", "post_call"]


def test_a_queued_run_has_no_outcome_yet(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    gemini.later = [_run_state("queued"), _finished()]
    client.interactions.get(RUN)
    assert sensor.types() == ["pre_call"]
    client.interactions.get(RUN)
    assert sensor.types() == ["pre_call", "post_call"]


def test_a_run_that_calls_a_function_is_finished(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    call = {"type": "function_call", "id": "c1", "name": "get_weather", "arguments": {"city": "x"}}
    gemini.later = [_finished("requires_action", steps=[call])]
    client.interactions.get(RUN)
    assert sensor.types() == ["pre_call", "post_call", "tool_call"]
    assert sensor.events[1]["stop_reason"] == "requires_action"
    assert sensor.events[2]["tool_name"] == "get_weather"


def test_a_run_that_failed_has_its_error(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    gemini.later = [_finished("failed", steps=[], errors=[{"code": "RESOURCE_EXHAUSTED"}])]
    client.interactions.get(RUN)
    assert sensor.types() == ["pre_call", "post_call", "llm_error"]
    assert sensor.events[2]["error"]["error_type"] == "rate_limit"
    assert sensor.events[2]["latency_ms"] is None


def test_capture_off_keeps_nothing_of_a_background_run(sensor: Sensor, gemini: Gemini) -> None:
    session = sensor.start(capture=False)
    client = _client(gemini)
    _start_run(client, gemini)
    (run,) = session.pending_interactions.values()
    gemini.later = [_run_state("in_progress"), _finished()]
    client.interactions.get(RUN)
    assert run._last[1].body is None and run._last[1].request is None
    assert PROMPT not in repr(vars(run))
    client.interactions.get(RUN)
    assert sensor.types() == ["pre_call", "post_call"]
    assert sensor.events[1]["has_content"] is False
    assert not [m for m in (PROMPT, ANSWER) if m in json.dumps(sensor.events)]


@pytest.mark.parametrize("capture", [True, False], ids=["capture on", "capture off"])
def test_a_run_nobody_saw_finish_is_reported_by_its_last_answer(
    sensor: Sensor, gemini: Gemini, capture: bool
) -> None:
    """The last answer's model, tier and counts, not the ``create``'s."""
    session = sensor.start(capture=capture)
    client = _client(gemini)
    _start_run(client, gemini)
    gemini.later = [_run_state("in_progress", model=CHEAPER, usage=USAGE, **LATER_TIER)]
    client.interactions.get(RUN)
    assert sensor.types() == ["pre_call"]
    base.settle_open_guards(session)
    post_call = sensor.of("post_call")[0]
    assert (post_call["model"], post_call["service_tier"]) == (CHEAPER, "standard")
    assert {name: post_call.get(name) for name in COUNTS} == COUNTS


@each_client
def test_reading_any_other_interaction_reports_nothing(
    sensor: Sensor, gemini: Gemini, is_async: bool
) -> None:
    sensor.start()
    client = _client(gemini)
    gemini.later = [_finished()]
    for name in ("get", "cancel"):
        assert _read(client, is_async, name, "int_old").status == "completed"
    assert sensor.events == []
    assert len(gemini.requests) == 2


@by_id
@each_client
def test_a_cancel_with_usage_reports_the_run(
    sensor: Sensor, gemini: Gemini, is_async: bool, by_position: bool
) -> None:
    session = sensor.start()
    client = _client(gemini)
    _start_run(client, gemini, is_async)
    # A cancel is no call: a session whose budget is spent can still do it.
    session.policy = PolicyCache(token_limit=1, block_at_pct=1)
    gemini.later = [_finished("cancelled")]
    args, kwargs = _named(by_position)
    assert _read(client, is_async, "cancel", *args, **kwargs).status == "cancelled"
    assert sensor.types() == ["pre_call", "post_call"]
    assert sensor.events[1]["stop_reason"] == "cancelled"
    assert {name: sensor.events[1].get(name) for name in COUNTS} == COUNTS


# What the Gemini API answers to a cancel: no usage, and no times. A later
# ``get`` has no usage either, or one of zeros.
CANCELLED = {
    "id": RUN,
    "object": "interaction",
    "status": "cancelled",
    "model": MODEL,
    "steps": [ASKED],
}
NOTHING_COUNTED = dict.fromkeys(USAGE, 0)


@each_client
@pytest.mark.parametrize(
    "then", ["finished get", "cancelled get", "cancelled get, zeros", "lagging get", "nothing"]
)
def test_a_cancel_without_usage_leaves_the_run_pending(
    sensor: Sensor, gemini: Gemini, is_async: bool, then: str
) -> None:
    session = sensor.start()
    client = _client(gemini)
    _start_run(client, gemini, is_async)
    gemini.later = [CANCELLED]
    _read(client, is_async, "cancel", RUN)
    assert sensor.types() == ["pre_call"]
    if then == "finished get":
        gemini.later = [_finished()]
    elif then == "cancelled get, zeros":
        gemini.later = [CANCELLED | {"usage": NOTHING_COUNTED}]
    elif then == "lagging get":
        gemini.later = [_run_state("in_progress")]
    if then != "nothing":
        _read(client, is_async, "get", RUN)
    # A finished answer of ``get`` is the outcome, with usage or without.
    assert len(sensor.of("post_call")) == then.startswith(("finished", "cancelled"))
    base.settle_open_guards(session)
    assert sensor.types() == ["pre_call", "post_call"]
    pre_call, post_call = sensor.events
    if then == "finished get":
        assert post_call["stop_reason"] == "completed"
        assert {name: post_call.get(name) for name in COUNTS} == COUNTS
        return
    assert post_call["stop_reason"] == "cancelled"
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (pre_call["tokens_input"], 0)
    assert post_call["latency_ms"] is None
    # The tier the ``create`` was answered with.
    assert post_call["service_tier"] == "flex"


@each_client
@pytest.mark.parametrize("view", [None, "with_raw_response", "with_streaming_response"])
def test_a_run_read_as_a_stream_is_reported_when_it_completes(
    sensor: Sensor, gemini: Gemini, is_async: bool, view: str | None
) -> None:
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini, is_async)
    done = _finished()
    gemini.later = [done]
    seen: list[tuple[str, int]] = []

    def _note(event: Any) -> None:
        seen.append((event.event_type, len(sensor.of("post_call"))))

    if is_async:

        async def _run() -> None:
            api = client.aio.interactions
            made = getattr(api, view).get(RUN, stream=True) if view else api.get(RUN, stream=True)
            if view == "with_streaming_response":
                async with made as response:
                    stream = await response.parse()
                    async for event in stream:
                        _note(event)
                return
            stream = await made
            stream = await stream.parse() if view else stream
            assert type(stream) is AsyncStream
            async for event in stream:
                _note(event)

        asyncio.run(_run())
    else:
        api = client.interactions
        made = getattr(api, view).get(RUN, stream=True) if view else api.get(RUN, stream=True)
        with made as opened:
            stream = opened.parse() if view else opened
            assert type(stream) is Stream
            for event in stream:
                _note(event)
    # Reported before the caller gets the completing event, and not earlier.
    assert [count for _, count in seen] == [0] * (len(seen) - 1) + [1]
    assert seen[-1][0] == "interaction.completed"
    post_call = sensor.of("post_call")[0]
    assert sensor.types() == ["pre_call", "post_call"]
    assert {name: post_call.get(name) for name in COUNTS} == COUNTS
    assert [ASKED, *post_call["content"]["response"]["steps"]] == done["steps"]


@each_client
def test_a_run_read_as_a_stream_reports_its_calls_with_capture_off(
    sensor: Sensor, gemini: Gemini, is_async: bool
) -> None:
    """The steps are rebuilt because the ``create`` offered tools."""
    sensor.start(capture=False)
    client = _client(gemini)
    tool = {"type": "function", "name": "get_weather", "parameters": {"type": "object"}}
    _start_run(client, gemini, is_async, tools=[tool])
    call = {"type": "function_call", "id": "c1", "name": "get_weather", "arguments": {}}
    gemini.later = [_finished("requires_action", steps=[call])]
    if is_async:

        async def _run() -> None:
            async for _event in await client.aio.interactions.get(RUN, stream=True):
                pass

        asyncio.run(_run())
    else:
        list(client.interactions.get(RUN, stream=True))
    assert sensor.types() == ["pre_call", "post_call", "tool_call"]
    assert sensor.events[2]["tool_name"] == "get_weather"
    assert TOOL_ARG not in json.dumps(sensor.events)


def test_a_run_s_stream_left_early_leaves_it_pending(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    gemini.later = [_finished()]
    with client.interactions.get(RUN, stream=True) as stream:
        next(stream)
    assert sensor.types() == ["pre_call"]
    client.interactions.get(RUN)
    assert sensor.types() == ["pre_call", "post_call"]


@each_client
@pytest.mark.parametrize("name", ["get", "cancel"])
@pytest.mark.parametrize("view", ["with_raw_response", "with_streaming_response"])
def test_a_view_of_a_finished_run_reports_it(
    sensor: Sensor, gemini: Gemini, is_async: bool, name: str, view: str
) -> None:
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini, is_async)
    gemini.later = [_finished()]
    streaming = view == "with_streaming_response"
    if is_async:

        async def _run() -> Any:
            made = getattr(getattr(client.aio.interactions, view), name)(RUN)
            if streaming:
                async with made as response:
                    return await response.parse()
            response = await made
            assert sensor.types() == ["pre_call", "post_call"]
            return await response.parse()

        parsed = asyncio.run(_run())
    else:
        made = getattr(getattr(client.interactions, view), name)(RUN)
        if streaming:
            with made as response:
                parsed = response.parse()
        else:
            assert sensor.types() == ["pre_call", "post_call"]
            parsed = made.parse()
    assert parsed.status == "completed"
    assert sensor.types() == ["pre_call", "post_call"]
    assert {n: sensor.events[1].get(n) for n in COUNTS} == COUNTS


def _create_background(
    client: genai.Client, gemini: Gemini, is_async: bool, view: str | None
) -> None:
    """Start a background run through ``view``, or without one."""
    gemini.fields = {"status": "in_progress", "steps": [], "usage": None}
    body = _plain_form(background=True)
    if view is None:
        _create(client, is_async, **body)
    elif is_async:

        async def _run() -> None:
            made = getattr(client.aio.interactions, view).create(**body)
            if view == "with_streaming_response":
                async with made as response:
                    await response.parse()
            else:
                await made

        asyncio.run(_run())
    elif view == "with_streaming_response":
        with client.interactions.with_streaming_response.create(**body) as response:
            response.parse()
    else:
        client.interactions.with_raw_response.create(**body)


@each_client
@pytest.mark.parametrize("view", ["with_raw_response", "with_streaming_response"])
def test_a_run_created_through_a_view_waits_for_its_result(
    sensor: Sensor, gemini: Gemini, is_async: bool, view: str
) -> None:
    sensor.start()
    client = _client(gemini)
    _create_background(client, gemini, is_async, view)
    assert sensor.types() == ["pre_call"]
    gemini.later = [_finished()]
    _read(client, is_async, "get", RUN)
    assert sensor.types() == ["pre_call", "post_call"]
    assert {name: sensor.events[1].get(name) for name in COUNTS} == COUNTS
    assert sensor.events[1]["content"]["input"] == PROMPT


@each_client
@pytest.mark.parametrize("view", [None, "with_raw_response", "with_streaming_response"])
def test_a_run_that_cannot_be_kept_pending_is_reported_at_once(
    sensor: Sensor,
    gemini: Gemini,
    monkeypatch: pytest.MonkeyPatch,
    is_async: bool,
    view: str | None,
) -> None:
    session = sensor.start()
    client = _client(gemini)
    monkeypatch.setattr(interceptor, "_Pending", MagicMock(side_effect=ValueError))
    _create_background(client, gemini, is_async, view)
    assert session.pending_interactions == {}
    assert sensor.types() == ["pre_call", "post_call"]
    pre_call, post_call = sensor.events
    assert post_call["stop_reason"] == "in_progress"
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (pre_call["tokens_input"], 0)


@each_client
@pytest.mark.parametrize("form", [_plain_form, _request_form], ids=["keywords", "request"])
def test_a_degraded_run_is_reported_under_the_model_that_ran(
    sensor: Sensor, gemini: Gemini, is_async: bool, form: Callable[..., Any]
) -> None:
    session = sensor.start()
    session.policy.set_degrade_model(CHEAPER)
    client = _client(gemini)
    gemini.fields = {"status": "in_progress", "steps": [], "usage": None}
    _create(client, is_async, **form(background=True))
    assert gemini.sent()[0]["model"] == CHEAPER
    gemini.later = [_finished(model=CHEAPER)]
    _read(client, is_async, "get", RUN)
    post_call = sensor.of("post_call")[0]
    assert (post_call["model"], post_call["model_requested"]) == (CHEAPER, CHEAPER)
    assert post_call["content"]["model"] == CHEAPER


class _Content(dict):  # type: ignore[type-arg]
    """An input that can be referenced weakly."""


@each_client
@pytest.mark.parametrize("capture", [True, False], ids=["capture on", "capture off"])
@pytest.mark.parametrize("view", [False, True], ids=["plain", "view"])
@pytest.mark.parametrize("then", ["nothing", "get", "cancel", "cancel, get"])
def test_a_pending_run_does_not_keep_the_caller_s_input(
    sensor: Sensor, gemini: Gemini, is_async: bool, capture: bool, view: bool, then: str
) -> None:
    """It can carry images, and a result may never be read. The API repeats
    it in its answers about the run, which are kept with content capture on
    only, to be stored."""
    session = sensor.start(capture=capture)
    client = _client(gemini)
    gemini.fields = {"status": "in_progress", "steps": [], "usage": None}

    def _start() -> weakref.ref[Any]:
        given = _Content(type="text", text=PROMPT)
        body = _plain_form(input=given, background=True)
        if not view:
            _create(client, is_async, **body)
        elif is_async:

            async def _run() -> None:
                api = client.aio.interactions.with_streaming_response
                async with api.create(**body) as response:
                    await response.parse()

            asyncio.run(_run())
        else:
            with client.interactions.with_streaming_response.create(**body) as response:
                response.parse()
        return weakref.ref(given)

    given = _start()
    reads = {"get": _run_state("in_progress"), "cancel": CANCELLED}
    # A ``get`` that lags behind the cancel leaves the run pending.
    last = next((reads[name] for name in ("cancel", "get") if name in then), None)
    for name in then.split(", ") if last else ():
        gemini.later = [reads[name]]
        _read(client, is_async, name, RUN)
    gc.collect()
    (run,) = session.pending_interactions.values()
    assert run.run_id == RUN
    assert given() is None
    assert (PROMPT in repr(vars(run))) is (capture and last is not None)
    base.settle_open_guards(session)
    post_call = sensor.of("post_call")[0]
    assert post_call["tokens_input"] == sensor.events[0]["tokens_input"] > 0
    assert (post_call["model"], post_call["service_tier"]) == (MODEL, "flex")
    assert post_call["stop_reason"] == (last["status"] if last else "in_progress")
    if capture:
        assert post_call["content"]["input"] == {"type": "text", "text": PROMPT}
        if last is not None:
            assert post_call["content"]["response"] == last
    else:
        assert PROMPT not in json.dumps(sensor.events)


@pytest.mark.parametrize("capture", [True, False], ids=["capture on", "capture off"])
def test_a_cancelled_run_reports_its_calls_and_its_error_at_the_session_s_end(
    sensor: Sensor, gemini: Gemini, capture: bool
) -> None:
    """From what is kept of its answer, which with content capture off has
    no argument and no message."""
    session = sensor.start(capture=capture)
    client = _client(gemini)
    scope = session.new_subagent_scope(
        child_session_id="child", child_agent_id="a", child_agent_name="n", agent_role="r"
    )
    token = session.enter_subagent_scope(scope)
    try:
        _start_run(client, gemini)
    finally:
        session.exit_subagent_scope(token)
    steps = [
        {"type": "function_call", "id": "c1", "name": "get_weather", "arguments": {"a": TOOL_ARG}},
        {
            "type": "mcp_server_tool_call",
            "id": "c2",
            "name": "search",
            "server_name": "docs",
            "arguments": {"a": TOOL_ARG},
        },
        {"type": "google_search_call", "id": "c3", "arguments": {"queries": [TOOL_ARG]}},
        {"type": "model_output", "content": [{"type": "text", "text": ANSWER}]},
    ]
    problem = {"code": "RESOURCE_EXHAUSTED", "message": PROMPT}
    gemini.later = [_run_state("failed", steps, errors=[problem])]
    client.interactions.cancel(RUN)
    assert sensor.types() == ["pre_call"]
    (run,) = session.pending_interactions.values()
    held = repr(vars(run))
    assert [secret in held for secret in (PROMPT, ANSWER, TOOL_ARG)] == [capture] * 3
    base.settle_open_guards(session)
    assert sensor.types() == ["pre_call", "post_call", "llm_error", *["tool_call"] * 3]
    assert sensor.events[1]["stop_reason"] == "failed"
    assert sensor.events[2]["error"]["error_type"] == "rate_limit"
    calls = [(call["tool_name"], call.get("server_name")) for call in sensor.of("tool_call")]
    assert calls == [("get_weather", None), ("search", "docs"), ("google_search_call", None)]
    assert all(session.tool_call_reported(scope, call_id) for call_id in ("c1", "c2", "c3"))


@each_client
def test_a_background_stream_that_is_resumed_is_reported_once(
    sensor: Sensor, gemini: Gemini, is_async: bool
) -> None:
    """As the stream its ``create`` returned, which the caller left."""
    session = sensor.start()
    client = _client(gemini)
    body = _plain_form(background=True, stream=True)
    gemini.later = [_finished()]
    if is_async:

        async def _run() -> list[Any]:
            left = await client.aio.interactions.create(**body)
            async for _event in left:
                break
            await left.close()
            return [event async for event in await client.aio.interactions.get(RUN, stream=True)]

        resumed = asyncio.run(_run())
    else:
        with client.interactions.create(**body) as left:
            next(left)
        resumed = list(client.interactions.get(RUN, stream=True))
    assert resumed[-1].event_type == "interaction.completed"
    base.settle_open_guards(session)
    assert sensor.types() == ["pre_call", "post_call"]
    assert sensor.events[1]["streaming"]["final_outcome"] == "aborted"


@each_client
def test_a_run_read_after_its_session_ended_reports_nothing_more(
    sensor: Sensor, gemini: Gemini, is_async: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = sensor.start(session_id="s1")
    client = _client(gemini)
    _start_run(client, gemini, is_async)
    base.settle_open_guards(first)
    gemini.later = [_finished()]
    sensor.start(session_id="s2")
    assert _read(client, is_async, "get", RUN).status == "completed"
    monkeypatch.setattr(flightdeck_sensor, "_session", None)
    assert _read(client, is_async, "get", RUN).status == "completed"
    assert [(e["event_type"], e["session_id"]) for e in sensor.events] == [
        ("pre_call", "s1"),
        ("post_call", "s1"),
    ]


def test_the_duration_is_from_the_create_to_the_run_s_end(
    sensor: Sensor, gemini: Gemini, started_ago: Callable[[float], None]
) -> None:
    """Google rewrites a finished answer's ``created`` to the moment it
    finished; the one its ``create`` was answered with counts."""
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    started_ago(60)
    end = "2026-12-25T10:00:07Z"
    gemini.later = [_finished(created=end, updated=end)]
    client.interactions.get(RUN)
    assert sensor.events[1]["latency_ms"] == 7000


@pytest.mark.parametrize(
    ("create", "polls", "updated"),
    [
        ({}, [], "2026-12-25T10:00:00Z"),
        ({}, [], "2026-12-25T09:59:58Z"),
        ({}, [], "2026-12-25T10:02:00Z"),
        ({}, [], "2026-12-25T10:00:07"),
        ({}, [], "soon"),
        ({}, [], None),
        ({}, ["queued"], "2026-12-25T10:00:07Z"),
        ({"service_tier": "deferred"}, [], "2026-12-25T10:00:07Z"),
    ],
    ids=[
        "no time passed",
        "ends before it starts",
        "longer than since the create",
        "no time zone",
        "unreadable",
        "missing",
        "was queued",
        "deferred tier",
    ],
)
def test_a_duration_that_cannot_be_believed_is_left_out(
    sensor: Sensor,
    gemini: Gemini,
    started_ago: Callable[[float], None],
    create: dict[str, Any],
    polls: list[str],
    updated: str | None,
) -> None:
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini, **create)
    started_ago(60)
    gemini.later = [*(_run_state(status) for status in polls), _finished(updated=updated)]
    for _ in range(len(polls) + 1):
        client.interactions.get(RUN)
    assert sensor.types() == ["pre_call", "post_call"]
    assert sensor.events[1]["latency_ms"] is None


def test_the_oldest_of_too_many_pending_runs_is_reported(
    sensor: Sensor, gemini: Gemini, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert interceptor.MAX_PENDING_RUNS == 256
    monkeypatch.setattr(interceptor, "MAX_PENDING_RUNS", 3)
    session = sensor.start()
    client = _client(gemini)
    gemini.fields = {"status": "in_progress", "steps": [], "usage": None}
    for _ in range(3):
        client.interactions.create(**_plain_form(background=True))
    assert sensor.of("post_call") == []
    client.interactions.create(**_plain_form(background=True))
    (post_call,) = sensor.of("post_call")
    assert post_call["content"]["response"]["id"] == RUN
    assert (post_call["stop_reason"], post_call["tokens_output"]) == ("in_progress", 0)
    assert list(session.pending_interactions) == ["int_2", "int_3", "int_4"]


def test_the_session_s_end_reports_a_run_nobody_read(sensor: Sensor, gemini: Gemini) -> None:
    session = sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    gemini.later = [_run_state("queued")]
    client.interactions.get(RUN)
    session.client.post_event.return_value = (None, False)  # type: ignore[attr-defined]
    session.end()
    assert sensor.types() == ["pre_call", "post_call"]
    pre_call, post_call = sensor.events
    assert post_call["stop_reason"] == "queued"
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (pre_call["tokens_input"], 0)
    assert post_call["tokens_input"] > 0
    assert post_call["latency_ms"] is None
    assert post_call["content"]["response"] == _run_state("queued")
    # Another thread's ``get`` as the session ends finds nothing pending.
    gemini.later = [_finished()]
    client.interactions.get(RUN)
    assert sensor.types() == ["pre_call", "post_call"]


@pytest.mark.parametrize("held", [False, True], ids=["lock free", "lock held"])
def test_a_signal_reports_a_pending_run_when_the_lock_is_free(
    sensor: Sensor, gemini: Gemini, held: bool
) -> None:
    """The drain thread's shutdown for a signal: what the signal
    interrupted may hold the lock and never release it."""
    session = sensor.start()
    _start_run(_client(gemini), gemini)
    lock = session.open_stream_guards_lock
    if held:
        lock.acquire()
    try:
        session._end_on_drain_thread(time.monotonic() + 2.0)
    finally:
        if held:
            lock.release()
    assert sensor.types() == (["pre_call"] if held else ["pre_call", "post_call"])
    assert session.event_queue.post_now.call_count == 1  # type: ignore[attr-defined]


def test_a_run_is_reported_in_the_child_that_created_it(sensor: Sensor, gemini: Gemini) -> None:
    session = sensor.start()
    client = _client(gemini)
    scope = session.new_subagent_scope(
        child_session_id="child", child_agent_id="a", child_agent_name="n", agent_role="r"
    )
    token = session.enter_subagent_scope(scope)
    try:
        _start_run(client, gemini)
    finally:
        session.exit_subagent_scope(token)
    call = {"type": "function_call", "id": "c1", "name": "get_weather", "arguments": {}}
    gemini.later = [_finished("requires_action", steps=[call])]
    client.interactions.get(RUN)
    assert session.tool_call_reported(scope, "c1")
    assert session.active_subagent_scope() is None


def _agent(session: Session, name: str, parent: SubagentScope | None = None) -> SubagentScope:
    """A child whose calls are reported on it."""
    session.client.server_features = frozenset({CHILD_DIRECTIVES_FEATURE})
    return session.new_subagent_scope(
        child_session_id=name,
        child_agent_id=name,
        child_agent_name=name,
        agent_role=name,
        parent=parent,
        carries_calls=True,
    )


def _create_as_the_agent_changes(
    session: Session, gemini: Gemini, is_async: bool, view: str | None
) -> tuple[genai.Client, SubagentScope, SubagentScope]:
    """Agent ``a`` creates a background run, and agent ``b`` is the one
    working by the time it is answered, so a view's answer is parsed in
    ``b``. The client, ``a`` and ``b``."""
    a, b = _agent(session, "a"), _agent(session, "b")
    cell = SubagentScopeCell(current=a)

    def _answer(request: httpx.Request) -> httpx.Response:
        cell.current = b
        return gemini(request)

    client = _client(_answer)
    token = session.enter_subagent_scope(cell)
    try:
        _create_background(client, gemini, is_async, view)
    finally:
        session.exit_subagent_scope(token)
    return client, a, b


@each_client
@pytest.mark.parametrize("view", [None, "with_raw_response", "with_streaming_response"])
@pytest.mark.parametrize("then", ["get", "stream", "cancel", "another run", "session end"])
def test_a_run_s_report_is_its_creator_s_whoever_settles_it(
    sensor: Sensor,
    gemini: Gemini,
    monkeypatch: pytest.MonkeyPatch,
    is_async: bool,
    view: str | None,
    then: str,
) -> None:
    session = sensor.start()
    client, a, b = _create_as_the_agent_changes(session, gemini, is_async, view)
    gemini.later = [_finished()]
    token = session.enter_subagent_scope(b)
    try:
        if then == "another run":
            monkeypatch.setattr(interceptor, "MAX_PENDING_RUNS", 1)
            _create_background(client, gemini, is_async, None)
        elif then == "stream":
            _read_stream(client, is_async)
        elif then != "session end":
            _read(client, is_async, then, RUN)
    finally:
        session.exit_subagent_scope(token)
    if then == "session end":
        session.client.post_event.return_value = (None, False)  # type: ignore[attr-defined]
        session.end()
    ours = [e for e in sensor.events if e["session_id"] == "a"]
    assert [e["event_type"] for e in ours] == ["pre_call", "post_call"]
    assert ours[1]["content"]["session_id"] == "a"
    counted = ours[1]["tokens_total"]
    assert ours[1]["tokens_used_session"] == a.tokens_used == counted > 0
    # Nothing of it is on the agent that settled it, or on the root.
    others = [e for e in sensor.events if e["session_id"] != "a"]
    assert [e["event_type"] for e in others] == (["pre_call"] if then == "another run" else [])
    assert (b.tokens_used, session._own_tokens) == (0, 0)


def _read_stream(client: genai.Client, is_async: bool) -> None:
    """Read the run's result as an event stream, to its end."""
    if not is_async:
        list(client.interactions.get(RUN, stream=True))
        return

    async def _run() -> None:
        async for _event in await client.aio.interactions.get(RUN, stream=True):
            pass

    asyncio.run(_run())


@pytest.mark.parametrize("then", ["get", "session end"])
def test_a_run_whose_creator_has_ended_is_reported_on_the_agent_above_it(
    sensor: Sensor, gemini: Gemini, then: str
) -> None:
    session = sensor.start()
    client = _client(gemini)
    parent = _agent(session, "parent")
    child = _agent(session, "child", parent)
    token = session.enter_subagent_scope(child)
    try:
        _start_run(client, gemini)
    finally:
        session.exit_subagent_scope(token)
    session.emit_subagent_session_end(**child.identity())
    gemini.later = [_finished()]
    if then == "get":
        client.interactions.get(RUN)
    else:
        base.settle_open_guards(session)
    assert [(e["event_type"], e["session_id"]) for e in sensor.events] == [
        ("pre_call", "child"),
        ("session_end", "child"),
        ("post_call", "parent"),
    ]
    assert parent.tokens_used == sensor.events[2]["tokens_total"] > 0
    assert (child.tokens_used, session._own_tokens) == (0, 0)


def test_two_threads_reading_the_same_result_report_it_once(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    gemini.later = [_finished()]
    readers = 4
    together = threading.Barrier(readers)

    def _answer(request: httpx.Request) -> httpx.Response:
        together.wait(10.0)
        return httpx.Response(200, json=_finished())

    gemini._later = _answer  # type: ignore[method-assign]
    threads = [
        threading.Thread(target=client.interactions.get, args=(RUN,), daemon=True)
        for _ in range(readers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10.0)
    assert sensor.types() == ["pre_call", "post_call"]


def test_a_get_that_fails_leaves_the_run_pending(sensor: Sensor, gemini: Gemini) -> None:
    session = sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    gemini.status, gemini.error = 404, {"error": {"code": "not_found", "message": "gone"}}
    with pytest.raises(Exception, match="gone") as caught:
        client.interactions.get(RUN)
    assert getattr(caught.value, "status_code", None) == 404
    assert sensor.types() == ["pre_call"]
    assert RUN in session.pending_interactions


def test_a_run_the_sensor_fails_to_read_still_reaches_the_caller(
    sensor: Sensor, gemini: Gemini, monkeypatch: pytest.MonkeyPatch
) -> None:
    sensor.start()
    client = _client(gemini)
    _start_run(client, gemini)
    gemini.later = [_finished()]
    monkeypatch.setattr(interceptor._Pending, "accumulator", MagicMock(side_effect=ValueError))
    monkeypatch.setattr(interceptor._Pending, "observe", MagicMock(side_effect=ValueError))
    assert client.interactions.get(RUN).output_text == ANSWER
    assert len(list(client.interactions.get(RUN, stream=True))) == 6
    raw = client.interactions.with_raw_response.get(RUN)
    assert raw.parse().status == "completed"
    with client.interactions.with_streaming_response.get(RUN, stream=True) as response:
        assert len(list(response.parse())) == 6


# ----- several requests in one call ---------------------------------------------


@continues
@each_client
@streamed_or_not
def test_each_request_of_a_continued_answer_is_a_call(
    sensor: Sensor, gemini: Gemini, is_async: bool, stream: bool
) -> None:
    sensor.start()
    gemini.hops = 2
    got, events = _create(_client(gemini), is_async, **_plain_form(stream=stream))
    assert len(gemini.requests) == 2
    assert sensor.types() == ["pre_call", "post_call"] * 2
    first, second = sensor.of("post_call")
    assert (first["stop_reason"], second["stop_reason"]) == ("requires_continuation", "completed")
    assert [e["tokens_input"] for e in (first, second)] == [COUNTS["tokens_input"]] * 2
    # What the second request carried: the token, not the input again.
    assert first["content"]["input"] == PROMPT
    assert second["content"]["input"] is None
    if stream:
        assert [e.event_type for e in events].count("interaction.completed") == 2
        assert [body.closed > 0 for body in gemini.bodies] == [True, True]
    else:
        # The caller still gets the SDK's merge of the two.
        assert got.usage.total_tokens == 2 * USAGE["total_tokens"]


@continues
@each_client
@streamed_or_not
def test_a_stop_between_two_requests_ends_the_answer(
    sensor: Sensor, gemini: Gemini, is_async: bool, stream: bool
) -> None:
    session = sensor.start()
    gemini.hops = 2
    answer = gemini.__call__

    def _stop_after_first(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        session._shutdown_requested = True
        return response

    client = _client(_stop_after_first)
    with pytest.raises(errors.ContinuationInterruptedError) as caught:
        _create(client, is_async, **_plain_form(stream=stream))
    assert isinstance(caught.value.__cause__, DirectiveError)
    assert len(gemini.requests) == 1
    assert sensor.types() == ["pre_call", "post_call"]


# ----- streams ------------------------------------------------------------------


def test_closing_a_stream_early_settles_it_and_closes_its_response(
    sensor: Sensor, gemini: Gemini
) -> None:
    sensor.start()
    stream = _client(gemini).interactions.create(**_plain_form(stream=True))
    for _ in range(3):
        next(stream)
    stream.close()
    assert sensor.types() == ["pre_call", "post_call"]
    post_call = sensor.events[1]
    assert post_call["streaming"]["final_outcome"] == "aborted"
    assert post_call["streaming"]["chunk_count"] == 3
    # No usage had arrived: the estimate.
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (len(PROMPT) // 4, 0)
    assert post_call["content"]["response"]["steps"][0]["content"][0]["text"] == ANSWER[:7]
    assert gemini.bodies[0].closed > 0
    assert list(stream) == []
    stream.close()
    assert sensor.types() == ["pre_call", "post_call"]


@each_client
def test_a_stream_is_reported_before_its_last_event_is_handed_over(
    sensor: Sensor, gemini: Gemini, is_async: bool
) -> None:
    """A reader that acts on the last event before it reads on (Google ADK
    runs the tools the answer asks for) does so after the call's report."""
    sensor.start()
    client = _client(gemini)
    reported: list[bool] = []

    def _read() -> None:
        reported.append("post_call" in sensor.types())

    if is_async:

        async def _run() -> None:
            async for _event in await client.aio.interactions.create(**_plain_form(stream=True)):
                _read()

        asyncio.run(_run())
    else:
        for _event in client.interactions.create(**_plain_form(stream=True)):
            _read()
    assert reported == [False] * 5 + [True]
    assert sensor.types() == ["pre_call", "post_call"]
    streaming = sensor.events[1]["streaming"]
    assert (streaming["chunk_count"], streaming["final_outcome"]) == (6, "completed")


def test_closing_an_async_stream_early_settles_it(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()

    async def _run() -> list[str]:
        async with await _client(gemini).aio.interactions.create(
            **_plain_form(stream=True)
        ) as stream:
            await stream.__anext__()
        return sensor.types()

    assert asyncio.run(_run()) == ["pre_call", "post_call"]
    assert sensor.events[1]["streaming"]["chunk_count"] == 1
    assert gemini.bodies[0].closed > 0


def test_a_stream_closed_unread_is_reported(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()
    with _client(gemini).interactions.create(**_plain_form(stream=True)):
        pass
    assert sensor.types() == ["pre_call", "post_call"]
    assert sensor.events[1]["streaming"]["chunk_count"] == 0
    assert gemini.bodies[0].closed > 0


@pytest.mark.parametrize("read", [0, 2], ids=["unread", "part read"])
def test_a_dropped_stream_is_settled_by_the_next_call_not_by_the_collector(
    sensor: Sensor, gemini: Gemini, read: int
) -> None:
    session = sensor.start()
    stream = _client(gemini).interactions.create(**_plain_form(stream=True))
    for _ in range(read):
        next(stream)
    del stream
    gc.collect()
    assert sensor.types() == ["pre_call"]
    base.drain_deferred_settles(session)
    assert sensor.types() == ["pre_call", "post_call"]
    assert sensor.events[1]["streaming"]["final_outcome"] == "aborted"


def test_an_agent_stream_the_caller_drops_is_freed_without_the_collector(
    sensor: Sensor, gemini: Gemini
) -> None:
    """The SDK adds no reference cycle to an agent's stream, and neither
    does the sensor."""
    session = sensor.start()
    gc.disable()
    try:
        stream = _client(gemini).interactions.create(agent=AGENT, input="hi", stream=True)
        next(stream)
        del stream
        assert len(session.queued_stream_settles) == 1
    finally:
        gc.enable()


@continues
def test_a_continued_stream_collected_inside_the_sensor_waits_for_its_locks(
    sensor: Sensor, gemini: Gemini
) -> None:
    """The SDK closes the second request's stream from a generator's
    cleanup, which the collector runs wherever it is: here while this
    thread holds the session's lock, which a settle takes."""
    session = sensor.start()
    gemini.hops = 2
    stream = _client(gemini).interactions.create(**_plain_form(stream=True))
    while len(gemini.requests) < 2:
        next(stream)
    next(stream)
    done = threading.Event()

    def _collect_inside() -> None:
        nonlocal stream
        with session._lock:
            del stream
            gc.collect()
        done.set()

    threading.Thread(target=_collect_inside, daemon=True).start()
    assert done.wait(10.0), "the settle waited for a lock its own thread holds"
    base.drain_deferred_settles(session)
    assert sensor.types() == ["pre_call", "post_call"] * 2


def test_an_open_stream_is_settled_by_the_end_of_the_session(
    sensor: Sensor, gemini: Gemini
) -> None:
    session = sensor.start()
    stream = _client(gemini).interactions.create(**_plain_form(stream=True))
    next(stream)
    base.settle_open_guards(session)
    assert sensor.types() == ["pre_call", "post_call"]
    # Reading on changes nothing for the caller, nor in what is reported.
    assert [e.event_type for e in stream][-1] == "interaction.completed"
    assert sensor.types() == ["pre_call", "post_call"]


@each_client
def test_an_error_event_reaches_the_caller_and_fails_the_call(
    sensor: Sensor, gemini: Gemini, is_async: bool
) -> None:
    sensor.start(capture=False)
    gemini.error_event = True
    _got, events = _create(_client(gemini), is_async, agent=AGENT, input=PROMPT, stream=True)
    assert events[-1].event_type == "error"
    assert sensor.types() == ["pre_call", "llm_error"]
    error = sensor.events[1]["error"]
    assert (error["error_type"], error["provider_error_code"]) == (
        "stream_error",
        "service_unavailable",
    )
    assert PROMPT not in json.dumps(sensor.events)


@each_client
def test_a_dropped_connection_raises_the_sdk_s_error(
    sensor: Sensor, gemini: Gemini, is_async: bool
) -> None:
    sensor.start()
    gemini.fail_mid_stream = True
    with pytest.raises(Exception, match="onnection") as caught:
        _create(_client(gemini), is_async, **_plain_form(stream=True))
    assert type(caught.value).__name__ == "APIConnectionError"
    assert sensor.types() == ["pre_call", "llm_error"]
    error = sensor.events[1]["error"]
    assert (error["error_type"], error["abort_reason"]) == ("stream_error", "error_mid_stream")
    assert error["partial_chunks"] == 5


# ----- the views ------------------------------------------------------------------


@each_client
def test_a_raw_view_is_metered_from_its_parse(
    sensor: Sensor, gemini: Gemini, is_async: bool
) -> None:
    sensor.start()
    client = _client(gemini)
    if is_async:

        async def _run() -> Any:
            raw = await client.aio.interactions.with_raw_response.create(**_plain_form())
            assert sensor.types() == ["pre_call", "post_call"]
            return raw, await raw.parse()

        raw, parsed = asyncio.run(_run())
    else:
        raw = client.interactions.with_raw_response.create(**_plain_form())
        assert sensor.types() == ["pre_call", "post_call"]
        parsed = raw.parse()
    assert type(raw).__name__ == ("AsyncAPIResponse" if is_async else "APIResponse")
    assert (raw.status_code, parsed.status) == (200, "completed")
    post_call = sensor.events[1]
    assert {name: post_call.get(name) for name in COUNTS} == COUNTS
    assert post_call["service_tier"] == "flex"
    assert post_call["content"]["response"] == gemini.answers[0]
    assert sensor.types() == ["pre_call", "post_call"]


@each_client
@pytest.mark.parametrize("view", ["with_streaming_response", "with_raw_response"])
def test_an_unread_view_of_a_stream_is_metered_as_it_is_read(
    sensor: Sensor, gemini: Gemini, view: str, is_async: bool
) -> None:
    sensor.start()
    client = _client(gemini)
    form = _plain_form(stream=True)
    if is_async:

        async def _run() -> list[Any]:
            made = getattr(client.aio.interactions, view).create(**form)
            async with made if view == "with_streaming_response" else await made as response:
                assert sensor.types() == ["pre_call"]
                stream = await response.parse()
                assert type(stream) is AsyncStream
                return [event async for event in stream]

        events = asyncio.run(_run())
    else:
        with getattr(client.interactions, view).create(**form) as response:
            assert sensor.types() == ["pre_call"]
            stream = response.parse()
            assert type(stream) is Stream
            assert response.parse() is stream
            events = list(stream)
    assert len(events) == 6
    assert sensor.types() == ["pre_call", "post_call"]
    post_call = sensor.events[1]
    assert post_call["streaming"]["final_outcome"] == "completed"
    assert {name: post_call.get(name) for name in COUNTS} == COUNTS
    assert post_call["content"]["response"]["steps"] == gemini.answers[0]["steps"]


@each_client
@pytest.mark.parametrize("read_with", ["parse", "json", None])
def test_a_streaming_view_of_a_whole_answer(
    sensor: Sensor, gemini: Gemini, read_with: str | None, is_async: bool
) -> None:
    sensor.start()
    client = _client(gemini)
    if is_async:

        async def _run() -> None:
            async with client.aio.interactions.with_streaming_response.create(
                **_plain_form()
            ) as response:
                if read_with:
                    await getattr(response, read_with)()

        asyncio.run(_run())
    else:
        with client.interactions.with_streaming_response.create(**_plain_form()) as response:
            if read_with:
                getattr(response, read_with)()
    assert sensor.types() == ["pre_call", "post_call"]
    post_call = sensor.events[1]
    if read_with is None:
        # The body was never read, and the sensor does not read it.
        assert (post_call["tokens_input"], post_call["tokens_output"]) == (len(PROMPT) // 4, 0)
        return
    assert {name: post_call.get(name) for name in COUNTS} == COUNTS
    assert post_call["content"]["response"] == gemini.answers[0]


@each_form
def test_a_view_dropped_unread_is_reported(
    sensor: Sensor, gemini: Gemini, form: Callable[..., Any]
) -> None:
    session = sensor.start()
    raw = _client(gemini).interactions.with_raw_response.create(**form(stream=True))
    del raw
    gc.collect()
    base.drain_deferred_settles(session)
    assert sensor.types() == ["pre_call", "post_call"]
    assert sensor.events[1]["streaming"]["final_outcome"] == "aborted"


def test_a_view_parsed_after_its_close_is_reported_once(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()
    with _client(gemini).interactions.with_streaming_response.create(
        **_plain_form(stream=True)
    ) as response:
        pass
    assert sensor.types() == ["pre_call", "post_call"]
    # The SDK's own stream over a closed response, as without the sensor.
    stream = response.parse()
    assert type(stream) is Stream
    stream.close()
    assert sensor.types() == ["pre_call", "post_call"]


# ----- failures -----------------------------------------------------------------------


RATE_LIMITED = {"error": {"code": "rate_limit_exceeded", "message": PROMPT}}


@each_client
@pytest.mark.parametrize("view", [None, "with_raw_response", "with_streaming_response"])
@streamed_or_not
def test_a_rejected_call_is_an_llm_error_and_raises_the_sdk_s_error(
    sensor: Sensor, gemini: Gemini, view: str | None, is_async: bool, stream: bool
) -> None:
    sensor.start(capture=False)
    gemini.status, gemini.error = 429, RATE_LIMITED
    client = _client(gemini, http={"retry_options": types.HttpRetryOptions(attempts=1)})
    root = client.aio.interactions if is_async else client.interactions
    resource = getattr(root, view) if view else root
    form = _plain_form(stream=stream)

    async def _run() -> None:
        made = resource.create(**form)
        if view == "with_streaming_response":
            async with made:
                pass
        else:
            await made

    with pytest.raises(Exception) as caught:  # noqa: PT011 - the SDK's own class
        if is_async:
            asyncio.run(_run())
        elif view == "with_streaming_response":
            with resource.create(**form):
                pass
        else:
            resource.create(**form)
    assert getattr(caught.value, "status_code", None) == 429
    assert sensor.types() == ["pre_call", "llm_error"]
    error = sensor.events[1]["error"]
    assert (error["error_type"], error["provider_error_code"], error["http_status"]) == (
        "rate_limit",
        "rate_limit_exceeded",
        429,
    )
    assert PROMPT not in json.dumps(sensor.events)


@each_client
@streamed_or_not
@pytest.mark.parametrize(
    ("failure", "raised", "error_type"),
    [
        (httpx.ReadTimeout, "APITimeoutError", "timeout"),
        (httpx.ConnectError, "APIConnectionError", "api_error"),
    ],
)
def test_a_request_that_is_not_answered(
    sensor: Sensor,
    failure: type[Exception],
    raised: str,
    error_type: str,
    is_async: bool,
    stream: bool,
) -> None:
    sensor.start()

    def _fails(_request: httpx.Request) -> httpx.Response:
        raise failure("no answer")

    client = _client(_fails, http={"retry_options": types.HttpRetryOptions(attempts=1)})
    with pytest.raises(Exception) as caught:  # noqa: PT011 - the SDK's own class
        _create(client, is_async, **_plain_form(stream=stream))
    assert type(caught.value).__name__ == raised
    assert sensor.types() == ["pre_call", "llm_error"]
    error = sensor.events[1]["error"]
    assert (error["error_type"], error["is_retryable"]) == (error_type, True)
    assert error.get("abort_reason") == ("error_before_stream" if stream else None)


@each_client
@streamed_or_not
def test_an_interaction_that_failed_after_a_200(
    sensor: Sensor, gemini: Gemini, is_async: bool, stream: bool
) -> None:
    sensor.start()
    gemini.fields = {"status": "failed", "errors": [{"code": "RESOURCE_EXHAUSTED"}]}
    _create(_client(gemini), is_async, **_plain_form(stream=stream))
    assert sensor.types() == ["pre_call", "post_call", "llm_error"]
    assert sensor.events[1]["stop_reason"] == "failed"
    error = sensor.events[2]["error"]
    assert (error["error_type"], error["provider_error_code"]) == (
        "rate_limit",
        "RESOURCE_EXHAUSTED",
    )


# ----- enforcement -------------------------------------------------------------------


@each_client
@streamed_or_not
@pytest.mark.parametrize("view", [None, "with_streaming_response"])
@pytest.mark.parametrize("control", ["block", "shutdown"])
def test_a_block_or_a_stop_comes_before_the_request(
    sensor: Sensor,
    gemini: Gemini,
    control: str,
    view: str | None,
    is_async: bool,
    stream: bool,
) -> None:
    session = sensor.start()
    expected: type[Exception] = DirectiveError
    if control == "block":
        session.policy = PolicyCache(token_limit=1, block_at_pct=1)
        expected = BudgetExceededError
    else:
        session._shutdown_requested = True
    client = _client(gemini)
    root = client.aio.interactions if is_async else client.interactions
    made = getattr(root, view) if view else root

    async def _run() -> None:
        if view:
            async with made.create(**_plain_form(stream=stream)):
                pass
        else:
            await made.create(**_plain_form(stream=stream))

    with pytest.raises(expected):
        if is_async:
            asyncio.run(_run())
        elif view:
            with made.create(**_plain_form(stream=stream)):
                pass
        else:
            made.create(**_plain_form(stream=stream))
    assert gemini.requests == []


@each_form
@each_client
@streamed_or_not
def test_a_degrade_swaps_the_model_that_is_sent(
    sensor: Sensor, gemini: Gemini, form: Callable[..., Any], is_async: bool, stream: bool
) -> None:
    session = sensor.start()
    session.policy.set_degrade_model(CHEAPER)
    kwargs = form(**({"stream": True} if stream else {}))
    before = copy.deepcopy(kwargs)
    _create(_client(gemini), is_async, **kwargs)
    assert kwargs == before
    assert gemini.sent()[0]["model"] == CHEAPER
    assert gemini.sent()[0]["input"] == PROMPT
    post_call = sensor.of("post_call")[0]
    assert (post_call["model"], post_call["model_requested"]) == (CHEAPER, CHEAPER)
    assert post_call["content"]["model"] == CHEAPER
    assert sensor.events[0]["policy_decision_pre"]["decision"] == "degrade"


@each_client
@pytest.mark.parametrize(
    "form",
    [
        {"agent": AGENT, "input": PROMPT},
        {"request": {"body": {"agent": AGENT, "input": PROMPT}}},
    ],
    ids=["keywords", "request"],
)
def test_a_degrade_leaves_an_agent_as_it_is(
    sensor: Sensor, gemini: Gemini, form: dict[str, Any], is_async: bool
) -> None:
    session = sensor.start()
    session.policy.set_degrade_model(CHEAPER)
    _create(_client(gemini), is_async, **form)
    assert gemini.sent()[0] == {"agent": AGENT, "input": PROMPT}
    assert [e["model"] for e in sensor.events] == [AGENT, AGENT]
    assert sensor.events[1]["model_requested"] == AGENT
    assert "policy_decision_pre" not in sensor.events[0]


# ----- attribution and lifecycle -------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "platform", "scope", "billing"),
    [
        ({}, "gemini-api", None, "metered"),
        (
            {"vertexai": True, "project": "p", "location": "us-central1"},
            "vertex",
            "regional",
            "metered",
        ),
        ({"vertexai": True, "project": "p", "location": "global"}, "vertex", "global", "metered"),
        ({"http": {"base_url": "http://127.0.0.1:9999"}}, "localhost", None, "local"),
        (
            {"http": {"base_url": "https://proxy.example.com"}},
            "proxy.example.com",
            None,
            "metered",
        ),
    ],
)
def test_the_endpoint_is_attributed(
    sensor: Sensor,
    gemini: Gemini,
    kwargs: dict[str, Any],
    platform: str,
    scope: str | None,
    billing: str,
) -> None:
    sensor.start()
    if kwargs.get("vertexai"):
        kwargs = {**kwargs, "credentials": OAuthCredentials(token="test-token"), "api_key": None}
    # A copy: _client takes its http options out.
    _create(_client(gemini, **dict(kwargs)), False, **_plain_form())
    post_call = sensor.events[1]
    assert post_call["provider_metadata"]["platform"] == platform
    assert post_call.get("inference_scope") == scope
    assert post_call["billing_mode"] == billing


@each_client
@streamed_or_not
def test_without_a_session_the_sdk_is_untouched(
    gemini: Gemini, monkeypatch: pytest.MonkeyPatch, is_async: bool, stream: bool
) -> None:
    monkeypatch.setattr(flightdeck_sensor, "_session", None)
    interceptor.patch_google_interactions(quiet=True)
    try:
        got, events = _create(_client(gemini), is_async, **_plain_form(stream=stream))
    finally:
        interceptor.unpatch_google_interactions()
    assert len(events) == 6 if stream else got.output_text == ANSWER


def test_an_async_call_reports_to_the_session_active_when_it_is_awaited(
    sensor: Sensor, gemini: Gemini
) -> None:
    sensor.start(session_id="s1")

    async def _run() -> None:
        pending = _client(gemini).aio.interactions.create(**_plain_form())
        sensor.start(session_id="s2")
        await pending

    asyncio.run(_run())
    assert [e["session_id"] for e in sensor.events] == ["s2", "s2"]


def test_a_resource_that_cannot_be_copied_is_metered_without_content(
    sensor: Sensor, gemini: Gemini, monkeypatch: pytest.MonkeyPatch
) -> None:
    sensor.start()
    monkeypatch.setattr(interceptor.copy, "copy", MagicMock(side_effect=TypeError))
    got, _events = _create(_client(gemini), False, **_plain_form())
    assert got.output_text == ANSWER
    assert sensor.events[1]["tokens_input"] == COUNTS["tokens_input"]
    assert sensor.events[1]["has_content"] is False


@each_client
@pytest.mark.parametrize("view", [False, True], ids=["plain", "view"])
def test_a_stream_the_sensor_cannot_read_still_reaches_the_caller(
    sensor: Sensor, gemini: Gemini, monkeypatch: pytest.MonkeyPatch, is_async: bool, view: bool
) -> None:
    session = sensor.start()
    unreadable = MagicMock(side_effect=AttributeError("generator"))
    monkeypatch.setattr(interceptor, "_AsyncEvents" if is_async else "_Events", unreadable)
    client = _client(gemini)
    form = _plain_form(stream=True)
    if not view:
        _got, events = _create(client, is_async, **form)
    elif is_async:

        async def _run() -> list[Any]:
            async with client.aio.interactions.with_streaming_response.create(**form) as response:
                return [event async for event in await response.parse()]

        events = asyncio.run(_run())
    else:
        with client.interactions.with_streaming_response.create(**form) as response:
            events = list(response.parse())
    assert len(events) == 6
    # Reported on the estimate, at the latest as the session ends.
    base.settle_open_guards(session)
    assert sensor.types() == ["pre_call", "post_call"]
    pre_call, post_call = sensor.events
    assert post_call["tokens_input"] == pre_call["tokens_input"] > 0
    assert post_call["tokens_output"] == 0


def test_unpatch_restores_the_sdk_s_methods() -> None:
    classes = (gaos.Interactions, gaos.AsyncInteractions)
    originals = [vars(cls)[name] for cls in classes for name in interceptor._METHODS]
    assert len(originals) == 6

    def installed() -> list[Any]:
        return [vars(cls)[name] for cls in classes for name in interceptor._METHODS]

    interceptor.patch_google_interactions(quiet=True)
    interceptor.patch_google_interactions(quiet=True)
    assert interceptor.is_patched()
    assert all(now is not o for now, o in zip(installed(), originals, strict=True))
    interceptor.unpatch_google_interactions()
    interceptor.unpatch_google_interactions()
    assert not interceptor.is_patched()
    assert installed() == originals


def test_a_method_kept_from_before_unpatch_is_the_sdk_s_own(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()
    patched = vars(gaos.Interactions)["create"]
    interceptor.unpatch_google_interactions()
    assert patched(_client(gemini).interactions, **_plain_form()).status == "completed"
    assert sensor.events == []


def test_the_sdk_s_layout_is_the_one_patched() -> None:
    """What the interceptor relies on in the SDK's private modules."""
    for cls, _ in interceptor._classes:
        assert {"create", "get", "cancel"} <= set(vars(cls))
    assert gaos_version.__response_mode_header__.lower() == interceptor._MODE_HEADER
    assert interceptor._stream_types == (Stream, AsyncStream)
    client = _client(Gemini())
    for resource, name in (
        (client.interactions, "do_request"),
        (client.aio.interactions, "do_request_async"),
    ):
        assert callable(getattr(resource, name))
        assert isinstance(resource, tuple(cls for cls, _ in interceptor._classes))


def test_a_release_without_the_interactions_module_is_said_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert models_interceptor._interactions_patchable()
    monkeypatch.setattr(models_interceptor, "_interactions_patchable", lambda: False)
    try:
        with caplog.at_level(logging.INFO, logger=models_interceptor._log.name):
            models_interceptor.patch_google_genai()
            models_interceptor.patch_google_genai()
    finally:
        models_interceptor.unpatch_google_genai()
    said = [r for r in caplog.records if "interactions are not metered" in r.getMessage()]
    assert len(said) == 1


def test_the_sensor_raises_no_warning_of_its_own(sensor: Sensor, gemini: Gemini) -> None:
    sensor.start()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _create(_client(gemini), False, **_plain_form(stream=True))
