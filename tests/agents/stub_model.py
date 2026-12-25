"""A model provider that answers from a script, for running a real agent
without a key.

It speaks the part of OpenAI's Responses API a coding agent uses: a
streamed answer for ``POST .../responses`` and an empty model list. Each
model request takes the next reply; the last one repeats:

    with StubModel(function_call("exec_command", {"cmd": "ls"}), message("ok")) as model:
        ...  # point the agent at model.base_url
    assert len(model.model_requests) == 2

A WebSocket upgrade is answered with 426, the status on which a client of
the Responses API goes on over plain HTTP. Loopback only. Standard library
only.
"""

from __future__ import annotations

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


@dataclass(frozen=True)
class Answer:
    """What goes back for one model request."""

    status: int
    content_type: str
    body: bytes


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
    body = {"error": {"message": text, "type": "server_error", "code": None}}
    return lambda n: Answer(status, "application/json", json.dumps(body).encode())


class StubModel(http.server.ThreadingHTTPServer):
    """A scripted Responses API on a free loopback port."""

    daemon_threads = True

    def __init__(self, *replies: Reply) -> None:
        if not replies:
            raise ValueError("a stub model needs at least one reply")
        super().__init__(("127.0.0.1", 0), _Handler)
        self.replies = replies
        self.lock = threading.Lock()
        # The body of each model request: the JSON it held, or None.
        self.model_requests: list[Any] = []
        # How many WebSocket upgrades were refused.
        self.upgrades = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"

    def answer(self, body: Any) -> Answer:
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
        if not self.path.split("?")[0].endswith("/responses"):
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
        self.send_header("content-length", str(len(answer.body)))
        self.end_headers()
        self.wfile.write(answer.body)

    def log_message(self, *args: Any) -> None:
        pass
