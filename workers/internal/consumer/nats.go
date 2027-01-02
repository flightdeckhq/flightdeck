// Package consumer provides a NATS JetStream consumer goroutine pool.
package consumer

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"time"

	"github.com/flightdeckhq/flightdeck/workers/internal/logcap"
	"github.com/flightdeckhq/flightdeck/workers/internal/metrics"
	"github.com/nats-io/nats.go"
)

const (
	streamName  = "FLIGHTDECK"
	durableName = "flightdeck-workers"
	subjectAll  = "events.>"
	// maxDeliver caps redelivery attempts (1 initial delivery + 2 retries)
	// before JetStream treats the message as a poison pill, so a single
	// malformed event can't loop forever against the consumer.
	maxDeliver = 3
	// retryDelayBase spaces out the redeliveries of a message the
	// processor could not act on yet (see ErrRetryLater: state another
	// goroutine or worker replica is still writing), or any transient
	// database error. The delay grows with the delivery number (one
	// second after the first delivery, two after the second, within the
	// three-delivery budget), so a message is retried for about three
	// seconds in total. A delayed NAK frees the goroutine for other
	// messages; an immediate one would spend the whole budget within
	// milliseconds, and waiting inside the handler would park a goroutine
	// per message, which a flood of orphan session_ends turns into a
	// stalled pool.
	retryDelayBase = time.Second
)

