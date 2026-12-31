"""MCP interceptor: patches ``mcp.client.session.ClientSession``.

The official Python ``mcp`` SDK exposes every Model Context Protocol
operation as an async method on a single class, ``ClientSession``.
``ClientSession`` is constructed with a pair of ``anyio`` memory streams
produced by one of the transport helpers (``stdio_client``, ``sse_client``,
``streamable_http_client`` / ``streamablehttp_client``, ``websocket_client``);
the class itself is transport-agnostic. One class-level patch on its
methods therefore catches every transport simultaneously.

Every framework that wraps MCP routes traffic through this exact
``ClientSession`` (LangChain via ``langchain-mcp-adapters``, LlamaIndex
via ``llama-index-tools-mcp``, CrewAI via ``mcpadapt``). Patching at
the SDK seam is the single point that covers every framework's MCP
traffic.

Patch shape diverges from the descriptor-based Anthropic/OpenAI patches
intentionally. ``ClientSession`` methods are bound async instance methods
called repeatedly per session, not factory ``cached_property`` resources
materialised once. The descriptor pattern does not fit; we replace the
unbound methods on the class via ``setattr`` and stash originals on a
sentinel attribute for restoration on :func:`unpatch_mcp_classes`.

Six event types are emitted:

* ``MCP_TOOL_LIST``    — ``ClientSession.list_tools``
* ``MCP_TOOL_CALL``    — ``ClientSession.call_tool``
* ``MCP_RESOURCE_LIST``— ``ClientSession.list_resources``
* ``MCP_RESOURCE_READ``— ``ClientSession.read_resource``
* ``MCP_PROMPT_LIST``  — ``ClientSession.list_prompts``
* ``MCP_PROMPT_GET``   — ``ClientSession.get_prompt``

``ClientSession.initialize`` is patched too but does not emit a wire
event — it captures the server fingerprint (name, version, protocol
version, capabilities, instructions) onto the sensor's session via
:meth:`Session.record_mcp_server`, and stashes ``server_name`` /
``transport`` on the ClientSession instance so subsequent per-call
emissions can attribute server identity in O(1).

The protocol-plumbing surface (``complete``, ``send_ping``,
``send_progress_notification``, ``set_logging_level``,
``send_roots_list_changed``) is intentionally NOT patched.
Adding a future operation is a one-line change to ``_PATCH_TABLE``
plus one ``_emit_*`` function — the patch infrastructure is built for
extension.

Transport detection: each of the four transport context managers
(``stdio_client``, ``sse_client``, ``streamablehttp_client``,
``websocket_client``) is patched to mark the ``read`` stream object
with a ``_flightdeck_transport`` attribute. ``ClientSession.__init__``
is patched to read the marker off its ``read_stream`` argument and
copy the transport label onto ``self._flightdeck_mcp_transport``.
``_get_session_id`` returned by ``streamable_http_client``'s 3-tuple
is preserved unchanged. When no transport marker is present (e.g. a
caller constructs ClientSession with manually-built streams)
``transport`` is ``None``.
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import inspect
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.core.tool_capture import REDACTED, build_tool_capture_content
from flightdeck_sensor.core.types import EventType, MCPServerFingerprint
from flightdeck_sensor.interceptor.mcp_identity import (
    UNNAMED_SERVER,
    fingerprint_short,
    shown_form,
    unidentified,
)
from flightdeck_sensor.interceptor.tool_credentials import credentials_to_keep

if TYPE_CHECKING:
    from flightdeck_sensor.core.session import Session
    from flightdeck_sensor.interceptor.mcp_identity import Kind

_log = logging.getLogger("flightdeck_sensor.interceptor.mcp")


# ----------------------------------------------------------------------
# mcp SDK availability
# ----------------------------------------------------------------------

# Keep in sync with the ``mcp`` extra in pyproject.toml.
_MCP_SUPPORTED_RANGE = "mcp>=1.30,<3"

# The error class is McpError on mcp 1.x and MCPError on 2.x; looked up
# by name so the module type-checks against either line.
_MCPError: Any = None

try:
    import mcp.shared.exceptions as _mcp_exceptions
    from mcp.client.session import ClientSession as _MCPClientSession

    _MCPError = getattr(_mcp_exceptions, "MCPError", None) or getattr(
        _mcp_exceptions, "McpError", None
    )
    if _MCPError is None:
        raise ImportError("mcp.shared.exceptions defines neither MCPError nor McpError")
    _MCP_AVAILABLE = True
    _MCP_IMPORT_ERROR: ImportError | None = None
except ImportError as _import_exc:  # pragma: no cover - mcp not installed
    _MCPClientSession = None  # type: ignore[assignment,misc]
    _MCP_AVAILABLE = False
    _MCP_IMPORT_ERROR = _import_exc


def _installed_mcp_version() -> str | None:
    """Version of the installed ``mcp`` distribution, or None when absent.

    A bare ImportError cannot tell "mcp is not installed" (a silent
    no-op is right) from "mcp is installed but exposes a surface the
    guard cannot import" (the user asked for MCP observation and is
    not getting it, so they must hear about it).
    """
    try:
        return importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        return None


# Captured originals stashed on the ClientSession class so unpatch can
# restore them. Mirror the litellm interceptor's "stash on the patched
# object itself" pattern -- safe across module reloads and multiple
# patch / unpatch cycles.
_ORIG_ATTR_PREFIX = "_flightdeck_orig_"
_PATCHED_SENTINEL = "_flightdeck_patched"

# Stream marker attribute. Transport-client wrappers attach this onto
# the read stream they yield; the patched ClientSession.__init__ copies
# it onto the session instance for fast lookup at call time.
_TRANSPORT_MARKER = "_flightdeck_transport"
# Per-stream URL marker. Transport-context wrappers
# stamp the server's address, as given, onto the read+write streams;
# the patched ClientSession.__init__ copies it onto the session
# instance for per-call policy enforcement to read.
_STREAM_URL_MARKER = "_flightdeck_server_url"
# Per-stream marker of what the application connects with (see _Connection),
# copied onto the session instance in the same way.
_STREAM_CONNECTION_MARKER = "_flightdeck_connection"

# Per-instance attributes set by patched initialize / __init__ so the
# call-time wrappers can attribute events without recomputing.
_INSTANCE_TRANSPORT_ATTR = "_flightdeck_mcp_transport"
_INSTANCE_SERVER_NAME_ATTR = "_flightdeck_mcp_server_name"
# The server's URL or command line as the transport was given it, which
# can hold a secret: the policy is evaluated on it, and only its shown form
# goes into an event (see _server_address). Absent for a server in the
# agent's own process.
_INSTANCE_SERVER_URL_ATTR = "_flightdeck_mcp_server_url"
_INSTANCE_CONNECTION_ATTR = "_flightdeck_mcp_connection"

# Content-overflow thresholds.
#
# Inline threshold (8 KiB): fields below this serialized size land
# inline in the event payload. Common-case MCP responses (small tool
# call results, short rendered prompts) stay inline so the timeline
# row renders without a follow-up fetch.
#
# Hard cap (2 MiB): fields above this size are dropped entirely with a
# ``_capped`` marker and only their byte count is recorded. An agent
# calling ``read_resource`` against a 500 MB log file shouldn't crash
# Flightdeck or bloat Postgres rows past TOAST sanity.
#
# Range between threshold and hard cap: full content is stripped from
# the inline payload, replaced with a ``{"_truncated": true, "size":
# N}`` marker, AND shipped to the event_content table via the
# existing has_content=true path (the same machinery LLM prompts use
# for the same problem class). The dashboard's MCPEventDetails reads
# the marker, surfaces a "Load full response" affordance, and fetches
# /v1/events/:id/content on click.
#
# Exact byte values, not bit-shifted, so a future operator reading the
# constants understands the threshold at a glance without arithmetic.
_MCP_INLINE_THRESHOLD_BYTES = 8 * 1024
_MCP_HARD_CAP_BYTES = 2 * 1024 * 1024

# What gets a server past the rule for a URL that common parsers read
# differently, which matches no policy entry. The Claude Code plugin says
# the same (plugin/hooks/scripts/mcp_policy.mjs).
_UNREADABLE_URL_FIX = (
    "Flightdeck cannot read this server's URL for certain; write it as "
    "https://host/path, with an IPv6 address in brackets and an international host in its xn-- form"
)

# Synchronous flush window when emitting a POLICY_MCP_BLOCK event.
# The block event must land before the agent sees the
# tear-down exception, but BudgetExceededError-style raises can race
# the queue drain thread. 5 s is the longest pause we'll tolerate
# adding to the LLM hot path on a block — bigger than the typical
# control-plane round-trip (sub-second) by a wide margin, smaller
# than the operator's "is this hung?" perception threshold.
_MCP_BLOCK_FLUSH_TIMEOUT_SECS = 5.0


# ----------------------------------------------------------------------
# What the application connects with
# ----------------------------------------------------------------------

# Headers that say how a client speaks HTTP. httpx puts them among a client's
# headers itself; none is a credential, and each value is ordinary text.
_HTTP_HEADERS = frozenset({"accept", "accept-encoding", "connection", "content-type", "user-agent"})


class _Connection(NamedTuple):
    """The application's own objects, which it can change while the connection
    is open: a token is renewed in the headers of its HTTP client."""

    url: str
    headers: tuple[Any, ...] = ()
    auth: Any = None


def _connection(given: dict[str, Any]) -> _Connection | None:
    """The connection a transport opens that is ``given`` these arguments, by
    their names; None for one without a URL."""
    url = given.get("url")
    if not isinstance(url, str):
        return None
    client = given.get("http_client")
    headers = (given.get("headers"), getattr(client, "headers", None))
    auth = given.get("auth") or getattr(client, "auth", None)
    return _Connection(url, tuple(each for each in headers if each), auth)


def _set_connection_on(stream: Any, connection: _Connection) -> None:
    """On the stream, or on the one it wraps: mcp 2.x's own takes no attribute."""
    for each in (stream, getattr(stream, "_inner", None)):
        with contextlib.suppress(Exception):
            setattr(each, _STREAM_CONNECTION_MARKER, connection)
            return


