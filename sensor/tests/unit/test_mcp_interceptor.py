"""Unit tests for the MCP interceptor.

Coverage discipline:
    Floor ~20 tests. The mcp SDK is async-only, so there is no sync /
    async doubling that would otherwise pad the count. Every patched
    operation gets one happy-path test, one capture_prompts gate test,
    and one error-path test. Plus fingerprint-capture, multi-server,
    transport-detection, and patch idempotency.

Test strategy:
    Most tests exercise the wrapper factories
    (``_make_async_wrapper`` / ``_make_initialize_wrapper``) directly
    against a fake bound-method receiver. This decouples the assertions
    from real ClientSession instantiation. A handful of integration-
    style tests call ``patch_mcp_classes`` / ``unpatch_mcp_classes``
    end-to-end to verify the patch wiring on the real
    ``mcp.client.session.ClientSession`` class.

    No real network or subprocess. ``mcp`` is installed via the dev
    extra (see pyproject.toml). Tests skip cleanly if the import is
    unavailable so a partial dev install never explodes.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import (
    EventType,
    MCPServerFingerprint,
    SensorConfig,
)
from flightdeck_sensor.interceptor import mcp as mcp_interceptor
from flightdeck_sensor.interceptor.mcp import (
    _PATCH_TABLE,
    _classify_mcp_error,
    _emit_prompt_get,
    _emit_prompt_list,
    _emit_resource_list,
    _emit_resource_read,
    _emit_tool_call,
    _emit_tool_list,
    _make_async_wrapper,
    _make_init_wrapper,
    _make_initialize_wrapper,
    patch_mcp_classes,
    unpatch_mcp_classes,
)
from flightdeck_sensor.transport.client import ControlPlaneClient


def _mcp_distribution_installed() -> bool:
    import importlib.util

    return importlib.util.find_spec("mcp") is not None


# An installed-but-unimportable mcp (for example an unsupported major
# version) must fail this module loudly: skipping would hide the whole
# MCP interceptor suite behind a green run.
if _mcp_distribution_installed() and not mcp_interceptor._MCP_AVAILABLE:
    pytest.fail(
        "mcp is installed but the sensor's import guard failed "
        f"({mcp_interceptor._MCP_IMPORT_ERROR}); refusing to skip the MCP "
        f"interceptor suite silently. Supported: {mcp_interceptor._MCP_SUPPORTED_RANGE}.",
        pytrace=False,
    )

pytestmark = pytest.mark.skipif(
    not mcp_interceptor._MCP_AVAILABLE,
    reason="mcp package not installed in test environment",
)


# ---------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------


def _mcp_error(code: int, message: str, data: Any = None) -> BaseException:
    """The installed mcp's error class: ``McpError(ErrorData)`` on 1.x,
    ``MCPError(code, message)`` on 2.x."""
    error_cls = mcp_interceptor._MCPError
    assert error_cls is not None
    try:
        return error_cls(code, message, data)  # type: ignore[call-arg]
    except TypeError:
        from mcp.types import ErrorData

        error = ErrorData(code=code, message=message, data=data)
        return error_cls(error)  # type: ignore[call-arg]


def _make_sensor_session(*, capture_prompts: bool = False) -> Session:
    """Construct a sensor Session with a mock control-plane client.

    The session's ``event_queue`` is replaced with a MagicMock so tests
    can assert on the exact ``enqueue`` payloads without spinning up a
    real ControlPlaneClient.
    """
    config = SensorConfig(
        server="http://localhost:9999",
        token="tok-test",
        agent_flavor="test-mcp",
        agent_type="production",
        capture_prompts=capture_prompts,
        quiet=True,
    )
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.return_value = (None, False)
    session = Session(config=config, client=client)
    session.event_queue = MagicMock()  # type: ignore[assignment]
    return session


@pytest.fixture()
def install_session(monkeypatch: pytest.MonkeyPatch) -> Session:
    """Install a sensor Session as the active flightdeck-sensor singleton.

    Mirrors the pattern in ``test_patch.py`` -- monkeypatches the module
    global so ``mcp_interceptor._current_session()`` returns our test
    session. Restored automatically at test end.
    """
    import flightdeck_sensor

    session = _make_sensor_session()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    return session


@pytest.fixture()
def install_capturing_session(
    monkeypatch: pytest.MonkeyPatch,
) -> Session:
    """Same as install_session but with capture_prompts=True."""
    import flightdeck_sensor

    session = _make_sensor_session(capture_prompts=True)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    return session


def _bound_receiver(
    server_name: str = "demo-server",
    transport: str | None = "stdio",
) -> SimpleNamespace:
    """Construct a fake ``self`` with the sensor's stashed attributes."""
    return SimpleNamespace(
        _flightdeck_mcp_server_name=server_name,
        _flightdeck_mcp_transport=transport,
    )


def _last_enqueue(session: Session) -> dict[str, Any]:
    """Return the most recent payload passed to event_queue.enqueue."""
    enqueue = session.event_queue.enqueue  # type: ignore[attr-defined]
    assert enqueue.called, "expected event_queue.enqueue to be called"
    return enqueue.call_args[0][0]