// EventPayload is the raw event received from NATS.
//
// The Directive* fields are populated for directive_result events
// emitted by the sensor when it acknowledges or executes a directive.
// They are JSON-decoded directly from the top-level keys on
// the event payload that the sensor POSTs to /v1/events. The worker
// processor projects these fields into the events.payload JSONB
// column via processor.BuildEventExtra().
type EventPayload struct {
	// The sensor mints the event UUID and sends
	// it in ``id``. Worker passes through to InsertEvent, which uses
	// it via COALESCE($1::uuid, gen_random_uuid()) so legacy callers
	// without the field stay compatible. ON CONFLICT (id,
	// occurred_at) DO NOTHING handles sensor retries idempotently.
	ID        string `json:"id,omitempty"`
	SessionID string `json:"session_id"`
	Flavor    string `json:"flavor"`
	AgentType string `json:"agent_type"`
	// Agent identity fields. The ingestion API validates agent_id is
	// a canonical UUID, and agent_type / client_type are from their
	// respective locked vocabularies, so by the time the worker
	// sees a payload here these values are known-good.
	AgentID      string `json:"agent_id"`
	AgentName    string `json:"agent_name"`
	ClientType   string `json:"client_type"`
	User         string `json:"user"`
	Hostname     string `json:"hostname"`
	EventType    string `json:"event_type"`
	Host         string `json:"host"`
	Framework    string `json:"framework"`
	Model        string `json:"model"`
	TokensInput  *int   `json:"tokens_input"`
	TokensOutput *int   `json:"tokens_output"`
	TokensTotal  *int   `json:"tokens_total"`
	// Cache-token breakdown. Populated by the Python sensor's providers
	// (Anthropic cache reads and writes; OpenAI cache reads and writes
	// from its cached_tokens and cache_write_tokens usage details) and by
	// the Claude Code plugin's transcript reader. Absent on non-LLM events.
	TokensCacheRead     *int64 `json:"tokens_cache_read,omitempty"`
	TokensCacheCreation *int64 `json:"tokens_cache_creation,omitempty"`
	// Token, model and cost fields of LLM events (ARCHITECTURE.md,
	// POST /v1/events). The first group is stored in events columns;
	// the second goes into events.payload. All are optional: clients
	// that do not send them leave the columns NULL and the payload
	// keys absent. Ingestion has validated their vocabularies and
	// ranges.
	TokensReasoning *int64   `json:"tokens_reasoning,omitempty"`
	ModelRequested  string   `json:"model_requested,omitempty"`
	ModelServed     string   `json:"model_served,omitempty"`
	Provider        string   `json:"provider,omitempty"`
	BillingMode     string   `json:"billing_mode,omitempty"`
	CostReported    *float64 `json:"cost_reported,omitempty"`
	CostSource      string   `json:"cost_source,omitempty"`

	TokensCacheCreation1h *int64           `json:"tokens_cache_creation_1h,omitempty"`
	ServiceTier           string           `json:"service_tier,omitempty"`
	Speed                 string           `json:"speed,omitempty"`
	InferenceGeo          string           `json:"inference_geo,omitempty"`
	InferenceScope        string           `json:"inference_scope,omitempty"`
	ServerToolUse         map[string]int64 `json:"server_tool_use,omitempty"`
	StopReason            string           `json:"stop_reason,omitempty"`
	Effort                string           `json:"effort,omitempty"`
	TokensUsedSess        int              `json:"tokens_used_session"`
	TokenLimitSess        *int             `json:"token_limit_session"`
	LatencyMs             *int             `json:"latency_ms"`
	ToolName              *string          `json:"tool_name"`
	// ToolUseID is Claude Code's identifier for the tool invocation a
	// plugin tool_call / mcp_tool_call reports -- the tool_use block id
	// in the session transcript -- so an event maps back to the exact
	// call. Sensor events do not carry it.
	ToolUseID  string          `json:"tool_use_id,omitempty"`
	HasContent bool            `json:"has_content"`
	Content    json.RawMessage `json:"content"`
	// CapturePrompts is the session's declared capture posture, carried
	// on the session_start event. The worker persists it write-once on
	// the sessions row and gates all prompt-content storage on the
	// stored value -- never on the per-event HasContent flag, which is
	// attacker-controllable on the message bus. Absent => false =>
	// content is not stored (fail-safe). See migration 000026.
	CapturePrompts bool   `json:"capture_prompts"`
	Timestamp      string `json:"timestamp"`

	// Directive metadata (directive_result events only).
	DirectiveName   string          `json:"directive_name,omitempty"`
	DirectiveAction string          `json:"directive_action,omitempty"`
	DirectiveStatus string          `json:"directive_status,omitempty"`
	Result          json.RawMessage `json:"result,omitempty"`
	// ``Error`` is overloaded between directive_result (plain string) and
	// llm_error (structured taxonomy object). Accept both via
	// json.RawMessage so unmarshal cannot fail on either shape; the
	// event-extra builder preserves it verbatim into the payload JSONB
	// column for the dashboard to narrow via typeof.
	Error      json.RawMessage `json:"error,omitempty"`
	DurationMs *int64          `json:"duration_ms,omitempty"`
	// Optional streaming sub-object on post_call events.
	// Populated by the sensor's GuardedStream / GuardedAsyncStream
	// with TTFT + chunk stats + final_outcome. Absent for non-stream
	// calls so the wire shape is unchanged for callers that never
	// stream.
	Streaming json.RawMessage `json:"streaming,omitempty"`

	// Policy enforcement event metadata (policy_warn / policy_degrade /
	// policy_block). Populated by the sensor's _pre_call (WARN, BLOCK)
	// and _apply_directive(DEGRADE). All three event types share the
	// (source, threshold_pct, tokens_used, token_limit) common shape;
	// DEGRADE adds (from_model, to_model) and BLOCK adds intended_model.
	// Absent on every other event type so the wire shape is unchanged
	// for non-policy paths.
	Source        string `json:"source,omitempty"`
	ThresholdPct  *int   `json:"threshold_pct,omitempty"`
	TokensUsed    *int64 `json:"tokens_used,omitempty"`
	TokenLimit    *int64 `json:"token_limit,omitempty"`
	FromModel     string `json:"from_model,omitempty"`
	ToModel       string `json:"to_model,omitempty"`
	IntendedModel string `json:"intended_model,omitempty"`
	// Reason is the reason of the directive a policy_warn or a
	// policy_block reports ("token_budget_exceeded"), sent by the clients
	// that apply a directive through hooks. It is stored on those two
	// event types only.
	Reason string `json:"reason,omitempty"`

	// Runtime context collected by the sensor at init() time and by
	// the Claude Code plugin on every hook invocation. Populated on
	// any event type that carries it; session_start calls
	// UpsertSession's COALESCE-enriched ON CONFLICT branch, and every
	// other event type calls UpgradeSessionContext to fill in the
	// context column when a prior session_start never landed (e.g.,
	// the plugin's session_start POST failed because the stack was
	// down at process start -- the worker lazy-creates the row with NULL
	// context, and a later event's context finally populates it).
	// For a client with two sources (writer.HasTwoSources) the worker
	// merges the context of every event but a session_end into the
	// stored one key by key instead (MergeSessionContext).
	Context map[string]interface{} `json:"context,omitempty"`

	// Token attribution. Injected by the ingestion API on
	// session_start events only -- the API resolves the authenticating
	// access_tokens row and stamps the id/name into the payload before
	// publishing to NATS. UpsertSession persists them onto the new
	// session row so the dashboard can render "Created via: $NAME"
	// without joining access_tokens and so the label survives token
	// revocation. Other event types leave these fields empty and the
	// worker does not touch the session's token columns.
	TokenID   string `json:"token_id,omitempty"`
	TokenName string `json:"token_name,omitempty"`

	// MCP fields. Populated by the sensor's MCP interceptor on
	// the six MCP_* event types only. Lean payload:
	// these are the only MCP-specific fields on the wire; the LLM-
	// baseline tokens_input/output/total/cache_*, model, latency_ms,
	// tool_input, tool_result, has_content, content fields are absent
	// from MCP event payloads entirely. ServerName + Transport identify
	// which MCP server the call hit; DurationMs (already declared above
	// for directive_result events) doubles as MCP-call latency.
	//
	// MCP_TOOL_LIST / MCP_RESOURCE_LIST / MCP_PROMPT_LIST: ServerName,
	// Transport, Count.
	// MCP_TOOL_CALL: ServerName, Transport, ToolName (top-level — also
	// populated into events.tool_name column for filter compatibility),
	// Arguments + Result (gated by capture_prompts).
	// MCP_RESOURCE_READ: ServerName, Transport, ResourceURI,
	// ContentBytes (always — size, not contents), MimeType + Content
	// (gated).
	// MCP_PROMPT_GET: ServerName, Transport, PromptName, Arguments +
	// Rendered (gated).
	// Failure path on any of the above: Error projects via the existing
	// Error json.RawMessage field, classified by the sensor's MCP
	// taxonomy (invalid_params / connection_closed / timeout / api_error
	// / other).
	ServerName   string          `json:"server_name,omitempty"`
	Transport    string          `json:"transport,omitempty"`
	Count        *int            `json:"count,omitempty"`
	Arguments    json.RawMessage `json:"arguments,omitempty"`
	ResourceURI  string          `json:"resource_uri,omitempty"`
	ContentBytes *int64          `json:"content_bytes,omitempty"`
	MimeType     string          `json:"mime_type,omitempty"`
	PromptName   string          `json:"prompt_name,omitempty"`
	Rendered     json.RawMessage `json:"rendered,omitempty"`
	// MCPServer is the server identity Claude Code attaches to MCP tool
	// hooks, passed through by the plugin exactly as sent and only when
	// the hook carried it: {name, source}, where name is the server key
	// as Claude Code holds it ("filesystem", "plugin:<plugin>:<server>")
	// and source is where the server was declared (a string such as
	// project, user, plugin or sdk, or null). ServerName above is the
	// resolved identity on every Claude Code version; this field says
	// what Claude Code itself reported. Kept as a RawMessage and
	// re-attached to events.payload as one document when it is an
	// object; sensor MCP events do not carry it.
	MCPServer json.RawMessage `json:"mcp_server,omitempty"`

	// Sub-agent observability. Populated only on sub-agent
	// session_start / session_end events:
	//
	//   * ParentSessionID — the outer (parent) session's UUID.
	//     UpsertSession writes it to sessions.parent_session_id; the
	//     HandleSessionStart guard lazy-creates a parent stub row
	//     (UpsertParentStub) before the child INSERT when the parent
	//     isn't yet in the DB, so the FK is always satisfied.
	//   * AgentRole — the framework-supplied role label (CrewAI
	//     Agent.role, LangGraph node name, Claude Code Task subagent
	//     type). Joins the agent_id derivation as the conditional
	//     6th input on the sensor side; the worker writes it to
	//     sessions.agent_role for analytics group_by + Investigate
	//     facet filtering.
	//   * IncomingMessage / OutgoingMessage — cross-agent message
	//     capture, gated on capture_prompts at the sensor / plugin.
	//     Typed as *SubagentMessage so the envelope shape (body +
	//     captured_at) is checked at decode time rather than every
	//     time BuildEventExtra walks the payload. Body stays a
	//     json.RawMessage inside the struct because the framework's
	//     source shape is intentionally polymorphic (CrewAI task
	//     description string, LangGraph state dict, Claude Code
	//     Task ``prompt`` argument string) — Rule 20 forbids
	//     normalising it. Small bodies project inline into
	//     events.payload via BuildEventExtra;
	//     the 8 KiB → event_content overflow path is deferred.
	//   * State — overrides the default session_end → state=closed
	//     projection. Currently used only to surface
	//     state="error" for sub-agent emissions whose framework
	//     execution raised; the existing Error json.RawMessage field
	//     above carries the structured error block in that case.
	ParentSessionID string           `json:"parent_session_id,omitempty"`
	AgentRole       string           `json:"agent_role,omitempty"`
	IncomingMessage *SubagentMessage `json:"incoming_message,omitempty"`
	OutgoingMessage *SubagentMessage `json:"outgoing_message,omitempty"`
	State           string           `json:"state,omitempty"`

	// MCP Protection Policy event fields. Populated on
	// policy_mcp_warn / policy_mcp_block / mcp_server_name_changed
	// events; otherwise omitted from the wire shape via omitempty.
	//
	//   * ServerURL / Fingerprint / PolicyID / Scope / DecisionPath —
	//     warn + block decision events. ServerURL is the canonical
	//     URL the wrapper computed at call_tool time; ServerName
	//     reuses the existing field above.
	//   * BlockOnUncertainty — block-only flag distinguishing the
	//     explicit deny case from the uncertainty fall-through case.
	//   * ServerURLCanonical / FingerprintOld / FingerprintNew /
	//     NameOld / NameNew — mcp_server_name_changed event fields.
	ServerURL          string `json:"server_url,omitempty"`
	Fingerprint        string `json:"fingerprint,omitempty"`
	PolicyID           string `json:"policy_id,omitempty"`
	Scope              string `json:"scope,omitempty"`
	DecisionPath       string `json:"decision_path,omitempty"`
	BlockOnUncertainty *bool  `json:"block_on_uncertainty,omitempty"`
	ServerURLCanonical string `json:"server_url_canonical,omitempty"`
	FingerprintOld     string `json:"fingerprint_old,omitempty"`
	FingerprintNew     string `json:"fingerprint_new,omitempty"`
	NameOld            string `json:"name_old,omitempty"`
	NameNew            string `json:"name_new,omitempty"`

	// mcp_policy_user_remembered de-facto-approval event
	// emitted by the Claude Code plugin's PostToolUse path. The
	// other fields (Fingerprint, ServerURLCanonical, ServerName,
	// Flavor) already exist above. PermissionMode is Claude Code's
	// permission mode when the approved call ran (optional).
	DecidedAt      string `json:"decided_at,omitempty"`
	PermissionMode string `json:"permission_mode,omitempty"`

	// session_signal: the signal's name and its metadata object
	// (validated at ingestion: bounded scalar values). It is metadata,
	// except the tool input that the writer.ToolInputSignals carry, which
	// is content and goes through the capture gate.
	Signal     string          `json:"signal,omitempty"`
	SignalData json.RawMessage `json:"signal_data,omitempty"`

	// mcp_server_attached event extra fields.
	// ServerName / Transport / Fingerprint / ServerURLCanonical
	// already declared above; the worker also needs the full
	// fingerprint to write into sessions.context.mcp_servers.
	// ProtocolVersion is preserved as RawMessage because the MCP
	// SDK ships it as either str ("2025-03-26") or int (recent
	// drafts) — coercing here would lose source-type fidelity.
	ProtocolVersion json.RawMessage `json:"protocol_version,omitempty"`
	Version         string          `json:"version,omitempty"`
	Capabilities    json.RawMessage `json:"capabilities,omitempty"`
	Instructions    string          `json:"instructions,omitempty"`
	AttachedAt      string          `json:"attached_at,omitempty"`

	// Operator-actionable enrichment.
	// PolicyDecision projects through the worker into events.payload
	// unchanged; OriginatingEventID + OriginatingCallContext travel
	// alongside on chained event types. Both are state metadata,
	// always included regardless of capture_prompts.
	PolicyDecision         json.RawMessage `json:"policy_decision,omitempty"`
	OriginatingEventID     string          `json:"originating_event_id,omitempty"`
	OriginatingCallContext string          `json:"originating_call_context,omitempty"`

	// TurnID names the turn of the run the event belongs to: what one
	// user prompt, or one top-level run of an agent framework, caused.
	// An opaque id, the same on a sub-agent's events as on its parent's;
	// absent when the client does not report turns.
	TurnID string `json:"turn_id,omitempty"`

	// MCP discovery family carries the list
	// of identifiers the server returned. Sensor caps at 100 +
	// stamps Truncated when over the cap. Operationally key for
	// drift detection ("did this server's tool inventory change").
	ItemNames []string `json:"item_names,omitempty"`
	Truncated bool     `json:"truncated,omitempty"`

	// Session lifecycle + MCP server attach
	// operator-actionable enrichment. All fields are state metadata
	// (always included regardless of capture_prompts).
	//
	// session_start:
	//   * SensorVersion / InterceptorVersions — answers "did this
	//     run under the buggy build" without a separate log dive.
	//   * PolicySnapshot — answers "what policy was in effect at
	//     session start" without joining time-windowed state.
	// session_end:
	//   * CloseReason — sensor populates "normal_exit" /
	//     "directive_shutdown"; worker fills "orphan_timeout" /
	//     "sigkill_detected" / "policy_block" via session-table
	//     update on the post-mortem path.
	//   * EndReason — Claude Code's own exit reason on a plugin
	//     session_end (clear, resume, logout, prompt_input_exit,
	//     other), carried next to the coarse close_reason enum.
	//   * PolicyActionsSummary — worker computes at session_end
	//     insert time via the events table GROUP BY query.
	//   * LastEventID — worker resolves at session_end insert time
	//     via the events table.
	// mcp_server_attached:
	//   * PolicyDecisionAtAttach — sensor evaluates at attach time;
	//     worker passes through.
	// mcp_server_name_changed:
	//   * PolicyEntriesOrphaned — passed through when present; the
	//     worker does not compute it, because policy entries match on
	//     the server URL and a rename leaves them in force.
	SensorVersion          string                 `json:"sensor_version,omitempty"`
	InterceptorVersions    map[string]string      `json:"interceptor_versions,omitempty"`
	PolicySnapshot         map[string]interface{} `json:"policy_snapshot,omitempty"`
	CloseReason            string                 `json:"close_reason,omitempty"`
	EndReason              string                 `json:"end_reason,omitempty"`
	PolicyActionsSummary   map[string]int         `json:"policy_actions_summary,omitempty"`
	LastEventID            string                 `json:"last_event_id,omitempty"`
	PolicyDecisionAtAttach json.RawMessage        `json:"policy_decision_at_attach,omitempty"`
	PolicyEntriesOrphaned  map[string]interface{} `json:"policy_entries_orphaned,omitempty"`

	// LLM family operator-actionable enrichment.
	//   * EstimatedVia: tiktoken / heuristic / none — pre_call,
	//     post_call, embeddings.
	//   * ProviderMetadata: rate-limit headers + request id +
	//     processing-ms — post_call, embeddings.
	//   * PolicyDecisionPre: shared block on pre_call when the
	//     pre-call check decision is non-allow.
	//   * PolicyDecisionPost: shared block on post_call /
	//     embeddings when the cumulative usage crossed a threshold
	//     the pre-call check didn't catch.
	//   * OutputDimensions: {count, dimension} on embeddings.
	//   * RetryAttempt + Terminal: llm_error retry-chain context.
	EstimatedVia       string                 `json:"estimated_via,omitempty"`
	ProviderMetadata   map[string]interface{} `json:"provider_metadata,omitempty"`
	PolicyDecisionPre  json.RawMessage        `json:"policy_decision_pre,omitempty"`
	PolicyDecisionPost json.RawMessage        `json:"policy_decision_post,omitempty"`
	OutputDimensions   map[string]int         `json:"output_dimensions,omitempty"`
	RetryAttempt       *int                   `json:"retry_attempt,omitempty"`
	Terminal           *bool                  `json:"terminal,omitempty"`

	// DirectiveSessionIDs is for ingestion only: the other sessions whose
	// pending directive the client asked for with this event. It is
	// declared here because ingestion refuses case variants of exactly
	// this struct's field names; the worker reads it nowhere and
	// BuildEventExtra never projects it, so it is not stored.
	DirectiveSessionIDs []string `json:"directive_session_ids,omitempty"`

	// StreamSeq and FinalDelivery are set by the consumer from the
	// JetStream metadata of each delivery, never from the wire.
	// StreamSeq is the event's position in the stream, the order in
	// which ingestion accepted the events; the session processor
	// compares the sequences of a session's start and end to tell a
	// re-attachment from an end that overtook its own start. It is
	// zero when the metadata is unavailable, and the ordering rules
	// then stand down. FinalDelivery is true on the last delivery the
	// retry budget allows; the processor must settle the event then
	// instead of asking for another retry.
	StreamSeq     uint64 `json:"-"`
	FinalDelivery bool   `json:"-"`
}

