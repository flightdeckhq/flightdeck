package handlers

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/auth"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/directive"
	inats "github.com/flightdeckhq/flightdeck/ingestion/internal/nats"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/pgtext"
)

const maxRequestBodyBytes = 1 << 20 // 1MB

// Timestamp bounds. An event whose “timestamp“ falls outside
// this window is rejected at the wire boundary with 400. Motivation:
// a sensor whose clock drifts (backwards) can backdate a session so
// the reconciler instantly marks it lost; a sensor whose clock drifts
// (forwards) can freeze a session in active forever because
// “last_seen_at > NOW()“ trips no staleness condition. Both would
// otherwise be silent in prod.
//
// Bounds are deliberately generous:
//
//	maxClockSkewPast  — 48h: covers retry-after-long-outage scenarios,
//	                    batch replay, and the E2E ``aged-closed``
//	                    fixture (28h old) that lives outside the
//	                    swimlane window by design. Anything older is
//	                    almost certainly a clock bug rather than a
//	                    legitimate backlog.
//	maxClockSkewFuture — 5m: tight enough to catch a forward-drifting
//	                      clock, loose enough to absorb ordinary NTP
//	                      jitter on a fleet of machines that are not
//	                      tightly synchronised.
const (
	maxClockSkewPast   = 48 * time.Hour
	maxClockSkewFuture = 5 * time.Minute
)

// Agent-type / client-type vocabulary lock, enforced at the wire
// boundary so a non-conforming third-party emitter gets a 400 instead
// of polluting the database. The Python sensor and Claude Code plugin
// emit these values already; the schema's CHECK constraints enforce
// them at the storage layer -- this middleware rejection produces a
// cleaner error message than a Postgres constraint violation surfaced
// through the NATS worker path.
var validAgentTypes = map[string]bool{
	"coding":     true,
	"production": true,
}

// registryClientTypes is the client type registry (contracts/client_types.json,
// pinned by a parity test), in its order: every client_type an event may
// carry.
var registryClientTypes = []string{
	"claude_code",
	"flightdeck_sensor",
	"claude_agent_sdk",
	"codex",
	"copilot",
	"opencode",
	"gemini_cli",
	"cursor",
	"otlp",
}

// validClientTypes is registryClientTypes as a set, for lookups.
var validClientTypes = func() map[string]bool {
	m := make(map[string]bool, len(registryClientTypes))
	for _, c := range registryClientTypes {
		m[c] = true
	}
	return m
}()

// maxAgentRoleLen caps the length of the optional sub-agent “agent_role“
// field on the wire. CrewAI “Agent.role“ labels and LangGraph node
// names are typically a few words (10-40 chars) — 256 is a generous
// ceiling that admits every realistic role string while blocking the
// abuse case where a misbehaving emitter dumps an unbounded blob into
// the column. The chosen value matches the design-doc reasonable-
// length boundary the validation contract was specified against.
const maxAgentRoleLen = 256

// maxDirectiveSessionIDs caps directive_session_ids: what one directive
// lookup covers besides the event's own session.
const maxDirectiveSessionIDs = directive.MaxLookupSessions - 1

// featureChildDirectives says this server honours directive_session_ids:
// it answers an event with the oldest directive pending for the event's
// session or any session the event lists.
const featureChildDirectives = "child_directives"

// serverFeatures is the features list of every POST /v1/events response:
// what this server does that a client must not assume of every server.
var serverFeatures = []string{featureChildDirectives}

// Bounds on the Claude Code plugin's tool-event and session-end fields.
// tool_use_id and the mcp_server name / source are identity strings and
// share agent_role's 256-character cap; end_reason is one of Claude
// Code's short exit-reason words (clear, resume, logout,
// prompt_input_exit, other), for which 64 characters is generous. The
// value sets stay open pass-throughs; only the shapes and sizes are
// enforced here.
const (
	maxToolUseIDLen      = 256
	maxMCPServerFieldLen = 256
	maxEndReasonLen      = 64
	// permission_mode on mcp_policy_user_remembered is one of Claude
	// Code's permission-mode words (default, plan, acceptEdits, auto,
	// dontAsk, bypassPermissions); 64 characters is generous.
	maxPermissionModeLen = 64
)

// session_signal bounds. The signal name is an open vocabulary checked
// for form only; signal_data is metadata, plus the sanitised tool input
// on the two permission signals and on skill_command_requested, so a few
// dozen short scalar fields are plenty: Claude Code's richest hook input
// today (PostModelSwitch) has nine.
var signalNameRegex = regexp.MustCompile(`^[a-z][a-z0-9_]{0,63}$`)

const (
	maxSignalDataKeys     = 32
	maxSignalDataValueLen = 256
)

// maxTurnIDLen caps turn_id. The ids clients have for a turn are a UUID
// (36 characters) or a trace id (32); 128 leaves room for an
// application's own request id without admitting a blob.
const maxTurnIDLen = 128

// turnIDRegex is a turn_id's form: printable ASCII with no space. An
// opaque id needs nothing else, and running text does not pass.
var turnIDRegex = regexp.MustCompile(fmt.Sprintf(`^[!-~]{1,%d}$`, maxTurnIDLen))

// uuidRegex matches the canonical 8-4-4-4-12 hex form. Any version
// (v1/v4/v5) and any variant bits are accepted -- the identity
// derivation produces v5 UUIDs and legacy session_ids may be v4, but
// the schema's UUID column rejects malformed values regardless. We
// match both here so the ingestion API returns 400 with a meaningful
// message instead of letting a malformed UUID propagate to the worker
// and FK-violate at INSERT time.
var uuidRegex = regexp.MustCompile(
	`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`,
)