def _connection_on(stream: Any) -> _Connection | None:
    for each in (stream, getattr(stream, "_inner", None)):
        connection = getattr(each, _STREAM_CONNECTION_MARKER, None)
        if isinstance(connection, _Connection):
            return connection
    return None


def _authorization(auth: Any) -> Any:
    """What an HTTP client's ``auth`` sends, where that can be read: httpx's
    header for a user and a password, and the token the SDK's OAuth has now."""
    tokens = getattr(getattr(auth, "context", None), "current_tokens", None)
    return getattr(auth, "_auth_header", None) or getattr(tokens, "access_token", None)


def _remember_connection(connection: _Connection | None) -> None:
    """Have the credentials the application connects with taken out of what is
    captured from now on, as those it gives a tool its provider runs: the
    server, and the HTTP client, can quote them in an error or an answer, and
    the application can hand that text to a model. Nothing with capture off,
    when no such text is sent."""
    session = _current_session()
    if connection is None or session is None or not session.config.capture_prompts:
        return
    try:
        headers = [
            {name: value for name, value in dict(each).items() if name.lower() not in _HTTP_HEADERS}
            for each in connection.headers
        ]
        headers.append({"authorization": _authorization(connection.auth)})
    except Exception as exc:
        log_fault(_log, "read the headers of an MCP connection; only its URL is remembered", exc)
        headers = []
    credentials_to_keep({"mcp_servers": [{"url": connection.url, "headers": headers}]})


# ----------------------------------------------------------------------
# Sensor session lookup
# ----------------------------------------------------------------------


def _current_session() -> Session | None:
    """Lazy lookup of the active flightdeck-sensor session.

    Matches the helper in the Anthropic / OpenAI / litellm interceptors --
    imported at call time to avoid a circular import between the sensor
    package's ``__init__`` and the interceptor modules.
    """
    import flightdeck_sensor

    return flightdeck_sensor._session


# ----------------------------------------------------------------------
# Capability / result serialisers (capture_prompts gated)
# ----------------------------------------------------------------------


def _model_to_dict(obj: Any) -> Any:
    """Best-effort pydantic dump.

    The mcp SDK returns pydantic models for every result type. ``model_dump()``
    yields a JSON-serialisable dict. If the object is already a primitive (or
    raises during dump), we return it unchanged rather than silently dropping
    the field — the worker tolerates extra payload shape.
    """
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        try:
            # by_alias gives the protocol's own JSON names on both SDK
            # lines: mcp 1.x models use camelCase field names, 2.x
            # snake_case fields with camelCase aliases.
            return dump(mode="json", by_alias=True)
        except TypeError:
            # A model_dump without by_alias (a non-pydantic look-alike).
            try:
                return dump(mode="json")
            except Exception:  # pragma: no cover - defensive only
                return None
        except Exception:  # pragma: no cover - defensive only
            return None
    return obj


def _capabilities_dict(capabilities: Any) -> dict[str, Any]:
    """Convert ``InitializeResult.capabilities`` to a JSON-safe dict.

    Returns an empty dict on any extraction failure so the worker still
    receives a valid (just empty) capabilities map.
    """
    if capabilities is None:
        return {}
    dumped = _model_to_dict(capabilities)
    if isinstance(dumped, dict):
        return dumped
    return {}


# ----------------------------------------------------------------------
# Content-size gating helpers
# ----------------------------------------------------------------------


def _serialized_size_bytes(value: Any) -> int:
    """Estimate the wire size of ``value`` in UTF-8-encoded JSON bytes.

    The threshold check at emit time uses this estimate to decide
    inline vs event_content overflow. ``json.dumps`` covers the common
    case (dicts/lists/primitives the SDK already produced); on a
    serialisation failure we treat the field as "very large" so the
    overflow path runs and the operator sees a truncation marker
    rather than a silently-dropped field. ``default=str`` accepts
    pydantic model fragments / datetimes / AnyUrl instances cleanly.
    """
    if value is None:
        return 0
    try:
        return len(json.dumps(value, default=str).encode("utf-8"))
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return _MCP_HARD_CAP_BYTES + 1


def _truncation_marker(size: int, *, capped: bool = False) -> dict[str, Any]:
    """Sentinel placed inline in the event payload when a content field
    is moved to event_content (or dropped entirely at the hard cap).

    The dashboard branches on ``_truncated`` to render the "Load full
    response" affordance; ``size`` shows the operator the original
    serialized byte count. ``_capped`` indicates the field was over
    the 2 MiB hard cap — no full content was preserved at all.
    """
    marker: dict[str, Any] = {"_truncated": True, "size": size}
    if capped:
        marker["_capped"] = True
    return marker


def _gate_mcp_field(value: Any) -> tuple[Any, Any, dict[str, Any] | None]:
    """Decide inline vs overflow for a single capture-gated MCP field.

    Returns ``(inline_value, overflow_value, marker)``:

    * ``inline_value``: what to put in the inline event payload extras.
      ``value`` itself when below threshold; the truncation marker
      (a small dict) when above; ``None`` when the input was ``None``.
    * ``overflow_value``: the full content destined for the
      event_content row, or ``None`` if the field stays inline / was
      dropped at the hard cap.
    * ``marker``: the raw marker dict when overflow happened, or
      ``None`` when the field stayed inline / was null. Surfaced
      separately so the caller can summarise overflow at the
      event level.

    The hard cap is enforced strictly: at >2 MiB we do NOT preserve
    the full content (the wire transfer would itself become a
    pathology). The marker carries ``_capped: True`` so the dashboard
    can render "content too large to capture" rather than offering a
    "Load full response" affordance that returns nothing.
    """
    if value is None:
        return None, None, None
    size = _serialized_size_bytes(value)
    if size <= _MCP_INLINE_THRESHOLD_BYTES:
        return value, None, None
    if size > _MCP_HARD_CAP_BYTES:
        marker = _truncation_marker(size, capped=True)
        return marker, None, marker
    marker = _truncation_marker(size)
    return marker, value, marker


def _build_overflow_event_content(
    *,
    arguments_overflow: Any,
    response_overflow: Any,
    server_name: str | None,
    session_id: str,
) -> dict[str, Any] | None:
    """Build the event_content-shaped wire dict for an MCP event whose
    capture-gated fields exceeded the inline threshold.

    Returns ``None`` when nothing overflowed (caller stays on the
    inline path). When overflow exists, populates the existing
    ``event_content`` columns the LLM path uses:

    * ``provider`` -- ``"mcp"``
    * ``model``    -- the connected MCP server name
    * ``input``    -- arguments dict (when overflowing); null otherwise
    * ``response`` -- the large content blob (result / content /
                      rendered messages depending on event type)
    * ``system`` / ``messages`` / ``tools`` -- LLM-only, always null /
      empty for MCP

    This helper serves ``mcp_resource_read`` body overflow only —
    the ``mcp_tool_call`` + ``mcp_prompt_get`` paths use
    ``build_tool_capture_content`` with dedicated
    ``tool_input`` / ``tool_output`` columns. Resource bodies are
    blobs, not request/response shapes; the LLM-prompt-style
    repurposing of ``input`` / ``response`` columns stays
    appropriate for the blob case.
    """
    if arguments_overflow is None and response_overflow is None:
        return None
    return {
        "system": None,
        "messages": [],
        "tools": None,
        "response": response_overflow if response_overflow is not None else {},
        "input": arguments_overflow,
        "provider": "mcp",
        "model": server_name or "",
        "session_id": session_id,
        "event_id": "",
        "captured_at": datetime.now(UTC).isoformat(),
    }


# ----------------------------------------------------------------------
# Error classification
# ----------------------------------------------------------------------


