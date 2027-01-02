import type { AgentType, ClientType } from "./agent-identity";

/** Lifecycle state of a sensor session. */
export type SessionState = "active" | "idle" | "stale" | "closed" | "lost";

/** All event types the sensor can emit. */
export type EventType =
  | "session_start"
  | "session_end"
  | "heartbeat"
  | "pre_call"
  | "post_call"
  | "tool_call"
  | "policy_warn"
  | "policy_block"
  | "policy_degrade"
  | "directive"
  | "directive_result"
  | "embeddings"
  | "llm_error"
  // MCP observability. The Python sensor emits all
  // six; the Claude Code plugin emits MCP_TOOL_CALL only (asymmetric
  // by design — see README "MCP Observability by Source"). All six
  // share the same wire schema regardless of source.
  | "mcp_tool_list"
  | "mcp_tool_call"
  | "mcp_resource_list"
  | "mcp_resource_read"
  | "mcp_prompt_list"
  | "mcp_prompt_get"
  // MCP Protection Policy event types. Two enforcement
  // (warn / block, amber / red chroma) and two FYI (server name
  // drift + plugin user-remembered, purple/info chroma). Filterable
  // on Investigate via ``policy_event_type`` query param; not
  // group-by-able on analytics (Rule 25 lock).
  | "policy_mcp_warn"
  | "policy_mcp_block"
  | "mcp_server_name_changed"
  | "mcp_policy_user_remembered"
  // Emitted by the sensor on
  // ClientSession.initialize so the dashboard's SessionDrawer
  // re-fetches sessions.context.mcp_servers and the MCP SERVERS
  // panel populates live for in-flight sessions.
  | "mcp_server_attached"
  // A session change that is not a call (compaction, model switch),
  // named by ``payload.signal``.
  | "session_signal";

/** 14-entry structured LLM API error taxonomy. Mirrors
 *  ``sensor/flightdeck_sensor/core/errors.py::ErrorType``. */
export type LLMErrorType =
  | "rate_limit"
  | "quota_exceeded"
  | "context_overflow"
  | "content_filter"
  | "invalid_request"
  | "authentication"
  | "permission"
  | "not_found"
  | "request_too_large"
  | "api_error"
  | "overloaded"
  | "timeout"
  | "stream_error"
  | "other";

/** Structured ``error`` sub-object attached to an ``llm_error`` event.
 *  Carries the taxonomy classification plus provider-side
 *  fields (http_status, provider_error_code, request_id, retry_after)
 *  so the dashboard can render a precise, actionable view without a
 *  second fetch. Optional ``partial_*`` fields appear when the error
 *  aborted a stream mid-way. */
export interface LLMErrorPayload {
  error_type: LLMErrorType;
  provider: string;
  http_status: number | null;
  provider_error_code: string | null;
  error_message: string;
  request_id: string | null;
  retry_after: number | null;
  is_retryable: boolean;
  abort_reason?: string;
  partial_chunks?: number;
  partial_tokens_input?: number;
  partial_tokens_output?: number;
}

/** Per-chunk latency summary attached to a streaming ``post_call`` event.
 *  Populated only when the call was made with ``stream=true`` -- the
 *  field is omitted on non-streaming calls to keep the wire shape
 *  identical to the legacy behaviour. Only ``ttft_ms`` is always sent:
 *  a Claude Code session reported over OTLP sends ``ttft_ms`` and
 *  ``final_outcome`` (and ``abort_reason`` on an aborted call), since
 *  Claude Code reports neither chunk counts nor gaps, so every other
 *  field may be absent. */
export interface StreamingMetrics {
  ttft_ms: number | null;
  chunk_count?: number;
  inter_chunk_ms?: { p50: number; p95: number; max: number } | null;
  /** ``other`` when the client sent an outcome the server does not
   *  know: ingestion stores it as the catch-all. */
  final_outcome?: "completed" | "aborted" | "other";
  abort_reason?: string | null;
}

/** MCP transport used to talk to a server. ``stdio`` for local
 *  subprocess servers, ``http`` for streamable-http, ``sse`` for
 *  Server-Sent Events, ``websocket`` for WS. ``null`` when the
 *  sensor could not detect (e.g. caller built ClientSession with
 *  hand-built streams). The dashboard renders the label as-is. */
export type MCPTransport = "stdio" | "http" | "sse" | "websocket" | null;

/** Identity record for an MCP server a session connected to.
 *
 *  Captured exactly once per server during ``ClientSession.initialize()``
 *  by the Python sensor's MCP interceptor. Stored in
 *  ``sessions.context.mcp_servers`` JSONB and surfaced on the session
 *  detail response. The listing surfaces only the names array
 *  (``mcp_server_names[]``); the full fingerprint rides the detail
 *  endpoint.
 *
 *  ``protocol_version`` is intentionally typed ``string | number`` to
 *  match the SDK's ``InitializeResult.protocolVersion``. Recent MCP
 *  spec drafts ship integer-coded versions; older releases ship date
 *  strings (``"2025-11-25"``). The dashboard handles both with a
 *  one-line type guard at render time -- see ``MCPServersPanel``.
 */
export interface MCPServerFingerprint {
  name: string;
  transport: MCPTransport;
  protocol_version: string | number;
  version: string | null;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  capabilities: Record<string, any>;
  instructions: string | null;
}

/** Structured ``error`` taxonomy emitted by the sensor's MCP
 *  interceptor on any failed MCP operation. Mirrors the shape of
 *  ``LLMErrorPayload`` so the dashboard can reuse the
 *  ``ErrorEventDetails`` accordion pattern, but error codes here are
 *  JSON-RPC error codes (-32600/-32602/-32000/-32601/408 plus
 *  ``other``) rather than provider HTTP statuses. */
export interface MCPErrorPayload {
  error_type: string;
  error_class: string;
  message: string;
  code?: number;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  data?: any;
}

/** A single MCP rendered prompt message. Mirrors the SDK's
 *  ``GetPromptResult.messages[]`` shape after pydantic ``model_dump``.
 *  ``content`` is provider-specific (text block, tool result, image,
 *  etc.) so we keep it untyped. */
export interface MCPRenderedMessage {
  role: string;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  content: any;
}

/** Agent flavor (persistent identity). */
export interface Agent {
  flavor: string;
  agent_type: string;
  first_seen: string;
  last_seen: string;
  session_count: number;
}

