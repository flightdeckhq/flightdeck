"""The server behind each transport of the installed mcp, and the policy on it.

A policy entry names a server by its URL or its command, so a server whose
address the sensor does not see is on no list: one on the blocklist is let
through, and one on the allowlist is not. The sensor learns the address from the
SDK's transports, whose insides change from release to release. And what the
policy says of a server it says of every request of a session, whichever of the
session's methods sends it.

So these tests open the installed SDK's own ``ClientSession`` over each of its
transports, to a server on this machine that counts the tool calls that reach
it, and run on every mcp the suite is installed with. The names at the top are
imported before the sensor patches anything, as those of a script with its
imports at the top and of the frameworks are.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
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

import pydantic
import pytest

pytest.importorskip("mcp")

import mcp.client
from mcp import ClientSession, ClientSessionGroup, StdioServerParameters, stdio_client
from mcp.client.session_group import SseServerParameters, StreamableHttpParameters
from mcp.client.sse import sse_client
from mcp.client.streamable_http import StreamableHTTPTransport, streamable_http_client
from mcp.shared.memory import create_client_server_memory_streams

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
    from mcp.client.subscriptions import listen
except ImportError:  # which mcp 1.x does not have
    Client = listen = None  # type: ignore[assignment,misc]
try:
    import mcp.types as mcp_types
except ImportError:  # a package of its own on mcp 2.x
    import mcp_types  # type: ignore[no-redef]
# Two frameworks that hold the transports by name themselves.
try:
    from agents.mcp import MCPServerSse, MCPServerStreamableHttp
except ImportError:
    MCPServerSse = MCPServerStreamableHttp = None  # type: ignore[assignment,misc]
try:
    from langchain_mcp_adapters.sessions import create_session
except ImportError:
    create_session = None  # type: ignore[assignment]
# What tracing libraries put around a stream.
try:
    from wrapt import FunctionWrapper, ObjectProxy
except ImportError:
    FunctionWrapper = ObjectProxy = None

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
    elif message["method"] == "ping":
        said = {"result": {}}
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
    calls that reached it, and ``methods`` names all that did over a network."""

    def __init__(self, folder: Path) -> None:
        self._calls = 0
        self.methods: list[str] = []
        self.name = "docs"  # as it reports itself, over a network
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
        self.methods.append(message["method"])
        if message["method"] == "tools/call":
            self._calls += 1
        said = _answer(message)
        if said is not None and message["method"] == "initialize":
            said["result"]["serverInfo"]["name"] = self.name
        return said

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


def agents_http_with_a_transport_of_its_own(url: str, _server: Server) -> Any:
    """The option makes the Agents SDK use the SDK's class and not its function."""
    options: Any = {"url": url, "ignore_initialized_notification_failure": True}
    return _of_an_agents_server(MCPServerStreamableHttp(options))


@asynccontextmanager
async def _of_the_adapters(connection: Any) -> AsyncIterator[Any]:
    async with create_session(connection) as session:
        await session.initialize()
        yield session


def langchain_http(url: str, _server: Server) -> Any:
    return _of_the_adapters({"transport": "streamable_http", "url": url})


def langchain_sse(url: str, _server: Server) -> Any:
    return _of_the_adapters({"transport": "sse", "url": url})


@asynccontextmanager
async def _streams_of_the_class(url: str) -> AsyncIterator[Any]:
    """As an application that makes the streams itself opens the SDK's transport."""
    import anyio

    make: Any = anyio.create_memory_object_stream
    if Client is None:
        import httpx as http_library
    else:
        import httpx2 as http_library
        from mcp.shared._context_streams import create_context_streams as make
    to_session, read = make(0)
    write, from_session = make(0)
    writer = StreamableHTTPTransport(url).post_writer
    async with http_library.AsyncClient() as client, anyio.create_task_group() as tasks:
        tasks.start_soon(writer, client, from_session, to_session, write, lambda: None, tasks)
        yield read, write
        tasks.cancel_scope.cancel()


def http_by_its_class(url: str, _server: Server) -> Any:
    return _over(_streams_of_the_class(url))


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
with_wrapt = pytest.mark.skipif(ObjectProxy is None, reason="wrapt is not installed")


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
    pytest.param(
        Way(agents_http_with_a_transport_of_its_own, "http"),
        id="Agents SDK, http its own way",
        marks=[with_agents, on_1x],
    ),
    pytest.param(Way(http_by_its_class, "http"), id="http by its class"),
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

    def begin(
        policy: dict[str, Any] | None = None,
        *,
        uncertain: bool = False,
        flavor: dict[str, Any] | None = None,
    ) -> Session:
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
        if flavor is not None:
            cache = session.mcp_policy
            cache._flavor, cache._flavor_entries = cache._parse_policy(flavor, "flavor")  # type: ignore[misc]
            cache._populated = True
        monkeypatch.setattr(flightdeck_sensor, "_session", session)
        mcp_interceptor.patch_mcp_classes(quiet=True)
        return session

    yield begin
    mcp_interceptor.unpatch_mcp_classes(quiet=True)
    assert mcp_interceptor._open_streams == {}, "every transport has closed"