// Session-state admission (closed vs lost vs stale) is enforced on the
// worker side by processor.handleSessionGuard (revive-on-event,
// lazy-create). The ingestion handler intentionally stays
// state-unaware: admitting every event lets a live sensor recover
// from a stale server-side view without the ingestion and worker
// having to share a session-state cache.

// TokenValidator resolves bearer tokens to an access_tokens row. The
// resolved (id, name) are injected into the NATS payload for
// session_start events so the worker's UpsertSession can persist them
// onto the new session row.
type TokenValidator interface {
	Validate(ctx context.Context, rawToken string) (auth.ValidationResult, error)
}

// EventPublisher publishes event payloads to the message queue and
// reports the stream sequence the message was stored at (0 when the
// publish was given up on).
type EventPublisher interface {
	Publish(subject string, data []byte) (uint64, error)
}

// DirectiveLookup takes the oldest directive pending for the sessions an
// event asks for: its own, sessionIDs[0], and those it lists in
// directive_session_ids. LookupPendingForRun takes the oldest one pending
// for a session or any of its sub-agents that is not closed.
type DirectiveLookup interface {
	LookupPending(ctx context.Context, sessionIDs []string) (*DirectiveResponse, error)
	LookupPendingForRun(ctx context.Context, sessionID string) (*DirectiveResponse, error)
}

// SessionAttacher reports whether a session_start event is attaching
// to a pre-existing session row, and (for terminal rows) revives the
// row synchronously so the sensor's next event lands on state=active.
// RecordStart then stamps the published session_start's stream
// sequence on the row, so the worker treats a previous run's
// session_end that is still queued as superseded instead of closing
// the re-attached run. eventID is the session_start's own id: a start
// resent with the same id is attached and stamped once, and its copies
// get the first copy's answer. See ingestion/internal/session/store.go.
type SessionAttacher interface {
	Attach(ctx context.Context, sessionID, eventID string) (attached bool, priorState string, err error)
	RecordStart(ctx context.Context, sessionID, eventID string, seq uint64) error
}

// DirectiveResponse represents the directive payload returned in the response envelope.
//
// SessionID is the session the directive was addressed to, which is not
// the event's when the event asked for other sessions' directives.
//
// Payload is a JSONB blob carrying action-specific data -- for action="custom"
// it contains directive_name / fingerprint / parameters which the sensor's
// DirectivePayloadSchema validates before dispatching to the registered
// handler. It must be projected through from directive.Directive in the
// adapter; dropping it leaves the sensor with an empty payload and a
// Pydantic validation error on every custom directive.
type DirectiveResponse struct {
	ID            string           `json:"id"`
	SessionID     string           `json:"session_id"`
	Action        string           `json:"action"`
	Reason        string           `json:"reason"`
	DegradeTo     *string          `json:"degrade_to,omitempty"`
	GracePeriodMs int              `json:"grace_period_ms"`
	Payload       *json.RawMessage `json:"payload,omitempty" swaggertype:"object"`
}

// EventResponse is the response envelope for POST /v1/events.
//
// Attached surfaces the backend-attachment decision to the sensor.
// It is set exclusively on session_start responses (non-session_start
// event types always return Attached=false). When true, the sensor's
// Session._post_event logs a single INFO line so operators can trace
// which agent executions reused a prior session_id.
//
// Features is serverFeatures, on every response.
type EventResponse struct {
	Status    string             `json:"status"`
	Directive *DirectiveResponse `json:"directive,omitempty"`
	Attached  bool               `json:"attached"`
	Features  []string           `json:"features"`
}

// EventRequest documents the POST /v1/events body: one event as a JSON
// object, validated field by field at the boundary. It exists for the
// API docs, where a named type makes the body application/json only.
type EventRequest map[string]any

