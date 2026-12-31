"""The server behind each transport of the installed mcp, and the policy on it.

A policy entry names a server by its URL or its command, so a server whose
address the sensor does not see is on no list: one on the blocklist is let
through, and one on the allowlist is not. The sensor learns the address from the
SDK's transports, whose insides change from release to release.

So these tests open the installed SDK's own ``ClientSession`` over each of its
transports, to a server on this machine that counts the tool calls that reach
it, and run on every mcp the suite is installed with. The names at the top are
imported before the sensor patches anything, as those of a script with its
imports at the top and of the frameworks are.
"""

from __future__ import annotations

import contextlib
import importlib
import inspect
import json
import logging
import pkgutil
import queue
import subprocess
import sys
import textwrap
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import MagicMock

import pytest

pytest.importorskip("mcp")

import mcp.client
from mcp import ClientSession, ClientSessionGroup, StdioServerParameters, stdio_client
from mcp.client.session_group import SseServerParameters, StreamableHttpParameters
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

import flightdeck_sensor
from flightdeck_sensor.core.exceptions import MCPPolicyBlocked
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import SensorConfig
from flightdeck_sensor.interceptor import mcp as mcp_interceptor
from flightdeck_sensor.transport.client import ControlPlaneClient

try:
    from mcp.client.websocket import websocket_client
except ImportError:  # mcp 2.x has no such transport
    websocket_client = None  # type: ignore[assignment]
try:
    from mcp.client.streamable_http import streamablehttp_client
except ImportError:  # nor the older name
    streamablehttp_client = None  # type: ignore[assignment]
try:
    from mcp import Client
except ImportError:  # which mcp 1.x does not have
    Client = None  # type: ignore[assignment,misc]
# Two frameworks that hold the transports by name themselves.
try:
    from agents.mcp import MCPServerSse, MCPServerStreamableHttp
except ImportError:
    MCPServerSse = MCPServerStreamableHttp = None  # type: ignore[assignment,misc]
try:
    from langchain_mcp_adapters.sessions import create_session
except ImportError:
    create_session = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator
    from pathlib import Path

# ----- the server ------------------------------------------------------------------


def _answer(message: dict[str, Any]) -> dict[str, Any] | None:
    """What a server with one tool answers; None to a notification."""
    if "id" not in message:
        return None
    said: dict[str, Any] = {"error": {"code": -32601, "message": "no such method"}}
    if message["method"] == "initialize":
        said = {
            "result": {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "docs", "version": "1"},
            }
        }
    elif message["method"] == "tools/call":
        said = {"result": {"content": [{"type": "text", "text": "answered"}]}}
    elif message["method"] in ("tools/list", "prompts/list", "resources/list"):
        kind = message["method"].partition("/")[0]
        said = {"result": {kind: []}}
    return {"jsonrpc": "2.0", "id": message["id"], **said}


# The same server for the transport that starts it: it counts in a file.
_STDIO_SERVER = f"""
import json, sys
from typing import Any
{textwrap.dedent(inspect.getsource(_answer))}
for line in sys.stdin:
    message = json.loads(line)
    if message.get("method") == "tools/call":
        with open(sys.argv[1], "a") as calls:
            calls.write("x")
    said = _answer(message)
    if said is not None:
        print(json.dumps(said), flush=True)
"""


