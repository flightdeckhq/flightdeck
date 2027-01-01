"""The Gemini Interactions adapter on the SDK's own objects.

Interactions, stream events and errors are what the installed google-genai
builds from the API's JSON, served over a mock HTTP transport, so a release
that renames a field fails here. The bodies follow Google's streaming guide
and API reference. No interceptor calls the adapter in these tests; the
stream guard runs over the SDK's stream where the two must fit together.
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

pytest.importorskip("google.genai")
if importlib.util.find_spec("google.genai._gaos") is None:
    pytest.skip("this google-genai has no Interactions API", allow_module_level=True)

import httpx
from google import genai
from google.genai import types

from flightdeck_sensor.core.errors import ErrorType, classify_exception
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import CallDetails, SensorConfig, TokenUsage
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.providers import google
from flightdeck_sensor.providers.google_interactions import (
    InteractionsProvider,
    SentInteraction,
)
from flightdeck_sensor.transport.client import ControlPlaneClient

MODEL = "gemini-3.1-flash-lite"
AGENT = "deep-research-preview-04-2026"
SECRET = "SECRET-interaction-7f3b"

# Usage blocks of Google's streaming guide.
THINKING = {
    "total_tokens": 346,
    "total_input_tokens": 11,
    "total_cached_tokens": 0,
    "total_output_tokens": 90,
    "total_tool_use_tokens": 0,
    "total_thought_tokens": 245,
}
DEEP_RESEARCH = {
    "total_tokens": 1_117_031,
    "total_input_tokens": 428_865,
    "total_output_tokens": 22_294,
    "total_thought_tokens": 26_213,
}
RUNNING = {"total_tokens": 4650, "total_input_tokens": 3577, "total_output_tokens": 305}


# ----- the API, at the HTTP boundary -----------------------------------------


def _client(answer: httpx.Response) -> genai.Client:
    transport = httpx.MockTransport(lambda _request: answer)
    return genai.Client(
        api_key="test-key",
        http_options=types.HttpOptions(httpx_client=httpx.Client(transport=transport)),
    )


def _interaction(**fields: Any) -> Any:
    """An ``Interaction`` as the SDK reads it from the API's JSON."""
    body = {"id": "v1_1", "object": "interaction", "status": "completed", **fields}
    client = _client(httpx.Response(200, json=body))
    return client.interactions.create(model=MODEL, input="hi")


def _stream(*events: dict[str, Any]) -> Any:
    sse = "".join(f"event: {e['event_type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    client = _client(
        httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
    )
    return client.interactions.create(model=MODEL, input="hi", stream=True)


def _error(status: int, body: dict[str, Any]) -> BaseException:
    client = _client(httpx.Response(status, json=body, headers={"x-should-retry": "false"}))
    with pytest.raises(Exception) as caught:  # noqa: PT011 - the SDK's own class
        client.interactions.create(model=MODEL, input="hi", timeout=0.001)
    return caught.value


def _created(**fields: Any) -> dict[str, Any]:
    interaction = {"id": "v1_1", "status": "in_progress", "object": "interaction", **fields}
    return {"interaction": interaction, "event_type": "interaction.created"}


def _completed(status: str = "completed", **fields: Any) -> dict[str, Any]:
    interaction = {"id": "v1_1", "status": status, "object": "interaction", **fields}
    return {"interaction": interaction, "event_type": "interaction.completed"}


def _start(index: int, **step: Any) -> dict[str, Any]:
    return {"index": index, "step": step, "event_type": "step.start"}


def _delta(index: int, **delta: Any) -> dict[str, Any]:
    return {"index": index, "delta": delta, "event_type": "step.delta"}


def _stop(index: int, **fields: Any) -> dict[str, Any]:
    return {"index": index, "event_type": "step.stop", **fields}


def _assembled(provider: InteractionsProvider, kwargs: dict[str, Any], *events: Any) -> Any:
    accumulator = provider.stream_accumulator(None, kwargs)
    assert accumulator is not None
    for event in _stream(*events):
        accumulator.add(event)
    return accumulator.message()