# JSON-RPC error code the mcp SDK's dispatchers raise when a request
# outlives its read timeout (mcp 2.x; 1.x surfaces a TimeoutError).
_JSONRPC_REQUEST_TIMEOUT = -32001


def _classify_mcp_error(exc: BaseException, *, capture_prompts: bool) -> dict[str, Any]:
    """Translate an MCP-side exception into the structured error payload.

    Mirrors the ``llm_error`` taxonomy shape so the dashboard can render
    failed MCP calls with the same accordion component that powers
    LLM_ERROR rendering. Fields:

    * ``error_type`` -- coarse category (timeout / not_found / invalid /
      api_error / other).
    * ``error_class`` -- the python exception class name, for diagnostic
      detail.
    * ``message`` -- the exception's ``str()``; ``<redacted>`` with capture
      off, since it can quote the tool's output.
    * ``code`` -- JSON-RPC error code when the exception is an ``McpError``.
    * ``data`` -- the ``McpError.error.data`` blob when present, with
      capture on only: it is the server's own text.
    """
    error_class = type(exc).__name__
    message = str(exc) if capture_prompts else REDACTED
    code: int | None = None
    data: Any = None

    if _MCPError is not None and isinstance(exc, _MCPError):
        err = getattr(exc, "error", None)
        if err is not None:
            code = getattr(err, "code", None)
            data = getattr(err, "data", None) if capture_prompts else None

    if code == -32602:
        error_type = "invalid_params"
    elif code == -32600:
        error_type = "invalid_request"
    elif code == -32000:
        error_type = "connection_closed"
    elif code == -32601:
        error_type = "method_not_found"
    elif code in (_JSONRPC_REQUEST_TIMEOUT, 408) or isinstance(exc, TimeoutError):
        error_type = "timeout"
    elif _MCPError is not None and isinstance(exc, _MCPError):
        error_type = "api_error"
    else:
        error_type = "other"

    payload: dict[str, Any] = {
        "error_type": error_type,
        "error_class": error_class,
        "message": message,
    }
    if code is not None:
        payload["code"] = code
    if data is not None:
        payload["data"] = data
    return payload


# ----------------------------------------------------------------------
# Per-method emit handlers — payload-extras builders
#
# Each handler maps (args, kwargs, result, error, capture_prompts)
# onto the event-payload extras dict. Adding a new patched method is
# one entry in _PATCH_TABLE plus one handler here. No call-site
# duplication of timing / wrapping plumbing — that lives in the
# generic _make_async_wrapper.
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# MCP Protection Policy enforcement
# ----------------------------------------------------------------------


def _enforce_mcp_policy(
    *,
    sensor_session: Any,
    server_url: str,
    server_name: str,
    transport: str | None,
    tool_name: Any,
    originating_call_context: str,
    server_kind: Kind = "entry",
) -> Exception | None:
    """Pre-call hook for any ``ClientSession`` MCP method that touches
    a server (``call_tool``, ``list_tools``, ``read_resource``,
    ``get_prompt``, ``list_resources``, ``list_prompts``). Resolves
    the cached MCP policy decision and either:

    - Returns ``None`` → call proceeds (allow + warn paths).
    - Returns an ``MCPPolicyBlocked`` instance → caller raises so the
      framework surfaces the failure to the agent.

    Warn decisions emit ``POLICY_MCP_WARN`` and return None.
    Block decisions emit ``POLICY_MCP_BLOCK``, synchronously flush
    the event queue (so the block lands at the dashboard before the
    agent sees the failure), and return the exception.

    Enforcement covers all six server-access paths, not just
    call_tool. An agent blocked from a server cannot bypass via
    list_*/read_resource/get_prompt — the operator's "this server
    is blocked" intent means ALL access blocked, not just tool
    execution. Resource reads can leak data; prompt fetches can
    return policy-violating content; list operations expose the
    server's tool/resource inventory.

    ``server_url`` is the server's address as it is and ``server_kind``
    what that text is (:func:`_server_address`); the event and the
    exception carry its shown form.

    Wrapper failures (e.g. payload build raises, queue.flush raises)
    log and return None — the wrapper must never crash the user's
    MCP call. Fail-open per Rule 28.
    """
    from flightdeck_sensor.core.exceptions import MCPPolicyBlocked

    try:
        decision = sensor_session.mcp_policy.evaluate(
            server_url=server_url,
            server_name=server_name,
            kind=server_kind,
        )
        shown = shown_form(server_url, server_kind, server_name)
    except Exception as exc:
        log_fault(_log, "evaluate the MCP policy; the call is allowed", exc)
        return None

    if decision.decision == "allow":
        return None

    payload_extras = _build_policy_event_extras(
        decision=decision,
        server_url=shown,
        server_name=server_name,
        transport=transport,
        tool_name=tool_name,
        originating_call_context=originating_call_context,
    )

    if decision.decision == "warn":
        try:
            event_type = EventType.POLICY_MCP_WARN
            payload = sensor_session._build_payload(event_type, **payload_extras)
            sensor_session.send(payload)
        except Exception as exc:
            log_fault(_log, "report policy_mcp_warn", exc)
        return None

    # block: emit + flush + return the typed exception for the
    # caller to raise. The synchronous flush gives the "block
    # event lands before the agent sees the failure" guarantee.
    try:
        event_type = EventType.POLICY_MCP_BLOCK
        payload = sensor_session._build_payload(event_type, **payload_extras)
        sensor_session.send(payload)
        sensor_session.event_queue.flush(timeout=_MCP_BLOCK_FLUSH_TIMEOUT_SECS)
    except Exception as exc:
        log_fault(_log, "report policy_mcp_block before the call is refused", exc)

    message = None
    if decision.unreadable:
        message = (
            f"MCP policy blocked access to {server_name} via {decision.decision_path}. "
            f"{_UNREADABLE_URL_FIX}"
        )
    return MCPPolicyBlocked(
        server_url=shown,
        server_name=server_name,
        fingerprint=decision.fingerprint,
        policy_id=decision.policy_id,
        decision_path=decision.decision_path,
        message=message,
    )


# Map ClientSession method name to the
# originating_call_context enum value. Used by the wrapper factory
# to thread the context through enforcement + emission.
_METHOD_TO_CALL_CONTEXT: dict[str, str] = {
    "call_tool": "tool_call",
    "list_tools": "list_tools",
    "read_resource": "read_resource",
    "get_prompt": "get_prompt",
    "list_resources": "list_resources",
    "list_prompts": "list_prompts",
}


# Backwards-compat alias so any test or downstream caller importing
# the old name keeps working through the rename. New code calls
# ``_enforce_mcp_policy`` directly.
def _enforce_call_tool_policy(
    *,
    sensor_session: Any,
    server_url: str,
    server_name: str,
    transport: str | None,
    tool_name: Any,
) -> Exception | None:
    return _enforce_mcp_policy(
        sensor_session=sensor_session,
        server_url=server_url,
        server_name=server_name,
        transport=transport,
        tool_name=tool_name,
        originating_call_context="tool_call",
    )


def _build_policy_event_extras(
    *,
    decision: Any,
    server_url: str,
    server_name: str,
    transport: str | None,
    tool_name: Any,
    originating_call_context: str = "tool_call",
) -> dict[str, Any]:
    """Construct the payload-extras dict for POLICY_MCP_WARN /
    POLICY_MCP_BLOCK events. The event_type is selected by the
    caller; everything below is type-agnostic.

    The shared ``policy_decision`` block gives operators the same
    shape across token-budget and MCP policy events. The top-level
    fields (``policy_id``, ``scope``, ``decision_path``,
    ``fingerprint``, ``block_on_uncertainty``) also stay on the wire
    because the existing dashboard renderers and the ARCHITECTURE.md
    § MCP-policy event-payload table read them.

    ``originating_call_context`` is locked to the 7-value enum in
    ``core.types.OriginatingCallContext``.
    Defaults to ``"tool_call"`` because the call site that triggers
    a policy decision today is always a tool invocation; future
    call sites (list_tools, read_resource etc.) override.

    ``server_url`` goes into the event as given: the caller passes the
    shown form.
    """
    from flightdeck_sensor.core.types import PolicyDecisionSummary

    summary = PolicyDecisionSummary(
        policy_id=decision.policy_id or "",
        scope=decision.scope or "",
        decision=decision.decision,
        reason=_build_mcp_policy_reason(decision, server_name),
        decision_path=decision.decision_path,
        matched_entry_id=getattr(decision, "matched_entry_id", None) or None,
        matched_entry_label=getattr(decision, "matched_entry_label", None) or None,
    )

    extras: dict[str, Any] = {
        "server_url": server_url,
        "server_name": server_name,
        "fingerprint": decision.fingerprint,
        "tool_name": tool_name,
        "policy_id": decision.policy_id,
        "scope": decision.scope,
        "decision_path": decision.decision_path,
        "policy_decision": summary.as_payload_dict(),
        "originating_call_context": originating_call_context,
    }
    if transport is not None:
        extras["transport"] = transport
    if decision.decision == "block":
        extras["block_on_uncertainty"] = decision.block_on_uncertainty
    return extras