class Server:
    """The server, over every transport of the SDK. ``calls`` counts the tool
    calls that reached it."""

    def __init__(self, folder: Path) -> None:
        self._calls = 0
        self._counted = folder / "calls"
        self._script = folder / "server.py"
        self._script.write_text(f"from __future__ import annotations\n{_STDIO_SERVER}")
        # What the SSE stream that is open is to say.
        self._said: queue.Queue[dict[str, Any] | None] = queue.Queue()
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                said = server._take(message)
                if self.path.startswith("/messages"):
                    if said is not None:
                        server._said.put(said)
                    self._send(202, None)
                else:
                    self._send(202 if said is None else 200, said)

            def do_GET(self) -> None:
                if not self.path.lower().startswith("/sse"):
                    self._send(405, None)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b"event: endpoint\r\ndata: /messages\r\n\r\n")
                self.wfile.flush()
                while (said := server._said.get()) is not None:
                    self.wfile.write(f"event: message\r\ndata: {json.dumps(said)}\r\n\r\n".encode())
                    self.wfile.flush()

            def do_DELETE(self) -> None:
                self._send(200, None)

            def _send(self, status: int, body: dict[str, Any] | None) -> None:
                data = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: Any) -> None:
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._http.daemon_threads = True
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        self.port = self._http.server_port
        self.command = StdioServerParameters(
            command=sys.executable, args=[str(self._script), str(self._counted)]
        )
        self._websocket: Any = None
        self.websocket_port = 0
        if websocket_client is not None:
            from websockets.sync.server import serve

            self._websocket = serve(
                self._speak,
                "127.0.0.1",
                0,
                subprotocols=["mcp"],  # type: ignore[list-item]
            )
            self.websocket_port = self._websocket.socket.getsockname()[1]
            threading.Thread(target=self._websocket.serve_forever, daemon=True).start()

    def _take(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if message.get("method") == "tools/call":
            self._calls += 1
        return _answer(message)

    def _speak(self, connection: Any) -> None:
        for text in connection:
            said = self._take(json.loads(text))
            if said is not None:
                connection.send(json.dumps(said))

    @property
    def calls(self) -> int:
        counted = self._counted.read_text() if self._counted.exists() else ""
        return self._calls + len(counted)

    def close(self) -> None:
        self._said.put(None)
        self._http.shutdown()
        self._http.server_close()
        if self._websocket is not None:
            self._websocket.shutdown()


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    running = Server(tmp_path)
    yield running
    running.close()


# ----- how an application connects --------------------------------------------------
#
# Each opens a session to the URL, or with the command, it is given.


@asynccontextmanager
async def _over(streams_of: Any) -> AsyncIterator[Any]:
    async with streams_of as streams, ClientSession(streams[0], streams[1]) as session:
        await session.initialize()
        yield session


def http(url: str, _server: Server) -> Any:
    return _over(streamable_http_client(url))


def http_by_its_older_name(url: str, _server: Server) -> Any:
    return _over(streamablehttp_client(url))


def sse(url: str, _server: Server) -> Any:
    return _over(sse_client(url))


def websocket(url: str, _server: Server) -> Any:
    return _over(websocket_client(url))


def stdio(_url: str, server: Server) -> Any:
    return _over(stdio_client(server.command))


@asynccontextmanager
async def _in_a_group(parameters: Any) -> AsyncIterator[Any]:
    async with ClientSessionGroup() as group:
        yield await group.connect_to_server(parameters)


def group_http(url: str, _server: Server) -> Any:
    return _in_a_group(StreamableHttpParameters(url=url))


def group_sse(url: str, _server: Server) -> Any:
    return _in_a_group(SseServerParameters(url=url))


def group_stdio(_url: str, server: Server) -> Any:
    return _in_a_group(server.command)


@asynccontextmanager
async def _of_a_client(target: Any) -> AsyncIterator[Any]:
    async with Client(target) as client:
        yield client.session


def client_url(url: str, _server: Server) -> Any:
    return _of_a_client(url)


def client_transport(url: str, _server: Server) -> Any:
    return _of_a_client(streamable_http_client(url))


def client_stdio(_url: str, server: Server) -> Any:
    return _of_a_client(server.command)


@asynccontextmanager
async def _of_an_agents_server(running: Any) -> AsyncIterator[Any]:
    async with running:
        yield running.session


def agents_http(url: str, _server: Server) -> Any:
    return _of_an_agents_server(MCPServerStreamableHttp({"url": url}))


def agents_sse(url: str, _server: Server) -> Any:
    return _of_an_agents_server(MCPServerSse({"url": url}))


@asynccontextmanager
async def _of_the_adapters(connection: Any) -> AsyncIterator[Any]:
    async with create_session(connection) as session:
        await session.initialize()
        yield session


def langchain_http(url: str, _server: Server) -> Any:
    return _of_the_adapters({"transport": "streamable_http", "url": url})


def langchain_sse(url: str, _server: Server) -> Any:
    return _of_the_adapters({"transport": "sse", "url": url})


class Way(NamedTuple):
    connect: Callable[[str, Server], Any]
    transport: str
    scheme: str = "http"
    path: str = "/mcp"

    def url(self, server: Server, host: str = "127.0.0.1", path: str = "") -> str:
        port = server.websocket_port if self.scheme == "ws" else server.port
        return f"{self.scheme}://{host}:{port}{self.path}{path}"


on_1x = pytest.mark.skipif(streamablehttp_client is None, reason="mcp 1.x only")
with_websocket = pytest.mark.skipif(websocket_client is None, reason="this mcp has no websocket")
on_2x = pytest.mark.skipif(Client is None, reason="mcp 2.x only")


with_agents = pytest.mark.skipif(MCPServerSse is None, reason="openai-agents is not installed")
with_langchain = pytest.mark.skipif(create_session is None, reason="no langchain-mcp-adapters")

BY_URL = [
    pytest.param(Way(http, "http"), id="http"),
    pytest.param(Way(http_by_its_older_name, "http"), id="http by its older name", marks=on_1x),
    pytest.param(Way(sse, "sse", path="/sse"), id="sse"),
    pytest.param(Way(websocket, "websocket", "ws"), id="websocket", marks=with_websocket),
    pytest.param(Way(group_http, "http"), id="group, http"),
    pytest.param(Way(group_sse, "sse", path="/sse"), id="group, sse"),
    pytest.param(Way(client_url, "http"), id="Client, URL", marks=on_2x),
    pytest.param(Way(client_transport, "http"), id="Client, transport", marks=on_2x),
    pytest.param(Way(agents_http, "http"), id="Agents SDK, http", marks=with_agents),
    pytest.param(Way(agents_sse, "sse", path="/sse"), id="Agents SDK, sse", marks=with_agents),
    pytest.param(Way(langchain_http, "http"), id="LangChain, http", marks=with_langchain),
    pytest.param(Way(langchain_sse, "sse", path="/sse"), id="LangChain, sse", marks=with_langchain),
]
BY_COMMAND = [
    pytest.param(Way(stdio, "stdio"), id="stdio"),
    pytest.param(Way(group_stdio, "stdio"), id="group, stdio"),
    pytest.param(Way(client_stdio, "stdio"), id="Client, stdio", marks=on_2x),
]


# ----- the sensor --------------------------------------------------------------------


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Session]]:
    """Starts a session that holds MCP calls to a policy, given as the API
    answers it."""

    def begin(policy: dict[str, Any] | None = None, *, uncertain: bool = False) -> Session:
        config = SensorConfig(
            server="http://localhost:9999",
            token="tok",
            agent_flavor="mcp-identity",
            agent_type="production",
            quiet=True,
            mcp_block_on_uncertainty=uncertain,
        )
        client = MagicMock(spec=ControlPlaneClient)
        client.post_event.return_value = (None, False)
        session = Session(config, client, event_queue=MagicMock())
        if policy is not None:
            cache = session.mcp_policy
            cache._global, cache._global_entries = cache._parse_policy(policy, "global")  # type: ignore[misc]
            cache._populated = True
        monkeypatch.setattr(flightdeck_sensor, "_session", session)
        mcp_interceptor.patch_mcp_classes(quiet=True)
        return session

    yield begin
    mcp_interceptor.unpatch_mcp_classes(quiet=True)
    assert mcp_interceptor._open_streams == {}, "every transport has closed"


