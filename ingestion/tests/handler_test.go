package handlers_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/auth"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/handlers"
)

// --- Mocks ---

type mockValidator struct {
	valid     bool
	id        string
	name      string
	reason    string
	callCount int
}

func (m *mockValidator) Validate(_ context.Context, _ string) (auth.ValidationResult, error) {
	m.callCount++
	return auth.ValidationResult{
		Valid:  m.valid,
		ID:     m.id,
		Name:   m.name,
		Reason: m.reason,
	}, nil
}

type mockPublisher struct {
	published [][]byte
	// unsequenced makes Publish report no stream sequence, as a
	// publisher that could not learn it would.
	unsequenced bool
}

// Publish stores the payload and reports its position as the stream
// sequence, so a test can check the sequence the handler passes on.
func (m *mockPublisher) Publish(_ string, data []byte) (uint64, error) {
	m.published = append(m.published, data)
	if m.unsequenced {
		return 0, nil
	}
	return uint64(len(m.published)), nil
}

// mockDirStore answers every lookup with directive and err, and keeps the
// sessions each lookup asked for and the runs.
type mockDirStore struct {
	directive *handlers.DirectiveResponse
	err       error
	asked     [][]string
	askedRuns []string
}

func (m *mockDirStore) LookupPending(_ context.Context, sessionIDs []string) (*handlers.DirectiveResponse, error) {
	m.asked = append(m.asked, sessionIDs)
	return m.directive, m.err
}

func (m *mockDirStore) LookupPendingForRun(_ context.Context, sessionID string) (*handlers.DirectiveResponse, error) {
	m.askedRuns = append(m.askedRuns, sessionID)
	return m.directive, m.err
}

// mockSessAttacher satisfies handlers.SessionAttacher. attached and
// priorState drive the fake response; err simulates DB failure so the
// handler's fallback path (attached=false, no panic) can be asserted.
type mockSessAttacher struct {
	attached   bool
	priorState string
	err        error
	called     []string
	// eventIDs collects the event id each Attach call was given.
	eventIDs []string
	// recorded collects the (session_id, seq) pairs RecordStart saw;
	// recordErr is what RecordStart answers after recording.
	recorded  []recordedStart
	recordErr error
}

type recordedStart struct {
	sessionID string
	eventID   string
	seq       uint64
}

func (m *mockSessAttacher) Attach(_ context.Context, sessionID, eventID string) (bool, string, error) {
	m.called = append(m.called, sessionID)
	m.eventIDs = append(m.eventIDs, eventID)
	return m.attached, m.priorState, m.err
}

func (m *mockSessAttacher) RecordStart(_ context.Context, sessionID, eventID string, seq uint64) error {
	m.recorded = append(m.recorded, recordedStart{sessionID: sessionID, eventID: eventID, seq: seq})
	return m.recordErr
}

// --- Tests ---

func TestHealthHandler_Returns200(t *testing.T) {
	req := httptest.NewRequest("GET", "/health", nil)
	w := httptest.NewRecorder()
	handlers.HealthHandler()(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var body map[string]string
	_ = json.Unmarshal(w.Body.Bytes(), &body)
	if body["service"] != "ingestion" {
		t.Errorf("expected service=ingestion, got %s", body["service"])
	}
}

func TestEventsHandler_MissingAuth_Returns401(t *testing.T) {
	handler := handlers.EventsHandler(
		&mockValidator{valid: false},
		&mockPublisher{},
		&mockDirStore{},
		nil,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusUnauthorized {
		t.Errorf("expected 401, got %d", w.Code)
	}
}

func TestEventsHandler_InvalidToken_Returns401(t *testing.T) {
	handler := handlers.EventsHandler(
		&mockValidator{valid: false},
		&mockPublisher{},
		&mockDirStore{},
		nil,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer bad-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusUnauthorized {
		t.Errorf("expected 401, got %d", w.Code)
	}
}

func TestEventsHandler_MalformedPayload_Returns400(t *testing.T) {
	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		&mockPublisher{},
		&mockDirStore{},
		nil,
		nil,
	)
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString("not json"))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

// Agent identity validation at the wire boundary. Each
// sub-case exercises one invariant. The stack never reaches NATS on
// any of these -- the handler returns 400 before the publish path.
func TestEventsHandler_AgentIdentityValidation(t *testing.T) {
	const validAgentID = "11111111-1111-4111-8111-111111111111"
	cases := []struct {
		name string
		body string
	}{
		{
			name: "missing_agent_id",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_type":"coding","client_type":"claude_code"}`,
		},
		{
			name: "malformed_agent_id",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"not-a-uuid","agent_type":"coding","client_type":"claude_code"}`,
		},
		{
			name: "invalid_agent_type",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"` + validAgentID + `","agent_type":"autonomous","client_type":"flightdeck_sensor"}`,
		},
		{
			name: "invalid_client_type",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"rogue"}`,
		},
		// Structured-event additions:
		{
			name: "malformed_session_id",
			body: `{"session_id":"not-a-uuid","event_type":"post_call","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code"}`,
		},
		{
			// 2020 timestamp is far older than the 48h maxClockSkewPast
			// bound; ingestion must reject. The E2E ``aged-closed``
			// fixture at 28h old still passes because it's inside the
			// 48h window.
			name: "timestamp_too_far_past",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code","timestamp":"2020-01-01T00:00:00Z"}`,
		},
		{
			name: "timestamp_too_far_future",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code","timestamp":"2100-01-01T00:00:00Z"}`,
		},
		{
			name: "malformed_timestamp",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code","timestamp":"nope"}`,
		},
		{
			name: "negative_tokens_input",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code","tokens_input":-5}`,
		},
		{
			name: "negative_tokens_total",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code","tokens_total":-1}`,
		},
		// Sub-agent identity validation. parent_session_id
		// (when present) is canonical UUID; agent_role (when present)
		// is a non-empty string ≤ 256 chars. Both are optional, so
		// "absent" is not in this rejection table — only malformed
		// values are.
		{
			name: "malformed_parent_session_id",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code","parent_session_id":"not-a-uuid"}`,
		},
		{
			name: "non_string_parent_session_id",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code","parent_session_id":42}`,
		},
		{
			name: "non_string_agent_role",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code","agent_role":42}`,
		},
		{
			// 257-char string — one over the limit.
			name: "agent_role_too_long",
			body: `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","agent_id":"` + validAgentID + `","agent_type":"coding","client_type":"claude_code","agent_role":"` + strings.Repeat("x", 257) + `"}`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			handler := handlers.EventsHandler(
				&mockValidator{valid: true},
				&mockPublisher{},
				&mockDirStore{},
				nil,
				nil,
			)
			req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(tc.body))
			req.Header.Set("Authorization", "Bearer valid-token")
			w := httptest.NewRecorder()
			handler(w, req)
			if w.Code != http.StatusBadRequest {
				t.Errorf("expected 400, got %d (body=%s)", w.Code, w.Body.String())
			}
		})
	}
}