def _build_mcp_policy_reason(decision: Any, server_name: str) -> str:
    """Operator-readable single-line reason following the locked
    pattern: "<what happened> + <by what mechanism> + <relevant
    context>". No newlines, no jargon."""
    reason = _mechanism(decision, server_name)
    return f"{reason}. {_UNREADABLE_URL_FIX}" if decision.unreadable else reason


def _mechanism(decision: Any, server_name: str) -> str:
    label = server_name or "<unnamed server>"
    path = decision.decision_path
    verb = "blocked" if decision.decision == "block" else "warned"
    if path == "flavor_entry":
        return f"Server {label} {verb} by flavor entry, enforcement={decision.decision}"
    if path == "global_entry":
        return f"Server {label} {verb} by global entry, enforcement={decision.decision}"
    # mode_default
    if decision.scope == "local_failsafe":
        return (
            f"Server {label} {verb} by init(mcp_block_on_uncertainty=True); "
            f"no MCP policy could be fetched"
        )
    if decision.decision == "block" and decision.block_on_uncertainty:
        return (
            f"Server {label} {verb} by allow-list mode default; "
            f"no matching allow entry (block_on_uncertainty=true)"
        )
    if decision.decision == "block":
        return f"Server {label} {verb} by allow-list mode default; no matching allow entry"
    return f"Server {label} {verb} by mode default ({decision.scope})"


def _emit_mcp_server_attached(
    *,
    sensor_session: Any,
    fingerprint: MCPServerFingerprint,
    server_url: str,
    server_kind: Kind,
) -> None:
    """Emit ``MCP_SERVER_ATTACHED`` when a new MCP server is
    recorded mid-session.

    The worker UPSERTs ``sessions.context.mcp_servers`` from this
    event so the dashboard's SessionDrawer panel populates within
    ~2-3s of attach for in-flight sessions. Without this event the
    panel only ever populated for sessions whose MCP client
    initialised BEFORE ``init_sensor`` queued the session_start
    payload — a narrow window most playground demos and many
    real-world flows miss.

    ``server_url`` and ``server_kind`` are the server's address as it is,
    for the policy; the event carries the fingerprint's, its shown form.

    Wrapped in try/except per Rule 27 (the sensor never breaks the
    agent's hot path on a metadata-emit failure).
    """
    try:
        attached_at = datetime.now(UTC).isoformat()
        extras: dict[str, Any] = {
            "fingerprint": fingerprint_short(fingerprint.server_url, fingerprint.name),
            "server_url_canonical": fingerprint.server_url,
            "server_name": fingerprint.name,
            "transport": fingerprint.transport,
            "protocol_version": fingerprint.protocol_version,
            "version": fingerprint.version,
            "capabilities": fingerprint.capabilities,
            "instructions": fingerprint.instructions,
            "attached_at": attached_at,
        }
        # policy_decision_at_attach. Reuses the cached
        # MCPPolicyCache.evaluate() so operators see what the policy
        # would have said about this server at attach time without
        # joining time-windowed policy state. Same
        # PolicyDecisionSummary shape as policy_mcp_warn /
        # policy_mcp_block.
        try:
            from flightdeck_sensor.core.types import PolicyDecisionSummary

            decision = sensor_session.mcp_policy.evaluate(
                server_url=server_url,
                server_name=fingerprint.name,
                kind=server_kind,
            )
            summary = PolicyDecisionSummary(
                policy_id=decision.policy_id or "",
                scope=decision.scope or "",
                decision=decision.decision,
                reason=_build_mcp_policy_reason(decision, fingerprint.name),
                decision_path=decision.decision_path,
                matched_entry_id=getattr(decision, "matched_entry_id", None) or None,
                matched_entry_label=getattr(decision, "matched_entry_label", None) or None,
            )
            extras["policy_decision_at_attach"] = summary.as_payload_dict()
        except Exception as exc:
            # Cache miss / evaluator bug: skip the enrichment rather
            # than crash the attach emission. The dashboard renders
            # the row without policy chrome.
            log_fault(
                _log,
                "evaluate the MCP policy for an attached server; it is reported without it",
                exc,
                level=logging.DEBUG,
            )
        payload = sensor_session._build_payload(
            EventType.MCP_SERVER_ATTACHED,
            **extras,
        )
        sensor_session.send(payload)
    except Exception as exc:
        log_fault(_log, "report mcp_server_attached", exc)


def _emit_name_drift_if_any(
    *,
    sensor_session: Any,
    client_session: Any,
    declared_name: str,
    transport: str | None,
) -> None:
    """Emit ``MCP_SERVER_NAME_CHANGED`` when the agent declares a
    server whose canonical URL is already known to the policy under
    a different name.

    Detection runs at ``ClientSession.initialize`` time because
    that's when the (server_url, server_name) pair is first
    available in the same place. Cross-checking against the policy
    cache is one extra in-memory lookup; the event emit is
    swallowed-on-error so a wrapper bug never crashes the agent's
    init path.

    A server without a URL or a command is known by its name alone, so it
    has no other name to change from.
    """
    if not getattr(client_session, _INSTANCE_SERVER_URL_ATTR, None):
        return
    server_url, server_kind = _server_address(client_session, declared_name)
    try:
        policy_name = sensor_session.mcp_policy.lookup_known_name(server_url, server_kind)
    except Exception as exc:
        log_fault(_log, "look up the name the MCP policy knows a server by", exc)
        return
    if policy_name is None or policy_name == declared_name:
        return

    # Drift detected. Emit the observation event; the policy
    # decision still resolves on URL, so this is purely a
    # signal to the operator.
    shown = shown_form(server_url, server_kind, declared_name)
    fp_old = fingerprint_short(shown, policy_name)
    fp_new = fingerprint_short(shown, declared_name)
    extras: dict[str, Any] = {
        "server_url_canonical": shown,
        "fingerprint_old": fp_old,
        "fingerprint_new": fp_new,
        "name_old": policy_name,
        "name_new": declared_name,
    }
    if transport is not None:
        extras["transport"] = transport
    try:
        payload = sensor_session._build_payload(EventType.MCP_SERVER_NAME_CHANGED, **extras)
        sensor_session.send(payload)
    except Exception as exc:
        log_fault(_log, "report mcp_server_name_changed", exc)


def _common_extras(
    server_name: str | None,
    transport: str | None,
    latency_ms: int,
    error: BaseException | None,
    capture_prompts: bool,
) -> dict[str, Any]:
    """Fields every MCP event carries regardless of operation."""
    extras: dict[str, Any] = {
        "server_name": server_name,
        "transport": transport,
        "duration_ms": latency_ms,
    }
    if error is not None:
        extras["error"] = _classify_mcp_error(error, capture_prompts=capture_prompts)
    return extras


def _emit_tool_list(
    *,
    server_name: str | None,
    transport: str | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    result: Any,
    latency_ms: int,
    error: BaseException | None,
    capture_prompts: bool,
    session_id: str,
) -> dict[str, Any]:
    # ``session_id`` is unused for list events (they carry no content but a
    # failure's text) but kept in the signature for ABI parity with the
    # other handlers — the wrapper factory passes the same kwargs to
    # every entry in _PATCH_TABLE.
    del session_id
    extras = _common_extras(server_name, transport, latency_ms, error, capture_prompts)
    if result is not None and error is None:
        tools = getattr(result, "tools", None) or []
        extras["count"] = len(tools)
        # item_names is operationally key for drift
        # detection ("which tools did this server expose last week").
        extras["item_names"], truncated = _collect_item_names(
            getattr(t, "name", None) for t in tools
        )
        if truncated:
            extras["truncated"] = True
    elif error is None:
        extras["count"] = 0
        extras["item_names"] = []
    return extras


def _emit_tool_call(
    *,
    server_name: str | None,
    transport: str | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    result: Any,
    latency_ms: int,
    error: BaseException | None,
    capture_prompts: bool,
    session_id: str,
) -> dict[str, Any]:
    extras = _common_extras(server_name, transport, latency_ms, error, capture_prompts)
    # call_tool(self, name, arguments=None, ...) — name is positional[0]
    # after self is stripped by the wrapper.
    tool_name = args[0] if args else kwargs.get("name")
    extras["tool_name"] = tool_name
    if capture_prompts:
        arguments = args[1] if len(args) > 1 else kwargs.get("arguments")
        result_dict = _model_to_dict(result) if (result is not None and error is None) else None
        # Tool args + result route through event_content's dedicated
        # tool_input / tool_output columns. ALL captured args/result
        # go to event_content regardless of size (no inline-vs-
        # overflow split) so events.payload stays lean and the
        # operator queries event_content.tool_input directly.
        capture_content = build_tool_capture_content(
            tool_input=arguments,
            tool_output=result_dict,
            server_name=server_name,
            session_id=session_id,
        )
        if capture_content is not None:
            extras["has_content"] = True
            extras["content"] = capture_content
    return extras


