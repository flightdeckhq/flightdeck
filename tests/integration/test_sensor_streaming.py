"""Streamed calls through the REAL sensor land with the token counts the
provider sent inside the stream.

Provider HTTP is mocked at the network boundary with respx serving
server-sent events exactly as api.anthropic.com and api.openai.com do;
the SDK parses them, the sensor guard meters them, and everything from
the sensor to Postgres runs for real against the dev stack.
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from typing import Any

import anthropic
import httpx
import openai
import pytest
import respx

import flightdeck_sensor

from .conftest import (
    API_URL,
    INGESTION_URL,
    TOKEN,
    auth_headers,
    delete_flavor_data,
    wait_until,
)
from .test_failed_stream_tokens import _analytics
from .test_sensor_e2e import (
    _force_reset_sensor,
    _query_events_for_flavor,
    _query_session_for_flavor,
)


@pytest.fixture
def sensor_reset() -> Iterator[None]:
    """Clean sensor state before and after each test. Same shape as the
    fixture in test_sensor_e2e.py; defined here so this module imports
    helpers only, never another module's fixtures."""
    _force_reset_sensor()
    yield
    _force_reset_sensor()


@pytest.fixture
def unique_flavor() -> Iterator[str]:
    """A unique flavor per test; every row it produced is deleted after."""
    flavor = f"e2e-{uuid.uuid4().hex[:10]}"
    os.environ["AGENT_FLAVOR"] = flavor
    try:
        yield flavor
    finally:
        os.environ.pop("AGENT_FLAVOR", None)
        delete_flavor_data(flavor)


def _sse(events: list[tuple[str, dict[str, Any]]]) -> httpx.Response:
    body = "".join(
        f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events
    )
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode()
    )


def _events_the_sdk_yields(events: list[tuple[str, dict[str, Any]]]) -> int:
    """Count the SSE frames that reach the caller as stream events.

    The Anthropic SDK's decoder swallows ``ping`` keep-alive frames and
    raises on an ``error`` frame instead of yielding it, so the sensor's
    chunk counters see neither. Deriving the expectation here keeps the
    wire fixture realistic (real streams carry pings) without hard-coding
    a count that drifts when the fixture changes.
    """
    return sum(1 for name, _ in events if name not in {"ping", "error"})


def _anthropic_events(
    fail_after: int | None = None,
    delta_usage: dict[str, int] | None = None,
    start_usage: dict[str, Any] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_s1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 11,
                        "output_tokens": 1,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                        **(start_usage or {}),
                    },
                },
            },
        ),
        ("ping", {"type": "ping"}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Hello"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": " there"},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": delta_usage or {"output_tokens": 5},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    if fail_after is not None:
        events = events[:fail_after] + [
            (
                "error",
                {
                    "type": "error",
                    "error": {"type": "overloaded_error", "message": "Overloaded"},
                },
            )
        ]
    return events


def _openai_chat_sse() -> httpx.Response:
    chunks = [
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4o",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "Hi"},
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4o",
            "choices": [
                {"index": 0, "delta": {"content": " there"}, "finish_reason": None}
            ],
            "usage": None,
        },
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4o",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
        {
            "id": "chatcmpl-s1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4o",
            "choices": [],
            "usage": {
                "prompt_tokens": 9,
                "completion_tokens": 4,
                "total_tokens": 13,
                "prompt_tokens_details": {"cached_tokens": 0},
            },
        },
    ]
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode()
    )


def _openai_responses_sse() -> httpx.Response:
    base = {
        "id": "resp_s1",
        "object": "response",
        "created_at": 1.0,
        "model": "gpt-4o",
        "output": [],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "status": "in_progress",
    }
    completed = dict(
        base,
        status="completed",
        output=[
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {"type": "output_text", "text": "Hi there", "annotations": []}
                ],
            }
        ],
        usage={
            "input_tokens": 7,
            "output_tokens": 3,
            "total_tokens": 10,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    )
    events = [
        (
            "response.created",
            {"type": "response.created", "sequence_number": 0, "response": base},
        ),
        (
            "response.output_text.delta",
            {
                "type": "response.output_text.delta",
                "sequence_number": 1,
                "item_id": "msg_1",
                "output_index": 0,
                "content_index": 0,
                "delta": "Hi there",
                "logprobs": [],
            },
        ),
        (
            "response.completed",
            {"type": "response.completed", "sequence_number": 2, "response": completed},
        ),
    ]
    return _sse(events)


