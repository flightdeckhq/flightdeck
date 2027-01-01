"""A direct call to OpenAI's legacy completions endpoint through the REAL
sensor: it lands as one ``post_call`` with the provider's tokens, its
``prompt`` and response are served with capture on and nowhere with it
off, and a blocking policy written through the API refuses it before a
request leaves.

Provider HTTP is mocked at the network boundary with respx, answering as
api.openai.com does; the SDK, the sensor and everything from it to the
database run for real against the stack. Parallel-safe: a flavor of its
own per test and no worker pause.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from typing import TYPE_CHECKING, Any

import flightdeck_sensor
import httpx
import openai
import pytest
import respx
from flightdeck_sensor import BudgetExceededError, Provider

from .conftest import (
    API_URL,
    INGESTION_URL,
    TOKEN,
    auth_headers,
    create_policy,
    delete_flavor_data,
    delete_policy,
    query_rows,
    wait_until,
)
from .test_sensor_e2e import _force_reset_sensor, _query_events_for_flavor

if TYPE_CHECKING:
    from collections.abc import Iterator

MODEL = "gpt-4o-mini"
SERVED_MODEL = "gpt-4o-mini-2024-07-18"
PROMPT = "SECRET-LEGACY-PROMPT-7d1c one, two, three, four, five, six, seven, eight,"
REPLY = "SECRET-LEGACY-REPLY-2a9e"
USAGE = {"prompt_tokens": 23, "completion_tokens": 6, "total_tokens": 29}
LANDED_S = 20


def _reply(request: httpx.Request) -> httpx.Response:
    head = {"id": "cmpl-int", "object": "text_completion", "created": 1, "model": SERVED_MODEL}

    def choice(text: str, finish: str | None) -> dict[str, Any]:
        return {"index": 0, "text": text, "logprobs": None, "finish_reason": finish}

    if not json.loads(request.content).get("stream"):
        return httpx.Response(
            200, json={**head, "choices": [choice(REPLY, "stop")], "usage": USAGE}
        )
    frames = [
        {**head, "choices": [choice(REPLY[:10], None)], "usage": None},
        {**head, "choices": [choice(REPLY[10:], "stop")], "usage": None},
        {**head, "choices": [], "usage": USAGE},
    ]
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


@pytest.fixture
def flavor() -> Iterator[str]:
    """A flavor per test, its rows deleted after; the sensor is clean
    before and after."""
    _force_reset_sensor()
    name = f"e2e-legacy-{uuid.uuid4().hex[:10]}"
    os.environ["AGENT_FLAVOR"] = name
    try:
        yield name
    finally:
        os.environ.pop("AGENT_FLAVOR", None)
        flightdeck_sensor.unpatch()
        _force_reset_sensor()
        delete_flavor_data(name)


@pytest.fixture
def endpoint() -> Iterator[respx.Route]:
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        yield router.post("https://api.openai.com/v1/completions").mock(side_effect=_reply)


def _start(*, capture: bool) -> None:
    flightdeck_sensor.init(
        server=INGESTION_URL,
        token=TOKEN,
        capture_prompts=capture,
        agent_type="coding",
        quiet=True,
    )
    flightdeck_sensor.patch(providers=[Provider.OPENAI], quiet=True)


def _landed(flavor: str, event_type: str, count: int) -> list[dict[str, Any]]:
    """The flavor's events once its session has ended and ``count`` of
    ``event_type`` are among them."""
    rows: list[dict[str, Any]] = []

    def _all_there() -> bool:
        rows[:] = _query_events_for_flavor(flavor)
        kinds = [row["event_type"] for row in rows]
        return "session_end" in kinds and kinds.count(event_type) >= count

    wait_until(_all_there, timeout=LANDED_S, msg=f"no {count} {event_type} for {flavor}")
    return rows


def _content(event_id: Any) -> dict[str, Any] | None:
    """``GET /v1/events/:id/content``; None for its 404."""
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


@pytest.mark.parametrize("capture", [True, False], ids=["capture-on", "capture-off"])
def test_a_direct_legacy_completion_lands_once_with_its_tokens_and_capture_posture(
    endpoint: respx.Route, flavor: str, capture: bool
) -> None:
    _start(capture=capture)
    client = openai.OpenAI(api_key="test-key", max_retries=0)
    whole = client.completions.create(model=MODEL, prompt=PROMPT)
    chunks = list(client.completions.create(model=MODEL, prompt=PROMPT, stream=True))
    flightdeck_sensor.teardown()
    assert whole.choices[0].text == REPLY
    assert "".join(chunk.choices[0].text for chunk in chunks) == REPLY

    rows = _landed(flavor, "post_call", 2)
    kinds = [row["event_type"] for row in rows]
    assert (kinds.count("pre_call"), kinds.count("post_call")) == (2, 2)
    posts = [row for row in rows if row["event_type"] == "post_call"]
    for post in posts:
        assert (post["tokens_input"], post["tokens_output"]) == (23, 6)
        assert post["model_served"] == SERVED_MODEL
        assert bool(post["has_content"]) is capture
    assert sorted(bool(post["payload"].get("streaming")) for post in posts) == [False, True]

    stored = [_content(post["id"]) for post in posts]
    if not capture:
        assert stored == [None, None]
        ids = [str(post["id"]) for post in posts]
        kept = [query_rows("SELECT * FROM event_content WHERE event_id = :'id'", id=i) for i in ids]
        assert kept == [[], []]
        everything = json.dumps(rows, default=str)
        assert PROMPT not in everything
        assert REPLY not in everything
        return
    for content in stored:
        assert content is not None
        assert content["input"] == PROMPT
        assert not content.get("messages")
        assert content["response"]["object"] == "text_completion"
        assert content["response"]["choices"][0]["text"] == REPLY


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
def test_a_blocking_policy_refuses_a_direct_legacy_completion_before_it_is_sent(
    endpoint: respx.Route, flavor: str, stream: bool
) -> None:
    policy = create_policy("flavor", flavor, token_limit=20, block_at_pct=50)
    try:
        _start(capture=False)
        client = openai.OpenAI(api_key="test-key", max_retries=0)
        with pytest.raises(BudgetExceededError):
            client.completions.create(model=MODEL, prompt=PROMPT, stream=stream)
        flightdeck_sensor.teardown()
    finally:
        delete_policy(policy["id"])

    assert endpoint.call_count == 0
    kinds = [row["event_type"] for row in _landed(flavor, "policy_block", 1)]
    assert sorted(kinds) == ["policy_block", "pre_call", "session_end", "session_start"]