# ----- tokens ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (THINKING, TokenUsage(input_tokens=11, output_tokens=335, reasoning_tokens=245)),
        # The tool-use tokens are in the total alone: they are input.
        (
            DEEP_RESEARCH,
            TokenUsage(input_tokens=1_068_524, output_tokens=48_507, reasoning_tokens=26_213),
        ),
        # Named, they are in the total too and are not added again.
        (
            {
                "total_tokens": 100,
                "total_input_tokens": 20,
                "total_tool_use_tokens": 50,
                "total_output_tokens": 30,
                "total_cached_tokens": 5,
            },
            TokenUsage(input_tokens=70, output_tokens=30, cache_read_tokens=5),
        ),
        # Without a total the named counts are added up.
        (
            {"total_input_tokens": 20, "total_tool_use_tokens": 50, "total_output_tokens": 30},
            TokenUsage(input_tokens=70, output_tokens=30),
        ),
        # A total below its parts never takes tokens from the input.
        (
            {"total_tokens": 10, "total_input_tokens": 20, "total_output_tokens": 5},
            TokenUsage(input_tokens=20, output_tokens=5),
        ),
        # A cached count over the input is left out.
        (
            {
                "total_tokens": 25,
                "total_input_tokens": 20,
                "total_cached_tokens": 21,
                "total_output_tokens": 5,
            },
            TokenUsage(input_tokens=20, output_tokens=5),
        ),
        ({}, TokenUsage()),
        (None, TokenUsage()),
    ],
    ids=[
        "thinking",
        "deep research",
        "tool use named",
        "no total",
        "small total",
        "cached over input",
        "empty",
        "absent",
    ],
)
def test_tokens(usage: dict[str, int] | None, expected: TokenUsage) -> None:
    provider = InteractionsProvider()
    assert provider.extract_usage(_interaction(usage=usage)) == expected
    assert provider.extract_usage({"usage": usage}) == expected
    last = list(_stream(_completed(usage=usage)))[-1]
    assert (provider.usage_from_stream_chunk(last) or TokenUsage()) == expected


def _fold(provider: InteractionsProvider, *events: dict[str, Any]) -> TokenUsage | None:
    total: TokenUsage | None = None
    for event in _stream(*events):
        found = provider.usage_from_stream_chunk(event)
        if found is not None:
            total = base._merge_usage(total, found)
    return total


def test_a_running_count_is_not_added_to_the_final_one() -> None:
    # 768 of the running total are named nowhere until the final event names
    # them as thoughts: taken as input before, they would count twice.
    final = {**RUNNING, "total_thought_tokens": 768}
    expected = TokenUsage(input_tokens=3577, output_tokens=1073, reasoning_tokens=768)
    provider = InteractionsProvider()
    assert _fold(provider, _stop(2, usage=RUNNING), _completed(usage=final)) == expected
    metered_delta = {**_delta(0, type="text", text="a"), "metadata": {"total_usage": RUNNING}}
    assert _fold(provider, metered_delta, _completed(usage=final)) == expected
    # A stream left before its end has only the named counts.
    assert _fold(provider, _stop(2, usage=RUNNING)) == TokenUsage(3577, 305)
    update = {
        "interaction_id": "v1_1",
        "status": "in_progress",
        "event_type": "interaction.status_update",
    }
    assert _fold(provider, {**update, "usage": RUNNING}) == TokenUsage(3577, 305)
    assert _fold(provider, {**update, "usage": RUNNING}, _completed(usage=final)) == expected
    assert _fold(provider, update) is None
    # The step's own share is not the call's count.
    assert _fold(provider, _stop(2, step_usage=RUNNING)) is None


