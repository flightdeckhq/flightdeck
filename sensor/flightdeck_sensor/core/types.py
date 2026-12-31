"""Pure data types for flightdeck-sensor. No external dependencies."""

from __future__ import annotations

import enum
import ipaddress
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from urllib.parse import urlparse

if TYPE_CHECKING:
    from collections.abc import Callable

# Schemes the sensor is willing to egress control-plane traffic over.
# Anything else (file://, ftp://, gopher://, a bare host with no
# scheme, ...) is rejected outright — the sensor only speaks HTTP(S)
# to the control plane, and an unexpected scheme is almost always a
# misconfiguration or an attempt to redirect egress somewhere it does
# not belong.
_ALLOWED_EGRESS_SCHEMES = frozenset({"https", "http"})


def _is_local_host(host: str) -> bool:
    """Return True when *host* is a local/loopback/private target for
    which plain ``http://`` is acceptable without an explicit opt-in.

    Covers ``localhost`` (and ``*.localhost``), loopback IPs
    (127.0.0.0/8, ::1), RFC1918 / ULA private ranges, and link-local
    addresses. Everything else — public hostnames and public IPs —
    is treated as remote and must use TLS unless the operator opts in.
    """
    if not host:
        return False
    h = host.lower()
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        # Not an IP literal and not a localhost name → treat as a
        # public host. DNS is deliberately NOT resolved here: the
        # sensor must never make a blocking network call on the config
        # path (Sensor Rule 27), and resolving would also open a
        # rebinding hole. Operators pointing at a private hostname that
        # only resolves to an RFC1918 address use the opt-in flag.
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def validate_egress_url(
    url: str,
    *,
    field_name: str,
    allow_insecure_transport: bool = False,
) -> None:
    """Validate a resolved control-plane egress URL.

    Raises :class:`ValueError` when:

    - the URL does not parse to a scheme in ``{"https", "http"}`` — this
      rejects ``file://``, ``ftp://``, scheme-less strings, etc.; or
    - the URL uses plain ``http://`` for a non-local host and the
      operator has not opted into insecure transport
      (``allow_insecure_transport`` / ``FLIGHTDECK_ALLOW_INSECURE_TRANSPORT``).

    ``field_name`` is the config field being checked (``"server"`` /
    ``"api_url"``) and is woven into the error message so a
    misconfiguration is self-describing.
    """
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_EGRESS_SCHEMES:
        raise ValueError(
            f"{field_name} must use an http:// or https:// URL; got "
            f"scheme {scheme or '(none)'!r} in {url!r}. The sensor only "
            "egresses control-plane traffic over HTTP(S)."
        )
    if scheme == "http" and not allow_insecure_transport:
        host = parsed.hostname or ""
        if not _is_local_host(host):
            raise ValueError(
                f"{field_name} uses insecure http:// for non-local host "
                f"{host or '(none)'!r} ({url!r}). Use https://, or opt in "
                "to plaintext transport by setting allow_insecure_transport"
                "=True (env FLIGHTDECK_ALLOW_INSECURE_TRANSPORT=true). "
                "Plaintext control-plane traffic to a remote host exposes "
                "the access token and event payloads on the wire."
            )


class SessionState(enum.Enum):
    """Lifecycle state of a sensor session."""

    ACTIVE = "active"
    IDLE = "idle"
    STALE = "stale"
    CLOSED = "closed"
    LOST = "lost"