func TestEventsHandler_EventTypeValidation(t *testing.T) {
	const validAgentID = "11111111-1111-4111-8111-111111111111"
	const ids = `"session_id":"22222222-2222-4222-8222-222222222222","agent_id":"` + validAgentID + `","agent_type":"production","client_type":"flightdeck_sensor"`
	cases := []struct {
		name string
		body string
	}{
		{
			// policy_mcp_warn must carry the MCP-policy decision fields
			// (server_name, fingerprint, policy_id, decision_path, ...)
			// plus the shared policy_decision block; an identity-only
			// payload is rejected at the ingestion boundary.
			name: "policy_mcp_warn_missing_decision_fields",
			body: `{` + ids + `,"event_type":"policy_mcp_warn"}`,
		},
		{
			name: "policy_mcp_block_missing_decision_fields",
			body: `{` + ids + `,"event_type":"policy_mcp_block"}`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			handler := handlers.EventsHandler(
				&mockValidator{valid: true},
				&mockPublisher{},
				&mockDirStore{},
				nil,
				nil,
			)
			req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(tc.body))
			req.Header.Set("Authorization", "Bearer valid-token")
			w := httptest.NewRecorder()
			handler(w, req)
			if w.Code != http.StatusBadRequest {
				t.Errorf("expected 400, got %d (body=%s)", w.Code, w.Body.String())
			}
		})
	}
}

func TestEventsHandler_ValidToken_Returns200WithNullDirective(t *testing.T) {
	pub := &mockPublisher{}
	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		pub,
		&mockDirStore{directive: nil},
		nil,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["status"] != "ok" {
		t.Errorf("expected status=ok, got %v", resp["status"])
	}
	if resp["directive"] != nil {
		t.Errorf("expected nil directive, got %v", resp["directive"])
	}
	if len(pub.published) != 1 {
		t.Errorf("expected 1 NATS publish, got %d", len(pub.published))
	}
}

func TestEventsHandler_PendingDirective_Returns200WithDirective(t *testing.T) {
	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		&mockPublisher{},
		&mockDirStore{directive: &handlers.DirectiveResponse{
			Action: "shutdown", Reason: "kill", GracePeriodMs: 5000,
		}},
		nil,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["directive"] == nil {
		t.Error("expected directive in response, got nil")
	}
}

func TestHeartbeatHandler_ValidToken_Returns200(t *testing.T) {
	handler := handlers.HeartbeatHandler(
		&mockValidator{valid: true},
		&mockPublisher{},
		&mockDirStore{directive: nil},
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/heartbeat", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["status"] != "ok" {
		t.Errorf("expected status=ok, got %v", resp["status"])
	}
	if resp["directive"] != nil {
		t.Errorf("expected nil directive, got %v", resp["directive"])
	}
}

func TestHeartbeatHandler_PendingDirective_ReturnsDirective(t *testing.T) {
	handler := handlers.HeartbeatHandler(
		&mockValidator{valid: true},
		&mockPublisher{},
		&mockDirStore{directive: &handlers.DirectiveResponse{
			Action: "shutdown", Reason: "kill", GracePeriodMs: 5000,
		}},
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/heartbeat", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["directive"] == nil {
		t.Error("expected directive in response, got nil")
	}
}

// --- Rate Limiter Tests ---

func TestRateLimitAllowsUnderLimit(t *testing.T) {
	limiter := handlers.NewRateLimiter(handlers.DefaultRateLimitPerMinute)
	defer limiter.Close()

	for i := range 999 {
		allowed, _ := limiter.Allow("tok-hash")
		if !allowed {
			t.Fatalf("request %d should be allowed under limit", i+1)
		}
	}
}

func TestRateLimitBlocksOverLimit(t *testing.T) {
	limiter := handlers.NewRateLimiter(handlers.DefaultRateLimitPerMinute)
	defer limiter.Close()

	for range 1000 {
		limiter.Allow("tok-hash")
	}

	allowed, retryAfter := limiter.Allow("tok-hash")
	if allowed {
		t.Error("request 1001 should be blocked")
	}
	if retryAfter < 1 {
		t.Errorf("expected positive Retry-After, got %d", retryAfter)
	}
}

func TestRateLimitReturns429ViaHandler(t *testing.T) {
	limiter := handlers.NewRateLimiter(handlers.DefaultRateLimitPerMinute)
	defer limiter.Close()

	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		&mockPublisher{},
		&mockDirStore{directive: nil},
		nil,
		limiter,
	)

	// Exhaust the rate limit
	for range 1000 {
		body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
		req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer tok")
		w := httptest.NewRecorder()
		handler(w, req)
	}

	// The 1001st request should return 429
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer tok")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusTooManyRequests {
		t.Errorf("expected 429, got %d", w.Code)
	}
	if w.Header().Get("Retry-After") == "" {
		t.Error("expected Retry-After header")
	}
}

// FIX 1 -- the per-token cap is configurable. The dev compose
// override sets it high so the integration suite never hits 429.
func TestRateLimitConfigurableCapHonored(t *testing.T) {
	limiter := handlers.NewRateLimiter(5)
	defer limiter.Close()

	for range 5 {
		allowed, _ := limiter.Allow("tok-hash")
		if !allowed {
			t.Fatal("requests under custom cap should be allowed")
		}
	}
	allowed, _ := limiter.Allow("tok-hash")
	if allowed {
		t.Error("request over custom cap should be blocked")
	}
}

// FIX 1 -- a misconfigured FLIGHTDECK_RATE_LIMIT_PER_MINUTE (zero or
// negative) must NOT silently disable the limiter. NewRateLimiter
// falls back to DefaultRateLimitPerMinute so production cannot end
// up unlimited by accident.
func TestRateLimitNonPositiveCapFallsBackToDefault(t *testing.T) {
	for _, max := range []int{0, -1, -1000} {
		limiter := handlers.NewRateLimiter(max)
		// Allow exactly DefaultRateLimitPerMinute requests, then
		// expect the next one to fail.
		for range handlers.DefaultRateLimitPerMinute {
			allowed, _ := limiter.Allow("tok-hash")
			if !allowed {
				limiter.Close()
				t.Fatalf("max=%d: request should have been allowed under default cap", max)
			}
		}
		allowed, _ := limiter.Allow("tok-hash")
		if allowed {
			limiter.Close()
			t.Errorf("max=%d: request beyond default cap should have been blocked", max)
		}
		limiter.Close()
	}
}