/**
 * Sub-agent message capture. Populated on the wire when
 * ``capture_prompts=true`` and the body fits inline. Bodies above
 * the 8 KiB inline threshold route through the event_content overflow path
 * (``has_content=true`` + ``content_bytes`` on the parent
 * session_start / session_end event; the full body lives in
 * ``event_content`` and is fetched via
 * ``GET /v1/events/{id}/content``).
 *
 * Wire shape mirrors ``workers/internal/consumer/nats.go::SubagentMessage``:
 *   * ``body``: framework-supplied payload (string for Claude
 *     Code Task subagent prompts, dict for CrewAI / LangGraph
 *     state). Polymorphic per the source framework.
 *   * ``has_content`` + ``content_bytes``: overflow indicators.
 *     ``content_bytes`` is the size in bytes of the body that
 *     lives in event_content.
 *   * ``captured_at``: timestamp the sensor captured the body.
 */
export interface SubagentMessage {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  body?: any;
  captured_at?: string;
  has_content?: boolean;
  content_bytes?: number;
}

/** Session (ephemeral identity). */
export interface Session {
  session_id: string;
  flavor: string;
  agent_type: string;
  /** Agent identity columns. Nullable for sessions lazy-created
   *  before the authoritative session_start arrived. */
  agent_id?: string | null;
  agent_name?: string | null;
  client_type?: ClientType | null;
  host: string | null;
  framework: string | null;
  model: string | null;
  state: SessionState;
  started_at: string;
  last_seen_at: string;
  ended_at: string | null;
  /**
   * Distinct ``close_reason`` values across the run's ``session_end``
   * events. Present on rows that came from ``GET /v1/sessions``; the
   * swimlane reads ``orphan_timeout`` here as a reaped close when the
   * run's own ``session_end`` is not loaded.
   */
  close_reasons?: string[];
  tokens_used: number;
  token_limit: number | null;
  /**
   * Sub-agent linkage. ``parent_session_id`` points back to
   * the outer session that spawned this child; ``agent_role`` is
   * the framework-supplied role string (CrewAI Agent.role, LangGraph
   * node name, Claude Code Task agent_type). Both fields are null
   * on root sessions and direct-SDK sessions; both are populated
   * together (one without the other is a sensor bug).
   */
  parent_session_id?: string | null;
  agent_role?: string | null;
  /**
   * Runtime context dict captured by the sensor at init() time.
   * Stored once in sessions.context (JSONB) and never updated.
   * See dashboard/src/types/context.ts for the facet types.
   */
  context?: Record<string, unknown>;
  has_pending_directive?: boolean;
  warn_at_pct?: number | null;
  degrade_at_pct?: number | null;
  degrade_to?: string | null;
  block_at_pct?: number | null;
  /**
   * True when at least one event in this session has has_content=true.
   * Computed by the API via EXISTS subquery; no schema change required.
   */
  capture_enabled?: boolean;
  /**
   * The session's stored capture posture (``sessions.capture_prompts``):
   * true or false once a session_start declared it, null while none
   * has. Only the api's GetSession reads it, so it arrives on
   * ``GET /v1/sessions/:id`` and on the fleet WebSocket update, which
   * carries the same session; a Session the dashboard builds from an
   * agent's recent runs does not carry it. The Prompts tab tells a
   * capture-off run from a capture-on run that stored no content by it.
   */
  capture_prompts?: boolean | null;
  /**
   * Name of the access_tokens row that opened this session.
   * Null for tok_dev-authenticated sessions and rows that predate
   * token attribution.
   * Preserved across token revocation so historical sessions keep
   * their attribution snapshot.
   */
  token_name?: string | null;
}

/**
 * Per-event-type metadata that does not fit the canonical schema columns.
 *
 * Currently only populated for `directive_result` events, where the
 * sensor sends directive_name / directive_action / directive_status /
 * result / error / duration_ms. The dashboard reads these fields from
 * `event.payload` to render directive status without a separate
 * /v1/events/:id/content fetch.
 */
/**
 * Shared policy_decision payload block.
 * Populated on every policy enforcement event (policy_warn,
 * policy_degrade, policy_block, policy_mcp_warn, policy_mcp_block)
 * regardless of capture_prompts — operator-actionable state metadata,
 * not content. MCP-only fields are optional; token-budget events
 * leave them undefined.
 */
export interface PolicyDecisionBlock {
  policy_id: string;
  scope: string;
  decision: string;
  reason: string;
  decision_path?: "flavor_entry" | "global_entry" | "mode_default";
  matched_entry_id?: string;
  matched_entry_label?: string;
}

/**
 * originating_call_context enum. Set on MCP-
 * policy events to identify the agent operation that tripped the
 * policy decision.
 */
export type OriginatingCallContext =
  | "tool_call"
  | "list_tools"
  | "read_resource"
  | "get_prompt"
  | "list_resources"
  | "list_prompts"
  | "session_boot"
  | "other_request";

/**
 * close_reason taxonomy on session_end.
 * Sensor-knowable: normal_exit / directive_shutdown / policy_block.
 * Worker-filled (orphan-detector / sigkill-detector / post-mortem):
 * orphan_timeout / sigkill_detected / unknown.
 */
export type CloseReason =
  | "normal_exit"
  | "directive_shutdown"
  | "policy_block"
  | "orphan_timeout"
  | "sigkill_detected"
  | "unknown";

/**
 * policy_actions_summary on session_end —
 * worker-computed tally of every policy enforcement event for the
 * session. Operationally key for the audit's "did the operator's
 * policy fire as expected" tuning workflow.
 */
export interface PolicyActionsSummary {
  policy_warn?: number;
  policy_degrade?: number;
  policy_block?: number;
  policy_mcp_warn?: number;
  policy_mcp_block?: number;
}

/**
 * policy_entries_orphaned on
 * mcp_server_name_changed. Worker-computed from mcp_policy_entries
 * matching the OLD fingerprint.
 */
export interface PolicyEntriesOrphaned {
  count: number;
  sample_entry_ids: string[];
  affected_policies: string[];
}

export interface ProviderMetadata {
  ratelimit_remaining_tokens?: number;
  ratelimit_remaining_requests?: number;
  ratelimit_limit_tokens?: number;
  processing_ms?: number;
  request_id?: string;
  model_info?: string;
  /** Endpoint that served the call (`anthropic`, `bedrock`, `vertex`,
   *  `azure`, a gateway host, ...). Also on the event as `platform`. */
  platform?: string;
  /** The Claude Code call site a call came from (`sdk`, `compact`, ...);
   *  `unlisted` on an event that stands for the calls a Claude Agent SDK
   *  run's message stream did not show. */
  query_source?: string;
  /** Set on a Claude Agent SDK call whose `tokens_output` is not Claude
   *  Code's own count: `estimated` from its text, or `split`, the rest of
   *  the turn's stated output. */
  output_tokens_source?: "estimated" | "split";
}