class EventType(enum.Enum):
    """All event types the sensor can emit.

    POLICY_WARN / POLICY_DEGRADE / POLICY_BLOCK events carry a ``source``
    field. POLICY_WARN can be ``"local"`` (from ``init(limit=...)``) or
    ``"server"`` (from server-side policy). POLICY_DEGRADE / POLICY_BLOCK
    are always ``"server"`` because local thresholds fire WARN only.
    """

    SESSION_START = "session_start"
    SESSION_END = "session_end"
    PRE_CALL = "pre_call"
    POST_CALL = "post_call"
    TOOL_CALL = "tool_call"
    POLICY_WARN = "policy_warn"
    POLICY_DEGRADE = "policy_degrade"
    POLICY_BLOCK = "policy_block"
    DIRECTIVE_RESULT = "directive_result"
    EMBEDDINGS = "embeddings"
    LLM_ERROR = "llm_error"
    MCP_TOOL_LIST = "mcp_tool_list"
    MCP_TOOL_CALL = "mcp_tool_call"
    MCP_RESOURCE_LIST = "mcp_resource_list"
    MCP_RESOURCE_READ = "mcp_resource_read"
    MCP_PROMPT_LIST = "mcp_prompt_list"
    MCP_PROMPT_GET = "mcp_prompt_get"
    # MCP Protection Policy. policy_mcp_warn / _block emit at
    # call_tool time when the cached policy decides warn or block
    # respectively; mcp_server_name_changed emits at initialize time
    # when an agent declares a server whose canonical URL is already
    # known under a different name.
    POLICY_MCP_WARN = "policy_mcp_warn"
    POLICY_MCP_BLOCK = "policy_mcp_block"
    MCP_SERVER_NAME_CHANGED = "mcp_server_name_changed"
    # Emitted by record_mcp_server inside
    # ClientSession.initialize once per (name, server_url) tuple.
    # Drives live SessionDrawer MCP SERVERS panel population: the
    # worker UPSERTs the per-server fingerprint into
    # sessions.context.mcp_servers so operators investigating
    # in-flight sessions see attached servers within ~2-3 s.
    MCP_SERVER_ATTACHED = "mcp_server_attached"
    # A change in a session that is not a call. The sensor emits
    # agent_handoff (Session.emit_agent_handoff), in the shape the OTLP
    # GenAI receiver gives it, and guardrail_tripwire; its Claude Agent
    # SDK interceptor turn_ended, context_compacted and permission_denied.
    SESSION_SIGNAL = "session_signal"


class DirectiveAction(enum.Enum):
    """Actions the control plane can instruct the sensor to take."""

    SHUTDOWN = "shutdown"
    SHUTDOWN_FLAVOR = "shutdown_flavor"
    WARN = "warn"
    DEGRADE = "degrade"
    THROTTLE = "throttle"
    POLICY_UPDATE = "policy_update"
    CHECKPOINT = "checkpoint"
    CUSTOM = "custom"


class PolicyDecision(enum.Enum):
    """Result of a policy check against current token usage."""

    ALLOW = "allow"
    WARN = "warn"
    DEGRADE = "degrade"
    BLOCK = "block"


# originating_call_context enum. Identifies the agent operation
# that triggered an MCP-policy emission. Plugin populates ``tool_call``
# (the only stage Claude Code's hook surface exposes); sensor populates
# any of the eight values depending on which ClientSession request
# tripped the policy cache: ``other_request`` is one with no value of its
# own, and the event's ``tool_name`` its JSON-RPC method. Recorded once in ARCHITECTURE.md so the
# enum boundary is explicit for future contributors.
OriginatingCallContext = Literal[
    "tool_call",
    "list_tools",
    "read_resource",
    "get_prompt",
    "list_resources",
    "list_prompts",
    "session_boot",
    "other_request",
]