// --- Session attachment tests ---

// Brand-new session_id → attacher returns attached=false, handler
// passes that through to the envelope unchanged.
func TestEventsHandler_SessionStart_NewSession_AttachedFalse(t *testing.T) {
	attacher := &mockSessAttacher{attached: false}
	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		&mockPublisher{},
		&mockDirStore{directive: nil},
		attacher,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code","sensor_version":"0.6.0"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if attached, _ := resp["attached"].(bool); attached {
		t.Errorf("expected attached=false for new session, got %v", resp["attached"])
	}
	if len(attacher.called) != 1 || attacher.called[0] != "22222222-2222-4222-8222-222222222222" {
		t.Errorf("expected one Attach call for the canonical UUID, got %v", attacher.called)
	}
}

// Pre-existing session_id in any live/terminal state → attacher
// returns attached=true, handler surfaces it.
func TestEventsHandler_SessionStart_ExistingSession_AttachedTrue(t *testing.T) {
	attacher := &mockSessAttacher{attached: true, priorState: "closed"}
	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		&mockPublisher{},
		&mockDirStore{directive: nil},
		attacher,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code","sensor_version":"0.6.0"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if attached, _ := resp["attached"].(bool); !attached {
		t.Errorf("expected attached=true for existing session, got %v", resp["attached"])
	}
}

// Ingestion injects the resolved token id+name into the NATS
// payload for session_start events so workers can persist them onto
// the session row. Other event types are passed through untouched.
func TestEventsHandler_SessionStart_InjectsTokenIDAndName(t *testing.T) {
	pub := &mockPublisher{}
	handler := handlers.EventsHandler(
		&mockValidator{valid: true, id: "tok-uuid-1", name: "Production K8s"},
		pub,
		&mockDirStore{directive: nil},
		&mockSessAttacher{attached: false},
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code","sensor_version":"0.6.0"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer ftd_whatever")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	if len(pub.published) != 1 {
		t.Fatalf("expected 1 publish, got %d", len(pub.published))
	}
	var published map[string]any
	if err := json.Unmarshal(pub.published[0], &published); err != nil {
		t.Fatalf("decode published payload: %v", err)
	}
	if got, _ := published["token_id"].(string); got != "tok-uuid-1" {
		t.Errorf("expected token_id=tok-uuid-1 in published payload, got %v", published["token_id"])
	}
	if got, _ := published["token_name"].(string); got != "Production K8s" {
		t.Errorf("expected token_name='Production K8s' in published payload, got %v", published["token_name"])
	}
}

// post_call (and any non-session_start event) must NOT carry
// token_id / token_name in the published payload -- the worker
// deliberately ignores those fields outside HandleSessionStart and
// stamping them on every event would waste bandwidth on the hot path.
func TestEventsHandler_NonSessionStart_OmitsTokenFields(t *testing.T) {
	pub := &mockPublisher{}
	handler := handlers.EventsHandler(
		&mockValidator{valid: true, id: "tok-uuid-1", name: "Production K8s"},
		pub,
		&mockDirStore{directive: nil},
		nil,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer ftd_whatever")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var published map[string]any
	_ = json.Unmarshal(pub.published[0], &published)
	if _, ok := published["token_id"]; ok {
		t.Errorf("post_call must not carry token_id, got %v", published["token_id"])
	}
	if _, ok := published["token_name"]; ok {
		t.Errorf("post_call must not carry token_name, got %v", published["token_name"])
	}
}

// When the validator surfaces a Reason (e.g. tok_dev rejected
// outside dev mode), the handler must put that reason verbatim in
// the 401 body so operators see the actionable message.
func TestEventsHandler_RejectionReasonSurfacedIn401(t *testing.T) {
	const reason = "tok_dev is only valid in development mode. Create a production token in the Settings page."
	handler := handlers.EventsHandler(
		&mockValidator{valid: false, reason: reason},
		&mockPublisher{},
		&mockDirStore{},
		nil,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer tok_dev")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401, got %d", w.Code)
	}
	var resp map[string]string
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["error"] != reason {
		t.Errorf("expected error=%q, got %q", reason, resp["error"])
	}
}

// Non-session_start events must never consult the attacher and must
// report attached=false (only session_start responses carry
// attached=true).
func TestEventsHandler_NonSessionStart_DoesNotAttach(t *testing.T) {
	attacher := &mockSessAttacher{attached: true}
	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		&mockPublisher{},
		&mockDirStore{directive: nil},
		attacher,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"post_call","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if attached, _ := resp["attached"].(bool); attached {
		t.Errorf("post_call must return attached=false, got %v", resp["attached"])
	}
	if len(attacher.called) != 0 {
		t.Errorf("attacher must not be called for non-session_start events, got %v", attacher.called)
	}
}

// ----- MCP Protection Policy event-type validation ---------------

// makeMCPPolicyDecisionPayload builds a baseline payload for
// policy_mcp_warn / policy_mcp_block tests; callers mutate the
// returned map to drop fields and verify the rejection path.
func makeMCPPolicyDecisionPayload(eventType string) map[string]any {
	decision := "warn"
	if eventType == "policy_mcp_block" {
		decision = "block"
	}
	return map[string]any{
		"session_id":    "22222222-2222-4222-8222-222222222222",
		"agent_id":      "11111111-1111-4111-8111-111111111111",
		"agent_type":    "coding",
		"client_type":   "claude_code",
		"event_type":    eventType,
		"server_url":    "https://maps.example.com/sse",
		"server_name":   "maps",
		"fingerprint":   "abc123def456ab78",
		"tool_name":     "search",
		"policy_id":     "p1",
		"scope":         "flavor:production",
		"decision_path": "flavor_entry",
		// Shared policy_decision block required on every policy event.
		"policy_decision": map[string]any{
			"policy_id":     "p1",
			"scope":         "flavor:production",
			"decision":      decision,
			"reason":        "Server maps " + decision + "ed by flavor entry",
			"decision_path": "flavor_entry",
		},
	}
}

func runEventValidationTest(t *testing.T, payload map[string]any) (int, string) {
	t.Helper()
	handler := handlers.EventsHandler(
		&mockValidator{valid: true, id: "tok-id", name: "tok-name"},
		&mockPublisher{},
		&mockDirStore{},
		nil,
		nil,
	)
	body, _ := json.Marshal(payload)
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer t")
	w := httptest.NewRecorder()
	handler(w, req)
	return w.Code, w.Body.String()
}

