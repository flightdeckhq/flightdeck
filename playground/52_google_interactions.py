"""google-genai Interactions API -- the sensor's patch of
``client.interactions.create`` on the real Gemini API and the dev stack.

One session on ``gemini-3.1-flash-lite``: a plain call with a system
instruction, a streamed one, the async pair, a streamed call left early,
the raw view, a second turn that names ``previous_interaction_id``, a
function call answered in a second request, a Google Search call, a URL
context call, an ``input`` given as one content object, a model that does
not exist, a policy block, and three background runs: one read to its end,
one cancelled, one still running when the session ends. Checked through the
API: one ``pre_call`` per request and one outcome each; every
``post_call``'s tokens, status and model against the interaction the SDK
returned, and input plus output equal to Google's own ``total_tokens`` (the
tokens of a tool Google runs, the page the URL context tool reads, are
input); a ``tool_call`` per call step; the stored content as the request
sent; the failed call as an ``llm_error`` of type ``not_found``; the
background run read to its end with its tokens, the other two on the
estimate: Google counts nothing for the cancelled one, and nobody reads
what it counts for the last. A key with no quota for Google Search has that
call refused (429), which is then checked as an ``llm_error`` of its own.

A Deep Research agent is not run: it costs dollars and takes minutes. The
``agent=`` path is covered by the sensor's unit tests and the integration
test ``test_sensor_google_interactions.py``.

Exits 2 (SKIP) without ``GEMINI_API_KEY`` (or ``GOOGLE_API_KEY``) or
without google-genai 2.9 or later. Live spend: a dozen short calls and one
Google Search query, under two cents, the background runs included.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import time
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

try:
    from google import genai
    from google.genai import types
except ImportError:
    print("SKIP: pip install google-genai to run this example")
    sys.exit(2)
if importlib.util.find_spec("google.genai._gaos") is None:
    print("SKIP: the Interactions API needs google-genai 2.9 or later")
    sys.exit(2)

if TYPE_CHECKING:
    from collections.abc import Callable

import flightdeck_sensor
from flightdeck_sensor import BudgetExceededError, Provider
from flightdeck_sensor.core.policy import PolicyCache

from _helpers import (
    FAILURE_DETAIL_CHARS,
    GEMINI_API_PLATFORM,
    MS_PER_S,
    assert_token_cost_fields,
    events_landed,
    fetch_event_content,
    init_sensor,
    print_result,
    wait_for_dev_stack,
)

FLAVOR = "playground-google-interactions"
MODEL = "gemini-3.1-flash-lite"
NO_SUCH_MODEL = "gemini-no-such-model"
# The HTTP status of a model that does not exist, and of a call over its
# quota: Google Search has a quota of its own, which a key can lack.
NOT_FOUND = 404
OUT_OF_QUOTA = 429
SYSTEM = "Answer in at most five words."
# Enough for a sentence; the calls stay cheap.
MAX_TOKENS = 200
# Attempts per request: a busy model answers a single 503, and the SDK's
# own retry gets past it. The sensor counts the request, not its attempts.
CALL_ATTEMPTS = 3
# The API now and then accepts a request and never answers it. The calls
# here answer within ten seconds, so one that has not in twenty is asked
# again, which the SDK does not do itself: a call of its own, whose first
# attempt is checked as an llm_error. Three such calls still fit run_all.py's
# 180 s budget.
TIMEOUT_S = 20
# The sensor's estimate of a request.
CHARS_PER_TOKEN = 4
# A short, stable page for the URL context tool to read.
PAGE = "https://example.com/"
WEATHER_TOOL = {
    "type": "function",
    "name": "get_weather",
    "description": "The current weather in a city.",
    "parameters": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}
# A background run: how often its result is asked for, and for how long at
# most.
POLL_S = 1
RUN_LIMIT_S = 60
# The states of a run that has not finished.
RUNNING = ("in_progress", "queued")
# Takes the model a few seconds, long enough for Google's whole-second times.
TASK = "Write a 600 word story about a lighthouse."
# Takes the model several seconds, so it is still running a moment later.
LONG_TASK = "Write a 3000 word essay on rivers."
# The steps that are calls of the tools used here.
CALL_STEPS = ("function_call", "google_search_call", "url_context_call")


def _check(label: str, ok: bool, detail: Any = "") -> None:
    print_result(label, ok, 0, "" if ok else str(detail)[:FAILURE_DETAIL_CHARS])
    if not ok:
        raise AssertionError(f"{label}: {detail}")


def _ran(label: str, ok: bool, t0: float, detail: Any = "") -> None:
    """A call's result line, with how long it took; a FAIL fails the run."""
    print_result(label, ok, int((time.monotonic() - t0) * MS_PER_S), str(detail))
    if not ok:
        raise AssertionError(f"{label}: {detail}")


