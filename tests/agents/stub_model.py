"""A model provider that answers from a script, for running a real agent
without a key.

It speaks the parts of three APIs that coding agents use, streamed:
OpenAI's Responses (``POST .../responses``) and Chat Completions (``POST
.../chat/completions``), which most providers copy, and Gemini's (``POST
.../models/<model>:streamGenerateContent``, and ``:generateContent``, which
is not streamed). It also answers with an empty model list. Each model
request takes the next reply; the last one repeats:

    with StubModel(function_call("exec_command", {"cmd": "ls"}), message("ok")) as model:
        ...  # point the agent at model.base_url
    assert len(model.model_requests) == 2

``message``, ``function_call`` and ``failed`` answer over Responses;
``chat_message`` and ``chat_calls`` over Chat Completions; ``http_error``
over both. ``gemini_message``, ``gemini_calls`` and ``gemini_error`` answer
over Gemini's API, whose client takes ``root_url``. ``aside`` answers the
requests that offer the model no tool, such as the one for a session's
title, which an agent sends beside its first real one: they come in no
fixed order, so they use none of the script up.

``agents`` gives an agent and its sub-agents, whose requests come in no
fixed order either, a script each: a text of its first prompt -> its
replies, over Chat Completions. A request that belongs to none of them
takes the next reply of the common script. A ``FromRequest`` makes its reply
from the request it answers.

A WebSocket upgrade is answered with 426, the status on which a client of
the Responses API goes on over plain HTTP. Loopback only. Standard library
only.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any

# Token counts with every part distinct, so that a mapper which mixes two
# of them up fails its test.
USAGE = {
    "input_tokens": 100,
    "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 10},
    "output_tokens": 7,
    "output_tokens_details": {"reasoning_tokens": 2},
    "total_tokens": 107,
}
# The same counts in Chat Completions' names.
CHAT_USAGE: dict[str, Any] = {
    "prompt_tokens": 100,
    "prompt_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 10},
    "completion_tokens": 7,
    "completion_tokens_details": {"reasoning_tokens": 2},
    "total_tokens": 107,
}
# And in Gemini's, where the total is the sum of all but the cached ones.
GEMINI_USAGE = {
    "promptTokenCount": 100,
    "cachedContentTokenCount": 40,
    "toolUsePromptTokenCount": 3,
    "candidatesTokenCount": 7,
    "thoughtsTokenCount": 5,
    "totalTokenCount": 115,
}

# The longest a held reply waits. Whoever holds it lets go long before; this
# only ends a thread whose holder failed.
HOLD_LIMIT_SECS = 120.0


@dataclass(frozen=True)
class Answer:
    """What goes back for one model request."""

    status: int
    content_type: str
    body: bytes
    # Sent after ``body``, once ``until`` is set.
    rest: bytes = b""
    until: threading.Event | None = None


_MODEL_ROUTES = (
    "/responses",
    "/chat/completions",
    ":streamGenerateContent",
    ":generateContent",
)

# Makes the answer to the n-th model request, counted from 1.
Answering = Callable[[int], Answer]


@dataclass(frozen=True)
class FromRequest:
    """A reply that depends on the request: ``make`` gets the JSON it held,
    or None. For what an agent tells the model and no script can know, such
    as the id of a sub-agent."""

    make: Callable[[Any], Answering]


Reply = Answering | FromRequest


def _stream(events: list[dict[str, Any]]) -> Answer:
    text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return Answer(200, "text/event-stream", text.encode())


def _created(n: int) -> dict[str, Any]:
    return {
        "type": "response.created",
        "response": {"id": f"resp_{n}", "status": "in_progress"},
    }


def _finished(n: int, item: dict[str, Any]) -> Answer:
    return _stream(
        [
            _created(n),
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {
                "type": "response.completed",
                "response": {
                    "id": f"resp_{n}",
                    "status": "completed",
                    "output": [item],
                    "usage": USAGE,
                },
            },
        ]
    )


def message(text: str) -> Answering:
    """A final answer."""
    return lambda n: _finished(
        n,
        {
            "type": "message",
            "id": f"msg_{n}",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
            "phase": "final_answer",
        },
    )


def function_call(
    name: str, arguments: dict[str, Any], namespace: str = ""
) -> Answering:
    """A request to run a function tool the agent offered. ``namespace``
    is the one the agent listed the tool under, if any."""

    def reply(n: int) -> Answer:
        item = {
            "type": "function_call",
            "id": f"fc_{n}",
            "call_id": f"call_{n}",
            "name": name,
            "arguments": json.dumps(arguments),
            "status": "completed",
        }
        if namespace:
            item["namespace"] = namespace
        return _finished(n, item)

    return reply


def failed(text: str) -> Answering:
    """A stream that starts and then reports that the response failed."""
    return lambda n: _stream(
        [
            _created(n),
            {
                "type": "response.failed",
                "response": {
                    "id": f"resp_{n}",
                    "status": "failed",
                    "error": {"code": "server_error", "message": text},
                },
            },
        ]
    )


def http_error(status: int, text: str) -> Answering:
    """A request the provider refuses."""
    kind = "server_error" if status >= 500 else "invalid_request_error"
    body = {"error": {"message": text, "type": kind, "code": None}}
    return lambda n: Answer(status, "application/json", json.dumps(body).encode())


def _chat(
    n: int, deltas: list[dict[str, Any]], finish: str, more_input: int = 0
) -> list[bytes]:
    """The chunks of a chat completion: one per delta, the finish reason,
    the usage and the end."""
    usage = {
        **CHAT_USAGE,
        "prompt_tokens": CHAT_USAGE["prompt_tokens"] + more_input,
        "total_tokens": CHAT_USAGE["total_tokens"] + more_input,
    }

    def chunk(**fields: Any) -> bytes:
        body = {
            "id": f"chatcmpl-{n}",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "stub-model",
            "choices": [],
            **fields,
        }
        return f"data: {json.dumps(body)}\n\n".encode()

    def choice(delta: dict[str, Any], reason: str | None) -> bytes:
        return chunk(choices=[{"index": 0, "delta": delta, "finish_reason": reason}])

    return [
        *(choice(delta, None) for delta in deltas),
        choice({}, finish),
        chunk(usage=usage),
        b"data: [DONE]\n\n",
    ]


def chat_message(
    *parts: str, held: threading.Event | None = None, more_input: int = 0
) -> Answering:
    """A final answer over Chat Completions, streamed in ``parts``. With
    ``held`` everything after the first part waits for that event, for a
    recording of what happens in the middle of an answer. ``more_input``
    is added to the prompt's tokens, to fill a model's context."""

    def reply(n: int) -> Answer:
        chunks = _chat(
            n,
            [{"role": "assistant", "content": part} for part in parts],
            "stop",
            more_input,
        )
        cut = 1 if held else len(chunks)
        return Answer(
            200,
            "text/event-stream",
            b"".join(chunks[:cut]),
            b"".join(chunks[cut:]),
            held,
        )

    return reply


def chat_calls(
    *calls: tuple[str, dict[str, Any]], held: threading.Event | None = None
) -> Answering:
    """A request over Chat Completions to run function tools, each a name
    and its arguments, side by side. With ``held`` all of it waits for that
    event, for a tool that is not there at once."""

    def reply(n: int) -> Answer:
        deltas = [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": i,
                        "id": f"call_{n}_{i}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                ],
            }
            for i, (name, arguments) in enumerate(calls)
        ]
        text = b"".join(_chat(n, deltas, "tool_calls"))
        if held:
            return Answer(200, "text/event-stream", b"", text, held)
        return Answer(200, "text/event-stream", text)

    return reply


def _gemini(n: int, parts: list[dict[str, Any]]) -> Answer:
    body = {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": GEMINI_USAGE,
        "modelVersion": "stub-model",
        "responseId": f"stub-{n}",
    }
    # Each chunk of a stream is a whole answer; this one has one.
    return Answer(
        200, "text/event-stream", f"data: {json.dumps(body)}\r\n\r\n".encode()
    )


def _unstreamed(answer: Answer) -> Answer:
    """The same answer for a request that did not ask for a stream."""
    if answer.status != 200:
        return answer
    return Answer(200, "application/json", answer.body.removeprefix(b"data: ").strip())


def gemini_message(text: str) -> Answering:
    """A final answer over Gemini's API."""
    return lambda n: _gemini(n, [{"text": text}])