func TestEventsHandler_PolicyMCPWarn_AcceptsValidPayload(t *testing.T) {
	payload := makeMCPPolicyDecisionPayload("policy_mcp_warn")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusOK {
		t.Errorf("expected 200, got %d body=%s", code, body)
	}
}

func TestEventsHandler_PolicyMCPBlock_AcceptsValidPayload(t *testing.T) {
	payload := makeMCPPolicyDecisionPayload("policy_mcp_block")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusOK {
		t.Errorf("expected 200, got %d body=%s", code, body)
	}
}

func TestEventsHandler_PolicyMCPWarn_MissingFingerprintReturns400(t *testing.T) {
	payload := makeMCPPolicyDecisionPayload("policy_mcp_warn")
	delete(payload, "fingerprint")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
	if !strings.Contains(body, "fingerprint") {
		t.Errorf("error body should mention fingerprint, got %s", body)
	}
}

func TestEventsHandler_PolicyMCPBlock_MissingPolicyIDReturns400(t *testing.T) {
	payload := makeMCPPolicyDecisionPayload("policy_mcp_block")
	delete(payload, "policy_id")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
}

func TestEventsHandler_PolicyMCPWarn_BadDecisionPathReturns400(t *testing.T) {
	payload := makeMCPPolicyDecisionPayload("policy_mcp_warn")
	payload["decision_path"] = "garbage"
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
	if !strings.Contains(body, "decision_path") {
		t.Errorf("error body should mention decision_path, got %s", body)
	}
}

// ----- policy_decision block validation -----

func TestEventsHandler_PolicyMCPWarn_MissingPolicyDecisionBlock_Returns400(t *testing.T) {
	payload := makeMCPPolicyDecisionPayload("policy_mcp_warn")
	delete(payload, "policy_decision")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
	if !strings.Contains(body, "policy_decision block is required") {
		t.Errorf("expected the policy_decision requirement in error body, got %s", body)
	}
}

func TestEventsHandler_PolicyMCPBlock_PolicyDecisionMissingReason_Returns400(t *testing.T) {
	payload := makeMCPPolicyDecisionPayload("policy_mcp_block")
	block := payload["policy_decision"].(map[string]any)
	delete(block, "reason")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
	if !strings.Contains(body, "policy_decision.reason") {
		t.Errorf("expected policy_decision.reason in error body, got %s", body)
	}
}

func TestEventsHandler_PolicyWarn_AcceptsTokenBudgetPolicyDecision(t *testing.T) {
	payload := map[string]any{
		"session_id":    "22222222-2222-4222-8222-222222222222",
		"agent_id":      "11111111-1111-4111-8111-111111111111",
		"agent_type":    "coding",
		"client_type":   "claude_code",
		"event_type":    "policy_warn",
		"source":        "server",
		"threshold_pct": 80,
		"tokens_used":   8000,
		"token_limit":   10000,
		"policy_decision": map[string]any{
			"policy_id": "policy-uuid",
			"scope":     "org",
			"decision":  "warn",
			"reason":    "Token usage 8000/10000 (80%) crossed warn threshold",
		},
	}
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusOK {
		t.Errorf("expected 200, got %d body=%s", code, body)
	}
}

func TestEventsHandler_PolicyBlock_MissingPolicyDecision_Returns400(t *testing.T) {
	payload := map[string]any{
		"session_id":  "22222222-2222-4222-8222-222222222222",
		"agent_id":    "11111111-1111-4111-8111-111111111111",
		"agent_type":  "coding",
		"client_type": "claude_code",
		"event_type":  "policy_block",
	}
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
	if !strings.Contains(body, "policy_decision block is required") {
		t.Errorf("expected the policy_decision requirement in error body, got %s", body)
	}
}

func TestEventsHandler_MCPServerNameChanged_AcceptsValidPayload(t *testing.T) {
	payload := map[string]any{
		"session_id":           "22222222-2222-4222-8222-222222222222",
		"agent_id":             "11111111-1111-4111-8111-111111111111",
		"agent_type":           "coding",
		"client_type":          "claude_code",
		"event_type":           "mcp_server_name_changed",
		"server_url_canonical": "https://maps.example.com/sse",
		"fingerprint_old":      "old01234567890ab",
		"fingerprint_new":      "new01234567890ab",
		"name_old":             "maps",
		"name_new":             "maps-v2",
	}
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusOK {
		t.Errorf("expected 200, got %d body=%s", code, body)
	}
}

func TestEventsHandler_MCPServerNameChanged_MissingFingerprintNewReturns400(t *testing.T) {
	payload := map[string]any{
		"session_id":           "22222222-2222-4222-8222-222222222222",
		"agent_id":             "11111111-1111-4111-8111-111111111111",
		"agent_type":           "coding",
		"client_type":          "claude_code",
		"event_type":           "mcp_server_name_changed",
		"server_url_canonical": "https://maps.example.com/sse",
		"fingerprint_old":      "old01234567890ab",
		// fingerprint_new missing
		"name_old": "maps",
		"name_new": "maps-v2",
	}
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
}

func TestEventsHandler_MCPServerNameChanged_MissingNameOldReturns400(t *testing.T) {
	payload := map[string]any{
		"session_id":           "22222222-2222-4222-8222-222222222222",
		"agent_id":             "11111111-1111-4111-8111-111111111111",
		"agent_type":           "coding",
		"client_type":          "claude_code",
		"event_type":           "mcp_server_name_changed",
		"server_url_canonical": "https://maps.example.com/sse",
		"fingerprint_old":      "old01234567890ab",
		"fingerprint_new":      "new01234567890ab",
		// name_old missing
		"name_new": "maps-v2",
	}
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
}

// mcp_server_attached payload validation.
// Required non-empty: fingerprint, server_name, attached_at.
// server_url_canonical required as a string but allowed empty
// (sensor emits "" for stdio without a stashed URL).

func makeMCPServerAttachedPayload() map[string]any {
	return map[string]any{
		"session_id":           "33333333-3333-4333-8333-333333333333",
		"agent_id":             "11111111-1111-4111-8111-111111111111",
		"agent_type":           "coding",
		"client_type":          "claude_code",
		"event_type":           "mcp_server_attached",
		"fingerprint":          "abcdef0123456789",
		"server_url_canonical": "https://maps.example.com/sse",
		"server_name":          "maps",
		"transport":            "sse",
		"protocol_version":     "2025-11-25",
		"version":              "1.0.0",
		"capabilities":         map[string]any{"tools": map[string]any{"listChanged": true}},
		"instructions":         "Maps server.",
		"attached_at":          "2026-05-06T10:30:00+00:00",
	}
}