/** Server-side tool request counters an LLM call reports. */
export interface ServerToolUse {
  web_search_requests?: number;
  web_fetch_requests?: number;
  code_execution_requests?: number;
}

export interface OutputDimensions {
  count: number;
  dimension: number;
}

export interface EventPayloadFields {
  // Per-call token and serving detail with no events column of its own.
  /** One-hour cache writes, a subset of `tokens_cache_creation`. */
  tokens_cache_creation_1h?: number;
  service_tier?: string;
  speed?: string;
  inference_geo?: string;
  inference_scope?: string;
  server_tool_use?: ServerToolUse;
  /** Why generation stopped, verbatim from the provider. */
  stop_reason?: string;
  /** The reasoning effort a coding agent ran the call at. */
  effort?: string;
  // Operator-actionable enrichment.
  policy_decision?: PolicyDecisionBlock;
  originating_event_id?: string;
  /** The turn of the run the event belongs to, an opaque id shared with
   * the events of the sub-agents that turn started. Absent on events of a
   * client that does not report turns. */
  turn_id?: string;
  originating_call_context?: OriginatingCallContext;

  // Session lifecycle + MCP server attach enrichment.
  sensor_version?: string;
  interceptor_versions?: Record<string, string>;
  policy_snapshot?: {
    token_budget?: { policy_id: string; scope: string };
    mcp?: {
      global_policy_id?: string;
      flavor_policy_id?: string;
      flavor?: string;
    };
  };
  close_reason?: CloseReason;
  /**
   * session_end, Claude Code plugin only: Claude Code's own exit reason
   * as sent (``clear``, ``logout``, ...), or ``interrupted`` on a
   * sub-agent's run that someone cut off.
   */
  end_reason?: string;
  policy_actions_summary?: PolicyActionsSummary;
  last_event_id?: string;
  policy_decision_at_attach?: PolicyDecisionBlock;
  policy_entries_orphaned?: PolicyEntriesOrphaned;
  /**
   * mcp_policy_user_remembered: when the Claude Code user's approval of
   * an unknown-allowlist MCP server was recorded, and the Claude Code
   * permission mode (``default``, ``plan``, ``acceptEdits``, ``auto``,
   * ``dontAsk``, ``bypassPermissions``; passed through as sent) the
   * session was in. ``fingerprint`` and ``server_url_canonical``
   * identify the server.
   */
  decided_at?: string;
  permission_mode?: string;
  /**
   * session_signal: the signal's name (context_compaction_started,
   * context_compacted, model_switched, or any later one) and its
   * metadata, scalar values only.
   */
  signal?: string;
  signal_data?: Record<string, string | number | boolean | null>;
  fingerprint?: string;
  server_url_canonical?: string;

  // LLM family operator-actionable enrichment.
  estimated_via?: "tiktoken" | "heuristic" | "none";
  provider_metadata?: ProviderMetadata;
  policy_decision_pre?: PolicyDecisionBlock;
  policy_decision_post?: PolicyDecisionBlock;
  output_dimensions?: OutputDimensions;
  retry_attempt?: number;
  terminal?: boolean;

  directive_name?: string;
  directive_action?: string;
  directive_status?: string;
  // result is provider-specific JSON -- intentionally untyped
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  result?: any;
  // ``error`` is overloaded. Legacy directive_result events
  // emit a plain string here; the new llm_error events emit a
  // structured LLMErrorPayload. Components that read ``payload.error``
  // must narrow via ``typeof`` before accessing taxonomy fields.
  error?: string | LLMErrorPayload;
  duration_ms?: number;
  // Streaming sub-object; populated only on post_call events
  // emitted from a ``stream=true`` call.
  streaming?: StreamingMetrics;
  // Policy enforcement fields. Populated on ``policy_warn`` /
  // ``policy_degrade`` / ``policy_block`` events. ``source`` is
  // ``"local"`` (init() limit) or ``"server"`` (server policy);
  // BLOCK is always ``"server"`` (local limits fire WARN only).
  source?: "local" | "server";
  threshold_pct?: number | null;
  tokens_used?: number;
  token_limit?: number | null;
  // policy_degrade additions: the model swap.
  from_model?: string;
  to_model?: string;
  // policy_block addition: the model the blocked call was going to use.
  intended_model?: string;

  // MCP fields. Populated on the six MCP_* event types by the
  // sensor's MCP interceptor (and on MCP_TOOL_CALL by the Claude Code
  // plugin). Absent on every other event type — the lean payload
  // shape means non-MCP events do not carry
  // these fields at all. Field semantics by event type:
  //
  //   mcp_tool_list / mcp_resource_list / mcp_prompt_list:
  //     server_name, transport, count, duration_ms.
  //   mcp_tool_call:
  //     server_name, transport, duration_ms, plus arguments + result
  //     when capture_prompts=true. ``tool_name`` rides the canonical
  //     events.tool_name column at the AgentEvent top level for
  //     filter compatibility.
  //   mcp_resource_read:
  //     server_name, transport, resource_uri, content_bytes (always),
  //     duration_ms, plus mime_type + content when capture_prompts=true.
  //   mcp_prompt_get:
  //     server_name, transport, prompt_name, duration_ms, plus
  //     arguments + rendered when capture_prompts=true.
  //   any failure path:
  //     ``error`` carries the structured MCP taxonomy (overload of
  //     the LLMErrorPayload union). Components that read
  //     ``payload.error`` on MCP events must narrow via ``error_class``
  //     or by checking the parent event_type.
  server_name?: string;
  transport?: MCPTransport;
  count?: number;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  arguments?: Record<string, any>;
  resource_uri?: string;
  content_bytes?: number;
  mime_type?: string;
  prompt_name?: string;
  rendered?: MCPRenderedMessage[];
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  content?: any;
  /**
   * Cross-agent message capture. ``incoming_message`` is the
   * parent's input to the child (CrewAI task description, LangGraph
   * inbound state, Claude Code Task ``prompt`` argument); stamped on
   * the child ``session_start`` payload. ``outgoing_message`` is the
   * child's response back; stamped on the child ``session_end``
   * payload. When the inline body would exceed 8 KiB the body
   * routes through the event_content overflow path: ``has_content=true`` on
   * the body and the full message lives in ``event_content``,
   * fetched via ``GET /v1/events/{id}/content``. Absent entirely
   * when ``capture_prompts=false`` for the session.
   */
  incoming_message?: SubagentMessage;
  outgoing_message?: SubagentMessage;
}

