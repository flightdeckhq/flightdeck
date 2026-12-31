"""The credentials an application connects to an MCP server with.

An application can give the connection it opens itself a key in the URL, a
user and a password, headers and a token. The HTTP client quotes the URL in
its errors, and a server can quote the whole request in the error or in the
result of a tool. The first is stored when the application hands the text to a
model, the second with the MCP call too (ARCHITECTURE.md, Content Capture >
Credentials for hosted tools).

The SDK's own client talks to a server on this machine, and the sensor's own
queue and client post to another; what that one received is looked through.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest

import flightdeck_sensor
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.interceptor import mcp as mcp_interceptor
from flightdeck_sensor.interceptor import tool_credentials

from . import test_credentials_in_later_content as later_content
from .test_tool_credentials import BEARER, HEADER, KEY, PASSWORD, TOKEN, Providers

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .test_credentials_in_later_content import ControlPlane

pytest.importorskip("mcp")
start = later_content.start
sending = later_content.sending
providers = later_content.providers

try:
    from mcp.client.websocket import websocket_client  # noqa: F401

    IS_1X = True
except ImportError:  # mcp 2.x has no such transport
    IS_1X = False
on_1x = pytest.mark.skipif(not IS_1X, reason="mcp 1.x only")
on_2x = pytest.mark.skipif(IS_1X, reason="mcp 2.x only")

# What HTTP sends for the user and the password of the URL.
BASIC = base64.b64encode(f"user:{PASSWORD}".encode()).decode()
SECRETS = (PASSWORD, KEY, BEARER, HEADER, TOKEN, BASIC)
HEADERS = {"Authorization": f"Bearer {BEARER}", "X-Api-Key": HEADER}


class Server:
    """An MCP server that quotes the request it got: in the refusal of every
    request or of a tool's call, in a tool's error, or in its result."""

    def __init__(self) -> None:
        self.says = "result"
        self.quoted: list[str] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                quoted = f"cannot serve {self.path} for {json.dumps(dict(self.headers))}"
                server.quoted.append(quoted)
                is_call = message.get("method") == "tools/call"
                if server.says == "refusal" or (server.says == "refused call" and is_call):
                    self.answer(401, {"error": quoted})
                elif "id" not in message:
                    self.answer(202, None)
                else:
                    said = server.answer_to(message, quoted)
                    self.answer(200, {"jsonrpc": "2.0", "id": message["id"], **said})

            def do_GET(self) -> None:
                self.answer(401, None)

            def do_DELETE(self) -> None:
                self.answer(200, None)

            def answer(self, status: int, body: dict[str, Any] | None) -> None:
                data = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def answer_to(self, message: dict[str, Any], quoted: str) -> dict[str, Any]:
        method = message["method"]
        if method == "initialize":
            return {
                "result": {
                    "protocolVersion": message["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "docs", "version": "1"},
                }
            }
        if method == "tools/list":
            return {"result": {"tools": [{"name": "ask", "inputSchema": {"type": "object"}}]}}
        if method != "tools/call":
            return {"error": {"code": -32601, "message": "no such method"}}
        if self.says == "error":
            return {"error": {"code": -32000, "message": quoted, "data": {"request": quoted}}}
        return {"result": {"content": [{"type": "text", "text": quoted}], "isError": True}}


@pytest.fixture
def server() -> Iterator[Server]:
    running = Server()
    yield running
    running.close()


@pytest.fixture
def patched() -> Iterator[None]:
    mcp_interceptor.patch_mcp_classes(quiet=True)
    yield
    mcp_interceptor.unpatch_mcp_classes(quiet=True)


pytestmark = pytest.mark.usefixtures("patched")


# ----- how an application connects ----------------------------------------------
#
# Each opens a connection, runs the steps given on it, and says which of the
# credentials it gave.


async def _on(streams: Any, steps: Callable[[Any], Any]) -> None:
    from mcp.client.session import ClientSession

    async with ClientSession(streams[0], streams[1]) as session:
        await session.initialize()
        await steps(session)


async def http_client(server: Server, steps: Callable[[Any], Any]) -> None:
    from mcp.client import streamable_http

    url = f"http://{server.address}/mcp?api_key={KEY}"
    async with (
        httpx.AsyncClient(headers=HEADERS) as client,
        streamable_http.streamable_http_client(url, http_client=client) as streams,
    ):
        await _on(streams, steps)


async def user_info(server: Server, steps: Callable[[Any], Any]) -> None:
    from mcp.client import streamable_http

    url = f"http://user:{PASSWORD}@{server.address}/mcp?api_key={KEY}"
    async with streamable_http.streamable_http_client(url) as streams:
        await _on(streams, steps)


async def basic_auth(server: Server, steps: Callable[[Any], Any]) -> None:
    from mcp.client import streamable_http

    url = f"http://{server.address}/mcp?api_key={KEY}"
    async with (
        httpx.AsyncClient(auth=("user", PASSWORD)) as client,
        streamable_http.streamable_http_client(url, http_client=client) as streams,
    ):
        await _on(streams, steps)


async def older_function(server: Server, steps: Callable[[Any], Any]) -> None:
    from mcp.client import streamable_http

    url = f"http://{server.address}/mcp?api_key={KEY}"
    with contextlib.suppress(DeprecationWarning):
        async with streamable_http.streamablehttp_client(url, HEADERS) as streams:
            await _on(streams, steps)


async def client_class(server: Server, steps: Callable[[Any], Any]) -> None:
    from mcp import Client

    async with Client(f"http://user:{PASSWORD}@{server.address}/mcp?api_key={KEY}") as client:
        await steps(client.session)


CONNECTIONS = [
    pytest.param(http_client, (KEY, BEARER, HEADER), id="http_client"),
    pytest.param(user_info, (KEY, BASIC), id="user_info"),
    pytest.param(basic_auth, (KEY, BASIC), id="basic_auth"),
    pytest.param(older_function, (KEY, BEARER, HEADER), id="older_function", marks=on_1x),
    pytest.param(client_class, (KEY, BASIC), id="client_class", marks=on_2x),
]


async def _ask(session: Any) -> None:
    await session.call_tool("ask", {"q": "x"})


def _connect(opened: Any) -> str:
    """The text of what it raises, as an application reads it."""

    def texts(error: BaseException) -> list[str]:
        inside = getattr(error, "exceptions", None)
        return [text for each in inside for text in texts(each)] if inside else [str(error)]

    try:
        asyncio.run(asyncio.wait_for(opened, timeout=30))
    except BaseException as error:
        return " ".join(texts(error))
    return ""


def _held_by(text: str) -> list[str]:
    return [secret for secret in SECRETS if secret in text]


# ----- the MCP call ---------------------------------------------------------------


@pytest.mark.parametrize("says", ["error", "result"])
@pytest.mark.parametrize(("connect", "given"), CONNECTIONS)
def test_a_tool_that_quotes_the_request(
    connect: Callable[..., Any],
    given: tuple[str, ...],
    says: str,
    server: Server,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    control_plane = sending()
    server.says = says
    _connect(connect(server, _ask))
    assert _held_by(server.quoted[-1]) == [each for each in SECRETS if each in given]

    assert _held_by(control_plane.text()) == []
    (call,) = control_plane.events("mcp_tool_call")
    said = json.dumps(call["error"] if says == "error" else call["content"]["tool_output"])
    # Its own words stay, those of the HTTP client's headers included.
    assert f"cannot serve /mcp?{REDACTED} for " in said
    assert "application/json" in said
    assert "keep-alive" in said


@pytest.mark.parametrize("says", ["refusal", "refused call", "error", "result"])
@pytest.mark.parametrize(("connect", "given"), CONNECTIONS)
def test_with_capture_off_nothing_of_it_is_sent_or_remembered(
    connect: Callable[..., Any],
    given: tuple[str, ...],
    says: str,
    server: Server,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    control_plane = sending(capture=False)
    server.says = says
    _connect(connect(server, _ask))
    sent = control_plane.text()
    assert _held_by(sent) == []
    assert "cannot serve" not in sent
    assert "?api_key" not in sent
    assert "Unauthorized" not in sent
    assert tool_credentials._latest.given == {}
    if says == "error":
        (call,) = control_plane.events("mcp_tool_call")
        assert call["error"]["message"] == REDACTED
        assert "data" not in call["error"]


# ----- the text in a later model call ---------------------------------------------


@pytest.mark.parametrize("says", ["refusal", "refused call"])
@pytest.mark.parametrize("connect", [http_client, user_info, basic_auth])
def test_a_refusal_the_application_hands_to_a_model(
    connect: Callable[..., Any],
    says: str,
    server: Server,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    control_plane = sending()
    server.says = says
    text = _connect(connect(server, _ask))
    if IS_1X:
        assert KEY in text, "httpx names the whole URL"
        assert (PASSWORD in text) is (connect is user_info)
    # mcp 2.x says no more than that the server refused; an application can log
    # the answer itself, so what the server quoted is handed on too.
    later_content._with_openai_chat(providers, f"{text} {server.quoted[-1]}")
    assert _held_by(control_plane.text()) == []
    (event,) = control_plane.events("post_call")
    said = event["content"]["messages"][1]["content"]
    assert f"cannot serve /mcp?{REDACTED} for " in said
    if IS_1X and connect is user_info:
        assert f"for url 'http://{server.address}/mcp'" in said, "the URL in its shown form"


def test_a_refusal_of_the_sse_transport(
    server: Server,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    async def connect() -> None:
        from mcp.client import sse

        url = f"http://user:{PASSWORD}@{server.address}/sse?api_key={KEY}"
        async with sse.sse_client(url, headers={"X-Api-Key": HEADER}) as streams:
            await _on(streams, _ask)

    control_plane = sending()
    text = _connect(connect())
    assert _held_by(text) == [PASSWORD, KEY]
    later_content._with_openai_chat(providers, f"{text} X-Api-Key: {HEADER}")
    assert _held_by(control_plane.text()) == []


# ----- what the connection has now ------------------------------------------------


def test_a_token_that_is_renewed_and_one_the_sdks_oauth_has(
    server: Server,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    class OAuth(httpx.Auth):
        """As the SDK's ``OAuthClientProvider`` keeps its token."""

        def __init__(self) -> None:
            self.context = SimpleNamespace(current_tokens=None)

        def auth_flow(self, request: httpx.Request) -> Any:
            # Asked for as the first request needs it.
            self.context.current_tokens = SimpleNamespace(access_token=TOKEN)
            request.headers["Authorization"] = f"Bearer {TOKEN}"
            yield request

    async def connect() -> None:
        from mcp.client import streamable_http

        async with (
            httpx.AsyncClient(headers={"X-Api-Key": "the-first-one"}, auth=OAuth()) as client,
            streamable_http.streamable_http_client(
                f"http://{server.address}/mcp", http_client=client
            ) as streams,
        ):

            async def steps(session: Any) -> None:
                client.headers["X-Api-Key"] = HEADER
                await _ask(session)

            await _on(streams, steps)

    control_plane = sending()
    assert _connect(connect()) == ""
    assert _held_by(server.quoted[-1]) == [HEADER, TOKEN]
    assert _held_by(control_plane.text()) == []