func TestEventsHandler_MCPServerAttached_AcceptsValidPayload(t *testing.T) {
	payload := makeMCPServerAttachedPayload()
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusOK {
		t.Errorf("expected 200, got %d body=%s", code, body)
	}
}

func TestEventsHandler_MCPServerAttached_MissingFingerprintReturns400(t *testing.T) {
	payload := makeMCPServerAttachedPayload()
	delete(payload, "fingerprint")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
}

func TestEventsHandler_MCPServerAttached_MissingServerNameReturns400(t *testing.T) {
	payload := makeMCPServerAttachedPayload()
	delete(payload, "server_name")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
}

func TestEventsHandler_MCPServerAttached_MissingAttachedAtReturns400(t *testing.T) {
	payload := makeMCPServerAttachedPayload()
	delete(payload, "attached_at")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
}

func TestEventsHandler_MCPServerAttached_AcceptsEmptyServerURLCanonical(t *testing.T) {
	// Stdio without a stashed URL marker — sensor legitimately emits
	// "" here. Worker dedup falls back to (name, "") tuple. Accept.
	payload := makeMCPServerAttachedPayload()
	payload["server_url_canonical"] = ""
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusOK {
		t.Errorf("expected 200, got %d body=%s", code, body)
	}
}

func TestEventsHandler_MCPServerAttached_MissingServerURLCanonicalKeyReturns400(t *testing.T) {
	// Empty string OK; key entirely absent is not — that's a malformed
	// payload from a third-party emitter.
	payload := makeMCPServerAttachedPayload()
	delete(payload, "server_url_canonical")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
}

func TestEventsHandler_NonMCPEventType_BypassesMCPValidation(t *testing.T) {
	// Sanity check — a regular post_call event without MCP fields
	// continues to work; the new validation block is gated by
	// event_type and must not affect other types.
	payload := map[string]any{
		"session_id":  "22222222-2222-4222-8222-222222222222",
		"agent_id":    "11111111-1111-4111-8111-111111111111",
		"agent_type":  "coding",
		"client_type": "claude_code",
		"event_type":  "post_call",
	}
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusOK {
		t.Errorf("expected 200, got %d body=%s", code, body)
	}
}

// ----- mcp_policy_user_remembered validation ----------------------

func makeMCPPolicyUserRememberedPayload() map[string]any {
	return map[string]any{
		"session_id":           "33333333-3333-4333-8333-333333333333",
		"agent_id":             "44444444-4444-4444-8444-444444444444",
		"agent_type":           "coding",
		"client_type":          "claude_code",
		"event_type":           "mcp_policy_user_remembered",
		"fingerprint":          "abc1234567890abc",
		"server_url_canonical": "stdio://npx -y @scope/server-x",
		"server_name":          "x",
		"flavor":               "production",
		"decided_at":           "2026-05-06T12:00:00Z",
	}
}

func TestEventsHandler_MCPPolicyUserRemembered_AcceptsValidPayload(t *testing.T) {
	payload := makeMCPPolicyUserRememberedPayload()
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusOK {
		t.Errorf("expected 200, got %d body=%s", code, body)
	}
}

func TestEventsHandler_MCPPolicyUserRemembered_PermissionMode(t *testing.T) {
	cases := []struct {
		name  string
		value any
		want  int
	}{
		{"bypass mode", "bypassPermissions", http.StatusOK},
		{"null counts as absent", nil, http.StatusOK},
		{"at the 64-character limit", strings.Repeat("m", 64), http.StatusOK},
		{"over the limit", strings.Repeat("m", 65), http.StatusBadRequest},
		{"not a string", 3, http.StatusBadRequest},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			payload := makeMCPPolicyUserRememberedPayload()
			payload["permission_mode"] = tc.value
			code, body := runEventValidationTest(t, payload)
			if code != tc.want {
				t.Errorf("expected %d, got %d body=%s", tc.want, code, body)
			}
			if tc.want == http.StatusBadRequest && !strings.Contains(body, "permission_mode") {
				t.Errorf("body should mention permission_mode, got %s", body)
			}
		})
	}
}

func TestEventsHandler_MCPPolicyUserRemembered_MissingFingerprintReturns400(t *testing.T) {
	payload := makeMCPPolicyUserRememberedPayload()
	delete(payload, "fingerprint")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
	if !strings.Contains(body, "fingerprint") {
		t.Errorf("body should mention fingerprint, got %s", body)
	}
}

func TestEventsHandler_MCPPolicyUserRemembered_MissingServerURLCanonicalReturns400(t *testing.T) {
	payload := makeMCPPolicyUserRememberedPayload()
	delete(payload, "server_url_canonical")
	code, _ := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", code)
	}
}

func TestEventsHandler_MCPPolicyUserRemembered_MissingDecidedAtReturns400(t *testing.T) {
	payload := makeMCPPolicyUserRememberedPayload()
	delete(payload, "decided_at")
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", code)
	}
	if !strings.Contains(body, "decided_at") {
		t.Errorf("body should mention decided_at, got %s", body)
	}
}

func TestEventsHandler_MCPPolicyUserRemembered_MissingFlavorReturns400(t *testing.T) {
	payload := makeMCPPolicyUserRememberedPayload()
	delete(payload, "flavor")
	code, _ := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", code)
	}
}

// ----- Session lifecycle validators ------------------------------

func TestEventsHandler_SessionStart_MissingSensorVersion_Returns400(t *testing.T) {
	payload := map[string]any{
		"session_id":  "22222222-2222-4222-8222-222222222222",
		"agent_id":    "11111111-1111-4111-8111-111111111111",
		"agent_type":  "coding",
		"client_type": "claude_code",
		"event_type":  "session_start",
		"flavor":      "test",
	}
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
	if !strings.Contains(body, "sensor_version") {
		t.Errorf("expected sensor_version in error body, got %s", body)
	}
}

func TestEventsHandler_SessionEnd_BadCloseReason_Returns400(t *testing.T) {
	payload := map[string]any{
		"session_id":   "22222222-2222-4222-8222-222222222222",
		"agent_id":     "11111111-1111-4111-8111-111111111111",
		"agent_type":   "coding",
		"client_type":  "claude_code",
		"event_type":   "session_end",
		"flavor":       "test",
		"close_reason": "garbage",
	}
	code, body := runEventValidationTest(t, payload)
	if code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d body=%s", code, body)
	}
	if !strings.Contains(body, "close_reason") {
		t.Errorf("expected close_reason in error body, got %s", body)
	}
}