def _teardown_and_expect_one(flavor: str, event_type: str) -> dict[str, Any]:
    """Tear the sensor down, wait until both the session_end row and an
    ``event_type`` row have landed (the sensor flushes its queue before
    session_end, but the workers process in parallel, so the rows can
    land in either order), and return the single ``event_type`` row."""
    flightdeck_sensor.teardown()

    def _landed() -> bool:
        types = [e["event_type"] for e in _query_events_for_flavor(flavor)]
        return "session_end" in types and event_type in types

    wait_until(_landed, timeout=15, msg=f"no session_end and {event_type} for {flavor}")
    rows = [
        e for e in _query_events_for_flavor(flavor) if e["event_type"] == event_type
    ]
    assert len(rows) == 1, f"expected exactly one {event_type}, got {len(rows)}"
    return rows[0]


def test_anthropic_raw_stream_plain_iteration_lands_real_usage(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_events())
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(anthropic.Anthropic(api_key="test-key"))

        texts = []
        for event in client.messages.create(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=50,
            stream=True,
        ):
            if event.type == "content_block_delta":
                texts.append(event.delta.text)
        assert "".join(texts) == "Hello there"

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert post_call["tokens_input"] == 11
        assert post_call["tokens_output"] == 5
        assert post_call["tokens_total"] == 16
        assert post_call["payload"]["streaming"]["chunk_count"] == (
            _events_the_sdk_yields(_anthropic_events())
        )
        assert post_call["payload"]["streaming"]["final_outcome"] == "completed"


def test_anthropic_helper_stream_with_block_lands_real_usage(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_events())
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(anthropic.Anthropic(api_key="test-key"))

        with client.messages.stream(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=50,
        ) as stream:
            text = "".join(stream.text_stream)
        assert text == "Hello there"

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert post_call["tokens_input"] == 11
        assert post_call["tokens_output"] == 5


def test_anthropic_async_helper_text_stream_lands_real_usage(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_events())
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(anthropic.AsyncAnthropic(api_key="test-key"))

        async def _run() -> str:
            async with client.messages.stream(
                model="claude-sonnet-4-6",
                messages=[{"role": "user", "content": "Hello"}],
                max_tokens=50,
            ) as stream:
                return "".join([t async for t in stream.text_stream])

        assert asyncio.run(_run()) == "Hello there"

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert post_call["tokens_input"] == 11
        assert post_call["tokens_output"] == 5
        assert post_call["payload"]["streaming"]["final_outcome"] == "completed"


@pytest.mark.parametrize("configured", [None, "subscription"])
def test_anthropic_error_event_mid_stream_lands_one_llm_error(
    sensor_reset: None,
    unique_flavor: str,
    configured: str | None,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_events(fail_after=4))
        )
        flightdeck_sensor.init(
            server=INGESTION_URL, token=TOKEN, billing_mode=configured
        )
        client = flightdeck_sensor.wrap(anthropic.Anthropic(api_key="test-key"))

        with pytest.raises(anthropic.APIError):
            for _ in client.messages.create(
                model="claude-sonnet-4-6",
                messages=[{"role": "user", "content": "Hello"}],
                max_tokens=50,
                stream=True,
            ):
                pass

        err = _teardown_and_expect_one(flavor, "llm_error")
        assert err["payload"]["error"]["error_type"] == "stream_error"
        assert err["payload"]["error"]["abort_reason"] == "error_mid_stream"
        assert err["payload"]["error"]["partial_chunks"] == (
            _events_the_sdk_yields(_anthropic_events(fail_after=4))
        )
        assert err["payload"]["error"]["partial_tokens_input"] == 11
        assert [
            e
            for e in _query_events_for_flavor(flavor)
            if e["event_type"] == "post_call"
        ] == []
        # The provider billed what the stream delivered: the worker stores
        # it as the llm_error's token counts, under the billing mode the
        # sensor stamped (the configured one, else metered for a remote
        # client), and adds it to the session's total.
        partial = err["payload"]["error"]
        billed = partial["partial_tokens_input"] + partial.get(
            "partial_tokens_output", 0
        )
        assert err["tokens_input"] == partial["partial_tokens_input"]
        assert err["tokens_total"] == billed
        assert err["billing_mode"] == (configured or "metered")
        assert (_query_session_for_flavor(flavor) or {}).get("tokens_used") == billed