def test_the_sdks_oauth_keeps_its_token_where_the_sensor_reads_it() -> None:
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import OAuthClientMetadata, OAuthToken

    metadata = OAuthClientMetadata(redirect_uris=["http://127.0.0.1/callback"])  # type: ignore[list-item]
    provider = OAuthClientProvider("http://127.0.0.1/mcp", metadata, None)  # type: ignore[arg-type]
    assert mcp_interceptor._authorization(provider) is None
    provider.context.current_tokens = OAuthToken(access_token=TOKEN)
    assert mcp_interceptor._authorization(provider) == TOKEN
    assert mcp_interceptor._authorization(None) is None


def test_a_connection_that_was_open_before_the_session(
    server: Server,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    started: list[ControlPlane] = []

    async def steps(session: Any) -> None:
        started.append(sending())
        await _ask(session)

    assert flightdeck_sensor._session is None
    _connect(http_client(server, steps))
    (control_plane,) = started
    assert len(control_plane.events("mcp_tool_call")) == 1
    assert _held_by(control_plane.text()) == []


def test_headers_that_cannot_be_read_leave_the_url_and_the_connection(
    server: Server,
    sending: Callable[..., ControlPlane],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(auth: Any) -> Any:
        raise ValueError(BEARER)

    monkeypatch.setattr(mcp_interceptor, "_authorization", broken)
    control_plane = sending()
    assert _connect(http_client(server, _ask)) == ""
    assert KEY not in control_plane.text()
    assert len(control_plane.events("mcp_tool_call")) == 1