# ----- the request -----------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "model", "swappable"),
    [
        ({"model": MODEL, "input": "hi"}, MODEL, True),
        ({"agent": AGENT, "input": "hi"}, AGENT, False),
        ({"request": {"body": {"model": MODEL}}}, MODEL, True),
        ({"request": {"body": {"agent": AGENT}}}, AGENT, False),
        ({}, "", True),
    ],
    ids=["model", "agent", "request model", "request agent", "neither"],
)
def test_the_model_and_whether_it_can_be_swapped(
    kwargs: dict[str, Any], model: str, swappable: bool
) -> None:
    provider = InteractionsProvider()
    assert provider.get_model(kwargs) == model
    assert provider.model_swappable(kwargs) is swappable


def test_arguments_the_sdk_marks_as_left_out_are_absent() -> None:
    from google.genai._gaos.types import UNSET

    provider = InteractionsProvider()
    kwargs = {"model": MODEL, "agent": UNSET, "request": UNSET, "input": UNSET, "tools": UNSET}
    assert provider.get_model(kwargs) == MODEL
    assert provider.model_swappable(kwargs) is True
    assert provider.estimate_tokens(kwargs) == (0, "heuristic")


def test_the_request_object_is_read_as_a_dict_is() -> None:
    from google.genai._gaos import models

    body = {"model": MODEL, "input": "x" * 4000, "system_instruction": "y" * 400}
    request = models.CreateInteractionRequest.model_validate({"body": body})
    provider = InteractionsProvider()
    assert provider.get_model({"request": request}) == MODEL
    estimate = provider.estimate_tokens({"request": request})
    assert estimate == provider.estimate_tokens(body) == (1100, "heuristic")


def test_a_model_the_policy_swapped_in_is_the_one_reported() -> None:
    kwargs = {"request": {"body": {"model": "gemini-3.1-pro"}}, "model": MODEL}
    assert InteractionsProvider().get_model(kwargs) == MODEL


@pytest.mark.parametrize(
    "data", ["A" * 400_000, b"A" * 400_000, io.BytesIO(b"A")], ids=["text", "bytes", "file"]
)
def test_inline_media_is_estimated_at_an_allowance_and_never_read(data: Any) -> None:
    image = {"type": "image", "mime_type": "image/png", "data": data}
    provider = InteractionsProvider()
    for given in (image, [image], [{"type": "user_input", "content": [image]}]):
        tokens, via = provider.estimate_tokens({"input": given})
        assert via == "heuristic"
        assert 1000 <= tokens < 1050
    if isinstance(data, io.BytesIO):
        assert data.tell() == 0


def test_a_tool_parameter_named_data_is_not_media() -> None:
    schema = {"type": "object", "properties": {"data": {"type": "string"}}}
    tokens, _ = InteractionsProvider().estimate_tokens({"tools": [{"parameters": schema}]})
    assert tokens < 100


@pytest.mark.parametrize(
    "properties",
    [{"city": {"type": ["string", "null"]}}, {"type": {"type": "string"}}],
    ids=["nullable parameter", "parameter named type"],
)
def test_a_tool_schema_keeps_the_estimate_of_the_whole_request(properties: dict[str, Any]) -> None:
    from google.genai._gaos import models

    schema = {"type": "object", "properties": properties}
    tool = {"type": "function", "name": "lookup", "parameters": schema}
    body = {"model": MODEL, "input": "x" * 400_000, "tools": [tool]}
    request = models.CreateInteractionRequest.model_validate({"body": body})
    provider = InteractionsProvider()
    for kwargs in (body, {"request": {"body": body}}, {"request": request}):
        tokens, via = provider.estimate_tokens(kwargs)
        assert via == "heuristic"
        assert 100_000 < tokens < 100_100


# ----- outcome ---------------------------------------------------------------


@pytest.mark.parametrize("status", ["completed", "requires_action", "incomplete", "cancelled"])
def test_the_status_is_the_stop_reason_and_no_failure(status: str) -> None:
    provider = InteractionsProvider()
    interaction = _interaction(status=status)
    assert provider.response_stop_reason(interaction) == status
    assert provider.failure_of(interaction) is None
    events = list(_stream(_created(), _completed(status)))
    assert [provider.stop_reason_from_stream_chunk(e) for e in events] == [None, status]
    assert [provider.chunk_completes_stream(e) for e in events] == [False, True]