/** Event metadata (no prompt content inline). */
export interface AgentEvent {
  id: string;
  session_id: string;
  flavor: string;
  event_type: EventType;
  model: string | null;
  tokens_input: number | null;
  tokens_output: number | null;
  tokens_total: number | null;
  /** Prompt-cache tokens read and written; 0 when the provider reports
   *  none. Optional on the type because older fixtures omit them. */
  tokens_cache_read?: number;
  tokens_cache_creation?: number;
  tokens_reasoning?: number | null;
  /** The model id as the client requested it and as the response
   *  named it, both verbatim (`model` is the canonical id). */
  model_requested?: string | null;
  model_served?: string | null;
  provider?: string | null;
  /** `metered`, `subscription` or `local`. */
  billing_mode?: string | null;
  platform?: string | null;
  /** USD the client or gateway reported for this call, with who
   *  computed it: `provider` (the API or gateway) or `agent` (the
   *  client). Both set or both absent. */
  cost_reported?: number | null;
  cost_source?: string | null;
  latency_ms: number | null;
  tool_name: string | null;
  has_content: boolean;
  /**
   * Session-level identity attributes joined from the event's
   * `sessions` row on the API side — the events table stores none of
   * them. `framework` is the bare-name attribution and is null for
   * events predating framework attribution and for Claude Code
   * plugin sessions (the plugin observes the runtime, not a Python
   * framework). `client_type` and `agent_type` are non-null for any
   * event whose session row exists; typed as nullable wire strings
   * and narrowed by the `isClientType` / `isAgentType` guards before
   * rendering.
   */
  framework: string | null;
  client_type: string | null;
  agent_type: string | null;
  payload?: EventPayloadFields;
  occurred_at: string;
}

/** A feed event wraps an AgentEvent with a client-side arrival timestamp. */
export interface FeedEvent {
  arrivedAt: number;
  event: AgentEvent;
}

/** One (value, count) pair in an event-grain facet. */
export interface EventFacetValue {
  value: string;
  count: number;
}

/**
 * Per-dimension chip counts for the `/events` event-grain facet
 * sidebar, from `GET /v1/events?...&facets=true`. Mirrors the Go
 * `store.EventFacets`. Every dimension is present (empty array when
 * it has no values). The dashboard derives the `policy_event_type`
 * facet by classifying the `event_type` dimension — the server does
 * not return it separately.
 */
export interface EventFacets {
  event_type: EventFacetValue[];
  model: EventFacetValue[];
  framework: EventFacetValue[];
  agent_id: EventFacetValue[];
  error_type: EventFacetValue[];
  close_reason: EventFacetValue[];
  estimated_via: EventFacetValue[];
  matched_entry_id: EventFacetValue[];
  originating_call_context: EventFacetValue[];
  mcp_server: EventFacetValue[];
  terminal: EventFacetValue[];
  // Runtime-context dimensions sourced from sessions.context. Each
  // resolves via the server-side sessions JOIN against the partial
  // expression indexes from migration 000024.
  os: EventFacetValue[];
  arch: EventFacetValue[];
  hostname: EventFacetValue[];
  user: EventFacetValue[];
  git_branch: EventFacetValue[];
  git_repo: EventFacetValue[];
  orchestration: EventFacetValue[];
  python_version: EventFacetValue[];
  process_name: EventFacetValue[];
}

/**
 * The swimlane renders ``FlavorSummary``
 * rows but each row now represents an **agent** rather than a flavor
 * string. The ``flavor`` field carries the agent_id (kept under the
 * old name so the existing swimlane code does not need to be
 * retyped); optional ``agent_id`` / ``agent_name`` / ``client_type``
 * fields carry the identity tuple the label renders. Sessions
 * inside are the sessions belonging to that agent_id.
 *
 * Populated by the fleet store by fetching the agents roster plus a
 * recent-sessions window and grouping client-side. The policy /
 * directive flavor pickers still consume the string ``flavor`` field
 * (now usually the agent_id) through ``fetchFlavors``.
 */
export interface FlavorSummary {
  flavor: string;
  agent_type: string;
  session_count: number;
  active_count: number;
  tokens_used_total: number;
  sessions: Session[];
  /** Identity fields. Populated when the summary was built from
   *  agent-grouped data; absent for legacy consumers. */
  agent_id?: string;
  agent_name?: string;
  client_type?: ClientType | null;
  user?: string;
  hostname?: string;
  last_seen_at?: string;
  /** The agent's ``telemetry`` (its latest session's
   *  ``context.telemetry``); ``"otlp"`` for an agent reported over
   *  OpenTelemetry. */
  telemetry?: string | null;
}

/**
 * Sub-agent topology classification of an agent's place in the
 * sub-agent graph:
 *   * ``lone``   — none of this agent's sessions carry a
 *                  parent_session_id and no other agent's sessions
 *                  reference one of ours as a parent.
 *   * ``parent`` — referenced as a parent_session_id by at least one
 *                  child session (and the agent itself is not a
 *                  child).
 *   * ``child``  — at least one session has parent_session_id IS
 *                  NOT NULL. Wins over ``parent`` when both apply
 *                  because a sub-agent role's defining property is
 *                  being spawned by a parent.
 */
export type AgentTopology = "lone" | "parent" | "child";

/**
 * Agent (persistent fleet entity) as returned by GET /v1/fleet in
 * the agent-level shape. Each row aggregates multiple
 * sessions under one agent_id.
 */
export interface AgentSummary {
  agent_id: string;
  agent_name: string;
  agent_type: AgentType;
  /** Null only on a row the live store synthesised from an update
   *  whose client_type was missing or outside the registry. */
  client_type: ClientType | null;
  user: string;
  hostname: string;
  first_seen_at: string;
  last_seen_at: string;
  total_sessions: number;
  total_tokens: number;
  /** State rollup: "active" if any session under this agent is
   *  active; otherwise the most-recent session's state; empty string
   *  when the agent has no sessions yet. */
  state: SessionState | "";
  /**
   * Sub-agent rollup fields. ``agent_role`` is null for root
   * agents; carries the framework-supplied role string when this
   * agent represents a sub-agent identity. ``topology`` always
   * present (defaults to ``"lone"`` server-side).
   */
  agent_role?: string | null;
  topology: AgentTopology;
  /**
   * Runtime-context slice from the agent's MOST RECENT
   * session's ``context`` JSONB. Each is null when the latest
   * session's context is absent or the JSONB key is missing. The
   * /agents facet sidebar treats nulls as "no value for this
   * agent" and excludes them from chip counts. ``hostname`` +
   * ``user`` above remain the authoritative single-valued slices
   * (sourced from agents-table columns); these seven are the
   * JSONB-only slices the operator slices the roster by.
   */
  os?: string | null;
  arch?: string | null;
  git_branch?: string | null;
  git_repo?: string | null;
  orchestration?: string | null;
  python_version?: string | null;
  process_name?: string | null;
  /** The latest session's ``context.telemetry``: ``"otlp"`` when the
   *  agent's latest run was reported over OpenTelemetry, absent for a
   *  run a hook plugin or the sensor reports. Drives the OTel source
   *  pill. */
  telemetry?: string | null;
  /**
   * Most-recent sessions for this agent (newest first by
   * started_at). Populated by /v1/fleet so the swimlane row renders
   * event circles even when the session falls outside the 100-row
   * /v1/sessions page window — a sub-agent whose session was
   * upserted hours ago no longer materialises an empty timeline
   * just because it's not in the recent-page intersection. Each
   * entry mirrors what ``buildFlavors``'s ``listItemToSession``
   * projection consumes; heavier ``SessionListItem`` enrichment
   * fields (error_types, policy_event_types, mcp_server_names,
   * ...) are intentionally absent here. Optional on the wire and
   * undefined for older deployments; consumers must treat the slice
   * as a non-authoritative augment of the paginated sessions
   * response, not a replacement.
   */
  recent_sessions?: RecentSession[];
}