def _policy(mode: str, kind: str, server_url: str) -> dict[str, Any]:
    entry = {
        "id": "entry-1",
        "fingerprint": "f1",
        "server_url": server_url,
        "server_name": "docs",
        "entry_kind": kind,
        "enforcement": "block" if kind == "deny" else None,
    }
    return {"id": "policy-1", "scope": "global", "mode": mode, "entries": [entry]}


def _sent(session: Session, *event_types: str) -> list[dict[str, Any]]:
    events = [c.args[0] for c in session.event_queue.enqueue.call_args_list]  # type: ignore[attr-defined]
    return [event for event in events if event["event_type"] in event_types]


async def _call(way: Way, url: str, server: Server) -> MCPPolicyBlocked | None:
    """Connects, calls the tool, and returns the refusal, if it is refused: of
    the call or, in a group, of the lists it asks for as it connects."""
    refused = None
    try:
        async with way.connect(url, server) as session:
            try:
                await session.call_tool("ask", {"q": "x"})
            except MCPPolicyBlocked as refusal:
                refused = refusal
    except MCPPolicyBlocked as refusal:
        refused = refusal
    return refused


def _command_of(server: Server) -> str:
    return " ".join([server.command.command, *server.command.args])


# ----- who the server is ---------------------------------------------------------------


@pytest.mark.parametrize("way", BY_URL + BY_COMMAND)
async def test_a_session_knows_its_server(
    way: Way, server: Server, start: Callable[..., Session]
) -> None:
    session = start()
    url = way.url(server)
    is_command = way.transport == "stdio"
    async with way.connect(url, server) as connected:
        await connected.call_tool("ask", {})
        address = mcp_interceptor._server_address(connected, "docs")
    assert address == ((_command_of(server), "command") if is_command else (url, "url"))
    (attached,) = _sent(session, "mcp_server_attached")
    assert attached["server_url_canonical"] == (
        f"stdio://{_command_of(server)}" if is_command else url
    )
    assert attached["transport"] == way.transport
    (call,) = _sent(session, "mcp_tool_call")
    assert call["transport"] == way.transport