def _emit_resource_list(
    *,
    server_name: str | None,
    transport: str | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    result: Any,
    latency_ms: int,
    error: BaseException | None,
    capture_prompts: bool,
    session_id: str,
) -> dict[str, Any]:
    del session_id
    extras = _common_extras(server_name, transport, latency_ms, error, capture_prompts)
    if result is not None and error is None:
        resources = getattr(result, "resources", None) or []
        extras["count"] = len(resources)
        # item_names captures resource URIs so
        # drift detection works on the resource catalog too.
        extras["item_names"], truncated = _collect_item_names(
            (getattr(r, "uri", None) or getattr(r, "name", None)) for r in resources
        )
        if truncated:
            extras["truncated"] = True
    elif error is None:
        extras["count"] = 0
        extras["item_names"] = []
    return extras


def _emit_resource_read(
    *,
    server_name: str | None,
    transport: str | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    result: Any,
    latency_ms: int,
    error: BaseException | None,
    capture_prompts: bool,
    session_id: str,
) -> dict[str, Any]:
    extras = _common_extras(server_name, transport, latency_ms, error, capture_prompts)
    # read_resource(self, uri) — uri is positional[0].
    uri = args[0] if args else kwargs.get("uri")
    extras["resource_uri"] = str(uri) if uri is not None else None

    # content_bytes is non-sensitive (size, not contents) and emits
    # unconditionally.
    if result is not None and error is None:
        contents_list = getattr(result, "contents", None) or []
        total_bytes = 0
        mime_type: str | None = None
        for piece in contents_list:
            text = getattr(piece, "text", None)
            blob = getattr(piece, "blob", None)
            if text is not None:
                with contextlib.suppress(Exception):  # pragma: no cover - defensive
                    total_bytes += len(text.encode("utf-8"))
            elif blob is not None:
                # blob is base64-encoded per the spec; decoded length is
                # the actual byte count. On a malformed blob we fall back
                # to the raw string length so callers still get a sane
                # size signal rather than a missing field.
                try:
                    import base64

                    total_bytes += len(base64.b64decode(blob))
                except Exception:  # pragma: no cover - defensive
                    total_bytes += len(blob) if isinstance(blob, (str, bytes)) else 0
            if mime_type is None:
                mime_type = getattr(piece, "mime_type", None) or getattr(piece, "mimeType", None)
        extras["content_bytes"] = total_bytes
        if capture_prompts:
            extras["mime_type"] = mime_type
            content_dict = _model_to_dict(result)
            # Gate the resource body. read_resource against a
            # multi-MB log file / PDF extract overflows to event_content
            # via the existing has_content=true path. The wire
            # ``content`` field shape is meaning-shifted by has_content:
            #   has_content=false: inline ReadResourceResult (worker's
            #     MCP-inline branch projects into events.payload).
            #   has_content=true:  event_content shape (worker's
            #     InsertEventContent persists the row).
            # The dashboard discriminates via has_content alone — when
            # true on an MCP event, the "Load full response" affordance
            # fetches /v1/events/:id/content. No inline marker on
            # ``content`` is needed (and would conflict with the wire-
            # shape doubling).
            _, content_overflow, _ = _gate_mcp_field(content_dict)
            if content_overflow is not None:
                overflow_content = _build_overflow_event_content(
                    arguments_overflow=None,
                    response_overflow=content_overflow,
                    server_name=server_name,
                    session_id=session_id,
                )
                if overflow_content is not None:
                    extras["has_content"] = True
                    extras["content"] = overflow_content
            else:
                # Below threshold — inline (or hard-cap dropped).
                # _gate_mcp_field returns (marker, None, marker) on hard
                # cap, in which case we record the marker inline and do
                # NOT set has_content (no full content was preserved).
                inline_value, _, _ = _gate_mcp_field(content_dict)
                extras["content"] = inline_value
    elif error is None:
        extras["content_bytes"] = 0
    return extras


def _emit_prompt_list(
    *,
    server_name: str | None,
    transport: str | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    result: Any,
    latency_ms: int,
    error: BaseException | None,
    capture_prompts: bool,
    session_id: str,
) -> dict[str, Any]:
    del session_id
    extras = _common_extras(server_name, transport, latency_ms, error, capture_prompts)
    if result is not None and error is None:
        prompts = getattr(result, "prompts", None) or []
        extras["count"] = len(prompts)
        extras["item_names"], truncated = _collect_item_names(
            getattr(p, "name", None) for p in prompts
        )
        if truncated:
            extras["truncated"] = True
    elif error is None:
        extras["count"] = 0
        extras["item_names"] = []
    return extras


def _collect_item_names(values: Any, max_items: int = 100) -> tuple[list[str], bool]:
    """Collect identifier strings for discovery
    family payloads (mcp_tool_list / mcp_resource_list /
    mcp_prompt_list). Caps at 100 to keep payload size bounded;
    returns ``(names, truncated)`` so callers can stamp
    ``truncated=true`` when the cap was hit.

    Operationally key for the drift-detection workflow: the audit's
    "did this server's tool inventory change last week" question is
    unanswerable from ``count`` alone."""
    out: list[str] = []
    truncated = False
    for v in values:
        if v is None:
            continue
        s = str(v)
        if not s:
            continue
        if len(out) >= max_items:
            truncated = True
            break
        out.append(s)
    return out, truncated


def _emit_prompt_get(
    *,
    server_name: str | None,
    transport: str | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    result: Any,
    latency_ms: int,
    error: BaseException | None,
    capture_prompts: bool,
    session_id: str,
) -> dict[str, Any]:
    extras = _common_extras(server_name, transport, latency_ms, error, capture_prompts)
    # get_prompt(self, name, arguments=None) — name is positional[0].
    prompt_name = args[0] if args else kwargs.get("name")
    extras["prompt_name"] = prompt_name
    if capture_prompts:
        arguments = args[1] if len(args) > 1 else kwargs.get("arguments")
        rendered = None
        if result is not None and error is None:
            messages = getattr(result, "messages", None) or []
            rendered = [_model_to_dict(m) for m in messages]
        # Prompt arguments + rendered messages route through
        # event_content's dedicated tool_input / tool_output columns.
        # Same shape as mcp_tool_call: always event_content, no size
        # split, so the worker writes one row with both fields
        # populated and the operator queries event_content.tool_input
        # directly.
        capture_content = build_tool_capture_content(
            tool_input=arguments,
            tool_output=rendered,
            server_name=server_name,
            session_id=session_id,
        )
        if capture_content is not None:
            extras["has_content"] = True
            extras["content"] = capture_content
    return extras


# Type alias for per-method handlers. Keyword-only so adding a new
# argument later (e.g. a session reference for advanced handlers) is
# non-breaking for existing entries.
EmitHandler = Callable[..., dict[str, Any]]


# ----------------------------------------------------------------------
# Patch table: method name -> (event_type, emit_handler).
#
# Adding a new patched MCP operation in a future phase is exactly:
#   1. Add a new EventType enum value in core/types.py.
#   2. Write a new ``_emit_<op>`` handler above.
#   3. Add one line to this dict.
#
# That is the structural commitment. Any
# refactor that turns _PATCH_TABLE into per-method inline wrappers
# breaks the commitment and is out of bounds.
# ----------------------------------------------------------------------

_PATCH_TABLE: dict[str, tuple[EventType, EmitHandler]] = {
    "list_tools": (EventType.MCP_TOOL_LIST, _emit_tool_list),
    "call_tool": (EventType.MCP_TOOL_CALL, _emit_tool_call),
    "list_resources": (EventType.MCP_RESOURCE_LIST, _emit_resource_list),
    "read_resource": (EventType.MCP_RESOURCE_READ, _emit_resource_read),
    "list_prompts": (EventType.MCP_PROMPT_LIST, _emit_prompt_list),
    "get_prompt": (EventType.MCP_PROMPT_GET, _emit_prompt_get),
}


# ----------------------------------------------------------------------
# Wrapper factory
# ----------------------------------------------------------------------


