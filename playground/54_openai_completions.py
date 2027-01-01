"""OpenAI's legacy completions endpoint, called directly
(``client.completions.create``): whole, async, streamed (sync and async),
through the raw view and through the streaming view.

Asserts each call lands one ``pre_call`` and one ``post_call`` with the
tokens the provider reported, and stores its ``prompt`` and the
completion it was answered with. Then, under a policy written
through the API that blocks, the call raises ``BudgetExceededError`` with
no request sent. The endpoint answers for few models: OpenAI retired the
instruct and base ones and refuses most chat models there.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.request
import uuid
from typing import Any

try:
    import openai
except ImportError:
    print("SKIP: pip install openai to run this example")
    sys.exit(2)

import flightdeck_sensor
from flightdeck_sensor import BudgetExceededError, Provider

from _helpers import (
    API_TOKEN,
    API_URL,
    MS_PER_S,
    assert_token_cost_fields,
    events_landed,
    fetch_event_content,
    fetch_events_for_session,
    init_sensor,
    print_result,
    require_env,
)

MODEL = "gpt-4o-mini"
FLAVOR = "playground-openai-completions"
# The fewest tokens that still give a stream more than one chunk of text.
MAX_TOKENS = 5
# The policy the last section runs under: the prompt below is estimated
# at more than half of 20 tokens, so the first call is already refused.
BLOCKING_POLICY = {"token_limit": 20, "block_at_pct": 50}
BLOCKED_PROMPT = "Count from one to one hundred in words, one number on each line: one, two, three,"


class Call:
    """One way to make the call, its prompt, and the tokens it was told."""

    def __init__(self, label: str, *, streamed: bool = False) -> None:
        self.label = label
        self.streamed = streamed
        self.prompt = f"{label}: one, two, three,"
        self.request: dict[str, Any] = {
            "model": MODEL,
            "prompt": self.prompt,
            "max_tokens": MAX_TOKENS,
        }
        if streamed:
            # Asked for here so the script can compare the counts; without
            # it the sensor asks, and hides the chunk that carries them.
            self.request |= {"stream": True, "stream_options": {"include_usage": True}}
        # The answer as read: its ``object`` (OpenAI says ``completion`` for
        # gpt-4o-mini, where the SDK's type says ``text_completion``), its
        # text and its token counts.
        self.object = ""
        self.text = ""
        self.usage: tuple[int, int] | None = None

    def read(self, completion: Any) -> None:
        """Take a completion, or one streamed chunk of it."""
        self.object = completion.object
        for choice in completion.choices:
            self.text += choice.text
        if completion.usage is not None:
            self.usage = (completion.usage.prompt_tokens, completion.usage.completion_tokens)


def _make_the_calls() -> list[Call]:
    client = openai.OpenAI()

    plain = Call("completions.create")
    plain.read(client.completions.create(**plain.request))

    stream = Call("completions.create(stream=True)", streamed=True)
    for chunk in client.completions.create(**stream.request):
        stream.read(chunk)

    raw = Call("with_raw_response.create")
    raw.read(client.completions.with_raw_response.create(**raw.request).parse())

    view = Call("with_streaming_response.create(stream=True)", streamed=True)
    with client.completions.with_streaming_response.create(**view.request) as response:
        for chunk in response.parse():
            view.read(chunk)

    async_plain = Call("async completions.create")
    async_stream = Call("async completions.create(stream=True)", streamed=True)

    async def _async_calls() -> None:
        async with openai.AsyncOpenAI() as aclient:
            async_plain.read(await aclient.completions.create(**async_plain.request))
            async for chunk in await aclient.completions.create(**async_stream.request):
                async_stream.read(chunk)

    asyncio.run(_async_calls())
    return [plain, stream, raw, view, async_plain, async_stream]


def _check(label: str, ok: bool, detail: Any) -> None:
    print_result(label, ok, 0, str(detail))
    if not ok:
        raise AssertionError(f"{label}: {detail}")


def _metered_calls() -> None:
    session_id = str(uuid.uuid4())
    init_sensor(session_id, flavor=FLAVOR)
    flightdeck_sensor.patch(providers=[Provider.OPENAI], quiet=True)
    print(f"[playground:54_openai_completions] openai={openai.__version__} session_id={session_id}")
    t0 = time.monotonic()
    calls = _make_the_calls()
    print_result("six legacy completions", True, int((time.monotonic() - t0) * MS_PER_S))
    flightdeck_sensor.teardown()

    posts = events_landed(session_id, "post_call", len(calls))
    kinds = [
        event["event_type"]
        for event in fetch_events_for_session(session_id, expect_event_types=["session_end"])
    ]
    _check(
        "one pre_call and one post_call per call",
        kinds.count("pre_call") == kinds.count("post_call") == len(calls)
        and "llm_error" not in kinds,
        {kind: kinds.count(kind) for kind in sorted(set(kinds))},
    )
    assert_token_cost_fields(session_id, provider="openai", platform="openai")

    stored = {post["id"]: fetch_event_content(post["id"]) for post in posts}
    for call in calls:
        (post,) = [p for p in posts if stored[p["id"]].get("input") == call.prompt]
        content = stored[post["id"]]
        response = content["response"]
        _check(
            f"{call.label}: tokens, prompt and response",
            call.usage is not None
            and (post["tokens_input"], post["tokens_output"]) == call.usage
            and not content.get("messages")
            and response["object"] == call.object
            and response["choices"][0]["text"] == call.text
            and bool((post.get("payload") or {}).get("streaming")) is call.streamed,
            f"{call.usage} tokens, object={response['object']!r}",
        )


def _api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    request = urllib.request.Request(
        API_URL + path,
        data=json.dumps(body).encode() if body else None,
        method=method,
        headers={"Authorization": f"Bearer {API_TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as answer:
        raw = answer.read()
    return json.loads(raw) if raw else None


def _blocked_call() -> None:
    session_id = str(uuid.uuid4())
    # A flavor of this run's own: the policy is scoped to it, so a run
    # beside this one is not refused by it.
    flavor = f"{FLAVOR}-{session_id[:8]}"
    policy = _api(
        "POST", "/v1/policies", {"scope": "flavor", "scope_value": flavor, **BLOCKING_POLICY}
    )
    sent: list[Any] = []
    try:
        init_sensor(session_id, flavor=flavor)
        flightdeck_sensor.patch(providers=[Provider.OPENAI], quiet=True)
        http_client = openai.DefaultHttpxClient(event_hooks={"request": [sent.append]})
        client = openai.OpenAI(http_client=http_client)
        refused = False
        try:
            client.completions.create(model=MODEL, prompt=BLOCKED_PROMPT, max_tokens=MAX_TOKENS)
        except BudgetExceededError:
            refused = True
        _check("a blocking policy refuses the call", refused and not sent, f"{len(sent)} requests")
    finally:
        flightdeck_sensor.teardown()
        _api("DELETE", f"/v1/policies/{policy['id']}")
    kinds = {
        event["event_type"]
        for event in fetch_events_for_session(
            session_id, expect_event_types=["policy_block", "session_end"]
        )
    }
    _check(
        "the refusal lands as policy_block",
        "policy_block" in kinds and "post_call" not in kinds,
        sorted(kinds),
    )


def main() -> None:
    require_env("OPENAI_API_KEY")
    _metered_calls()
    _blocked_call()


if __name__ == "__main__":
    main()