def _policy(mode: str, kind: str, server_url: str, *, enforcement: str = "block") -> dict[str, Any]:
    entry = {
        "id": "entry-1",
        "fingerprint": "f1",
        "server_url": server_url,
        "server_name": "docs",
        "entry_kind": kind,
        "enforcement": enforcement if kind == "deny" else None,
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


def _hidden(stream: Any) -> Any:
    """Shows nothing of the stream it stands for."""

    class Hidden:
        async def __aenter__(self) -> Any:
            await stream.__aenter__()
            return self

        async def __aexit__(self, *exc: Any) -> Any:
            return await stream.__aexit__(*exc)

        async def __aiter__(self) -> Any:
            async for item in stream:
                yield item

        async def send(self, item: Any) -> None:
            await stream.send(item)

        async def aclose(self) -> None:
            await stream.aclose()

    return Hidden()


def _open() -> set[Any]:
    """The transports the sensor holds the streams of."""
    return set(mcp_interceptor._open_streams.values())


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
        address, kind = mcp_interceptor._server_address(connected, "docs")
    if is_command:
        command = server.command
        assert (address, kind) == ((command.command, *command.args), "command")
    else:
        assert (address, kind) == (url, "url")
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
            assert len(_open()) == 2
        for url in (first, second, first) * 5:
            async with http(url, server) as next_one:
                assert address(next_one, "docs") == (url, "url")
                assert len(_open()) == 1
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


def test_unpatch_leaves_the_classes_as_they_were() -> None:
    owners = [ClientSession, StreamableHTTPTransport]
    before = [dict(vars(owner)) for owner in owners]
    mcp_interceptor.patch_mcp_classes(quiet=True)
    try:
        assert "send_request" in vars(ClientSession)
        assert vars(StreamableHTTPTransport)["post_writer"] is not before[1]["post_writer"]
    finally:
        mcp_interceptor.unpatch_mcp_classes(quiet=True)
    assert [dict(vars(owner)) for owner in owners] == before
    assert mcp_interceptor._generator_labels == {}


# A transport that is made before the sensor starts, at the top of a module, and
# entered after it.
MADE_BEFORE = [
    pytest.param(Way(http, "http"), id="http"),
    pytest.param(Way(http_by_its_older_name, "http"), id="http by its older name", marks=on_1x),
    pytest.param(Way(client_transport, "http"), id="Client, http", marks=on_2x),
    pytest.param(
        Way(lambda url, _server: _of_a_client(sse_client(url)), "sse", path="/sse"),
        id="Client, sse",
        marks=on_2x,
    ),
    pytest.param(
        Way(lambda _url, server: _of_a_client(stdio_client(server.command)), "stdio"),
        id="Client, stdio",
        marks=on_2x,
    ),
]


@pytest.mark.parametrize("way", MADE_BEFORE)
async def test_a_transport_made_before_the_sensor_started(
    way: Way, server: Server, start: Callable[..., Session]
) -> None:
    url = way.url(server)
    named = _command_of(server) if way.transport == "stdio" else url
    connecting = way.connect(url, server)
    session = start(_policy("blocklist", "deny", named))
    # A Client asks for no list as it connects, so the call is what is refused.
    async with connecting as connected:
        with pytest.raises(MCPPolicyBlocked):
            await connected.call_tool("ask", {})
    assert server.calls == 0
    (block,) = _sent(session, "policy_mcp_block")
    assert block["transport"] == way.transport


async def test_an_sse_transport_made_before_the_sensor_and_entered_directly(
    server: Server, start: Callable[..., Session], caplog: pytest.LogCaptureFixture
) -> None:
    """The limit that the README names: nothing the transport runs is the
    sensor's, so there is no address and nothing to tell of."""
    connecting = sse(f"http://127.0.0.1:{server.port}/sse", server)
    start()
    async with connecting as session:
        assert mcp_interceptor._server_address(session, "docs")[1] == "entry"
    assert _lines(caplog) == []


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


# ----- an entry for the name a server reports ----------------------------------------------
#
# The sensor shows a server it knows no address of as
# named://unidentified/<name>, and an operator writes an entry for what is shown.

BY_NAME = "named://unidentified/docs"


def _entry(entry_id: str, server_url: str, says: str) -> dict[str, Any]:
    return {
        "id": entry_id,
        "fingerprint": entry_id,
        "server_url": server_url,
        "server_name": "docs",
        "entry_kind": "allow" if says == "allow" else "deny",
        "enforcement": None if says == "allow" else says,
    }


def _of(mode: str | None, *entries: dict[str, Any]) -> dict[str, Any]:
    """The global policy, or for no mode a flavor's."""
    scope = {"scope": "global"} if mode else {"scope": "flavor", "scope_value": "mcp-identity"}
    return {"id": f"policy-{mode or 'flavor'}", "mode": mode, "entries": list(entries), **scope}


def _shown(way: Way, server: Server) -> str:
    return f"stdio://{_command_of(server)}" if way.transport == "stdio" else way.url(server)


@pytest.mark.parametrize("way", BY_URL + BY_COMMAND)
async def test_a_deny_entry_for_its_name_blocks_a_server_with_an_address(
    way: Way, server: Server, start: Callable[..., Session]
) -> None:
    session = start(_of("blocklist", _entry("by-name", BY_NAME, "block")))
    refusal = await _call(way, way.url(server), server)
    assert refusal is not None
    assert refusal.decision_path == "global_entry"
    assert server.calls == 0
    (block,) = _sent(session, "policy_mcp_block")
    assert block["policy_decision"]["matched_entry_id"] == "by-name"
    assert block["server_url"] == _shown(way, server)
    (attached,) = _sent(session, "mcp_server_attached")
    at_attach = attached["policy_decision_at_attach"]
    assert (at_attach["decision"], at_attach["matched_entry_id"]) == ("block", "by-name")


@pytest.mark.parametrize("way", BY_URL + BY_COMMAND)
async def test_a_warning_for_its_name_is_told_once_and_the_call_is_sent(
    way: Way, server: Server, start: Callable[..., Session]
) -> None:
    session = start(_of("blocklist", _entry("by-name", BY_NAME, "warn")))
    assert await _call(way, way.url(server), server) is None
    assert server.calls == 1
    warned = _sent(session, "policy_mcp_warn")
    assert {each["policy_decision"]["matched_entry_id"] for each in warned} == {"by-name"}
    assert [each["tool_name"] for each in warned].count("ask") == 1


class Both(NamedTuple):
    """The entries for a server's URL and for its name, of the global policy and
    of the flavor's, and what they make of a call: the decision and the entry it is
    from, None for the mode's default."""

    outcome: tuple[str, str | None]
    mode: str = "blocklist"
    url: str = ""
    name: str = ""
    flavor_url: str = ""
    flavor_name: str = ""


BOTH = {
    "block and warn": Both(("block", "url"), url="block", name="warn"),
    "warn and block": Both(("block", "name"), url="warn", name="block"),
    "block twice": Both(("block", "url"), url="block", name="block"),
    "warn twice": Both(("warn", "url"), url="warn", name="warn"),
    "allowed URL, blocked name": Both(("block", "name"), url="allow", name="block"),
    "allowed URL, name with a warning": Both(("warn", "name"), url="allow", name="warn"),
    "allowed name, blocked URL": Both(("block", "url"), url="block", name="allow"),
    "allowed name": Both(("allow", None), name="allow"),
    "allowlist, allowed name": Both(("block", None), "allowlist", name="allow"),
    "allowlist, name with a warning": Both(("block", None), "allowlist", name="warn"),
    "allowlist, allowed URL": Both(("allow", None), "allowlist", url="allow"),
    "allowlist, allowed URL, blocked name": Both(
        ("block", "name"), "allowlist", url="allow", name="block"
    ),
    "a flavor's allowed URL, blocked name": Both(
        ("block", "name"), name="block", flavor_url="allow"
    ),
    "a flavor's allowed name, blocked name": Both(
        ("allow", None), name="block", flavor_name="allow"
    ),
    "a flavor's allowed name, name with a warning": Both(
        ("allow", None), name="warn", flavor_name="allow"
    ),
    "allowlist, a flavor's allowed name, blocked name": Both(
        ("block", None), "allowlist", name="block", flavor_name="allow"
    ),
    "allowlist, a flavor's allowed name, blocked name, allowed URL": Both(
        ("allow", None), "allowlist", url="allow", name="block", flavor_name="allow"
    ),
    "a flavor's allowed name, blocked URL": Both(
        ("block", "url"), url="block", flavor_name="allow"
    ),
    "a flavor's blocked name, allowed name": Both(
        ("block", "flavor-name"), name="allow", flavor_name="block"
    ),
    "a flavor's blocked name, allowed URL": Both(
        ("block", "flavor-name"), url="allow", flavor_name="block"
    ),
    "allowlist, a flavor's blocked name, allowed URL": Both(
        ("block", "flavor-name"), "allowlist", url="allow", flavor_name="block"
    ),
    "a flavor's warning for a blocked name": Both(
        ("warn", "flavor-name"), name="block", flavor_name="warn"
    ),
    "a name the flavor blocks": Both(("block", "flavor-name"), flavor_name="block"),
}


@pytest.mark.parametrize("both", BOTH.values(), ids=BOTH)
async def test_of_its_address_and_its_name_the_stricter_decides(
    both: Both, server: Server, start: Callable[..., Session]
) -> None:
    url = f"http://127.0.0.1:{server.port}/mcp"

    def entries(prefix: str, by_url: str, by_name: str) -> list[dict[str, Any]]:
        each = [("url", url, by_url), ("name", BY_NAME, by_name)]
        return [_entry(f"{prefix}{kind}", address, says) for kind, address, says in each if says]

    session = start(
        _of(both.mode, *entries("", both.url, both.name)),
        flavor=_of(None, *entries("flavor-", both.flavor_url, both.flavor_name)),
    )
    refusal = await _call(Way(http, "http"), url, server)

    decision, entry_id = both.outcome
    assert (refusal is not None) is (decision == "block")
    assert server.calls == (0 if decision == "block" else 1)
    told = _sent(session, "policy_mcp_block", "policy_mcp_warn")
    told = [each for each in told if each["originating_call_context"] == "tool_call"]
    if decision == "allow":
        assert told == []
        return
    (event,) = told
    assert event["event_type"] == f"policy_mcp_{decision}"
    assert event["policy_decision"].get("matched_entry_id") == entry_id
    assert event["server_url"] == url


@pytest.mark.parametrize("handshake", [True, False], ids=["", "before the handshake"])
@pytest.mark.parametrize("reports", ["docs", "", "Docs"])
@pytest.mark.parametrize("denied", ["docs", "unnamed"])
async def test_a_server_that_has_reported_no_name_is_unnamed(
    denied: str, reports: str, handshake: bool, server: Server, start: Callable[..., Session]
) -> None:
    server.name = reports
    start(_of("blocklist", _entry("by-name", f"named://unidentified/{denied}", "block")))
    known_as = (reports if handshake else "") or "unnamed"
    async with (
        streamable_http_client(f"http://127.0.0.1:{server.port}/mcp") as streams,
        ClientSession(streams[0], streams[1]) as session,
    ):
        if handshake:
            await session.initialize()
        if known_as == denied:
            with pytest.raises(MCPPolicyBlocked):
                await session.list_tools()
        else:
            await session.list_tools()
    assert ("tools/list" in server.methods) is (known_as != denied)


async def test_a_blocked_name_with_a_url_that_cannot_be_read(
    server: Server, start: Callable[..., Session]
) -> None:
    """The event does not say how to write the URL: that would change nothing."""
    session = start(_of("blocklist", _entry("by-name", BY_NAME, "block")))
    refusal = await _call(Way(http, "http"), f"http://x\\@127.0.0.1:{server.port}/mcp", server)
    assert refusal is not None
    assert server.calls == 0
    (block,) = _sent(session, "policy_mcp_block")
    assert block["server_url"] == "named://unreadable/docs"
    assert block["policy_decision"]["matched_entry_id"] == "by-name"
    assert "cannot read" not in block["policy_decision"]["reason"]


@asynccontextmanager
async def _in_this_process(calls: list[str]) -> AsyncIterator[Any]:
    """A session with a server of the SDK's in the agent's own process."""

    def ask() -> str:
        calls.append("ask")
        return "answered"

    if Client is not None:
        from mcp.server import MCPServer

        running: Any = MCPServer("docs")
        running.tool()(ask)
        async with Client(running) as client:
            yield client.session
    else:
        from mcp.server.fastmcp import FastMCP
        from mcp.shared.memory import create_connected_server_and_client_session

        running = FastMCP("docs")
        running.tool()(ask)
        async with create_connected_server_and_client_session(running) as session:
            yield session


@pytest.mark.parametrize(
    ("mode", "says", "flavor_says", "called"),
    [
        ("blocklist", "block", "", False),
        ("allowlist", "allow", "", True),
        ("allowlist", "warn", "", True),
        ("allowlist", "", "", False),
        ("blocklist", "block", "allow", True),
    ],
)
async def test_an_entry_for_its_name_is_the_entry_of_a_server_in_this_process(
    mode: str, says: str, flavor_says: str, called: bool, start: Callable[..., Session]
) -> None:
    """Its name is all there is, so an allow entry counts, a flavor's too."""
    session = start(
        _of(mode, *([_entry("by-name", BY_NAME, says)] if says else [])),
        flavor=_of(None, _entry("flavor", BY_NAME, flavor_says)) if flavor_says else None,
    )
    calls: list[str] = []
    async with _in_this_process(calls) as connected:
        with contextlib.nullcontext() if called else pytest.raises(MCPPolicyBlocked):
            await connected.call_tool("ask", {})
    assert calls == (["ask"] if called else [])
    for block in _sent(session, "policy_mcp_block"):
        assert block["server_url"] == BY_NAME


def test_a_name_that_no_server_reported_is_no_entrys(start: Callable[..., Session]) -> None:
    """Claude Code's servers have the name of their key in its configuration."""
    cache = start(_of("blocklist", _entry("by-name", BY_NAME, "block"))).mcp_policy
    assert cache.evaluate("https://a.example/mcp", "docs", "url").decision == "allow"
    assert cache.evaluate("https://a.example/mcp", "docs", "url", reported=True).decision == "block"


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


# ----- every request of a session -----------------------------------------------------------


class Request(NamedTuple):
    """A request an application can have a session send: the arguments of the
    method, the JSON-RPC method that reaches the server, and what a policy event
    says of it."""

    arguments: tuple[Any, ...]
    method: str
    context: str = "other_request"
    item: str | None = None


def _raw(request: Any) -> Any:
    """As ``send_request`` takes it."""
    return request if Client is not None else mcp_types.ClientRequest(request)


_URI: Any = "file:///notes" if Client is not None else pydantic.AnyUrl("file:///notes")
_PROMPT = mcp_types.PromptReference(type="ref/prompt", name="greet")
_CALL = mcp_types.CallToolRequest(
    method="tools/call", params=mcp_types.CallToolRequestParams(name="ask", arguments={})
)

# By the name of the ClientSession method.
HELD = {
    "call_tool": Request(("ask", {}), "tools/call", "tool_call", "ask"),
    "list_tools": Request((), "tools/list", "list_tools"),
    "read_resource": Request((_URI,), "resources/read", "read_resource", "file:///notes"),
    "list_resources": Request((), "resources/list", "list_resources"),
    "list_resource_templates": Request((), "resources/templates/list", "list_resources"),
    "get_prompt": Request(("greet",), "prompts/get", "get_prompt", "greet"),
    "list_prompts": Request((), "prompts/list", "list_prompts"),
    "complete": Request(
        (_PROMPT, {"name": "who", "value": "w"}), "completion/complete", item="completion/complete"
    ),
    "subscribe_resource": Request((_URI,), "resources/subscribe", item="resources/subscribe"),
    "unsubscribe_resource": Request((_URI,), "resources/unsubscribe", item="resources/unsubscribe"),
    "set_logging_level": Request(("info",), "logging/setLevel", item="logging/setLevel"),
    "send_request": Request(
        (_raw(_CALL), mcp_types.CallToolResult), "tools/call", "tool_call", "ask"
    ),
    # Of mcp 1.x's session.experimental.
    "experimental.call_tool_as_task": Request(("ask", {}), "tools/call", "tool_call", "ask"),
    "experimental.get_task": Request(("t",), "tasks/get", item="tasks/get"),
    "experimental.get_task_result": Request(
        ("t", mcp_types.CallToolResult), "tasks/result", item="tasks/result"
    ),
    "experimental.list_tasks": Request((), "tasks/list", item="tasks/list"),
    "experimental.cancel_task": Request(("t",), "tasks/cancel", item="tasks/cancel"),
    "experimental.poll_task": Request(("t",), "tasks/get", item="tasks/get"),
}
# The methods the policy does not hold, and why each need not be.
NOT_HELD = {
    "initialize": "the handshake: it gives the server's name and runs nothing",
    "discover": "the handshake of mcp 2.x",
    "send_discover": "the handshake of mcp 2.x",
    "adopt": "sends nothing: it takes over the result of a handshake",
    "get_server_capabilities": "sends nothing",
    "add_response_router": "sends nothing",
    "send_ping": "says nothing, and keep-alives send it",
    "send_notification": "no request: it gets no answer",
    "send_progress_notification": "no request: it gets no answer",
    "send_roots_list_changed": "no request: it gets no answer",
    "validate_tool_result": "looks at an answer, and asks for the tools with list_tools",
    "dispatch_input_request": "answers what the server asked the application",
}


def _methods(owner: type) -> set[str]:
    """The public ones, inherited ones too."""
    return {
        name
        for each in owner.__mro__
        if each.__module__.partition(".")[0] == "mcp"
        for name, value in vars(each).items()
        if not name.startswith("_") and callable(value)
    }


def _methods_with_requests() -> set[str]:
    """Every public method of the installed mcp's session, and of what hangs on
    it as ``session.experimental`` does on mcp 1.x."""
    streams: tuple[Any, Any] = (_hidden(None), _hidden(None))
    session = ClientSession(*streams)
    names = _methods(ClientSession)
    for name, _property in inspect.getmembers(ClientSession, lambda v: isinstance(v, property)):
        under = type(getattr(session, name))
        if not name.startswith("_") and under.__module__.startswith("mcp."):
            names |= {f"{name}.{each}" for each in _methods(under)}
    return names


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_every_method_of_a_session_is_held_to_the_policy_or_says_why_not() -> None:
    """A new one of the SDK's has to be put in one of the two lists: the tests
    below then show that the policy holds it."""
    there = _methods_with_requests()
    assert {"call_tool", "send_request", "send_ping"} <= there
    assert there - set(HELD) - set(NOT_HELD) == set()


@on_2x
def test_every_method_of_a_client_is_one_of_its_sessions() -> None:
    assert _methods(Client) - set(HELD) - set(NOT_HELD) == {"listen"}


def _of_the_installed(names: Any) -> list[Any]:
    def there(name: str) -> bool:
        owner, _, method = f"session.{name}".rpartition(".")
        if owner == "session.experimental":
            return Client is None
        return hasattr(ClientSession, method)

    return [name for name in names if there(name)]


async def _send(session: Any, name: str, *arguments: Any) -> None:
    """Has the session's method send its request. What the server answers, which
    knows few of them, is not what is asked."""
    under, _, method = name.rpartition(".")
    sending = getattr(getattr(session, under) if under else session, method)(*arguments)
    with contextlib.suppress(mcp_interceptor._MCPError, pydantic.ValidationError):
        if inspect.isasyncgen(sending):
            async for _answered in sending:
                break
        else:
            await sending


@pytest.mark.filterwarnings("ignore::DeprecationWarning", "ignore::UserWarning")
@pytest.mark.parametrize("name", _of_the_installed(HELD))
async def test_a_request_to_a_blocked_server_is_not_sent(
    name: str, server: Server, start: Callable[..., Session]
) -> None:
    url = f"http://127.0.0.1:{server.port}/mcp"
    session = start(_policy("blocklist", "deny", url))
    request = HELD[name]
    async with http(url, server) as connected:
        with pytest.raises(MCPPolicyBlocked):
            await _send(connected, name, *request.arguments)
    assert set(server.methods) <= {"initialize", "notifications/initialized"}
    (block,) = _sent(session, "policy_mcp_block")
    assert block["originating_call_context"] == request.context
    assert block["tool_name"] == request.item
    assert block["server_url"] == url


@pytest.mark.filterwarnings("ignore::DeprecationWarning", "ignore::UserWarning")
@pytest.mark.parametrize("name", _of_the_installed(HELD))
async def test_a_request_to_a_server_with_a_warning_is_sent_and_told_once(
    name: str, server: Server, start: Callable[..., Session]
) -> None:
    url = f"http://127.0.0.1:{server.port}/mcp"
    session = start(_policy("blocklist", "deny", url, enforcement="warn"))
    request = HELD[name]
    async with http(url, server) as connected:
        await _send(connected, name, *request.arguments)
    sent = [each for each in server.methods if "initialize" not in each]
    assert sent[0] == request.method
    warned = _sent(session, "policy_mcp_warn")
    assert warned[0]["originating_call_context"] == request.context
    # A tool's answer has the SDK ask for the tools, which is a request as well.
    assert len(warned) == len(sent)


@pytest.mark.filterwarnings("ignore::DeprecationWarning", "ignore::UserWarning")
async def test_what_is_not_held_reaches_a_blocked_server(
    server: Server, start: Callable[..., Session]
) -> None:
    url = f"http://127.0.0.1:{server.port}/mcp"
    session = start(_policy("blocklist", "deny", url))
    async with http(url, server) as connected:
        await connected.send_ping()
        await connected.send_roots_list_changed()
        await connected.send_progress_notification("token", 0.5)
        await connected.send_ping()  # is answered after the notifications have arrived
    assert server.methods == [
        "initialize",
        "notifications/initialized",
        "ping",
        "notifications/roots/list_changed",
        "notifications/progress",
        "ping",
    ]
    assert _sent(session, "policy_mcp_block") == []


async def test_a_request_made_beside_a_call_is_held_for_itself(
    server: Server, start: Callable[..., Session]
) -> None:
    """What was decided for a call is for the one request it sends."""

    class Asking(ClientSession):
        async def send_request(self, *args: Any, **kwargs: Any) -> Any:
            answer = await super().send_request(*args, **kwargs)
            await super().send_request(_raw(_CALL), mcp_types.CallToolResult)
            return answer

    url = f"http://127.0.0.1:{server.port}/mcp"
    session = start(_policy("blocklist", "deny", url, enforcement="warn"))
    async with streamable_http_client(url) as streams, Asking(streams[0], streams[1]) as asking:
        await asking.initialize()
        before = len(_sent(session, "policy_mcp_warn"))
        await asking.list_tools()
    contexts = [e["originating_call_context"] for e in _sent(session, "policy_mcp_warn")]
    assert contexts[before:] == ["list_tools", "tool_call"]


async def test_a_fault_with_the_policy_costs_the_request_nothing(
    server: Server,
    start: Callable[..., Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(*_args: Any) -> None:
        raise ValueError("PLANTED-7f3a")

    start()
    monkeypatch.setattr(mcp_interceptor, "_refusal", broken)
    async with http(f"http://127.0.0.1:{server.port}/mcp", server) as session:
        await _send(session, "list_resource_templates")
    assert server.methods[-1] == "resources/templates/list"
    (line,) = _lines(caplog)
    assert "hold an MCP request to the MCP policy; the request is allowed" in line
    assert "PLANTED" not in caplog.text


@with_wrapt
@pytest.mark.parametrize("when", ["before the sensor", "after it"])
async def test_a_tracer_that_patches_the_same_method_still_sees_the_requests(
    when: str, server: Server, start: Callable[..., Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenLLMetry wraps ``send_request`` in the class that defines it, which
    mcp 1.x's session inherits from."""
    seen = []

    async def traced(send: Any, session: Any, args: Any, kwargs: Any) -> Any:
        assert isinstance(session, ClientSession)
        seen.append(getattr(args[0], "root", args[0]).method)
        return await send(*args, **kwargs)

    url = f"http://127.0.0.1:{server.port}/mcp"
    owner = next(each for each in ClientSession.__mro__ if "send_request" in vars(each))
    with monkeypatch.context() as patched:
        if when == "after it":
            start(_policy("blocklist", "deny", url))
        patched.setattr(owner, "send_request", FunctionWrapper(owner.send_request, traced))
        if when == "before the sensor":
            start(_policy("blocklist", "deny", url))
        async with http(url, server) as session:
            await session.send_ping()
            with pytest.raises(MCPPolicyBlocked):
                await _send(session, "list_resource_templates")
        if when == "before the sensor":  # the first to come is the last to go
            mcp_interceptor.unpatch_mcp_classes(quiet=True)
    assert [each for each in seen if "templates" not in each] == ["initialize", "ping"]
    assert "resources/templates/list" not in server.methods


@on_2x
@pytest.mark.parametrize("by", ["the client", "the function"])
async def test_a_blocked_server_is_not_listened_to(by: str, start: Callable[..., Session]) -> None:
    """``subscriptions/listen`` goes past the session's ``send_request``."""
    from mcp.server import MCPServer

    def listening(client: Any) -> Any:
        if by == "the client":
            return client.listen(tools_list_changed=True)
        return listen(client.session, tools_list_changed=True)

    session = start(_policy("blocklist", "deny", "named://unidentified/docs"))
    async with Client(MCPServer("docs")) as client:
        with pytest.raises(MCPPolicyBlocked):
            async with listening(client):
                pass
        (block,) = _sent(session, "policy_mcp_block")
        assert block["originating_call_context"] == "other_request"
        assert block["tool_name"] == "subscriptions/listen"

    start(_policy("blocklist", "deny", "named://unidentified/another"))
    async with Client(MCPServer("docs")) as client, listening(client) as subscription:
        assert subscription.honored is not None


# ----- a session that is given a proxy of its stream ----------------------------------------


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


class _LoggingTee(_Tee):
    """One that writes the methods a session calls itself."""

    async def receive(self) -> Any:
        return await self._stream.receive()

    async def send(self, item: Any) -> None:
        await self._stream.send(item)


def _traced(stream: Any) -> Any:
    """As OpenInference and OpenLLMetry give it to the session."""

    class Traced(ObjectProxy):  # type: ignore[misc]
        async def __aenter__(self) -> Any:
            return await self.__wrapped__.__aenter__()

        async def __aexit__(self, *exc: Any) -> Any:
            return await self.__wrapped__.__aexit__(*exc)

        async def __aiter__(self) -> Any:
            async for item in self.__wrapped__:
                yield item

        async def send(self, item: Any) -> Any:
            return await self.__wrapped__.send(item)

    return Traced(stream)


PROXIES = [
    pytest.param(_traced, id="a tracer's", marks=with_wrapt),
    pytest.param(lambda stream: _traced(_traced(stream)), id="two tracers'", marks=with_wrapt),
    pytest.param(_Tee, id="the application's"),
    pytest.param(_LoggingTee, id="the application's, with methods of its own"),
    pytest.param(lambda stream: _LoggingTee(_Tee(stream)), id="one over another"),
]
TRANSPORTS = [
    pytest.param(streamable_http_client, "http", "/mcp", id="http"),
    pytest.param(sse_client, "sse", "/sse", id="sse"),
    pytest.param(websocket_client, "websocket", "/mcp", id="websocket", marks=with_websocket),
    pytest.param(stdio_client, "stdio", "", id="stdio"),
]


@pytest.mark.parametrize(("transport", "label", "path"), TRANSPORTS)
@pytest.mark.parametrize("proxy", PROXIES)
async def test_the_server_is_known_behind_a_proxy_of_the_streams(
    proxy: Any,
    transport: Any,
    label: str,
    path: str,
    server: Server,
    start: Callable[..., Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    url = f"http://127.0.0.1:{server.port}{path}"
    if label == "websocket":
        url = f"ws://127.0.0.1:{server.websocket_port}{path}"
    named = _command_of(server) if label == "stdio" else url
    session = start(_policy("blocklist", "deny", named))
    async with (
        transport(server.command if label == "stdio" else url) as streams,
        ClientSession(proxy(streams[0]), proxy(streams[1])) as connected,
    ):
        await connected.initialize()
        with pytest.raises(MCPPolicyBlocked):
            await connected.call_tool("ask", {})
    assert server.calls == 0
    (block,) = _sent(session, "policy_mcp_block")
    assert block["transport"] == label
    assert _lines(caplog) == []


async def test_one_stream_that_shows_is_enough(
    server: Server, start: Callable[..., Session]
) -> None:
    start()
    url = f"http://127.0.0.1:{server.port}/mcp"
    for hides in (0, 1):
        async with streamable_http_client(url) as streams:
            given: list[Any] = list(streams[:2])
            given[hides] = _hidden(given[hides])
            async with ClientSession(*given) as session:
                assert mcp_interceptor._server_address(session, "docs") == (url, "url")


def test_a_session_without_streams_is_of_no_transport(start: Callable[..., Session]) -> None:
    """Also when the SDK's transport is given its streams in another order."""
    start()
    transport: Any = StreamableHTTPTransport("http://127.0.0.1:9/mcp")
    writing = transport.post_writer(None, None)
    assert mcp_interceptor._transport_of((None, None)) is None
    writing.close()


def test_a_proxy_that_answers_everything_with_another_is_left(
    start: Callable[..., Session],
) -> None:
    class Endless:
        def __getattr__(self, _name: str) -> Any:
            return Endless()

    class Raising:
        def __getattr__(self, name: str) -> Any:
            raise RuntimeError(name)

    assert len(list(mcp_interceptor._behind(Endless()))) == mcp_interceptor._MAX_BEHIND
    assert len(list(mcp_interceptor._behind(Raising()))) == 1


# ----- when it cannot tell ---------------------------------------------------------------

NO_SERVER = "tell which server an MCP session talks to"


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The sensor's own."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and record.name.startswith("flightdeck_sensor")
    ]


async def _hide(transport: Any, url: str) -> None:
    """Connects with streams that do not show the transport's."""
    async with (
        transport(url) as streams,
        ClientSession(_hidden(streams[0]), _hidden(streams[1])) as session,
    ):
        await session.initialize()
        await session.call_tool("ask", {})


async def test_a_session_that_has_lost_its_servers_address_says_so(
    server: Server, start: Callable[..., Session], caplog: pytest.LogCaptureFixture
) -> None:
    """Once for each server, and without its address, which can hold a secret."""
    start()
    by_http = f"http://127.0.0.1:{server.port}/mcp"
    for transport, url in (
        (streamable_http_client, f"{by_http}?api_key=PLANTED-7f3a"),
        (streamable_http_client, f"{by_http}/another/PLANTED-7f3a"),
        (sse_client, f"http://127.0.0.1:{server.port}/sse"),
        (streamable_http_client, f"{by_http}?api_key=PLANTED-8e4b"),
    ):
        await _hide(transport, url)
    lines = _lines(caplog)
    assert [("MCP http transport" in line, "MCP sse transport" in line) for line in lines] == [
        (True, False),
        (True, False),
        (False, True),
    ]
    assert len(set(lines)) == 3
    assert all(NO_SERVER in line and "(UnidentifiedServerError)" in line for line in lines)
    assert "PLANTED" not in caplog.text
    assert not any(str(server.port) in line for line in lines)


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
    assert "MCP http transport" in line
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


class _Broken(dict[int, Any]):
    """The table of open streams, that fails at one of the things done to it."""

    def __init__(self, at: str) -> None:
        super().__init__()
        self._at = at

    def __setitem__(self, stream: int, opened: Any) -> None:
        if self._at == "keep":
            raise ValueError("PLANTED-7f3a")
        super().__setitem__(stream, opened)

    def __delitem__(self, stream: int) -> None:
        super().__delitem__(stream)
        if self._at == "let go":
            raise ValueError("PLANTED-7f3a")


@pytest.mark.parametrize(
    "way", [Way(http, "http"), Way(http_by_its_class, "http"), Way(sse, "sse")]
)
@pytest.mark.parametrize("at", ["keep", "let go"])
async def test_a_fault_with_the_table_costs_the_application_nothing(
    at: str,
    way: Way,
    server: Server,
    start: Callable[..., Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    start()
    monkeypatch.setattr(mcp_interceptor, "_open_streams", _Broken(at))
    path = "/sse" if way.transport == "sse" else "/mcp"
    async with way.connect(f"http://127.0.0.1:{server.port}{path}", server) as session:
        await session.call_tool("ask", {})
    assert server.calls == 1
    (line,) = _lines(caplog)
    assert at in line
    assert "(ValueError at interceptor/mcp.py:" in line
    assert "PLANTED" not in caplog.text
    mcp_interceptor._open_streams.clear()


async def test_a_transport_task_that_never_starts_leaves_nothing_behind(
    start: Callable[..., Session],
) -> None:
    """As when connecting is cancelled at once."""
    start()
    stream = object()
    transport: Any = StreamableHTTPTransport("http://127.0.0.1:9/mcp")
    task = asyncio.ensure_future(transport.post_writer(None, None, None, stream, None, None))
    assert len(_open()) == 1
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    del task
    await asyncio.sleep(0)  # the loop lets go of it
    gc.collect()
    assert _open() == set()


@pytest.mark.parametrize("another", ["with a session", "without one"])
async def test_nothing_is_said_of_a_server_without_an_address(
    another: str,
    server: Server,
    start: Callable[..., Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One in the agent's own process, also while another is connected to, or its
    streams are used without a session (a bridge that passes messages on)."""
    start()
    url = f"http://127.0.0.1:{server.port}/mcp"
    beside = http(url, server) if another == "with a session" else streamable_http_client(url)
    async with beside, create_client_server_memory_streams() as (mine, _the_servers):
        in_process = ClientSession(*mine)
        address = mcp_interceptor._server_address(in_process, "docs")
        assert address == ("named://unidentified/docs", "entry")
        assert not hasattr(in_process, mcp_interceptor._INSTANCE_TRANSPORT_ATTR)
    assert _lines(caplog) == []


@on_2x
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_nothing_is_said_of_a_client_of_a_server_in_this_process(
    mode: Any, server: Server, start: Callable[..., Session], caplog: pytest.LogCaptureFixture
) -> None:
    from mcp.server import MCPServer

    started = start()
    async with (
        streamable_http_client(f"http://127.0.0.1:{server.port}/mcp"),
        Client(MCPServer("docs"), mode=mode) as client,
    ):
        await client.list_tools()
    (listed,) = _sent(started, "mcp_tool_list")
    assert listed["transport"] is None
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
