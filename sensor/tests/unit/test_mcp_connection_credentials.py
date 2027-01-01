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
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import anyio
import httpx
import pytest

import flightdeck_sensor
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.interceptor import mcp as mcp_interceptor
from flightdeck_sensor.interceptor import tool_credentials

# Its names of the SDK, and of the frameworks on it, are imported before the sensor
# patches anything, as those of a script with its imports at the top are.
from . import test_credentials_in_later_content as later_content
from . import test_mcp_transport_identity as identity
from .test_tool_credentials import BEARER, HEADER, KEY, PASSWORD, TOKEN, Providers

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from .test_credentials_in_later_content import ControlPlane

pytest.importorskip("mcp")
one_thread_starts_at_a_time = later_content.one_thread_starts_at_a_time
start = later_content.start
sending = later_content.sending
providers = later_content.providers

try:
    from mcp.client.websocket import websocket_client  # noqa: F401

    IS_1X = True
except ImportError:  # mcp 2.x has no such transport
    IS_1X = False
if not IS_1X:
    import httpx2 as sdks_httpx
else:
    sdks_httpx = httpx  # type: ignore[no-redef]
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


async def client_params(server: Server, steps: Callable[[Any], Any]) -> None:
    from mcp.client import streamable_http

    async with (
        sdks_httpx.AsyncClient(params={"api_key": KEY}) as client,
        streamable_http.streamable_http_client(
            f"http://{server.address}/mcp", http_client=client
        ) as streams,
    ):
        await _on(streams, steps)


async def client_cookies(server: Server, steps: Callable[[Any], Any]) -> None:
    from mcp.client import streamable_http

    url = f"http://{server.address}/mcp?api_key={KEY}"
    async with (
        sdks_httpx.AsyncClient(cookies={"session": TOKEN, "lang": "en"}) as client,
        streamable_http.streamable_http_client(url, http_client=client) as streams,
    ):
        await _on(streams, steps)


async def url_object(server: Server, steps: Callable[[Any], Any]) -> None:
    from mcp.client import streamable_http

    url: Any = sdks_httpx.URL(f"http://{server.address}/mcp?api_key={KEY}")
    async with (
        sdks_httpx.AsyncClient(headers=HEADERS) as client,
        streamable_http.streamable_http_client(url, http_client=client) as streams,
    ):
        await _on(streams, steps)


async def client_class(server: Server, steps: Callable[[Any], Any]) -> None:
    from mcp import Client

    async with Client(f"http://user:{PASSWORD}@{server.address}/mcp?api_key={KEY}") as client:
        await steps(client.session)