@dataclass(frozen=True)
class PolicyDecisionSummary:
    """Shared payload-block schema for every policy enforcement event.
    Used by ``policy_warn``, ``policy_degrade``, ``policy_block``,
    ``policy_mcp_warn``, and ``policy_mcp_block``.

    Lands on the wire as ``payload["policy_decision"] = {...}``. Always
    included regardless of ``capture_prompts``: this is
    state metadata, not content.

    The shape is canonical with optional MCP-specific fields. Token-
    budget events leave ``decision_path`` / ``matched_entry_id`` /
    ``matched_entry_label`` ``None``; MCP events populate all fields.
    Operators read the same shape across event types so a single
    dashboard renderer covers all five.

    Field semantics:

    - ``policy_id`` / ``scope`` — which policy row produced this
      decision. Scope is one of ``"org"`` / ``"flavor:<name>"`` /
      ``"session:<id>"`` / ``"global"`` / ``"local_failsafe"`` (the
      last for the sensor's own ``init(limit=...)`` threshold and
      ``init(mcp_block_on_uncertainty=True)`` block, whose
      ``policy_id`` is ``"local"``). Both are ``"server"`` for a policy
      of the server's that the sensor never fetched.
    - ``decision`` — the action taken: ``"warn"`` / ``"degrade"`` /
      ``"block"`` / ``"allow"`` / ``"deny"``. Distinct from the
      event_type (which encodes warn-vs-block at the type level)
      because operators reading the policy_decision block in
      isolation need it self-describing.
    - ``reason`` — operator-readable single-line summary built by
      the sensor at emission time. The locked pattern is
      "<what happened> + <by what mechanism> + <relevant
      context>". No newlines.
    - ``decision_path`` — MCP-only. Mirrors ``MCPPolicyDecision``.
    - ``matched_entry_id`` / ``matched_entry_label`` — MCP-only.
      Populated when the decision came from an entry hit (flavor
      or global); ``None`` on the mode-default fall-through path
      where no entry matched. The label is the entry's
      ``server_name`` (display formatting belongs to the dashboard).
    """

    policy_id: str
    scope: str
    decision: str
    reason: str
    decision_path: str | None = None
    matched_entry_id: str | None = None
    matched_entry_label: str | None = None

    def as_payload_dict(self) -> dict[str, Any]:
        """Render to the wire shape. Drops ``None``-valued MCP-only
        fields so token-budget events ship a compact 4-key block; MCP
        events ship the full 7-key block. Stable across language
        boundaries — the plugin-side JSON has the same shape."""
        out: dict[str, Any] = {
            "policy_id": self.policy_id,
            "scope": self.scope,
            "decision": self.decision,
            "reason": self.reason,
        }
        if self.decision_path is not None:
            out["decision_path"] = self.decision_path
        if self.matched_entry_id is not None:
            out["matched_entry_id"] = self.matched_entry_id
        if self.matched_entry_label is not None:
            out["matched_entry_label"] = self.matched_entry_label
        return out