/** One agent of GET /v1/agents/families: its row, and the agent that
 *  heads its family, absent on the head itself. */
export interface AgentFamilyRow extends AgentSummary {
  root_agent_id?: string;
}

/** The agents of the whole fleet per value of one filter: the most common
 *  values, and how many further ones there are. */
export interface AgentFacet {
  values: { value: string; count: number }[];
  more: number;
}

/** A page of the Agents page's listing. See the API docs of
 *  GET /v1/agents/families. */
export interface AgentFamiliesResponse {
  agents: AgentFamilyRow[];
  /** The members of the page's families that the filters left out. */
  relatives: AgentSummary[];
  /** How many agents match, and how many there are. */
  total: number;
  fleet_total: number;
  limit: number;
  /** The place of the page's first agent: at or before the one asked for. */
  offset: number;
  has_more: boolean;
  /** Per filter, by its name as a query parameter. */
  facets: Record<string, AgentFacet>;
}

/**
 * Lean session projection embedded in
 * ``AgentSummary.recent_sessions``. Shape is the subset of
 * ``SessionListItem`` fields the swimlane row consumes; mirrors the
 * Go ``store.RecentSession`` type.
 */
export interface RecentSession {
  session_id: string;
  flavor: string;
  agent_type: AgentType;
  agent_id?: string | null;
  agent_name?: string | null;
  client_type?: ClientType | null;
  host?: string | null;
  model?: string | null;
  /** Bare-name framework attribution (``sessions.framework`` —
   *  e.g. ``langchain``, ``crewai``). Null for direct-SDK sessions
   *  that ran without a framework. Backs the /agents page
   *  framework filter chips. */
  framework?: string | null;
  state: SessionState;
  started_at: string;
  ended_at?: string | null;
  last_seen_at: string;
  tokens_used: number;
  token_limit?: number | null;
  capture_enabled: boolean;
  parent_session_id?: string | null;
  /** Agent_id of the agent that owns ``parent_session_id``,
   *  projected server-side via a self-join on
   *  ``sessions.parent_session_id``. Lets the dashboard's family-
   *  grouped /agents sort resolve a child to its parent without
   *  having to find the parent's session in any windowed source
   *  (the per-agent recent_sessions cap is 5; /v1/sessions caps at
   *  100). Null when ``parent_session_id`` is null OR when the
   *  parent session has been deleted (FK ON DELETE SET NULL). */
  parent_agent_id?: string | null;
  agent_role?: string | null;
  /** Distinct ``close_reason`` values across the run's ``session_end``
   *  events. The swimlane reads ``orphan_timeout`` here as a reaped
   *  close: such a run is older than the 24 h sessions page. */
  close_reasons?: string[];
  /** The ``end_reason`` of the run's newest ``session_end`` event.
   *  Absent when the run has no end or that end names none. A resumed
   *  run still open keeps the reason of the end before the resume, so
   *  read it together with ``state``. */
  end_reason?: string;
}

/**
 * Per-agent activity summary as returned by
 * ``GET /v1/agents/:id/summary?period=&bucket=``. Mirrors the Go
 * ``store.AgentSummaryResponse`` type. Drives the `/agents` table's
 * KPI sparklines and the per-agent swimlane modal's header totals.
 */
export type AgentSummaryPeriod = "1h" | "24h" | "7d" | "30d";
export type AgentSummaryBucket = "hour" | "day" | "week";

export interface AgentSummaryTotals {
  tokens: number;
  errors: number;
  sessions: number;
  cost_usd: number;
  latency_p50_ms: number;
  latency_p95_ms: number;
  /** True when ``models_unpriced`` is non-empty: ``cost_usd`` leaves
   *  those models' calls out. */
  partial_estimate: boolean;
  /** Canonical ids of metered calls in the window with neither a price
   *  nor a reported cost. */
  models_unpriced: string[];
  /** Every billing mode (``metered``, ``subscription``, ``local``) the
   *  window's LLM calls used; empty when there were none. */
  billing_modes: string[];
}

export interface AgentSummarySeriesPoint {
  /** Bucket start, RFC 3339 / ISO 8601 UTC. */
  ts: string;
  tokens: number;
  errors: number;
  sessions: number;
  cost_usd: number;
  latency_p95_ms: number;
}

export interface AgentSummaryResponse {
  agent_id: string;
  period: AgentSummaryPeriod;
  bucket: AgentSummaryBucket;
  totals: AgentSummaryTotals;
  /** Always non-nil on the wire — empty array when the agent had
   *  no activity in the window. */
  series: AgentSummarySeriesPoint[];
}

/** Top-level fleet response. */
export interface FleetResponse {
  agents: AgentSummary[];
  total: number;
  page: number;
  per_page: number;
  /**
   * Aggregated runtime context facets across all non-terminal
   * sessions. Powers the CONTEXT sidebar filter panel. Empty
   * object when no sessions have context.
   */
  context_facets: import("@/types/context").ContextFacets;
}

/** Session detail response from GET /v1/sessions/:id. */
export interface SessionDetail {
  session: Session;
  events: AgentEvent[];
  /**
   * Chronological list of timestamps where an agent re-attached to
   * this session using the same session_id. Excludes the initial
   * session_start. Populated by the ingestion session store;
   * empty for sessions that have only ever run once. Consumed by the
   * drawer's ATTACH badge and the swimlane's amber start circle.
   */
  attachments?: string[];
}