def test_a_status_update_counts_once_the_interaction_has_ended() -> None:
    def update(status: str) -> dict[str, Any]:
        return {
            "interaction_id": "v1_1",
            "status": status,
            "event_type": "interaction.status_update",
        }

    provider = InteractionsProvider()
    events = _stream(update("in_progress"), update("queued"), update("cancelled"))
    reasons = [provider.stop_reason_from_stream_chunk(e) for e in events]
    assert reasons == [None, None, "cancelled"]


@pytest.mark.parametrize(
    ("errors", "code"),
    [
        ([{"code": "RESOURCE_EXHAUSTED", "message": SECRET}], "RESOURCE_EXHAUSTED"),
        ([{"message": SECRET}, {"code": "UNAVAILABLE"}], "UNAVAILABLE"),
        ([], "failed"),
        (None, "failed"),
    ],
    ids=["one", "the first with a code", "empty", "absent"],
)
def test_a_failed_interaction_gives_its_code(
    errors: list[dict[str, str]] | None, code: str
) -> None:
    provider = InteractionsProvider()
    assert provider.failure_of(_interaction(status="failed", errors=errors)) == code
    assert provider.failure_of({"status": "failed", "errors": errors}) == code
    # Read from a stream with capture off and no tools offered as well.
    message = _assembled(
        provider, {"model": MODEL}, _created(), _completed("failed", errors=errors)
    )
    assert provider.failure_of(message) == code


def test_only_an_error_event_fails_the_stream() -> None:
    provider = InteractionsProvider()
    events = _stream(
        _created(),
        _completed("failed"),
        {"error": {"code": "gateway_timeout", "message": SECRET}, "event_type": "error"},
        {"error": {"message": SECRET}, "event_type": "error"},
        {"event_type": "error"},
    )
    codes = [provider.failure_from_stream_chunk(e) for e in events]
    assert codes == [None, None, "gateway_timeout", "error", "error"]


def test_the_tier_is_the_interactions_else_the_headers() -> None:
    sent = SentInteraction()
    sent.headers = {"X-Gemini-Service-Tier": "standard"}
    provider = InteractionsProvider(platform="gemini-api", sent=sent)
    assert provider.call_details(_interaction(model="m-served", service_tier="flex")) == (
        CallDetails(model_served="m-served", service_tier="flex")
    )
    assert provider.call_details(_interaction(model="m-served")) == (
        CallDetails(model_served="m-served", service_tier="standard")
    )
    # A stream object is no interaction, and must not hide what its events said.
    assert provider.call_details(object()) is None
    last = list(_stream(_completed(model="m-served", service_tier="flex")))[-1]
    assert provider.call_details_from_stream_chunk(last) == (
        CallDetails(model_served="m-served", service_tier="flex")
    )
    assert provider.extract_response_metadata(None) == {"platform": "gemini-api"}
    assert (provider.name, provider.vendor) == ("google", "google")


# ----- errors ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "error", "error_type", "code"),
    [
        (429, {"code": "quota_exceeded"}, ErrorType.QUOTA_EXCEEDED, "quota_exceeded"),
        (429, {"code": "rate_limit_exceeded"}, ErrorType.RATE_LIMIT, "rate_limit_exceeded"),
        (402, {"code": "payment_required"}, ErrorType.QUOTA_EXCEEDED, "payment_required"),
        (400, {"code": "safety"}, ErrorType.CONTENT_FILTER, "safety"),
        (404, {"code": "model_not_found"}, ErrorType.NOT_FOUND, "model_not_found"),
        # A code the table does not know: the HTTP status decides.
        (503, {"code": "brand_new"}, ErrorType.OVERLOADED, "brand_new"),
        # The older form, a number and a gRPC status name.
        (
            429,
            {"code": 429, "status": "RESOURCE_EXHAUSTED"},
            ErrorType.RATE_LIMIT,
            "RESOURCE_EXHAUSTED",
        ),
    ],
)
def test_http_errors_are_typed_by_their_code(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    error: dict[str, Any],
    error_type: ErrorType,
    code: str,
) -> None:
    # The SDK waits between its retries of a 429 or a 5XX.
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    raised = _error(status, {"error": {"message": SECRET, **error}})
    # What the interceptor sees is the generated class, which the public
    # method raises its own class from.
    generated = raised.__cause__
    assert generated is not None
    for exc in (generated, raised):
        c = classify_exception(exc)
        assert (c.error_type, c.http_status, c.provider_error_code) == (error_type, status, code)
        assert c.provider == "google"
        assert SECRET not in json.dumps(c.to_payload())