def _make_async_wrapper(
    method_name: str,
    orig_method: Any,
    event_type: EventType,
    emit_handler: EmitHandler,
) -> Any:
    """Produce a patched async method for a single ClientSession op.

    The wrapper:

    1. Looks up the active sensor session. If none, runs the original
       method unwrapped — same fail-open behaviour as every other
       interceptor in the package.
    2. Times the call.
    3. Catches every exception (including ``McpError``) so an emit
       happens even on the failure path.
    4. Calls the per-op handler with the captured args / result /
       error / latency to produce the payload extras dict.
    5. Builds the canonical event payload via
       :meth:`Session._build_payload` and enqueues it.
    6. Re-raises any captured exception after the emit so user code
       sees the original failure.

    Wrapper failures (e.g. payload build raises) are logged and
    swallowed — they must never crash the user's MCP call.
    """

    async def _patched(self: Any, *args: Any, **kwargs: Any) -> Any:
        sensor_session = _current_session()
        if sensor_session is None:
            return await orig_method(self, *args, **kwargs)
        # The policy event, the call's report and its content go on the
        # sub-agent that made the call, even when a framework moves the
        # scope on while the call is in flight.
        with sensor_session.pinned_scope():
            return await _reported(sensor_session, self, *args, **kwargs)

    async def _reported(sensor_session: Session, self: Any, *args: Any, **kwargs: Any) -> Any:
        server_name = getattr(self, _INSTANCE_SERVER_NAME_ATTR, None) or UNNAMED_SERVER
        transport = getattr(self, _INSTANCE_TRANSPORT_ATTR, None)
        server_url, server_kind = _server_address(self, server_name)

        # Policy enforcement BEFORE the call
        # runs, on every server-access path. An agent blocked from a
        # server cannot bypass via list_*/read_resource/get_prompt —
        # operator's "this server is blocked" intent means ALL access
        # blocked. Per-method tool_name extraction:
        #
        #   call_tool      → args[0] / kwargs["name"] (tool name)
        #   read_resource  → args[0] / kwargs["uri"]  (resource URI)
        #   get_prompt     → args[0] / kwargs["name"] (prompt name)
        #   list_*         → no item identifier; tool_name=None
        #
        # The pre-check pattern ensures the agent never reaches the
        # wrapped server when the policy says block; emit + flush +
        # raise happens here, the post-call emit path below is
        # bypassed for blocked calls.
        call_context = _METHOD_TO_CALL_CONTEXT.get(method_name)
        if call_context is not None:
            tool_name_for_policy: Any = None
            if method_name == "call_tool":
                tool_name_for_policy = args[0] if args else kwargs.get("name")
            elif method_name == "read_resource":
                # An AnyUrl, which JSON cannot write.
                uri = args[0] if args else kwargs.get("uri")
                tool_name_for_policy = str(uri) if uri is not None else None
            elif method_name == "get_prompt":
                tool_name_for_policy = args[0] if args else kwargs.get("name")
            blocked = _enforce_mcp_policy(
                sensor_session=sensor_session,
                server_url=server_url,
                server_name=server_name,
                transport=transport,
                tool_name=tool_name_for_policy,
                originating_call_context=call_context,
                server_kind=server_kind,
            )
            if blocked is not None:
                # _enforce_mcp_policy already emitted the
                # POLICY_MCP_BLOCK event and flushed the queue; raise
                # the typed exception so the framework surfaces the
                # failure to the agent.
                raise blocked

        t0 = time.monotonic()
        result: Any = None
        error: BaseException | None = None
        try:
            result = await orig_method(self, *args, **kwargs)
        except BaseException as exc:
            error = exc
        latency_ms = int((time.monotonic() - t0) * 1000)

        try:
            # Again with each call: the session can have started after the
            # connection, and a token can be new.
            _remember_connection(getattr(self, _INSTANCE_CONNECTION_ATTR, None))
            extras = emit_handler(
                server_name=server_name,
                transport=transport,
                args=args,
                kwargs=kwargs,
                result=result,
                latency_ms=latency_ms,
                error=error,
                capture_prompts=sensor_session.config.capture_prompts,
                session_id=sensor_session.current_session_id(),
            )
            payload = sensor_session._build_payload(event_type, **extras)
            sensor_session.send(payload)
        except Exception as fault:
            log_fault(_log, f"report {event_type.value}", fault)

        if error is not None:
            raise error
        return result

    _patched.__name__ = method_name
    _patched.__qualname__ = f"ClientSession.{method_name}"
    _patched.__doc__ = (
        f"flightdeck-sensor patched {method_name}. Emits {event_type.value} "
        f"on completion or failure. Wraps the original "
        f"mcp.client.session.ClientSession.{method_name}."
    )
    return _patched


# ----------------------------------------------------------------------
# initialize wrapper -- fingerprint capture, no event emit
# ----------------------------------------------------------------------


def _server_address(client_session: Any, server_name: str) -> tuple[str, Kind]:
    """The address of the server a session talks to, as the transport was
    given it, and what that text is. A server in the agent's own process,
    or behind a transport that shows no address, is known by its name."""
    address = getattr(client_session, _INSTANCE_SERVER_URL_ATTR, None)
    if not address:
        return unidentified(server_name), "entry"
    transport = getattr(client_session, _INSTANCE_TRANSPORT_ATTR, None)
    return address, "command" if transport == "stdio" else "url"


def _record_server_identity(
    client_session: Any,
    *,
    name: Any,
    version: Any,
    protocol_version_raw: Any,
    capabilities: Any,
    instructions: Any,
) -> None:
    """Record a handshake's server identity: stash the server name on the
    ClientSession for per-call attribution and capture the fingerprint
    onto the sensor session (emitting ``mcp_server_attached`` the first
    time). Shared by the mcp 1.x ``initialize`` wrapper and the 2.x
    ``adopt`` wrapper. Never raises: a malformed result (older mcp,
    mocked tests, a future SDK shape change) must not break the user's
    MCP session."""
    with contextlib.suppress(Exception):
        # Preserve the SDK's ``str | int`` typing rather than coercing
        # to str -- the dashboard handles both with a one-line type
        # guard. ``or ""`` on the str path is intentional: if the SDK
        # returns None / empty, we substitute an empty string to keep
        # the field non-null on the wire. Integer 0 is left intact.
        protocol_version: str | int
        if isinstance(protocol_version_raw, int):
            protocol_version = protocol_version_raw
        else:
            protocol_version = str(protocol_version_raw or "")
        transport = getattr(client_session, _INSTANCE_TRANSPORT_ATTR, None)
        reported_name = name
        name = name or UNNAMED_SERVER
        server_url, server_kind = _server_address(client_session, name)
        # Stash on the ClientSession instance for fast lookup by
        # per-method wrappers.
        with contextlib.suppress(Exception):
            setattr(client_session, _INSTANCE_SERVER_NAME_ATTR, name)

        fingerprint = MCPServerFingerprint(
            name=name,
            transport=transport,
            protocol_version=protocol_version,
            version=version,
            capabilities=_capabilities_dict(capabilities),
            instructions=instructions,
            # The dashboard's SessionDrawer resolves each server against
            # the active policy by it.
            server_url=shown_form(server_url, server_kind, name),
        )
        sensor_session = _current_session()
        if sensor_session is None:
            return
        is_new = sensor_session.record_mcp_server(fingerprint)
        if is_new:
            # Emit only on the first record per (name, server_url) so a
            # framework reconnecting to the same server doesn't
            # re-broadcast. The worker dedups by the same pair, but
            # suppressing the duplicate at the source keeps the wire
            # quiet and the audit trail honest.
            _emit_mcp_server_attached(
                sensor_session=sensor_session,
                fingerprint=fingerprint,
                server_url=server_url,
                server_kind=server_kind,
            )
        if reported_name:
            _emit_name_drift_if_any(
                sensor_session=sensor_session,
                client_session=client_session,
                declared_name=name,
                transport=transport,
            )


def _make_initialize_wrapper(orig_initialize: Any) -> Any:
    """Produce a patched ClientSession.initialize (mcp 1.x) that captures
    the server fingerprint onto the sensor session and stashes
    server_name + transport on the ClientSession instance.

    No event is emitted for initialize itself — the fingerprint lands
    on session_start via context.mcp_servers, and per-call MCP events
    attribute via the stashed instance attributes. On mcp 2.x the
    handshake installs its result through ``adopt`` (see
    :func:`_make_adopt_wrapper`) and this wrapper is not installed.
    """

    async def _patched_initialize(self: Any) -> Any:
        result = await orig_initialize(self)
        server_info = getattr(result, "serverInfo", None)
        _record_server_identity(
            self,
            name=getattr(server_info, "name", None) if server_info else None,
            version=getattr(server_info, "version", None) if server_info else None,
            protocol_version_raw=getattr(result, "protocolVersion", ""),
            capabilities=getattr(result, "capabilities", None),
            instructions=getattr(result, "instructions", None),
        )
        return result

    _patched_initialize.__name__ = "initialize"
    _patched_initialize.__qualname__ = "ClientSession.initialize"
    _patched_initialize.__doc__ = (
        "flightdeck-sensor patched initialize. Captures the server "
        "fingerprint (name, version, capabilities) onto the sensor "
        "session for emission on session_start, and stashes server_name "
        "+ transport on the ClientSession instance for per-call attribution."
    )
    return _patched_initialize


