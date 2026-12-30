"""The real flightdeck_sensor on Gemini's Interactions API, end to end.

``init()`` and ``patch()`` against the dev stack, the SDK's own
``client.interactions``, the Gemini API mocked at the HTTP boundary with
respx: sensor -> ingestion -> NATS -> workers -> database -> query API run
for real. An interaction lands with its tokens (the ones Google names only
in its total included), cost, status and tool calls; its content, as sent
and received, is served by ``GET /v1/events/:id/content``, and 404 with
capture off; an answer that took two requests is two calls; an agent's run
is priced under the agent's id; a failed one has its ``llm_error``; a
background run is one call, reported when its result is read, or by the
session's end when nobody read it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

pytest.importorskip("google.genai")
if importlib.util.find_spec("google.genai._gaos") is None:
    pytest.skip("this google-genai has no Interactions API", allow_module_level=True)

import flightdeck_sensor
import httpx
import respx
from google import genai

from .conftest import (
    API_URL,
    INGESTION_URL,
    TOKEN,
    auth_headers,
    delete_flavor_data,
    query_rows,
    wait_until,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

# A model the vendored catalogue prices on the Gemini API, and an agent it
# prices under the agent's id.
MODEL = "gemini-3.1-flash-lite"
AGENT = "deep-research-preview-04-2026"
PROMPT_MARKER = "interactions-e2e-prompt"
SYSTEM_MARKER = "interactions-e2e-system"
# The page a hosted tool read, 138 tokens, is in the total and in no field.
USAGE = {
    "total_input_tokens": 1000,
    "total_cached_tokens": 800,
    "total_output_tokens": 3,
    "total_thought_tokens": 148,
    "total_tokens": 1289,
}
# gemini-3.1-flash-lite on the Gemini API, USD per million tokens: input
# 0.25, cache read 0.025, output (and thinking) 1.5.
EXPECTED_COST = (338 * 0.25 + 800 * 0.025 + 151 * 1.5) / 1e6
# The inputs the mock answers in a way of their own: an answer that stops at
# the decode limit (the request that continues it carries no input), and one
# that fails after the HTTP 200.
LONG_INPUT = "a long answer, please"
FAILING_INPUT = "fail after the 200"
# A run's times: accepted, and finished 10 ms later, less than the test takes
# to read it. The finished answer's own ``created`` is rewritten.
ACCEPTED = "2026-12-25T10:00:00.000Z"
FINISHED = "2026-12-25T10:00:00.010Z"
RUN_MS = 10
# How long an event takes to reach the database through the stack.
LANDED_S = 20.0


def _steps(body: dict[str, Any]) -> list[dict[str, Any]]:
    if body.get("tools"):
        return [
            {
                "type": "function_call",
                "id": "call_1",
                "name": "get_weather",
                "arguments": {"city": "Paris"},
            }
        ]
    return [
        {"type": "model_output", "content": [{"type": "text", "text": "Hello from mock Gemini"}]}
    ]


def _interaction(body: dict[str, Any]) -> dict[str, Any]:
    """The mock's answer to a request body."""
    answer: dict[str, Any] = {
        "id": f"int_{uuid.uuid4().hex[:8]}",
        "object": "interaction",
        "status": "requires_action" if body.get("tools") else "completed",
        "steps": _steps(body),
        "usage": USAGE,
        "service_tier": "standard",
        **{name: body[name] for name in ("model", "agent") if name in body},
    }
    if body.get("background"):
        answer |= {"created": ACCEPTED, "updated": ACCEPTED, "status": "in_progress"}
        del answer["steps"], answer["usage"]
    if body.get("input") == LONG_INPUT:
        answer |= {"status": "requires_continuation", "continuation_token": "token-1"}
    if body.get("input") == FAILING_INPUT:
        answer |= {"status": "failed", "errors": [{"code": "RESOURCE_EXHAUSTED"}]}
    return answer


