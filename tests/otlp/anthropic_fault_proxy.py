"""A proxy in front of the Anthropic API that fails the requests it is told
to, so that a recording can show a failure on demand.

    with FaultProxy("zorblax", overload(2)) as proxy:
        ...  # run Claude Code with ANTHROPIC_BASE_URL=proxy.url
    assert proxy.faults == 2

It stands between Claude Code and ``api.anthropic.com`` on a free loopback
port. A request *matches* when it is a ``POST /v1/messages`` that streams,
offers tools and has the scenario's marker (a nonsense word in its prompt)
in its messages. Only a matching request can get the fault; every other
one is forwarded and uses none up, so a start-up check or a background
request of Claude Code's own does not take the fault meant for the prompt.

The faults:

- ``overload(times)``: HTTP 529 for the first ``times`` matching requests,
  or for all of them (``None``). They never reach Anthropic.
- ``CUT``: the first matching reply that has text is broken off after its
  first piece of text, as a lost connection does.
- ``HOLD``: that reply stops there and ``held`` is set. Nothing more comes
  until the proxy is closed: the time to interrupt the program.

It prints and logs nothing, since the API key passes through it. Standard
library only.
"""

from __future__ import annotations

import http.client
import http.server
import json
import re
import threading
import urllib.parse
from dataclasses import dataclass
from types import TracebackType
from typing import Any

ANTHROPIC = "https://api.anthropic.com"
MESSAGES = "/v1/messages"
# What Anthropic answers when it is overloaded.
OVERLOADED_STATUS = 529
_OVERLOADED = json.dumps(
    {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
).encode()
# The first complete server-sent event that holds a piece of the answer's
# text. A thinking or a tool block before it is let through.
_FIRST_TEXT = re.compile(rb'"type":\s*"text_delta"[^\n]*\r?\n\r?\n')
# Longer than any pause of a streamed reply, which sends a ping meanwhile.
_UPSTREAM_TIMEOUT_SECS = 120.0
_CHUNK_BYTES = 1 << 16
# Headers of one connection, which a proxy does not pass on (RFC 9110,
# 7.6.1), and the two it writes itself.
_OWN_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    # The reply has to be readable to find its first text.
    "accept-encoding",
}


@dataclass(frozen=True)
class Fault:
    """``kind`` is overload, cut or hold; ``times`` how many matching
    requests get it, None for all."""

    kind: str
    times: int | None = 1


def overload(times: int | None) -> Fault:
    return Fault("overload", times)


CUT = Fault("cut")
HOLD = Fault("hold")


class FaultProxy(http.server.ThreadingHTTPServer):
    """See the module's docstring. ``matched`` counts the matching requests
    and ``faults`` those that got the fault."""

    daemon_threads = True

    def __init__(self, marker: str, fault: Fault, upstream: str = ANTHROPIC) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.marker = marker
        self.fault = fault
        self.upstream = urllib.parse.urlsplit(upstream)
        self.lock = threading.Lock()
        self.matched = 0
        self.faults = 0
        self.held = threading.Event()
        self.closing = threading.Event()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def matches(self, method: str, path: str, body: bytes) -> bool:
        if method != "POST" or urllib.parse.urlsplit(path).path != MESSAGES:
            return False
        try:
            request = json.loads(body)
        except ValueError:
            return False
        return (
            isinstance(request, dict)
            and request.get("stream") is True
            and bool(request.get("tools"))
            and self.marker in json.dumps(request.get("messages"))
        )

    def take_fault(self) -> bool:
        """Use one fault up, if one is left."""
        with self.lock:
            if self.fault.times is not None and self.faults >= self.fault.times:
                return False
            self.faults += 1
            return True

    def connect(self) -> http.client.HTTPConnection:
        kind = (
            http.client.HTTPSConnection
            if self.upstream.scheme == "https"
            else http.client.HTTPConnection
        )
        return kind(self.upstream.netloc, timeout=_UPSTREAM_TIMEOUT_SECS)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Say nothing: a client that hangs up is part of the plan."""

    def __enter__(self) -> FaultProxy:
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.closing.set()
        self.shutdown()
        self.server_close()


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: FaultProxy

    def _handle(self) -> None:
        if self.headers.get("transfer-encoding"):
            # Claude Code sends its bodies with a length.
            self._answer(411, b"")
            return
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        matched = self.server.matches(self.command, self.path, body)
        if matched:
            with self.server.lock:
                self.server.matched += 1
            if self.server.fault.kind == "overload" and self.server.take_fault():
                self._answer(OVERLOADED_STATUS, _OVERLOADED)
                return
        self._forward(body, matched)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _handle

    def _answer(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _forward(self, body: bytes, matched: bool) -> None:
        headers = {
            k: v for k, v in self.headers.items() if k.lower() not in _OWN_HEADERS
        }
        headers["Accept-Encoding"] = "identity"
        upstream = self.server.connect()
        try:
            try:
                upstream.request(self.command, self.path, body or None, headers)
                reply = upstream.getresponse()
            except (OSError, http.client.HTTPException):
                self._answer(502, b"")
                return
            self._relay(reply, matched and self.server.fault.kind in ("cut", "hold"))
        finally:
            upstream.close()

    def _relay(self, reply: http.client.HTTPResponse, breakable: bool) -> None:
        self.send_response_only(reply.status, reply.reason)
        for name, value in reply.getheaders():
            if name.lower() not in _OWN_HEADERS:
                self.send_header(name, value)
        bodiless = self.command == "HEAD" or reply.status in (204, 304)
        chunked = not bodiless and reply.getheader("content-length") is None
        if chunked:
            self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        if bodiless:
            return
        seen = b""
        while data := reply.read1(_CHUNK_BYTES):
            if breakable:
                sent = len(seen)
                seen += data
                text = _FIRST_TEXT.search(seen)
                if text:
                    if self.server.take_fault():
                        self._send(seen[sent : text.end()], chunked)
                        self._break()
                        return
                    breakable = False
            self._send(data, chunked)
        if chunked:
            self.wfile.write(b"0\r\n\r\n")

    def _send(self, data: bytes, chunked: bool) -> None:
        self.wfile.write(b"%x\r\n%b\r\n" % (len(data), data) if chunked else data)

    def _break(self) -> None:
        """End the connection where it is, without the last chunk; to hold
        a reply is to do that only when the proxy closes."""
        if self.server.fault.kind == "hold":
            self.server.held.set()
            self.server.closing.wait()
        self.close_connection = True

    def log_message(self, *args: Any) -> None:
        pass