# ---------------------------------------------------------------------
# Patch-table structural commitment
# ---------------------------------------------------------------------


def test_patch_table_lists_six_phase_five_event_types() -> None:
    """Exactly six MCP event types are emitted.

    Adding a future plumbing op (complete / ping / progress / logging /
    roots) is one entry in _PATCH_TABLE plus one _emit_* function. If
    a future PR expands this set without an explicit scope
    decision, this test starts failing as a structural reminder.
    """
    expected = {
        "list_tools": EventType.MCP_TOOL_LIST,
        "call_tool": EventType.MCP_TOOL_CALL,
        "list_resources": EventType.MCP_RESOURCE_LIST,
        "read_resource": EventType.MCP_RESOURCE_READ,
        "list_prompts": EventType.MCP_PROMPT_LIST,
        "get_prompt": EventType.MCP_PROMPT_GET,
    }
    actual = {name: et for name, (et, _) in _PATCH_TABLE.items()}
    assert actual == expected


# ---------------------------------------------------------------------
# Tool call -- the headline operation
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_emits_event_with_server_attribution(
    install_session: Session,
) -> None:
    async def fake_orig(self: Any, name: str, arguments: Any = None) -> Any:
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="hello")],
        )

    wrapped = _make_async_wrapper(
        "call_tool",
        fake_orig,
        EventType.MCP_TOOL_CALL,
        _emit_tool_call,
    )
    receiver = _bound_receiver(server_name="demo-server", transport="stdio")

    result = await wrapped(receiver, "echo", {"msg": "hi"})

    assert result is not None
    payload = _last_enqueue(install_session)
    assert payload["event_type"] == "mcp_tool_call"
    assert payload["server_name"] == "demo-server"
    assert payload["transport"] == "stdio"
    assert payload["tool_name"] == "echo"
    assert isinstance(payload["duration_ms"], int)
    # capture_prompts=False: arguments and result must NOT appear.
    assert "arguments" not in payload
    assert "result" not in payload


@pytest.mark.asyncio
async def test_call_tool_with_capture_prompts_includes_arguments_and_result(
    install_capturing_session: Session,
) -> None:
    fake_result = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="42")],
        isError=False,
    )

    async def fake_orig(self: Any, name: str, arguments: Any = None) -> Any:
        # Stub model_dump so _model_to_dict returns a dict.
        fake_result.model_dump = lambda mode="json": {  # type: ignore[attr-defined]
            "content": [{"type": "text", "text": "42"}],
            "isError": False,
        }
        return fake_result

    wrapped = _make_async_wrapper(
        "call_tool",
        fake_orig,
        EventType.MCP_TOOL_CALL,
        _emit_tool_call,
    )
    receiver = _bound_receiver()
    await wrapped(receiver, "add", {"a": 1, "b": 41})

    payload = _last_enqueue(install_capturing_session)
    # Tool args + result live in event_content.tool_input /
    # tool_output. Payload does not carry arguments/result inline;
    # instead has_content=true triggers the event_content fetch path.
    assert "arguments" not in payload
    assert "result" not in payload
    assert payload["has_content"] is True
    content = payload["content"]
    assert content["tool_input"] == {"a": 1, "b": 41}
    assert content["tool_output"] == {
        "content": [{"type": "text", "text": "42"}],
        "isError": False,
    }
    assert content["provider"] == "mcp"


@pytest.mark.asyncio
async def test_call_tool_error_path_emits_structured_error_and_reraises(
    install_session: Session,
) -> None:
    """Failure path lands an event AND re-raises."""
    McpError = mcp_interceptor._MCPError

    async def fake_orig(self: Any, name: str, arguments: Any = None) -> Any:
        raise _mcp_error(-32602, "bad arg")

    wrapped = _make_async_wrapper(
        "call_tool",
        fake_orig,
        EventType.MCP_TOOL_CALL,
        _emit_tool_call,
    )
    receiver = _bound_receiver()

    with pytest.raises(McpError):
        await wrapped(receiver, "broken", {})

    payload = _last_enqueue(install_session)
    assert payload["event_type"] == "mcp_tool_call"
    assert payload["error"]["error_type"] == "invalid_params"
    assert payload["error"]["code"] == -32602
    assert "result" not in payload