@pytest.mark.parametrize("platform", ["anthropic", "vertex"])
def test_a_cut_stream_with_cached_input_costs_what_the_whole_one_does(
    sensor_reset: None,
    unique_flavor: str,
    platform: str,
) -> None:
    """A stream that fails after the provider said what it bills (input read
    from and written to the prompt cache, five-minute and one-hour writes)
    is stored with the tokens, cache split, platform and billing mode of the
    same stream read to its end, and costs the same."""
    usage = {
        "input_tokens": 100,
        "cache_read_input_tokens": 2000,
        "cache_creation_input_tokens": 600,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 200,
            "ephemeral_1h_input_tokens": 400,
        },
    }
    whole = _anthropic_events(start_usage=usage)
    cut = _anthropic_events(start_usage=usage, fail_after=len(whole) - 1)
    client: Any
    if platform == "vertex":
        client = anthropic.AnthropicVertex(
            region="global", project_id="p", access_token="t", max_retries=0
        )
    else:
        client = anthropic.Anthropic(api_key="test-key", max_retries=0)

    def stream(events: list[tuple[str, dict[str, Any]]], flavor: str) -> None:
        os.environ["AGENT_FLAVOR"] = flavor
        with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
            rmock.post(host__regex=r"(anthropic|googleapis)\.com$").mock(
                return_value=_sse(events)
            )
            flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
            for _ in flightdeck_sensor.wrap(client).messages.create(
                model="claude-sonnet-4-6",
                messages=[{"role": "user", "content": "Hello"}],
                max_tokens=50,
                stream=True,
            ):
                pass

    cut_flavor, whole_flavor = f"{unique_flavor}-cut", f"{unique_flavor}-whole"
    try:
        with pytest.raises(anthropic.APIError):
            stream(cut, cut_flavor)
        failed = _teardown_and_expect_one(cut_flavor, "llm_error")
        _force_reset_sensor()
        stream(whole, whole_flavor)
        call = _teardown_and_expect_one(whole_flavor, "post_call")

        def priced_by(event: dict[str, Any]) -> dict[str, Any]:
            return {
                "one_hour": event["payload"].get("tokens_cache_creation_1h"),
                **{
                    column: event[column]
                    for column in (
                        "tokens_input",
                        "tokens_output",
                        "tokens_total",
                        "tokens_cache_read",
                        "tokens_cache_creation",
                        "billing_mode",
                        "platform",
                        "provider",
                        "model",
                    )
                },
            }

        assert priced_by(failed) == priced_by(call)
        assert priced_by(failed) == {
            "one_hour": 400,
            "tokens_input": 2700,
            "tokens_output": 5,
            "tokens_total": 2705,
            "tokens_cache_read": 2000,
            "tokens_cache_creation": 600,
            "billing_mode": "metered",
            "platform": platform,
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
        }
        failed_cost = _analytics("estimated_cost", cut_flavor, "model")
        call_cost = _analytics("estimated_cost", whole_flavor, "model")
        assert failed_cost > 0
        assert abs(failed_cost - call_cost) < 1e-9, (failed_cost, call_cost)
    finally:
        delete_flavor_data(cut_flavor)
        delete_flavor_data(whole_flavor)


def test_anthropic_rate_limit_on_stream_open_raises_at_create(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                429,
                headers={"retry-after": "7"},
                json={
                    "type": "error",
                    "error": {"type": "rate_limit_error", "message": "slow down"},
                },
            )
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(
            anthropic.Anthropic(api_key="test-key", max_retries=0)
        )

        with pytest.raises(anthropic.RateLimitError):
            client.messages.create(
                model="claude-sonnet-4-6",
                messages=[{"role": "user", "content": "Hello"}],
                max_tokens=50,
                stream=True,
            )

        err = _teardown_and_expect_one(flavor, "llm_error")
        assert err["payload"]["error"]["error_type"] == "rate_limit"
        assert err["payload"]["error"]["abort_reason"] == "error_before_stream"
        assert err["payload"]["error"]["retry_after"] == 7