class _OverloadedError(Exception):
    """A stream that ended in an ``error`` event because the model is busy,
    which the SDK neither raises nor retries. ``error_type`` is what the
    sensor reports for it."""

    def __init__(self, error_type: str) -> None:
        super().__init__(f"the model is overloaded ({error_type})")
        self.error_type = error_type


def _final(events: list[Any]) -> Any:
    """The interaction a stream's last event completed."""
    last = events[-1]
    if last.event_type == "error" and last.error.code == "service_unavailable":
        raise _OverloadedError("overloaded" if len(events) == 1 else "stream_error")
    if last.event_type != "interaction.completed":
        raise AssertionError(f"the stream ended with {last}")
    return last.interaction


def _calls_in(interaction: Any) -> list[str]:
    """The tools an answer's steps call, as the sensor names them."""
    steps = [s for s in interaction.steps or [] if s.type in CALL_STEPS]
    return [s.name if s.type == "function_call" else s.type for s in steps]


def main() -> None:
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        print("SKIP: this script requires GEMINI_API_KEY (or GOOGLE_API_KEY)", file=sys.stderr)
        sys.exit(2)
    wait_for_dev_stack()
    session_id = str(uuid.uuid4())
    init_sensor(session_id, flavor=FLAVOR)
    flightdeck_sensor.patch(providers=[Provider.GOOGLE_GENAI], quiet=True)
    print(f"[playground:52_google_interactions] session_id={session_id}")

    def client_with(attempts: int) -> genai.Client:
        return genai.Client(
            http_options=types.HttpOptions(
                timeout=TIMEOUT_S * MS_PER_S,
                retry_options=types.HttpRetryOptions(attempts=attempts),
            )
        )

    client = client_with(CALL_ATTEMPTS)
    options: dict[str, Any] = {
        "model": MODEL,
        "system_instruction": SYSTEM,
        "generation_config": {"max_output_tokens": MAX_TOKENS},
    }
    # Every interaction the API answered with, in the order asked.
    answers: list[Any] = []
    # The error type and model of each request it refused or never answered.
    refused: list[tuple[str, str]] = []

    def ask(send: Callable[[], Any]) -> Any:
        """What ``send`` returns, asked again when the API never answers or
        a stream says the model is busy."""
        for _ in range(CALL_ATTEMPTS):
            try:
                return send()
            except _OverloadedError as exc:
                print(f"  note: {exc}; asking again")
                refused.append((exc.error_type, MODEL))
            except Exception as exc:
                if type(exc).__name__ != "APITimeoutError":
                    raise
                print(f"  note: no answer in {TIMEOUT_S} s; asking again")
                refused.append(("timeout", MODEL))
        raise AssertionError("the Gemini API did not answer")

    def create(**call: Any) -> Any:
        return ask(lambda: client.interactions.create(**{**options, **call}))

    async def _async_whole() -> Any:
        return await client.aio.interactions.create(input="Name a colour.", **options)

    async def _async_stream() -> Any:
        stream = await client.aio.interactions.create(input="Name a fruit.", stream=True, **options)
        return _final([event async for event in stream])

    try:
        t0 = time.monotonic()
        hi = create(input="Say hi. My name is Ada.")
        answers.append(hi)
        _ran("interactions.create", hi.status == "completed", t0, repr(hi.output_text))

        t0 = time.monotonic()
        counted = ask(
            lambda: _final(
                list(client.interactions.create(input="Count to three.", stream=True, **options))
            )
        )
        answers.append(counted)
        _ran("interactions.create(stream=True)", counted.status == "completed", t0)

        t0 = time.monotonic()
        whole = ask(lambda: asyncio.run(_async_whole()))
        streamed = ask(lambda: asyncio.run(_async_stream()))
        answers += [whole, streamed]
        _ran(
            "aio.interactions.create, whole and streamed",
            whole.status == streamed.status == "completed",
            t0,
        )

        t0 = time.monotonic()
        with create(input="Count to fifty.", stream=True) as left:
            left_id = next(left).interaction.id
        _ran("a stream left at its first event", bool(left_id), t0)

        t0 = time.monotonic()
        raw = ask(
            lambda: client.interactions.with_raw_response.create(input="Name a metal.", **options)
        )
        answers.append(raw.parse())
        _ran("with_raw_response", answers[-1].status == "completed", t0)

        t0 = time.monotonic()
        name = create(input="What is my name?", previous_interaction_id=hi.id)
        answers.append(name)
        _ran("a second turn", "ada" in (name.output_text or "").lower(), t0, name.output_text)

        t0 = time.monotonic()
        asked = create(input="What is the weather in Paris? Use the tool.", tools=[WEATHER_TOOL])
        answers.append(asked)
        calls = [s for s in asked.steps if s.type == "function_call"]
        _ran("a function call", asked.status == "requires_action" and bool(calls), t0, calls)
        t0 = time.monotonic()
        told = create(
            input=[
                {
                    "type": "function_result",
                    "call_id": call.id,
                    "name": call.name,
                    "result": "sunny, 21 C",
                }
                for call in calls
            ],
            previous_interaction_id=asked.id,
            tools=[WEATHER_TOOL],
        )
        answers.append(told)
        _ran("its result", told.status == "completed", t0, repr(told.output_text))

        t0 = time.monotonic()
        try:
            # One attempt: a refusal for want of quota asks for 30 s before
            # the next, which the SDK would wait.
            one_attempt = client_with(1)
            searched = ask(
                lambda: one_attempt.interactions.create(
                    input="Search the web: who won the 2022 football World Cup?",
                    tools=[{"type": "google_search"}],
                    **options,
                )
            )
            answers.append(searched)
            _ran("google_search", searched.status == "completed", t0, _calls_in(searched))
        except Exception as exc:
            if getattr(exc, "status_code", None) != OUT_OF_QUOTA:
                raise
            print("  note: this key has no quota for Google Search; its refusal is checked")
            refused.append(("rate_limit", MODEL))

        t0 = time.monotonic()
        read = create(
            input=f"What is the title of the page at {PAGE}?",
            tools=[{"type": "url_context"}],
        )
        answers.append(read)
        usage = read.usage
        _ran(
            "url_context",
            "url_context_call" in _calls_in(read),
            t0,
            f"input={usage.total_input_tokens} tool_use={usage.total_tool_use_tokens}"
            f" output={usage.total_output_tokens} thoughts={usage.total_thought_tokens}"
            f" total={usage.total_tokens}",
        )

        t0 = time.monotonic()
        one = create(input={"type": "text", "text": "Name a tree."})
        answers.append(one)
        _ran("input as one object", one.status == "completed", t0, repr(one.output_text))

        t0 = time.monotonic()
        try:
            create(model=NO_SUCH_MODEL, input="hi")
            status = None
        except Exception as exc:
            status = getattr(exc, "status_code", None)
        refused.append(("not_found", NO_SUCH_MODEL))
        _ran("a model that does not exist", status == NOT_FOUND, t0, status)

        # A policy block: the next call raises before any request. A
        # one-token budget stands in for a server policy (08_enforcement.py
        # drives a real one), with the identity the server's would carry.
        session = flightdeck_sensor._session
        assert session is not None
        policy = session.policy
        blocking = PolicyCache(token_limit=1, block_at_pct=1)
        blocking.policy_id = str(uuid.uuid4())
        blocking.matched_policy_scope = f"flavor:{FLAVOR}"
        session.policy = blocking
        t0 = time.monotonic()
        try:
            create(input="never sent")
            blocked = False
        except BudgetExceededError:
            blocked = True
        finally:
            session.policy = policy
        _ran("policy BLOCK raises BudgetExceededError", blocked, t0)

        t0 = time.monotonic()
        # A longer answer than the other calls': neither instruction nor cap.
        unbounded = {"model": MODEL, "background": True}
        accepted = ask(lambda: client.interactions.create(input=TASK, **unbounded))
        run = accepted
        while run.status in RUNNING and time.monotonic() - t0 < RUN_LIMIT_S:
            time.sleep(POLL_S)
            run = ask(lambda: client.interactions.get(accepted.id))
        answers.append(run)
        _ran(
            "a background run read to its end",
            (accepted.status, run.status) == ("in_progress", "completed"),
            t0,
            f"accepted {accepted.created}, last {run.status} at {run.updated},"
            f" total tokens {getattr(run.usage, 'total_tokens', None)}",
        )

        t0 = time.monotonic()
        to_cancel = ask(lambda: client.interactions.create(input=LONG_TASK, **unbounded))
        cancelled = ask(lambda: client.interactions.cancel(to_cancel.id))
        _ran(
            "a background run cancelled",
            cancelled.status == "cancelled",
            t0,
            f"usage {cancelled.usage}, updated {cancelled.updated}",
        )

        t0 = time.monotonic()
        unread = ask(lambda: client.interactions.create(input=LONG_TASK, **unbounded))
        _ran("a background run nobody reads", unread.status == "in_progress", t0)
    finally:
        flightdeck_sensor.teardown()

    # The answered interactions, the stream left early, and the two
    # background runs without a result.
    billed = len(answers) + 3
    events_landed(session_id, "session_end", 1)
    post_calls = events_landed(session_id, "post_call", billed)
    failed = events_landed(session_id, "llm_error", len(refused))
    blocks = events_landed(session_id, "policy_block", 1)
    pre_calls = events_landed(session_id, "pre_call", billed + len(refused) + 1)
    _check(
        f"{billed} requests answered, {len(refused)} refused, one blocked: a pre_call and an"
        " outcome each",
        (len(post_calls), len(failed), len(blocks), len(pre_calls))
        == (billed, len(refused), 1, billed + len(refused) + 1),
        (len(post_calls), len(failed), len(blocks), len(pre_calls)),
    )
    assert_token_cost_fields(session_id, provider="google", platform=GEMINI_API_PLATFORM)
    contents = {p["id"]: fetch_event_content(p["id"]) for p in post_calls}
    by_id = {(contents[p["id"]]["response"] or {}).get("id"): p for p in post_calls}
    others = {left_id, cancelled.id, unread.id}
    _check("each interaction's post_call", set(by_id) == {a.id for a in answers} | others, by_id)
    wrong = []
    for answer in answers:
        event, counts = by_id[answer.id], answer.usage
        output = (counts.total_output_tokens or 0) + (counts.total_thought_tokens or 0)
        seen = (
            event["tokens_input"] + event["tokens_output"],
            event["tokens_output"],
            event.get("tokens_reasoning") or 0,
            (event.get("payload") or {}).get("stop_reason"),
            event["model_requested"],
        )
        thoughts = counts.total_thought_tokens or 0
        if seen != (counts.total_tokens, output, thoughts, answer.status, MODEL):
            wrong.append((answer.id, seen, counts, answer.status))
    _check("tokens are Google's total, and the status is the stop reason", not wrong, wrong)
    without_result = [
        (
            event["payload"]["stop_reason"],
            event["tokens_input"],
            event["tokens_output"],
            event.get("latency_ms"),
        )
        for event in (by_id[cancelled.id], by_id[unread.id])
    ]
    estimate = len(LONG_TASK) // CHARS_PER_TOKEN
    _check(
        "the runs cancelled and unread are on the estimate, with their last status",
        without_result == [("cancelled", estimate, 0, None), ("in_progress", estimate, 0, None)],
        without_result,
    )
    took = datetime.fromisoformat(run.updated) - datetime.fromisoformat(accepted.created)
    # Whole seconds, so a short run can read as longer than it took to be
    # read, and is then reported without a duration.
    latency = by_id[run.id].get("latency_ms")
    _check(
        f"the finished run's latency is its own duration ({latency} ms)",
        latency in (None, took.total_seconds() * MS_PER_S),
        (latency, took),
    )
    early = by_id[left_id]["payload"]["streaming"]
    _check(
        "the stream left early is an aborted call",
        (early["final_outcome"], early["abort_reason"]) == ("aborted", "client_aborted"),
        early,
    )
    completed = [by_id[a.id]["payload"].get("streaming") for a in (counted, streamed)]
    _check(
        "the two streams read to their end completed, with a time to first event",
        all(
            s and s["final_outcome"] == "completed" and s["ttft_ms"] is not None for s in completed
        ),
        completed,
    )
    expected = sorted(name for answer in answers for name in _calls_in(answer))
    tools = sorted(t["tool_name"] for t in events_landed(session_id, "tool_call", len(expected)))
    _check("one tool_call per call step", tools == expected, (tools, expected))
    errors = [(e["payload"]["error"], e["model"]) for e in failed]
    # A stream that stalls midway is a stream_error whose reason is the
    # timeout.
    seen_errors = sorted(
        ("timeout" if e.get("abort_reason") == "timeout" else e["error_type"], model)
        for e, model in errors
    )
    _check("each refused request is an llm_error", seen_errors == sorted(refused), errors)
    first, turn, single = (contents[by_id[a.id]["id"]] for a in (hi, name, one))
    _check(
        "the stored content is the request sent and the interaction received",
        (first["input"], first["system_prompt"]) == ("Say hi. My name is Ada.", SYSTEM)
        and first["response"]["steps"][-1]["type"] == "model_output"
        # A later turn holds what its own request carried.
        and turn["input"] == "What is my name?"
        and single["input"] == {"type": "text", "text": "Name a tree."},
        (first, turn, single),
    )
    print(f"[playground:52_google_interactions] sessions: {session_id}")


if __name__ == "__main__":
    main()