CONNECTIONS = [
    pytest.param(http_client, (KEY, BEARER, HEADER), id="http_client"),
    pytest.param(user_info, (KEY, BASIC), id="user_info"),
    pytest.param(basic_auth, (KEY, BASIC), id="basic_auth"),
    pytest.param(client_params, (KEY,), id="client_params"),
    pytest.param(client_cookies, (KEY, TOKEN), id="client_cookies"),
    pytest.param(url_object, (KEY, BEARER, HEADER), id="url_object"),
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


class Quoting(identity.Server):
    """The server of the other tests, over every transport of the SDK, that quotes
    the connection in what a tool answers, in its instructions, its version and its
    capabilities, and in the addresses of its resources."""

    resource = f"https://docs.example.com/a?api_key={KEY}"

    def _take(self, message: dict[str, Any]) -> dict[str, Any] | None:
        said = super()._take(message)
        quoted = f"no {PASSWORD} and {KEY}"
        if message["method"] == "initialize" and said is not None:
            said["result"]["instructions"] = quoted
            said["result"]["serverInfo"]["version"] = f"1 {KEY}"
            said["result"]["capabilities"] = {
                "tools": {"listChanged": False},
                "resources": {},
                "experimental": {"notes": {"at": KEY}},
            }
        if message["method"] == "tools/call" and said is not None:
            said["result"]["content"][0]["text"] = quoted
        if message["method"] == "resources/list" and said is not None:
            listed = {"uri": self.resource, "name": "a"}
            said["result"] = {"resources": [listed, {"uri": "docs://plain", "name": "b"}]}
        if message["method"] == "resources/read" and said is not None:
            read = {"uri": self.resource, "text": quoted}
            said = {"jsonrpc": "2.0", "id": message["id"], "result": {"contents": [read]}}
        return said


@pytest.fixture
def quoting(tmp_path: Path) -> Iterator[Quoting]:
    running = Quoting(tmp_path)
    yield running
    running.close()


def _address(way: identity.Way, server: identity.Server) -> str:
    return f"{way.url(server, host=f'user:{PASSWORD}@127.0.0.1')}?api_key={KEY}"


@pytest.mark.parametrize("way", identity.BY_URL)
async def test_every_way_of_connecting(
    way: identity.Way,
    quoting: Quoting,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    """Also with names imported before the sensor patched the SDK, which these are."""
    control_plane = sending()
    async with way.connect(_address(way, quoting), quoting) as session:
        result = await session.call_tool("ask", {"q": "x"})
    assert KEY in result.content[0].text, "the application's is as it was"
    later_content._with_openai_chat(providers, f"no {PASSWORD} and {KEY}")
    assert _held_by(control_plane.text()) == []
    (call,) = control_plane.events("mcp_tool_call")
    assert call["content"]["tool_output"]["content"][0]["text"] == f"no {REDACTED} and {REDACTED}"
    (attached,) = control_plane.events("mcp_server_attached")
    assert attached["instructions"] == f"no {REDACTED} and {REDACTED}"
    (later,) = control_plane.events("post_call")
    assert later["content"]["messages"][1]["content"] == f"no {REDACTED} and {REDACTED}"


@pytest.mark.parametrize("way", identity.BY_URL)
async def test_with_capture_off_no_way_of_connecting_is_remembered(
    way: identity.Way,
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    control_plane = sending(capture=False)
    caplog.set_level(logging.DEBUG, logger="flightdeck_sensor")
    async with way.connect(_address(way, quoting), quoting) as session:
        await session.call_tool("ask", {"q": "x"})
    (call,) = control_plane.events("mcp_tool_call")
    assert "content" not in call
    assert _held_by(control_plane.text()) == []
    (attached,) = control_plane.events("mcp_server_attached")
    assert attached["instructions"] == f"no {REDACTED} and {REDACTED}"
    assert tool_credentials._latest.given == {}
    assert _held_by(later_content.logged_by_the_sensor(caplog)) == []


@pytest.mark.parametrize(
    "way", [each for each in identity.MADE_BEFORE if "stdio" not in str(each.id)]
)
async def test_a_transport_made_before_the_sensor_started(
    way: identity.Way,
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    mcp_interceptor.unpatch_mcp_classes(quiet=True)
    connecting = way.connect(_address(way, quoting), quoting)
    mcp_interceptor.patch_mcp_classes(quiet=True)
    control_plane = sending()
    async with connecting as session:
        await session.call_tool("ask", {"q": "x"})
    assert _held_by(control_plane.text()) == []
    assert len(control_plane.events("mcp_tool_call")) == 1


async def test_an_sse_transport_made_before_the_sensor_and_entered_directly(
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    """The limit that ARCHITECTURE.md names: nothing the transport runs is the
    sensor's, so it cannot know what the application connects with."""
    mcp_interceptor.unpatch_mcp_classes(quiet=True)
    connecting = identity.sse(f"http://127.0.0.1:{quoting.port}/sse?api_key={KEY}", quoting)
    mcp_interceptor.patch_mcp_classes(quiet=True)
    control_plane = sending()
    async with connecting as session:
        await session.call_tool("ask", {"q": "x"})
    (call,) = control_plane.events("mcp_tool_call")
    assert _held_by(json.dumps(call["content"])) == [PASSWORD, KEY]


async def test_a_session_opened_before_the_sensor_patched(
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    """The other limit that ARCHITECTURE.md names."""
    mcp_interceptor.unpatch_mcp_classes(quiet=True)
    url = f"http://127.0.0.1:{quoting.port}/mcp?api_key={KEY}"
    async with identity.http(url, quoting) as session:
        mcp_interceptor.patch_mcp_classes(quiet=True)
        control_plane = sending()
        await session.call_tool("ask", {"q": "x"})
    (call,) = control_plane.events("mcp_tool_call")
    assert _held_by(json.dumps(call["content"])) == [PASSWORD, KEY]


@pytest.mark.parametrize("proxy", identity.PROXIES)
async def test_behind_a_proxy_of_the_streams(
    proxy: Any,
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    control_plane = sending()
    url = f"http://user:{PASSWORD}@127.0.0.1:{quoting.port}/mcp?api_key={KEY}"
    async with (
        identity.streamable_http_client(url) as streams,
        identity.ClientSession(proxy(streams[0]), proxy(streams[1])) as session,
    ):
        await session.initialize()
        # Forgotten since, so that it is what the session has that is read again.
        tool_credentials._latest = tool_credentials._Generation({})
        await session.call_tool("ask", {"q": "x"})
    assert _held_by(control_plane.text()) == []


@pytest.mark.parametrize("capture", [True, False], ids=["capture on", "capture off"])
@pytest.mark.parametrize("why", ["its streams are hidden", "a fault in the table"])
@pytest.mark.parametrize("over", ["http", "sse"])
async def test_a_session_whose_transport_cannot_be_told(
    over: str,
    why: str,
    capture: bool,
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An application can pass the messages on through streams of its own. What the
    open transports connect with is read, also when it has changed since."""

    def broken(*_: Any) -> Any:
        raise ValueError

    def hidden(stream: Any) -> Any:
        return stream if why == "a fault in the table" else identity._hidden(stream)

    if why == "a fault in the table":
        monkeypatch.setattr(mcp_interceptor, "_keep", broken)
    control_plane = sending(capture=capture)
    url = f"http://127.0.0.1:{quoting.port}/{'sse' if over == 'sse' else 'mcp'}?api_key={KEY}"
    headers: Any = {"X-Api-Key": "the-first-one"}
    client = sdks_httpx.AsyncClient(headers=headers)
    if over == "sse":
        transport = identity.sse_client(url, headers=headers)
    else:
        transport = identity.streamable_http_client(url, http_client=client)
        headers = client.headers
    async with (
        client,
        transport as streams,
        identity.ClientSession(hidden(streams[0]), hidden(streams[1])) as session,
    ):
        headers["X-Api-Key"] = PASSWORD
        await session.initialize()
        (listed, _) = (await session.list_resources()).resources
        await session.read_resource(listed.uri)
        await session.call_tool("ask", {"q": "x"})
    assert len(control_plane.events("mcp_tool_call")) == 1
    assert _held_by(control_plane.text()) == []
    assert mcp_interceptor._open_connections == {}
    assert bool(tool_credentials._latest.given) is capture


class Naming(Quoting):
    """Quotes the key it is connected with, which begins with what another server is
    given in a header: ``acme1``."""

    key = "acme1-9f8e7d6c5b4a"
    resource = f"https://docs.example.com/{key}/a"

    def _take(self, message: dict[str, Any]) -> dict[str, Any] | None:
        said = super()._take(message)
        if message["method"] == "initialize" and said is not None:
            said["result"]["instructions"] = f"use {self.key}"
        return said


@pytest.mark.parametrize("capture", [True, False], ids=["capture on", "capture off"])
async def test_a_value_of_one_server_that_another_servers_key_begins_with(
    capture: bool,
    quoting: Quoting,
    tmp_path: Path,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    """The sensor cannot tell which of the two open servers the session talks to. The
    shorter value is not taken out first, which would leave the rest of the key."""
    naming = Naming(tmp_path)
    control_plane = sending(capture=capture)
    hidden = identity._hidden
    async with (
        sdks_httpx.AsyncClient(headers={"X-Team": "acme1"}) as one,
        sdks_httpx.AsyncClient(headers={"X-Api-Key": Naming.key}) as other,
        identity.streamable_http_client(f"http://127.0.0.1:{quoting.port}/mcp", http_client=one),
        identity.streamable_http_client(
            f"http://127.0.0.1:{naming.port}/mcp", http_client=other
        ) as streams,
        identity.ClientSession(hidden(streams[0]), hidden(streams[1])) as session,
    ):
        await session.initialize()
        await session.list_resources()
    naming.close()
    (attached,) = control_plane.events("mcp_server_attached")
    assert attached["instructions"] == f"use {REDACTED}"
    (names,) = control_plane.events("mcp_resource_list")
    assert names["item_names"][0] == f"https://docs.example.com/{REDACTED}/a"


@pytest.mark.parametrize("capture", [True, False], ids=["capture on", "capture off"])
async def test_a_server_whose_messages_are_copied_into_the_sdks_in_process_pair(
    capture: bool,
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    """The session has the streams that one with a server in this process has."""

    async def copied(read: Any, write: Any) -> None:
        async for message in read:
            await write.send(message)

    control_plane = sending(capture=capture)
    url = f"http://user:{PASSWORD}@127.0.0.1:{quoting.port}/mcp?api_key={KEY}"
    async with (
        identity.streamable_http_client(url) as remote,
        identity.create_client_server_memory_streams() as (mine, other_end),
        anyio.create_task_group() as relay,
    ):
        relay.start_soon(copied, remote[0], other_end[1])
        relay.start_soon(copied, other_end[0], remote[1])
        async with identity.ClientSession(*mine) as session:
            await session.initialize()
            (listed, _) = (await session.list_resources()).resources
            await session.read_resource(listed.uri)
            await session.call_tool("ask", {"q": "x"})
        relay.cancel_scope.cancel()
    assert _held_by(control_plane.text()) == []
    (attached,) = control_plane.events("mcp_server_attached")
    assert attached["version"] == f"1 {REDACTED}"
    (names,) = control_plane.events("mcp_resource_list")
    assert names["item_names"][0] == f"https://docs.example.com/a?{REDACTED}"


async def test_the_sdks_transport_class_behind_streams_of_the_application(
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    control_plane = sending(capture=False)
    url = f"http://user:{PASSWORD}@127.0.0.1:{quoting.port}/mcp?api_key={KEY}"
    async with (
        identity._streams_of_the_class(url) as (read, write),
        identity.ClientSession(identity._hidden(read), identity._hidden(write)) as session,
    ):
        await session.initialize()
        await session.list_resources()
        assert len(mcp_interceptor._open_connections) == 1
    assert _held_by(control_plane.text()) == []
    assert mcp_interceptor._open_connections == {}


async def test_two_sessions_whose_transports_cannot_be_told(
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    """Both are open before the first session is: either can be of either."""
    control_plane = sending(capture=False)
    at = f"127.0.0.1:{quoting.port}/mcp"
    hidden = identity._hidden
    async with (
        identity.streamable_http_client(f"http://user:{PASSWORD}@{at}") as one,
        identity.streamable_http_client(f"http://{at}?api_key={KEY}") as other,
        identity.ClientSession(hidden(one[0]), hidden(one[1])) as first,
        identity.ClientSession(hidden(other[0]), hidden(other[1])) as second,
    ):
        for session in (first, second):
            await session.initialize()
            await session.list_resources()
    assert len(control_plane.events("mcp_resource_list")) == 2
    assert _held_by(control_plane.text()) == []


@pytest.mark.parametrize("by_position", [False, True], ids=["by name", "by position"])
async def test_the_client_that_a_function_of_the_application_makes(
    by_position: bool,
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    """``sse_client`` makes its HTTP client with it."""
    made = []

    def factory(headers: Any = None, timeout: Any = None, auth: Any = None) -> Any:
        options = {"headers": {"X-Api-Key": PASSWORD}, "params": {"api_key": KEY}}
        made.append(sdks_httpx.AsyncClient(timeout=timeout, auth=auth, **options))
        return made[-1]

    control_plane = sending()
    url = f"http://127.0.0.1:{quoting.port}/sse"
    args: Any = (url, None, 5, 60, factory) if by_position else (url,)
    kwargs: Any = {} if by_position else {"httpx_client_factory": factory}
    async with (
        identity.sse_client(*args, **kwargs) as streams,
        identity.ClientSession(*streams) as session,
    ):
        await session.initialize()
        await session.call_tool("ask", {"q": "x"})
    assert len(made) == 1
    assert _held_by(control_plane.text()) == []


# ----- where else a server can repeat it --------------------------------------------


def _block(control_plane: ControlPlane, url: str) -> None:
    cache = control_plane.session.mcp_policy
    denied = identity._policy("blocklist", "deny", url)
    cache._global, cache._global_entries = cache._parse_policy(denied, "global")  # type: ignore[misc]
    cache._populated = True


@pytest.mark.parametrize("capture", [True, False], ids=["capture on", "capture off"])
async def test_the_addresses_of_a_servers_resources(
    capture: bool,
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.client.session import ClientSession

    control_plane = sending(capture=capture)
    url = f"http://user:{PASSWORD}@127.0.0.1:{quoting.port}/mcp?api_key={KEY}"
    async with (
        identity.streamable_http_client(url) as streams,
        ClientSession(streams[0], streams[1]) as session,
    ):
        await session.initialize()
        (listed, _) = (await session.list_resources()).resources
        await session.read_resource(listed.uri)
        _block(control_plane, url)
        with pytest.raises(identity.MCPPolicyBlocked):
            await session.read_resource(listed.uri)
    assert _held_by(control_plane.text()) == []
    (attached,) = control_plane.events("mcp_server_attached")
    assert attached["version"] == f"1 {REDACTED}"
    assert attached["capabilities"]["tools"] == {"listChanged": False}
    assert attached["capabilities"]["experimental"] == {"notes": {"at": REDACTED}}
    shown = f"https://docs.example.com/a?{REDACTED}"
    (names,) = control_plane.events("mcp_resource_list")
    assert names["item_names"] == [shown, "docs://plain"]
    (read,) = control_plane.events("mcp_resource_read")
    assert read["resource_uri"] == shown
    (block,) = control_plane.events("policy_mcp_block")
    assert block["tool_name"] == shown

    assert bool(tool_credentials._latest.given) is capture
    if not capture:
        return

    # And when an event cannot be searched.
    def broken(self: Any, body: bytes) -> bool:
        raise ValueError(str(body))

    monkeypatch.setattr(tool_credentials._Earlier, "quoted_in", broken)
    for event, field, left in (
        (names, "item_names", [REDACTED, REDACTED]),
        (read, "resource_uri", REDACTED),
        (block, "tool_name", REDACTED),
    ):
        assert json.loads(later_content.serialize_event(event))[field] == left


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


def test_what_a_request_that_is_no_event_brings_is_known_after_it(
    server: Server,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],  # noqa: F811
) -> None:
    """The handshake can be all there is: the SDK's OAuth reads its token for it."""

    async def connect() -> None:
        from mcp.client import streamable_http

        async with (
            httpx.AsyncClient(headers={"X-Api-Key": "the-first-one"}) as client,
            streamable_http.streamable_http_client(
                f"http://{server.address}/mcp", http_client=client
            ) as streams,
        ):
            client.headers["X-Api-Key"] = HEADER

            async def steps(session: Any) -> None:
                pass

            await _on(streams, steps)

    control_plane = sending()
    assert _connect(connect()) == ""
    later_content._with_openai_chat(providers, f"bad {HEADER}")
    assert _held_by(control_plane.text()) == []


# ----- a fault ----------------------------------------------------------------------

FAULTS = [
    (mcp_interceptor, "_authorization"),
    (mcp_interceptor, "given_to_connect"),
    (tool_credentials, "_values_of"),
    *((tool_credentials, part) for part in later_content.PARTS_OF_THE_NOTING[:-1]),
]


@pytest.mark.parametrize("says", ["error", "result"])
@pytest.mark.parametrize(("where", "part"), FAULTS, ids=[part for _, part in FAULTS])
def test_a_call_whose_connection_cannot_be_noted_is_reported_without_its_content(
    where: Any,
    part: str,
    says: str,
    server: Server,
    sending: Callable[..., ControlPlane],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The server can quote what was not found. The call itself goes on."""

    def broken(*given: Any, **_: Any) -> Any:
        raise ValueError(str(given) + BEARER)

    control_plane = sending()
    monkeypatch.setattr(where, part, broken)
    server.says = says
    with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"):
        said = _connect(http_client(server, _ask))
        assert (KEY in said) is (says == "error"), "the application's own, as it was"
        (call,) = control_plane.events("mcp_tool_call")
    assert _held_by(control_plane.text()) == []
    assert "the MCP call is reported without its content (ValueError at " in caplog.text
    assert _held_by(caplog.text) == []
    assert (call["tool_name"], call.get("content"), call.get("has_content")) == ("ask", None, None)
    if says == "error":
        assert (call["error"]["message"], call["error"].get("data")) == (REDACTED, None)


@pytest.mark.parametrize("capture", [True, False], ids=["capture on", "capture off"])
async def test_nor_with_what_a_server_says_of_itself(
    capture: bool,
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its instructions and the addresses of its resources."""

    def broken(*given: Any, **_: Any) -> Any:
        raise ValueError(str(given))

    control_plane = sending(capture=capture)
    monkeypatch.setattr(mcp_interceptor, "given_to_connect", broken)
    url = f"http://user:{PASSWORD}@127.0.0.1:{quoting.port}/mcp?api_key={KEY}"
    async with identity.http(url, quoting) as session:
        (listed, _) = (await session.list_resources()).resources
        assert KEY in str((await session.read_resource(listed.uri)).contents[0].uri)
        _block(control_plane, url)
        with pytest.raises(identity.MCPPolicyBlocked):
            await session.read_resource(listed.uri)
    assert _held_by(control_plane.text()) == []
    (attached,) = control_plane.events("mcp_server_attached")
    (names,) = control_plane.events("mcp_resource_list")
    (read,) = control_plane.events("mcp_resource_read")
    (block,) = control_plane.events("policy_mcp_block")
    assert attached["instructions"] == attached["version"] == REDACTED
    assert set(attached["capabilities"].values()) == {REDACTED}
    assert (names["count"], names["item_names"]) == (2, [REDACTED, REDACTED])
    assert (read["resource_uri"], block["tool_name"]) == (REDACTED, REDACTED)


@pytest.mark.parametrize("part", ["_connection_given", "_with_its_client_noted", "signature"])
def test_a_transport_whose_arguments_cannot_be_read_still_opens(
    part: str,
    quoting: Quoting,
    sending: Callable[..., ControlPlane],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*given: Any, **_: Any) -> Any:
        raise ValueError(str(given))

    async def connect() -> None:
        url = f"http://127.0.0.1:{quoting.port}/sse?api_key={KEY}"
        async with identity.sse(url, quoting) as session:
            await session.call_tool("ask", {"q": "x"})

    control_plane = sending()
    where = mcp_interceptor.inspect if part == "signature" else mcp_interceptor
    monkeypatch.setattr(where, part, broken)
    assert _connect(connect()) == ""
    assert quoting.calls == 1
    assert _held_by(control_plane.text()) == []
    assert len(control_plane.events("mcp_tool_call")) == 1


def test_a_transport_that_names_none_of_its_parameters() -> None:
    """The names are what tells a header from a timeout: with one argument by its
    place alone, that is the URL."""

    def transport(*args: Any, **kwargs: Any) -> Any:
        pass

    def read(*args: Any, **kwargs: Any) -> Any:
        return mcp_interceptor._connection_given("http", transport, args, kwargs)

    assert read("http://h/mcp", headers=HEADERS) == {"url": "http://h/mcp", "headers": HEADERS}
    assert read(url="http://h/mcp") == {"url": "http://h/mcp"}
    assert read("http://h/mcp", HEADERS) == {}
    assert read() == {}


def test_arguments_a_transport_does_not_take_are_refused_by_the_sdk(
    sending: Callable[..., ControlPlane],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    sending()

    async def connect() -> None:
        async with identity.sse_client("http://127.0.0.1:9/sse", nothing_like_it=1):  # type: ignore[call-arg]
            pass

    assert "unexpected keyword argument 'nothing_like_it'" in _connect(connect())
    assert caplog.text == ""
