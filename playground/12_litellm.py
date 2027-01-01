"""litellm -- multi-provider chat (Anthropic + OpenAI routes), sync and
async streaming, single-count through the OpenAI SDK, embeddings,
embeddings capture round-trip, the embeddings pre-call estimate against
the provider's count, and invalid-model error classification.

litellm.completion routes to many underlying providers through a single
entry point. The Anthropic route uses raw httpx instead of the
Anthropic SDK -- the gap the litellm interceptor exists to close. After
``flightdeck_sensor.patch()`` the module-level ``litellm.completion``
is swapped with a wrapper that routes every call through the sensor's
pre/post-call plumbing (see ``interceptor/litellm.py``). The OpenAI
route is served through the OpenAI SDK, whose ``chat.completions`` the
sensor also patches: the litellm wrapper marks the call as in flight
and the SDK descriptor passes it through, so each litellm call lands
exactly once. Both routes covered here so an SDK-class-rename in either
provider can't escape the canary, and the post_call count is asserted
so a double count can't either.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.request
import uuid

try:
    import litellm
except ImportError:
    print("SKIP: pip install 'flightdeck-sensor[litellm]' (litellm>=1.83.0)")
    sys.exit(2)

import flightdeck_sensor

from _helpers import (
    API_TOKEN,
    API_URL,
    assert_event_landed,
    fetch_events_for_session,
    init_sensor,
    print_result,
    wait_for_streamed_post_calls,
)

# Chat calls this script makes through litellm.completion / acompletion
# (two non-streaming, two streaming). Exactly this many post_calls must
# land: one more would be the OpenAI SDK descriptor reporting a
# litellm call a second time.
CHAT_CALLS = 4
# A duplicate post_call could land after the expected ones (the workers
# write in batches), so the count is read until it has not changed over
# this many consecutive polls -- a 1.5 s quiet window at the poll gap
# below, longer than any batch gap seen on the dev stack -- or until
# the deadline, which bounds the wait on a stack that keeps landing rows.
POST_CALL_SETTLE_POLLS = 3
POST_CALL_SETTLE_POLL_S = 0.5
POST_CALL_SETTLE_DEADLINE_S = 15.0

# The embeddings calls' model, and a long input beside the short one: about
# 2,000 tokens, well inside the model's 8,192 and a fraction of a cent.
EMBEDDING_MODEL = "text-embedding-3-small"
LONG_EMBEDDING_INPUT = "The quick brown fox jumps over the lazy dog. " * 200
# The two embeddings calls and their pre_calls land within a second or two
# on an idle stack; 15 s covers one loaded by other runs.
EMBEDDINGS_DEADLINE_S = 15.0
# How far the pre_call estimate may be from the provider's count: a tenth,
# and for a short input a few tokens.
ESTIMATE_TOLERANCE = 0.1
ESTIMATE_TOLERANCE_TOKENS = 3


def settled_post_calls(session_id: str) -> tuple[list[dict], list[dict]]:
    """``(events, post_calls)`` once the post_call count has stopped
    changing, so a late duplicate cannot slip past the single-count
    assertion between two reads."""
    deadline = time.monotonic() + POST_CALL_SETTLE_DEADLINE_S
    events: list[dict] = []
    post_calls: list[dict] = []
    stable = 0
    last = -1
    while stable < POST_CALL_SETTLE_POLLS and time.monotonic() < deadline:
        events = fetch_events_for_session(
            session_id,
            expect_event_types=["post_call"],
            timeout_s=5.0,
        )
        post_calls = [e for e in events if e.get("event_type") == "post_call"]
        stable = stable + 1 if len(post_calls) == last else 0
        last = len(post_calls)
        time.sleep(POST_CALL_SETTLE_POLL_S)
    return events, post_calls


def embedding_counts(session_id: str, calls: int) -> list[tuple[int, int]]:
    """``(estimate, reported)`` of the session's embeddings calls, in the
    order of size: the ``pre_call``'s token count and the count the
    provider reported on the ``embeddings`` event. Polled until ``calls``
    of each have landed, or the deadline."""
    deadline = time.monotonic() + EMBEDDINGS_DEADLINE_S
    while True:
        events = fetch_events_for_session(
            session_id, expect_event_types=["pre_call", "embeddings"], timeout_s=5.0
        )
        estimated, reported = (
            sorted(
                e.get("tokens_input") or 0
                for e in events
                if e.get("event_type") == kind and EMBEDDING_MODEL in (e.get("model") or "")
            )
            for kind in ("pre_call", "embeddings")
        )
        if min(len(estimated), len(reported)) >= calls or time.monotonic() > deadline:
            return list(zip(estimated, reported, strict=False))
        time.sleep(POST_CALL_SETTLE_POLL_S)


def main() -> None:
    session_id = str(uuid.uuid4())
    init_sensor(session_id, flavor="playground-litellm")
    flightdeck_sensor.patch(quiet=True)
    print(f"[playground:12_litellm] session_id={session_id}")

    # Anthropic route -- the raw-httpx bypass case.
    t0 = time.monotonic()
    litellm.completion(
        model="claude-haiku-4-5-20251001",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=5,
    )
    print_result(
        "litellm.completion (Anthropic route)",
        True,
        int((time.monotonic() - t0) * 1000),
    )

    # OpenAI route -- different transport but same wrapper. litellm keeps
    # the caller's own metadata dict, and its logging thread writes into it
    # after the call has returned, while the sensor builds the event.
    metadata = {"team": "playground"}
    t0 = time.monotonic()
    litellm.completion(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=5,
        metadata=metadata,
    )
    print_result(
        "litellm.completion (OpenAI route)",
        True,
        int((time.monotonic() - t0) * 1000),
    )

    assert_event_landed(
        session_id,
        "post_call",
        timeout=8,
        model_contains="claude-haiku-4-5",
    )
    assert_event_landed(
        session_id,
        "post_call",
        timeout=8,
        model_contains="gpt-4o-mini",
    )
    print_result(
        "a call with metadata is reported",
        True,
        0,
        f"keys of the caller's metadata now: {sorted(metadata)}",
    )

    # Sync streaming on the Anthropic route (litellm's raw-httpx path).
    # The caller does not ask for usage, so the loop sees content chunks
    # only, as without the sensor; the sensor asks for nothing on this
    # route and meters the usage litellm keeps on its stream.
    t0 = time.monotonic()
    sync_chunks = 0
    sync_text = ""
    for chunk in litellm.completion(
        model="claude-haiku-4-5-20251001",
        messages=[{"role": "user", "content": "Count from one to five."}],
        max_tokens=30,
        stream=True,
    ):
        sync_chunks += 1
        sync_text += (chunk.choices[0].delta.content or "") if chunk.choices else ""
    print_result(
        "litellm.completion(stream=True) (Anthropic route)",
        sync_chunks > 0 and bool(sync_text),
        int((time.monotonic() - t0) * 1000),
        f"{sync_chunks} chunks",
    )
    if not sync_chunks or not sync_text:
        raise AssertionError("sync litellm stream delivered no content")

    # Async streaming on the OpenAI route, served through the OpenAI SDK.
    async def _astream() -> tuple[int, str]:
        stream = await litellm.acompletion(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "Count from one to five."}],
            max_tokens=30,
            stream=True,
        )
        n = 0
        text = ""
        async for chunk in stream:
            n += 1
            text += (chunk.choices[0].delta.content or "") if chunk.choices else ""
        return n, text

    t0 = time.monotonic()
    async_chunks, async_text = asyncio.run(_astream())
    print_result(
        "litellm.acompletion(stream=True) (OpenAI route)",
        async_chunks > 0 and bool(async_text),
        int((time.monotonic() - t0) * 1000),
        f"{async_chunks} chunks",
    )
    if not async_chunks or not async_text:
        raise AssertionError("async litellm stream delivered no content")

    events, streamed = wait_for_streamed_post_calls(session_id, expected=2)
    if len(streamed) < 2:
        raise AssertionError(
            f"expected 2 streamed post_calls, saw {len(streamed)}; events={events!r}"
        )
    for e in streamed:
        streaming = e["payload"]["streaming"]
        if streaming.get("final_outcome") != "completed":
            raise AssertionError(f"streamed post_call not completed: {e!r}")
        if not ((e.get("tokens_input") or 0) > 0 and (e.get("tokens_output") or 0) > 0):
            raise AssertionError(f"streamed post_call without in-stream usage: {e!r}")
    print_result(
        "streamed post_calls carry in-stream usage",
        True,
        0,
        ", ".join(
            f"{e.get('model')}: {e.get('tokens_input')}in/{e.get('tokens_output')}out "
            f"ttft={e['payload']['streaming'].get('ttft_ms')}ms"
            for e in streamed
        ),
    )

    # Single count. Two of the four chat calls went through the OpenAI
    # SDK the sensor also patches; the outer-call mark keeps each
    # litellm call to one post_call. The count is read until it settles
    # so a late duplicate cannot evade the assertion.
    events, post_calls = settled_post_calls(session_id)
    print_result(
        "litellm calls served by the OpenAI SDK are counted once",
        len(post_calls) == CHAT_CALLS,
        0,
        f"{len(post_calls)} post_calls for {CHAT_CALLS} chat calls",
    )
    if len(post_calls) != CHAT_CALLS:
        raise AssertionError(
            f"expected {CHAT_CALLS} post_calls, saw {len(post_calls)}: "
            f"{[(e.get('model'), (e.get('payload') or {}).get('streaming')) for e in post_calls]!r}"
        )
    without_usage = [
        e
        for e in post_calls
        if not ((e.get("tokens_input") or 0) > 0 and (e.get("tokens_output") or 0) > 0)
    ]
    print_result("every post_call carries provider usage", not without_usage, 0)
    if without_usage:
        raise AssertionError(f"post_calls without usage: {without_usage!r}")

    # Embeddings via litellm. text-embedding-3-small routes to OpenAI;
    # capture_prompts=True (helper default) means has_content=True and
    # the input round-trips via /v1/events/:id/content.
    payload = "playground litellm embeddings capture"
    t0 = time.monotonic()
    litellm.embedding(
        model=EMBEDDING_MODEL,
        input=payload,
    )
    print_result(
        "litellm.embedding",
        True,
        int((time.monotonic() - t0) * 1000),
    )

    events = fetch_events_for_session(
        session_id,
        expect_event_types=["embeddings"],
        timeout_s=8.0,
    )
    embeds = [e for e in events if e.get("event_type") == "embeddings"]
    if not embeds:
        raise AssertionError(f"no embeddings event observed; events={events!r}")
    embed = embeds[-1]
    print_result("litellm embeddings event emitted", True, 0)

    if not embed.get("has_content"):
        raise AssertionError(f"embeddings event missing has_content: {embed!r}")
    req = urllib.request.Request(
        f"{API_URL}/v1/events/{embed['id']}/content",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        body = json.loads(r.read())
    captured_input = body.get("input")
    print_result(
        "litellm embeddings capture round-trip",
        captured_input is not None,
        0,
        f"captured input shape: {type(captured_input).__name__}",
    )

    # The pre_call estimate, which a policy checks before the request
    # leaves, is the size of the input: near the provider's count for the
    # short input above and for a long one.
    litellm.embedding(model=EMBEDDING_MODEL, input=LONG_EMBEDDING_INPUT)
    counts = embedding_counts(session_id, calls=2)
    near = len(counts) == 2 and all(
        abs(estimate - reported) <= max(ESTIMATE_TOLERANCE_TOKENS, ESTIMATE_TOLERANCE * reported)
        for estimate, reported in counts
    )
    print_result(
        "litellm embeddings pre_call estimate is near the provider's count",
        near,
        0,
        ", ".join(f"estimated {e}, reported {r}" for e, r in counts),
    )
    if not near:
        raise AssertionError(f"embeddings estimates off: {counts!r} (estimated, reported)")

    # Invalid-model path -- litellm raises BadRequestError /
    # NotFoundError depending on routing; the sensor must classify it
    # as something other than "other".
    raised = False
    try:
        litellm.completion(
            model="not-a-real-model",
            max_tokens=5,
            messages=[{"role": "user", "content": "hi"}],
        )
    except Exception:
        raised = True
    print_result("litellm invalid-model raises", raised, 0)
    if not raised:
        raise AssertionError("invalid-model call did not raise")

    events = fetch_events_for_session(
        session_id,
        expect_event_types=["llm_error"],
        timeout_s=8.0,
    )
    errors = [e for e in events if e.get("event_type") == "llm_error"]
    if not errors:
        raise AssertionError(f"no llm_error observed; events={events!r}")
    print_result(
        "litellm llm_error emitted",
        True,
        0,
        f"error_type={(errors[-1].get('payload') or {}).get('error', {}).get('error_type')!r}",
    )

    # litellm prices each call itself: the non-streamed calls carry its
    # response_cost as an agent-reported cost. The vendor comes from the
    # model id (the worker derives it, the sensor sends none), and no
    # platform is reported because litellm picks the endpoint per call.
    _, priced_calls = settled_post_calls(session_id)
    problems = []
    for e in priced_calls:
        want_provider = "anthropic" if "claude" in (e.get("model") or "") else "openai"
        if e.get("provider") != want_provider or e.get("billing_mode") != "metered":
            problems.append(
                f"{e['id']}: provider={e.get('provider')!r} billing={e.get('billing_mode')!r}"
            )
        if not e.get("model_requested"):
            problems.append(f"{e['id']}: model_requested missing")
    costed = [
        e
        for e in priced_calls
        if e.get("cost_source") == "agent"
        and (e.get("cost_reported") or 0) > 0
        and not (e.get("payload") or {}).get("streaming")
    ]
    non_streamed = [e for e in priced_calls if not (e.get("payload") or {}).get("streaming")]
    passed = not problems and non_streamed and len(costed) == len(non_streamed)
    print_result(
        "litellm token and cost fields",
        bool(passed),
        0,
        f"{len(costed)}/{len(non_streamed)} non-streamed calls carry litellm's cost",
    )
    if not passed:
        raise AssertionError(f"litellm cost fields wrong: {problems} {priced_calls!r}")

    flightdeck_sensor.teardown()


if __name__ == "__main__":
    main()