# ----- tool calls ------------------------------------------------------------

STEPS = [
    {"type": "user_input", "content": [{"type": "text", "text": "hi"}]},
    {"type": "thought", "signature": "QUJD"},
    {"type": "function_call", "id": "f1", "name": "get_weather", "arguments": {"city": "Paris"}},
    {"type": "function_result", "call_id": "f1", "name": "get_weather", "result": "sunny"},
    {
        "type": "mcp_server_tool_call",
        "id": "m1",
        "name": "search",
        "server_name": "docs",
        "arguments": {"q": "x"},
    },
    {"type": "mcp_server_tool_result", "call_id": "m1", "result": "found"},
    {"type": "google_search_call", "id": "g1", "arguments": {"queries": ["a", "b"]}},
    {"type": "google_search_result", "call_id": "g1", "result": []},
    {"type": "file_search_call", "id": "s1"},
    {"type": "processing_call", "id": "p1"},
    {"type": "model_output", "content": [{"type": "text", "text": "done"}]},
]
CALLS = [
    ("get_weather", {"city": "Paris"}, "f1", None),
    ("search", {"q": "x"}, "m1", "docs"),
    ("google_search_call", {"queries": ["a", "b"]}, "g1", None),
    ("file_search_call", {}, "s1", None),
    ("processing_call", {}, "p1", None),
]


def test_every_call_step_is_a_tool_call_and_no_result_is() -> None:
    provider = InteractionsProvider()
    for response in (_interaction(steps=STEPS), {"steps": STEPS}):
        found = provider.extract_tool_invocations(response)
        assert [(i.name, i.tool_input, i.tool_id, i.server_name) for i in found] == CALLS
    assert provider.extract_tool_invocations(_interaction()) == []
    assert provider.extract_tool_invocations(object()) == []


@pytest.mark.parametrize(
    "kind",
    [
        "url_context_call",
        "code_execution_call",
        "google_maps_call",
        "retrieval_call",
        "tool_search_call",
    ],
)
def test_the_other_hosted_calls_go_by_their_type(kind: str) -> None:
    step = {"type": kind, "id": "h1", "arguments": {}}
    found = InteractionsProvider().extract_tool_invocations(_interaction(steps=[step]))
    assert [i.name for i in found] == [kind]


# ----- streams ---------------------------------------------------------------