def _raising(exc: BaseException) -> Any:
    async def fake_orig(self: Any, *_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return fake_orig


@pytest.mark.parametrize("method", list(_PATCH_TABLE))
@pytest.mark.parametrize("capture_prompts", [True, False])
@pytest.mark.asyncio
async def test_a_failures_text_and_data_are_sent_with_capture_on_only(
    monkeypatch: pytest.MonkeyPatch, method: str, capture_prompts: bool
) -> None:
    """Either can quote what the tool returned."""
    import flightdeck_sensor

    session = _make_sensor_session(capture_prompts=capture_prompts)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    exc = _mcp_error(-32000, "row 1: TOOL-OUTPUT", {"rows": ["TOOL-OUTPUT"]})
    wrapped = _make_async_wrapper(method, _raising(exc), *_PATCH_TABLE[method])
    with pytest.raises(type(exc)):
        await wrapped(_bound_receiver(), "x")

    payload = _last_enqueue(session)
    error = {"error_type": "connection_closed", "error_class": type(exc).__name__, "code": -32000}
    if capture_prompts:
        text = {"message": "row 1: TOOL-OUTPUT", "data": {"rows": ["TOOL-OUTPUT"]}}
        assert payload["error"] == error | text
    else:
        assert payload["error"] == error | {"message": "<redacted>"}
        assert "TOOL-OUTPUT" not in json.dumps(payload, default=str)


@pytest.mark.asyncio
async def test_no_active_session_calls_orig_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sensor inactive: wrapper must fall straight through."""
    import flightdeck_sensor

    monkeypatch.setattr(flightdeck_sensor, "_session", None)
    called_with: dict[str, Any] = {}

    async def fake_orig(self: Any, name: str, arguments: Any = None) -> str:
        called_with["name"] = name
        return "ok"

    wrapped = _make_async_wrapper(
        "call_tool",
        fake_orig,
        EventType.MCP_TOOL_CALL,
        _emit_tool_call,
    )
    result = await wrapped(SimpleNamespace(), "echo")
    assert result == "ok"
    assert called_with == {"name": "echo"}


# ---------------------------------------------------------------------
# List operations -- count + item_names
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_tools_emits_count_and_item_names(install_session: Session) -> None:
    """Discovery family carries item_names so the
    drift-detection workflow can answer "did this server's tool
    inventory change last week" without a separate query."""

    async def fake_orig(self: Any, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            tools=[
                SimpleNamespace(name="echo"),
                SimpleNamespace(name="add"),
                SimpleNamespace(name="multiply"),
            ],
        )

    wrapped = _make_async_wrapper(
        "list_tools",
        fake_orig,
        EventType.MCP_TOOL_LIST,
        _emit_tool_list,
    )
    await wrapped(_bound_receiver())

    payload = _last_enqueue(install_session)
    assert payload["event_type"] == "mcp_tool_list"
    assert payload["count"] == 3
    assert payload["item_names"] == ["echo", "add", "multiply"]
    assert "truncated" not in payload


@pytest.mark.asyncio
async def test_list_resources_emits_count(install_session: Session) -> None:
    async def fake_orig(self: Any, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            resources=[SimpleNamespace(uri="mem://a")],
        )

    wrapped = _make_async_wrapper(
        "list_resources",
        fake_orig,
        EventType.MCP_RESOURCE_LIST,
        _emit_resource_list,
    )
    await wrapped(_bound_receiver())
    assert _last_enqueue(install_session)["count"] == 1


@pytest.mark.asyncio
async def test_list_prompts_emits_count(install_session: Session) -> None:
    async def fake_orig(self: Any, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            prompts=[SimpleNamespace(name="greet"), SimpleNamespace(name="thank")],
        )

    wrapped = _make_async_wrapper(
        "list_prompts",
        fake_orig,
        EventType.MCP_PROMPT_LIST,
        _emit_prompt_list,
    )
    await wrapped(_bound_receiver())
    assert _last_enqueue(install_session)["count"] == 2


# ---------------------------------------------------------------------
# Resource read -- content_bytes always, content gated
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_resource_emits_uri_and_content_bytes_when_capture_off(
    install_session: Session,
) -> None:
    text_piece = SimpleNamespace(text="abc", blob=None, mimeType="text/plain")

    async def fake_orig(self: Any, uri: Any) -> Any:
        return SimpleNamespace(contents=[text_piece])

    wrapped = _make_async_wrapper(
        "read_resource",
        fake_orig,
        EventType.MCP_RESOURCE_READ,
        _emit_resource_read,
    )
    await wrapped(_bound_receiver(), "mem://demo")

    payload = _last_enqueue(install_session)
    assert payload["resource_uri"] == "mem://demo"
    assert payload["content_bytes"] == 3  # len("abc".encode("utf-8"))
    # mime_type and content are MCP-only fields gated by capture_prompts.
    # Lean payload: when capture is off the wrapper does NOT
    # add either field, and the base payload no longer carries the
    # legacy LLM ``content`` placeholder for MCP events.
    assert "mime_type" not in payload
    assert "content" not in payload


@pytest.mark.asyncio
async def test_read_resource_capture_on_includes_mime_and_content(
    install_capturing_session: Session,
) -> None:
    text_piece = SimpleNamespace(text="abc", blob=None, mimeType="text/markdown")
    fake_result = SimpleNamespace(contents=[text_piece])
    fake_result.model_dump = lambda mode="json": {  # type: ignore[attr-defined]
        "contents": [{"text": "abc", "mimeType": "text/markdown"}],
    }

    async def fake_orig(self: Any, uri: Any) -> Any:
        return fake_result

    wrapped = _make_async_wrapper(
        "read_resource",
        fake_orig,
        EventType.MCP_RESOURCE_READ,
        _emit_resource_read,
    )
    await wrapped(_bound_receiver(), "mem://demo")

    payload = _last_enqueue(install_capturing_session)
    assert payload["mime_type"] == "text/markdown"
    assert payload["content"]["contents"][0]["text"] == "abc"


@pytest.mark.asyncio
async def test_read_resource_blob_content_bytes_decodes_base64(
    install_session: Session,
) -> None:
    """``BlobResourceContents.blob`` is base64; size is the decoded length."""
    import base64

    raw = b"\x00\x01\x02\x03\x04"
    encoded = base64.b64encode(raw).decode()
    blob_piece = SimpleNamespace(text=None, blob=encoded, mimeType="application/octet-stream")

    async def fake_orig(self: Any, uri: Any) -> Any:
        return SimpleNamespace(contents=[blob_piece])

    wrapped = _make_async_wrapper(
        "read_resource",
        fake_orig,
        EventType.MCP_RESOURCE_READ,
        _emit_resource_read,
    )
    await wrapped(_bound_receiver(), "mem://blob")

    assert _last_enqueue(install_session)["content_bytes"] == 5


# ---------------------------------------------------------------------
# Get prompt -- name + (gated) arguments + rendered messages
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_prompt_emits_prompt_name_capture_off(
    install_session: Session,
) -> None:
    async def fake_orig(self: Any, name: str, arguments: Any = None) -> Any:
        return SimpleNamespace(messages=[])

    wrapped = _make_async_wrapper(
        "get_prompt",
        fake_orig,
        EventType.MCP_PROMPT_GET,
        _emit_prompt_get,
    )
    await wrapped(_bound_receiver(), "greet", {"name": "Ada"})

    payload = _last_enqueue(install_session)
    assert payload["prompt_name"] == "greet"
    assert "arguments" not in payload
    assert "rendered" not in payload


@pytest.mark.asyncio
async def test_get_prompt_capture_on_includes_arguments_and_rendered(
    install_capturing_session: Session,
) -> None:
    msg1 = SimpleNamespace(role="user", content="hi")
    msg1.model_dump = lambda mode="json": {"role": "user", "content": "hi"}  # type: ignore[attr-defined]
    msg2 = SimpleNamespace(role="assistant", content="hello Ada")
    msg2.model_dump = lambda mode="json": {  # type: ignore[attr-defined]
        "role": "assistant",
        "content": "hello Ada",
    }

    async def fake_orig(self: Any, name: str, arguments: Any = None) -> Any:
        return SimpleNamespace(messages=[msg1, msg2])

    wrapped = _make_async_wrapper(
        "get_prompt",
        fake_orig,
        EventType.MCP_PROMPT_GET,
        _emit_prompt_get,
    )
    await wrapped(_bound_receiver(), "greet", {"name": "Ada"})

    payload = _last_enqueue(install_capturing_session)
    # Prompt arguments + rendered messages live in event_content's
    # dedicated tool_input / tool_output columns, not inline on the
    # payload. Same shape as mcp_tool_call.
    assert "arguments" not in payload
    assert "rendered" not in payload
    assert payload["has_content"] is True
    content = payload["content"]
    assert content["tool_input"] == {"name": "Ada"}
    assert content["tool_output"] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello Ada"},
    ]