def _make_adopt_wrapper(orig_adopt: Any) -> Any:
    """Produce a patched ClientSession.adopt (mcp 2.x). Every 2.x
    handshake installs its result through ``adopt``: the legacy
    ``initialize()``, the ``server/discover`` probe of ``mode="auto"``,
    and a caller adopting a prior discover result. After the original
    runs, the session's own ``server_info`` / ``protocol_version`` /
    ``server_capabilities`` / ``instructions`` properties hold the
    negotiated values whichever path ran, so the fingerprint is read
    from them."""

    def _patched_adopt(self: Any, result: Any) -> Any:
        returned = orig_adopt(self, result)
        with contextlib.suppress(Exception):
            server_info = self.server_info
            _record_server_identity(
                self,
                name=getattr(server_info, "name", None) if server_info else None,
                version=getattr(server_info, "version", None) if server_info else None,
                protocol_version_raw=self.protocol_version,
                capabilities=self.server_capabilities,
                instructions=self.instructions,
            )
        return returned

    _patched_adopt.__name__ = "adopt"
    _patched_adopt.__qualname__ = "ClientSession.adopt"
    _patched_adopt.__doc__ = (
        "flightdeck-sensor patched adopt. Captures the negotiated server "
        "fingerprint onto the sensor session, as the 1.x initialize "
        "wrapper does."
    )
    return _patched_adopt


def _client_target(server: Any) -> tuple[str | None, str]:
    """The transport label and server URL of an mcp 2.x ``Client``'s
    ``server`` argument: a URL string is Streamable HTTP, a
    ``StdioServerParameters`` is stdio (``<command> <args>``, as the
    stdio transport wrapper records it). An in-process server or a
    caller-built transport has neither."""
    if isinstance(server, str):
        return "http", server
    command = getattr(server, "command", None)
    if isinstance(command, str) and command:
        args = getattr(server, "args", None) or []
        return "stdio", " ".join([command, *(str(a) for a in args)])
    return None, ""


def _make_build_session_wrapper(orig_build_session: Any) -> Any:
    """Produce a patched ``mcp.Client._build_session`` (mcp 2.x). The
    ``Client`` builds its ``ClientSession`` over a dispatcher rather than
    a marked stream pair, and binds its transport factories at import
    time, out of reach of the transport patches; the target it was given
    is stamped onto the session here instead."""

    async def _patched_build_session(self: Any, exit_stack: Any) -> Any:
        target = getattr(self, "server", None)
        connection = _connection({"url": target})
        _remember_connection(connection)
        session = await orig_build_session(self, exit_stack)
        with contextlib.suppress(Exception):
            if connection is not None:
                setattr(session, _INSTANCE_CONNECTION_ATTR, connection)
            transport, server_url = _client_target(target)
            if transport is not None:
                setattr(session, _INSTANCE_TRANSPORT_ATTR, transport)
            if server_url:
                setattr(session, _INSTANCE_SERVER_URL_ATTR, server_url)
        return session

    _patched_build_session.__name__ = "_build_session"
    _patched_build_session.__qualname__ = "Client._build_session"
    return _patched_build_session


# ----------------------------------------------------------------------
# __init__ wrapper -- transport marker copy
# ----------------------------------------------------------------------


def _make_init_wrapper(orig_init: Any) -> Any:
    """Patch ClientSession.__init__ to copy the transport marker off
    the read stream onto the session instance.

    Stream marking happens in the patched transport context managers
    (stdio / sse / http / websocket). When a caller constructs
    ``ClientSession`` with hand-built streams that lack the marker,
    transport stays ``None`` and per-event ``transport`` lands as null —
    documented behaviour, not an error.
    """

    def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        # ClientSession.__init__(read_stream, write_stream, ...) — read
        # stream is positional arg 0 after self. We support both kwargs
        # and positional in case future SDK versions reorder.
        read_stream = args[0] if args else kwargs.get("read_stream")
        if read_stream is None:
            # mcp 2.x: a session built over a dispatcher (mcp.Client
            # given a transport) reaches the marked streams through it.
            dispatcher = kwargs.get("dispatcher")
            read_stream = getattr(dispatcher, "_read_stream", None)

        if read_stream is not None:
            transport = getattr(read_stream, _TRANSPORT_MARKER, None)
            if transport is not None:
                with contextlib.suppress(Exception):
                    setattr(self, _INSTANCE_TRANSPORT_ATTR, transport)
            # Copy the server URL marker so per-call
            # policy enforcement can fingerprint without re-parsing.
            server_url = getattr(read_stream, _STREAM_URL_MARKER, None)
            if server_url is not None:
                with contextlib.suppress(Exception):
                    setattr(self, _INSTANCE_SERVER_URL_ATTR, server_url)
            connection = _connection_on(read_stream)
            if connection is not None:
                with contextlib.suppress(Exception):
                    setattr(self, _INSTANCE_CONNECTION_ATTR, connection)

    _patched_init.__name__ = "__init__"
    _patched_init.__qualname__ = "ClientSession.__init__"
    return _patched_init


# ----------------------------------------------------------------------
# Transport client patches -- mark streams with a transport label
# ----------------------------------------------------------------------


def _wrap_transport_client(orig_factory: Any, transport_label: str) -> Any:
    """Wrap an async-context-manager transport factory so the streams it
    yields carry a ``_flightdeck_transport`` marker.

    Handles both 2-tuple yields (stdio / sse / websocket) and 3-tuple
    yields (streamable_http_client returns ``(read, write,
    _get_session_id)``). Stream marking is best-effort — if
    ``setattr`` raises (e.g. read-only proxy in a future SDK version)
    we log at debug and yield the unmarked tuple. The MCP call then
    lands with ``transport=null`` rather than crashing.
    """
    from contextlib import asynccontextmanager

    signature = None
    if transport_label != "stdio":  # which has no URL, and no headers
        with contextlib.suppress(Exception):
            signature = inspect.signature(orig_factory)

    @asynccontextmanager
    async def _wrapped(*args: Any, **kwargs: Any) -> Any:
        connection = None
        if signature is not None:
            # Arguments the factory does not take: it says so itself.
            with contextlib.suppress(Exception):
                connection = _connection(signature.bind_partial(*args, **kwargs).arguments)
        # Before it connects: the first answer can be a refusal.
        _remember_connection(connection)
        # Capture the server URL from the transport
        # factory's args before yielding control. The patched
        # ClientSession.__init__ copies this marker onto the session
        # instance so per-call policy enforcement can fingerprint
        # without re-parsing.
        server_url_marker = _extract_server_url(transport_label, args, kwargs)
        async with orig_factory(*args, **kwargs) as result:
            try:
                if isinstance(result, tuple) and len(result) >= 2:
                    read, write = result[0], result[1]
                    with contextlib.suppress(Exception):
                        setattr(read, _TRANSPORT_MARKER, transport_label)
                    with contextlib.suppress(Exception):
                        setattr(write, _TRANSPORT_MARKER, transport_label)
                    if server_url_marker:
                        with contextlib.suppress(Exception):
                            setattr(read, _STREAM_URL_MARKER, server_url_marker)
                        with contextlib.suppress(Exception):
                            setattr(write, _STREAM_URL_MARKER, server_url_marker)
                    # Of a factory that calls another, the inner one's: it is
                    # given the HTTP client the outer one makes.
                    if connection is not None and _connection_on(read) is None:
                        _set_connection_on(read, connection)
            except Exception as exc:  # pragma: no cover - defensive
                log_fault(
                    _log,
                    f"mark the streams of an MCP {transport_label} transport",
                    exc,
                    level=logging.DEBUG,
                )
            yield result

    _wrapped.__name__ = getattr(orig_factory, "__name__", "transport_client")
    _wrapped.__doc__ = getattr(orig_factory, "__doc__", None)
    return _wrapped