def test_openai_chat_stream_lands_usage_from_final_chunk(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        route = rmock.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=_openai_chat_sse()
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(openai.OpenAI(api_key="test-key"))

        pieces = []
        with client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": "Hello"}],
            stream=True,
        ) as stream:
            for chunk in stream:
                assert chunk.choices, "the injected usage chunk must stay hidden"
                if chunk.choices[0].delta.content:
                    pieces.append(chunk.choices[0].delta.content)
        assert "".join(pieces) == "Hi there"
        assert '"include_usage"' in route.calls.last.request.read().decode()

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert post_call["tokens_input"] == 9
        assert post_call["tokens_output"] == 4
        assert (
            post_call["payload"]["streaming"]["chunk_count"] == 3
        )  # the usage chunk is absorbed


def test_openai_responses_stream_lands_usage_from_completed_event(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.openai.com/v1/responses").mock(
            return_value=_openai_responses_sse()
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(openai.OpenAI(api_key="test-key"))

        seen = [
            event.type
            for event in client.responses.create(
                model="gpt-4o", input="Hello", stream=True
            )
        ]
        assert "response.completed" in seen

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert post_call["tokens_input"] == 7
        assert post_call["tokens_output"] == 3


def test_anthropic_raw_break_then_close_lands_an_aborted_post_call(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_events())
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(anthropic.Anthropic(api_key="test-key"))

        stream = client.messages.create(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=50,
            stream=True,
        )
        for _ in stream:
            break
        stream.close()

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert (post_call["tokens_input"], post_call["tokens_output"]) == (11, 1)
        assert post_call["payload"]["streaming"]["final_outcome"] == "aborted"
        assert post_call["payload"]["streaming"]["abort_reason"] == "client_aborted"
        assert post_call["payload"]["streaming"]["chunk_count"] == 1


def test_anthropic_message_delta_with_every_counter_lands_the_same_totals(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    cumulative = {
        "input_tokens": 11,
        "output_tokens": 5,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_events(delta_usage=cumulative))
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(anthropic.Anthropic(api_key="test-key"))

        for _ in client.messages.create(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=50,
            stream=True,
        ):
            pass

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert (post_call["tokens_input"], post_call["tokens_output"]) == (11, 5)
        assert post_call["payload"]["streaming"]["final_outcome"] == "completed"


def test_openai_async_chat_plain_iteration_lands_usage(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=_openai_chat_sse()
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(openai.AsyncOpenAI(api_key="test-key"))

        async def _run() -> str:
            pieces = []
            async for chunk in await client.chat.completions.create(
                model="gpt-4o",
                messages=[{"role": "user", "content": "Hello"}],
                stream=True,
            ):
                if chunk.choices and chunk.choices[0].delta.content:
                    pieces.append(chunk.choices[0].delta.content)
            return "".join(pieces)

        assert asyncio.run(_run()) == "Hi there"

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert (post_call["tokens_input"], post_call["tokens_output"]) == (9, 4)
        assert post_call["payload"]["streaming"]["final_outcome"] == "completed"


def _content_status(event_id: str) -> tuple[int, str]:
    """``GET /v1/events/{id}/content`` status and body, outside any respx
    mock so the request really reaches the dev stack."""
    req = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content", headers=auth_headers()
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, ""


@pytest.mark.parametrize("capture", [True, False], ids=["capture-on", "capture-off"])
def test_helper_stream_content_round_trip_honours_capture(
    sensor_reset: None,
    unique_flavor: str,
    capture: bool,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_events())
        )
        flightdeck_sensor.init(
            server=INGESTION_URL, token=TOKEN, capture_prompts=capture
        )
        client = flightdeck_sensor.wrap(anthropic.Anthropic(api_key="test-key"))

        with client.messages.stream(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=50,
        ) as stream:
            assert "".join(stream.text_stream) == "Hello there"

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert post_call["has_content"] is capture

    status, body = _content_status(post_call["id"])
    if capture:
        assert status == 200
        assert "Hello there" in body  # the helper's assembled response
    else:
        assert status == 404


def test_stream_still_open_at_teardown_lands_with_its_tokens_rolled_up(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_events())
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(anthropic.Anthropic(api_key="test-key"))

        stream = client.messages.create(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=50,
            stream=True,
        )
        for _ in stream:
            break  # left open on purpose: the session ends with it

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert (post_call["tokens_input"], post_call["tokens_output"]) == (11, 1)
        assert post_call["payload"]["streaming"]["final_outcome"] == "aborted"
        # Flushed before session_end, so the workers rolled it up on an
        # open session.
        wait_until(
            lambda: (
                ((_query_session_for_flavor(flavor) or {}).get("tokens_used") or 0)
                >= 12
            ),
            timeout=15,
            msg="the session's tokens never included the stream left open",
        )
        stream.close()  # already settled: a no-op


def test_langchain_anthropic_stream_is_metered(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    langchain_anthropic = pytest.importorskip("langchain_anthropic")
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_events())
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        flightdeck_sensor.patch(quiet=True)
        llm = langchain_anthropic.ChatAnthropic(
            model="claude-sonnet-4-6", api_key="test-key", max_tokens=50
        )
        for _ in llm.stream("Hello"):
            pass

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert (post_call["tokens_input"], post_call["tokens_output"]) == (11, 5)
        assert post_call["payload"]["streaming"]["final_outcome"] == "completed"


def test_langchain_openai_stream_is_metered(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    langchain_openai = pytest.importorskip("langchain_openai")
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=_openai_chat_sse()
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        flightdeck_sensor.patch(quiet=True)
        llm = langchain_openai.ChatOpenAI(model="gpt-4o", api_key="test-key")
        for _ in llm.stream("Hello"):
            pass

        post_call = _teardown_and_expect_one(flavor, "post_call")
        assert (post_call["tokens_input"], post_call["tokens_output"]) == (9, 4)
        assert post_call["payload"]["streaming"]["final_outcome"] == "completed"


# ----- raw streams store their response and report their tool calls ------

TOOL_MARKER = "integ-city-5d1e"
PROMPT_MARKER = "integ-prompt-a90c"
INSTRUCTIONS_MARKER = "integ-instructions-7b3f"


def _teardown_and_collect(
    flavor: str, counts: dict[str, int]
) -> dict[str, list[dict[str, Any]]]:
    """Tear the sensor down, wait until session_end and ``counts[type]``
    rows of each event type have landed, and return those rows by type."""
    flightdeck_sensor.teardown()

    def _by_type() -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for event in _query_events_for_flavor(flavor):
            out.setdefault(event["event_type"], []).append(event)
        return out

    def _landed() -> bool:
        rows = _by_type()
        return "session_end" in rows and all(
            len(rows.get(kind, [])) >= n for kind, n in counts.items()
        )

    wait_until(_landed, timeout=15, msg=f"events {counts} never landed for {flavor}")
    rows = _by_type()
    for kind, n in counts.items():
        assert len(rows[kind]) == n, f"expected {n} {kind}, got {len(rows[kind])}"
    return rows


def _anthropic_tool_events() -> list[tuple[str, dict[str, Any]]]:
    events = _anthropic_events()
    tool = [
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_i1",
                    "name": "get_weather",
                    "input": {},
                },
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"city": "' + TOOL_MARKER + '"}',
                },
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 1}),
    ]
    # Before message_delta / message_stop.
    return events[:-2] + tool + events[-2:]