def gemini_calls(*calls: tuple[str, dict[str, Any]]) -> Answering:
    """A request over Gemini's API to run function tools, each a name and
    its arguments, side by side."""
    return lambda n: _gemini(
        n, [{"functionCall": {"name": name, "args": args}} for name, args in calls]
    )


def gemini_error(code: int, status: str, text: str) -> Answering:
    """A request Gemini's API refuses, with its name for the status."""
    body = {"error": {"code": code, "message": text, "status": status}}
    return lambda n: Answer(code, "application/json", json.dumps(body).encode())


def _first_prompt(body: Any) -> str:
    """What the user said in a Chat Completions request before the model
    first answered: an agent may put a text of its own before the prompt."""
    said = []
    for message in body.get("messages") or [] if isinstance(body, dict) else []:
        if message.get("role") == "assistant":
            break
        if message.get("role") == "user":
            said.append(json.dumps(message.get("content")))
    return "\n".join(said)


class StubModel(http.server.ThreadingHTTPServer):
    """A scripted model provider on a free loopback port."""

    daemon_threads = True

    def __init__(
        self,
        *replies: Reply,
        aside: Answering | None = None,
        agents: Mapping[str, Sequence[Reply]] | None = None,
    ) -> None:
        if not replies and not agents:
            raise ValueError("a stub model needs at least one reply")
        super().__init__(("127.0.0.1", 0), _Handler)
        self.replies = replies
        self.aside = aside
        self.agents = dict(agents or {})
        # How many requests each script has answered; None is the common one.
        self._answered: dict[str | None, int] = {}
        self.lock = threading.Lock()
        # The body of each model request: the JSON it held, or None.
        self.model_requests: list[Any] = []
        # The same for the requests ``aside`` answered.
        self.aside_requests: list[Any] = []
        # How many WebSocket upgrades were refused.
        self.upgrades = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"

    @property
    def root_url(self) -> str:
        """Without a version, which Gemini's client adds itself."""
        return self.base_url.removesuffix("/v1")

    def answer(self, body: Any) -> Answer:
        if self.aside and not (isinstance(body, dict) and body.get("tools")):
            with self.lock:
                self.aside_requests.append(body)
                n = len(self.aside_requests)
            return self.aside(n)
        whose = next(
            (text for text in self.agents if text in _first_prompt(body)), None
        )
        script = self.replies if whose is None else self.agents[whose]
        with self.lock:
            self.model_requests.append(body)
            n = len(self.model_requests)
            turn = self._answered.get(whose, 0)
            self._answered[whose] = turn + 1
        if not script:
            return http_error(400, "no script for this request")(n)
        reply = script[min(turn, len(script) - 1)]
        return (reply.make(body) if isinstance(reply, FromRequest) else reply)(n)

    def __enter__(self) -> StubModel:
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.shutdown()
        self.server_close()


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: StubModel

    def do_GET(self) -> None:
        if (self.headers.get("upgrade") or "").lower() == "websocket":
            with self.server.lock:
                self.server.upgrades += 1
            self.close_connection = True
            self._send(Answer(426, "text/plain", b""))
        elif self.path.split("?")[0].endswith("/models"):
            self._send(
                Answer(200, "application/json", b'{"object": "list", "data": []}')
            )
        else:
            self._send(Answer(404, "application/json", b"{}"))

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        route = self.path.split("?")[0]
        if not route.endswith(_MODEL_ROUTES):
            self._send(Answer(404, "application/json", b"{}"))
            return
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        answer = self.server.answer(body)
        self._send(
            _unstreamed(answer) if route.endswith(":generateContent") else answer
        )

    def _send(self, answer: Answer) -> None:
        self.send_response(answer.status)
        self.send_header("content-type", answer.content_type)
        self.send_header("content-length", str(len(answer.body) + len(answer.rest)))
        self.end_headers()
        self.wfile.write(answer.body)
        if answer.until:
            self.wfile.flush()
            answer.until.wait(HOLD_LIMIT_SECS)
            with contextlib.suppress(ConnectionError):
                self.wfile.write(answer.rest)

    def log_message(self, *args: Any) -> None:
        pass