# A script of its own, with its imports where most have them and where the sensor
# is told of each: what it prints is what the sensor makes of the server.
_SCRIPT = """
import asyncio, sys
{first}
import flightdeck_sensor
from flightdeck_sensor.interceptor import mcp as interceptor
flightdeck_sensor.init(server="http://127.0.0.1:9/ingest", token="t", quiet=True)
flightdeck_sensor.patch(providers=["mcp"], quiet=True)
{last}

async def main():
    for transport, url in ((streamable_http_client, sys.argv[1]), (sse_client, sys.argv[2])):
        async with transport(url) as streams, ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            print(interceptor._server_address(session, "?"))
    async with ClientSessionGroup() as group:
        session = await group.connect_to_server(StreamableHttpParameters(url=sys.argv[1]))
        print(interceptor._server_address(session, "?"))

asyncio.run(main())
"""
_IMPORTS = """
from mcp import ClientSession, ClientSessionGroup
from mcp.client.session_group import StreamableHttpParameters
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
"""
# The imports, a session's first posts to an address nothing answers at, and the
# connections; an idle machine takes three seconds.
_SCRIPT_TIMEOUT_SECS = 120


@pytest.mark.parametrize("imports", ["first", "last"])
def test_a_script_that_imports_mcp_before_or_after_the_sensor_patches(
    imports: str, server: Server
) -> None:
    where = {"first": "", "last": "", imports: _IMPORTS}
    by_http, by_sse = (f"http://127.0.0.1:{server.port}/{path}" for path in ("mcp", "sse"))
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT.format(**where), by_http, by_sse],
        capture_output=True,
        text=True,
        timeout=_SCRIPT_TIMEOUT_SECS,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [str((url, "url")) for url in (by_http, by_sse, by_http)]


def test_every_transport_of_the_installed_mcp_is_looked_at() -> None:
    known = {(module, name) for module, name, _label in mcp_interceptor._TRANSPORT_PATCHES}
    there = set()
    for info in pkgutil.iter_modules(mcp.client.__path__, "mcp.client."):
        if info.name.rpartition(".")[2].startswith("__"):
            continue
        module = importlib.import_module(info.name)
        there |= {
            (info.name, name)
            for name, value in vars(module).items()
            if name.endswith("_client")
            and getattr(value, "__module__", None) == info.name
            and mcp_interceptor._generator_cell(value) is not None
        }
    assert ("mcp.client.streamable_http", "streamable_http_client") in there
    assert there - known == set(), "a transport the sensor does not know"


async def test_two_connections_at_once_and_one_after_them(
    server: Server, start: Callable[..., Session], tmp_path: Path
) -> None:
    """Each session has its own server's address, also where the streams of a
    closed one could have lent theirs."""
    start()
    folder = tmp_path / "another"
    folder.mkdir()
    another = Server(folder)
    address = mcp_interceptor._server_address
    try:
        first, second = (Way(http, "http").url(each) for each in (server, another))
        async with http(first, server) as one, http(second, another) as other:
            assert address(one, "docs") == (first, "url")
            assert address(other, "docs") == (second, "url")
            assert len(mcp_interceptor._open_streams) == 2
        for url in (first, second, first) * 5:
            async with http(url, server) as next_one:
                assert address(next_one, "docs") == (url, "url")
                assert len(mcp_interceptor._open_streams) == 1
    finally:
        another.close()


async def test_a_connection_that_fails_leaves_nothing_behind(
    server: Server, start: Callable[..., Session]
) -> None:
    start()
    with contextlib.suppress(Exception):
        async with _over(streamable_http_client(f"http://127.0.0.1:{server.port}/mcp")):
            raise ValueError("the application's own")
    with contextlib.suppress(BaseException):
        async with _over(sse_client("http://127.0.0.1:9/sse")):
            pass
    assert mcp_interceptor._open_streams == {}


async def test_a_url_that_is_no_text(server: Server, start: Callable[..., Session]) -> None:
    """httpx takes a URL object of its own, whatever the SDK's types say."""
    import httpx

    start()
    url = f"http://127.0.0.1:{server.port}/mcp"
    async with _over(streamable_http_client(httpx.URL(url))) as session:  # type: ignore[arg-type]
        assert mcp_interceptor._server_address(session, "docs") == (url, "url")