# ---------------------------------------------------------------------
# Initialize -- fingerprint capture, no event emit
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_initialize_records_server_fingerprint_and_emits_attached(
    install_session: Session,
) -> None:
    """initialize records the fingerprint AND
    emits one ``mcp_server_attached`` event so the worker UPSERTs
    the dashboard's ``sessions.context.mcp_servers`` array live."""
    fake_caps = SimpleNamespace()
    fake_caps.model_dump = lambda mode="json": {  # type: ignore[attr-defined]
        "tools": {"listChanged": True},
        "resources": None,
        "prompts": None,
    }
    fake_init_result = SimpleNamespace(
        serverInfo=SimpleNamespace(name="demo-server", version="1.0.0"),
        capabilities=fake_caps,
        protocolVersion="2025-03-26",
        instructions="Test server.",
    )

    async def fake_orig(self: Any) -> Any:
        return fake_init_result

    wrapped = _make_initialize_wrapper(fake_orig)
    receiver = _bound_receiver(server_name=None, transport="stdio")  # type: ignore[arg-type]

    result = await wrapped(receiver)

    assert result is fake_init_result
    # Fingerprint lands on the session.
    assert len(install_session._mcp_servers) == 1
    fp = install_session._mcp_servers[0]
    assert fp.name == "demo-server"
    assert fp.version == "1.0.0"

    # Exactly one mcp_server_attached event enqueued.
    enqueue = install_session.event_queue.enqueue  # type: ignore[attr-defined]
    assert enqueue.call_count == 1
    payload = enqueue.call_args[0][0]
    assert payload["event_type"] == "mcp_server_attached"
    assert payload["server_name"] == "demo-server"
    assert payload["transport"] == "stdio"
    assert payload["protocol_version"] == "2025-03-26"
    assert payload["version"] == "1.0.0"
    assert payload["instructions"] == "Test server."
    assert payload["capabilities"] == {
        "tools": {"listChanged": True},
        "resources": None,
        "prompts": None,
    }
    # fingerprint is the 16-hex display form.
    assert isinstance(payload["fingerprint"], str)
    assert len(payload["fingerprint"]) == 16
    # attached_at is an ISO 8601 timestamp.
    assert "T" in payload["attached_at"]
    assert payload["attached_at"].endswith("+00:00")
    # The transport showed no address, so the server's name stands in.
    assert payload["server_url_canonical"] == "named://unidentified/demo-server"