/** WebSocket message pushed on fleet state change. */
export interface FleetUpdate {
  type: "session_update" | "session_start" | "session_end";
  session: Session;
  last_event?: AgentEvent;
  /** The session's agent's rolled-up state as the API computes it
   *  (active when any of its runs is active, else its newest run's
   *  state), read when the update was broadcast. The agent's badge
   *  comes from here: a page holds only some of an agent's runs.
   *  Absent when the session has no agent or the read failed. */
  agent_state?: SessionState | "";
}

/** Token policy as returned by GET /v1/policies. */
export interface Policy {
  id: string;
  scope: "org" | "flavor" | "session";
  scope_value: string;
  token_limit: number | null;
  warn_at_pct: number | null;
  degrade_at_pct: number | null;
  degrade_to: string | null;
  block_at_pct: number | null;
  created_at: string;
  updated_at: string;
}

/** Request body for creating or updating a policy. */
export interface PolicyRequest {
  scope: "org" | "flavor" | "session";
  scope_value: string;
  token_limit: number | null;
  warn_at_pct: number | null;
  degrade_at_pct: number | null;
  degrade_to: string | null;
  block_at_pct: number | null;
}

/** A model a token policy may degrade to (GET /v1/pricing/models). */
export interface PricedModel {
  model_id: string;
  provider: string;
}

/** Request body for POST /v1/directives. */
export interface DirectiveRequest {
  action: "shutdown" | "shutdown_flavor";
  /** One session. */
  session_id?: string;
  /** Every live run of this agent that can take a stop (``shutdown``
   *  only; exclusive with ``session_id``). */
  agent_id?: string;
  /** ``shutdown_flavor``: the flavor to stop. */
  flavor?: string;
  reason?: string;
  grace_period_ms?: number;
}

/** POST /v1/directives body for a custom directive. Targets one
 *  session (``session_id``; a ``flavor`` beside it only narrows the
 *  fingerprint check), every live session of a ``flavor`` that is not a
 *  sub-agent, or the live runs of an agent that run custom handlers
 *  under a flavor that registered the directive (``agent_id``, which a
 *  ``flavor`` narrows to that flavor's runs). */
export interface CustomDirectiveRequest {
  action: "custom";
  directive_name: string;
  fingerprint: string;
  session_id?: string;
  agent_id?: string;
  flavor?: string;
  parameters?: Record<string, unknown>;
}

/** What POST /v1/directives answers: the last directive row created,
 *  and how many rows the request created (its ``X-Directive-Count``
 *  header), which for an agent or a flavor is the number of runs the
 *  directive reached. ``count`` is null when the header is missing. */
export interface DirectiveCreated {
  directive: Directive;
  count: number | null;
}

/** Control-plane directive as returned by API. */
export interface Directive {
  id: string;
  session_id: string | null;
  flavor: string | null;
  action: string;
  reason: string | null;
  degrade_to: string | null;
  grace_period_ms: number;
  issued_by: string;
  issued_at: string;
  delivered_at: string | null;
}

/** Query parameters for GET /v1/analytics. */
export interface AnalyticsParams {
  metric?: string;
  group_by?: string;
  range?: string;
  from?: string;
  to?: string;
  granularity?: string;
  filter_flavor?: string;
  filter_model?: string;
  filter_agent_type?: string;
  filter_provider?: string;
  /**
   * Sub-agent-aware analytics filters. Compose AND with every
   * other filter. ``filter_parent_session_id`` scopes to children
   * of one specific parent UUID; ``filter_is_sub_agent`` restricts
   * to child sessions only (parent_session_id IS NOT NULL);
   * ``filter_has_sub_agents`` restricts to parent sessions only.
   */
  filter_parent_session_id?: string;
  filter_is_sub_agent?: "true" | "false";
  filter_has_sub_agents?: "true" | "false";
}

/**
 * One segment of a two-dim DataPoint. ``key`` is the
 * secondary-axis bucket value (e.g. an ``agent_role`` string when
 * the chart's primary axis is ``parent_session_id``); ``value`` is
 * the metric aggregate for that primary × secondary × time-bucket
 * triple. The sum of every Breakdown.value within a single
 * DataPoint equals the DataPoint.value (the row total), so a chart
 * can render either the stacked breakdown or a flat-Value line off
 * the same payload without re-summing client-side.
 */
export interface BreakdownBucket {
  key: string;
  value: number;
}

/** A single time-series data point. ``breakdown`` is populated only
 *  for two-dim ``group_by`` queries; single-dim queries
 *  leave it undefined to preserve the single-axis wire shape exactly. */
export interface DataPoint {
  date: string;
  value: number;
  breakdown?: BreakdownBucket[];
}

/** One dimension series in the analytics response. */
export interface AnalyticsSeries {
  dimension: string;
  total: number;
  data: DataPoint[];
}

/** Aggregated totals for the analytics response. */
export interface AnalyticsTotals {
  grand_total: number;
  period_change_pct: number;
}

/** Response from GET /v1/analytics. */
export interface AnalyticsResponse {
  metric: string;
  group_by: string;
  range: string;
  granularity: string;
  series: AnalyticsSeries[];
  totals: AnalyticsTotals;
  /** True when metric=estimated_cost and ``models_unpriced`` is
   *  non-empty. */
  partial_estimate?: boolean;
  /** metric=estimated_cost only: canonical ids of metered calls in the
   *  window with neither a price nor a reported cost, over the whole
   *  window (the chart's filters do not apply). */
  models_unpriced?: string[];
  /** metric=estimated_cost only: every billing mode the window's LLM
   *  calls used, over the whole window. */
  billing_modes?: string[];
}