// SubagentMessageBody is the framework-supplied body of a single
// cross-agent message — verbatim JSON bytes the worker preserves
// without normalising (Rule 20). The actual shape varies
// by framework:
//
//   - CrewAI “Agent.execute_task“ — string (task description) or
//     structured object (when the user populates “expected_output“
//     with a JSON shape).
//   - LangGraph node — dict (the inbound or outbound graph state).
//   - Claude Code Task plugin — string (the Task tool “prompt“
//     argument).
//
// Aliased to “json.RawMessage“ rather than declared as a richer
// discriminated union because no consumer in the worker / API /
// dashboard chain actually switches on the body shape — the
// dashboard's MESSAGES sub-section renders whatever decodes from
// the JSON. Adding a discriminator wrapper would be maintenance
// without value. The named type makes the polymorphism explicit
// at the EventPayload field signature so readers don't conflate
// it with the structured “Streaming“ / “Error“ / “Arguments“
// fields that happen to share the same underlying type.
type SubagentMessageBody = json.RawMessage

// SubagentMessage is the wire envelope for a single cross-agent
// message body captured at a sub-agent session boundary.
//
// On a sub-agent “session_start“ event the sensor or plugin
// stamps “IncomingMessage“ with the parent's input to the child.
// On the matching “session_end“ event “OutgoingMessage“ carries
// the child's response back to the parent. capture_prompts gates
// emission at the sensor / plugin boundary, so capture-off events
// land on the wire with both fields nil and the worker has nothing
// to project.
//
// Two routing shapes:
//
//   - **Inline** (body ≤ 8 KiB) — “Body“ + “CapturedAt“
//     populated. The body lands in events.payload via
//     BuildEventExtra; HasContent stays false on the event row.
//
//   - **Overflow** (body > 8 KiB and ≤ 2 MiB) — “HasContent“
//     true, “ContentBytes“ set to the body size in bytes,
//     “CapturedAt“ populated, “Body“ empty. The full body
//     rides on the event payload's separate “content“ field
//     (PromptContent shape with “provider="flightdeck-subagent"“)
//     and lands in event_content via the existing
//     InsertEventContent path; the dashboard fetches it via
//     “GET /v1/events/{id}/content“. The stub here lets the
//     dashboard render a size-aware "load full message" affordance
//     without an extra round-trip.
//
//   - Bodies above 2 MiB are dropped at the sensor / plugin with
//     a WARN log; the worker never sees them.
//
// See SubagentMessageBody for the rationale behind the polymorphic
// body type. CapturedAt is the ISO 8601 / RFC 3339 timestamp the
// sensor / plugin stamped at capture time. Kept as a string on the
// wire (rather than “time.Time“) so a clock-skewed agent can
// still produce a parseable payload — the dashboard renders it as
// a relative offset from the event row's occurred_at and doesn't
// need timezone-rich semantics.
type SubagentMessage struct {
	Body         SubagentMessageBody `json:"body,omitempty"`
	CapturedAt   string              `json:"captured_at"`
	HasContent   bool                `json:"has_content,omitempty"`
	ContentBytes *int64              `json:"content_bytes,omitempty"`
}