@pytest.mark.asyncio
async def test_initialize_dedup_does_not_re_emit_attached(
    install_session: Session,
) -> None:
    """Idempotency at the source — a second initialize on the
    same (name, address) pair must not re-broadcast the attached
    event. Worker dedups again at the sink, but suppressing the
    duplicate at the source keeps the wire quiet."""
    fake_caps = SimpleNamespace()
    fake_caps.model_dump = lambda mode="json": {  # type: ignore[attr-defined]
        "tools": None,
        "resources": None,
        "prompts": None,
    }
    fake_init_result = SimpleNamespace(
        serverInfo=SimpleNamespace(name="demo-server", version="1.0.0"),
        capabilities=fake_caps,
        protocolVersion="2025-03-26",
        instructions=None,
    )

    async def fake_orig(self: Any) -> Any:
        return fake_init_result

    wrapped = _make_initialize_wrapper(fake_orig)
    receiver = _bound_receiver(server_name=None, transport="stdio")  # type: ignore[arg-type]

    await wrapped(receiver)
    await wrapped(receiver)

    # Only one event emitted across both initializes.
    enqueue = install_session.event_queue.enqueue  # type: ignore[attr-defined]
    assert enqueue.call_count == 1


def test_record_mcp_server_returns_true_for_new_server() -> None:
    """``record_mcp_server`` returns True on a new fingerprint so
    the interceptor knows whether to emit the attached event."""
    session = _make_sensor_session()
    fp = MCPServerFingerprint(
        name="demo",
        transport="stdio",
        protocol_version="2025-03-26",
        version="1.0.0",
    )
    assert session.record_mcp_server(fp) is True
    # Same (name, server_url) tuple — dedup hit.
    fp_dup = MCPServerFingerprint(
        name="demo",
        transport="stdio",
        protocol_version="2025-03-26",
        version="2.0.0",  # different version — still dedups
    )
    assert session.record_mcp_server(fp_dup) is False
    # Different address — distinct entry.
    fp_other = MCPServerFingerprint(
        name="demo",
        transport="stdio",
        protocol_version="2025-03-26",
        version="1.0.0",
        server_url="stdio://npx other",
    )
    assert session.record_mcp_server(fp_other) is True


def test_session_records_mcp_server_dedup_by_name_and_address() -> None:
    session = _make_sensor_session()
    fp1 = MCPServerFingerprint(
        name="demo",
        transport="stdio",
        protocol_version="2025-03-26",
        version="1.0.0",
    )
    fp2 = MCPServerFingerprint(
        name="demo",
        transport="stdio",
        protocol_version="2025-03-26",
        version="1.0.1",
    )
    fp3 = MCPServerFingerprint(
        name="demo",
        transport="sse",
        protocol_version="2025-03-26",
        version="1.0.0",
        server_url="https://demo.example/sse",
    )
    session.record_mcp_server(fp1)
    session.record_mcp_server(fp2)  # dedup -- same name + address as fp1
    session.record_mcp_server(fp3)  # different address -- distinct entry
    assert len(session._mcp_servers) == 2
    assert session._mcp_servers[0].version == "1.0.0"  # original wins on dedup
    assert session._mcp_servers[1].transport == "sse"


def test_session_start_payload_includes_mcp_servers_in_context() -> None:
    """Servers recorded before session_start land in context.mcp_servers."""
    session = _make_sensor_session()
    session.record_mcp_server(
        MCPServerFingerprint(
            name="demo",
            transport="stdio",
            protocol_version="2025-03-26",
            version="1.0.0",
        ),
    )
    payload = session._build_payload(EventType.SESSION_START)
    assert "context" in payload
    assert payload["context"]["mcp_servers"] == [
        {
            "name": "demo",
            "transport": "stdio",
            "protocol_version": "2025-03-26",
            "version": "1.0.0",
            "capabilities": {},
            "instructions": None,
            "server_url": "",
        },
    ]


def test_session_start_payload_carries_int_protocol_version_unchanged() -> None:
    """Don't stringify SDK ``protocolVersion`` (str | int)."""
    session = _make_sensor_session()
    session.record_mcp_server(
        MCPServerFingerprint(
            name="future",
            transport="stdio",
            protocol_version=42,  # integer protocol version, future SDK shape
            version="9.9.9",
        ),
    )
    payload = session._build_payload(EventType.SESSION_START)
    fingerprint = payload["context"]["mcp_servers"][0]
    assert fingerprint["protocol_version"] == 42
    assert isinstance(fingerprint["protocol_version"], int)