def test_a_streams_steps_are_rebuilt() -> None:
    image = {"type": "image", "mime_type": "image/jpeg", "data": "/9j/4AAQ"}
    message = _assembled(
        InteractionsProvider(capture_prompts=True),
        {"model": MODEL},
        _created(model=MODEL),
        _start(0, type="thought"),
        _delta(0, type="thought_summary", content={"type": "text", "text": "plan"}),
        _delta(0, type="thought_signature", signature="QUJD"),
        _stop(0),
        _start(1, type="google_search_call", id="g1", signature=""),
        _delta(1, type="google_search_call", signature="QUJE", arguments={"queries": ["alps"]}),
        _stop(1),
        # Interleaved with the step after it.
        _start(2, type="function_call", id="f1", name="get_weather", arguments={}),
        _delta(2, type="arguments_delta", arguments='{"city": "Pa'),
        _start(3, type="model_output"),
        _delta(3, type="text", text="1, 2, "),
        _delta(2, type="arguments_delta", arguments='ris"}'),
        _delta(3, type="text", text="3"),
        _delta(3, **image),
        _delta(3, type="text", text="end"),
        _delta(3, type="a_new_kind", value=1),
        _stop(2),
        _stop(3),
        _completed("requires_action", model=MODEL, usage=THINKING, service_tier="standard"),
    )
    assert message == {
        "id": "v1_1",
        "status": "requires_action",
        "object": "interaction",
        "model": MODEL,
        "usage": THINKING,
        "service_tier": "standard",
        "steps": [
            {"type": "thought", "summary": [{"type": "text", "text": "plan"}], "signature": "QUJD"},
            {
                "type": "google_search_call",
                "id": "g1",
                "signature": "QUJE",
                "arguments": {"queries": ["alps"]},
            },
            {
                "type": "function_call",
                "id": "f1",
                "name": "get_weather",
                "arguments": {"city": "Paris"},
            },
            {
                "type": "model_output",
                "content": [
                    {"type": "text", "text": "1, 2, 3"},
                    image,
                    {"type": "text", "text": "end"},
                    {"type": "a_new_kind", "value": 1},
                ],
            },
        ],
    }
    calls = InteractionsProvider().extract_tool_invocations(message)
    assert [(c.name, c.tool_input) for c in calls] == [
        ("google_search_call", {"queries": ["alps"]}),
        ("get_weather", {"city": "Paris"}),
    ]


def test_rebuilding_a_step_leaves_the_events_as_they_were() -> None:
    start = _start(0, type="model_output", content=[{"type": "text", "text": "a"}])
    accumulator = InteractionsProvider(capture_prompts=True).stream_accumulator(None, {})
    assert accumulator is not None
    accumulator.add(start)
    accumulator.add(_delta(0, type="text", text="b"))
    for _ in range(2):
        steps = accumulator.message()["steps"]
        assert steps == [{"type": "model_output", "content": [{"type": "text", "text": "ab"}]}]
    assert start["step"]["content"] == [{"type": "text", "text": "a"}]


def test_a_stream_cut_inside_its_arguments_keeps_the_text_received() -> None:
    message = _assembled(
        InteractionsProvider(capture_prompts=True),
        {},
        _start(0, type="function_call", id="f1", name="get_weather", arguments={}),
        _delta(0, type="arguments_delta", arguments='{"city": "Pa'),
    )
    assert message["steps"][0]["arguments"] == '{"city": "Pa'
    [call] = InteractionsProvider().extract_tool_invocations(message)
    assert call.tool_input == {}


def test_steps_the_last_event_carries_are_kept_as_they_are() -> None:
    steps = [{"type": "model_output", "content": [{"type": "text", "text": "whole"}]}]
    message = _assembled(
        InteractionsProvider(capture_prompts=True),
        {},
        _start(0, type="model_output"),
        _delta(0, type="text", text="part"),
        _completed(steps=steps),
    )
    assert message["steps"] == steps


@pytest.mark.parametrize(
    ("kwargs", "kept"),
    [
        ({"model": MODEL}, False),
        ({"model": MODEL, "tools": [{"type": "google_search"}]}, True),
        ({"request": {"body": {"model": MODEL, "tools": [{"type": "google_search"}]}}}, True),
        ({"agent": AGENT}, True),
    ],
    ids=["plain", "tools", "tools in a request", "agent"],
)
def test_without_capture_steps_are_kept_only_when_they_may_hold_calls(
    kwargs: dict[str, Any], kept: bool
) -> None:
    message = _assembled(
        InteractionsProvider(),
        kwargs,
        _start(0, type="model_output"),
        _delta(0, type="text", text=SECRET),
        _completed(),
    )
    assert message["status"] == "completed"
    assert ("steps" in message) is kept


# ----- content ---------------------------------------------------------------


