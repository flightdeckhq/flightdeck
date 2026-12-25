"""A model provider that answers from a script, for running a real agent
without a key.

It speaks the parts of two APIs of OpenAI that coding agents use, streamed:
Responses (``POST .../responses``) and Chat Completions (``POST
.../chat/completions``), which most providers copy. It also answers with an
empty model list. Each model request takes the next reply; the last one
repeats:

    with StubModel(function_call("exec_command", {"cmd": "ls"}), message("ok")) as model:
        ...  # point the agent at model.base_url
    assert len(model.model_requests) == 2

``message``, ``function_call`` and ``failed`` answer over Responses;
``chat_message`` and ``chat_calls`` over Chat Completions; ``http_error``
over both. ``aside`` answers the requests that offer the model no tool, such
as the one for a session's title, which an agent sends beside its first
real one: they come in no fixed order, so they use none of the script up.

A WebSocket upgrade is answered with 426, the status on which a client of
the Responses API goes on over plain HTTP. Loopback only. Standard library
only.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import threading
from collections.abc import Callable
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


# Makes the answer to the n-th model request, counted from 1.
Reply = Callable[[int], Answer]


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


def message(text: str) -> Reply:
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


def function_call(name: str, arguments: dict[str, Any], namespace: str = "") -> Reply:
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


def failed(text: str) -> Reply:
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


def http_error(status: int, text: str) -> Reply:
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
) -> Reply:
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
) -> Reply:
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


class StubModel(http.server.ThreadingHTTPServer):
    """A scripted model provider on a free loopback port."""

    daemon_threads = True

    def __init__(self, *replies: Reply, aside: Reply | None = None) -> None:
        if not replies:
            raise ValueError("a stub model needs at least one reply")
        super().__init__(("127.0.0.1", 0), _Handler)
        self.replies = replies
        self.aside = aside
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

    def answer(self, body: Any) -> Answer:
        if self.aside and not (isinstance(body, dict) and body.get("tools")):
            with self.lock:
                self.aside_requests.append(body)
                n = len(self.aside_requests)
            return self.aside(n)
        with self.lock:
            self.model_requests.append(body)
            n = len(self.model_requests)
        return self.replies[min(n, len(self.replies)) - 1](n)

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
        if not self.path.split("?")[0].endswith(("/responses", "/chat/completions")):
            self._send(Answer(404, "application/json", b"{}"))
            return
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        self._send(self.server.answer(body))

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