/** Prompt content for a single event, from GET /v1/events/:id/content. */
export interface EventContent {
  event_id: string;
  session_id: string;
  provider: string;
  model: string;
  /**
   * The call's system prompt as the provider received it: a string, a
   * list of content blocks (an Anthropic ``system`` given as blocks, the
   * form prompt caching uses; an OpenTelemetry GenAI framework's system
   * instructions, a list of parts), or null.
   */
  system_prompt: string | unknown[] | null;
  // Provider-specific JSON structures (Anthropic vs OpenAI shapes
  // preserved verbatim per the prompt-capture rule that bans
  // normalization between provider terminologies). Typed as
  // ``unknown`` rather than ``any`` so consumers must narrow before
  // use — the structural shape varies by event_type / provider, and
  // the dashboard's PromptViewer handles each branch explicitly via
  // discriminator checks at render sites.
  messages: unknown;
  tools: unknown;
  response: unknown;
  /**
   * Embedding-shaped content. Populated only on
   * ``event_type=embeddings`` events; absent on chat events. Carries
   * the request's ``input`` parameter as sent -- a string or a list of
   * token ids (one input), or a list of strings or of token-id lists
   * (one input each) per the OpenAI / litellm / LangChain
   * ``OpenAIEmbeddings`` API. Dashboard's ``EmbeddingsContentViewer``
   * branches on the value's JSON type to render the single-input or
   * batch-list view, and any other value as its JSON.
   */
  // ``input`` is overloaded across event-content sources:
  //   * ``embeddings``: a string, string[], number[] (token ids) or
  //     number[][] (token-id lists) — the OpenAI / litellm input
  //     parameter.
  //   * an OpenAI Responses ``post_call`` (OpenAI SDK or litellm):
  //     the request's ``input`` verbatim, a string or a list of input
  //     items; its ``instructions`` are in ``system_prompt``. The
  //     PromptViewer knows the call by ``response.object ===
  //     "response"``.
  //   * a legacy completion's ``post_call`` (OpenAI's
  //     ``completions.create``, litellm's ``text_completion``): the
  //     request's ``prompt`` verbatim (a string, strings, or token
  //     ids). The PromptViewer knows the call by ``response.object``,
  //     ``"text_completion"`` or ``"completion"``.
  //   * ``mcp_tool_call`` / ``mcp_prompt_get`` overflow:
  //     dict carrying the call's full ``arguments`` when the inline
  //     payload field overflowed the 8 KiB threshold.
  // Components branch on the parent event's event_type to render
  // appropriately.
  input?: string | string[] | unknown[] | Record<string, unknown> | null;
  /**
   * A tool call's arguments and result (the ``event_content``
   * ``tool_input`` / ``tool_output`` columns), present when captured.
   * An OpenTelemetry GenAI ``tool_call`` (``provider=otel_genai``)
   * carries them as the framework sent them: an object or a string for
   * the arguments, a string, object or list for the result.
   */
  tool_input?: unknown;
  tool_output?: unknown;
  captured_at: string;
}

/** Custom directive registered by a sensor. */
export interface CustomDirective {
  id: string;
  fingerprint: string;
  name: string;
  description: string;
  flavor: string;
  parameters: CustomDirectiveParameter[];
  registered_at: string;
  last_seen_at: string;
}

/** A single parameter for a custom directive. */
export interface CustomDirectiveParameter {
  name: string;
  type: "string" | "integer" | "boolean" | "float";
  description: string;
  options: string[];
  required: boolean;
  default: unknown;
}

/** Search result: agent summary. client_type + state mirror the
 *  /v1/agents listing projection so the palette's AgentRow can
 *  reuse the same identity primitives the /agents table row uses
 *  (ClaudeCodeLogo, ClientTypePill, state chip). state is derived
 *  via the shared LATERAL rollup on the backend so /v1/search and
 *  /agents agree on the rolled-up value. ``""`` is the wire shape
 *  for "no rolled-up state" (agent with no sessions yet). */
export interface SearchResultAgent {
  agent_id: string;
  agent_name: string;
  agent_type: string;
  client_type: string;
  state: SessionState | "";
  last_seen: string;
  /** The agent's latest session's ``context.telemetry``. */
  telemetry?: string | null;
}

/** Search result: session summary (extended with fields for Investigate table).
 *  ``state`` types to ``SessionState`` so the shared StateChip can
 *  consume the same union the agent rollup uses. */
export interface SearchResultSession {
  session_id: string;
  flavor: string;
  host: string;
  state: SessionState | "";
  started_at: string;
  ended_at: string | null;
  model: string;
  tokens_used: number;
  token_limit: number | null;
  context: Record<string, unknown>;
  /** The session's client_type; ``""`` on a parent-stub row. */
  client_type?: string;
}

/** Search result: event summary. */
export interface SearchResultEvent {
  event_id: string;
  session_id: string;
  event_type: string;
  tool_name: string;
  model: string;
  occurred_at: string;
}

/** Combined search results from GET /v1/search. */
export interface SearchResults {
  agents: SearchResultAgent[];
  sessions: SearchResultSession[];
  events: SearchResultEvent[];
}