def _openai_chat_tool_sse() -> httpx.Response:
    def chunk(
        delta: dict[str, Any] | None, finish: str | None = None, **extra: Any
    ) -> str:
        body = {
            "id": "chatcmpl-t1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4o",
            "choices": []
            if delta is None
            else [{"index": 0, "delta": delta, "finish_reason": finish}],
            **extra,
        }
        return f"data: {json.dumps(body)}\n\n"

    body = (
        chunk({"role": "assistant", "content": "Hi there"})
        + chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_i1",
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"city": "' + TOOL_MARKER + '"}',
                        },
                    }
                ]
            }
        )
        + chunk({}, "tool_calls")
        + chunk(
            None,
            usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
        )
        + "data: [DONE]\n\n"
    )
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode()
    )


_MCP_ITEM = {
    "id": "mcp_i1",
    "type": "mcp_call",
    "name": "list_issues",
    "server_label": "github",
    "arguments": '{"repo": "' + TOOL_MARKER + '"}',
    "output": "[]",
    "status": "completed",
}


def _openai_responses_mcp_sse() -> httpx.Response:
    response = _openai_responses_sse()
    frames = [line for line in response.content.decode().split("\n\n") if line.strip()]
    completed = json.loads(frames[-1].split("data: ", 1)[1])
    completed["response"]["output"].append(_MCP_ITEM)
    frames[-1] = f"event: response.completed\ndata: {json.dumps(completed)}"
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=("\n\n".join(frames) + "\n\n").encode(),
    )