// ErrRetryLater is returned by the processor when an event cannot be
// settled yet because state another goroutine, or another worker
// replica, is still writing has not landed: a session_end whose
// session_start is in flight, an event carrying content whose session
// has no capture posture yet, an event with content to withhold whose
// session's row cannot say yet whether it came over OTLP, a late call of
// an assembled OpenTelemetry session whose re-attaching session_start is
// in flight, or a late call of a client with two sources whose session's end is
// not stored yet.
// The consumer NAKs the message with a delay instead of logging a
// processing error, and the message comes back on its next delivery.
// The processor never returns it on the final delivery (FinalDelivery):
// it takes its fallback then, so waiting never ends a message.
var ErrRetryLater = errors.New("consumer: retry later")

// deliveryOutcome is the worker's answer to NATS for a processed message.
type deliveryOutcome int

const (
	outcomeAck   deliveryOutcome = iota // processed; acknowledge
	outcomeRetry                        // redeliver after the returned delay
	outcomeTerm                         // budget spent; terminate and count the loss
)

// decideDelivery maps the processor's result and the delivery number to
// the message's fate. A nil result is acknowledged. A retry request and
// a failure are treated alike: redelivered after retryDelay(deliveries)
// while the budget lasts, terminated on the final delivery, since NATS
// would not redeliver and a delayed NAK would only hold an ack-pending
// slot for the length of the delay.
func decideDelivery(procErr error, deliveries uint64) (deliveryOutcome, time.Duration) {
	if procErr == nil {
		return outcomeAck, 0
	}
	if deliveries >= maxDeliver {
		return outcomeTerm, 0
	}
	return outcomeRetry, retryDelay(deliveries)
}