def test_unpatch_leaves_the_transports_as_they_were() -> None:
    factories = [streamable_http_client, sse_client, stdio_client]
    before = [mcp_interceptor._generator_cell(factory).cell_contents for factory in factories]
    mcp_interceptor.patch_mcp_classes(quiet=True)
    try:
        during = [mcp_interceptor._generator_cell(factory).cell_contents for factory in factories]
    finally:
        mcp_interceptor.unpatch_mcp_classes(quiet=True)
    after = [mcp_interceptor._generator_cell(factory).cell_contents for factory in factories]
    assert all(b is a for b, a in zip(before, after, strict=True))
    assert all(b is not d for b, d in zip(before, during, strict=True))


# ----- the policy ------------------------------------------------------------------------


@pytest.mark.parametrize("uncertain", [False, True], ids=["", "block on uncertainty"])
@pytest.mark.parametrize("way", BY_URL + BY_COMMAND)
async def test_a_server_on_the_blocklist_is_blocked(
    way: Way, uncertain: bool, server: Server, start: Callable[..., Session]
) -> None:
    url = way.url(server)
    named = f"stdio://{_command_of(server)}" if way.transport == "stdio" else url
    session = start(_policy("blocklist", "deny", named), uncertain=uncertain)

    refusal = await _call(way, url, server)

    assert refusal is not None
    assert refusal.decision_path == "global_entry"
    assert server.calls == 0, "the call did not reach it"
    blocks = _sent(session, "policy_mcp_block")
    assert {event["server_url"] for event in blocks} == {named}
    assert {event["transport"] for event in blocks} == {way.transport}
    assert blocks[-1]["policy_decision"]["matched_entry_id"] == "entry-1"


@pytest.mark.parametrize("way", BY_URL + BY_COMMAND)
async def test_a_server_on_the_allowlist_is_allowed(
    way: Way, server: Server, start: Callable[..., Session]
) -> None:
    url = way.url(server)
    named = f"stdio://{_command_of(server)}" if way.transport == "stdio" else url
    session = start(_policy("allowlist", "allow", named))
    assert await _call(way, url, server) is None
    assert server.calls == 1
    assert _sent(session, "policy_mcp_block", "policy_mcp_warn") == []


# What the application connects to and what the entry names, after the port, and
# the host of each; whether they are one server (ARCHITECTURE.md, MCP Protection
# Policy > Identity model). The port is never the scheme's own here.
SPELLINGS = [
    pytest.param("localhost", "", "localhost", "", True, id="as it is"),
    pytest.param("LOCALHOST", "", "localhost", "", True, id="host in capitals"),
    pytest.param("localhost", "?key=1", "localhost", "", True, id="query"),
    pytest.param("user:pw@localhost", "", "localhost", "", True, id="user-info"),
    pytest.param("localhost", "/", "localhost", "/", True, id="slash in both"),
    pytest.param("localhost", "/", "localhost", "", False, id="slash in one"),
]


@pytest.mark.parametrize(("host", "path", "entry_host", "entry_path", "same"), SPELLINGS)
@pytest.mark.parametrize("way", BY_URL)
async def test_an_entry_names_the_server_however_the_url_is_written(
    way: Way,
    host: str,
    path: str,
    entry_host: str,
    entry_path: str,
    same: bool,
    server: Server,
    start: Callable[..., Session],
) -> None:
    named = way.url(server, entry_host, entry_path)
    start(_policy("blocklist", "deny", named))
    refusal = await _call(way, way.url(server, host, path), server)
    assert (refusal is not None) is same
    assert server.calls == (0 if same else 1)


async def test_the_port_tells_two_servers_apart(
    server: Server, start: Callable[..., Session]
) -> None:
    start(_policy("blocklist", "deny", "http://127.0.0.1/mcp"))
    assert await _call(Way(http, "http"), f"http://127.0.0.1:{server.port}/mcp", server) is None
    assert server.calls == 1


# ----- when it cannot tell ---------------------------------------------------------------

NO_SERVER = "tell which server an MCP session talks to"


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The sensor's own."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and record.name.startswith("flightdeck_sensor")
    ]