@pytest.mark.parametrize(
    "given",
    [
        "hi",
        {"type": "text", "text": "hi"},
        [{"type": "text", "text": "hi"}],
        [{"type": "user_input", "content": [{"type": "text", "text": "hi"}]}],
    ],
    ids=["string", "one object", "contents", "steps"],
)
def test_content_is_the_bodies_sent_and_received(given: Any) -> None:
    tools = [{"type": "google_search"}]
    sent = SentInteraction()
    sent.request = json.dumps(
        {
            "model": MODEL,
            "input": given,
            "system_instruction": "Be brief.",
            "tools": tools,
            "generation_config": {"temperature": 0},
        }
    ).encode()
    answer = {"id": "v1_1", "status": "completed", "steps": [], "not_in_the_sdk": 1}
    sent.body = json.dumps(answer)
    provider = InteractionsProvider(capture_prompts=True, sent=sent)
    content = provider.extract_content({"model": MODEL, "input": "ignored"}, _interaction())
    assert content is not None
    assert content.input == given
    assert (content.system, content.tools, content.messages) == ("Be brief.", tools, [])
    assert content.response == answer
    assert (content.provider, content.model) == ("google", MODEL)


def test_the_response_without_a_recorded_body_is_the_sdk_objects() -> None:
    sent = SentInteraction()
    sent.request = '{"input": "hi"}'
    provider = InteractionsProvider(capture_prompts=True, sent=sent)
    steps = [{"type": "model_output", "content": [{"type": "text", "text": "Hello"}]}]
    interaction = _interaction(steps=steps, not_in_the_sdk=1)
    assert interaction.output_text == "Hello"  # the SDK's own field
    content = provider.extract_content({"model": MODEL}, interaction)
    assert content is not None
    assert content.response == {
        "id": "v1_1",
        "object": "interaction",
        "status": "completed",
        "steps": steps,
        "not_in_the_sdk": 1,
    }
    # A stream that assembled nothing leaves an empty response.
    dropped = provider.extract_content({"model": MODEL}, object())
    assert dropped is not None
    assert dropped.response == {}


def test_no_content_with_capture_off_and_none_made_up_with_it_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(google, "_WARNED", set())
    kwargs = {"model": MODEL, "input": SECRET}
    sent = SentInteraction()
    sent.request = json.dumps(kwargs)
    assert InteractionsProvider(sent=sent).extract_content(kwargs, _interaction()) is None
    assert caplog.records == []
    # Not recorded, or not JSON: no content, a warning without the value.
    for request in (None, SECRET):
        sent.request = request
        provider = InteractionsProvider(capture_prompts=True, sent=sent)
        with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"):
            assert provider.extract_content(kwargs, _interaction()) is None
    unrecorded, not_json = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert "could not be read as the provider received it" in unrecorded
    assert "reported without it (JSONDecodeError at providers/google_interactions.py:" in not_json
    assert SECRET not in caplog.text


# ----- nothing raises --------------------------------------------------------


class _Hostile:
    def __getattribute__(self, name: str) -> Any:
        if name.startswith("__"):
            return super().__getattribute__(name)
        raise RuntimeError(SECRET)


def test_every_read_survives_an_object_that_raises() -> None:
    sent = SentInteraction()
    sent.request = "{}"
    provider = InteractionsProvider(capture_prompts=True, sent=sent)
    bad = _Hostile()
    kwargs = {"request": bad}
    assert provider.get_model(kwargs) == ""
    assert provider.model_swappable(kwargs) is True
    assert provider.estimate_tokens(kwargs) == (0, "none")
    assert provider.stream_accumulator(None, kwargs) is not None
    assert provider.extract_usage(bad) == TokenUsage()
    assert provider.extract_tool_invocations(bad) == []
    assert provider.extract_output_dimensions(bad) is None
    assert provider.extract_content({}, bad) is None
    assert provider.chunk_completes_stream(bad) is False
    for read in (
        provider.usage_from_stream_chunk,
        provider.response_stop_reason,
        provider.stop_reason_from_stream_chunk,
        provider.failure_of,
        provider.failure_from_stream_chunk,
        provider.call_details,
        provider.call_details_from_stream_chunk,
    ):
        assert read(bad) is None