def test_mcp_event_payload_omits_llm_baseline_fields() -> None:
    """Lean MCP payload.

    MCP events must NOT carry the LLM-baseline columns that are perpetually
    null for MCP traffic. This test is the structural floor: any future
    edit to ``Session._build_payload`` that re-adds an LLM column to MCP
    events fails this test as a deliberate reminder of the lean-payload rule.
    """
    session = _make_sensor_session()
    payload = session._build_payload(
        EventType.MCP_TOOL_CALL,
        server_name="x",
        transport="stdio",
        tool_name="echo",
        duration_ms=10,
    )
    forbidden = {
        "model",
        "tokens_input",
        "tokens_output",
        "tokens_total",
        "tokens_cache_read",
        "tokens_cache_creation",
        "latency_ms",
        "tool_input",
        "tool_result",
        "has_content",
        "content",
    }
    leaked = forbidden & payload.keys()
    assert leaked == set(), (
        f"MCP payload leaked LLM-baseline fields: {sorted(leaked)}. "
        "MCP events must not carry LLM-shape "
        "columns. Re-tag MCP-specific extras explicitly if needed."
    )
    # Common fields that DO carry through to MCP events.
    for required in (
        "session_id",
        "agent_id",
        "agent_name",
        "agent_type",
        "client_type",
        "user",
        "hostname",
        "host",
        "event_type",
        "framework",
        "tokens_used_session",
        "token_limit_session",
        "timestamp",
    ):
        assert required in payload, f"MCP payload missing required field: {required}"


def test_non_mcp_event_payload_still_carries_llm_baseline() -> None:
    """The lean refactor must NOT remove LLM fields from non-MCP events."""
    session = _make_sensor_session()
    payload = session._build_payload(EventType.POST_CALL)
    for required in (
        "model",
        "tokens_input",
        "tokens_output",
        "tokens_total",
        "tokens_cache_read",
        "tokens_cache_creation",
        "latency_ms",
        "tool_name",
        "tool_input",
        "tool_result",
        "has_content",
        "content",
    ):
        assert required in payload, (
            f"Non-MCP event lost LLM-baseline field {required!r}. "
            "The lean refactor was supposed to branch on event_type, "
            "not strip these fields globally."
        )


def test_post_call_payload_does_not_include_mcp_servers_context() -> None:
    """Per-event payloads stay lean -- mcp_servers ships only on session_start."""
    session = _make_sensor_session()
    session.record_mcp_server(
        MCPServerFingerprint(
            name="demo",
            transport="stdio",
            protocol_version="2025-03-26",
            version="1.0.0",
        ),
    )
    payload = session._build_payload(EventType.POST_CALL)
    assert "context" not in payload


# ---------------------------------------------------------------------
# Transport detection by the read stream
# ---------------------------------------------------------------------


def test_init_wrapper_notes_the_transport_of_the_read_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClientSession.__init__ wrapper looks read_stream up among the open ones."""
    captured: dict[str, Any] = {}

    def fake_orig_init(self: Any, *args: Any, **kwargs: Any) -> None:
        captured["args"] = args

    wrapped_init = _make_init_wrapper(fake_orig_init)
    read_stream = SimpleNamespace()
    monkeypatch.setattr(mcp_interceptor, "_open_streams", {})
    mcp_interceptor._keep((read_stream,), "http", "")
    write_stream = SimpleNamespace()

    receiver = SimpleNamespace()
    wrapped_init(receiver, read_stream, write_stream)

    assert getattr(receiver, mcp_interceptor._INSTANCE_TRANSPORT_ATTR) == "http"


def test_init_wrapper_leaves_the_transport_of_a_manual_stream_unset() -> None:
    """Manually-constructed streams are of no transport of the SDK."""

    def fake_orig_init(self: Any, *args: Any, **kwargs: Any) -> None:
        pass

    wrapped_init = _make_init_wrapper(fake_orig_init)
    read_stream = SimpleNamespace()
    write_stream = SimpleNamespace()

    receiver = SimpleNamespace()
    wrapped_init(receiver, read_stream, write_stream)

    assert not hasattr(receiver, mcp_interceptor._INSTANCE_TRANSPORT_ATTR)


# ---------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------


def test_classify_mcp_error_handles_jsonrpc_codes() -> None:
    err = _mcp_error(-32602, "bad params")
    classified = _classify_mcp_error(err, capture_prompts=True)
    assert classified["error_type"] == "invalid_params"
    assert classified["code"] == -32602
    assert classified["message"] == "bad params"
    # McpError on mcp 1.x, MCPError on 2.x.
    assert classified["error_class"] == type(err).__name__


def test_classify_mcp_error_maps_the_request_timeout_code() -> None:
    """mcp 2.x's dispatchers raise the JSON-RPC request-timeout code
    (-32001) when a request outlives its read timeout."""
    classified = _classify_mcp_error(_mcp_error(-32001, "request timed out"), capture_prompts=False)
    assert classified["error_type"] == "timeout"
    assert classified["code"] == -32001


def test_model_dump_uses_the_protocol_field_names() -> None:
    """Results are stored under the protocol's JSON names on both mcp
    lines (2.x models use snake_case fields with camelCase aliases)."""
    from mcp.types import CallToolResult, TextContent

    result = CallToolResult(content=[TextContent(type="text", text="42")], isError=False)
    dumped = mcp_interceptor._model_to_dict(result)
    assert dumped["isError"] is False
    assert "is_error" not in dumped


def test_client_target_reads_url_and_stdio_parameters() -> None:
    from mcp.client.stdio import StdioServerParameters

    assert mcp_interceptor._client_target("https://mcp.example/mcp") == (
        "http",
        "https://mcp.example/mcp",
    )
    params = StdioServerParameters(command="uvx", args=["mcp-server-git", "--repo", "."])
    assert mcp_interceptor._client_target(params) == (
        "stdio",
        ("uvx", "mcp-server-git", "--repo", "."),
    )
    assert mcp_interceptor._client_target(object()) == (None, "")


def test_classify_mcp_error_handles_timeout() -> None:
    classified = _classify_mcp_error(TimeoutError("slow"), capture_prompts=False)
    assert classified["error_type"] == "timeout"
    assert classified["error_class"] == "TimeoutError"


def test_classify_mcp_error_falls_back_to_other() -> None:
    classified = _classify_mcp_error(RuntimeError("boom"), capture_prompts=False)
    assert classified["error_type"] == "other"
    assert classified["error_class"] == "RuntimeError"


# ---------------------------------------------------------------------
# Patch / unpatch wiring (integration-ish, against real ClientSession)
# ---------------------------------------------------------------------


def test_patch_mcp_classes_idempotent() -> None:
    """Second call must not double-wrap. Unpatch must restore the original."""
    from mcp.client.session import ClientSession

    orig_call_tool = ClientSession.call_tool

    patch_mcp_classes(quiet=True)
    once_patched = ClientSession.call_tool
    assert once_patched is not orig_call_tool

    patch_mcp_classes(quiet=True)  # second call -- no-op
    twice_patched = ClientSession.call_tool
    assert twice_patched is once_patched

    unpatch_mcp_classes(quiet=True)
    assert ClientSession.call_tool is orig_call_tool


def test_unpatch_without_patch_is_noop() -> None:
    """Symmetry guard -- mirror litellm interceptor's idempotent unpatch."""
    unpatch_mcp_classes(quiet=True)
    unpatch_mcp_classes(quiet=True)