func TestEventsHandler_SessionEnd_AcceptsAllValidCloseReasons(t *testing.T) {
	for _, reason := range []string{
		"normal_exit", "directive_shutdown", "policy_block",
		"orphan_timeout", "sigkill_detected", "unknown",
	} {
		payload := map[string]any{
			"session_id":   "22222222-2222-4222-8222-222222222222",
			"agent_id":     "11111111-1111-4111-8111-111111111111",
			"agent_type":   "coding",
			"client_type":  "claude_code",
			"event_type":   "session_end",
			"flavor":       "test",
			"close_reason": reason,
		}
		code, _ := runEventValidationTest(t, payload)
		if code != http.StatusOK {
			t.Errorf("close_reason=%s expected 200, got %d", reason, code)
		}
	}
}

func TestEventsHandler_SessionEnd_OmitsCloseReason_OK(t *testing.T) {
	// Worker fills close_reason on the orphan-detector / sigkill
	// path; sensor-emitted session_end legitimately lacks it.
	payload := map[string]any{
		"session_id":  "22222222-2222-4222-8222-222222222222",
		"agent_id":    "11111111-1111-4111-8111-111111111111",
		"agent_type":  "coding",
		"client_type": "claude_code",
		"event_type":  "session_end",
		"flavor":      "test",
	}
	code, _ := runEventValidationTest(t, payload)
	if code != http.StatusOK {
		t.Errorf("expected 200, got %d", code)
	}
}

// A re-attaching session_start stamps its own stream sequence on the row
// it attaches to; a fresh session_start (no row yet) records nothing.
func TestEventsHandler_SessionStartRecordsItsSequenceWhenAttached(t *testing.T) {
	for _, tc := range []struct {
		name     string
		attached bool
		want     int
	}{
		{name: "attached", attached: true, want: 1},
		{name: "fresh", attached: false, want: 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			attacher := &mockSessAttacher{attached: tc.attached, priorState: "closed"}
			handler := handlers.EventsHandler(
				&mockValidator{valid: true},
				&mockPublisher{},
				&mockDirStore{directive: nil},
				attacher,
				nil,
			)
			body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code","sensor_version":"0.6.0"}`
			req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
			req.Header.Set("Authorization", "Bearer valid-token")
			w := httptest.NewRecorder()
			handler(w, req)

			if w.Code != http.StatusOK {
				t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
			}
			if len(attacher.recorded) != tc.want {
				t.Fatalf("expected %d RecordStart call(s), got %v", tc.want, attacher.recorded)
			}
			if tc.want == 1 {
				got := attacher.recorded[0]
				if got.sessionID != "22222222-2222-4222-8222-222222222222" || got.seq != 1 {
					t.Fatalf("expected the publish sequence 1 recorded for the session, got %+v", got)
				}
			}
		})
	}
}

// The session_start's own id reaches the attach and the stamp, which
// attach and stamp once per id (a resent copy gets the first answer).
func TestEventsHandler_SessionStartPassesItsEventIDToTheAttacher(t *testing.T) {
	attacher := &mockSessAttacher{attached: true, priorState: "active"}
	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		&mockPublisher{},
		&mockDirStore{directive: nil},
		attacher,
		nil,
	)
	const eventID = "33333333-3333-4333-8333-333333333333"
	body := `{"id":"` + eventID + `","session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code","sensor_version":"0.6.0"}`
	for range 2 {
		req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer valid-token")
		w := httptest.NewRecorder()
		handler(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
		}
	}
	if len(attacher.eventIDs) != 2 || attacher.eventIDs[0] != eventID || attacher.eventIDs[1] != eventID {
		t.Fatalf("Attach got event ids %v, want %s twice", attacher.eventIDs, eventID)
	}
	if len(attacher.recorded) != 2 || attacher.recorded[0].eventID != eventID || attacher.recorded[1].eventID != eventID {
		t.Fatalf("RecordStart got %+v, want the event id on each call", attacher.recorded)
	}
}

func TestEventsHandler_SessionStartIsAcceptedWhenTheStampFails(t *testing.T) {
	attacher := &mockSessAttacher{attached: true, priorState: "active", recordErr: errors.New("row gone")}
	publisher := &mockPublisher{}
	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		publisher,
		&mockDirStore{directive: nil},
		attacher,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code","sensor_version":"0.6.0"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("a failed stamp must not fail the request: got %d: %s", w.Code, w.Body.String())
	}
	if len(publisher.published) != 1 {
		t.Fatalf("expected the event published once, got %d", len(publisher.published))
	}
	if len(attacher.recorded) != 1 {
		t.Fatalf("expected one RecordStart attempt, got %v", attacher.recorded)
	}
}

func TestEventsHandler_SessionStartWithoutASequenceIsNotStamped(t *testing.T) {
	attacher := &mockSessAttacher{attached: true, priorState: "active"}
	handler := handlers.EventsHandler(
		&mockValidator{valid: true},
		&mockPublisher{unsequenced: true},
		&mockDirStore{directive: nil},
		attacher,
		nil,
	)
	body := `{"session_id":"22222222-2222-4222-8222-222222222222","event_type":"session_start","flavor":"test","agent_id":"11111111-1111-4111-8111-111111111111","agent_type":"coding","client_type":"claude_code","sensor_version":"0.6.0"}`
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if len(attacher.recorded) != 0 {
		t.Fatalf("a publish without a sequence must not stamp, got %v", attacher.recorded)
	}
}

// --- Claude Code plugin fields: tool_use_id, mcp_server, end_reason ---

func pluginEventPayload(eventType string) map[string]any {
	return map[string]any{
		"session_id":  "22222222-2222-4222-8222-222222222222",
		"agent_id":    "11111111-1111-4111-8111-111111111111",
		"agent_type":  "coding",
		"client_type": "claude_code",
		"event_type":  eventType,
		"flavor":      "claude-code",
	}
}

func TestEventsHandler_ToolUseID_StringWhenPresent(t *testing.T) {
	for _, eventType := range []string{"tool_call", "mcp_tool_call"} {
		cases := []struct {
			name  string
			value any
			want  int
		}{
			{"string", "toolu_01Xg9Qe5dbennMRZ7YuUVr4m", http.StatusOK},
			{"null counts as absent", nil, http.StatusOK},
			{"number", 42, http.StatusBadRequest},
			{"object", map[string]any{"id": "x"}, http.StatusBadRequest},
			{"oversize", strings.Repeat("t", 257), http.StatusBadRequest},
		}
		for _, tc := range cases {
			t.Run(eventType+"/"+tc.name, func(t *testing.T) {
				payload := pluginEventPayload(eventType)
				payload["tool_use_id"] = tc.value
				code, body := runEventValidationTest(t, payload)
				if code != tc.want {
					t.Fatalf("want %d, got %d body=%s", tc.want, code, body)
				}
				if tc.want == http.StatusBadRequest && !strings.Contains(body, "tool_use_id") {
					t.Errorf("expected tool_use_id in error body, got %s", body)
				}
			})
		}
	}
}

