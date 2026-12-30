"""Newly metered call paths, each landing exactly one post_call:
OpenAI ``client.beta.chat.completions.parse()``, an async streaming view
closed with its stream parsed but never read, and litellm's
``text_completion`` / ``atext_completion`` and ``responses`` /
``aresponses`` on every route kind -- one litellm serves through the
OpenAI SDK, its own httpx routes (Anthropic, the native Responses API),
and a Responses call it bridges through its own ``completion``. A
streamed Responses call left before its terminal event must still store
a Responses object (the ``response.created`` snapshot) as its content.

The sensor patches the OpenAI SDK and litellm together, and litellm
calls both underneath (``text_completion`` reaches the OpenAI SDK through
``completion``; ``responses`` on Anthropic bridges through
``litellm.completion``), so a double count would show as an extra
post_call: the script waits until the post_call count stops changing and
asserts it equals the number of calls made.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.error
import urllib.request
import uuid

try:
    import litellm
    import openai
    from pydantic import BaseModel
except ImportError:
    print("SKIP: pip install 'flightdeck-sensor[litellm]' openai to run this example")
    sys.exit(2)

import flightdeck_sensor

from _helpers import (
    API_TOKEN,
    API_URL,
    fetch_events_for_session,
    init_sensor,
    print_result,
    require_env,
)

OPENAI_MODEL = "gpt-4o-mini"
ANTHROPIC_MODEL = "anthropic/claude-haiku-4-5-20251001"
# A model OpenAI does not serve: the request is refused with a 404 before
# any token is billed, so a call naming it with ``fallbacks`` is answered
# by the fallback.
MISSING_OPENAI_MODEL = "openai/gpt-4o-mini-flightdeck-missing"
# Output caps: tiny calls. 16 is the Responses API's minimum
# max_output_tokens; 40 leaves room for the structured-output JSON.
MAX_TOKENS = 8
RESPONSES_MAX_OUTPUT_TOKENS = 16
PARSE_MAX_TOKENS = 40
PROMPT = "Say hi in one word."
# The input of the captured Responses call, looked up in its stored content.
CAPTURED_INPUT = "Reply with the single word: flightdeck-route-check"
# The early-exit Responses stream: its instructions, looked up in its
# stored content, and how many events it reads before leaving (past
# ``response.created`` and ``response.in_progress``, short of the end).
EARLY_EXIT_INSTRUCTIONS = "Answer in one word."
EARLY_EXIT_EVENTS = 3
# A duplicate post_call could land after the expected ones (the workers
# write in batches), so the count is read until it has not changed over
# this many consecutive polls -- a 1.5 s quiet window at the poll gap
# below, longer than any batch gap seen on the dev stack -- or until the
# deadline, which bounds the wait on a stack that keeps landing rows.
POST_CALL_SETTLE_POLLS = 3
POST_CALL_SETTLE_POLL_S = 0.5
POST_CALL_SETTLE_DEADLINE_S = 20.0


class CityAnswer(BaseModel):
    city: str


def settled_post_calls(session_id: str) -> list[dict]:
    """The session's post_calls, once their count has stopped changing.
    Their order is not used: each call's post_call is found by its id
    (see ``CallLog``)."""
    deadline = time.monotonic() + POST_CALL_SETTLE_DEADLINE_S
    post_calls: list[dict] = []
    stable, last = 0, -1
    while stable < POST_CALL_SETTLE_POLLS and time.monotonic() < deadline:
        events = fetch_events_for_session(
            session_id, expect_event_types=["post_call"], timeout_s=5.0
        )
        post_calls = [e for e in events if e.get("event_type") == "post_call"]
        stable = stable + 1 if len(post_calls) == last else 0
        last = len(post_calls)
        time.sleep(POST_CALL_SETTLE_POLL_S)
    return post_calls


class CallLog:
    """Each call's label and the id of the post_call it emitted.

    The sensor mints every event's id itself (``payload.id``, which the
    worker stores as the ``events`` row id) and, as it emits a post_call,
    records that id as the session's current call event id. The calls
    here run one after another and each settles before it returns, so
    the id read right after a call is that call's post_call. Pairing by
    id, not by ``occurred_at``, keeps the check independent of the wall
    clock, which the sensor stamps ``timestamp`` from and which can step
    backwards (WSL time sync has moved it by seconds mid-run).
    """

    def __init__(self) -> None:
        self.labels: list[str] = []
        self.event_ids: list[str | None] = []

    def record(self, label: str) -> None:
        session = flightdeck_sensor._session
        event_id = session.get_current_call_event_id() if session else None
        if event_id is not None and event_id in self.event_ids:
            raise AssertionError(f"{label}: emitted no post_call of its own")
        self.labels.append(label)
        self.event_ids.append(event_id)

    def record_unreported(self, label: str) -> None:
        """A call whose post_call the sensor emits only as the next call
        begins: it has no id yet, and ``pair`` gives it the one post_call
        no other call claims. At most one call per run."""
        self.labels.append(label)
        self.event_ids.append(None)

    def pair(self, post_calls: list[dict]) -> list[dict | None]:
        """Each call's post_call, in call order; None for a call whose
        post_call is not among ``post_calls``."""
        by_id = {e.get("id"): e for e in post_calls}
        unclaimed = [e for e in post_calls if e.get("id") not in self.event_ids]
        spare = unclaimed[0] if len(unclaimed) == 1 else None
        return [spare if i is None else by_id.get(i) for i in self.event_ids]


def event_content(event_id: str) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def timed(label: str, fn, detail=lambda result: "") -> object:
    t0 = time.monotonic()
    result = fn()
    print_result(label, True, int((time.monotonic() - t0) * 1000), detail(result))
    return result


def main() -> None:
    require_env("OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    litellm.suppress_debug_info = True
    session_id = str(uuid.uuid4())
    init_sensor(session_id, flavor="playground-parse-and-litellm-routes")
    flightdeck_sensor.patch(quiet=True)  # the OpenAI SDK and litellm, both live
    print(f"[playground:30_parse_and_litellm_routes] session_id={session_id}")
    calls = CallLog()
    labels = calls.labels

    # 1. Structured output on the SDK's beta resource.
    parsed = timed(
        "OpenAI().beta.chat.completions.parse",
        lambda: openai.OpenAI().beta.chat.completions.parse(
            model=OPENAI_MODEL,
            max_tokens=PARSE_MAX_TOKENS,
            messages=[{"role": "user", "content": "Capital of France? Answer as JSON."}],
            response_format=CityAnswer,
        ),
        lambda r: f"parsed={r.choices[0].message.parsed!r}",
    )
    if parsed.choices[0].message.parsed is None:
        raise AssertionError("beta.chat.completions.parse returned no parsed object")
    calls.record("beta parse")

    # 2. An async streaming view left with its stream parsed, never read.
    async def _unread_view() -> None:
        client = openai.AsyncOpenAI()
        try:
            async with client.chat.completions.with_streaming_response.create(
                model=OPENAI_MODEL,
                max_tokens=MAX_TOKENS,
                messages=[{"role": "user", "content": PROMPT}],
                stream=True,
            ) as response:
                await response.parse()
        finally:
            # Closed while its loop is alive (01_direct_anthropic.py says why).
            await client.close()

    timed(
        "AsyncOpenAI streaming view, stream never read",
        lambda: asyncio.run(_unread_view()),
    )
    calls.record("unread view")

    # 3-6. litellm text_completion: through the OpenAI SDK and on
    # litellm's own Anthropic route, plain, streamed and async.
    timed(
        "litellm.text_completion (OpenAI, through the SDK)",
        lambda: litellm.text_completion(model=OPENAI_MODEL, prompt=PROMPT, max_tokens=MAX_TOKENS),
        lambda r: f"text={r.choices[0].text!r}",
    )
    calls.record("text_completion openai")
    timed(
        "litellm.text_completion(stream=True) (OpenAI)",
        lambda: "".join(
            c.choices[0].text or ""
            for c in litellm.text_completion(
                model=OPENAI_MODEL, prompt=PROMPT, max_tokens=MAX_TOKENS, stream=True
            )
        ),
        lambda text: f"text={text!r}",
    )
    calls.record("text_completion openai stream")
    timed(
        "litellm.text_completion (Anthropic, litellm httpx)",
        lambda: litellm.text_completion(
            model=ANTHROPIC_MODEL, prompt=PROMPT, max_tokens=MAX_TOKENS
        ),
        lambda r: f"text={r.choices[0].text!r}",
    )
    calls.record("text_completion anthropic")
    timed(
        "litellm.atext_completion (Anthropic)",
        lambda: asyncio.run(
            litellm.atext_completion(model=ANTHROPIC_MODEL, prompt=PROMPT, max_tokens=MAX_TOKENS)
        ),
        lambda r: f"text={r.choices[0].text!r}",
    )
    calls.record("atext_completion anthropic")

    # 7-10. litellm responses: native (OpenAI), streamed async, streamed
    # and left early, and bridged through litellm.completion (Anthropic).
    native = timed(
        "litellm.responses (OpenAI, native)",
        lambda: litellm.responses(
            model=OPENAI_MODEL,
            input=CAPTURED_INPUT,
            max_output_tokens=RESPONSES_MAX_OUTPUT_TOKENS,
        ),
        lambda r: f"usage={r.usage.input_tokens}/{r.usage.output_tokens}",
    )
    calls.record("responses openai")

    async def _aresponses_stream() -> list[str]:
        stream = await litellm.aresponses(
            model=OPENAI_MODEL,
            input=PROMPT,
            max_output_tokens=RESPONSES_MAX_OUTPUT_TOKENS,
            stream=True,
        )
        return [getattr(event, "type", "?") async for event in stream]

    kinds = timed(
        "litellm.aresponses(stream=True) (OpenAI)",
        lambda: asyncio.run(_aresponses_stream()),
        lambda k: f"last event={k[-1] if k else None}",
    )
    if "response.completed" not in kinds:
        raise AssertionError(f"aresponses stream ended without response.completed: {kinds!r}")
    calls.record("aresponses openai stream")

    # 9. A streamed Responses call the caller leaves before its terminal
    # event: the post_call is aborted and the stored response is the
    # ``response.created`` snapshot, still a Responses object. The sensor
    # reports it when the stream closes. A litellm whose stream has no
    # ``close()`` (1.83 has none) leaves only letting go of the stream,
    # which the sensor reports as the next call begins.
    can_close = False

    def _responses_left_early() -> list[str]:
        nonlocal can_close
        stream = litellm.responses(
            model=OPENAI_MODEL,
            instructions=EARLY_EXIT_INSTRUCTIONS,
            input=PROMPT,
            max_output_tokens=RESPONSES_MAX_OUTPUT_TOKENS,
            stream=True,
        )
        can_close = hasattr(stream, "close")
        read: list[str] = []
        try:
            for event in stream:
                # The event type as litellm gives it: a str enum, which
                # equals its value while str() of it names the member.
                read.append(getattr(event, "type", "?"))
                if len(read) >= EARLY_EXIT_EVENTS:
                    break
        finally:
            if can_close:
                stream.close()
        return read

    early_kinds = timed(
        "litellm.responses(stream=True) left early (OpenAI)",
        _responses_left_early,
        lambda k: f"{len(k)} events read",
    )
    if "response.completed" in early_kinds:
        raise AssertionError(f"the early-exit stream reached its end: {early_kinds!r}")
    if can_close:
        calls.record("responses openai left early")
    else:
        calls.record_unreported("responses openai left early")
    timed(
        "litellm.responses (Anthropic, bridged)",
        lambda: litellm.responses(
            model=ANTHROPIC_MODEL,
            input=PROMPT,
            max_output_tokens=RESPONSES_MAX_OUTPUT_TOKENS,
        ),
        lambda r: f"usage={r.usage.input_tokens}/{r.usage.output_tokens}",
    )
    calls.record("responses anthropic bridged")

    # 11. A call with fallbacks whose model does not exist: litellm's
    # fallback loop retries it on the fallback, through the patched
    # litellm.acompletion; one post_call, naming the model that answered.
    timed(
        "litellm.completion(fallbacks=...) (missing model, fallback answers)",
        lambda: litellm.completion(
            model=MISSING_OPENAI_MODEL,
            fallbacks=[OPENAI_MODEL],
            messages=[{"role": "user", "content": PROMPT}],
            max_tokens=MAX_TOKENS,
        ),
        lambda r: f"answered by {r.model}",
    )
    calls.record("completion fallback")

    flightdeck_sensor.teardown()

    # ---- what landed -------------------------------------------------------
    post_calls = settled_post_calls(session_id)
    count_ok = len(post_calls) == len(labels)
    print_result(
        "one post_call per call",
        count_ok,
        0,
        f"{len(post_calls)} post_calls for {len(labels)} calls",
    )
    if not count_ok:
        raise AssertionError(f"expected {len(labels)} post_calls, got {len(post_calls)}")

    paired = calls.pair(post_calls)
    missing = [label for label, e in zip(labels, paired, strict=True) if e is None]
    print_result(
        "each call's post_call found by its id",
        not missing,
        0,
        f"missing={missing}" if missing else "",
    )
    if missing:
        raise AssertionError(f"no post_call with the id these calls emitted: {missing}")

    for label, event in zip(labels, paired, strict=True):
        streaming = (event.get("payload") or {}).get("streaming")
        tokens = (event.get("tokens_input"), event.get("tokens_output"))
        detail = f"model={event.get('model')} tokens={tokens[0]}/{tokens[1]}"
        if streaming:
            detail += (
                f" streaming={streaming.get('final_outcome')}/{streaming.get('chunk_count')} chunks"
            )
        if label == "completion fallback":
            detail += (
                f" requested={event.get('model_requested')} served={event.get('model_served')}"
            )
            ok = (
                (tokens[0] or 0) > 0
                and (tokens[1] or 0) > 0
                and event.get("model_requested") == MISSING_OPENAI_MODEL
                and str(event.get("model_served") or "").startswith(OPENAI_MODEL)
            )
        elif label == "responses openai left early":
            ok = (
                streaming is not None
                and streaming.get("final_outcome") == "aborted"
                and (tokens[0] or 0) > 0
            )
        elif label == "unread view":
            ok = (
                streaming is not None
                and streaming.get("final_outcome") == "aborted"
                and streaming.get("chunk_count") == 0
                and (tokens[0] or 0) > 0
                and tokens[1] == 0
            )
        else:
            ok = (tokens[0] or 0) > 0 and (tokens[1] or 0) > 0
            if label.endswith("stream"):
                ok = ok and streaming is not None and streaming.get("final_outcome") == "completed"
        print_result(f"post_call: {label}", ok, 0, detail)
        if not ok:
            raise AssertionError(f"{label}: unexpected post_call {event!r}")

    # Content capture (on in the playground) stores the Responses input.
    native_event = paired[labels.index("responses openai")]
    status, content = event_content(native_event["id"])
    stored_input = content.get("input")
    content_ok = status == 200 and stored_input == CAPTURED_INPUT
    print_result(
        "responses content stored",
        content_ok,
        0,
        f"status={status} input={stored_input!r}",
    )
    if not content_ok:
        raise AssertionError(f"content of the native responses call: {status} {content!r}")
    # The early-exit call stores the in-progress snapshot, which the
    # dashboard recognises as a Responses call by its ``object``.
    early_event = paired[labels.index("responses openai left early")]
    status, content = event_content(early_event["id"])
    stored = content.get("response") or {}
    early_ok = (
        status == 200
        and stored.get("object") == "response"
        and stored.get("status") == "in_progress"
        and content.get("system_prompt") == EARLY_EXIT_INSTRUCTIONS
    )
    print_result(
        "early-exit responses content stored",
        early_ok,
        0,
        f"status={status} object={stored.get('object')!r} response status={stored.get('status')!r}",
    )
    if not early_ok:
        raise AssertionError(f"content of the early-exit responses call: {status} {content!r}")
    print(
        f"[playground:30_parse_and_litellm_routes] native responses id={native.id} "
        f"event_id={native_event['id']}"
    )


if __name__ == "__main__":
    main()