def test_patch_unpatch_cycle_restores_every_method() -> None:
    """All 6 patched ops + initialize + __init__ round-trip cleanly."""
    from mcp.client.session import ClientSession

    originals = {
        name: getattr(ClientSession, name)
        for name in ("__init__", "initialize", *_PATCH_TABLE.keys())
    }

    patch_mcp_classes(quiet=True)
    unpatch_mcp_classes(quiet=True)

    for name, orig in originals.items():
        assert getattr(ClientSession, name) is orig, f"unpatch did not restore ClientSession.{name}"


# ---------------------------------------------------------------------
# Content overflow gating
#
# The 8 KiB inline threshold + 2 MiB hard cap routing live in
# interceptor/mcp.py::_gate_mcp_field. Tests exercise the wrapper
# factory at the threshold boundaries to confirm:
#   * small content: inline as today, no has_content flag.
#   * large content: per-field marker inline, has_content=true,
#     wire ``content`` carries an event_content-shaped dict.
#   * hard-cap content: marker inline with _capped, has_content NOT
#     set (no full content preserved).
# ---------------------------------------------------------------------


def _big_dict(approx_bytes: int) -> dict[str, Any]:
    """Build a JSON-serialisable dict whose JSON-bytes length is
    approximately ``approx_bytes``. The character-per-byte ratio is
    1:1 for ASCII keys and values, so a single ``"x" * approx_bytes``
    string buys the budget without nesting explosion."""
    return {"blob": "x" * approx_bytes}


@pytest.mark.asyncio
async def test_call_tool_capture_routes_to_event_content_dedicated_columns(
    install_capturing_session: Session,
) -> None:
    """Tool args + result always route through
    event_content.tool_input / tool_output regardless of size.
    There is no inline-vs-overflow split (small inline on payload,
    large overflowed to event_content with input/response
    repurposing) — the operator queries event_content.tool_input
    directly without column-name semantics gymnastics.
    has_content=true triggers the /v1/events/:id/content fetch
    path."""
    fake_result = SimpleNamespace(content=[])
    fake_result.model_dump = lambda mode="json": {"content": []}  # noqa: ARG005

    async def fake_orig(self: Any, name: str, arguments: Any = None) -> Any:
        return fake_result

    wrapped = _make_async_wrapper(
        "call_tool",
        fake_orig,
        EventType.MCP_TOOL_CALL,
        _emit_tool_call,
    )
    await wrapped(_bound_receiver(), "echo", {"text": "small"})

    payload = _last_enqueue(install_capturing_session)
    # Inline arguments / result fields are GONE.
    assert "arguments" not in payload
    assert "result" not in payload
    # Capture lives in event_content under dedicated columns.
    assert payload["has_content"] is True
    content = payload["content"]
    assert content["tool_input"] == {"text": "small"}
    assert content["tool_output"] == {"content": []}
    # provider tagged "mcp" so the dashboard's content viewer can
    # branch on origin (LLM tool_call uses provider="llm").
    assert content["provider"] == "mcp"