# ----- with the stream guard -------------------------------------------------


def _session() -> Session:
    config = SensorConfig(server="http://localhost:9999", token="tok", quiet=True)
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.return_value = (None, False)
    session = Session(config=config, client=client, event_queue=MagicMock())
    session.policy = PolicyCache(token_limit=None)
    return session


def _run(
    *events: dict[str, Any], platform: str | None = None
) -> tuple[list[Any], dict[str, dict[str, Any]]]:
    """What the caller reads of a guarded stream, and the events it makes."""
    session = _session()
    guard = base.call_stream(
        lambda **_kwargs: _stream(*events),
        {"model": MODEL, "input": "hi"},
        session,
        InteractionsProvider(platform=platform),
    )
    read = [event.event_type for event in guard]
    queue: Any = session.event_queue
    made = [c.args[0] for c in queue.enqueue.call_args_list]
    assert len({e["event_type"] for e in made}) == len(made)
    return read, {e["event_type"]: e for e in made}


def test_a_guarded_stream_reports_the_final_event() -> None:
    read, events = _run(
        _created(),
        _start(0, type="model_output"),
        _delta(0, type="text", text="hi"),
        _stop(0),
        _completed(model="m-served", usage=THINKING, service_tier="flex"),
    )
    assert len(read) == 5
    assert set(events) == {"pre_call", "post_call"}
    post = events["post_call"]
    assert (post["tokens_input"], post["tokens_output"], post["tokens_reasoning"]) == (11, 335, 245)
    assert (post["stop_reason"], post["service_tier"]) == ("completed", "flex")
    assert (post["model_requested"], post["model_served"]) == (MODEL, "m-served")
    assert post["streaming"]["final_outcome"] == "completed"


def test_a_guarded_stream_that_ends_failed_is_billed_and_an_error() -> None:
    _, events = _run(
        _created(),
        _completed("failed", usage=THINKING, errors=[{"code": "UNAVAILABLE", "message": SECRET}]),
    )
    assert set(events) == {"pre_call", "post_call", "llm_error"}
    assert events["post_call"]["stop_reason"] == "failed"
    assert events["post_call"]["tokens_input"] == 11
    assert events["llm_error"]["error"]["error_type"] == "overloaded"
    assert events["llm_error"]["error"]["http_status"] == 200


def test_a_guarded_stream_with_an_error_event_failed() -> None:
    read, events = _run(
        _created(),
        _stop(0, usage=RUNNING),
        {"error": {"code": "service_unavailable", "message": SECRET}, "event_type": "error"},
    )
    assert read == ["interaction.created", "step.stop", "error"]
    assert set(events) == {"pre_call", "llm_error"}
    error = events["llm_error"]["error"]
    assert (error["error_type"], error["provider_error_code"]) == (
        "stream_error",
        "service_unavailable",
    )
    assert (error["partial_tokens_input"], error["partial_tokens_output"]) == (3577, 305)
    assert error["partial_chunks"] == 2
    assert SECRET not in json.dumps(events)


def test_an_error_event_reports_the_cache_split_and_the_platform() -> None:
    """A stream that says it failed is priced as one whose read raised."""
    _, events = _run(
        _created(),
        _stop(0, usage={**RUNNING, "total_cached_tokens": 3000}),
        {"error": {"code": "service_unavailable", "message": SECRET}, "event_type": "error"},
        platform="gemini-api",
    )
    failed = events["llm_error"]
    assert {k: v for k, v in failed["error"].items() if k.startswith("partial_tokens_")} == {
        "partial_tokens_input": 3577,
        "partial_tokens_output": 305,
        "partial_tokens_cache_read": 3000,
        "partial_tokens_cache_creation": 0,
    }
    assert failed["provider_metadata"] == {"platform": "gemini-api"}
    assert failed["billing_mode"] == "metered"