// deliveryNumber is how many times NATS has delivered the message. The
// metadata is missing only for a message that did not come through
// JetStream, which this consumer never receives; such a message counts
// as a final delivery so nothing can retry forever.
func deliveryNumber(meta *nats.MsgMetadata, err error) uint64 {
	if err != nil || meta == nil {
		return maxDeliver
	}
	return meta.NumDelivered
}

// retryDelay is how long a message waits before its next delivery:
// retryDelayBase times the number of deliveries so far, so the gaps
// grow with the budget already spent.
func retryDelay(deliveries uint64) time.Duration {
	if deliveries < 1 {
		deliveries = 1
	}
	return retryDelayBase * time.Duration(deliveries)
}

// Processor processes a single event payload. StreamReady is called once
// the stream exists, with its current last sequence, before any event is
// processed.
type Processor interface {
	Process(ctx context.Context, event EventPayload) error
	StreamReady(ctx context.Context, lastSeq uint64) error
}

// Consumer subscribes to NATS JetStream and hands events to a Processor
// on a pool of lanes: one goroutine per lane, a session's events always
// on the same lane, so each session's events are processed in order.
type Consumer struct {
	nc        *nats.Conn
	poolSize  int
	processor Processor
	// Test seams; zero values mean the defaults.
	processTimeout    time.Duration
	keepaliveInterval time.Duration
	inProgress        func(*nats.Msg) error
	term              func(*nats.Msg) error
}