@pytest.mark.parametrize("capture", [True, False], ids=["capture-on", "capture-off"])
def test_anthropic_raw_stream_content_and_tool_call_round_trip(
    sensor_reset: None,
    unique_flavor: str,
    capture: bool,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=_sse(_anthropic_tool_events())
        )
        flightdeck_sensor.init(
            server=INGESTION_URL, token=TOKEN, capture_prompts=capture
        )
        client = flightdeck_sensor.wrap(anthropic.Anthropic(api_key="test-key"))
        for _ in client.messages.create(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": PROMPT_MARKER}],
            max_tokens=50,
            stream=True,
        ):
            pass
        rows = _teardown_and_collect(flavor, {"post_call": 1, "tool_call": 1})

    post_call, tool_call = rows["post_call"][0], rows["tool_call"][0]
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (11, 5)
    assert post_call["payload"]["streaming"]["final_outcome"] == "completed"
    assert tool_call["tool_name"] == "get_weather"
    post_status, post_body = _content_status(post_call["id"])
    tool_status, tool_body = _content_status(tool_call["id"])
    if not capture:
        assert (post_status, tool_status) == (404, 404)
        return
    assert post_status == 200
    content = json.loads(post_body)
    assert content["response"]["content"][0]["text"] == "Hello there"
    assert content["response"]["content"][1]["input"] == {"city": TOOL_MARKER}
    assert PROMPT_MARKER in post_body
    assert tool_status == 200
    assert json.loads(tool_body)["tool_input"] == {"city": TOOL_MARKER}


@pytest.mark.parametrize("capture", [True, False], ids=["capture-on", "capture-off"])
def test_openai_chat_raw_stream_content_and_tool_call_round_trip(
    sensor_reset: None,
    unique_flavor: str,
    capture: bool,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=_openai_chat_tool_sse()
        )
        flightdeck_sensor.init(
            server=INGESTION_URL, token=TOKEN, capture_prompts=capture
        )
        client = flightdeck_sensor.wrap(openai.OpenAI(api_key="test-key"))
        with client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": PROMPT_MARKER}],
            tools=[{"type": "function", "function": {"name": "get_weather"}}],
            stream=True,
        ) as stream:
            for _ in stream:
                pass
        rows = _teardown_and_collect(flavor, {"post_call": 1, "tool_call": 1})

    post_call, tool_call = rows["post_call"][0], rows["tool_call"][0]
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (9, 4)
    post_status, post_body = _content_status(post_call["id"])
    tool_status, tool_body = _content_status(tool_call["id"])
    if not capture:
        assert (post_status, tool_status) == (404, 404)
        return
    assert post_status == 200
    message = json.loads(post_body)["response"]["choices"][0]["message"]
    assert message["content"] == "Hi there"
    assert message["tool_calls"][0]["function"]["name"] == "get_weather"
    assert tool_status == 200
    assert json.loads(tool_body)["tool_input"] == {"city": TOOL_MARKER}


