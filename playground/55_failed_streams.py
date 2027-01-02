"""A stream that fails partway is priced as a ``post_call`` of its tokens.

Real calls whose answer is cut: the SDK's own HTTP client passes the
provider's events on as they arrive and then raises the error a dropped
connection raises. The request, the provider's answer and the host the
client talks to are real; only the drop is made here.

Paths: Anthropic ``messages.create(stream=True)``, OpenAI chat, Responses
and legacy completions, litellm on its Anthropic and OpenAI routes, and
google-genai when ``GEMINI_API_KEY`` is set. Each path streams one long
prompt the provider caches: once to fill the cache, once cut, once whole.

Asserts the cut stream lands one ``llm_error`` and no ``post_call``, with the
tokens and cache split the provider's own events said (through litellm
without the one-hour share, which its calls do not carry), the billing mode
and the client's platform, and that the API prices it as it prices the whole
stream's ``post_call`` of the same tokens.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
import uuid
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

try:
    import anthropic
    import httpx
    import litellm
    import openai
    from google import genai
    from google.genai import types
    from litellm.llms.custom_httpx.http_handler import HTTPHandler
except ImportError as missing:
    print(f"SKIP: {missing.name} is not installed")
    sys.exit(2)

import flightdeck_sensor

from _helpers import (
    API_TOKEN,
    API_URL,
    MS_PER_S,
    events_landed,
    init_sensor,
    print_result,
    require_env,
)

FLAVOR = "playground-failed-streams"
CLAUDE = "claude-haiku-4-5"
GPT = "gpt-4o-mini"
GEMINI = "gemini-3.1-flash-lite"
# The fewest output tokens every path here accepts (Responses refuses
# less), and few enough that the answer always uses them all: the cut and
# the whole stream then bill the same output.
MAX_TOKENS = 16
# Numbered lines of the prompt: over the 4,096 tokens Claude Haiku 4.5 wants
# before it caches a prompt, and over OpenAI's 1,024.
PROMPT_LINES = 250
QUESTION = "Count from one to one hundred in words."
# How often the whole stream is sent for a cache read as large as the cut
# one's: OpenAI caches what it can and promises no size.
WHOLE_STREAM_TRIES = 5
# Two costs of the same tokens at the same rates, in USD; a token costs at
# least 1e-8.
SAME_COST = 1e-9

Counts = dict[str, int]


class Wire:
    """One streamed answer as the provider sends it, passed on to the SDK.
    With ``cut_after`` the connection drops at the end of the first event
    that holds it."""

    def __init__(self, cut_after: bytes | None) -> None:
        self._cut_after = cut_after
        self._seen = b""

    def on_response(self, response: Any) -> None:
        """An HTTP client's response hook (httpx's, or httpx2's, which the
        SDKs' newer releases are built on)."""
        if response.status_code != 200:
            return
        http = sys.modules[type(response).__module__.partition(".")[0]]
        wire, inner = self, response.stream

        class Body(http.SyncByteStream):
            def __iter__(self) -> Iterator[bytes]:
                for part in inner:
                    before = len(wire._seen)
                    wire._seen += part
                    end = wire._end_of_the_cut_event()
                    if end is None:
                        yield part
                        continue
                    wire._seen = wire._seen[:end]
                    yield wire._seen[before:]
                    raise http.ReadError("cut by the playground")

            def close(self) -> None:
                inner.close()

        response.stream = Body()

    def _end_of_the_cut_event(self) -> int | None:
        if self._cut_after is None:
            return None
        at = self._seen.find(self._cut_after)
        ends = [
            at + found + len(blank)
            for blank in (b"\r\n\r\n", b"\n\n")
            if at >= 0 and (found := self._seen[at:].find(blank)) >= 0
        ]
        return min(ends, default=None)

    def events(self) -> list[dict[str, Any]]:
        """What the SDK was sent."""
        data = [line[6:] for line in self._seen.splitlines() if line.startswith(b"data: {")]
        return [json.loads(event) for event in data]


# ----- what each provider says it bills -----------------------------------------


def _claude_says(events: list[dict[str, Any]]) -> Counts:
    usage = next(e["message"]["usage"] for e in events if e["type"] == "message_start")
    last = [e["usage"]["output_tokens"] for e in events if e["type"] == "message_delta"]
    reads, writes = usage["cache_read_input_tokens"], usage["cache_creation_input_tokens"]
    return {
        "tokens_input": usage["input_tokens"] + reads + writes,
        "tokens_output": (last or [usage["output_tokens"]])[-1],
        "tokens_cache_read": reads,
        "tokens_cache_creation": writes,
        "tokens_cache_creation_1h": usage["cache_creation"]["ephemeral_1h_input_tokens"],
    }


def _litellm_claude_says(events: list[dict[str, Any]]) -> Counts:
    """litellm's calls carry no one-hour share, on a ``post_call`` either."""
    said = _claude_says(events)
    del said["tokens_cache_creation_1h"]
    return said