def _sse(answer: dict[str, Any]) -> str:
    whole = {name: value for name, value in answer.items() if name != "steps"}
    text = answer["steps"][0]["content"][0]["text"]
    events: list[dict[str, Any]] = [
        {"event_type": "interaction.created", "interaction": {**whole, "status": "in_progress"}},
        {"event_type": "step.start", "index": 0, "step": {"type": "model_output"}},
        {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": text[:5]}},
        {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": text[5:]}},
        {"event_type": "step.stop", "index": 0},
        {"event_type": "interaction.completed", "interaction": whole},
    ]
    return "".join(f"event: {e['event_type']}\ndata: {json.dumps(e)}\n\n" for e in events)


class Gemini:
    """The mock API: the request bodies it got and the answers it gave."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []

    def _asked(self) -> dict[str, Any]:
        """The input of the last run, which the Gemini API repeats in its
        answers about it."""
        text = self.sent[-1]["input"]
        return {"type": "user_input", "content": [{"type": "text", "text": text}]}

    def finished(self, _request: httpx.Request) -> httpx.Response:
        """The last run accepted, read once it has finished."""
        times = {"created": FINISHED, "updated": FINISHED}
        steps = [self._asked(), *_steps({})]
        answer = self.answers[-1] | {"status": "completed", "steps": steps, "usage": USAGE}
        self.answers.append(answer | times)
        return httpx.Response(200, json=self.answers[-1])

    def cancelled(self, _request: httpx.Request) -> httpx.Response:
        """As the Gemini API answers a cancel: no usage, times or tier."""
        kept = {name: self.answers[-1][name] for name in ("id", "object", "model")}
        return httpx.Response(200, json=kept | {"status": "cancelled", "steps": [self._asked()]})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        answer = _interaction(body)
        self.sent.append(body)
        self.answers.append(answer)
        if body.get("stream"):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=_sse(answer)
            )
        return httpx.Response(200, json=answer)


@pytest.fixture
def gemini() -> Iterator[Gemini]:
    api = Gemini()
    with respx.mock(assert_all_called=False) as router:
        router.post(
            url__regex=r"https://generativelanguage\.googleapis\.com/.*/interactions$"
        ).mock(side_effect=api)
        run = r"https://generativelanguage\.googleapis\.com/.*/interactions/int_\w+"
        router.get(url__regex=run + r"(\?.*)?$").mock(side_effect=api.finished)
        router.post(url__regex=run + "/cancel$").mock(side_effect=api.cancelled)
        yield api


@pytest.fixture
def flavor() -> Iterator[str]:
    name = f"e2e-interactions-{uuid.uuid4().hex[:10]}"
    os.environ["AGENT_FLAVOR"] = name
    with contextlib.suppress(Exception):
        flightdeck_sensor.teardown()
    try:
        yield name
    finally:
        with contextlib.suppress(Exception):
            flightdeck_sensor.teardown()
        os.environ.pop("AGENT_FLAVOR", None)
        delete_flavor_data(name)


def _start(*, capture: bool) -> genai.Client:
    flightdeck_sensor.init(
        server=INGESTION_URL, token=TOKEN, capture_prompts=capture, agent_type="coding"
    )
    flightdeck_sensor.patch(quiet=True)
    return genai.Client(api_key="test-key")


def _events(flavor: str, event_type: str, least: int = 1) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def _landed() -> bool:
        nonlocal found
        found = query_rows(
            "SELECT * FROM events WHERE flavor = :'flavor' AND event_type = :'kind' "
            "ORDER BY occurred_at",
            flavor=flavor,
            kind=event_type,
        )
        return len(found) >= least

    wait_until(_landed, timeout=LANDED_S, msg=f"fewer than {least} {event_type} for {flavor}")
    return found


def _landed_now(flavor: str, event_type: str) -> int:
    rows = query_rows(
        "SELECT id FROM events WHERE flavor = :'flavor' AND event_type = :'kind'",
        flavor=flavor,
        kind=event_type,
    )
    return len(rows)


def _content(event_id: Any) -> dict[str, Any] | None:
    request = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content", headers=auth_headers()
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            body: dict[str, Any] = json.loads(resp.read())
            return body
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def _estimated_cost(flavor: str) -> float:
    now = datetime.now(UTC)
    params = {
        "metric": "estimated_cost",
        "group_by": "model",
        "range": "custom",
        "from": (now - timedelta(hours=1)).isoformat(),
        "to": (now + timedelta(minutes=5)).isoformat(),
        "granularity": "day",
        "filter_flavor": flavor,
    }
    request = urllib.request.Request(
        f"{API_URL}/v1/analytics?{urllib.parse.urlencode(params)}", headers=auth_headers()
    )
    with urllib.request.urlopen(request, timeout=10) as resp:
        total: float = json.loads(resp.read())["totals"]["grand_total"]
        return total


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
def test_an_interaction_lands_with_its_tokens_cost_and_content(
    gemini: Gemini, flavor: str, stream: bool
) -> None:
    client = _start(capture=True)
    answer = client.interactions.create(
        model=MODEL,
        input={"type": "text", "text": PROMPT_MARKER},
        system_instruction=SYSTEM_MARKER,
        **({"stream": True} if stream else {}),
    )
    if stream:
        assert len(list(answer)) == 6
    (post_call,) = _events(flavor, "post_call")
    assert (post_call["model"], post_call["model_requested"], post_call["model_served"]) == (
        MODEL,
        MODEL,
        MODEL,
    )
    assert (post_call["provider"], post_call["platform"]) == ("google", "gemini-api")
    # 1289 - 3 - 148: the tokens only the total holds are input.
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (1138, 151)
    assert (post_call["tokens_cache_read"], post_call["tokens_reasoning"]) == (800, 148)
    payload = post_call["payload"]
    assert (payload["stop_reason"], payload["service_tier"]) == ("completed", "standard")
    assert _estimated_cost(flavor) == pytest.approx(EXPECTED_COST)

    content = _content(post_call["id"])
    assert content is not None
    assert content["provider"] == "google"
    # One object, as sent: the column holds any JSON.
    assert content["input"] == gemini.sent[0]["input"] == {"type": "text", "text": PROMPT_MARKER}
    assert content["system_prompt"] == SYSTEM_MARKER
    assert content["response"] == gemini.answers[0]
    assert PROMPT_MARKER not in json.dumps(payload)


def test_a_string_input_is_stored_as_a_string(gemini: Gemini, flavor: str) -> None:
    client = _start(capture=True)
    client.interactions.create(model=MODEL, input=PROMPT_MARKER)
    (post_call,) = _events(flavor, "post_call")
    content = _content(post_call["id"])
    assert content is not None
    assert content["input"] == PROMPT_MARKER


def test_capture_off_serves_no_content(gemini: Gemini, flavor: str) -> None:
    client = _start(capture=False)
    client.interactions.create(model=MODEL, input=PROMPT_MARKER)
    (post_call,) = _events(flavor, "post_call")
    assert post_call["has_content"] is False
    assert _content(post_call["id"]) is None


def test_an_answer_of_two_requests_lands_as_two_calls(gemini: Gemini, flavor: str) -> None:
    client = _start(capture=True)
    answer = client.interactions.create(model=MODEL, input=LONG_INPUT)
    if answer.status == "requires_continuation":
        pytest.skip("this google-genai does not continue an answer itself")
    post_calls = _events(flavor, "post_call", least=2)
    assert [p["payload"]["stop_reason"] for p in post_calls] == [
        "requires_continuation",
        "completed",
    ]
    assert [p["tokens_input"] for p in post_calls] == [1138, 1138]
    assert _estimated_cost(flavor) == pytest.approx(2 * EXPECTED_COST)
    second = _content(post_calls[1]["id"])
    assert second is not None
    # What the second request carried, which is no input.
    assert second.get("input") is None
    assert second["response"] == gemini.answers[1]


def test_a_function_call_lands_as_a_tool_call(gemini: Gemini, flavor: str) -> None:
    client = _start(capture=True)
    tool: dict[str, Any] = {
        "type": "function",
        "name": "get_weather",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    }
    client.interactions.create(model=MODEL, input="weather in Paris?", tools=[tool])
    (post_call,) = _events(flavor, "post_call")
    assert post_call["payload"]["stop_reason"] == "requires_action"
    (tool_call,) = _events(flavor, "tool_call")
    assert tool_call["tool_name"] == "get_weather"
    content = _content(tool_call["id"])
    assert content is not None
    assert content["tool_input"] == {"city": "Paris"}


def test_an_agent_run_is_priced_under_the_agent(gemini: Gemini, flavor: str) -> None:
    client = _start(capture=True)
    client.interactions.create(agent=AGENT, input=PROMPT_MARKER)
    (post_call,) = _events(flavor, "post_call")
    assert (post_call["model"], post_call["model_requested"]) == (AGENT, AGENT)
    assert _estimated_cost(flavor) > 0


def test_an_interaction_that_failed_has_its_error(gemini: Gemini, flavor: str) -> None:
    client = _start(capture=False)
    client.interactions.create(model=MODEL, input=FAILING_INPUT)
    (post_call,) = _events(flavor, "post_call")
    assert post_call["payload"]["stop_reason"] == "failed"
    (llm_error,) = _events(flavor, "llm_error")
    error = llm_error["payload"]["error"]
    assert (error["error_type"], error["provider_error_code"], error["http_status"]) == (
        "rate_limit",
        "RESOURCE_EXHAUSTED",
        200,
    )


def test_a_background_run_lands_once_when_its_result_is_read(gemini: Gemini, flavor: str) -> None:
    client = _start(capture=True)
    run = client.interactions.create(model=MODEL, input=PROMPT_MARKER, background=True)
    assert run.status == "in_progress"
    _events(flavor, "pre_call")
    assert _landed_now(flavor, "post_call") == 0
    for _ in range(2):
        assert client.interactions.get(run.id).status == "completed"
    flightdeck_sensor.teardown()
    _events(flavor, "session_end")
    (post_call,) = _events(flavor, "post_call")
    assert (post_call["tokens_input"], post_call["tokens_output"]) == (1138, 151)
    assert post_call["latency_ms"] == RUN_MS
    assert post_call["payload"]["stop_reason"] == "completed"
    assert _estimated_cost(flavor) == pytest.approx(EXPECTED_COST)
    assert _landed_now(flavor, "pre_call") == 1
    content = _content(post_call["id"])
    assert content is not None
    assert (content["input"], content["response"]) == (PROMPT_MARKER, gemini.answers[-1])


def test_background_runs_nobody_read_land_at_the_session_s_end(gemini: Gemini, flavor: str) -> None:
    client = _start(capture=False)
    stopped = client.interactions.create(model=MODEL, input=PROMPT_MARKER, background=True)
    assert client.interactions.cancel(stopped.id).status == "cancelled"
    client.interactions.create(model=MODEL, input=PROMPT_MARKER, background=True)
    flightdeck_sensor.teardown()
    # Reported in the same moment, so their times do not order them.
    post_calls = _events(flavor, "post_call", least=2)
    assert {p["payload"]["stop_reason"] for p in post_calls} == {"cancelled", "in_progress"}
    estimate = len(PROMPT_MARKER) // 4
    assert [(p["tokens_input"], p["tokens_output"]) for p in post_calls] == [(estimate, 0)] * 2
    assert [p["latency_ms"] for p in post_calls] == [None, None]
    assert [p["payload"]["service_tier"] for p in post_calls] == ["standard"] * 2
    assert _content(post_calls[0]["id"]) is None
    # The end is stored after them, and their tokens count for the session.
    _events(flavor, "session_end")
    assert _landed_now(flavor, "post_call") == 2
    (session,) = query_rows(
        "SELECT tokens_used FROM sessions WHERE flavor = :'flavor'", flavor=flavor
    )
    assert session["tokens_used"] == 2 * estimate