/** One row in the paginated sessions list from GET /v1/sessions. */
export interface SessionListItem {
  session_id: string;
  flavor: string;
  /**
   * Locked vocabulary: ``coding`` or ``production``. Populated from
   * sessions.agent_type. Drives the AGENT TYPE facet on the
   * Investigate page.
   */
  agent_type: AgentType;
  /** Identity fields (nullable for legacy / lazy-created rows). */
  agent_id?: string | null;
  agent_name?: string | null;
  client_type?: ClientType | null;
  host: string | null;
  model: string | null;
  state: SessionState;
  started_at: string;
  ended_at: string | null;
  /**
   * Most-recent activity timestamp. For active / idle / stale / lost
   * sessions: max(events.occurred_at) across the session, projected
   * through the worker's last_seen_at column. For closed sessions:
   * effectively the session_end timestamp. Drives the Investigate
   * "Last Seen" column.
   */
  last_seen_at: string;
  duration_s: number;
  tokens_used: number;
  token_limit: number | null;
  context: Record<string, unknown>;
  /**
   * True when at least one event in this session has has_content=true.
   * Drives the camera icon in the Investigate table and the SessionDrawer.
   */
  capture_enabled?: boolean;
  /** Token attribution -- nullable when token was revoked or the row
   *  predates token attribution. */
  token_id?: string | null;
  token_name?: string | null;
  /**
   * Every distinct ``payload->'error'->>'error_type'``
   * observed across the session's ``llm_error`` and failed
   * ``tool_call`` events. Always
   * present on the wire (empty array when the session has no
   * errors) so the dashboard can read ``error_types.length > 0``
   * directly without a null check. Drives the Investigate ERROR
   * TYPE facet aggregation and the row-level red error indicator
   * in the session table.
   */
  error_types?: string[];
  /** How many ``llm_error`` and failed ``tool_call`` events the session
   *  has, whatever their types. Drives the Errors column of the agent
   *  drawer's Runs tab. */
  error_count?: number;
  /**
   * Every distinct policy enforcement ``event_type`` observed in the
   * session: any subset of ``policy_warn`` / ``policy_degrade`` /
   * ``policy_block``. Always present (empty array when no policy
   * events). Drives the Investigate POLICY facet aggregation and the
   * severity-ranked row-level dot indicator (block > degrade > warn).
   */
  policy_event_types?: string[];
  /**
   * Every distinct MCP server name the session connected to,
   * derived at query time from ``sessions.context.mcp_servers`` JSONB.
   * Always present on the wire (empty array when the session connected
   * to no MCP server). Drives the Investigate MCP SERVER facet
   * aggregation. Names only — the listing payload stays lean; the full
   * fingerprint (transport, version, capabilities, instructions) lives
   * on the detail endpoint via ``Session.context.mcp_servers``.
   */
  mcp_server_names?: string[];
  /** Distinct close_reason values across the session's session_end
   * events. Empty array when the session has no session_end yet. */
  close_reasons?: string[];
  /** Distinct estimated_via values from pre_call / post_call /
   * embeddings events. Empty array when the session has no LLM calls. */
  estimated_via_values?: string[];
  /** True when the session contains at least one llm_error event
   * with terminal=true. */
  has_terminal_error?: boolean;
  /** Distinct matched_entry_id values from MCP-policy events. Used
   * by the MATCHED ENTRY facet for filtering by specific policy entry. */
  matched_entry_ids?: string[];
  /** Distinct originating_call_context values across the session's
   * events (the MCP method that triggered chained activity:
   * call_tool / read_resource / list_tools / etc.). */
  originating_call_contexts?: string[];
  /**
   * Every distinct ``payload.error.error_type`` observed across
   * the session's MCP events (any event_type starting with ``mcp_`` whose
   * payload carries an ``error`` object). Always present on the wire
   * (empty array when no MCP event in the session failed). Drives the
   * red MCP-error session-row indicator on Investigate, parallel to
   * the existing ``error_types`` indicator that covers ``llm_error``
   * and failed ``tool_call`` events.
   */
  mcp_error_types?: string[];
  /**
   * Sub-agent linkage. Both null on root sessions; both
   * populated together on sub-agent sessions. ``parent_session_id``
   * powers the Investigate PARENT column (clicking deep-links to
   * the parent's detail) and the SubAgentsTab "Spawned from"
   * section. ``agent_role`` powers the ROLE facet + column.
   */
  parent_session_id?: string | null;
  agent_role?: string | null;
  /**
   * Count of sessions whose
   * ``parent_session_id`` equals this row's ``session_id``.
   * Always present (zero on lone agents and on pure children that
   * have no descendants of their own). Surfaced server-side via a
   * correlated subquery on the listing query so the Investigate
   * parent-row pill (``→ N``) renders without a per-row follow-up
   * fetch — same shape as ``error_types`` / ``mcp_error_types``.
   */
  child_count?: number;
  /**
   * Number of recorded re-attachments to this session (rows in
   * ``session_attachments`` — the initial creation is not an
   * attachment, so a run that ran once reports 0). Surfaced via a
   * correlated subquery on the listing query; the agent drawer
   * Runs tab renders its "attached" pill when this is > 0.
   */
  attachment_count?: number;
  /**
   * The ``end_reason`` of the run's newest ``session_end`` event.
   * Absent when the run has no end or that end names none. A resumed
   * run still open keeps the reason of the end before the resume, so
   * read it together with ``state``.
   */
  end_reason?: string;
}

/** Paginated response from GET /v1/sessions. */
export interface SessionsResponse {
  sessions: SessionListItem[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

/** One row in the GET /v1/access-tokens response. */
export interface AccessToken {
  id: string;
  name: string;
  prefix: string;
  created_at: string;
  last_used_at: string | null;
}

/**
 * Response body for POST /v1/access-tokens. The `token` field is the
 * plaintext access token and is returned to the caller exactly once
 * on creation -- it is never exposed by any other endpoint.
 */
export interface CreatedAccessToken {
  id: string;
  name: string;
  prefix: string;
  token: string;
  created_at: string;
}

// ----- MCP Protection Policy -----

/** One row in mcp_policy_entries. */
export interface MCPPolicyEntry {
  id: string;
  policy_id: string;
  server_url: string;
  server_name: string;
  fingerprint: string;
  entry_kind: "allow" | "deny";
  enforcement?: "warn" | "block" | "interactive" | null;
  created_at: string;
}

/** One mcp_policies row + entries. */
export interface MCPPolicy {
  id: string;
  scope: "global" | "flavor";
  scope_value?: string | null;
  mode?: "allowlist" | "blocklist" | null;
  block_on_uncertainty: boolean;
  created_at: string;
  updated_at: string;
  entries?: MCPPolicyEntry[];
}

export interface MCPPolicyMutationEntry {
  server_url: string;
  server_name: string;
  entry_kind: "allow" | "deny";
  enforcement?: "warn" | "block" | "interactive" | null;
}

/** Request body for POST/PUT mutations. */
export interface MCPPolicyMutation {
  mode?: "allowlist" | "blocklist" | null;
  block_on_uncertainty: boolean;
  entries: MCPPolicyMutationEntry[];
}

/** Resolve endpoint result. */
export interface MCPPolicyResolveResult {
  decision: "allow" | "warn" | "block";
  decision_path: "flavor_entry" | "global_entry" | "mode_default";
  policy_id: string;
  scope: string;
  fingerprint: string;
  /** The address that was asked about as events show it: ``<redacted>``
   *  stands for a credential in a command. */
  server_url: string;
}

/** Audit log row. */
export interface MCPPolicyAuditLog {
  id: string;
  policy_id?: string | null;
  event_type: string;
  actor?: string | null;
  payload: Record<string, unknown>;
  occurred_at: string;
}

/** One (fingerprint, server_name, count) tuple inside an
 *  aggregate or a time bucket. Renamed from the
 *  generic ``MCPPolicyMetricsBucket`` to free the bucket name for
 *  the new time-bucket type. */
export interface MCPPolicyServerCountBucket {
  fingerprint: string;
  server_name: string;
  count: number;
}

/** One slot in the metrics time-series. Timestamp is
 *  the bucket-start instant (zero-filled via SQL generate_series
 *  so empty buckets ship through with empty Blocks / Warns
 *  arrays). The dashboard sparkline pivots per-server and sums
 *  block + warn counts per bucket — the per-server aggregate
 *  table beneath the sparklines splits the warn vs block
 *  ratio. */
export interface MCPPolicyMetricsBucket {
  timestamp: string;
  blocks: MCPPolicyServerCountBucket[];
  warns: MCPPolicyServerCountBucket[];
}

export interface MCPPolicyMetrics {
  period: string;
  /** "hour" for period=24h, "day" for period=7d|30d. */
  granularity: string;
  buckets: MCPPolicyMetricsBucket[];
  blocks_per_server: MCPPolicyServerCountBucket[];
  warns_per_server: MCPPolicyServerCountBucket[];
}

/** Template metadata returned by GET /templates. */
export interface MCPPolicyTemplate {
  name: string;
  description: string;
  recommended_for: string;
  yaml_body: string;
}