@dataclass(frozen=True)
class TokenUsage:
    """Token counts from a single LLM call.

    ``input_tokens`` is the full input sum (uncached + cache_read + cache_creation)
    so policy/budget arithmetic is unaffected by the cache
    breakdown. ``cache_read_tokens`` and ``cache_creation_tokens`` are the
    cache breakdown surfaced as separate fields so cache economics survive
    into analytics; they are already included in the ``input_tokens`` sum
    and must not be added to ``total`` a second time. Anthropic reports
    both (cache reads and cache writes); OpenAI reports its prompt-cache
    read as ``cached_tokens``, which lands in ``cache_read_tokens``, and
    its cache write as ``cache_write_tokens``, which lands in
    ``cache_creation_tokens`` (0 when the response carries none).

    ``reasoning_tokens`` is the reasoning or thinking share of
    ``output_tokens`` and ``cache_creation_1h_tokens`` the one-hour share
    of ``cache_creation_tokens`` (Anthropic's extended cache TTL). Both
    are subsets already counted in their totals, and ``None`` when the
    provider reported no such split.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    reasoning_tokens: int | None = None
    cache_creation_1h_tokens: int | None = None

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class CallDetails:
    """What a provider reports about one LLM call beyond its token counts
    (ARCHITECTURE.md, POST /v1/events, token, model and cost fields).

    Every field is ``None`` when the response did not carry it.
    ``model_served`` is the model id the response named, verbatim;
    ``cost_reported`` and ``cost_source`` are a cost the client library
    or a gateway reported for the call (``cost_source`` ``"agent"`` or
    ``"provider"``).
    """

    model_served: str | None = None
    service_tier: str | None = None
    speed: str | None = None
    inference_geo: str | None = None
    server_tool_use: dict[str, int] | None = None
    cost_reported: float | None = None
    cost_source: str | None = None

    def merged(self, newer: CallDetails) -> CallDetails:
        """Fold details read from a later stream event over these: a
        field the later event carries wins, and server-tool counters,
        which streams report cumulatively, keep the larger count."""
        tools: dict[str, int] | None = None
        if self.server_tool_use or newer.server_tool_use:
            tools = dict(self.server_tool_use or {})
            for name, count in (newer.server_tool_use or {}).items():
                tools[name] = max(count, tools.get(name, 0))
        return CallDetails(
            model_served=newer.model_served or self.model_served,
            service_tier=newer.service_tier or self.service_tier,
            speed=newer.speed or self.speed,
            inference_geo=newer.inference_geo or self.inference_geo,
            server_tool_use=tools,
            cost_reported=(
                newer.cost_reported if newer.cost_reported is not None else self.cost_reported
            ),
            cost_source=newer.cost_source or self.cost_source,
        )


@dataclass
class SensorConfig:
    """Configuration for a sensor session.

    Agent identity fields (``agent_id``,
    ``agent_name``, ``user_name``, ``hostname``, ``client_type``) are
    resolved by :func:`flightdeck_sensor.init` and passed in -- they
    do not have defaults here because deriving them requires calls to
    ``socket.gethostname()`` / ``pwd`` that belong at the edge of the
    library, not in a dataclass default-factory.
    """

    server: str
    token: str
    # Identity. Required on construction by init(); the
    # default empty strings exist only so tests / fixtures that
    # instantiate SensorConfig directly do not have to populate
    # every field.
    agent_id: str = ""
    agent_name: str = ""
    user_name: str = ""
    hostname: str = ""
    client_type: str = "flightdeck_sensor"
    api_url: str = ""
    capture_prompts: bool = False
    # Billing mode stamped on every LLM call ("metered", "subscription",
    # "local"); None lets each call's endpoint decide (loopback servers
    # are local, everything else metered). Set from init(billing_mode=)
    # or FLIGHTDECK_BILLING_MODE.
    billing_mode: str | None = None
    # Opt-in to plaintext http:// egress for a non-local control
    # plane. Default False forces https:// for any public host; local /
    # loopback / private targets are always allowed over http regardless.
    # Env-readable via FLIGHTDECK_ALLOW_INSECURE_TRANSPORT (resolved in
    # init()). Never flip this on for a real deployment — it exposes the
    # access token and event payloads on the wire.
    allow_insecure_transport: bool = False
    unavailable_policy: str = "continue"
    agent_flavor: str = "unknown"
    agent_type: str = "production"
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    quiet: bool = False
    limit: int | None = None
    warn_at: float = 0.8
    # MCP Protection Policy. When True AND the
    # control plane is unreachable at session preflight (so the MCP
    # policy cache is empty), unmatched MCP server URLs in
    # mode-default fall-through resolve to block instead of allow.
    # The operator failsafe for the cache-miss case. Default False
    # preserves Rule 28's fail-open posture.
    mcp_block_on_uncertainty: bool = False

    def __post_init__(self) -> None:
        if not self.api_url:
            self.api_url = self.server
        # Validate the resolved control-plane egress URLs. Both
        # ``server`` (ingestion) and ``api_url`` (control-plane API) are
        # checked so every egress target is covered by the single helper.
        validate_egress_url(
            self.server,
            field_name="server",
            allow_insecure_transport=self.allow_insecure_transport,
        )
        validate_egress_url(
            self.api_url,
            field_name="api_url",
            allow_insecure_transport=self.allow_insecure_transport,
        )


# Default directive grace period (ms): the window an agent gets to wind down
# the current call before an enforcement action (degrade / block / shutdown)
# takes effect. Mirrored as the default in DirectiveResponseSchema so a
# wire-absent value resolves identically.
_DEFAULT_GRACE_PERIOD_MS = 5000


@dataclass(frozen=True)
class Directive:
    """A control-plane directive received in the event response envelope."""

    action: DirectiveAction
    reason: str
    grace_period_ms: int = _DEFAULT_GRACE_PERIOD_MS
    payload: dict[str, Any] = field(default_factory=dict)
    # The session the directive is addressed to; None from a server that
    # does not say, which means the session of the event that fetched it.
    session_id: str | None = None


@dataclass
class StatusResponse:
    """Current status of the sensor session, returned by get_status()."""

    session_id: str
    flavor: str
    agent_type: str
    state: SessionState
    tokens_used: int
    token_limit: int | None
    pct_used: float | None


@dataclass
class DirectiveParameter:
    """Schema for a single parameter accepted by a custom directive handler."""

    name: str
    type: str
    description: str = ""
    options: list[str] = field(default_factory=list)
    required: bool = False
    default: Any = None


@dataclass
class DirectiveRegistration:
    """A custom directive handler registered via the ``@directive`` decorator."""

    name: str
    description: str
    parameters: list[DirectiveParameter]
    fingerprint: str
    handler: Callable[..., Any]


@dataclass
class DirectiveContext:
    """Execution context passed to custom directive handlers."""

    session_id: str
    flavor: str
    tokens_used: int
    model: str


@dataclass(frozen=True)
class SubagentMessage:
    """A single cross-agent message body for a sub-agent session.

    Captured by the framework interceptors (CrewAI, LangGraph, AutoGen
    0.4 / 0.2) and the Claude Code plugin on the child session's
    boundaries when ``capture_prompts=True``:

    - ``incoming`` — the parent's input to the child (CrewAI task
      description, LangGraph inbound state dict, AutoGen inbound
      message body, Claude Code Task ``prompt`` argument). Stamped
      on the child's ``session_start`` payload.
    - ``outgoing`` — the child's response back to the parent
      (CrewAI return value, LangGraph outbound state dict, AutoGen
      outbound message body, Claude Code Task tool response).
      Stamped on the child's ``session_end`` payload.

    The framework's source shape is preserved verbatim as a Python
    object (``str`` / ``dict`` / ``list``); JSON serialisation
    happens at payload-build time so the receiving end sees exactly
    what the framework produced.

    Large bodies route through the existing event_content overflow
    path (8 KiB inline / 2 MiB hard cap). When the body
    exceeds the inline threshold the worker projects it into
    ``event_content`` and the dashboard fetches via
    ``GET /v1/events/{id}/content``; small bodies stay inline on
    ``events.payload``. When ``capture_prompts=False`` the
    interceptor skips construction entirely and no
    ``SubagentMessage`` reaches the wire.
    """

    body: Any
    captured_at: str


# What a policy event names as its policy and scope when the policy is one
# only the server knows.
POLICY_FROM_SERVER = "server"


@dataclass
class SubagentScope:
    """A child session whose work the sensor is running right now.

    A framework wrap builds one per child session it opens
    (:meth:`Session.new_subagent_scope`) and enters it around the child's
    work with :meth:`Session.enter_subagent_scope`. With
    ``carries_calls`` the child's model, tool and MCP calls are reported
    on the child, and the fields below ``carries_calls`` are the child's
    own running state; without it they are reported on the session named
    by ``owner_session_id``. ``reported_tool_ids`` holds the call ids of
    the tool calls a model response made during the child's work already
    reported as ``tool_call`` events, so a wrap that also sees the tool
    run can tell whether it is reported. Everything that changes here
    changes under the owning session's lock.
    """

    owner_session_id: str
    child_session_id: str
    child_agent_id: str
    child_agent_name: str
    agent_role: str
    reported_tool_ids: set[str] = field(default_factory=set)
    # The child this one runs in; None: the sensor's session.
    parent: SubagentScope | None = None
    # Whether the child's calls are reported on it, fixed when it opens.
    carries_calls: bool = False
    # The tokens of the child's own calls.
    tokens_used: int = 0
    model: str | None = None
    # The model its latest call asked for, before a degrade swapped it.
    model_requested: str | None = None
    # The id of the child's latest post_call.
    call_event_id: str | None = None
    ended: bool = False
    # The reason of a shutdown addressed to the child; None: not stopped.
    stop_reason: str | None = None
    # The model a degrade addressed to the child swaps its calls to, and
    # the policy the directive named.
    degrade_to: str | None = None
    degrade_policy_id: str = POLICY_FROM_SERVER
    degrade_policy_scope: str = POLICY_FROM_SERVER

    @property
    def parent_session_id(self) -> str:
        """The id of the session this child runs in."""
        parent = self.parent
        return self.owner_session_id if parent is None else parent.child_session_id

    def identity(self) -> dict[str, str]:
        """The child's identity, as the keyword arguments every
        ``Session.emit_subagent_*``, ``emit_agent_handoff`` and
        ``emit_guardrail_tripwire`` takes."""
        return {
            "child_session_id": self.child_session_id,
            "child_agent_id": self.child_agent_id,
            "child_agent_name": self.child_agent_name,
            "agent_role": self.agent_role,
            "parent_session_id": self.parent_session_id,
        }


@dataclass
class SubagentScopeCell:
    """The scope of whichever agent of a run is working now, for a
    framework that announces the agent from a task of its own, where a
    context variable set there would be lost. The wrap enters the cell
    before the run starts, so every task of the run inherits it, and then
    changes ``current``. ``outer`` is the scope the run itself was started
    in, in force while no agent is current."""

    outer: SubagentScope | None = None
    current: SubagentScope | None = None

    def resolve(self) -> SubagentScope | None:
        return self.current or self.outer


# What a context can be running in: a child's scope, or a cell that stands
# for whichever child is working.
ActiveScope = SubagentScope | SubagentScopeCell


class UsageTotals(NamedTuple):
    """The running token totals after one call was counted: that of the
    session the call is reported on, that of the whole process (what the
    run's budget is checked against), and the child the call was counted
    on (None: the sensor's own session)."""

    session: int
    process: int
    child: SubagentScope | None


@dataclass(frozen=True)
class MCPServerFingerprint:
    """Identity record for an MCP server a session connected to.

    Captured exactly once per server during ``ClientSession.initialize()``
    by the MCP interceptor and appended to the session's ``mcp_servers``
    list. Surfaces on the ``session_start`` event payload under
    ``context.mcp_servers`` so the worker can persist it into
    ``sessions.context``.

    The full fingerprint sits at session level; per-event payloads carry
    only ``server_name`` + ``transport`` to keep events lean.

    ``protocol_version`` matches the SDK's ``InitializeResult.protocolVersion``
    type (``str | int``) verbatim. Recent MCP spec drafts ship integer-coded
    versions and the SDK preserves the source type. The dashboard handles
    both with a one-line type guard rather than us coercing here — preserves
    source data for future-proofing.
    """

    name: str
    transport: str | None
    protocol_version: str | int
    version: str | None
    capabilities: dict[str, Any] = field(default_factory=dict)
    instructions: str | None = None
    # The server's address in the form that may leave the process
    # (``shown_form`` in ``interceptor/mcp_identity.py``): this record is
    # sent. The dashboard resolves it against the MCP Protection Policy.
    # Empty where only the server's name is known: a Claude Agent SDK
    # run's session_start.
    server_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "transport": self.transport,
            "protocol_version": self.protocol_version,
            "version": self.version,
            "capabilities": self.capabilities,
            "instructions": self.instructions,
            "server_url": self.server_url,
        }