def _openai_says(events: list[dict[str, Any]]) -> Counts:
    said = [e.get("usage") or (e.get("response") or {}).get("usage") for e in events]
    usage = [u for u in said if u][-1]
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    return {
        "tokens_input": usage.get("prompt_tokens", 0) or usage["input_tokens"],
        "tokens_output": usage.get("completion_tokens", 0) or usage["output_tokens"],
        "tokens_cache_read": details.get("cached_tokens") or 0,
        "tokens_cache_creation": details.get("cache_write_tokens") or 0,
    }


def _gemini_says(events: list[dict[str, Any]]) -> Counts:
    usage = events[-1]["usageMetadata"]
    return {
        "tokens_input": usage["promptTokenCount"],
        "tokens_output": usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0),
        "tokens_cache_read": usage.get("cachedContentTokenCount", 0),
        "tokens_cache_creation": 0,
    }


# ----- the calls ------------------------------------------------------------------

# The answer uncompressed, so the wire's bytes are its events.
PLAIN = {"accept-encoding": "identity"}


def _claude_request(prompt: str) -> dict[str, Any]:
    cached = {"type": "ephemeral", "ttl": "1h"}
    system = [{"type": "text", "text": prompt, "cache_control": cached}]
    return {"max_tokens": MAX_TOKENS, "system": system, "stream": True}


def _claude(wire: Wire, prompt: str) -> Any:
    http = anthropic.DefaultHttpxClient(event_hooks={"response": [wire.on_response]})
    client = anthropic.Anthropic(http_client=http, max_retries=0, default_headers=PLAIN)
    asked = [{"role": "user", "content": QUESTION}]
    return client.messages.create(model=CLAUDE, messages=asked, **_claude_request(prompt))


def _openai(wire: Wire) -> openai.OpenAI:
    http = openai.DefaultHttpxClient(event_hooks={"response": [wire.on_response]})
    return openai.OpenAI(http_client=http, max_retries=0, default_headers=PLAIN)


def _chat(wire: Wire, prompt: str) -> Any:
    return _openai(wire).chat.completions.create(
        model=GPT,
        messages=[{"role": "system", "content": prompt}, {"role": "user", "content": QUESTION}],
        max_tokens=MAX_TOKENS,
        stream=True,
    )


def _responses(wire: Wire, prompt: str) -> Any:
    return _openai(wire).responses.create(
        model=GPT,
        instructions=prompt,
        input=QUESTION,
        max_output_tokens=MAX_TOKENS,
        stream=True,
    )


def _legacy(wire: Wire, prompt: str) -> Any:
    return _openai(wire).completions.create(
        model=GPT, prompt=f"{prompt}\n{QUESTION}", max_tokens=MAX_TOKENS, stream=True
    )


def _litellm_claude(wire: Wire, prompt: str) -> Any:
    http = httpx.Client(event_hooks={"response": [wire.on_response]}, headers=PLAIN, timeout=60)
    request = _claude_request(prompt)
    asked = [
        {"role": "system", "content": request.pop("system")},
        {"role": "user", "content": QUESTION},
    ]
    client = HTTPHandler(client=http)
    return litellm.completion(
        model=f"anthropic/{CLAUDE}", messages=asked, client=client, num_retries=0, **request
    )


def _litellm_openai(wire: Wire, prompt: str) -> Any:
    return litellm.completion(
        model=f"openai/{GPT}",
        messages=[{"role": "system", "content": prompt}, {"role": "user", "content": QUESTION}],
        max_tokens=MAX_TOKENS,
        stream=True,
        client=_openai(wire),
        num_retries=0,
    )


def _gemini(wire: Wire, _prompt: str) -> Any:
    http = httpx.Client(event_hooks={"response": [wire.on_response]}, headers=PLAIN, timeout=60)
    options = types.HttpOptions(httpx_client=http)
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=options)
    return client.models.generate_content_stream(
        model=GEMINI,
        contents=QUESTION,
        config=types.GenerateContentConfig(max_output_tokens=MAX_TOKENS),
    )


class Path(NamedTuple):
    call: Callable[[Wire, str], Any]
    says: Callable[[list[dict[str, Any]]], Counts]
    # The event after which the provider has said all it bills.
    last_event: bytes
    platform: str | None
    # An event in the middle of the answer, on a provider that has said by
    # then what it bills for the input; the cache is filled by this cut.
    middle: bytes | None = None
    caches: bool = True


PATHS = {
    "anthropic messages": Path(
        _claude, _claude_says, b'"type":"message_delta"', "anthropic", b"content_block_delta"
    ),
    "openai chat": Path(_chat, _openai_says, b'"usage":{', "openai"),
    "openai responses": Path(_responses, _openai_says, b'"type":"response.incomplete"', "openai"),
    "openai legacy completions": Path(_legacy, _openai_says, b'"usage":{', "openai"),
    # Cut in the middle alone: litellm ends its stream at the stop reason
    # and reads nothing after it.
    "litellm anthropic": Path(
        _litellm_claude,
        _litellm_claude_says,
        b'"type":"content_block_stop"',
        None,
        b"content_block_delta",
    ),
    "litellm openai": Path(_litellm_openai, _openai_says, b'"usage":{', None),
    "google-genai": Path(_gemini, _gemini_says, b"finishReason", "gemini-api", caches=False),
}