// EventsHandler handles POST /v1/events.
//
// @Summary      Submit agent event
// @Description  Validates bearer token, publishes event to NATS, returns directive envelope. On session_start events, also reports whether the session was attached to a pre-existing row. An event may list up to 16 other session ids in directive_session_ids; the response then carries the oldest directive pending for the event's own session or any of them, and directive.session_id names the one it is for. features lists what this server supports: child_directives means it honours directive_session_ids. An event may name the turn of its run it belongs to in turn_id, a string of 1 to 128 printable ASCII characters without spaces.
// @Tags         events
// @Accept       json
// @Produce      json
// @Param        Authorization  header    string  true  "Bearer token"
// @Param        event          body      EventRequest  true  "Event payload"
// @Success      200  {object}  EventResponse
// @Failure      400  {object}  ErrorResponse
// @Failure      401  {object}  ErrorResponse
// @Failure      429  {object}  ErrorResponse
// @Failure      500  {object}  ErrorResponse
// @Router       /v1/events [post]
func EventsHandler(
	validator TokenValidator,
	publisher EventPublisher,
	dirStore DirectiveLookup,
	sessAttacher SessionAttacher,
	limiter *RateLimiter,
) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		ctx := r.Context()

		// Auth. Error string aligned with the
		// api-side wording in api/internal/auth/token.go for
		// operator-clarity parity.
		token := extractBearerToken(r)
		if token == "" {
			writeError(w, http.StatusUnauthorized, "missing bearer token")
			return
		}
		result, err := validator.Validate(ctx, token)
		if err != nil {
			if cancelledByClient(w, r, err) {
				return
			}
			slog.Error("token validation error", "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}
		if !result.Valid {
			reason := result.Reason
			if reason == "" {
				reason = "invalid token"
			}
			writeError(w, http.StatusUnauthorized, reason)
			return
		}

		// Rate limit
		if limiter != nil {
			allowed, retryAfter := limiter.Allow(token)
			if !allowed {
				w.Header().Set("Retry-After", fmt.Sprintf("%d", retryAfter))
				writeError(w, http.StatusTooManyRequests, "rate limit exceeded")
				return
			}
		}

		// Parse body
		body, err := io.ReadAll(io.LimitReader(r.Body, maxRequestBodyBytes))
		if err != nil {
			writeError(w, http.StatusBadRequest, "unable to read request body")
			return
		}
		// U+0000 and an unpaired surrogate are valid JSON that Postgres
		// cannot store: the worker would fail the event's write on every
		// redelivery. They are replaced with U+FFFD rather than refused,
		// so the rest of the event (its tokens above all) is kept.
		body = pgtext.JSON(body)

		var payload map[string]any
		if err := json.Unmarshal(body, &payload); err != nil {
			writeError(w, http.StatusBadRequest, "invalid JSON")
			return
		}

		if msg := validateEventPayload(body, payload, time.Now().UTC()); msg != "" {
			writeError(w, http.StatusBadRequest, msg)
			return
		}
		sessionID, _ := payload["session_id"].(string)
		eventType, _ := payload["event_type"].(string)

		// A stream outcome, abort reason or llm_error type outside its
		// vocabulary is stored as the catch-all rather than refused (see
		// normalizeDiagnosticValues), so the event's tokens still count.
		edits := normalizeDiagnosticValues(payload)
		edits = append(edits, dropSelfParent(payload)...)

		// On session_start, attach the resolved token id/name so the
		// worker's UpsertSession can persist them onto the new session
		// row. Subsequent events carry no token fields -- a
		// session belongs to whichever token opened it. The body is
		// rewritten only when this branch or an edit above
		// changed it, to avoid paying the cost on the hot
		// post_call/heartbeat path, and then only the edited fields
		// are re-encoded (see patchJSON).
		if eventType == "session_start" && result.ID != "" {
			edits = append(edits,
				rawEdit{path: []string{"token_id"}, value: result.ID},
				rawEdit{path: []string{"token_name"}, value: result.Name},
			)
		}
		if len(edits) > 0 {
			rebuilt, mErr := patchJSON(body, edits)
			if mErr != nil {
				// A silent fallback would publish the event as it
				// arrived, dropping token_id/token_name (the session
				// row would lose its owning token) or keeping a
				// value outside its vocabulary. The body was just
				// decoded as a JSON object, so patching it cannot
				// fail on valid input. Surface as 500 rather than
				// publishing it.
				slog.Error("patch event payload",
					"session_id", sessionID, "event_type", eventType, "err", mErr,
				)
				http.Error(w, "internal error", http.StatusInternalServerError)
				return
			}
			body = rebuilt
		}

		// Synchronous session-attachment check for session_start.
		// Runs BEFORE NATS publish so that the decision is locked in
		// the moment the ingestion API commits to the response -- a
		// worker that hasn't yet consumed the event cannot change
		// what we already told the sensor. For any non-session_start
		// event type, attached is forced to false: only
		// session_start responses carry attached=true.
		//
		// On DB error we log and fall through with attached=false
		// rather than failing the request: the attach flag is
		// informational, the event payload itself must still flow to
		// the worker.
		attached := false
		// The client-minted event id: a session_start resent with it is
		// attached once, and its copies get the first copy's answer.
		eventID, _ := payload["id"].(string)
		if eventType == "session_start" && sessAttacher != nil {
			att, priorState, err := sessAttacher.Attach(ctx, sessionID, eventID)
			if err != nil {
				slog.Error("session attach lookup failed",
					"session_id", sessionID,
					"err", err,
				)
			} else {
				attached = att
				if att && (priorState == "closed" || priorState == "lost") {
					slog.Info("session revived",
						"session_id", sessionID,
						"prior_state", priorState,
					)
				}
			}
		}

		// Publish to NATS
		subject := inats.SubjectForEventType(eventType)
		seq, err := publisher.Publish(subject, body)
		if err != nil {
			slog.Error("NATS publish error", "subject", subject, "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}

		// A re-attaching session_start records its own stream sequence
		// on the row it attaches to. The worker handles a session's
		// events concurrently, so the previous run's session_end may
		// still be queued; with the start's sequence on the row that
		// end reads as superseded and the re-attached run is never
		// closed by it. Best effort: the worker's own ordering rules
		// still apply if this write fails.
		if attached && seq > 0 && sessAttacher != nil {
			if err := sessAttacher.RecordStart(ctx, sessionID, eventID, seq); err != nil {
				slog.Warn("record session_start sequence failed",
					"session_id", sessionID,
					"seq", seq,
					"err", err,
				)
			}
		}

		// Look up pending directive
		resp := buildResponse(ctx, dirStore, sessionID, listedDirectiveSessions(payload))
		resp["attached"] = attached

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
	}
}

// validateEventPayload applies the POST /v1/events contract to one decoded
// event (Rule 36), payload, and to the body it was decoded from: required
// identity fields, the timestamp's clock-skew window measured from now,
// token and cost fields, each event type's own fields, and every field's
// JSON type. The OTLP receiver validates every event it maps with it,
// so an OTLP event and a posted one meet the same contract. It returns
// the client-facing message, or "" when the event is valid.
func validateEventPayload(body []byte, payload map[string]any, now time.Time) string {
	sessionID, _ := payload["session_id"].(string)
	eventType, _ := payload["event_type"].(string)

	// Every check below reads a field under its exact name, and the
	// worker matches names ignoring case, so a case variant of a field
	// name is refused first (see checkFieldNameCase).
	if msg := checkFieldNameCase(payload, eventType); msg != "" {
		return msg
	}

	// Validate required fields
	if sessionID == "" || eventType == "" {
		return "session_id and event_type are required"
	}

	// Reject non-UUID session_ids at the wire boundary. Otherwise
	// a malformed session_id propagates to the worker and falls
	// over at Postgres's ``::uuid`` cast (SQLSTATE 22P02) with a
	// cryptic redelivery loop. The regex mirrors the agent_id
	// check below; enforcing at the same layer keeps both UUID
	// fields symmetric.
	if !uuidRegex.MatchString(sessionID) {
		return "session_id must be a canonical UUID"
	}

	// Reject events whose ``timestamp`` falls outside the
	// [NOW()-maxClockSkewPast, NOW()+maxClockSkewFuture] window.
	// See the constants' comment above for motivation. Timestamp
	// is RFC 3339; if the field is missing, null or empty we do
	// NOT reject -- the worker's Processor.Process substitutes
	// NOW() and proceeds, so older sensors that pre-date timestamp
	// injection keep working.
	if tsRaw, ok := payload["timestamp"].(string); ok && tsRaw != "" {
		ts, terr := time.Parse(time.RFC3339, tsRaw)
		if terr != nil {
			return "timestamp must be RFC 3339 format"
		}
		// Don't reveal the exact validation window in the
		// client-facing message: strings like "more than 24h in
		// the past" would leak the policy bounds to anyone who
		// could submit an event. Log the precise reason
		// server-side; surface a generic clock-skew error.
		if ts.Before(now.Add(-maxClockSkewPast)) {
			slog.Warn("event timestamp clock-skew (past)",
				"timestamp", tsRaw,
				"now", now.Format(time.RFC3339),
				"max_past", maxClockSkewPast.String(),
				"session_id", sessionID,
			)
			return "timestamp out of allowed clock-skew window; check sensor host clock"
		}
		if ts.After(now.Add(maxClockSkewFuture)) {
			slog.Warn("event timestamp clock-skew (future)",
				"timestamp", tsRaw,
				"now", now.Format(time.RFC3339),
				"max_future", maxClockSkewFuture.String(),
				"session_id", sessionID,
			)
			return "timestamp out of allowed clock-skew window; check sensor host clock"
		}
	}

	// Reject negative token counts. JSON-decoded
	// numbers land as float64 in the map[string]any payload; we
	// inspect only the three fields that carry real LLM usage.
	// Missing values are fine (many events don't carry usage);
	// only an explicit negative trips the reject path.
	for _, key := range []string{"tokens_input", "tokens_output", "tokens_total"} {
		if v, ok := payload[key]; ok && v != nil {
			if n, isNum := v.(float64); isNum && n < 0 {
				return fmt.Sprintf("%s must be >= 0", key)
			}
		}
	}
	if msg := validateTokenCostFields(payload); msg != "" {
		return msg
	}
	if msg := validateStreamingFields(payload, eventType); msg != "" {
		return msg
	}

	// Agent identity validation at the wire boundary.
	// Every event payload must carry a valid agent_id (UUID
	// canonical form), agent_type from the locked vocabulary, and
	// client_type from the client type registry. Rejecting at
	// ingestion means a
	// misbehaving third-party emitter gets an immediate 400 with
	// a specific message rather than writing junk rows that the
	// dashboard then has to defend against.
	agentID, _ := payload["agent_id"].(string)
	agentType, _ := payload["agent_type"].(string)
	clientType, _ := payload["client_type"].(string)
	if agentID == "" {
		return "agent_id is required"
	}
	if !uuidRegex.MatchString(agentID) {
		return "agent_id must be a canonical UUID"
	}
	if !validAgentTypes[agentType] {
		return "agent_type must be one of: coding, production"
	}
	if !validClientTypes[clientType] {
		return "client_type must be one of: " + strings.Join(registryClientTypes, ", ")
	}

	// Sub-agent identity validation. parent_session_id
	// (when present) must be canonical UUID; agent_role
	// (when present) must be a non-empty string within a
	// reasonable length cap. Both fields are optional on every
	// event type; the worker's UpsertSession writes them to
	// sessions.parent_session_id / sessions.agent_role on
	// session_start, and BuildEventExtra projects them inline
	// into events.payload on every event type so the dashboard
	// reads them without a sessions-table join.
	//
	// The 256-char agent_role cap matches the design-doc
	// reasonable-length boundary. CrewAI Agent.role labels and
	// LangGraph node names are typically a few words; we cap
	// well above the typical case so a misbehaving emitter
	// can't dump unbounded blobs into the column.
	if rawParent, ok := payload["parent_session_id"]; ok && rawParent != nil {
		parentID, isStr := rawParent.(string)
		if !isStr {
			return "parent_session_id must be a string when present"
		}
		if parentID != "" && !uuidRegex.MatchString(parentID) {
			return "parent_session_id must be a canonical UUID"
		}
	}
	if msg := validateDirectiveSessionIDs(payload); msg != "" {
		return msg
	}
	if msg := validateTurnID(payload); msg != "" {
		return msg
	}
	if rawRole, ok := payload["agent_role"]; ok && rawRole != nil {
		role, isStr := rawRole.(string)
		if !isStr {
			return "agent_role must be a string when present"
		}
		if len(role) > maxAgentRoleLen {
			return fmt.Sprintf(
				"agent_role exceeds %d-character limit",
				maxAgentRoleLen,
			)
		}
	}

	// MCP Protection Policy event payload validation.
	// Reject the three new event types at the wire boundary
	// (Rule 36) when their required fields are missing rather
	// than letting the worker's pgx insert succeed with a
	// malformed payload that the dashboard then has to defend
	// against.
	switch eventType {
	case "policy_warn", "policy_degrade", "policy_block":
		// The shared policy_decision block is required on every
		// token-budget policy event. No compatibility fallback:
		// sensor + plugin + ingestion + workers ship together.
		if msg := validateTokenBudgetPolicyPayload(payload, eventType); msg != "" {
			return msg
		}
	case "policy_mcp_warn", "policy_mcp_block":
		if msg := validateMCPPolicyDecisionPayload(payload, eventType); msg != "" {
			return msg
		}
	case "mcp_server_name_changed":
		if msg := validateMCPServerNameChangedPayload(payload); msg != "" {
			return msg
		}
	case "mcp_policy_user_remembered":
		if msg := validateMCPPolicyUserRememberedPayload(payload); msg != "" {
			return msg
		}
	case "session_signal":
		if msg := validateSessionSignalPayload(payload); msg != "" {
			return msg
		}
	case "mcp_server_attached":
		if msg := validateMCPServerAttachedPayload(payload); msg != "" {
			return msg
		}
	case "session_start":
		// Require sensor_version on every session_start so the
		// dashboard's "did this run under the buggy build" triage
		// workflow always has the field to read. No compatibility
		// fallback for emitters that omit it.
		if msg := validateSessionStartPayload(payload); msg != "" {
			return msg
		}
	case "session_end":
		// close_reason is optional from the sensor (worker fills
		// the orphan-detector + sigkill paths). When present,
		// validate against the enum so a malformed value can't
		// poison dashboard renderers downstream.
		if msg := validateSessionEndPayload(payload); msg != "" {
			return msg
		}
	case "tool_call", "mcp_tool_call":
		// The Claude Code plugin's tool_use_id and mcp_server are
		// optional; when present they must have the documented
		// shape so the worker's projection and the dashboard never
		// meet a number or an array where an id or an object is
		// expected.
		if msg := validateToolCallPayload(payload, eventType); msg != "" {
			return msg
		}
	case "pre_call":
		if msg := validatePreCallPayload(payload); msg != "" {
			return msg
		}
	case "post_call":
		if msg := validatePostCallPayload(payload); msg != "" {
			return msg
		}
	case "embeddings":
		if msg := validateEmbeddingsPayload(payload); msg != "" {
			return msg
		}
	case "llm_error":
		if msg := validateLLMErrorPayload(payload); msg != "" {
			return msg
		}
	}

	// Last, so that a field with a rule of its own above answers with
	// that rule's message.
	return checkFieldTypes(body)
}

// rawEdit sets the value at a path in an event's JSON body: a top-level
// field (one key), or a field of a top-level object (two keys).
type rawEdit struct {
	path  []string
	value any
}

// patchJSON applies edits to a JSON object body and returns the new
// body. Only the objects on an edit's path are decoded, and into
// json.RawMessage values, so every value it does not edit is kept, number
// literals included. Decoding the event into Go values and encoding it
// back would round every number through float64, captured content
// included (an id of 19 digits, a decimal of 20), and the worker stores
// content as it receives it.
//
// The bytes still change where the value does not: Go's encoder writes
// <, > and & in every string as \u003c, \u003e and \u0026, and U+2028
// and U+2029 as \u2028 and \u2029; it drops insignificant whitespace;
// and it re-encodes the keys of the top level and of each edited object
// in sorted order, so a key repeated there keeps only its last value,
// the one validation read.
func patchJSON(body []byte, edits []rawEdit) ([]byte, error) {
	var top map[string]json.RawMessage
	if err := json.Unmarshal(body, &top); err != nil {
		return nil, fmt.Errorf("decode event body: %w", err)
	}
	nested := map[string]map[string]json.RawMessage{}
	for _, e := range edits {
		raw, err := json.Marshal(e.value)
		if err != nil {
			return nil, fmt.Errorf("encode %v: %w", e.path, err)
		}
		switch len(e.path) {
		case 1:
			top[e.path[0]] = raw
		case 2:
			obj, ok := nested[e.path[0]]
			if !ok {
				if err := json.Unmarshal(top[e.path[0]], &obj); err != nil || obj == nil {
					return nil, fmt.Errorf("%s is not an object: %v", e.path[0], err)
				}
				nested[e.path[0]] = obj
			}
			obj[e.path[1]] = raw
		default:
			return nil, fmt.Errorf("unsupported path %v", e.path)
		}
	}
	for key, obj := range nested {
		raw, err := json.Marshal(obj)
		if err != nil {
			return nil, fmt.Errorf("encode %s: %w", key, err)
		}
		top[key] = raw
	}
	return json.Marshal(top)
}

// dropSelfParent returns the edit that nulls the parent_session_id of a
// validated event naming its own session as its parent, which would be a
// loop in the session tree. The event is kept: the Claude Code plugin up
// to 0.11 sends this on the tool_call of a tool named Task, and does not
// resend an event that was refused.
func dropSelfParent(payload map[string]any) []rawEdit {
	parentID, _ := payload["parent_session_id"].(string)
	sessionID, _ := payload["session_id"].(string)
	if !strings.EqualFold(parentID, sessionID) {
		return nil
	}
	return []rawEdit{{path: []string{"parent_session_id"}, value: nil}}
}

// validateDirectiveSessionIDs enforces the shape of the optional
// directive_session_ids: a list of at most maxDirectiveSessionIDs
// canonical UUIDs. Null counts as absent.
func validateDirectiveSessionIDs(payload map[string]any) string {
	raw, present := payload["directive_session_ids"]
	if !present || raw == nil {
		return ""
	}
	ids, ok := raw.([]any)
	if !ok {
		return "directive_session_ids must be a list when present"
	}
	if len(ids) > maxDirectiveSessionIDs {
		return fmt.Sprintf("directive_session_ids exceeds %d entries", maxDirectiveSessionIDs)
	}
	for _, v := range ids {
		if id, ok := v.(string); !ok || !uuidRegex.MatchString(id) {
			return "directive_session_ids must hold canonical UUIDs"
		}
	}
	return ""
}

// validateTurnID enforces the form of the optional turn_id on every event
// type; which types carry one is the client's rule. Null counts as
// absent. The message does not quote the value: a refused one may be
// text.
func validateTurnID(payload map[string]any) string {
	raw, present := payload["turn_id"]
	if !present || raw == nil {
		return ""
	}
	if id, ok := raw.(string); !ok || !turnIDRegex.MatchString(id) {
		return fmt.Sprintf(
			"turn_id must be a string of 1 to %d printable ASCII characters without spaces when present",
			maxTurnIDLen,
		)
	}
	return ""
}

// listedDirectiveSessions is the directive_session_ids of a validated
// event. A parent_session_id alone lists nothing: a directive is
// delivered once, and a client that did not ask for its parent's may
// discard the response to a sub-agent's event, which would lose it.
func listedDirectiveSessions(payload map[string]any) []string {
	raw, _ := payload["directive_session_ids"].([]any)
	ids := make([]string, 0, len(raw))
	for _, v := range raw {
		if id, ok := v.(string); ok {
			ids = append(ids, id)
		}
	}
	return ids
}

// buildResponse is the response envelope of an accepted event, with the
// oldest directive pending for its session or one it listed.
func buildResponse(ctx context.Context, dirStore DirectiveLookup, sessionID string, listed []string) map[string]any {
	resp := map[string]any{
		"status":    "ok",
		"directive": nil,
		"features":  serverFeatures,
	}

	d, err := dirStore.LookupPending(ctx, append([]string{sessionID}, listed...))
	if err != nil {
		slog.Error("directive lookup error", "session_id", sessionID, "err", err)
		return resp
	}
	if d != nil {
		logOtherSessionsDirective(sessionID, d)
		resp["directive"] = d
	}
	return resp
}

// logOtherSessionsDirective logs a directive that was handed to an event
// or heartbeat of sessionID and is addressed to another session. It is the
// one trace of a Stop that another session took, so it is at the level the
// server prints by default.
func logOtherSessionsDirective(sessionID string, d *DirectiveResponse) {
	if strings.EqualFold(d.SessionID, sessionID) {
		return
	}
	slog.Info("directive of another session delivered",
		"event_session_id", sessionID,
		"directive_session_id", d.SessionID,
		"directive_id", d.ID,
	)
}

func extractBearerToken(r *http.Request) string {
	h := r.Header.Get("Authorization")
	if strings.HasPrefix(h, "Bearer ") {
		return strings.TrimPrefix(h, "Bearer ")
	}
	return ""
}

func writeError(w http.ResponseWriter, code int, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(map[string]string{"error": msg})
}

// validateMCPPolicyDecisionPayload enforces the required-field set
// for policy_mcp_warn and policy_mcp_block events at the API
// boundary (Rule 36). Returns an empty string when the
// payload is valid; returns a user-facing error message otherwise.
//
// The shared “policy_decision“ block is part of the required-field
// set with no compatibility fallback: sensor + plugin + ingestion +
// workers ship together.
func validateMCPPolicyDecisionPayload(payload map[string]any, eventType string) string {
	// The sensor holds every request of an MCP session to the policy
	// but the handshake and ping. ``tool_name`` depends on the
	// request: the tool, the resource's URI, the prompt, or the
	// JSON-RPC method of a request of another kind; a list of tools,
	// resources or prompts has none. Validation drops it from the
	// required-field set; the sensor stamps it when applicable.
	for _, field := range []string{
		"server_url", "server_name", "fingerprint",
		"policy_id", "decision_path",
	} {
		v, ok := payload[field].(string)
		if !ok || v == "" {
			return fmt.Sprintf("%s is required for %s", field, eventType)
		}
	}
	dp := payload["decision_path"].(string)
	switch dp {
	case "flavor_entry", "global_entry", "mode_default":
	default:
		return fmt.Sprintf(
			"decision_path must be one of: flavor_entry, global_entry, mode_default (got %q)", dp,
		)
	}
	if msg := validatePolicyDecisionBlock(payload, eventType); msg != "" {
		return msg
	}
	return ""
}

// validatePolicyDecisionBlock enforces the shared policy_decision
// payload block. Required on the 5 policy event types
// (policy_warn, policy_degrade, policy_block, policy_mcp_warn,
// policy_mcp_block); no compatibility fallback for emitters that
// omit it.
func validatePolicyDecisionBlock(payload map[string]any, eventType string) string {
	raw, ok := payload["policy_decision"]
	if !ok {
		return fmt.Sprintf("policy_decision block is required for %s", eventType)
	}
	block, ok := raw.(map[string]any)
	if !ok {
		return fmt.Sprintf("policy_decision must be an object on %s", eventType)
	}
	for _, field := range []string{"policy_id", "scope", "decision", "reason"} {
		v, ok := block[field].(string)
		if !ok || v == "" {
			return fmt.Sprintf(
				"policy_decision.%s is required for %s", field, eventType,
			)
		}
	}
	return ""
}

// validateTokenBudgetPolicyPayload enforces the policy_decision
// shared block on token-budget enforcement events (policy_warn,
// policy_degrade, policy_block). The legacy fields (source /
// threshold_pct / tokens_used / token_limit) remain on the wire
// because the existing dashboard renderers still read them.
func validateTokenBudgetPolicyPayload(payload map[string]any, eventType string) string {
	return validatePolicyDecisionBlock(payload, eventType)
}

// validateSessionStartPayload enforces sensor_version
// presence on session_start events. interceptor_versions +
// policy_snapshot are optional — empty when no frameworks are
// installed / no policy is configured.
func validateSessionStartPayload(payload map[string]any) string {
	v, ok := payload["sensor_version"].(string)
	if !ok {
		return "sensor_version is required for session_start"
	}
	// Empty string is permitted — the sensor's importlib.metadata
	// read can return "" on editable installs in some pip
	// versions, and rejecting that would block legitimate dev
	// sessions. The field's PRESENCE is the contract; non-empty
	// is operationally helpful but not load-bearing.
	_ = v
	return ""
}

// validateSessionEndPayload enforces the close_reason enum
// when the field is present. Sensor-knowable values plus the
// worker-filled values; missing field is fine (worker fills on
// the orphan-detector / sigkill path).
func validateSessionEndPayload(payload map[string]any) string {
	if msg := validateEndReason(payload); msg != "" {
		return msg
	}
	raw, present := payload["close_reason"]
	if !present {
		return ""
	}
	v, ok := raw.(string)
	if !ok {
		return "close_reason must be a string on session_end"
	}
	switch v {
	case "normal_exit", "directive_shutdown", "policy_block",
		"orphan_timeout", "sigkill_detected", "unknown":
		return ""
	}
	return fmt.Sprintf(
		"close_reason must be one of: normal_exit, directive_shutdown, "+
			"policy_block, orphan_timeout, sigkill_detected, unknown (got %q)", v,
	)
}

// validateEndReason enforces the Claude Code plugin's end_reason on
// session_end: a bounded string when present (null counts as absent).
func validateEndReason(payload map[string]any) string {
	raw, present := payload["end_reason"]
	if !present || raw == nil {
		return ""
	}
	v, ok := raw.(string)
	if !ok {
		return "end_reason must be a string when present on session_end"
	}
	if len(v) > maxEndReasonLen {
		return fmt.Sprintf("end_reason exceeds %d-character limit", maxEndReasonLen)
	}
	return ""
}

// validateToolCallPayload enforces the shape of the Claude Code
// plugin's optional tool-event fields on tool_call / mcp_tool_call:
// tool_use_id is a bounded string, mcp_server is an object with a
// bounded string name and a source that is a bounded string or null.
// Null for either field counts as absent.
func validateToolCallPayload(payload map[string]any, eventType string) string {
	if raw, present := payload["tool_use_id"]; present && raw != nil {
		v, ok := raw.(string)
		if !ok {
			return fmt.Sprintf("tool_use_id must be a string when present on %s", eventType)
		}
		if len(v) > maxToolUseIDLen {
			return fmt.Sprintf("tool_use_id exceeds %d-character limit", maxToolUseIDLen)
		}
	}
	raw, present := payload["mcp_server"]
	if !present || raw == nil {
		return ""
	}
	obj, ok := raw.(map[string]any)
	if !ok {
		return fmt.Sprintf("mcp_server must be an object when present on %s", eventType)
	}
	name, ok := obj["name"].(string)
	if !ok || name == "" {
		return "mcp_server.name must be a non-empty string"
	}
	if len(name) > maxMCPServerFieldLen {
		return fmt.Sprintf("mcp_server.name exceeds %d-character limit", maxMCPServerFieldLen)
	}
	if source, has := obj["source"]; has && source != nil {
		s, ok := source.(string)
		if !ok {
			return "mcp_server.source must be a string or null"
		}
		if len(s) > maxMCPServerFieldLen {
			return fmt.Sprintf("mcp_server.source exceeds %d-character limit", maxMCPServerFieldLen)
		}
	}
	return ""
}

// validateMCPPolicyUserRememberedPayload enforces the required-
// field set for mcp_policy_user_remembered events emitted by the
// Claude Code plugin's PostToolUse de-facto-approval path.
// Required fields cover both the operator-visibility surface
// (fingerprint, server_url_canonical, server_name, flavor) AND
// the audit timestamp (decided_at). The optional permission_mode is
// a bounded string when present (null counts as absent).
func validateMCPPolicyUserRememberedPayload(payload map[string]any) string {
	for _, field := range []string{
		"fingerprint", "server_url_canonical", "server_name",
		"flavor", "decided_at",
	} {
		v, ok := payload[field].(string)
		if !ok || v == "" {
			return fmt.Sprintf(
				"%s is required for mcp_policy_user_remembered", field,
			)
		}
	}
	if raw, present := payload["permission_mode"]; present && raw != nil {
		v, ok := raw.(string)
		if !ok {
			return "permission_mode must be a string when present on mcp_policy_user_remembered"
		}
		if len(v) > maxPermissionModeLen {
			return fmt.Sprintf("permission_mode exceeds %d-character limit", maxPermissionModeLen)
		}
	}
	return ""
}

// validateSessionSignalPayload enforces session_signal's shape: a
// lowercase signal name, and an optional signal_data object of at most
// maxSignalDataKeys scalar values (strings bounded in bytes, numbers,
// booleans, null). Null signal_data counts as absent.
func validateSessionSignalPayload(payload map[string]any) string {
	name, ok := payload["signal"].(string)
	if !ok || !signalNameRegex.MatchString(name) {
		return "signal is required for session_signal: a lowercase identifier of at most 64 characters"
	}
	raw, present := payload["signal_data"]
	if !present || raw == nil {
		return ""
	}
	data, ok := raw.(map[string]any)
	if !ok {
		return "signal_data must be an object when present on session_signal"
	}
	if len(data) > maxSignalDataKeys {
		return fmt.Sprintf("signal_data exceeds %d keys", maxSignalDataKeys)
	}
	for key, value := range data {
		switch v := value.(type) {
		case nil, bool, float64:
		case string:
			if len(v) > maxSignalDataValueLen {
				return fmt.Sprintf("signal_data.%s exceeds %d bytes", key, maxSignalDataValueLen)
			}
		default:
			return fmt.Sprintf("signal_data.%s must be a string, number, boolean or null", key)
		}
	}
	return ""
}

// validateMCPServerAttachedPayload enforces the required-field
// set for mcp_server_attached events. The
// event is sensor-emitted at ClientSession.initialize time; the
// worker UPSERTs sessions.context.mcp_servers from this payload
// so the dashboard's SessionDrawer panel populates live.
//
// Required non-empty fields: fingerprint (16-hex short form),
// server_name, attached_at. server_url_canonical is required as
// a string but allowed empty — the sensor legitimately emits
// "" when the transport didn't expose a URL marker (rare; stdio
// without a stashed URL). The worker's tuple-dedup by
// (name, server_url) then collapses such servers by name alone,
// which is the right behavior when URL identity is unavailable.
func validateMCPServerAttachedPayload(payload map[string]any) string {
	for _, field := range []string{"fingerprint", "server_name", "attached_at"} {
		v, ok := payload[field].(string)
		if !ok || v == "" {
			return fmt.Sprintf(
				"%s is required for mcp_server_attached", field,
			)
		}
	}
	if _, ok := payload["server_url_canonical"].(string); !ok {
		return "server_url_canonical is required for mcp_server_attached"
	}
	return ""
}

// validateMCPServerNameChangedPayload enforces the required-field
// set for mcp_server_name_changed events. The event is sensor-
// emitted observation only; validation here protects
// against malformed payloads from third-party emitters.
func validateMCPServerNameChangedPayload(payload map[string]any) string {
	for _, field := range []string{
		"server_url_canonical", "fingerprint_old", "fingerprint_new",
		"name_old", "name_new",
	} {
		v, ok := payload[field].(string)
		if !ok || v == "" {
			return fmt.Sprintf(
				"%s is required for mcp_server_name_changed", field,
			)
		}
	}
	return ""
}

// validatePreCallPayload enforces the pre_call enrichment contract.
// The sensor's pre_call emission always carries estimated_via; the
// plugin's pre_call doesn't run token estimation and omits the field.
// Validator accepts both shapes; when present, the value must be one
// of the enum members. policy_decision_pre, when present, follows
// the shared block shape.
func validatePreCallPayload(payload map[string]any) string {
	if raw, present := payload["estimated_via"]; present {
		via, ok := raw.(string)
		if !ok {
			return "estimated_via must be a string on pre_call"
		}
		switch via {
		case "tiktoken", "heuristic", "none":
		default:
			return fmt.Sprintf(
				"estimated_via must be one of: tiktoken, heuristic, none (got %q)", via,
			)
		}
	}
	if raw, present := payload["policy_decision_pre"]; present {
		block, ok := raw.(map[string]any)
		if !ok {
			return "policy_decision_pre must be an object on pre_call"
		}
		for _, field := range []string{"policy_id", "scope", "decision", "reason"} {
			v, ok := block[field].(string)
			if !ok || v == "" {
				return fmt.Sprintf(
					"policy_decision_pre.%s is required when policy_decision_pre is present", field,
				)
			}
		}
	}
	return ""
}

// validatePostCallPayload enforces the post_call enrichment contract
// when the new fields are present. estimated_via, when set, must be
// one of the enum values; policy_decision_post follows the shared
// block shape; provider_metadata, when set, must be an object.
func validatePostCallPayload(payload map[string]any) string {
	if raw, present := payload["estimated_via"]; present {
		via, ok := raw.(string)
		if !ok {
			return "estimated_via must be a string on post_call"
		}
		switch via {
		case "tiktoken", "heuristic", "none":
		default:
			return fmt.Sprintf(
				"estimated_via must be one of: tiktoken, heuristic, none (got %q)", via,
			)
		}
	}
	if raw, present := payload["provider_metadata"]; present {
		if _, ok := raw.(map[string]any); !ok {
			return "provider_metadata must be an object on post_call"
		}
	}
	if raw, present := payload["policy_decision_post"]; present {
		block, ok := raw.(map[string]any)
		if !ok {
			return "policy_decision_post must be an object on post_call"
		}
		for _, field := range []string{"policy_id", "scope", "decision", "reason"} {
			v, ok := block[field].(string)
			if !ok || v == "" {
				return fmt.Sprintf(
					"policy_decision_post.%s is required when policy_decision_post is present", field,
				)
			}
		}
	}
	return ""
}

// validateEmbeddingsPayload reuses the post_call validators for the
// shared fields and adds output_dimensions shape check when present.
func validateEmbeddingsPayload(payload map[string]any) string {
	if msg := validatePostCallPayload(payload); msg != "" {
		return msg
	}
	if raw, present := payload["output_dimensions"]; present {
		dims, ok := raw.(map[string]any)
		if !ok {
			return "output_dimensions must be an object on embeddings"
		}
		for _, field := range []string{"count", "dimension"} {
			val, ok := dims[field]
			if !ok {
				return fmt.Sprintf(
					"output_dimensions.%s is required when output_dimensions is present", field,
				)
			}
			if num, ok := val.(float64); !ok || num <= 0 {
				return fmt.Sprintf(
					"output_dimensions.%s must be a positive number", field,
				)
			}
		}
	}
	return ""
}

// validateLLMErrorPayload enforces llm_error enrichment when the new
// fields are present. retry_attempt is sensor-emitted; terminal comes
// from the sensor, from the Claude Code plugin's StopFailure path and
// from the OTLP receiver's Claude Code dialect.
func validateLLMErrorPayload(payload map[string]any) string {
	if raw, present := payload["retry_attempt"]; present {
		if num, ok := raw.(float64); !ok || num < 1 {
			return "retry_attempt must be a positive integer on llm_error"
		}
	}
	if raw, present := payload["terminal"]; present {
		if _, ok := raw.(bool); !ok {
			return "terminal must be a boolean on llm_error"
		}
	}
	return ""
}