// New creates a Consumer.
func New(nc *nats.Conn, poolSize int, processor Processor) *Consumer {
	return &Consumer{nc: nc, poolSize: poolSize, processor: processor}
}

// Start begins consuming messages. Blocks until ctx is cancelled.
func (c *Consumer) Start(ctx context.Context) error {
	js, err := c.nc.JetStream()
	if err != nil {
		return fmt.Errorf("jetstream context: %w", err)
	}

	// Ingestion owns the stream and its settings; the worker only
	// waits for it to exist.
	info, err := waitForStream(ctx, js, streamWaitInterval)
	if err != nil {
		if ctx.Err() != nil {
			return nil
		}
		return err
	}

	if !c.clearStaleSequences(ctx, info.State.LastSeq) {
		return nil
	}

	delivered, existed, err := ensureConsumer(js)
	if err != nil {
		return err
	}
	if removed := removedUndelivered(existed, delivered, info.State.FirstSeq); removed > 0 {
		slog.Warn("events were removed from the stream by its age or size limit before the workers were delivered them",
			"stream", streamName, "consumer", durableName, "removed", removed,
			"last_delivered_seq", delivered, "stream_first_seq", info.State.FirstSeq)
	}
	sub, err := js.PullSubscribe(subjectAll, durableName, nats.Bind(streamName, durableName))
	if err != nil {
		return fmt.Errorf("pull subscribe: %w", err)
	}

	return c.run(ctx, func() ([]*nats.Msg, error) {
		return sub.Fetch(fetchBatch, nats.MaxWait(nats.DefaultTimeout))
	})
}

// clearStaleSequences runs the processor's start-up clearing of stale
// session sequences and reports whether the consumer goes on to
// consume. The clearing is a safety net for a recreated stream, not a
// precondition for consuming: a failure is logged and consumption goes
// ahead, since a pool that never subscribes would look healthy while
// nothing is processed. A clearing that fails because ctx ended is the
// stop cutting it short, not an error: it is logged at debug level and
// the consumer stops there, as it does when the stop comes while it
// waits for the stream.
func (c *Consumer) clearStaleSequences(ctx context.Context, lastSeq uint64) bool {
	err := c.processor.StreamReady(ctx, lastSeq)
	if err == nil {
		return true
	}
	if ctx.Err() != nil {
		slog.Debug("clearing stale session sequences stopped by the shutdown",
			"stream", streamName, "err", err)
		return false
	}
	slog.Error("clearing stale session sequences failed",
		"stream", streamName, "err", err)
	return true
}

// streamWaitInterval is how often a worker that started before
// the stream exists looks for it again. Ingestion creates the stream
// as it starts, which takes seconds, so two seconds finds it soon
// after without a busy loop against NATS.
const streamWaitInterval = 2 * time.Second

// streamWaitLogEvery is how many looks pass between two log lines
// while the worker waits for the stream: one line a minute at the
// default interval, so a stack whose ingestion never starts says so
// without flooding the log.
const streamWaitLogEvery = 30