@pytest.mark.asyncio
async def test_call_tool_large_payload_lands_via_same_path(
    install_capturing_session: Session,
) -> None:
    """Large payloads do not trigger a separate overflow code
    path with truncation markers: ALL captured content goes
    through event_content via the same code path — no size
    threshold splitting, no truncation markers. The
    operator-actionable contract is uniform regardless of
    payload size."""
    big = _big_dict(20 * 1024)  # 20 KiB
    fake_result = SimpleNamespace(content=[])
    fake_result.model_dump = lambda mode="json": big  # noqa: ARG005

    async def fake_orig(self: Any, name: str, arguments: Any = None) -> Any:
        return fake_result

    wrapped = _make_async_wrapper(
        "call_tool",
        fake_orig,
        EventType.MCP_TOOL_CALL,
        _emit_tool_call,
    )
    await wrapped(_bound_receiver(), "fetch", {"url": "ex"})

    payload = _last_enqueue(install_capturing_session)
    assert "result" not in payload
    assert payload["has_content"] is True
    # Full payload preserved in event_content.tool_output — no
    # truncation marker, no size cap (the 2 MiB hard cap of the
    # _gate_mcp_field path does not apply to tool capture; it
    # lives only on resource_read body overflow).
    assert payload["content"]["tool_output"] == big


@pytest.mark.asyncio
async def test_resource_read_large_content_overflows(
    install_capturing_session: Session,
) -> None:
    """Large file content via read_resource: has_content=true,
    wire content = event_content shape (not the inline body).
    """
    big_text = "x" * (20 * 1024)
    text_piece = SimpleNamespace(text=big_text, blob=None, mimeType="text/plain")
    fake_result = SimpleNamespace(contents=[text_piece])
    fake_result.model_dump = lambda mode="json": {  # noqa: ARG005
        "contents": [{"text": big_text, "mimeType": "text/plain"}],
    }

    async def fake_orig(self: Any, uri: Any) -> Any:
        return fake_result

    wrapped = _make_async_wrapper(
        "read_resource",
        fake_orig,
        EventType.MCP_RESOURCE_READ,
        _emit_resource_read,
    )
    await wrapped(_bound_receiver(), "mem://big-log")

    payload = _last_enqueue(install_capturing_session)
    # Always-emitted metadata stays in payload regardless of overflow.
    assert payload["resource_uri"] == "mem://big-log"
    assert payload["content_bytes"] == len(big_text)
    assert payload["mime_type"] == "text/plain"
    # Overflowed: has_content flips true; the inline ``content`` field
    # carries the event_content shape (worker InsertEventContent
    # consumes it). The dashboard discriminates via has_content alone.
    assert payload["has_content"] is True
    assert payload["content"]["provider"] == "mcp"
    assert payload["content"]["response"] == {
        "contents": [{"text": big_text, "mimeType": "text/plain"}]
    }


@pytest.mark.asyncio
async def test_resource_read_small_content_stays_inline(
    install_capturing_session: Session,
) -> None:
    """Below threshold: inline ReadResourceResult, has_content=false."""
    small_text = "hello"
    text_piece = SimpleNamespace(
        text=small_text,
        blob=None,
        mimeType="text/plain",
    )
    fake_result = SimpleNamespace(contents=[text_piece])
    fake_result.model_dump = lambda mode="json": {  # noqa: ARG005
        "contents": [{"text": small_text}],
    }

    async def fake_orig(self: Any, uri: Any) -> Any:
        return fake_result

    wrapped = _make_async_wrapper(
        "read_resource",
        fake_orig,
        EventType.MCP_RESOURCE_READ,
        _emit_resource_read,
    )
    await wrapped(_bound_receiver(), "mem://demo")

    payload = _last_enqueue(install_capturing_session)
    assert payload["content"] == {"contents": [{"text": small_text}]}
    assert payload.get("has_content", False) is False


@pytest.mark.asyncio
async def test_prompt_get_capture_routes_to_event_content(
    install_capturing_session: Session,
) -> None:
    """Prompt arguments + rendered messages live in
    event_content's dedicated tool_input / tool_output columns, not
    inline on the payload. Same shape as mcp_tool_call — no
    size-threshold split, all captured content in event_content."""
    big_msg_text = "x" * (15 * 1024)
    msg = SimpleNamespace(role="user", content=big_msg_text)
    msg.model_dump = lambda mode="json": {  # noqa: ARG005
        "role": "user",
        "content": big_msg_text,
    }

    async def fake_orig(self: Any, name: str, arguments: Any = None) -> Any:
        return SimpleNamespace(messages=[msg])

    wrapped = _make_async_wrapper(
        "get_prompt",
        fake_orig,
        EventType.MCP_PROMPT_GET,
        _emit_prompt_get,
    )
    await wrapped(_bound_receiver(), "system_prompt", {"name": "Ada"})

    payload = _last_enqueue(install_capturing_session)
    # Inline arguments / rendered fields are GONE.
    assert "arguments" not in payload
    assert "rendered" not in payload
    # Capture lives in event_content under dedicated columns.
    assert payload["has_content"] is True
    content = payload["content"]
    assert content["tool_input"] == {"name": "Ada"}
    assert content["tool_output"] == [
        {"role": "user", "content": big_msg_text},
    ]


def test_overflow_constants_are_named() -> None:
    """Overflow thresholds live as named constants so the
    ``feedback_named_constants_justification`` memory rule is honoured.
    """
    assert mcp_interceptor._MCP_INLINE_THRESHOLD_BYTES == 8 * 1024
    assert mcp_interceptor._MCP_HARD_CAP_BYTES == 2 * 1024 * 1024