class _Tee:
    """A read stream of the application's own over the transport's, for a log."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    async def __aenter__(self) -> _Tee:
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._stream.__aexit__(*exc)

    def __aiter__(self) -> Any:
        return self._stream.__aiter__()


async def test_a_session_that_has_lost_its_servers_address_says_so(
    server: Server, start: Callable[..., Session], caplog: pytest.LogCaptureFixture
) -> None:
    start()
    url = f"http://127.0.0.1:{server.port}/mcp?api_key=PLANTED-7f3a"
    async with (
        streamable_http_client(url) as streams,
        ClientSession(_Tee(streams[0]), streams[1]) as session,  # type: ignore[arg-type]
    ):
        await session.initialize()
        await session.call_tool("ask", {})
    (line,) = _lines(caplog)
    assert NO_SERVER in line
    assert "(UnidentifiedServerError at interceptor/mcp.py:" in line
    assert "PLANTED" not in caplog.text
    assert str(server.port) not in line


async def test_a_connection_from_before_the_sensor_says_so(
    server: Server, start: Callable[..., Session], caplog: pytest.LogCaptureFixture
) -> None:
    """Its calls are held to the policy as those of a server with no address."""
    async with http(f"http://127.0.0.1:{server.port}/mcp", server) as session:
        started = start()
        await session.call_tool("ask", {})
        await session.call_tool("ask", {})
    assert len(_sent(started, "mcp_tool_call")) == 2
    (line,) = _lines(caplog)
    assert "tell which server an MCP session talks to that was made before patch()" in line
    assert "(UnidentifiedServerError)" in line


async def test_a_session_that_takes_no_attribute_says_so(
    server: Server, start: Callable[..., Session], caplog: pytest.LogCaptureFixture
) -> None:
    """As mcp 2.x's streams do not."""
    start()

    class Fixed(ClientSession):
        def __setattr__(self, name: str, value: Any) -> None:
            if name.startswith("_flightdeck"):
                raise AttributeError(name)
            super().__setattr__(name, value)

    url = f"http://127.0.0.1:{server.port}/mcp"
    async with streamable_http_client(url) as streams, Fixed(streams[0], streams[1]) as session:
        await session.initialize()
    (line,) = _lines(caplog)
    assert NO_SERVER in line
    assert "(AttributeError at " in line


async def test_an_address_that_cannot_be_read_costs_the_application_nothing(
    server: Server,
    start: Callable[..., Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(*_args: Any) -> str:
        raise ValueError("PLANTED-7f3a")

    start()
    monkeypatch.setattr(mcp_interceptor, "_extract_server_url", broken)
    async with http(f"http://127.0.0.1:{server.port}/mcp", server) as session:
        await session.call_tool("ask", {})
    assert server.calls == 1
    (line,) = _lines(caplog)
    assert "read the address an MCP http transport is given" in line
    assert "PLANTED" not in caplog.text


async def test_nothing_is_said_of_a_server_without_an_address(
    server: Server, start: Callable[..., Session], caplog: pytest.LogCaptureFixture
) -> None:
    """One in the agent's own process, also while another is connected to."""
    import anyio

    start()
    send, receive = anyio.create_memory_object_stream[Any](1)
    async with send, receive, http(f"http://127.0.0.1:{server.port}/mcp", server):
        in_process = ClientSession(receive, send)
        address = mcp_interceptor._server_address(in_process, "docs")
        assert address == ("named://unidentified/docs", "entry")
    assert _lines(caplog) == []


def test_a_transport_made_another_way_is_observed_and_said(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from mcp.client import sse as sse_module

    @contextlib.contextmanager
    def not_that_way(url: str) -> Iterator[Any]:
        yield url

    monkeypatch.setattr(sse_module, "sse_client", not_that_way)
    mcp_interceptor.patch_mcp_classes(quiet=True)
    try:
        assert sse_module.sse_client is not not_that_way
    finally:
        mcp_interceptor.unpatch_mcp_classes(quiet=True)
    assert sse_module.sse_client is not_that_way
    (line,) = _lines(caplog)
    assert "observe mcp.client.sse.sse_client wherever it was imported" in line


def test_an_mcp_without_its_http_transport_is_said(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    others = [each for each in mcp_interceptor._TRANSPORT_PATCHES if each[2] != "http"]
    monkeypatch.setattr(mcp_interceptor, "_TRANSPORT_PATCHES", tuple(others))
    mcp_interceptor.patch_mcp_classes(quiet=True)
    mcp_interceptor.unpatch_mcp_classes(quiet=True)
    (line,) = _lines(caplog)
    assert "find the HTTP transport of the installed mcp" in line