// streamWaitWarnAfter is how long the worker waits for the stream
// before its waiting lines go from INFO to WARN. Ingestion creates the
// stream within seconds of starting, and even a cold `go run` start in
// CI takes under two minutes; ten minutes without a stream means
// ingestion is down or cannot create it, which an operator should see.
const streamWaitWarnAfter = 10 * time.Minute

// streamWaitLevel is the level of a waiting line after waiting for so
// long.
func streamWaitLevel(waited time.Duration) slog.Level {
	if waited >= streamWaitWarnAfter {
		return slog.LevelWarn
	}
	return slog.LevelInfo
}

// streamInfoer is the part of nats.JetStreamContext waitForStream uses.
type streamInfoer interface {
	StreamInfo(stream string, opts ...nats.JSOpt) (*nats.StreamInfo, error)
}

// waitForStream returns the stream's info once the stream exists,
// looking again every interval while it does not. Ingestion creates
// the stream and owns its settings, and the workers can start first.
// Any error other than a missing stream is returned at once, as is
// ctx's error when ctx ends first.
func waitForStream(ctx context.Context, js streamInfoer, interval time.Duration) (*nats.StreamInfo, error) {
	start := time.Now()
	for looks := 0; ; looks++ {
		info, err := js.StreamInfo(streamName)
		if err == nil {
			return info, nil
		}
		if !errors.Is(err, nats.ErrStreamNotFound) {
			return nil, fmt.Errorf("stream info %s: %w", streamName, err)
		}
		if looks%streamWaitLogEvery == 0 {
			waited := time.Since(start)
			slog.Log(ctx, streamWaitLevel(waited), "waiting for ingestion to create the stream",
				"stream", streamName, "waited", waited.Round(time.Second))
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(interval):
		}
	}
}

// removedUndelivered is how many messages the stream's limits removed
// before the consumer was delivered them: the sequences between the
// last one the consumer was delivered and the stream's first. It is
// zero for a consumer created at this start, which has been delivered
// nothing and starts at the stream's first message.
func removedUndelivered(consumerExisted bool, lastDelivered, firstSeq uint64) uint64 {
	if !consumerExisted || firstSeq <= lastDelivered+1 {
		return 0
	}
	return firstSeq - lastDelivered - 1
}

// ensureConsumer creates the durable consumer with the settings the
// lanes rely on, or brings an existing one to them. A subscription that
// asked for them would be refused for a consumer created with others
// (one an older worker created), so the consumer is reconciled first
// and the subscription binds to it. It returns the stream sequence of
// the last message an existing consumer was delivered, and whether the
// consumer existed.
func ensureConsumer(js nats.JetStreamContext) (uint64, bool, error) {
	info, err := js.ConsumerInfo(streamName, durableName)
	if errors.Is(err, nats.ErrConsumerNotFound) {
		_, err = js.AddConsumer(streamName, &nats.ConsumerConfig{
			Durable:       durableName,
			FilterSubject: subjectAll,
			AckPolicy:     nats.AckExplicitPolicy,
			MaxDeliver:    maxDeliver,
			AckWait:       ackWait,
			MaxAckPending: maxAckPending,
		})
		if err != nil {
			return 0, false, fmt.Errorf("add consumer %s: %w", durableName, err)
		}
		return 0, false, nil
	}
	if err != nil {
		return 0, false, fmt.Errorf("consumer info %s: %w", durableName, err)
	}
	delivered := info.Delivered.Stream
	cfg := info.Config
	if cfg.MaxDeliver == maxDeliver && cfg.AckWait == ackWait && cfg.MaxAckPending == maxAckPending {
		return delivered, true, nil
	}
	cfg.MaxDeliver = maxDeliver
	cfg.AckWait = ackWait
	cfg.MaxAckPending = maxAckPending
	if _, err := js.UpdateConsumer(streamName, &cfg); err != nil {
		return 0, false, fmt.Errorf("update consumer %s: %w", durableName, err)
	}
	slog.Info("consumer settings updated", "consumer", durableName,
		"ack_wait", ackWait, "max_ack_pending", maxAckPending)
	return delivered, true, nil
}

// run processes fetched messages until ctx is cancelled: fetch is
// called by one goroutine, and each message goes to its session's lane,
// whose goroutine processes it after the session's earlier messages.
func (c *Consumer) run(ctx context.Context, fetch func() ([]*nats.Msg, error)) error {
	lanes := make([]*lane, c.poolSize)
	var wg sync.WaitGroup
	for i := range lanes {
		lanes[i] = newLane()
		wg.Add(1)
		go func(id int, l *lane) {
			defer wg.Done()
			for {
				e, ok := l.next()
				if !ok {
					return
				}
				// A message left in the lane at shutdown is not
				// started: unacknowledged and untouched, it is
				// redelivered when the ack wait expires. The message a
				// lane is processing when the shutdown begins is
				// finished, under its own deadline, and acknowledged:
				// processing is several statements (the session's
				// counters, then the event row), and one interrupted
				// between them would be redelivered and counted again.
				if ctx.Err() == nil {
					pctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), c.processDeadline())
					c.handle(pctx, e.msg, e.event, id)
					cancel()
				}
				l.finish()
			}
		}(i, lanes[i])
	}
	keepaliveDone := make(chan struct{})
	go func() {
		defer close(keepaliveDone)
		c.keepalive(ctx, lanes)
	}()

	c.dispatch(ctx, fetch, lanes)
	for _, l := range lanes {
		l.close()
	}
	wg.Wait()
	<-keepaliveDone
	return nil
}