func TestEventsHandler_MCPServer_ObjectWhenPresent(t *testing.T) {
	cases := []struct {
		name  string
		value any
		want  int
	}{
		{"name and source", map[string]any{"name": "plugin:claude-mem:mcp-search", "source": "plugin"}, http.StatusOK},
		{"source null", map[string]any{"name": "filesystem", "source": nil}, http.StatusOK},
		{"source absent", map[string]any{"name": "filesystem"}, http.StatusOK},
		{"null counts as absent", nil, http.StatusOK},
		{"number", 7, http.StatusBadRequest},
		{"array", []any{"filesystem"}, http.StatusBadRequest},
		{"string", "filesystem", http.StatusBadRequest},
		{"missing name", map[string]any{"source": "plugin"}, http.StatusBadRequest},
		{"empty name", map[string]any{"name": ""}, http.StatusBadRequest},
		{"name not a string", map[string]any{"name": 3}, http.StatusBadRequest},
		{"oversize name", map[string]any{"name": strings.Repeat("n", 257)}, http.StatusBadRequest},
		{"source not a string", map[string]any{"name": "x", "source": 3}, http.StatusBadRequest},
		{"oversize source", map[string]any{"name": "x", "source": strings.Repeat("s", 257)}, http.StatusBadRequest},
		{"deep nesting is just an object", map[string]any{"name": "x", "extra": map[string]any{"a": map[string]any{"b": 1}}}, http.StatusOK},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			payload := pluginEventPayload("mcp_tool_call")
			payload["server_name"] = "filesystem"
			payload["mcp_server"] = tc.value
			code, body := runEventValidationTest(t, payload)
			if code != tc.want {
				t.Fatalf("want %d, got %d body=%s", tc.want, code, body)
			}
			if tc.want == http.StatusBadRequest && !strings.Contains(body, "mcp_server") {
				t.Errorf("expected mcp_server in error body, got %s", body)
			}
		})
	}
	// A tool_call (non-MCP) carrying a malformed mcp_server is rejected too.
	payload := pluginEventPayload("tool_call")
	payload["mcp_server"] = 1
	if code, _ := runEventValidationTest(t, payload); code != http.StatusBadRequest {
		t.Errorf("tool_call with numeric mcp_server: want 400, got %d", code)
	}
}

func TestEventsHandler_SessionEnd_EndReason_StringWhenPresent(t *testing.T) {
	cases := []struct {
		name  string
		value any
		want  int
	}{
		{"string", "prompt_input_exit", http.StatusOK},
		{"any short string passes through", "something_new", http.StatusOK},
		{"null counts as absent", nil, http.StatusOK},
		{"number", 1, http.StatusBadRequest},
		{"object", map[string]any{"reason": "clear"}, http.StatusBadRequest},
		{"oversize", strings.Repeat("r", 65), http.StatusBadRequest},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			payload := pluginEventPayload("session_end")
			payload["close_reason"] = "normal_exit"
			payload["end_reason"] = tc.value
			code, body := runEventValidationTest(t, payload)
			if code != tc.want {
				t.Fatalf("want %d, got %d body=%s", tc.want, code, body)
			}
			if tc.want == http.StatusBadRequest && !strings.Contains(body, "end_reason") {
				t.Errorf("expected end_reason in error body, got %s", body)
			}
		})
	}
}

// Golden bodies as plugin/hooks/scripts/observe_cli.mjs emits them
// (identity placeholders, timestamps minted at run time so the clock-skew
// window never ages the test out), fed through the real EventsHandler
// with the fake validator and publisher: every body is accepted and is
// published with the plugin's fields intact.
func TestEventsHandler_PluginReplayBodies_AcceptedAndPublishedIntact(t *testing.T) {
	ts := time.Now().UTC().Format(time.RFC3339)
	identity := `"session_id":"e1391fde-a91d-49b8-89b8-d404c85f341a",` +
		`"flavor":"claude-code","agent_type":"coding",` +
		`"agent_id":"ee76931b-06fa-5da6-a019-5a8237efd496",` +
		`"agent_name":"user@host","client_type":"claude_code",` +
		`"user":"user","hostname":"host","host":"host",` +
		`"framework":"claude-code","model":null,"tokens_input":0,` +
		`"tokens_output":0,"tokens_total":0,"tokens_cache_read":0,` +
		`"tokens_cache_creation":0,"tokens_used_session":0,` +
		`"token_limit_session":null,"timestamp":"` + ts + `",`
	bodies := map[string]string{
		"tool_call failure": `{` + identity +
			`"has_content":false,"content":null,"event_type":"tool_call",` +
			`"tool_name":"Bash","tool_input":null,"tool_result":null,` +
			`"is_subagent_call":false,"parent_session_id":null,` +
			`"latency_ms":449,"duration_ms":449,` +
			`"tool_use_id":"toolu_01Xg9Qe5dbennMRZ7YuUVr4m",` +
			`"error":{"error_type":"other","error_class":"PluginToolError",` +
			`"message":"<redacted>","interrupted":false}}`,
		"mcp_tool_call": `{` + identity +
			`"has_content":false,"content":null,"event_type":"mcp_tool_call",` +
			`"server_name":"plugin:claude-mem:mcp-search","transport":null,` +
			`"tool_name":"list_corpora","duration_ms":9,` +
			`"mcp_server":{"name":"plugin:claude-mem:mcp-search","source":"plugin"},` +
			`"tool_use_id":"toolu_01EcQvDizFdJhFyotPFoe13E"}`,
		"session_end": `{` + identity +
			`"has_content":false,"content":null,"event_type":"session_end",` +
			`"tool_name":null,"tool_input":null,"is_subagent_call":false,` +
			`"latency_ms":null,"close_reason":"normal_exit",` +
			`"end_reason":"prompt_input_exit"}`,
	}
	wantKeys := map[string][]string{
		"tool_call failure": {"tool_use_id", "error"},
		"mcp_tool_call":     {"tool_use_id", "mcp_server", "server_name"},
		"session_end":       {"close_reason", "end_reason"},
	}
	for name, body := range bodies {
		t.Run(name, func(t *testing.T) {
			pub := &mockPublisher{}
			handler := handlers.EventsHandler(
				&mockValidator{valid: true, id: "tok-1", name: "test"},
				pub,
				&mockDirStore{},
				&mockSessAttacher{},
				nil,
			)
			req := httptest.NewRequest("POST", "/v1/events", bytes.NewReader([]byte(body)))
			req.Header.Set("Authorization", "Bearer tok")
			w := httptest.NewRecorder()
			handler(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("want 200, got %d body=%s", w.Code, w.Body.String())
			}
			if len(pub.published) != 1 {
				t.Fatalf("want 1 published payload, got %d", len(pub.published))
			}
			var published map[string]any
			if err := json.Unmarshal(pub.published[0], &published); err != nil {
				t.Fatalf("published payload is not JSON: %v", err)
			}
			for _, key := range wantKeys[name] {
				if _, ok := published[key]; !ok {
					t.Errorf("published payload lost %q", key)
				}
			}
		})
	}
}

