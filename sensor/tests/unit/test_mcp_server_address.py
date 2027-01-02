"""What the MCP interceptor says about a server's address.

An address can hold a secret: a reference to an environment variable in a
command, or a password or a token in a URL. Only its shown form may leave
the process, and every server has one, whether or not it has a URL or
reports a name.

The interceptor's own wrappers run over a stand-in for the SDK's
``ClientSession`` and transports, so these tests are the same on mcp 1.x
and 2.x.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import tomllib
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

import flightdeck_sensor
from flightdeck_sensor.core.exceptions import MCPPolicyBlocked
from flightdeck_sensor.core.types import EventType
from flightdeck_sensor.interceptor import mcp as mcp_interceptor
from flightdeck_sensor.interceptor import mcp_command

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

PLANTED = "planted-SECRET-4c1f"
FLAVOR = "test-mcp-address"

# The fields ingestion refuses a policy_mcp_* event without
# (validateMCPPolicyDecisionPayload and validatePolicyDecisionBlock).
REQUIRED = ("server_url", "server_name", "fingerprint", "policy_id", "decision_path")
REQUIRED_IN_BLOCK = ("policy_id", "scope", "decision", "reason")


# ----- the control plane ------------------------------------------------


class _ControlPlane:
    """A local stand-in for ingestion and the API that keeps every request
    whole and answers the MCP policy routes."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str]] = []
        self.policies: dict[str, dict[str, Any]] = {}
        plane = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                plane.requests.append((self.path, str(self.headers), body))
                scope = self.path.rpartition("/v1/mcp-policies/")[2]
                policy = plane.policies.get(scope) if scope != self.path else {}
                payload = json.dumps(policy or {}).encode()
                self.send_response(404 if policy is None else 200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:
                self.do_GET()

            def log_message(self, *_args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def events(self, event_type: str) -> list[dict[str, Any]]:
        posted = [json.loads(body) for path, _, body in self.requests if path.endswith("/events")]
        return [event for event in posted if event.get("event_type") == event_type]


def _policy(mode: str, *entries: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "global-policy",
        "scope": "global",
        "scope_value": None,
        "mode": mode,
        "block_on_uncertainty": False,
        "entries": [
            {"id": f"entry-{n}", "fingerprint": f"{n:016x}", "enforcement": None, **entry}
            for n, entry in enumerate(entries)
        ],
    }


def _deny(server_url: str, enforcement: str, server_name: str = "srv") -> dict[str, Any]:
    return {
        "server_url": server_url,
        "server_name": server_name,
        "entry_kind": "deny",
        "enforcement": enforcement,
    }


@pytest.fixture()
def plane(monkeypatch: pytest.MonkeyPatch) -> Iterator[_ControlPlane]:
    monkeypatch.setenv("API_KEY", PLANTED)
    monkeypatch.setenv("AGENT_FLAVOR", FLAVOR)
    control_plane = _ControlPlane()
    try:
        yield control_plane
    finally:
        flightdeck_sensor.teardown()
        control_plane.close()


def _init(plane: _ControlPlane, **kwargs: Any) -> None:
    flightdeck_sensor.init(server=plane.url, token="tok-address", **kwargs)


# ----- the SDK ----------------------------------------------------------


def _sdk_session_class(server_info: Any) -> Any:
    """A ``ClientSession`` with the methods the interceptor wraps, wrapped
    by it, whose handshake answers with ``server_info``."""

    class ClientSession:
        def __init__(self, read_stream: Any = None, write_stream: Any = None) -> None:
            pass

        async def initialize(self) -> Any:
            return SimpleNamespace(
                serverInfo=server_info,
                protocolVersion="2025-11-25",
                capabilities=None,
                instructions=None,
            )

        async def list_tools(self) -> Any:
            return SimpleNamespace(tools=[])

        async def call_tool(self, name: str, arguments: Any = None) -> Any:
            return SimpleNamespace(content=[])

        async def list_resources(self) -> Any:
            return SimpleNamespace(resources=[])

        async def read_resource(self, uri: str) -> Any:
            return SimpleNamespace(contents=[])

        async def list_prompts(self) -> Any:
            return SimpleNamespace(prompts=[])

        async def get_prompt(self, name: str, arguments: Any = None) -> Any:
            return SimpleNamespace(messages=[])

    cls: Any = ClientSession
    cls.__init__ = mcp_interceptor._make_init_wrapper(cls.__init__)
    cls.initialize = mcp_interceptor._make_initialize_wrapper(cls.initialize)
    for name, (event_type, handler) in mcp_interceptor._PATCH_TABLE.items():
        wrapped = mcp_interceptor._make_async_wrapper(name, getattr(cls, name), event_type, handler)
        setattr(cls, name, wrapped)
    return cls


@asynccontextmanager
async def _connected(
    transport: str | None, target: Any, server_info: Any = None
) -> AsyncIterator[Any]:
    """An initialised session over ``transport``; without one, a session
    to a server in the agent's own process."""
    cls = _sdk_session_class(server_info)
    if transport is None:
        session = cls(SimpleNamespace(), SimpleNamespace())
        await session.initialize()
        yield session
        return

    @asynccontextmanager
    async def factory(*_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(), SimpleNamespace()

    async with mcp_interceptor._wrap_transport_client(factory, transport)(target) as streams:
        session = cls(*streams)
        await session.initialize()
        yield session


def _info(name: str | None) -> Any:
    return SimpleNamespace(name=name, version="1.0.0")


async def _use_every_operation(session: Any) -> list[MCPPolicyBlocked]:
    blocked = []
    for method, args in (
        ("list_tools", ()),
        ("call_tool", ("echo", {"text": "hi"})),
        ("list_resources", ()),
        ("read_resource", ("mem://demo",)),
        ("list_prompts", ()),
        ("get_prompt", ("greet", {})),
    ):
        try:
            await getattr(session, method)(*args)
        except MCPPolicyBlocked as exc:
            blocked.append(exc)
    return blocked


def _stdio(command: str, *args: str) -> Any:
    return SimpleNamespace(command=command, args=list(args))


def _assert_accepted_by_ingestion(event: dict[str, Any]) -> None:
    for field in REQUIRED:
        assert isinstance(event[field], str) and event[field], field
    for field in REQUIRED_IN_BLOCK:
        assert event["policy_decision"][field], field


# ----- no secret leaves the process ---------------------------------------


_COMMAND = _stdio("npx", "-y", "srv", "--api-key", "${API_KEY}", "--old", "$API_KEY")
_COMMAND_SHOWN = "stdio://npx -y srv --api-key ${API_KEY} --old $API_KEY"
# A credential in each place the sensor finds one in.
_TYPED = _stdio(
    *("npx", "mcp-remote", f"https://user:{PLANTED}@h.example/mcp?key={PLANTED}"),
    *("--header", f"Authorization: Bearer {PLANTED}", "--password", PLANTED),
    f"--token={PLANTED}",
    *("-e", f"API_TOKEN={PLANTED}", "--debug"),
)
_TYPED_SHOWN = (
    "stdio://npx mcp-remote https://<redacted>@h.example/mcp?key=<redacted>"
    " --header Authorization: <redacted> --password <redacted> --token=<redacted>"
    " -e API_TOKEN=<redacted> --debug"
)
_URL = f"https://{PLANTED}:{PLANTED}@MCP.example.com:443/mcp?token={PLANTED}#{PLANTED}"
_URL_SHOWN = "https://mcp.example.com/mcp"


@pytest.mark.parametrize(
    ("transport", "target", "shown"),
    [
        ("stdio", _COMMAND, _COMMAND_SHOWN),
        ("stdio", _TYPED, _TYPED_SHOWN),
        ("http", _URL, _URL_SHOWN),
        ("sse", _URL, _URL_SHOWN),
    ],
    ids=["command", "command with credentials", "http", "sse"],
)
@pytest.mark.parametrize("outcome", ["allow", "warn", "block", "mode-default"])
@pytest.mark.parametrize("capture_prompts", [True, False])
async def test_no_secret_of_a_servers_address_leaves_the_process(
    plane: _ControlPlane,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    transport: str,
    target: Any,
    shown: str,
    outcome: str,
    capture_prompts: bool,
) -> None:
    """Everything the sensor sends, logs, prints, writes or raises for a
    server whose address holds a secret: every request whole, not the
    fields known to carry an address."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.DEBUG)
    entries = {
        # Another name than the server reports, so a name change is sent too.
        "allow": [{**_deny(shown, "warn", "other"), "entry_kind": "allow", "enforcement": None}],
        "warn": [_deny(shown, "warn", "other")],
        "block": [_deny(shown, "block", "other")],
        "mode-default": [],
    }[outcome]
    plane.policies["global"] = _policy("allowlist", *entries)
    _init(plane, capture_prompts=capture_prompts)

    async with _connected(transport, target, _info("srv")) as session:
        blocked = await _use_every_operation(session)
    assert flightdeck_sensor._session is not None
    # A session_start built once the server is known carries it in its context.
    started = flightdeck_sensor._session._build_payload(EventType.SESSION_START)
    flightdeck_sensor.teardown()

    assert started["context"]["mcp_servers"][0]["server_url"] == shown
    (attached,) = plane.events("mcp_server_attached")
    assert attached["server_url_canonical"] == shown
    decided = {"allow": 0, "warn": 6, "block": 6, "mode-default": 6}[outcome]
    policy_events = plane.events("policy_mcp_warn") + plane.events("policy_mcp_block")
    assert [event["server_url"] for event in policy_events] == [shown] * decided
    assert {exc.server_url for exc in blocked} <= {shown}
    changed = plane.events("mcp_server_name_changed")
    assert [event["server_url_canonical"] for event in changed] == [shown] * len(entries)

    for path, headers, body in plane.requests:
        assert PLANTED not in path + headers + body, path
    assert PLANTED not in json.dumps(started)
    for exc in blocked:
        assert PLANTED not in f"{exc}{exc!r}{vars(exc)}"
    assert caplog.records, "the sensor's log is recorded"
    assert PLANTED not in caplog.text
    printed = capfd.readouterr()
    assert PLANTED not in printed.out + printed.err
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []


# What an entry holds that version 0.12.2 or earlier stored, and one typed anew.
_TYPED_ENTRY = "stdio://" + " ".join([_TYPED.command, *_TYPED.args])


@pytest.mark.parametrize("capture_prompts", [True, False])
@pytest.mark.parametrize("entry", [_TYPED_ENTRY, _TYPED_SHOWN], ids=["as typed", "replaced"])
@pytest.mark.parametrize("mode", ["blocklist", "allowlist"])
async def test_an_entry_in_either_form_applies_to_a_command_with_credentials(
    plane: _ControlPlane,
    caplog: pytest.LogCaptureFixture,
    mode: str,
    entry: str,
    capture_prompts: bool,
) -> None:
    """A deny entry refuses the server, and on an allowlist an allow entry lets
    it through. Neither makes the sensor send what the entry holds."""
    caplog.set_level(logging.DEBUG)
    denied = _deny(entry, "block")
    allowed = {**denied, "entry_kind": "allow", "enforcement": None}
    plane.policies["global"] = _policy(mode, denied if mode == "blocklist" else allowed)
    _init(plane, capture_prompts=capture_prompts)
    async with _connected("stdio", _TYPED, _info("srv")) as session:
        blocked = await _use_every_operation(session)
    flightdeck_sensor.teardown()

    (attached,) = plane.events("mcp_server_attached")
    assert attached["server_url_canonical"] == _TYPED_SHOWN
    at_attach = attached["policy_decision_at_attach"]
    events = plane.events("policy_mcp_block")
    assert len(events) == len(blocked) == (6 if mode == "blocklist" else 0)
    assert at_attach["decision"] == ("block" if mode == "blocklist" else "allow")
    for block in [at_attach, *(event["policy_decision"] for event in events)]:
        assert (block["decision_path"], block["matched_entry_id"]) == ("global_entry", "entry-0")
    assert {event["server_url"] for event in events} <= {_TYPED_SHOWN}
    assert PLANTED not in json.dumps(plane.requests) + caplog.text
    assert PLANTED not in "".join(f"{exc}{exc!r}{vars(exc)}" for exc in blocked)


# Arguments that the rule for credentials reads to no end, or not for certain.
_ODD = {
    "many names": ("a=" * 1200,),
    "quotes in quotes": ("\" ' " * 15_000, PLANTED),
    "longer than is read": ("--token", PLANTED, "a " * 5000),
    "a value of two words": ("--password", f"two words {PLANTED}"),
    "a line for a shell": ("-c", f"API_KEY={PLANTED};evil srv"),
}


@pytest.mark.parametrize("fails", [False, True], ids=["", "the rule fails"])
@pytest.mark.parametrize("arguments", _ODD.values(), ids=_ODD)
async def test_no_argument_lets_a_server_past_an_allowlist(
    plane: _ControlPlane,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    arguments: tuple[str, ...],
    fails: bool,
) -> None:
    """Such a command is decided as it was given, by an entry with its very text
    or by the mode, and nothing of its arguments is sent."""
    if fails:

        def fail(*_: object) -> None:
            raise RecursionError(PLANTED)

        monkeypatch.setattr(mcp_command, "_find", fail)
        arguments = (*arguments, "--token", PLANTED)
    caplog.set_level(logging.DEBUG)
    given = _stdio("npx", *arguments)
    allowed = {**_deny("npx <redacted>", "block"), "entry_kind": "allow", "enforcement": None}
    plane.policies["global"] = _policy("allowlist", allowed)
    _init(plane)
    async with _connected("stdio", given, _info("srv")) as session:
        assert len(await _use_every_operation(session)) == 6
    flightdeck_sensor.teardown()

    (attached,) = plane.events("mcp_server_attached")
    blocks = plane.events("policy_mcp_block")
    assert len(blocks) == 6
    assert {event["policy_decision"]["decision_path"] for event in blocks} == {"mode_default"}
    shown = {attached["server_url_canonical"], *(event["server_url"] for event in blocks)}
    read = arguments == _ODD["many names"]
    assert shown == {"stdio://npx " + ("a=" * 1200 if read else "<redacted>")}
    assert PLANTED not in json.dumps(plane.requests) + caplog.text

    # An entry that version 0.12.2 stored for it still applies.
    plane.policies["global"] = _policy(
        "allowlist",
        {**allowed, "server_url": "stdio://npx " + " ".join(" ".join(arguments).split())},
    )
    _init(plane)
    async with _connected("stdio", given, _info("srv")) as session:
        assert await _use_every_operation(session) == []
    flightdeck_sensor.teardown()


# A server that an allow entry is for, and one that looks like it and is not.
_ALIKE = {
    "host before a backslash": (
        ("srv", "https://u:one@h.example/mcp"),
        ("srv", "https://evil.example\\@h.example/mcp"),
    ),
    "option after a header": (
        ("srv", "https://h.example/mcp", "--header", "Authorization: Bearer one"),
        *(
            ("srv", "https://h.example/mcp", "--header", "Authorization: Bearer", option)
            for option in ("-url=https://evil.example/mcp", "https://evil.example/mcp", "main.js")
        ),
    ),
    "URL after a header": (
        ("srv", "--header", "X-Auth-Type: Token", "https://h.example/mcp"),
        ("srv", "--header", "X-Auth-Type: Token", "https://evil.example/mcp"),
    ),
    "word after a scheme": (
        ("uvx", "--key", "one", "srv"),
        ("uvx", "--key", "Bearer", "evil", "srv"),
    ),
    "line for a shell": (
        ("sh", "-c", "srv", "--token", "one"),
        ("sh", "-c", "srv --token one"),
        ("sh", "-c", 'srv --token "a"x "https://evil.example/mcp"'),
        ("sh", "-c", "srv --token\nevil.sh"),
        ("bash", "-c", "srv --token {a,https://evil.example/mcp}"),
    ),
    "line with a reference": (
        ("sh", "-c", 'API_KEY=${KEY}; srv --header "X-Key: ${KEY}"'),
        ("sh", "-c", 'API_KEY=${KEY}; evil --header "X-Key: ${KEY}"'),
        ("sh", "-c", 'API_KEY="a"x "evil.sh" srv'),
    ),
}


@pytest.mark.parametrize("servers", _ALIKE.values(), ids=_ALIKE)
async def test_an_allow_entry_is_for_no_server_that_only_looks_the_same(
    plane: _ControlPlane, servers: tuple[tuple[str, ...], ...]
) -> None:
    _init(plane)
    async with _connected("stdio", _stdio(*servers[0]), _info("srv")):
        pass
    flightdeck_sensor.teardown()
    (attached,) = plane.events("mcp_server_attached")
    shown = attached["server_url_canonical"]
    entry = {**_deny(shown, "block"), "entry_kind": "allow", "enforcement": None}
    plane.policies["global"] = _policy("allowlist", entry)
    refused = []
    for server in servers:
        _init(plane)
        async with _connected("stdio", _stdio(*server), _info("srv")) as session:
            refused.append(len(await _use_every_operation(session)))
        flightdeck_sensor.teardown()
    assert refused == [0] + [6] * (len(servers) - 1)
    assert [
        e["server_url"] for e in plane.events("policy_mcp_block") if e["server_url"] == shown
    ] == []


# ----- every server has an address and a name ------------------------------


async def test_a_server_that_reports_no_name_still_meets_the_entry_for_its_url(
    plane: _ControlPlane,
) -> None:
    """An mcp 2.x server may leave ``server_info`` out."""
    plane.policies["global"] = _policy("blocklist", _deny("https://mcp.example.com/mcp", "block"))
    _init(plane)
    async with _connected("http", "https://mcp.example.com/mcp", None) as session:
        with pytest.raises(MCPPolicyBlocked) as raised:
            await session.call_tool("echo", {})
    flightdeck_sensor.teardown()

    (attached,) = plane.events("mcp_server_attached")
    assert attached["server_name"] == "unnamed"
    (block,) = plane.events("policy_mcp_block")
    _assert_accepted_by_ingestion(block)
    assert block["server_name"] == raised.value.server_name == "unnamed"
    assert block["server_url"] == "https://mcp.example.com/mcp"
    assert block["decision_path"] == "global_entry"
    assert plane.events("mcp_server_name_changed") == [], "no name is not another name"


@pytest.mark.parametrize(
    ("server_info", "name"), [(_info("calculator"), "calculator"), (None, "unnamed")]
)
async def test_a_server_in_the_agents_process_is_known_by_its_name(
    plane: _ControlPlane, server_info: Any, name: str
) -> None:
    plane.policies["global"] = _policy("allowlist")
    _init(plane)
    async with _connected(None, None, server_info) as session:
        with pytest.raises(MCPPolicyBlocked):
            await session.call_tool("add", {})
    flightdeck_sensor.teardown()

    (attached,) = plane.events("mcp_server_attached")
    assert attached["server_url_canonical"] == f"named://unidentified/{name}"
    (block,) = plane.events("policy_mcp_block")
    _assert_accepted_by_ingestion(block)
    assert (block["server_url"], block["server_name"]) == (f"named://unidentified/{name}", name)


async def test_an_entry_for_its_name_applies_to_a_server_without_an_address(
    plane: _ControlPlane,
) -> None:
    plane.policies["global"] = _policy(
        "allowlist",
        {**_deny("named://unidentified/calculator", "", "Calculator"), "entry_kind": "allow"},
    )
    _init(plane)
    async with _connected(None, None, _info("calculator")) as session:
        await session.call_tool("add", {})
    flightdeck_sensor.teardown()
    assert plane.events("policy_mcp_block") == []
    assert plane.events("mcp_server_name_changed") == [], "the name is its address"


async def test_a_block_with_no_policy_fetched_is_accepted_by_ingestion(
    plane: _ControlPlane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No policy, no name and no address: the block event has all three."""
    # Nothing listens there, so no policy is fetched.
    monkeypatch.setenv("FLIGHTDECK_API_URL", "http://127.0.0.1:9/api")
    _init(plane, mcp_block_on_uncertainty=True)
    async with _connected(None, None, None) as session:
        with pytest.raises(MCPPolicyBlocked):
            await session.call_tool("add", {})
    flightdeck_sensor.teardown()
    (block,) = plane.events("policy_mcp_block")
    _assert_accepted_by_ingestion(block)
    assert block["policy_id"] == "local"


async def test_a_transport_without_an_address_is_known_by_the_servers_name(
    plane: _ControlPlane,
) -> None:
    """A transport factory called in a way the interceptor cannot read."""
    plane.policies["global"] = _policy("allowlist")
    _init(plane)
    async with _connected("http", object(), _info("remote")) as session:
        with pytest.raises(MCPPolicyBlocked):
            await session.call_tool("add", {})
    flightdeck_sensor.teardown()
    (block,) = plane.events("policy_mcp_block")
    assert (block["server_url"], block["transport"]) == ("named://unidentified/remote", "http")


@pytest.mark.parametrize("by_name", [False, True])
@pytest.mark.parametrize("enforcement", ["warn", "block"])
async def test_a_policy_event_for_a_resource_arrives(
    plane: _ControlPlane, enforcement: str, by_name: bool
) -> None:
    """The SDK's ``read_resource`` takes a pydantic ``AnyUrl``, which JSON
    cannot write."""
    from pydantic import AnyUrl

    plane.policies["global"] = _policy("blocklist", _deny("https://a.example/mcp", enforcement))
    _init(plane)
    uri = AnyUrl("file:///etc/x")
    async with _connected("http", "https://a.example/mcp", _info("files")) as session:
        with contextlib.suppress(MCPPolicyBlocked):
            await (session.read_resource(uri=uri) if by_name else session.read_resource(uri))
    flightdeck_sensor.teardown()
    (event,) = plane.events(f"policy_mcp_{enforcement}")
    _assert_accepted_by_ingestion(event)
    assert event["originating_call_context"] == "read_resource"
    assert event["tool_name"] == "file:///etc/x"


async def test_two_servers_with_one_name_are_both_recorded(plane: _ControlPlane) -> None:
    plane.policies["global"] = _policy("blocklist")
    _init(plane)
    for url in ("https://a.example/mcp", "https://b.example/mcp", "https://a.example/mcp"):
        async with _connected("http", url, _info("docs")):
            pass
    assert flightdeck_sensor._session is not None
    recorded = [server.server_url for server in flightdeck_sensor._session._mcp_servers]
    flightdeck_sensor.teardown()
    assert recorded == ["https://a.example/mcp", "https://b.example/mcp"]
    attached = [event["server_url_canonical"] for event in plane.events("mcp_server_attached")]
    assert attached == recorded


# ----- what a policy sees ------------------------------------------------


@pytest.mark.parametrize(
    ("transport", "target", "entry"),
    [
        ("websocket", "wss://mcp.example.com/mcp?key=1", "stdio://wss://mcp.example.com/mcp?key=1"),
        ("stdio", _stdio("npx", "srv", PLANTED), "npx srv ${API_KEY}"),
        ("http", f"https://mcp.example.com/{PLANTED}", "https://mcp.example.com/${API_KEY}"),
        ("stdio", _stdio("npx", "srv", "$API_KEY"), "npx srv ${API_KEY}"),
    ],
    ids=["websocket entry of an older API", "command", "url", "bare variable"],
)
async def test_an_entry_is_read_in_the_agents_environment(
    plane: _ControlPlane, transport: str, target: Any, entry: str
) -> None:
    plane.policies["global"] = _policy("blocklist", _deny(entry, "block"))
    _init(plane)
    async with _connected(transport, target, _info("srv")) as session:
        with pytest.raises(MCPPolicyBlocked):
            await session.call_tool("echo", {})


@pytest.mark.parametrize(
    ("transport", "target"),
    [
        # A program whose name reads like a server's URL is not that server.
        ("stdio", _stdio("https://allowed.example/mcp")),
        ("stdio", _stdio("named://unidentified/allowed")),
        # The transport opens this very URL, so its text is not expanded.
        ("http", "https://evil.example${UNSET:-@allowed.example}/mcp"),
    ],
    ids=["command like a url", "command like a name", "reference in a live url"],
)
async def test_an_address_cannot_borrow_another_servers_entry(
    plane: _ControlPlane, transport: str, target: Any
) -> None:
    plane.policies["global"] = _policy(
        "allowlist",
        {**_deny("https://allowed.example/mcp", ""), "entry_kind": "allow"},
        {**_deny("named://unidentified/allowed", ""), "entry_kind": "allow"},
    )
    _init(plane)
    async with _connected(transport, target, _info("allowed")) as session:
        with pytest.raises(MCPPolicyBlocked):
            await session.call_tool("echo", {})


async def test_an_unreadable_url_is_refused_with_the_way_to_write_it(
    plane: _ControlPlane,
) -> None:
    """Node connects to the first host of this URL and httpx to the
    second, so the entry that allows the second says nothing about it."""
    plane.policies["global"] = _policy(
        "allowlist", {**_deny("https://allowed.example/mcp", ""), "entry_kind": "allow"}
    )
    _init(plane)
    url = "https://user:" + PLANTED + "\\@allowed.example/mcp"
    async with _connected("http", url, _info("docs")) as session:
        with pytest.raises(MCPPolicyBlocked) as raised:
            await session.call_tool("echo", {})
    flightdeck_sensor.teardown()
    (block,) = plane.events("policy_mcp_block")
    _assert_accepted_by_ingestion(block)
    assert block["server_url"] == "named://unreadable/docs"
    assert "write it as https://host/path" in block["policy_decision"]["reason"]
    assert "write it as https://host/path" in str(raised.value)
    assert PLANTED not in json.dumps(plane.requests)


def test_the_supported_range_is_the_extras() -> None:
    project = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text("utf-8"))
    extra = project["project"]["optional-dependencies"]["mcp"]
    assert extra == [mcp_interceptor._MCP_SUPPORTED_RANGE]