// fetchBatch is how many messages one fetch asks for. A fetch returns
// what is available at once (no_wait), so a larger batch costs nothing
// when the stream is quiet and saves round trips under load.
const fetchBatch = 64

// fetchErrorBackoff is the pause after a fetch fails for a reason other
// than an empty stream (a disconnect), so a persistent failure logs once
// a second rather than in a tight loop.
const fetchErrorBackoff = time.Second

// dispatch fetches messages and hands each to its session's lane until
// ctx is cancelled. A message that does not decode, or whose session_id
// is not a canonical UUID, is terminated here and never takes a lane.
func (c *Consumer) dispatch(ctx context.Context, fetch func() ([]*nats.Msg, error), lanes []*lane) {
	for {
		if ctx.Err() != nil {
			return
		}
		msgs, err := fetch()
		if err != nil {
			// errors.Is unwraps wrapped sentinels;
			// direct `==` would miss a future caller that wraps the
			// error to add context.
			if errors.Is(err, nats.ErrTimeout) || errors.Is(err, context.Canceled) {
				continue
			}
			slog.Error("fetch error", "err", err)
			select {
			case <-ctx.Done():
				return
			case <-time.After(fetchErrorBackoff):
			}
			continue
		}
		now := time.Now()
		for _, msg := range msgs {
			var event EventPayload
			if err := json.Unmarshal(msg.Data, &event); err != nil {
				metrics.IncrDropped(metrics.ReasonUnmarshalError)
				slog.Error("unmarshal error", "err", logcap.Err(err))
				c.terminate(msg)
				continue
			}
			if !validSessionID(event.SessionID) {
				c.dropInvalidSessionID(msg, event)
				continue
			}
			lanes[laneFor(event.SessionID, len(lanes))].push(&laneEntry{msg: msg, event: event, since: now})
		}
	}
}

// handle processes one message on lane id and answers NATS for it. The
// event's session_id passed validSessionID in dispatch, so its log lines
// carry it as is; every other payload string they carry is capped.
func (c *Consumer) handle(ctx context.Context, msg *nats.Msg, event EventPayload, id int) {
	// Delivery metadata: the stream position orders a session's
	// events and the delivery count tells the processor when the
	// retry budget is spent. Both are missing only for a message
	// that did not come through JetStream, which this consumer
	// never receives; treat that as a final delivery so nothing
	// can retry forever.
	meta, mErr := msg.Metadata()
	deliveries := deliveryNumber(meta, mErr)
	if mErr == nil {
		event.StreamSeq = meta.Sequence.Stream
	}
	event.FinalDelivery = deliveries >= maxDeliver

	// Process inside a recover barrier: a panic on one hostile
	// or malformed message (a message on the bus is an
	// untrusted trust boundary) must not crash the whole
	// worker pool -- an unrecovered panic in any goroutine is
	// process-fatal in Go. On panic we log, convert to an
	// error, and Nak the single message so the loop continues.
	procErr := func() (err error) {
		defer func() {
			if r := recover(); r != nil {
				metrics.IncrDropped(metrics.ReasonProcessPanic)
				slog.Error("recovered panic processing message",
					"worker", id, "event_type", logcap.EventType(event.EventType),
					"session_id", event.SessionID, "panic", logcap.Value(r))
				err = fmt.Errorf("panic: %v", r)
			}
		}()
		return c.processor.Process(ctx, event)
	}()
	outcome, delay := decideDelivery(procErr, deliveries)
	retryRequested := errors.Is(procErr, ErrRetryLater)
	if procErr != nil && !retryRequested {
		slog.Error("process error",
			"worker", id, "event_type", logcap.EventType(event.EventType),
			"session_id", event.SessionID, "err", logcap.Err(procErr))
	}
	switch outcome {
	case outcomeRetry:
		if retryRequested {
			// Expected while the row this event needs has not
			// been written yet (the event reached the worker
			// before its session_start); not a processing error.
			slog.Info("event redelivery scheduled",
				"worker", id, "event_type", logcap.EventType(event.EventType),
				"session_id", event.SessionID,
				"delivery", deliveries, "delay", delay)
		}
		// A delayed NAK gives a transient database error time
		// to clear where an immediate one spends the budget in
		// milliseconds; a NAK that fails to reach the server is
		// recovered by the consumer's ack wait: the message is
		// redelivered once it expires, only later.
		_ = msg.NakWithDelay(delay)
	case outcomeTerm:
		// No budget left: NATS would not redeliver, and a
		// delayed NAK would only hold an ack-pending slot for
		// the length of the delay. Count the message as
		// retries-exhausted, distinct from per-attempt errors,
		// and terminate it; a Term that fails to reach the
		// server leaves it ack-pending until the ack wait
		// expires, with nothing redelivered either way.
		metrics.IncrDropped(metrics.ReasonMaxRetriesExhausted)
		if retryRequested {
			slog.Warn("retry requested on the final delivery; dropping",
				"worker", id, "event_type", logcap.EventType(event.EventType),
				"session_id", event.SessionID)
		}
		c.terminate(msg)
	default:
		_ = msg.Ack()
	}
}