func makeSessionSignalPayload() map[string]any {
	return map[string]any{
		"session_id":  "33333333-3333-4333-8333-333333333333",
		"agent_id":    "44444444-4444-4444-8444-444444444444",
		"agent_type":  "coding",
		"client_type": "claude_code",
		"event_type":  "session_signal",
		"signal":      "model_switched",
		"signal_data": map[string]any{
			"from_model":                "claude-sonnet-5",
			"to_model":                  "claude-opus-5",
			"requested_model":           nil,
			"context_tokens":            182340,
			"prompt_cache_warm":         true,
			"estimated_cache_write_usd": 1.1396,
		},
	}
}

func TestEventsHandler_SessionSignal(t *testing.T) {
	cases := []struct {
		name   string
		mutate func(map[string]any)
		want   int
		says   string
	}{
		{"valid", func(map[string]any) {}, http.StatusOK, ""},
		{"no signal_data", func(p map[string]any) { delete(p, "signal_data") }, http.StatusOK, ""},
		{"null signal_data", func(p map[string]any) { p["signal_data"] = nil }, http.StatusOK, ""},
		{"an unknown but well-formed signal", func(p map[string]any) { p["signal"] = "worktree_created" }, http.StatusOK, ""},
		{"missing signal", func(p map[string]any) { delete(p, "signal") }, http.StatusBadRequest, "signal"},
		{"upper-case signal", func(p map[string]any) { p["signal"] = "ModelSwitched" }, http.StatusBadRequest, "signal"},
		{"signal over 64 characters", func(p map[string]any) { p["signal"] = "a" + strings.Repeat("b", 64) }, http.StatusBadRequest, "signal"},
		{"signal_data not an object", func(p map[string]any) { p["signal_data"] = "x" }, http.StatusBadRequest, "signal_data"},
		{"nested value", func(p map[string]any) {
			p["signal_data"] = map[string]any{"nested": map[string]any{"a": 1}}
		}, http.StatusBadRequest, "signal_data.nested"},
		{"long string value", func(p map[string]any) {
			p["signal_data"] = map[string]any{"to_model": strings.Repeat("m", 257)}
		}, http.StatusBadRequest, "signal_data.to_model"},
		{"too many keys", func(p map[string]any) {
			data := map[string]any{}
			for i := 0; i < 33; i++ {
				data[fmt.Sprintf("k%d", i)] = i
			}
			p["signal_data"] = data
		}, http.StatusBadRequest, "32 keys"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			payload := makeSessionSignalPayload()
			tc.mutate(payload)
			code, body := runEventValidationTest(t, payload)
			if code != tc.want {
				t.Fatalf("expected %d, got %d body=%s", tc.want, code, body)
			}
			if tc.says != "" && !strings.Contains(body, tc.says) {
				t.Errorf("body should mention %q, got %s", tc.says, body)
			}
		})
	}
}

// --- turn_id ---

// turn_id is optional on every event type and checked for its form: an
// opaque printable ASCII id without spaces. An accepted value reaches the
// bus as sent; a refused one publishes nothing and is not echoed.
func TestEventsHandler_TurnID(t *testing.T) {
	for _, tc := range []struct {
		name  string
		value any
		want  int
	}{
		{"a UUID", "0c1e6b52-7f0b-4c1e-9a55-3f1f0d2b9e77", http.StatusOK},
		{"one character", "7", http.StatusOK},
		{"128 characters", strings.Repeat("t", 128), http.StatusOK},
		{"the first and last printable characters", "!&#%~", http.StatusOK},
		{"null counts as absent", nil, http.StatusOK},
		{"empty", "", http.StatusBadRequest},
		{"129 characters", strings.Repeat("t", 129), http.StatusBadRequest},
		{"a space", "fix the bug", http.StatusBadRequest},
		{"a trailing newline", "turn-1\n", http.StatusBadRequest},
		{"a tab", "turn\t1", http.StatusBadRequest},
		{"a NUL", "turn\x001", http.StatusBadRequest},
		{"DEL", "turn\x7f1", http.StatusBadRequest},
		{"a non-ASCII letter", "tour-é", http.StatusBadRequest},
		{"a number", 42, http.StatusBadRequest},
		{"a boolean", true, http.StatusBadRequest},
		{"an object", map[string]any{"id": "x"}, http.StatusBadRequest},
		{"a list", []any{"x"}, http.StatusBadRequest},
	} {
		t.Run(tc.name, func(t *testing.T) {
			payload := pluginEventPayload("post_call")
			payload["turn_id"] = tc.value
			body, err := json.Marshal(payload)
			if err != nil {
				t.Fatalf("encode: %v", err)
			}
			code, resp, published := postCapturing(t, body)
			if code != tc.want {
				t.Fatalf("status %d, want %d (body %s)", code, tc.want, resp)
			}
			if tc.want == http.StatusOK {
				if !bytes.Equal(published, body) {
					t.Errorf("published %s, want it as sent: %s", published, body)
				}
				return
			}
			if !strings.Contains(resp, "turn_id must be a string of 1 to 128") {
				t.Errorf("response %s does not state the rule", resp)
			}
			if text, ok := tc.value.(string); ok && text != "" && strings.Contains(resp, text) {
				t.Errorf("response %s quotes the refused value", resp)
			}
			if published != nil {
				t.Errorf("published a refused event: %s", published)
			}
		})
	}
}

// The form is checked whatever the event type, those that belong to no
// turn included.
func TestEventsHandler_TurnID_CheckedOnEveryEventType(t *testing.T) {
	for _, eventType := range []string{
		"pre_call", "post_call", "embeddings", "tool_call", "mcp_tool_call",
		"session_end", "directive_result",
	} {
		for value, want := range map[string]int{"turn-1": http.StatusOK, "not a turn id": http.StatusBadRequest} {
			payload := pluginEventPayload(eventType)
			payload["turn_id"] = value
			if code, body := runEventValidationTest(t, payload); code != want {
				t.Errorf("%s with turn_id %q: status %d, want %d (body %s)", eventType, value, code, want, body)
			}
		}
	}
}