def _extract_server_url(
    transport_label: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> str:
    """Recover the server URL from a transport factory's call args.

    HTTP / SSE / WebSocket: the URL is positional arg 0 or
    ``kwargs.get("url")``. Returned verbatim — canonicalisation
    happens at policy-evaluation time.

    Stdio: arg 0 is a ``StdioServerParameters`` (dataclass with
    ``command`` + ``args`` + ``env`` fields). We construct a
    bare ``<command> <space-separated-args>`` string.

    Returns empty string when the URL can't be determined (rare;
    SDK signature drift); the server is then known by its name
    (:func:`_server_address`).
    """
    if transport_label in ("http", "sse", "websocket"):
        if args:
            first = args[0]
            if isinstance(first, str):
                return first
        url_kw = kwargs.get("url")
        if isinstance(url_kw, str):
            return url_kw
        return ""

    if transport_label == "stdio":
        # StdioServerParameters lives in mcp.client.stdio. Avoid
        # importing it (would force a hard dependency on the mcp
        # SDK at the wrapper level); duck-type via getattr instead.
        params = args[0] if args else kwargs.get("server")
        if params is None:
            return ""
        command = getattr(params, "command", None)
        params_args = getattr(params, "args", None) or []
        if not command:
            return ""
        parts = [str(command)]
        for a in params_args:
            parts.append(str(a))
        return " ".join(parts)

    return ""


# Transport modules to patch. Tuples of (module path, attribute name,
# transport label). The aliasing on streamable_http (both
# ``streamable_http_client`` and ``streamablehttp_client`` exist on the
# same module) is handled by listing
# both. Patching either one alone would miss callers who imported the
# other.
_TRANSPORT_PATCHES: tuple[tuple[str, str, str], ...] = (
    ("mcp.client.stdio", "stdio_client", "stdio"),
    ("mcp.client.sse", "sse_client", "sse"),
    ("mcp.client.streamable_http", "streamable_http_client", "http"),
    ("mcp.client.streamable_http", "streamablehttp_client", "http"),
    ("mcp.client.websocket", "websocket_client", "websocket"),
)


def _mcp_client_class() -> Any:
    """``mcp.client.client.Client`` (mcp 2.x), or None on mcp 1.x."""
    import importlib

    try:
        client_module = importlib.import_module("mcp.client.client")
    except ImportError:
        return None
    client_cls = getattr(client_module, "Client", None)
    return client_cls if hasattr(client_cls, "_build_session") else None


def _patch_client_class() -> None:
    """Wrap ``Client._build_session`` so a session the 2.x ``Client``
    builds carries its target (see :func:`_make_build_session_wrapper`)."""
    client_cls = _mcp_client_class()
    if client_cls is None or getattr(client_cls, _PATCHED_SENTINEL, False):
        return
    orig = client_cls._build_session
    setattr(client_cls, f"{_ORIG_ATTR_PREFIX}_build_session", orig)
    client_cls._build_session = _make_build_session_wrapper(orig)
    setattr(client_cls, _PATCHED_SENTINEL, True)


def _unpatch_client_class() -> None:
    client_cls = _mcp_client_class()
    if client_cls is None or not getattr(client_cls, _PATCHED_SENTINEL, False):
        return
    orig = getattr(client_cls, f"{_ORIG_ATTR_PREFIX}_build_session", None)
    if orig is not None:
        client_cls._build_session = orig
        with contextlib.suppress(AttributeError):
            delattr(client_cls, f"{_ORIG_ATTR_PREFIX}_build_session")
    with contextlib.suppress(AttributeError):
        delattr(client_cls, _PATCHED_SENTINEL)


def _patch_transport_modules(quiet: bool) -> None:
    """Wrap each transport client factory to mark streams with a label."""
    import importlib

    for module_path, attr_name, label in _TRANSPORT_PATCHES:
        try:
            module = importlib.import_module(module_path)
        except ImportError:  # pragma: no cover - older mcp without this transport
            if not quiet:
                _log.debug("mcp transport %s not present, skipping", module_path)
            continue

        orig = getattr(module, attr_name, None)
        if orig is None:  # pragma: no cover - alias absent on older mcp
            continue

        if getattr(module, f"{_PATCHED_SENTINEL}_{attr_name}", False):
            continue

        setattr(module, f"{_ORIG_ATTR_PREFIX}{attr_name}", orig)
        setattr(module, attr_name, _wrap_transport_client(orig, label))
        setattr(module, f"{_PATCHED_SENTINEL}_{attr_name}", True)


def _unpatch_transport_modules() -> None:
    """Restore the original transport client factories."""
    import importlib

    for module_path, attr_name, _label in _TRANSPORT_PATCHES:
        try:
            module = importlib.import_module(module_path)
        except ImportError:  # pragma: no cover
            continue

        orig = getattr(module, f"{_ORIG_ATTR_PREFIX}{attr_name}", None)
        if orig is None:
            continue
        setattr(module, attr_name, orig)
        with contextlib.suppress(AttributeError):
            delattr(module, f"{_ORIG_ATTR_PREFIX}{attr_name}")
        with contextlib.suppress(AttributeError):
            delattr(module, f"{_PATCHED_SENTINEL}_{attr_name}")


# ----------------------------------------------------------------------
# Class-level patch / unpatch
# ----------------------------------------------------------------------


def patch_mcp_classes(quiet: bool = False) -> None:
    """Install class-level patches on ``mcp.client.session.ClientSession``.

    Patches ``__init__``, ``initialize``, and the six event-emitting
    methods listed in :data:`_PATCH_TABLE`. Also wraps every transport
    client context manager so the streams they yield carry a
    ``_flightdeck_transport`` marker.

    Idempotent: a second call is a no-op. Silent no-op when the ``mcp``
    package is not installed; logs a WARNING (even when ``quiet``) when
    ``mcp`` is installed but the import guard failed, because that is a
    version mismatch the user needs to see, not an absent optional.
    """
    if not _MCP_AVAILABLE:
        installed = _installed_mcp_version()
        if installed is not None:
            log_fault(
                _log,
                f"import the client surface it patches from the installed mcp {installed}; MCP "
                f"calls are not observed until a supported version ({_MCP_SUPPORTED_RANGE}) is "
                f"installed",
                _MCP_IMPORT_ERROR or ImportError(),
            )
        elif not quiet:
            _log.debug("mcp not installed, skipping patch")
        return

    if getattr(_MCPClientSession, _PATCHED_SENTINEL, False):
        if not quiet:
            _log.debug("mcp ClientSession already patched, skipping")
        return

    # __init__ — transport marker copy.
    orig_init = _MCPClientSession.__init__
    setattr(_MCPClientSession, f"{_ORIG_ATTR_PREFIX}__init__", orig_init)
    _MCPClientSession.__init__ = _make_init_wrapper(orig_init)  # type: ignore[method-assign]

    # Fingerprint capture: mcp 2.x installs every handshake result
    # through adopt (initialize calls it too); mcp 1.x has initialize only.
    orig_adopt = getattr(_MCPClientSession, "adopt", None)
    if orig_adopt is not None:
        setattr(_MCPClientSession, f"{_ORIG_ATTR_PREFIX}adopt", orig_adopt)
        setattr(_MCPClientSession, "adopt", _make_adopt_wrapper(orig_adopt))  # noqa: B010  (adopt exists on mcp 2.x only; typed against either line)
    else:
        orig_initialize = _MCPClientSession.initialize
        setattr(_MCPClientSession, f"{_ORIG_ATTR_PREFIX}initialize", orig_initialize)
        _MCPClientSession.initialize = _make_initialize_wrapper(orig_initialize)  # type: ignore[method-assign]

    _patch_client_class()

    # Six event-emitting methods.
    for method_name, (event_type, emit_handler) in _PATCH_TABLE.items():
        orig_method = getattr(_MCPClientSession, method_name, None)
        if orig_method is None:  # pragma: no cover - older mcp without this op
            if not quiet:
                _log.debug(
                    "ClientSession.%s missing on installed mcp; skipping",
                    method_name,
                )
            continue
        setattr(
            _MCPClientSession,
            f"{_ORIG_ATTR_PREFIX}{method_name}",
            orig_method,
        )
        setattr(
            _MCPClientSession,
            method_name,
            _make_async_wrapper(method_name, orig_method, event_type, emit_handler),
        )

    _patch_transport_modules(quiet=quiet)

    setattr(_MCPClientSession, _PATCHED_SENTINEL, True)
    if not quiet:
        _log.info(
            "mcp.client.session.ClientSession patched (%d ops + initialize + 4 transports)",
            len(_PATCH_TABLE),
        )


def unpatch_mcp_classes(quiet: bool = False) -> None:
    """Restore the original ``ClientSession`` and transport client factories."""
    if not _MCP_AVAILABLE:
        return
    if not getattr(_MCPClientSession, _PATCHED_SENTINEL, False):
        if not quiet:
            _log.debug("mcp ClientSession not patched, skipping unpatch")
        return

    # __init__
    orig_init = getattr(_MCPClientSession, f"{_ORIG_ATTR_PREFIX}__init__", None)
    if orig_init is not None:
        _MCPClientSession.__init__ = orig_init  # type: ignore[method-assign]
        with contextlib.suppress(AttributeError):
            delattr(_MCPClientSession, f"{_ORIG_ATTR_PREFIX}__init__")

    # initialize (mcp 1.x) / adopt (mcp 2.x)
    for handshake_name in ("initialize", "adopt"):
        orig_handshake = getattr(
            _MCPClientSession,
            f"{_ORIG_ATTR_PREFIX}{handshake_name}",
            None,
        )
        if orig_handshake is not None:
            setattr(_MCPClientSession, handshake_name, orig_handshake)
            with contextlib.suppress(AttributeError):
                delattr(_MCPClientSession, f"{_ORIG_ATTR_PREFIX}{handshake_name}")

    _unpatch_client_class()

    # Six event-emitting methods.
    for method_name in _PATCH_TABLE:
        orig = getattr(
            _MCPClientSession,
            f"{_ORIG_ATTR_PREFIX}{method_name}",
            None,
        )
        if orig is None:
            continue
        setattr(_MCPClientSession, method_name, orig)
        with contextlib.suppress(AttributeError):
            delattr(_MCPClientSession, f"{_ORIG_ATTR_PREFIX}{method_name}")

    _unpatch_transport_modules()

    with contextlib.suppress(AttributeError):
        delattr(_MCPClientSession, _PATCHED_SENTINEL)

    if not quiet:
        _log.info("mcp.client.session.ClientSession unpatched")


__all__ = [
    "patch_mcp_classes",
    "unpatch_mcp_classes",
]