def _stream(path: Path, prompt: str, cut_after: bytes | None) -> Counts:
    """One streamed call read to its end, or to the cut; what the provider
    said it bills."""
    wire = Wire(cut_after)
    failed: Exception | None = None
    try:
        for _ in path.call(wire, prompt):
            pass
    except Exception as exc:
        failed = exc
    if (failed is None) is not (cut_after is None):
        raise AssertionError(f"cut_after={cut_after!r} but the stream gave {failed!r}")
    return path.says(wire.events())


# ----- what was stored ------------------------------------------------------------


def _check(label: str, ok: bool, detail: Any) -> None:
    print_result(label, ok, 0, str(detail))
    if not ok:
        raise AssertionError(f"{label}: {detail}")


def _costs(session_id: str) -> dict[str, float | None]:
    """What the API prices each model call of the session at, by event id."""
    request = urllib.request.Request(
        f"{API_URL}/v1/sessions/{session_id}/turns",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    )
    with urllib.request.urlopen(request, timeout=10) as answer:
        turns = json.loads(answer.read())["turns"]
    return {node["id"]: node["cost_usd"] for turn in turns for node in turn["nodes"]}


def _stored(event: dict[str, Any], said: Counts) -> Counts:
    payload = event.get("payload") or {}
    return {key: event.get(key, payload.get(key)) for key in said}


def _check_path(name: str, path: Path) -> None:
    session_id = str(uuid.uuid4())
    lines = (f"{n}. Rule {n} of run {session_id[:8]} says: be brief." for n in range(PROMPT_LINES))
    prompt = "\n".join(lines)
    init_sensor(session_id, flavor=FLAVOR)
    flightdeck_sensor.patch(quiet=True)
    t0 = time.monotonic()
    cut: list[Counts] = []
    whole: list[Counts] = []
    try:
        if path.middle is not None:
            cut.append(_stream(path, prompt, path.middle))
        elif path.caches:
            whole.append(_stream(path, prompt, None))
        cut.append(_stream(path, prompt, path.last_event))
        for _ in range(WHOLE_STREAM_TRIES):
            whole.append(_stream(path, prompt, None))
            if whole[-1]["tokens_cache_read"] == cut[-1]["tokens_cache_read"]:
                break
    finally:
        flightdeck_sensor.teardown()
    print_result(f"{name}: {len(cut)} cut, {len(whole)} whole", True, _ms(t0), session_id)

    calls = sorted(events_landed(session_id, "post_call", len(whole)), key=_when)
    errors = sorted(events_landed(session_id, "llm_error", len(cut)), key=_when)
    _check(
        f"{name}: one llm_error per cut stream, one post_call per whole one",
        (len(errors), len(calls)) == (len(cut), len(whole)),
        f"{len(errors)} llm_error, {len(calls)} post_call",
    )
    costs = _costs(session_id)
    for event, said in zip(errors, cut, strict=True):
        _check(f"{name}: a cut stream's tokens", _stored(event, said) == said, said)
        served = (event.get("billing_mode"), event.get("platform") or None)
        _check(f"{name}: its billing and platform", served == ("metered", path.platform), served)
        _check(f"{name}: its cost", (costs[event["id"]] or 0) > 0, f"${costs[event['id']]:.6f}")
    _check(f"{name}: a whole stream's tokens", _stored(calls[-1], whole[-1]) == whole[-1], "")
    if path.caches:
        reads = cut[-1]["tokens_cache_read"]
        _check(f"{name}: the cut stream read the cache", reads > 0, f"{reads} tokens")
    if {**whole[-1], "tokens_output": 0} != {**cut[-1], "tokens_output": 0}:
        raise AssertionError(f"{name}: no whole stream billed the input of the cut one: {whole}")
    if whole[-1] != cut[-1]:
        print(f"        outputs differ ({cut[-1]} / {whole[-1]}): the costs are not compared")
        return
    pair = (costs[errors[-1]["id"]] or 0.0, costs[calls[-1]["id"]] or 0.0)
    _check(f"{name}: priced as the post_call is", abs(pair[0] - pair[1]) < SAME_COST, pair)


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * MS_PER_S)


def _when(event: dict[str, Any]) -> str:
    return str(event["occurred_at"])


def main() -> None:
    require_env("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    print(
        f"[playground:55_failed_streams] anthropic={anthropic.__version__}"
        f" openai={openai.__version__} google-genai={genai.__version__}"
    )
    for name, path in PATHS.items():
        if path.call is _gemini and not os.environ.get("GEMINI_API_KEY"):
            print(f"  SKIP  {name}: GEMINI_API_KEY is not set")
            continue
        _check_path(name, path)
    print("\nPASS: every cut stream is stored and priced as a post_call of its tokens")


if __name__ == "__main__":
    main()