@pytest.mark.parametrize("capture", [True, False], ids=["capture-on", "capture-off"])
def test_openai_responses_raw_stream_round_trip_names_the_mcp_server(
    sensor_reset: None,
    unique_flavor: str,
    capture: bool,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.openai.com/v1/responses").mock(
            return_value=_openai_responses_mcp_sse()
        )
        flightdeck_sensor.init(
            server=INGESTION_URL, token=TOKEN, capture_prompts=capture
        )
        client = flightdeck_sensor.wrap(openai.OpenAI(api_key="test-key"))
        for _ in client.responses.create(
            model="gpt-4o",
            instructions=INSTRUCTIONS_MARKER,
            input=PROMPT_MARKER,
            stream=True,
        ):
            pass
        rows = _teardown_and_collect(flavor, {"post_call": 1, "tool_call": 1})

    post_call, tool_call = rows["post_call"][0], rows["tool_call"][0]
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (7, 3)
    assert tool_call["tool_name"] == "list_issues"
    assert tool_call["payload"]["server_name"] == "github"
    post_status, post_body = _content_status(post_call["id"])
    if not capture:
        assert post_status == 404
        assert _content_status(tool_call["id"])[0] == 404
        return
    assert post_status == 200
    content = json.loads(post_body)
    assert content["input"] == PROMPT_MARKER
    assert content["system_prompt"] == INSTRUCTIONS_MARKER
    assert content["response"]["output"][0]["content"][0]["text"] == "Hi there"


def test_openai_chat_stream_helper_is_metered(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=_openai_chat_sse()
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN, capture_prompts=True)
        client = flightdeck_sensor.wrap(openai.OpenAI(api_key="test-key"))
        with client.chat.completions.stream(
            model="gpt-4o", messages=[{"role": "user", "content": "Hello"}]
        ) as stream:
            final = stream.get_final_completion()
        assert final.choices[0].message.content == "Hi there"

        post_call = _teardown_and_expect_one(flavor, "post_call")
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (9, 4)
    assert post_call["payload"]["streaming"]["final_outcome"] == "completed"
    status, body = _content_status(post_call["id"])
    assert status == 200
    assert "Hi there" in body


def test_openai_raw_response_stream_is_metered_from_the_stream(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=_openai_chat_sse()
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        client = flightdeck_sensor.wrap(openai.OpenAI(api_key="test-key"))
        raw = client.chat.completions.with_raw_response.create(
            model="gpt-4o", messages=[{"role": "user", "content": "Hello"}], stream=True
        )
        with raw.parse() as stream:
            chunks = list(stream)
        assert len(chunks) == 3

        post_call = _teardown_and_expect_one(flavor, "post_call")
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (9, 4)
    assert post_call["payload"]["streaming"]["chunk_count"] == 3
    assert post_call["payload"]["streaming"]["final_outcome"] == "completed"


def test_openai_streaming_view_stream_is_metered(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.openai.com/v1/responses").mock(
            return_value=_openai_responses_sse()
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        flightdeck_sensor.patch(quiet=True)
        client = openai.OpenAI(api_key="test-key")
        with client.responses.with_streaming_response.create(
            model="gpt-4o", input="Hello", stream=True
        ) as response:
            kinds = [event.type for event in response.parse()]
        assert kinds[-1] == "response.completed"

        post_call = _teardown_and_expect_one(flavor, "post_call")
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (7, 3)
    assert post_call["payload"]["streaming"]["final_outcome"] == "completed"


def test_langchain_openai_stream_with_response_headers_is_metered(
    sensor_reset: None,
    unique_flavor: str,
) -> None:
    """``include_response_headers=True`` streams through
    ``with_raw_response.create(stream=True)``."""
    langchain_openai = pytest.importorskip("langchain_openai")
    flavor = unique_flavor
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rmock:
        rmock.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=_openai_chat_sse()
        )
        flightdeck_sensor.init(server=INGESTION_URL, token=TOKEN)
        flightdeck_sensor.patch(quiet=True)
        llm = langchain_openai.ChatOpenAI(
            model="gpt-4o", api_key="test-key", include_response_headers=True
        )
        chunks = list(llm.stream("Hello"))
        assert any(c.response_metadata.get("headers") for c in chunks)

        post_call = _teardown_and_expect_one(flavor, "post_call")
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (9, 4)
    assert post_call["payload"]["streaming"]["final_outcome"] == "completed"
