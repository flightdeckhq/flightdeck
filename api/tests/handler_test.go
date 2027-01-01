package handlers_test

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/handlers"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
	"github.com/flightdeckhq/flightdeck/api/internal/ws"
	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/gorilla/websocket"
)

// The ids of the rows the mock store holds, and one that names none. The
// handlers refuse an id that is not a UUID.
const (
	testSessionID       = "00000000-0000-4000-8000-0000005e5501"
	reapedSessionID     = "00000000-0000-4000-8000-0000005e5502"
	captureOnSessionID  = "00000000-0000-4000-8000-0000005e5503"
	plainSessionID      = "00000000-0000-4000-8000-0000005e5504"
	policySessionID     = "00000000-0000-4000-8000-0000005e5505"
	contentEventID      = "00000000-0000-4000-8000-000000e7e701"
	systemBlocksEventID = "00000000-0000-4000-8000-000000e7e702"
	noContentEventID    = "00000000-0000-4000-8000-000000e7e703"
	testPolicyID        = "00000000-0000-4000-8000-000000b01c01"
	devTokenID          = "00000000-0000-4000-8000-000000703e01"
	realTokenID         = "00000000-0000-4000-8000-000000703e02"
	unknownID           = "00000000-0000-4000-8000-00000000dead"
)

// --- Mock Store ---

type mockStore struct {
	policies         []store.Policy
	lastSearchQuery  string
	directives       []store.Directive
	customDirectives []store.CustomDirective
	contextFacets    map[string][]store.ContextFacetValue
	contextFacetsErr error
	tokens           []store.AccessTokenRow

	// Last EventsParams / session-events-limit observed by the mock.
	// Used by drawer-pagination tests to assert that handler-layer
	// parsing threads ``before``/``order`` into the store call and
	// ``events_limit`` into GetSessionEvents without relying on the
	// mock to simulate time-window filtering.
	lastEventsParams       *store.EventsParams
	lastSessionEventsLimit int
	// sessionEventsNone makes GetSessionEvents return a nil slice, as
	// the real store does for a session with no event rows yet.
	sessionEventsNone bool

	// Admin-reconcile handler-test plumbing. The handler calls
	// ReconcileAgents unconditionally; tests inject the desired
	// result (or an error) via these fields.
	reconcileResult *store.ReconcileResult
	reconcileErr    error
	// lastReconcileOrphanThreshold records the threshold the
	// handler forwarded so tests can assert query-param parsing
	// (orphan_threshold_secs default + override + skip).
	lastReconcileOrphanThreshold time.Duration

	// Agents endpoint handler-test plumbing. ListAgents returns
	// ``agentListResult`` (or ``agentListErr``) and records the
	// params it was called with via ``lastAgentListParams`` so the
	// handler's parse → store-params mapping can be asserted
	// directly.
	agentListResult     *store.AgentListResponse
	agentListErr        error
	lastAgentListParams *store.AgentListParams

	// GetAgentByID plumbing — by-id lookup map + optional error.
	agentsByID       map[string]*store.AgentSummary
	agentByIDErr     error
	lastAgentByIDArg string

	// Records the last GetSessions params so handler tests can
	// assert the parse → store-params mapping. Nil unless set by a
	// call.
	lastSessionsParams *store.SessionsParams

	// degradeTargets is the priced-model list the policy degrade_to
	// check and GET /v1/pricing/models read.
	degradeTargets []store.PricedModel
	// degradeTargetErr, when set, fails IsDegradeTarget.
	degradeTargetErr error

	// Agent-scoped directive plumbing. agentRuns maps an agent_id to
	// the live runs GetDirectiveTargetsForAgent finds for it (the real
	// store also applies the capability and fingerprint rules; the
	// store tests cover those). The mock narrows by the query's flavor
	// and records the query; createDirectivesErr fails CreateDirectives.
	agentRuns            map[string][]mockAgentRun
	lastAgentTargetQuery *store.AgentDirectiveTargetQuery
	createDirectivesErr  error
	// createDirectiveErr fails CreateDirective.
	createDirectiveErr error
}

// mockAgentRun is one live run of an agent in the mock store.
type mockAgentRun struct {
	sessionID string
	flavor    string
}

func (m *mockStore) GetContextFacets(_ context.Context) (map[string][]store.ContextFacetValue, error) {
	if m.contextFacetsErr != nil {
		return nil, m.contextFacetsErr
	}
	if m.contextFacets == nil {
		return map[string][]store.ContextFacetValue{}, nil
	}
	return m.contextFacets, nil
}

func (m *mockStore) GetAgentFleet(_ context.Context, limit, offset int, agentType string) ([]store.AgentSummary, int, error) {
	all := []store.AgentSummary{
		{
			AgentID:       "11111111-1111-4111-8111-111111111111",
			AgentName:     "research-agent",
			AgentType:     "production",
			ClientType:    "flightdeck_sensor",
			UserName:      "svc-research",
			Hostname:      "worker-1",
			FirstSeenAt:   time.Now().Add(-time.Hour),
			LastSeenAt:    time.Now(),
			TotalSessions: 2,
			TotalTokens:   5000,
			State:         "active",
		},
		{
			AgentID:       "22222222-2222-4222-8222-222222222222",
			AgentName:     "dev-helper",
			AgentType:     "coding",
			ClientType:    "claude_code",
			UserName:      "alice",
			Hostname:      "laptop-1",
			FirstSeenAt:   time.Now().Add(-time.Hour),
			LastSeenAt:    time.Now(),
			TotalSessions: 1,
			TotalTokens:   1000,
			State:         "active",
		},
	}

	switch agentType {
	case "":
		return all, len(all), nil
	default:
		var filtered []store.AgentSummary
		for _, a := range all {
			if a.AgentType == agentType {
				filtered = append(filtered, a)
			}
		}
		return filtered, len(filtered), nil
	}
}

func (m *mockStore) GetSession(_ context.Context, id string) (*store.Session, error) {
	if id == unknownID {
		return nil, nil
	}
	if id == reapedSessionID {
		return &store.Session{
			SessionID: id, Flavor: "test", State: "closed",
			StartedAt: time.Now(), LastSeenAt: time.Now(),
			CloseReasons: []string{"orphan_timeout"},
		}, nil
	}
	if id == captureOnSessionID {
		on := true
		return &store.Session{
			SessionID: id, Flavor: "test", State: "closed",
			StartedAt: time.Now(), LastSeenAt: time.Now(),
			CapturePrompts: &on,
		}, nil
	}
	if id == policySessionID {
		limit := int64(100000)
		warn := 80
		block := 100
		return &store.Session{
			SessionID: id, Flavor: "test-flavor", State: "active",
			StartedAt: time.Now(), LastSeenAt: time.Now(),
			PolicyTokenLimit: &limit, WarnAtPct: &warn, BlockAtPct: &block,
		}, nil
	}
	sess := &store.Session{SessionID: id, Flavor: "test", State: "active", StartedAt: time.Now(), LastSeenAt: time.Now()}
	// Check for pending directives in mock
	for _, d := range m.directives {
		if d.DeliveredAt == nil && (d.SessionID != nil && *d.SessionID == id) {
			sess.HasPendingDirective = true
			break
		}
	}
	return sess, nil
}

func (m *mockStore) GetSessionEvents(_ context.Context, _ string, limit int) ([]store.Event, error) {
	m.lastSessionEventsLimit = limit
	if m.sessionEventsNone {
		return nil, nil
	}
	events := []store.Event{
		{ID: "e1", EventType: "session_start", OccurredAt: time.Now().Add(-time.Minute)},
		{ID: "e2", EventType: "post_call", OccurredAt: time.Now()},
	}
	// Mirror production semantics: limit <= 0 returns everything;
	// limit > 0 returns the N newest (here the tail) still in ASC
	// order so assertions on ordering match the real store.
	if limit > 0 && limit < len(events) {
		events = events[len(events)-limit:]
	}
	return events, nil
}

func (m *mockStore) GetSessionTurns(_ context.Context, params store.TurnsParams) (*store.SessionTurns, error) {
	return &store.SessionTurns{SessionID: params.SessionID}, nil
}

func (m *mockStore) GetEvent(_ context.Context, eventID string) (*store.Event, error) {
	// Synthesize a minimal event keyed on the requested id so hub
	// tests can assert that GetEvent-by-PK is actually called. Mirror
	// the shape returned by the real Store.GetEvent: (nil, nil) means
	// "not found" (caller skips broadcast per D-hub-race defensive
	// path), otherwise a populated Event.
	if eventID == "" || eventID == "missing" {
		return nil, nil
	}
	return &store.Event{
		ID:         eventID,
		SessionID:  testSessionID,
		EventType:  "post_call",
		OccurredAt: time.Now(),
	}, nil
}

func (m *mockStore) GetSessionAttachments(_ context.Context, _ string) ([]time.Time, error) {
	return nil, nil
}

func (m *mockStore) GetEventContent(_ context.Context, eventID string) (*store.EventContent, error) {
	switch eventID {
	case contentEventID:
		return &store.EventContent{
			EventID:      eventID,
			SessionID:    testSessionID,
			Provider:     "openai",
			Model:        "gpt-4",
			SystemPrompt: "You are a helpful assistant.",
			Messages:     []any{map[string]any{"role": "user", "content": "hello"}},
			Tools:        nil,
			Response:     map[string]any{"role": "assistant", "content": "hi"},
			CapturedAt:   time.Now(),
		}, nil
	case systemBlocksEventID:
		// As the store decodes a system_blocks column.
		return &store.EventContent{
			EventID:   eventID,
			SessionID: testSessionID,
			Provider:  "anthropic",
			Model:     "claude-haiku-4-5",
			SystemPrompt: []any{
				map[string]any{"type": "text", "text": "You are terse.", "cache_control": map[string]any{"type": "ephemeral"}},
				map[string]any{"type": "text", "text": "Answer in one word."},
			},
			Messages:   []any{map[string]any{"role": "user", "content": "hello"}},
			Response:   map[string]any{"content": []any{}},
			CapturedAt: time.Now(),
		}, nil
	}
	return nil, nil
}

func (m *mockStore) GetEffectivePolicy(_ context.Context, flavor, _ string) (*store.Policy, error) {
	if flavor == "test-flavor" {
		limit := int64(10000)
		warn := 80
		return &store.Policy{
			ID: testPolicyID, Scope: "flavor", ScopeValue: "test-flavor",
			TokenLimit: &limit, WarnAtPct: &warn,
		}, nil
	}
	if flavor == "org-fallback-flavor" {
		// No flavor policy exists, but an org-scoped policy does
		limit := int64(50000)
		return &store.Policy{
			ID: "pol-org", Scope: "org", ScopeValue: "",
			TokenLimit: &limit,
		}, nil
	}
	return nil, nil
}

func (m *mockStore) GetPolicies(_ context.Context) ([]store.Policy, error) {
	if m.policies == nil {
		return []store.Policy{}, nil
	}
	return m.policies, nil
}

func (m *mockStore) DegradeTargets(_ context.Context) ([]store.PricedModel, error) {
	return m.degradeTargets, nil
}

func (m *mockStore) IsDegradeTarget(_ context.Context, modelID string) (bool, error) {
	if m.degradeTargetErr != nil {
		return false, m.degradeTargetErr
	}
	for _, d := range m.degradeTargets {
		if d.ModelID == modelID {
			return true, nil
		}
	}
	return false, nil
}

func (m *mockStore) GetPolicyByID(_ context.Context, id string) (*store.Policy, error) {
	for i := range m.policies {
		if m.policies[i].ID == id {
			return &m.policies[i], nil
		}
	}
	return nil, nil
}

func (m *mockStore) UpsertPolicy(_ context.Context, p store.Policy) (*store.Policy, error) {
	p.ID = "new-pol-id"
	p.CreatedAt = time.Now()
	p.UpdatedAt = time.Now()
	m.policies = append(m.policies, p)
	return &p, nil
}

func (m *mockStore) UpdatePolicy(_ context.Context, id string, p store.Policy) (*store.Policy, error) {
	for i := range m.policies {
		if m.policies[i].ID == id {
			p.ID = id
			p.CreatedAt = m.policies[i].CreatedAt
			p.UpdatedAt = time.Now()
			m.policies[i] = p
			return &p, nil
		}
	}
	return nil, store.ErrPolicyNotFound
}

func (m *mockStore) DeletePolicy(_ context.Context, id string) error {
	for i, p := range m.policies {
		if p.ID == id {
			m.policies = append(m.policies[:i], m.policies[i+1:]...)
			return nil
		}
	}
	return store.ErrPolicyNotFound
}

// --- Token CRUD ---

func (m *mockStore) ListAccessTokens(_ context.Context) ([]store.AccessTokenRow, error) {
	return append([]store.AccessTokenRow(nil), m.tokens...), nil
}

func (m *mockStore) CreateAccessToken(_ context.Context, name string) (*store.CreatedAccessTokenResponse, error) {
	if name == "" {
		return nil, store.ErrAccessTokenNameRequired
	}
	created := &store.CreatedAccessTokenResponse{
		ID:        fmt.Sprintf("tok-%d", len(m.tokens)+1),
		Name:      name,
		Prefix:    "ftd_mock",
		RawToken:  "ftd_mock" + name,
		CreatedAt: time.Now(),
	}
	m.tokens = append(m.tokens, store.AccessTokenRow{
		ID: created.ID, Name: name, Prefix: created.Prefix, CreatedAt: created.CreatedAt,
	})
	return created, nil
}

func (m *mockStore) DeleteAccessToken(_ context.Context, id string) error {
	for i, t := range m.tokens {
		if t.ID == id {
			if t.Name == "Development Token" {
				return store.ErrDevAccessTokenProtected
			}
			m.tokens = append(m.tokens[:i], m.tokens[i+1:]...)
			return nil
		}
	}
	return store.ErrAccessTokenNotFound
}

func (m *mockStore) RenameAccessToken(_ context.Context, id, newName string) (*store.AccessTokenRow, error) {
	if newName == "" {
		return nil, store.ErrAccessTokenNameRequired
	}
	for i := range m.tokens {
		if m.tokens[i].ID == id {
			if m.tokens[i].Name == "Development Token" {
				return nil, store.ErrDevAccessTokenProtected
			}
			m.tokens[i].Name = newName
			out := m.tokens[i]
			return &out, nil
		}
	}
	return nil, store.ErrAccessTokenNotFound
}

func (m *mockStore) CreateDirective(_ context.Context, d store.Directive) (*store.Directive, error) {
	if m.createDirectiveErr != nil {
		return nil, m.createDirectiveErr
	}
	d.ID = "dir-new-id"
	d.IssuedBy = "dashboard"
	d.IssuedAt = time.Now()
	m.directives = append(m.directives, d)
	return &d, nil
}

func (m *mockStore) GetDirectiveTargetsForAgent(_ context.Context, q store.AgentDirectiveTargetQuery) ([]string, error) {
	m.lastAgentTargetQuery = &q
	var ids []string
	for _, run := range m.agentRuns[q.AgentID] {
		if q.Flavor != "" && run.flavor != q.Flavor {
			continue
		}
		ids = append(ids, run.sessionID)
	}
	return ids, nil
}

func (m *mockStore) CreateDirectives(_ context.Context, tmpl store.Directive, sessionIDs []string) ([]store.Directive, error) {
	if m.createDirectivesErr != nil {
		return nil, m.createDirectivesErr
	}
	created := make([]store.Directive, 0, len(sessionIDs))
	for i, sid := range sessionIDs {
		d := tmpl
		d.ID = fmt.Sprintf("dir-%d", i+1)
		d.SessionID = &sid
		d.IssuedBy = "dashboard"
		d.IssuedAt = time.Now()
		created = append(created, d)
	}
	m.directives = append(m.directives, created...)
	return created, nil
}

func (m *mockStore) GetActiveSessionIDsByFlavor(_ context.Context, flavor string) ([]string, error) {
	return mockLiveSessions(flavor, true), nil
}

func (m *mockStore) GetCustomDirectiveTargetsForFlavor(_ context.Context, flavor string) ([]string, error) {
	return mockLiveSessions(flavor, false), nil
}

var mockParentSessionID = "s4"

func mockLiveSessions(flavor string, subAgents bool) []string {
	fixture := map[string][]store.Session{
		"research-agent": {
			{SessionID: "s1", State: "active"},
			{SessionID: "s2", State: "closed"},
		},
		// Live sub-agents only; crew-agent also has a live root.
		"sub-agents-only": {
			{SessionID: "s3", State: "active", ParentSessionID: &mockParentSessionID},
		},
		"crew-agent": {
			{SessionID: "s4", State: "active"},
			{SessionID: "s5", State: "idle", ParentSessionID: &mockParentSessionID},
		},
	}
	var ids []string
	for _, s := range fixture[flavor] {
		if (s.State == "active" || s.State == "idle") && (subAgents || s.ParentSessionID == nil) {
			ids = append(ids, s.SessionID)
		}
	}
	return ids
}

func (m *mockStore) Search(_ context.Context, query string) (*store.SearchResults, error) {
	m.lastSearchQuery = query
	if query == "no-match" {
		return &store.SearchResults{
			Agents: []store.SearchResultAgent{}, Sessions: []store.SearchResultSession{}, Events: []store.SearchResultEvent{},
		}, nil
	}
	return &store.SearchResults{
		Agents: []store.SearchResultAgent{{AgentName: "test-agent", AgentType: "production", LastSeen: "2026-04-08"}},
		Sessions: []store.SearchResultSession{{
			SessionID: "s1", Flavor: "test-agent", Host: "host-1", State: "active", StartedAt: "2026-04-08",
			Model: "claude-sonnet-4-6", TokensUsed: 3000, Context: map[string]interface{}{"os": "Linux", "hostname": "host-1"},
		}},
		Events: []store.SearchResultEvent{{EventID: "e1", SessionID: "s1", EventType: "post_call", ToolName: "search", Model: "claude", OccurredAt: "2026-04-08"}},
	}, nil
}

func (m *mockStore) GetSessions(_ context.Context, params store.SessionsParams) (*store.SessionsResponse, error) {
	paramsCopy := params
	m.lastSessionsParams = &paramsCopy
	sessions := []store.SessionListItem{
		{SessionID: "s1", Flavor: "research-agent", State: "active", StartedAt: time.Now(), TokensUsed: 3000, Context: map[string]interface{}{"os": "Linux"}},
		{SessionID: "s2", Flavor: "research-agent", State: "closed", StartedAt: time.Now().Add(-time.Hour), TokensUsed: 2000, Context: map[string]interface{}{"os": "Darwin"}},
		{SessionID: "s3", Flavor: "dev-helper", State: "active", StartedAt: time.Now(), TokensUsed: 1000, Context: map[string]interface{}{}},
	}
	// Apply query filter (simple substring match for mock)
	if params.Query != "" {
		var filtered []store.SessionListItem
		for _, s := range sessions {
			if strings.Contains(strings.ToLower(s.Flavor), strings.ToLower(params.Query)) ||
				strings.Contains(strings.ToLower(s.State), strings.ToLower(params.Query)) {
				filtered = append(filtered, s)
			}
		}
		sessions = filtered
	}
	// Apply state filter
	if len(params.States) > 0 {
		stateSet := make(map[string]bool)
		for _, st := range params.States {
			stateSet[st] = true
		}
		var filtered []store.SessionListItem
		for _, s := range sessions {
			if stateSet[s.State] {
				filtered = append(filtered, s)
			}
		}
		sessions = filtered
	}
	if sessions == nil {
		sessions = []store.SessionListItem{}
	}
	total := len(sessions)
	end := params.Offset + params.Limit
	if end > total {
		end = total
	}
	start := params.Offset
	if start > total {
		start = total
	}
	page := sessions[start:end]
	return &store.SessionsResponse{
		Sessions: page,
		Total:    total,
		Limit:    params.Limit,
		Offset:   params.Offset,
		HasMore:  params.Offset+params.Limit <= total,
	}, nil
}

func (m *mockStore) GetEvents(_ context.Context, params store.EventsParams) (*store.EventsResponse, error) {
	paramsCopy := params
	m.lastEventsParams = &paramsCopy
	events := []store.Event{
		{ID: "e1", SessionID: "s1", Flavor: "test-agent", EventType: "post_call", HasContent: false, OccurredAt: time.Now()},
		{ID: "e2", SessionID: "s1", Flavor: "test-agent", EventType: "tool_call", HasContent: false, OccurredAt: time.Now()},
	}
	// Apply filters
	var filtered []store.Event
	for _, e := range events {
		if params.Flavor != "" && e.Flavor != params.Flavor {
			continue
		}
		if len(params.EventTypes) > 0 {
			matched := false
			for _, et := range params.EventTypes {
				if e.EventType == et {
					matched = true
					break
				}
			}
			if !matched {
				continue
			}
		}
		filtered = append(filtered, e)
	}
	if filtered == nil {
		filtered = []store.Event{}
	}
	end := params.Offset + params.Limit
	if end > len(filtered) {
		end = len(filtered)
	}
	start := params.Offset
	if start > len(filtered) {
		start = len(filtered)
	}
	page := filtered[start:end]
	return &store.EventsResponse{
		Events: page,
		Total:  len(filtered),
		Limit:  params.Limit,
		Offset: params.Offset,
		// Mirror the production formula in store/events.go so the
		// mock cannot drift from real semantics under future test
		// changes. See the GetEvents godoc for the rationale.
		HasMore: params.Offset+params.Limit <= len(filtered),
	}, nil
}

func (m *mockStore) GetEventFacets(_ context.Context, _ store.EventsParams) (*store.EventFacets, error) {
	return &store.EventFacets{}, nil
}

func (m *mockStore) SyncDirectives(_ context.Context, flavor string, fingerprints []string) ([]string, error) {
	found := make(map[string]bool)
	for _, cd := range m.customDirectives {
		if cd.Flavor != flavor {
			continue
		}
		found[cd.Fingerprint] = true
	}
	var unknown []string
	for _, fp := range fingerprints {
		if !found[fp] {
			unknown = append(unknown, fp)
		}
	}
	if unknown == nil {
		unknown = []string{}
	}
	return unknown, nil
}

func (m *mockStore) RegisterDirectives(_ context.Context, directives []store.CustomDirective) error {
	for _, d := range directives {
		d.ID = "cd-new-id"
		d.RegisteredAt = time.Now()
		d.LastSeenAt = time.Now()
		m.customDirectives = append(m.customDirectives, d)
	}
	return nil
}

func (m *mockStore) GetCustomDirectives(_ context.Context, flavor string) ([]store.CustomDirective, error) {
	if flavor == "" {
		if m.customDirectives == nil {
			return []store.CustomDirective{}, nil
		}
		return m.customDirectives, nil
	}
	var result []store.CustomDirective
	for _, cd := range m.customDirectives {
		if cd.Flavor == flavor {
			result = append(result, cd)
		}
	}
	if result == nil {
		result = []store.CustomDirective{}
	}
	return result, nil
}

func (m *mockStore) DeleteCustomDirectivesByNamePrefix(_ context.Context, namePrefix string) (int64, error) {
	if namePrefix == "" {
		return 0, nil
	}
	kept := make([]store.CustomDirective, 0, len(m.customDirectives))
	var deleted int64
	for _, cd := range m.customDirectives {
		if len(cd.Name) >= len(namePrefix) && cd.Name[:len(namePrefix)] == namePrefix {
			deleted++
			continue
		}
		kept = append(kept, cd)
	}
	m.customDirectives = kept
	return deleted, nil
}

func (m *mockStore) CustomDirectiveExists(_ context.Context, fingerprint, flavor string) (bool, error) {
	for _, cd := range m.customDirectives {
		if cd.Fingerprint != fingerprint {
			continue
		}
		if flavor != "" && cd.Flavor != flavor {
			continue
		}
		return true, nil
	}
	return false, nil
}

func (m *mockStore) QueryAnalytics(_ context.Context, params store.AnalyticsParams) (*store.AnalyticsResponse, error) {
	return &store.AnalyticsResponse{
		Metric:      params.Metric,
		GroupBy:     params.GroupBy,
		Range:       params.Range,
		Granularity: params.Granularity,
		Series: []store.AnalyticsSeries{
			{Dimension: "research-agent", Total: 5000, Data: []store.DataPoint{{Date: "2026-04-01", Value: 5000}}},
		},
		Totals: store.AnalyticsTotals{GrandTotal: 5000, PeriodChangePct: 10.0},
	}, nil
}

// ListAgents records the params it was called with and returns the
// preconfigured result. Tests that don't set “agentListResult“
// get an empty response shape.
func (m *mockStore) ListAgents(_ context.Context, params store.AgentListParams) (*store.AgentListResponse, error) {
	m.lastAgentListParams = &params
	if m.agentListErr != nil {
		return nil, m.agentListErr
	}
	if m.agentListResult != nil {
		return m.agentListResult, nil
	}
	return &store.AgentListResponse{
		Agents: []store.AgentSummary{},
		Total:  0,
		Limit:  params.Limit,
		Offset: params.Offset,
	}, nil
}

// GetAgentState is only read by the WebSocket hub, which these handler
// tests do not drive.
func (m *mockStore) GetAgentState(_ context.Context, _ string) (string, error) {
	return "", nil
}

// GetAgentByID consults “agentsByID“ and returns the match or
// nil when the id is absent. Tests set “agentByIDErr“ to simulate
// a DB failure.
func (m *mockStore) GetAgentByID(_ context.Context, agentID string) (*store.AgentSummary, error) {
	m.lastAgentByIDArg = agentID
	if m.agentByIDErr != nil {
		return nil, m.agentByIDErr
	}
	if m.agentsByID == nil {
		return nil, nil
	}
	return m.agentsByID[agentID], nil
}

// AgentSummary returns an empty summary so the broader handler
// test suite continues to satisfy the Querier interface. The
// per-agent summary endpoint has its own dedicated tests in
// agent_summary_test.go; tests that need a specific payload
// either swap a purpose-built stub or extend this method.
func (m *mockStore) AgentSummary(
	_ context.Context, params store.AgentSummaryParams,
) (*store.AgentSummaryResponse, error) {
	return &store.AgentSummaryResponse{
		AgentID: params.AgentID,
		Period:  params.Period,
		Bucket:  params.Bucket,
		Series:  []store.AgentSummarySeriesPoint{},
	}, nil
}

// ListAgentFamilies returns an empty listing; agent_families_test.go
// tests the endpoint.
func (m *mockStore) ListAgentFamilies(
	_ context.Context, params store.AgentFamiliesParams,
) (*store.AgentFamiliesResponse, error) {
	return &store.AgentFamiliesResponse{Agents: []store.AgentFamilyRow{}, Limit: params.Limit}, nil
}

// AgentSummaries returns no summaries; agent_summary_test.go tests the
// endpoint.
func (m *mockStore) AgentSummaries(
	_ context.Context, _ []string, period, bucket string,
) (*store.AgentSummariesResponse, error) {
	return &store.AgentSummariesResponse{Period: period, Bucket: bucket, Summaries: []store.AgentSummaryResponse{}}, nil
}

// ReconcileAgents is a no-op mock: the admin-reconcile handler tests
// set “m.reconcileResult“ / “m.reconcileErr“ per-test (see the
// reconcile handler tests below) and ignore the context. Tests that
// don't exercise the reconcile path get a zero-agents response.
func (m *mockStore) ReconcileAgents(
	_ context.Context,
	orphanThreshold time.Duration,
) (*store.ReconcileResult, error) {
	m.lastReconcileOrphanThreshold = orphanThreshold
	if m.reconcileErr != nil {
		return nil, m.reconcileErr
	}
	if m.reconcileResult != nil {
		return m.reconcileResult, nil
	}
	return &store.ReconcileResult{
		AgentsScanned:   0,
		AgentsUpdated:   0,
		CountersUpdated: map[string]int{},
		AgentsDeleted:   0,
		DeleteThreshold: "",
		DurationMs:      0,
		Errors:          []string{},
	}, nil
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
	if body["service"] != "api" {
		t.Errorf("expected service=api, got %s", body["service"])
	}
}

func TestFleetHandler_ReturnsAgents(t *testing.T) {
	s := &mockStore{}
	handler := handlers.FleetHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/fleet", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	agents, ok := resp["agents"].([]any)
	if !ok || len(agents) != 2 {
		t.Errorf("expected 2 agents, got %v", resp["agents"])
	}
}

func TestFleetHandler_FilterByAgentType_Coding(t *testing.T) {
	s := &mockStore{}
	handler := handlers.FleetHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/fleet?agent_type=coding", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	agents, ok := resp["agents"].([]any)
	if !ok || len(agents) != 1 {
		t.Errorf("expected 1 coding agent, got %d", len(agents))
	}
	if len(agents) > 0 {
		fm := agents[0].(map[string]any)
		if fm["agent_type"] != "coding" {
			t.Errorf("expected agent_type=coding, got %v", fm["agent_type"])
		}
	}
}

func TestFleetHandler_FilterByAgentType_Production(t *testing.T) {
	s := &mockStore{}
	handler := handlers.FleetHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/fleet?agent_type=production", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	agents, ok := resp["agents"].([]any)
	if !ok || len(agents) != 1 {
		t.Errorf("expected 1 production agent, got %d", len(agents))
	}
	if len(agents) > 0 {
		fm := agents[0].(map[string]any)
		if fm["agent_type"] != "production" {
			t.Errorf("expected agent_type=production, got %v", fm["agent_type"])
		}
	}
}

func TestGetFleetIncludesContextFacets(t *testing.T) {
	// The fleet handler must surface the runtime context facets that
	// the API store aggregates from sessions.context (JSONB). The
	// dashboard's CONTEXT sidebar reads this map -- a missing or
	// silently-empty `context_facets` field would break filtering.
	s := &mockStore{
		contextFacets: map[string][]store.ContextFacetValue{
			"orchestration": {
				{Value: "kubernetes", Count: 3},
				{Value: "docker", Count: 1},
			},
			"hostname": {
				{Value: "host-1", Count: 2},
			},
		},
	}
	handler := handlers.FleetHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/fleet", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	facets, ok := resp["context_facets"].(map[string]any)
	if !ok {
		t.Fatalf("expected context_facets object, got %T", resp["context_facets"])
	}
	if _, ok := facets["orchestration"]; !ok {
		t.Errorf("expected orchestration facet in response, got keys: %v", facets)
	}
	orch, _ := facets["orchestration"].([]any)
	if len(orch) != 2 {
		t.Errorf("expected 2 orchestration values, got %d", len(orch))
	}
}

func TestGetFleetFacetsErrorDoesNotFail(t *testing.T) {
	// A failure inside GetContextFacets must NOT fail the entire fleet
	// request -- facets are best-effort. The handler logs the error
	// and returns an empty facet map, the rest of the response is
	// unaffected.
	s := &mockStore{
		contextFacetsErr: store.ErrPolicyNotFound,
	}
	handler := handlers.FleetHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/fleet", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200 even with facets error, got %d", w.Code)
	}
	var resp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if _, ok := resp["agents"].([]any); !ok {
		t.Errorf("expected agents array, got %T", resp["agents"])
	}
	facets, ok := resp["context_facets"].(map[string]any)
	if !ok {
		t.Fatalf("expected context_facets object even on error, got %T", resp["context_facets"])
	}
	if len(facets) != 0 {
		t.Errorf("expected empty context_facets on error, got %v", facets)
	}
}

func TestSessionsHandler_ReturnsEventsInOrder(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+testSessionID, nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	events, ok := resp["events"].([]any)
	if !ok || len(events) != 2 {
		t.Errorf("expected 2 events, got %v", resp["events"])
	}
}

// The session detail response must always include the
// "attachments" key -- empty array for sessions that have only ever
// run once, chronological list of ISO-8601 timestamps otherwise.
// Missing key is a contract break; the dashboard relies on it to mark
// each re-attachment's session_start.
func TestSessionsHandler_IncludesAttachmentsArray(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+testSessionID, nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d (body=%s)", w.Code, w.Body.String())
	}
	var resp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("invalid JSON: %v body=%s", err, w.Body.String())
	}
	att, ok := resp["attachments"]
	if !ok {
		t.Fatalf("response missing attachments key: %s", w.Body.String())
	}
	// Must be an array, not null. encoding/json emits null for a nil
	// Go slice, which breaks the frontend. SessionsHandler normalises
	// to []time.Time{} before encoding to guarantee "[]" on the wire.
	arr, ok := att.([]any)
	if !ok {
		t.Fatalf("attachments is not a JSON array: %T %v", att, att)
	}
	if len(arr) != 0 {
		t.Errorf("expected empty attachments for mock store, got %v", arr)
	}
}

// The run drawer and the live stream's session row both come from
// GetSession; close_reasons rides on it so the swimlane can tell a run
// the orphan-timeout reaper closed.
func TestSessionsHandler_SessionCarriesCloseReasons(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+reapedSessionID, nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d (body=%s)", w.Code, w.Body.String())
	}
	var resp struct {
		Session struct {
			CloseReasons []string `json:"close_reasons"`
		} `json:"session"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("invalid JSON: %v body=%s", err, w.Body.String())
	}
	if len(resp.Session.CloseReasons) != 1 || resp.Session.CloseReasons[0] != "orphan_timeout" {
		t.Errorf("session.close_reasons = %v, want [orphan_timeout]", resp.Session.CloseReasons)
	}
}

// The Prompts tab tells a capture-off run from a capture-on run that
// stored no content by the session's stored posture: capture_prompts
// is on the session detail as stored, true, false or null, and is
// always present (never omitted) so null reads as "not declared".
func TestSessionsHandler_SessionCarriesCapturePrompts(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	for _, tc := range []struct {
		id   string
		want string
	}{
		{captureOnSessionID, `"capture_prompts":true`},
		{plainSessionID, `"capture_prompts":null`},
	} {
		req := httptest.NewRequest("GET", "/v1/sessions/"+tc.id, nil)
		w := httptest.NewRecorder()
		handler(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: expected 200, got %d (body=%s)", tc.id, w.Code, w.Body.String())
		}
		var resp struct {
			Session map[string]json.RawMessage `json:"session"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("%s: invalid JSON: %v body=%s", tc.id, err, w.Body.String())
		}
		raw, ok := resp.Session["capture_prompts"]
		if !ok {
			t.Fatalf("%s: session lacks capture_prompts: %s", tc.id, w.Body.String())
		}
		if got := `"capture_prompts":` + string(raw); got != tc.want {
			t.Errorf("%s: %s, want %s", tc.id, got, tc.want)
		}
	}
}

func TestSessionsHandler_UnknownID_Returns404(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+unknownID, nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusNotFound {
		t.Errorf("expected 404, got %d", w.Code)
	}
}

// Drawer pagination: without events_limit the handler must pass
// limit=0 to the store so the full session history is returned.
// Guards against a regression where a future default silently caps
// the payload and breaks non-drawer callers.
func TestSessionsHandler_NoEventsLimit_PassesZeroToStore(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+testSessionID, nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if s.lastSessionEventsLimit != 0 {
		t.Errorf("expected store to receive limit=0 when events_limit is absent, got %d", s.lastSessionEventsLimit)
	}
}

// events_limit is threaded through to the store and produces a
// payload still sorted ASC so the drawer's "reverse for newest-first
// display" pattern stays correct.
func TestSessionsHandler_EventsLimit_PassesThroughAndSortsAsc(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+testSessionID+"?events_limit=1", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if s.lastSessionEventsLimit != 1 {
		t.Errorf("expected store to receive limit=1, got %d", s.lastSessionEventsLimit)
	}

	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	events, ok := resp["events"].([]any)
	if !ok {
		t.Fatalf("expected events array, got %T", resp["events"])
	}
	if len(events) != 1 {
		t.Fatalf("expected 1 event, got %d", len(events))
	}
	// Mock keeps the tail (newest) when limit=1 and emits it in ASC
	// order. Verify the handler didn't reverse or otherwise reshape.
	first := events[0].(map[string]any)
	if first["event_type"] != "post_call" {
		t.Errorf("expected newest event (post_call), got %v", first["event_type"])
	}
}

func TestSessionsHandler_EventsLimit_Zero_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+testSessionID+"?events_limit=0", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for events_limit=0, got %d", w.Code)
	}
}

func TestSessionsHandler_EventsLimit_Negative_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+testSessionID+"?events_limit=-5", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for negative events_limit, got %d", w.Code)
	}
}

func TestSessionsHandler_EventsLimit_ExceedsMax_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+testSessionID+"?events_limit=99999", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for events_limit>1000, got %d", w.Code)
	}
}

func TestSessionsHandler_EventsLimit_NonNumeric_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+testSessionID+"?events_limit=abc", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for non-numeric events_limit, got %d", w.Code)
	}
}

// hijackProbe calls onHijack when the WebSocket upgrade takes the
// connection over, the last step before it answers 101.
type hijackProbe struct {
	http.ResponseWriter
	onHijack func()
}

func (p hijackProbe) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	p.onHijack()
	return http.NewResponseController(p.ResponseWriter).Hijack()
}

// clientHeldTimeout bounds the wait for the hub to hold the client while
// the upgrade is held back. The hub adds it within microseconds of the
// registration; two seconds is margin for a loaded machine.
const clientHeldTimeout = 2 * time.Second

// A client whose stream has opened is in the hub already: the hub has it
// before the 101 is sent, so nothing broadcast after the client sees the
// open socket can miss it. The probe holds the upgrade back until the hub
// has the client, which never happens when the handler registers it only
// after the upgrade.
func TestStreamHandler_ReceivesBroadcast(t *testing.T) {
	hub := ws.NewHub(&mockStore{})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go hub.Run(ctx)
	go hub.ListenNotify(ctx, storage.NewInProcessBus())

	heldBeforeUpgrade := make(chan bool, 1)
	probe := func() {
		deadline := time.Now().Add(clientHeldTimeout)
		for hub.ClientCount() == 0 && time.Now().Before(deadline) {
			time.Sleep(time.Millisecond)
		}
		heldBeforeUpgrade <- hub.ClientCount() == 1
	}
	stream := handlers.StreamHandler(hub, nil)
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/stream", func(w http.ResponseWriter, r *http.Request) {
		stream(hijackProbe{w, probe}, r)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	wsURL := "ws" + srv.URL[4:] + "/v1/stream"
	conn, _, err := websocket.DefaultDialer.Dial(wsURL, nil)
	if err != nil {
		t.Fatalf("ws dial: %v", err)
	}
	defer func() { _ = conn.Close() }()

	if !<-heldBeforeUpgrade {
		t.Fatal("the upgrade was answered before the hub had the client")
	}

	hub.Broadcast([]byte(`{"type":"session_update"}`))

	_ = conn.SetReadDeadline(time.Now().Add(time.Second))
	_, msg, err := conn.ReadMessage()
	if err != nil {
		t.Fatalf("read: %v", err)
	}
	if string(msg) != `{"type":"session_update"}` {
		t.Errorf("expected broadcast message, got %s", msg)
	}
}

// streamWait is how long the API documents that an upgrade waits for the
// hub (streamReadyTimeout in the handlers package).
const streamWait = 10 * time.Second

// While the hub is not subscribed to the fleet notifications the upgrade
// waits, and is refused with 503 once streamWait has passed. The clock is
// the synctest bubble's.
func TestStreamHandler_RefusesWhileTheHubIsNotSubscribed(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		hub := ws.NewHub(&mockStore{})
		go hub.Run(t.Context())
		w := httptest.NewRecorder()
		begin := time.Now()
		handlers.StreamHandler(hub, nil)(w, httptest.NewRequest("GET", "/v1/stream", nil))
		if waited := time.Since(begin); waited != streamWait {
			t.Errorf("refused after %s, want %s", waited, streamWait)
		}
		if w.Code != http.StatusServiceUnavailable {
			t.Errorf("status %d, want 503", w.Code)
		}
		if body := strings.TrimSpace(w.Body.String()); body != `{"error":"live updates are not ready"}` {
			t.Errorf("body %s", body)
		}
	})
}

// A request the upgrade refuses leaves no client in the hub.
func TestStreamHandler_ARefusedHandshakeLeavesNoClient(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		hub := ws.NewHub(&mockStore{})
		go hub.Run(t.Context())
		go hub.ListenNotify(t.Context(), storage.NewInProcessBus())
		w := httptest.NewRecorder()
		handlers.StreamHandler(hub, nil)(w, httptest.NewRequest("GET", "/v1/stream", nil))
		if w.Code != http.StatusBadRequest {
			t.Errorf("status %d, want 400", w.Code)
		}
		synctest.Wait()
		if n := hub.ClientCount(); n != 0 {
			t.Errorf("%d clients in the hub after a refused handshake, want 0", n)
		}
	})
}

// pipeConn hands the upgrade one end of an in-memory connection, so that a
// stream runs inside a synctest bubble, on its clock. A write on it ends
// when the other end has read it, as on a connection whose buffers are full.
type pipeConn struct {
	http.ResponseWriter
	conn net.Conn
}

func (p pipeConn) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	return p.conn, bufio.NewReadWriter(bufio.NewReader(p.conn), bufio.NewWriter(p.conn)), nil
}

// openStream opens a stream of the hub over an in-memory connection and
// returns the client's end once the upgrade is answered, with a channel
// that is closed when the handler has returned.
func openStream(t *testing.T, hub *ws.Hub) (*websocket.Conn, <-chan struct{}) {
	t.Helper()
	ended := make(chan struct{})
	dialer := websocket.Dialer{NetDialContext: func(context.Context, string, string) (net.Conn, error) {
		client, server := net.Pipe()
		go func() {
			defer close(ended)
			req, err := http.ReadRequest(bufio.NewReader(server))
			if err != nil {
				t.Errorf("read the handshake: %v", err)
				return
			}
			handlers.StreamHandler(hub, nil)(pipeConn{httptest.NewRecorder(), server}, req)
		}()
		return client, nil
	}}
	conn, _, err := dialer.Dial("ws://hub.test/v1/stream", nil)
	if err != nil {
		t.Fatalf("open the stream: %v", err)
	}
	return conn, ended
}

// losableBus is an in-process bus whose current subscription lose ends, as
// a dropped LISTEN connection ends one on Postgres.
type losableBus struct {
	*storage.InProcessBus
	lose context.CancelFunc
}

func (b *losableBus) Subscribe(ctx context.Context, channel string) (<-chan string, error) {
	ctx, b.lose = context.WithCancel(ctx)
	return b.InProcessBus.Subscribe(ctx, channel)
}

// resubscribeDelay is how long the hub waits before it subscribes again
// (notifyReconnectDelay in the ws package).
const resubscribeDelay = 3 * time.Second

// A stream that is open when the hub loses its subscription would miss what
// is announced until the next one, so it is closed with a code and a reason
// that say so. The client that comes back is let in once the hub is
// subscribed again, and hears the next change. The clock is the synctest
// bubble's.
func TestStreamHandler_ALostSubscriptionClosesTheStream(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		hub := ws.NewHub(&mockStore{})
		bus := &losableBus{InProcessBus: storage.NewInProcessBus()}
		go hub.Run(t.Context())
		go hub.ListenNotify(t.Context(), bus)
		conn, ended := openStream(t, hub)

		bus.lose()
		_, msg, err := conn.ReadMessage()
		var closed *websocket.CloseError
		if !errors.As(err, &closed) || closed.Code != websocket.CloseServiceRestart ||
			closed.Text != "live updates were interrupted; reconnect and load again" {
			t.Fatalf("read %q, %v; want the close frame of a lost subscription", msg, err)
		}
		<-ended // the server's side is closed too

		lost := time.Now()
		again, _ := openStream(t, hub)
		defer func() { _ = again.Close() }()
		if waited := time.Since(lost); waited != resubscribeDelay {
			t.Errorf("the client was let in again after %s, want %s", waited, resubscribeDelay)
		}
		if err := bus.Publish(t.Context(), store.NotifyChannel, store.NotifyDirectiveRegistered); err != nil {
			t.Fatal(err)
		}
		if _, msg, err := again.ReadMessage(); err != nil || string(msg) != `{"type":"directives_changed"}` {
			t.Errorf("read %q, %v; want the change announced after the stream reopened", msg, err)
		}
	})
}

// streamWriteTimeout is how long the API documents that one message of a
// stream may take to be written (writeTimeout in the ws package).
const streamWriteTimeout = 10 * time.Second

// A client that stops reading is let go once a message has waited
// streamWriteTimeout to be written: its connection is closed, its handler
// returns and the hub no longer has it. The clock is the synctest bubble's.
func TestStreamHandler_LetsGoOfAClientThatStopsReading(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		hub := ws.NewHub(&mockStore{})
		go hub.Run(t.Context())
		go hub.ListenNotify(t.Context(), storage.NewInProcessBus())
		conn, ended := openStream(t, hub)
		defer func() { _ = conn.Close() }()

		// The client reads nothing from here on.
		begin := time.Now()
		hub.Broadcast([]byte(`{"type":"session_update"}`))
		select {
		case <-ended:
		case <-time.After(2 * streamWriteTimeout):
			t.Fatalf("the handler still serves the client %s after the message", 2*streamWriteTimeout)
		}
		if waited := time.Since(begin); waited != streamWriteTimeout {
			t.Errorf("the client was let go after %s, want %s", waited, streamWriteTimeout)
		}
		synctest.Wait()
		if n := hub.ClientCount(); n != 0 {
			t.Errorf("%d clients in the hub, want none", n)
		}
	})
}

func TestEffectivePolicyHandler_ReturnsFlavored(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EffectivePolicyHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/policy?flavor=test-flavor", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
}

func TestEffectivePolicyHandler_Returns404WhenNone(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EffectivePolicyHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/policy?flavor=unknown", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusNotFound {
		t.Errorf("expected 404, got %d", w.Code)
	}
}

func TestEffectivePolicyHandler_FallsBackToOrg(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EffectivePolicyHandler(store.WrapStore(s))
	// "org-fallback-flavor" has no flavor policy but mock returns org-scoped policy
	req := httptest.NewRequest("GET", "/v1/policy?flavor=org-fallback-flavor", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200 (org fallback), got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["scope"] != "org" {
		t.Errorf("expected org scope in fallback, got %v", resp["scope"])
	}
}

func TestEffectivePolicyHandler_Returns404NoPolicy(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EffectivePolicyHandler(store.WrapStore(s))
	// "nonexistent" has no policy at any scope
	req := httptest.NewRequest("GET", "/v1/policy?flavor=nonexistent", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusNotFound {
		t.Errorf("expected 404, got %d", w.Code)
	}
}

func TestPoliciesListHandler_Empty(t *testing.T) {
	s := &mockStore{}
	handler := handlers.PoliciesListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/policies", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	if w.Body.String() != "[]\n" {
		t.Errorf("expected empty array, got %s", w.Body.String())
	}
}

func TestPolicyCreateHandler_Succeeds(t *testing.T) {
	s := &mockStore{}
	handler := handlers.PolicyCreateHandler(store.WrapStore(s))
	body := `{"scope":"flavor","scope_value":"test-agent","token_limit":100000,"warn_at_pct":80,"degrade_at_pct":90,"block_at_pct":100}`
	req := httptest.NewRequest("POST", "/v1/policies", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusCreated {
		t.Errorf("expected 201, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["id"] == nil {
		t.Error("expected id in response")
	}
	if resp["scope"] != "flavor" {
		t.Errorf("expected scope=flavor, got %v", resp["scope"])
	}
}

func TestPolicyCreateHandler_InvalidThresholds(t *testing.T) {
	s := &mockStore{}
	handler := handlers.PolicyCreateHandler(store.WrapStore(s))
	body := `{"scope":"flavor","scope_value":"test","warn_at_pct":90,"degrade_at_pct":80,"block_at_pct":100}`
	req := httptest.NewRequest("POST", "/v1/policies", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestPolicyUpdateHandler_Succeeds(t *testing.T) {
	limit := int64(100000)
	s := &mockStore{
		policies: []store.Policy{{ID: testPolicyID, Scope: "flavor", ScopeValue: "test", TokenLimit: &limit}},
	}
	handler := handlers.PolicyUpdateHandler(store.WrapStore(s))
	body := `{"scope":"flavor","scope_value":"test","token_limit":200000,"warn_at_pct":80,"degrade_at_pct":90,"block_at_pct":100}`
	req := httptest.NewRequest("PUT", "/v1/policies/"+testPolicyID, bytes.NewBufferString(body))
	req.SetPathValue("id", testPolicyID)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
}

func policyRequest(t *testing.T, h http.HandlerFunc, method, id, body string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(method, "/v1/policies/"+id, bytes.NewBufferString(body))
	if id != "" {
		req.SetPathValue("id", id)
	}
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	h(w, req)
	return w
}

var degradeTargetsFixture = []store.PricedModel{{ModelID: "claude-haiku-4-5", Provider: "anthropic"}}

// The scope value of a session policy is a session id, on create and on
// update. Whether the session exists is not asked. A flavor's is any text.
func TestPolicyHandlers_ASessionPolicyNeedsASessionID(t *testing.T) {
	s := &mockStore{policies: []store.Policy{{ID: testPolicyID, Scope: "flavor", ScopeValue: "x"}}}
	create, update := handlers.PolicyCreateHandler(store.WrapStore(s)), handlers.PolicyUpdateHandler(store.WrapStore(s))
	for _, tc := range []struct {
		scope, value string
		ok           bool
	}{
		{"session", "not-a-session", false},
		{"session", "00000000000000000000000000000001", false},
		{"session", " 00000000-0000-0000-0000-000000000001", false},
		{"session", "00000000-0000-0000-0000-000000000001", true},
		{"session", "ABCDEF00-0000-0000-0000-000000000001", true},
		{"flavor", "not-a-session", true},
	} {
		body := fmt.Sprintf(`{"scope":%q,"scope_value":%q,"token_limit":100}`, tc.scope, tc.value)
		for method, w := range map[string]*httptest.ResponseRecorder{
			"POST": policyRequest(t, create, "POST", "", body),
			"PUT":  policyRequest(t, update, "PUT", testPolicyID, body),
		} {
			if tc.ok && w.Code >= 400 {
				t.Errorf("%s %s: %d %s, want it accepted", method, body, w.Code, w.Body)
			}
			if !tc.ok && (w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "must be a session id")) {
				t.Errorf("%s %s: %d %s, want a 400 that says so", method, body, w.Code, w.Body)
			}
		}
	}
}

func TestPolicyCreateHandler_DegradeToMustBeAPricedModel(t *testing.T) {
	s := &mockStore{degradeTargets: degradeTargetsFixture}
	h := handlers.PolicyCreateHandler(store.WrapStore(s))
	base := `{"scope":"flavor","scope_value":"x","warn_at_pct":80,"degrade_at_pct":90,"block_at_pct":100`
	if w := policyRequest(t, h, "POST", "", base+`,"degrade_to":"claude-haiku-4-5"}`); w.Code != http.StatusCreated {
		t.Errorf("priced degrade_to: expected 201, got %d (%s)", w.Code, w.Body)
	}
	w := policyRequest(t, h, "POST", "", base+`,"degrade_to":"claude-3-opus-retired"}`)
	if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "degrade_to") {
		t.Errorf("unpriced degrade_to: expected 400 naming degrade_to, got %d (%s)", w.Code, w.Body)
	}
	if w := policyRequest(t, h, "POST", "", base+`,"degrade_to":""}`); w.Code != http.StatusCreated {
		t.Errorf("empty degrade_to: expected 201, got %d", w.Code)
	}
}

func TestPolicyUpdateHandler_OnlyAChangedDegradeToIsChecked(t *testing.T) {
	stale := "claude-3-opus-retired"
	s := &mockStore{
		degradeTargets: degradeTargetsFixture,
		policies:       []store.Policy{{ID: testPolicyID, Scope: "flavor", ScopeValue: "x", DegradeTo: &stale}},
	}
	h := handlers.PolicyUpdateHandler(store.WrapStore(s))
	base := `{"scope":"flavor","scope_value":"x","warn_at_pct":70,"degrade_at_pct":90,"block_at_pct":100`
	if w := policyRequest(t, h, "PUT", testPolicyID, base+`,"degrade_to":"claude-3-opus-retired"}`); w.Code != http.StatusOK {
		t.Errorf("unchanged degrade_to: expected 200, got %d (%s)", w.Code, w.Body)
	}
	if w := policyRequest(t, h, "PUT", testPolicyID, base+`,"degrade_to":"gpt-nope"}`); w.Code != http.StatusBadRequest {
		t.Errorf("changed to an unpriced model: expected 400, got %d", w.Code)
	}
	if w := policyRequest(t, h, "PUT", testPolicyID, base+`,"degrade_to":"claude-haiku-4-5"}`); w.Code != http.StatusOK {
		t.Errorf("changed to a priced model: expected 200, got %d", w.Code)
	}
}

func TestPolicyUpdateHandler_ChecksADegradeToAddedToAPolicyWithout(t *testing.T) {
	s := &mockStore{
		degradeTargets: degradeTargetsFixture,
		policies:       []store.Policy{{ID: testPolicyID, Scope: "flavor", ScopeValue: "x"}},
	}
	h := handlers.PolicyUpdateHandler(store.WrapStore(s))
	base := `{"scope":"flavor","scope_value":"x","warn_at_pct":70,"degrade_at_pct":90,"block_at_pct":100`
	if w := policyRequest(t, h, "PUT", testPolicyID, base+`,"degrade_to":"gpt-nope"}`); w.Code != http.StatusBadRequest {
		t.Errorf("unpriced degrade_to on a policy without one: expected 400, got %d", w.Code)
	}
	if w := policyRequest(t, h, "PUT", testPolicyID, base+`,"degrade_to":"claude-haiku-4-5"}`); w.Code != http.StatusOK {
		t.Errorf("priced degrade_to on a policy without one: expected 200, got %d (%s)", w.Code, w.Body)
	}
}

func TestPolicyCreateHandler_DegradeToLookupFailureIs500(t *testing.T) {
	s := &mockStore{degradeTargetErr: errors.New("db down")}
	h := handlers.PolicyCreateHandler(store.WrapStore(s))
	body := `{"scope":"flavor","scope_value":"x","degrade_at_pct":90,"block_at_pct":100,"degrade_to":"claude-haiku-4-5"}`
	if w := policyRequest(t, h, "POST", "", body); w.Code != http.StatusInternalServerError {
		t.Errorf("expected 500 when the pricing lookup fails, got %d", w.Code)
	}
}

func TestDegradeTargetsHandler_ListsModels(t *testing.T) {
	h := handlers.DegradeTargetsHandler(store.WrapStore(&mockStore{degradeTargets: degradeTargetsFixture}))
	req := httptest.NewRequest("GET", "/v1/pricing/models", nil)
	w := httptest.NewRecorder()
	h(w, req)
	var got []store.PricedModel
	_ = json.Unmarshal(w.Body.Bytes(), &got)
	if w.Code != http.StatusOK || len(got) != 1 || got[0].ModelID != "claude-haiku-4-5" {
		t.Errorf("got %d %v", w.Code, got)
	}
	empty := httptest.NewRecorder()
	handlers.DegradeTargetsHandler(store.WrapStore(&mockStore{}))(empty, req)
	if strings.TrimSpace(empty.Body.String()) != "[]" {
		t.Errorf("no models should be [], got %s", empty.Body)
	}
}

func TestPolicyDeleteHandler_Succeeds(t *testing.T) {
	s := &mockStore{
		policies: []store.Policy{{ID: testPolicyID, Scope: "org", ScopeValue: ""}},
	}
	handler := handlers.PolicyDeleteHandler(store.WrapStore(s))
	req := httptest.NewRequest("DELETE", "/v1/policies/"+testPolicyID, nil)
	req.SetPathValue("id", testPolicyID)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusNoContent {
		t.Errorf("expected 204, got %d", w.Code)
	}
}

func TestGetSession_IncludesPolicyWhenExists(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+policySessionID, nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}

	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	session := resp["session"].(map[string]any)

	if session["policy_token_limit"] != float64(100000) {
		t.Errorf("expected policy_token_limit=100000, got %v", session["policy_token_limit"])
	}
	if session["warn_at_pct"] != float64(80) {
		t.Errorf("expected warn_at_pct=80, got %v", session["warn_at_pct"])
	}
	if session["block_at_pct"] != float64(100) {
		t.Errorf("expected block_at_pct=100, got %v", session["block_at_pct"])
	}
}

func TestGetSession_PolicyFieldsNullWhenNoPolicy(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+plainSessionID, nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}

	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	session := resp["session"].(map[string]any)

	if session["policy_token_limit"] != nil {
		t.Errorf("expected policy_token_limit=nil, got %v", session["policy_token_limit"])
	}
	if session["warn_at_pct"] != nil {
		t.Errorf("expected warn_at_pct=nil, got %v", session["warn_at_pct"])
	}
	if session["degrade_at_pct"] != nil {
		t.Errorf("expected degrade_at_pct=nil, got %v", session["degrade_at_pct"])
	}
	if session["degrade_to"] != nil {
		t.Errorf("expected degrade_to=nil, got %v", session["degrade_to"])
	}
	if session["block_at_pct"] != nil {
		t.Errorf("expected block_at_pct=nil, got %v", session["block_at_pct"])
	}
}

// The worker commits the sessions row before the event row, so a
// freshly started session can be fetched with no events yet. The list
// must still be an empty array: clients iterate it without a guard.
func TestGetSession_EventsIsAnEmptyArrayBeforeAnyEventLands(t *testing.T) {
	s := &mockStore{sessionEventsNone: true}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+plainSessionID, nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp map[string]json.RawMessage
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if got := string(resp["events"]); got != "[]" {
		t.Fatalf("expected events to serialise as [], got %s", got)
	}
}

func TestUpdatePolicyByID_NotScope(t *testing.T) {
	limit := int64(100000)
	warn := 80
	s := &mockStore{
		policies: []store.Policy{{
			ID: testPolicyID, Scope: "flavor", ScopeValue: "old-agent",
			TokenLimit: &limit, WarnAtPct: &warn,
			CreatedAt: time.Now(), UpdatedAt: time.Now(),
		}},
	}

	// Update with a different scope_value -- should update the existing row by ID
	handler := handlers.PolicyUpdateHandler(store.WrapStore(s))
	body := `{"scope":"flavor","scope_value":"new-agent","token_limit":200000,"warn_at_pct":90}`
	req := httptest.NewRequest("PUT", "/v1/policies/"+testPolicyID, bytes.NewBufferString(body))
	req.SetPathValue("id", testPolicyID)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}

	// Verify the response has the original ID, not a new one
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["id"] != testPolicyID {
		t.Errorf("expected id=%s, got %v", testPolicyID, resp["id"])
	}
	if resp["scope_value"] != "new-agent" {
		t.Errorf("expected scope_value=new-agent, got %v", resp["scope_value"])
	}

	// Verify only one policy exists (no duplicate created)
	listHandler := handlers.PoliciesListHandler(store.WrapStore(s))
	listReq := httptest.NewRequest("GET", "/v1/policies", nil)
	listW := httptest.NewRecorder()
	listHandler(listW, listReq)

	var policies []any
	_ = json.Unmarshal(listW.Body.Bytes(), &policies)
	if len(policies) != 1 {
		t.Errorf("expected 1 policy, got %d", len(policies))
	}
}

func TestCreatePolicyInvalidScope(t *testing.T) {
	s := &mockStore{}
	handler := handlers.PolicyCreateHandler(store.WrapStore(s))
	body := `{"scope":"invalid","scope_value":"x","token_limit":100}`
	req := httptest.NewRequest("POST", "/v1/policies", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	errMsg, _ := resp["error"].(string)
	if errMsg == "" || !contains(errMsg, "scope must be one of") {
		t.Errorf("expected error containing 'scope must be one of', got %q", errMsg)
	}
}

func TestCreatePolicyEmptyScopeValue(t *testing.T) {
	s := &mockStore{}
	handler := handlers.PolicyCreateHandler(store.WrapStore(s))
	body := `{"scope":"flavor","scope_value":"","token_limit":100}`
	req := httptest.NewRequest("POST", "/v1/policies", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	errMsg, _ := resp["error"].(string)
	if errMsg == "" || !contains(errMsg, "scope_value is required") {
		t.Errorf("expected error containing 'scope_value is required', got %q", errMsg)
	}
}

func TestDeletePolicyNotFound(t *testing.T) {
	s := &mockStore{} // empty -- DeletePolicy will return store.ErrPolicyNotFound
	handler := handlers.PolicyDeleteHandler(store.WrapStore(s))
	req := httptest.NewRequest("DELETE", "/v1/policies/00000000-0000-0000-0000-000000000000", nil)
	req.SetPathValue("id", "00000000-0000-0000-0000-000000000000")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusNotFound {
		t.Errorf("expected 404, got %d", w.Code)
	}
}

func TestListPoliciesWithData(t *testing.T) {
	limit1 := int64(10000)
	limit2 := int64(50000)
	warn := 80
	s := &mockStore{
		policies: []store.Policy{
			{ID: testPolicyID, Scope: "flavor", ScopeValue: "agent-a", TokenLimit: &limit1, WarnAtPct: &warn, CreatedAt: time.Now(), UpdatedAt: time.Now()},
			{ID: "pol-2", Scope: "org", ScopeValue: "", TokenLimit: &limit2, CreatedAt: time.Now(), UpdatedAt: time.Now()},
		},
	}
	handler := handlers.PoliciesListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/policies", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var policies []any
	_ = json.Unmarshal(w.Body.Bytes(), &policies)
	if len(policies) != 2 {
		t.Errorf("expected 2 policies, got %d", len(policies))
	}
	// Verify first policy has expected fields
	p1 := policies[0].(map[string]any)
	if p1["id"] != testPolicyID {
		t.Errorf("expected first policy id=%s, got %v", testPolicyID, p1["id"])
	}
	if p1["scope"] != "flavor" {
		t.Errorf("expected scope=flavor, got %v", p1["scope"])
	}
}

// contains checks if s contains substr (helper to avoid importing strings).
func contains(s, substr string) bool {
	return len(s) >= len(substr) && (s == substr || len(s) > 0 && containsHelper(s, substr))
}

func containsHelper(s, substr string) bool {
	for i := 0; i <= len(s)-len(substr); i++ {
		if s[i:i+len(substr)] == substr {
			return true
		}
	}
	return false
}

// --- Directive Tests ---

func TestCreateDirectiveShutdown(t *testing.T) {
	s := &mockStore{}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"shutdown","session_id":"00000000-0000-0000-0000-000000000001","reason":"manual_kill_switch"}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusCreated {
		t.Errorf("expected 201, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["id"] == nil || resp["id"] == "" {
		t.Error("expected id in response")
	}
	if resp["action"] != "shutdown" {
		t.Errorf("expected action=shutdown, got %v", resp["action"])
	}
}

// A directive for a session that does not exist is a 404, not a 500.
func TestCreateDirectiveUnknownSession(t *testing.T) {
	s := &mockStore{createDirectiveErr: store.ErrSessionNotFound, customDirectives: []store.CustomDirective{{Fingerprint: "fp", Flavor: "f"}}}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	for _, body := range []string{
		`{"action":"shutdown","session_id":"00000000-0000-0000-0000-000000000001"}`,
		`{"action":"custom","session_id":"00000000-0000-0000-0000-000000000001","directive_name":"d","fingerprint":"fp"}`,
	} {
		w := httptest.NewRecorder()
		handler(w, httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body)))
		if w.Code != http.StatusNotFound || !strings.Contains(w.Body.String(), "session not found") {
			t.Errorf("%s: %d %s, want 404 session not found", body, w.Code, w.Body)
		}
	}
}

func TestCreateDirectiveShutdownFlavor(t *testing.T) {
	s := &mockStore{}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"shutdown_flavor","flavor":"research-agent","reason":"manual_fleet_kill"}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusCreated {
		t.Errorf("expected 201, got %d: %s", w.Code, w.Body.String())
	}
}

func TestCreateDirectiveMissingSessionID(t *testing.T) {
	s := &mockStore{}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"shutdown"}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if !contains(resp["error"].(string), "session_id or agent_id is required") {
		t.Errorf("expected error about session_id or agent_id, got %v", resp["error"])
	}
}

func TestCreateDirectiveMissingFlavor(t *testing.T) {
	s := &mockStore{}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"shutdown_flavor"}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if !contains(resp["error"].(string), "flavor is required") {
		t.Errorf("expected error about flavor, got %v", resp["error"])
	}
}

func TestCreateDirectiveInvalidAction(t *testing.T) {
	s := &mockStore{}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"reboot","session_id":"` + testSessionID + `"}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestGetSessionIncludesPendingDirective(t *testing.T) {
	sessID := plainSessionID
	s := &mockStore{
		directives: []store.Directive{
			{ID: "dir-1", SessionID: &sessID, Action: "shutdown"},
		},
	}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+sessID, nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	session := resp["session"].(map[string]any)
	if session["has_pending_directive"] != true {
		t.Errorf("expected has_pending_directive=true, got %v", session["has_pending_directive"])
	}
}

func TestGetSessionNoPendingDirective(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions/"+plainSessionID, nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	session := resp["session"].(map[string]any)
	if session["has_pending_directive"] != false {
		t.Errorf("expected has_pending_directive=false, got %v", session["has_pending_directive"])
	}
}

func TestCreateDirectiveShutdownFlavorNoSessions(t *testing.T) {
	s := &mockStore{}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"shutdown_flavor","flavor":"nonexistent-flavor","reason":"test"}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusNotFound {
		t.Errorf("expected 404, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	errMsg, _ := resp["error"].(string)
	if !contains(errMsg, "no active sessions") {
		t.Errorf("expected error about no active sessions, got %q", errMsg)
	}
}

// --- Agent-scoped directives and the count header ---

// testAgentID is the agent the agent-scoped directive tests address.
const testAgentID = "aaaaaaaa-0000-4000-8000-00000000000a"

// postDirective sends body to POST /v1/directives against s.
func postDirective(t *testing.T, s *mockStore, body string) *httptest.ResponseRecorder {
	t.Helper()
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	return w
}

func TestCreateDirective_ShutdownForAgentReachesEveryTargetedRun(t *testing.T) {
	s := &mockStore{agentRuns: map[string][]mockAgentRun{
		testAgentID: {{"s-a1", "f1"}, {"s-a2", "f1"}, {"s-a3", "f2"}},
	}}
	w := postDirective(t, s, `{"action":"shutdown","agent_id":"`+testAgentID+`","reason":"manual_fleet_kill"}`)
	if w.Code != http.StatusCreated {
		t.Fatalf("expected 201, got %d: %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get(handlers.DirectiveCountHeader); got != "3" {
		t.Errorf("%s = %q, want 3", handlers.DirectiveCountHeader, got)
	}
	q := s.lastAgentTargetQuery
	if q == nil || q.AgentID != testAgentID || q.Custom || q.Fingerprint != "" || q.Flavor != "" {
		t.Fatalf("target query = %+v, want a stop for agent %s", q, testAgentID)
	}
	if len(s.directives) != 3 {
		t.Fatalf("expected 3 rows, got %d", len(s.directives))
	}
	for i, want := range []string{"s-a1", "s-a2", "s-a3"} {
		d := s.directives[i]
		if d.Action != "shutdown" || d.SessionID == nil || *d.SessionID != want {
			t.Errorf("row %d = %s for %v, want shutdown for %s", i, d.Action, d.SessionID, want)
		}
		if d.Flavor != nil {
			t.Errorf("row %d names flavor %q; an agent's rows are addressed to their sessions", i, *d.Flavor)
		}
		if d.Reason == nil || *d.Reason != "manual_fleet_kill" || d.GracePeriodMs != 5000 {
			t.Errorf("row %d reason %v grace %d", i, d.Reason, d.GracePeriodMs)
		}
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["session_id"] != "s-a3" {
		t.Errorf("body is the row for %v, want the last row created (s-a3)", resp["session_id"])
	}
}

func TestCreateDirective_AgentWithNoTargetsIs404(t *testing.T) {
	s := &mockStore{}
	w := postDirective(t, s, `{"action":"shutdown","agent_id":"`+testAgentID+`"}`)
	if w.Code != http.StatusNotFound {
		t.Fatalf("expected 404, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["error"] != "no live session of this agent can take this directive" {
		t.Errorf("error = %v", resp["error"])
	}
	if len(s.directives) != 0 {
		t.Errorf("expected no rows, got %d", len(s.directives))
	}
	if w.Header().Get(handlers.DirectiveCountHeader) != "" {
		t.Error("a 404 carries no count")
	}
}

func TestCreateDirective_CountHeaderOnEveryCreate(t *testing.T) {
	sid := "00000000-0000-0000-0000-000000000001"
	registered := []store.CustomDirective{
		{ID: "cd-reset", Fingerprint: "fp-reset", Name: "reset", Flavor: "research-agent"},
	}
	for name, body := range map[string]string{
		"one session's stop":   `{"action":"shutdown","session_id":"` + sid + `"}`,
		"one session's custom": `{"action":"custom","session_id":"` + sid + `","directive_name":"reset","fingerprint":"fp-reset"}`,
		"a flavor's stop":      `{"action":"shutdown_flavor","flavor":"research-agent"}`,
		"a flavor's custom":    `{"action":"custom","flavor":"research-agent","directive_name":"reset","fingerprint":"fp-reset"}`,
	} {
		t.Run(name, func(t *testing.T) {
			// The mock's research-agent flavor has one live session.
			s := &mockStore{customDirectives: registered}
			w := postDirective(t, s, body)
			if w.Code != http.StatusCreated {
				t.Fatalf("expected 201, got %d: %s", w.Code, w.Body.String())
			}
			if got := w.Header().Get(handlers.DirectiveCountHeader); got != "1" {
				t.Errorf("%s = %q, want 1", handlers.DirectiveCountHeader, got)
			}
			if len(s.directives) != 1 {
				t.Errorf("expected 1 row, got %d", len(s.directives))
			}
		})
	}
}

func TestCreateDirective_CustomByFlavorSkipsSubAgentsAndAStopDoesNot(t *testing.T) {
	const custom = `{"action":"custom","flavor":"%s","directive_name":"reset","fingerprint":"fp-reset"}`
	const stop = `{"action":"shutdown_flavor","flavor":"%s"}`
	for _, tc := range []struct {
		name, body, flavor string
		want               []string // nil: 404 and no row
	}{
		{"custom reaches the root alone", custom, "crew-agent", []string{"s4"}},
		{"custom with only sub-agents live", custom, "sub-agents-only", nil},
		{"a stop reaches sub-agents", stop, "crew-agent", []string{"s4", "s5"}},
		{"a stop with only sub-agents live", stop, "sub-agents-only", []string{"s3"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := &mockStore{customDirectives: []store.CustomDirective{
				{ID: "cd-reset", Fingerprint: "fp-reset", Name: "reset", Flavor: tc.flavor},
			}}
			w := postDirective(t, s, fmt.Sprintf(tc.body, tc.flavor))
			wantCode := http.StatusCreated
			if tc.want == nil {
				wantCode = http.StatusNotFound
			}
			if w.Code != wantCode {
				t.Fatalf("status = %d, want %d: %s", w.Code, wantCode, w.Body.String())
			}
			if tc.want == nil && !contains(w.Body.String(), "skips sub-agents") {
				t.Errorf("404 body = %s, want it to say sub-agents are skipped", w.Body.String())
			}
			var got []string
			for _, d := range s.directives {
				got = append(got, *d.SessionID)
			}
			if !slices.Equal(got, tc.want) {
				t.Errorf("rows for %v, want %v", got, tc.want)
			}
		})
	}
}

func TestCreateDirective_FanOutFailureIs500(t *testing.T) {
	registered := []store.CustomDirective{
		{ID: "cd-reset", Fingerprint: "fp-reset", Name: "reset", Flavor: "research-agent"},
	}
	for name, body := range map[string]string{
		"agent":  `{"action":"shutdown","agent_id":"` + testAgentID + `"}`,
		"flavor": `{"action":"custom","flavor":"research-agent","directive_name":"reset","fingerprint":"fp-reset"}`,
	} {
		t.Run(name, func(t *testing.T) {
			s := &mockStore{
				customDirectives:    registered,
				agentRuns:           map[string][]mockAgentRun{testAgentID: {{"s-a1", "f1"}}},
				createDirectivesErr: errors.New("insert failed"),
			}
			w := postDirective(t, s, body)
			if w.Code != http.StatusInternalServerError {
				t.Fatalf("expected 500, got %d: %s", w.Code, w.Body.String())
			}
			if w.Header().Get(handlers.DirectiveCountHeader) != "" {
				t.Error("a failed request carries no count")
			}
		})
	}
}

func TestCreateDirective_AgentValidation(t *testing.T) {
	sid := "00000000-0000-0000-0000-000000000001"
	custom := `"action":"custom","directive_name":"reset","fingerprint":"fp-reset",`
	for _, tc := range []struct {
		name, body, wantErr string
	}{
		{"stop with a session and an agent",
			`{"action":"shutdown","session_id":"` + sid + `","agent_id":"` + testAgentID + `"}`,
			"session_id and agent_id are mutually exclusive"},
		{"stop with neither", `{"action":"shutdown"}`,
			"session_id or agent_id is required when action is 'shutdown'"},
		{"agent stop with a flavor",
			`{"action":"shutdown","agent_id":"` + testAgentID + `","flavor":"f1"}`,
			"flavor must be empty when action is 'shutdown'"},
		{"agent_id not a UUID", `{"action":"shutdown","agent_id":"agent-a"}`,
			"agent_id must be a UUID"},
		{"flavor stop with an agent",
			`{"action":"shutdown_flavor","flavor":"f1","agent_id":"` + testAgentID + `"}`,
			"agent_id must be empty when action is 'shutdown_flavor'"},
		{"custom with a session and an agent",
			`{` + custom + `"session_id":"` + sid + `","agent_id":"` + testAgentID + `"}`,
			"session_id and agent_id are mutually exclusive"},
		{"custom agent_id not a UUID", `{` + custom + `"agent_id":"not-a-uuid"}`,
			"agent_id must be a UUID"},
		{"custom with no target", `{` + strings.TrimSuffix(custom, ",") + `}`,
			"session_id, flavor or agent_id is required when action is 'custom'"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := &mockStore{
				customDirectives: []store.CustomDirective{{ID: "cd", Fingerprint: "fp-reset", Name: "reset", Flavor: "f1"}},
				agentRuns:        map[string][]mockAgentRun{testAgentID: {{"s-a1", "f1"}}},
			}
			w := postDirective(t, s, tc.body)
			if w.Code != http.StatusBadRequest {
				t.Fatalf("expected 400, got %d: %s", w.Code, w.Body.String())
			}
			var resp map[string]any
			_ = json.Unmarshal(w.Body.Bytes(), &resp)
			if resp["error"] != tc.wantErr {
				t.Errorf("error = %v, want %q", resp["error"], tc.wantErr)
			}
			if len(s.directives) != 0 || s.lastAgentTargetQuery != nil {
				t.Error("an invalid request created rows or looked targets up")
			}
		})
	}
}

func TestCreateCustomDirective_ForAgent(t *testing.T) {
	s := &mockStore{
		customDirectives: []store.CustomDirective{
			{ID: "cd-rotate", Fingerprint: "fp-rotate", Name: "rotate", Flavor: "f1"},
		},
		agentRuns: map[string][]mockAgentRun{testAgentID: {{"s-a1", "f1"}, {"s-a2", "f1"}}},
	}
	w := postDirective(t, s, `{"action":"custom","agent_id":"`+testAgentID+
		`","directive_name":"rotate","fingerprint":"fp-rotate","parameters":{"model":"m2"}}`)
	if w.Code != http.StatusCreated {
		t.Fatalf("expected 201, got %d: %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get(handlers.DirectiveCountHeader); got != "2" {
		t.Errorf("%s = %q, want 2", handlers.DirectiveCountHeader, got)
	}
	q := s.lastAgentTargetQuery
	if q == nil || !q.Custom || q.Fingerprint != "fp-rotate" || q.Flavor != "" || q.AgentID != testAgentID {
		t.Fatalf("target query = %+v, want the custom targets of fp-rotate", q)
	}
	for i, d := range s.directives {
		if d.Action != "custom" || d.Payload == nil {
			t.Fatalf("row %d = %+v, want a custom row with its payload", i, d)
		}
		var p map[string]any
		if err := json.Unmarshal(*d.Payload, &p); err != nil {
			t.Fatal(err)
		}
		params, _ := p["parameters"].(map[string]any)
		if p["fingerprint"] != "fp-rotate" || p["directive_name"] != "rotate" || params["model"] != "m2" {
			t.Errorf("row %d payload = %v", i, p)
		}
	}
}

func TestCreateCustomDirective_ForAgentFlavorNarrows(t *testing.T) {
	// The same handler registered under two flavors, the agent running
	// under both: the flavor keeps the runs of that flavor.
	s := &mockStore{
		customDirectives: []store.CustomDirective{
			{ID: "cd-1", Fingerprint: "fp-rotate", Name: "rotate", Flavor: "f1"},
			{ID: "cd-2", Fingerprint: "fp-rotate", Name: "rotate", Flavor: "f2"},
		},
		agentRuns: map[string][]mockAgentRun{testAgentID: {{"s-a1", "f1"}, {"s-a2", "f2"}}},
	}
	w := postDirective(t, s, `{"action":"custom","agent_id":"`+testAgentID+
		`","flavor":"f2","directive_name":"rotate","fingerprint":"fp-rotate"}`)
	if w.Code != http.StatusCreated {
		t.Fatalf("expected 201, got %d: %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get(handlers.DirectiveCountHeader); got != "1" {
		t.Errorf("%s = %q, want 1", handlers.DirectiveCountHeader, got)
	}
	if q := s.lastAgentTargetQuery; q == nil || q.Flavor != "f2" {
		t.Fatalf("target query = %+v, want flavor f2", q)
	}
	if len(s.directives) != 1 || *s.directives[0].SessionID != "s-a2" {
		t.Errorf("rows = %+v, want one for s-a2", s.directives)
	}
}

func TestCreateCustomDirective_ForAgentUnknownFingerprint(t *testing.T) {
	for name, body := range map[string]string{
		"registered nowhere": `{"action":"custom","agent_id":"` + testAgentID +
			`","directive_name":"rotate","fingerprint":"fp-ghost"}`,
		"not under the given flavor": `{"action":"custom","agent_id":"` + testAgentID +
			`","flavor":"f2","directive_name":"rotate","fingerprint":"fp-rotate"}`,
	} {
		t.Run(name, func(t *testing.T) {
			s := &mockStore{
				customDirectives: []store.CustomDirective{
					{ID: "cd-1", Fingerprint: "fp-rotate", Name: "rotate", Flavor: "f1"},
				},
				agentRuns: map[string][]mockAgentRun{testAgentID: {{"s-a1", "f1"}}},
			}
			w := postDirective(t, s, body)
			if w.Code != http.StatusUnprocessableEntity {
				t.Fatalf("expected 422, got %d: %s", w.Code, w.Body.String())
			}
			if len(s.directives) != 0 || s.lastAgentTargetQuery != nil {
				t.Error("an unknown fingerprint created rows or looked targets up")
			}
		})
	}
}

func TestCreateCustomDirective_SessionIDWinsOverFlavor(t *testing.T) {
	// The Directives page's "Specific run" sends the run's id with the
	// directive's flavor. The flavor has a live session of its own (s1
	// in the mock), which a flavor fan-out would reach.
	sid := "00000000-0000-0000-0000-000000000009"
	s := &mockStore{customDirectives: []store.CustomDirective{
		{ID: "cd-reset", Fingerprint: "fp-reset", Name: "reset", Flavor: "research-agent"},
	}}
	w := postDirective(t, s, `{"action":"custom","session_id":"`+sid+
		`","flavor":"research-agent","directive_name":"reset","fingerprint":"fp-reset"}`)
	if w.Code != http.StatusCreated {
		t.Fatalf("expected 201, got %d: %s", w.Code, w.Body.String())
	}
	if len(s.directives) != 1 || *s.directives[0].SessionID != sid {
		t.Fatalf("rows = %+v, want one for %s only", s.directives, sid)
	}
	if got := w.Header().Get(handlers.DirectiveCountHeader); got != "1" {
		t.Errorf("%s = %q, want 1", handlers.DirectiveCountHeader, got)
	}

	// The flavor still narrows the fingerprint check.
	w = postDirective(t, s, `{"action":"custom","session_id":"`+sid+
		`","flavor":"other-flavor","directive_name":"reset","fingerprint":"fp-reset"}`)
	if w.Code != http.StatusUnprocessableEntity {
		t.Errorf("fingerprint not registered under the flavor: expected 422, got %d", w.Code)
	}
}

// --- Analytics Tests ---

func TestGetAnalyticsTokensByFlavor(t *testing.T) {
	s := &mockStore{}
	handler := handlers.AnalyticsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/analytics?metric=tokens&group_by=flavor", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["metric"] != "tokens" {
		t.Errorf("expected metric=tokens, got %v", resp["metric"])
	}
	if resp["group_by"] != "flavor" {
		t.Errorf("expected group_by=flavor, got %v", resp["group_by"])
	}
	if resp["series"] == nil {
		t.Error("expected series in response")
	}
	if resp["totals"] == nil {
		t.Error("expected totals in response")
	}
}

func TestGetAnalyticsInvalidMetric(t *testing.T) {
	s := &mockStore{}
	handler := handlers.AnalyticsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/analytics?metric=invalid", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestGetAnalyticsInvalidGroupBy(t *testing.T) {
	s := &mockStore{}
	handler := handlers.AnalyticsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/analytics?group_by=invalid", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestGetAnalyticsCustomRangeNoFrom(t *testing.T) {
	s := &mockStore{}
	handler := handlers.AnalyticsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/analytics?range=custom", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestGetAnalyticsCustomRangeValid(t *testing.T) {
	s := &mockStore{}
	handler := handlers.AnalyticsHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/analytics?range=custom&from=2026-01-01T00:00:00Z&to=2026-02-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
}

// --- Sub-agent analytics tests ---

func TestGetAnalyticsAcceptsAgentRoleDimension(t *testing.T) {
	s := &mockStore{}
	handler := handlers.AnalyticsHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET",
		"/v1/analytics?metric=tokens&group_by=agent_role",
		nil,
	)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["group_by"] != "agent_role" {
		t.Errorf("expected group_by=agent_role, got %v", resp["group_by"])
	}
}

func TestGetAnalyticsAcceptsSubagentMetrics(t *testing.T) {
	cases := []string{
		"parent_token_sum",
		"child_token_sum",
		"child_count",
		"parent_to_first_child_latency_ms",
	}
	for _, metric := range cases {
		t.Run(metric, func(t *testing.T) {
			s := &mockStore{}
			handler := handlers.AnalyticsHandler(store.WrapStore(s))
			req := httptest.NewRequest(
				"GET",
				"/v1/analytics?metric="+metric+"&group_by=agent_role",
				nil,
			)
			w := httptest.NewRecorder()
			handler(w, req)
			if w.Code != http.StatusOK {
				t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
			}
			var resp map[string]any
			_ = json.Unmarshal(w.Body.Bytes(), &resp)
			if resp["metric"] != metric {
				t.Errorf("expected metric=%s, got %v", metric, resp["metric"])
			}
		})
	}
}

func TestGetAnalyticsAcceptsSubagentFilters(t *testing.T) {
	// Each filter should land cleanly without 400 — the mock store's
	// QueryAnalytics doesn't inspect them, so this test pins the
	// handler-side parsing for parent_session_id /
	// has_sub_agents / is_sub_agent.
	cases := []string{
		"/v1/analytics?metric=tokens&filter_parent_session_id=" +
			"11111111-1111-4111-8111-111111111111",
		"/v1/analytics?metric=parent_token_sum&filter_has_sub_agents=true",
		"/v1/analytics?metric=child_count&filter_is_sub_agent=1",
	}
	for _, url := range cases {
		t.Run(url, func(t *testing.T) {
			s := &mockStore{}
			handler := handlers.AnalyticsHandler(store.WrapStore(s))
			req := httptest.NewRequest("GET", url, nil)
			w := httptest.NewRecorder()
			handler(w, req)
			if w.Code != http.StatusOK {
				t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
			}
		})
	}
}

func TestGetAnalyticsRejectsUnknownSubagentMetric(t *testing.T) {
	// Sanity: a metric name in the right "family" but not on the
	// approved list still 400s. Catches typos in the validMetrics
	// map.
	s := &mockStore{}
	handler := handlers.AnalyticsHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET",
		"/v1/analytics?metric=parent_tokens",
		nil,
	)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for typo metric, got %d", w.Code)
	}
}

// --- Event Content Tests ---

func TestContentHandler_ReturnsContent(t *testing.T) {
	s := &mockStore{}
	handler := handlers.ContentHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events/"+contentEventID+"/content", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["event_id"] != contentEventID {
		t.Errorf("expected event_id=%s, got %v", contentEventID, resp["event_id"])
	}
	if resp["provider"] != "openai" {
		t.Errorf("expected provider=openai, got %v", resp["provider"])
	}
	if resp["system_prompt"] != "You are a helpful assistant." {
		t.Errorf("expected system_prompt, got %v", resp["system_prompt"])
	}
}

// A system prompt stored as a list of content blocks is served as that
// list, cache_control included, not as text.
func TestContentHandler_ReturnsSystemBlocksAsAList(t *testing.T) {
	s := &mockStore{}
	handler := handlers.ContentHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events/"+systemBlocksEventID+"/content", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp struct {
		SystemPrompt json.RawMessage `json:"system_prompt"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	want := `[{"cache_control":{"type":"ephemeral"},"text":"You are terse.","type":"text"},{"text":"Answer in one word.","type":"text"}]`
	if string(resp.SystemPrompt) != want {
		t.Errorf("system_prompt = %s, want %s", resp.SystemPrompt, want)
	}
}

func TestContentHandler_Returns404WhenNoContent(t *testing.T) {
	s := &mockStore{}
	handler := handlers.ContentHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events/"+noContentEventID+"/content", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusNotFound {
		t.Errorf("expected 404, got %d: %s", w.Code, w.Body.String())
	}
}

func TestContentHandler_Returns400WhenNoID(t *testing.T) {
	s := &mockStore{}
	handler := handlers.ContentHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events//content", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d: %s", w.Code, w.Body.String())
	}
}

// --- Search Tests ---

func TestSearchReturnsResults(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SearchHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/search?q=test", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["agents"] == nil {
		t.Error("expected agents in response")
	}
	if resp["sessions"] == nil {
		t.Error("expected sessions in response")
	}
	if resp["events"] == nil {
		t.Error("expected events in response")
	}
}

func TestSearchMissingQuery(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SearchHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/search", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestSearchEmptyQuery(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SearchHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/search?q=", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestSearchQueryTooLong(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SearchHandler(store.WrapStore(s))
	longQ := strings.Repeat("a", 201)
	req := httptest.NewRequest("GET", "/v1/search?q="+longQ, nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestSearchNoResults(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SearchHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/search?q=no-match", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200 even with no results, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	agents := resp["agents"].([]any)
	if len(agents) != 0 {
		t.Errorf("expected empty agents, got %d", len(agents))
	}
}

// --- Custom Directive Tests ---

func TestSyncDirectivesReturnsUnknown(t *testing.T) {
	s := &mockStore{
		customDirectives: []store.CustomDirective{
			{ID: "cd-1", Fingerprint: "fp-known", Name: "known-dir", Flavor: "test-agent"},
		},
	}
	handler := handlers.SyncDirectivesHandler(store.WrapStore(s))
	body := `{"flavor":"test-agent","directives":[{"name":"known","fingerprint":"fp-known"},{"name":"unknown","fingerprint":"fp-unknown"}]}`
	req := httptest.NewRequest("POST", "/v1/directives/sync", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	unknown, ok := resp["unknown_fingerprints"].([]any)
	if !ok {
		t.Fatalf("expected unknown_fingerprints array, got %v", resp["unknown_fingerprints"])
	}
	if len(unknown) != 1 {
		t.Errorf("expected 1 unknown fingerprint, got %d", len(unknown))
	}
	if len(unknown) > 0 && unknown[0] != "fp-unknown" {
		t.Errorf("expected fp-unknown, got %v", unknown[0])
	}
}

func TestRegisterDirectivesSuccess(t *testing.T) {
	s := &mockStore{}
	handler := handlers.RegisterDirectivesHandler(store.WrapStore(s))
	body := `{"flavor":"test-agent","directives":[{"fingerprint":"fp-1","name":"custom-dir","description":"a custom directive","parameters":{"key":"value"}}]}`
	req := httptest.NewRequest("POST", "/v1/directives/register", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["registered"] != float64(1) {
		t.Errorf("expected registered=1, got %v", resp["registered"])
	}
	if len(s.customDirectives) != 1 {
		t.Errorf("expected 1 custom directive in store, got %d", len(s.customDirectives))
	}
}

func TestGetCustomDirectives(t *testing.T) {
	s := &mockStore{
		customDirectives: []store.CustomDirective{
			{ID: "cd-1", Fingerprint: "fp-1", Name: "dir-1", Flavor: "agent-a", RegisteredAt: time.Now(), LastSeenAt: time.Now()},
			{ID: "cd-2", Fingerprint: "fp-2", Name: "dir-2", Flavor: "agent-b", RegisteredAt: time.Now(), LastSeenAt: time.Now()},
		},
	}

	// Test without flavor filter
	handler := handlers.GetCustomDirectivesHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/directives/custom", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	dirs, ok := resp["directives"].([]any)
	if !ok || len(dirs) != 2 {
		t.Errorf("expected 2 directives, got %v", resp["directives"])
	}

	// Test with flavor filter
	req2 := httptest.NewRequest("GET", "/v1/directives/custom?flavor=agent-a", nil)
	w2 := httptest.NewRecorder()
	handler(w2, req2)
	if w2.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w2.Code)
	}
	var resp2 map[string]any
	_ = json.Unmarshal(w2.Body.Bytes(), &resp2)
	dirs2, ok := resp2["directives"].([]any)
	if !ok || len(dirs2) != 1 {
		t.Errorf("expected 1 directive for agent-a, got %v", resp2["directives"])
	}
}

func TestCreateCustomDirectiveAction(t *testing.T) {
	s := &mockStore{
		customDirectives: []store.CustomDirective{
			{ID: "cd-reset", Fingerprint: "fp-reset", Name: "reset_cache", Flavor: "test"},
		},
	}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"custom","session_id":"00000000-0000-0000-0000-000000000001","directive_name":"reset_cache","fingerprint":"fp-reset","parameters":{"force":true}}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusCreated {
		t.Errorf("expected 201, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["id"] == nil || resp["id"] == "" {
		t.Error("expected id in response")
	}
	if resp["action"] != "custom" {
		t.Errorf("expected action=custom, got %v", resp["action"])
	}
	// Verify payload is stored
	if resp["payload"] == nil {
		t.Error("expected payload in response")
	}
	payload, ok := resp["payload"].(map[string]any)
	if !ok {
		t.Fatalf("expected payload to be an object, got %T", resp["payload"])
	}
	if payload["directive_name"] != "reset_cache" {
		t.Errorf("expected directive_name=reset_cache, got %v", payload["directive_name"])
	}
	if payload["fingerprint"] != "fp-reset" {
		t.Errorf("expected fingerprint=fp-reset, got %v", payload["fingerprint"])
	}
}

func TestCreateCustomDirectiveMissingName(t *testing.T) {
	s := &mockStore{}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"custom","session_id":"` + testSessionID + `","fingerprint":"fp-1"}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if !contains(resp["error"].(string), "directive_name is required") {
		t.Errorf("expected error about directive_name, got %v", resp["error"])
	}
}

func TestSyncDirectivesInvalidJSON(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SyncDirectivesHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/directives/sync", bytes.NewBufferString(`{bad`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestSyncDirectivesEmptyArray(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SyncDirectivesHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/directives/sync", bytes.NewBufferString(`{"directives":[]}`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestSyncDirectivesMissingFingerprint(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SyncDirectivesHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/directives/sync", bytes.NewBufferString(`{"flavor":"test-agent","directives":[{"name":"x","fingerprint":""}]}`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestRegisterDirectivesInvalidJSON(t *testing.T) {
	s := &mockStore{}
	handler := handlers.RegisterDirectivesHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/directives/register", bytes.NewBufferString(`{bad`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestRegisterDirectivesEmptyArray(t *testing.T) {
	s := &mockStore{}
	handler := handlers.RegisterDirectivesHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/directives/register", bytes.NewBufferString(`{"directives":[]}`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestRegisterDirectivesMissingName(t *testing.T) {
	s := &mockStore{}
	handler := handlers.RegisterDirectivesHandler(store.WrapStore(s))
	body := `{"flavor":"test","directives":[{"fingerprint":"fp-1","name":"","flavor":"test"}]}`
	req := httptest.NewRequest("POST", "/v1/directives/register", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestRegisterDirectivesMissingFlavor(t *testing.T) {
	s := &mockStore{}
	handler := handlers.RegisterDirectivesHandler(store.WrapStore(s))
	body := `{"directives":[{"fingerprint":"fp-1","name":"test","flavor":""}]}`
	req := httptest.NewRequest("POST", "/v1/directives/register", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestRegisterDirectivesMissingFingerprint(t *testing.T) {
	s := &mockStore{}
	handler := handlers.RegisterDirectivesHandler(store.WrapStore(s))
	body := `{"flavor":"test","directives":[{"fingerprint":"","name":"test"}]}`
	req := httptest.NewRequest("POST", "/v1/directives/register", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestCreateCustomDirectiveMissingTarget(t *testing.T) {
	s := &mockStore{}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"custom","directive_name":"test","fingerprint":"fp-1"}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if !contains(resp["error"].(string), "session_id, flavor or agent_id is required") {
		t.Errorf("expected error about session_id, flavor or agent_id, got %v", resp["error"])
	}
}

func TestCreateCustomDirectiveUnknownFingerprint(t *testing.T) {
	// Empty store -- the supplied fingerprint does not exist.
	s := &mockStore{}
	handler := handlers.CreateDirectiveHandler(store.WrapStore(s))
	body := `{"action":"custom","session_id":"00000000-0000-0000-0000-000000000001","directive_name":"reset","fingerprint":"fp-unknown"}`
	req := httptest.NewRequest("POST", "/v1/directives", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusUnprocessableEntity {
		t.Errorf("expected 422, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if !contains(resp["error"].(string), "unknown directive fingerprint") {
		t.Errorf("expected error about unknown fingerprint, got %v", resp["error"])
	}
	// No directive row should have been created.
	if len(s.directives) != 0 {
		t.Errorf("expected 0 directives created on unknown fingerprint, got %d", len(s.directives))
	}
}

func TestGetEventsBasic(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	events, ok := resp["events"].([]any)
	if !ok {
		t.Fatalf("expected events array, got %v", resp["events"])
	}
	if len(events) == 0 {
		t.Error("expected non-empty events array")
	}
}

func TestGetEventsMissingFrom(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestGetEventsLimitTooLarge(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z&limit=9999", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestGetEventsOffsetTooLarge(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET",
		"/v1/events?from=2026-01-01T00:00:00Z&offset=999999999", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for offset above the cap, got %d", w.Code)
	}
}

func TestGetEventsFilterCardinalityTooLarge(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	var sb strings.Builder
	sb.WriteString("/v1/events?from=2026-01-01T00:00:00Z")
	for i := 0; i < 101; i++ {
		fmt.Fprintf(&sb, "&model=m%d", i)
	}
	req := httptest.NewRequest("GET", sb.String(), nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for over-cap filter cardinality, got %d", w.Code)
	}
}

func TestGetEventsFlavorFilter(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z&flavor=test-agent", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
}

func TestGetEventsPagination(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z&limit=1&offset=0", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var resp map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp["limit"] != float64(1) {
		t.Errorf("expected limit=1, got %v", resp["limit"])
	}
	if resp["offset"] != float64(0) {
		t.Errorf("expected offset=0, got %v", resp["offset"])
	}
	// has_more must be present and reflect the new
	// (Offset + Limit <= total) formula. The mock store returns 2
	// events; with limit=1, offset=0 the page is the first event and
	// 0 + 1 = 1 <= 2, so has_more must be true.
	hasMore, ok := resp["has_more"].(bool)
	if !ok {
		t.Fatalf("expected has_more bool, got %T", resp["has_more"])
	}
	if !hasMore {
		t.Error("expected has_more=true for limit=1 offset=0 with 2 events")
	}
}

// TestGetEventsHasMoreFormula exercises the new HasMore formula
// (Offset + Limit <= total) at three boundary positions: a strict
// has-more case, the exact boundary, and an over-the-edge offset.
func TestGetEventsHasMoreFormula(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))

	cases := []struct {
		name    string
		limit   int
		offset  int
		hasMore bool
	}{
		// Mock returns 2 events. Offset+Limit <= total branches:
		{name: "offset 0 limit 1 -> 0+1<=2 true", limit: 1, offset: 0, hasMore: true},
		{name: "offset 1 limit 1 -> 1+1<=2 true (boundary)", limit: 1, offset: 1, hasMore: true},
		{name: "offset 2 limit 1 -> 2+1<=2 false", limit: 1, offset: 2, hasMore: false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			url := fmt.Sprintf(
				"/v1/events?from=2026-01-01T00:00:00Z&limit=%d&offset=%d",
				tc.limit, tc.offset,
			)
			req := httptest.NewRequest("GET", url, nil)
			w := httptest.NewRecorder()
			handler(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
			}
			var resp map[string]any
			_ = json.Unmarshal(w.Body.Bytes(), &resp)
			got, ok := resp["has_more"].(bool)
			if !ok {
				t.Fatalf("expected has_more bool, got %T", resp["has_more"])
			}
			if got != tc.hasMore {
				t.Errorf("has_more: expected %v, got %v", tc.hasMore, got)
			}
		})
	}
}

// An omitted to parameter reaches the store as the zero time, which the
// store reads as no upper bound: occurred_at is the emitting client's
// timestamp, and ending the range at the API's clock hid the events
// of a client whose clock runs ahead.
func TestGetEvents_OmittedTo_IsOpenEnded(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if s.lastEventsParams == nil {
		t.Fatal("mock did not receive params")
	}
	if !s.lastEventsParams.To.IsZero() {
		t.Errorf("expected zero To for an omitted to, got %v", s.lastEventsParams.To)
	}
}

func TestGetEvents_FromAfterTo_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET",
		"/v1/events?from=2026-02-01T00:00:00Z&to=2026-01-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for from after to, got %d", w.Code)
	}
}

// A to parameter that parses to the zero time would reach the store as
// "no upper bound", so the handler refuses it instead.
func TestGetEvents_ZeroTo_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET",
		"/v1/events?from=0001-01-01T00:00:00Z&to=0001-01-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for a zero-time to, got %d", w.Code)
	}
	if s.lastEventsParams != nil {
		t.Error("GetEvents must not be called for a zero-time to")
	}
}

// Drawer pagination: “before“ keyset cursor threads from the
// query string into EventsParams.Before as an RFC3339-parsed time.
func TestGetEvents_Before_ThreadsToStore(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z&before=2026-02-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if s.lastEventsParams == nil {
		t.Fatal("mock did not receive params")
	}
	if s.lastEventsParams.Before.IsZero() {
		t.Fatal("expected Before to be parsed, got zero value")
	}
	if s.lastEventsParams.Before.Format(time.RFC3339) != "2026-02-01T00:00:00Z" {
		t.Errorf("expected Before=2026-02-01T00:00:00Z, got %v", s.lastEventsParams.Before)
	}
}

// “before_id“ rides along with “before“ into EventsParams.BeforeID,
// microseconds included, so the store can resume after that exact row.
func TestGetEvents_BeforeID_ThreadsToStore(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	const id = "0b6f2c3e-8d4a-4c1f-9e7a-5a2b3c4d5e6f"
	req := httptest.NewRequest("GET",
		"/v1/events?from=1970-01-01T00:00:00Z&before=2026-02-01T00:00:00.123456Z&before_id="+id+"&order=desc", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if s.lastEventsParams == nil {
		t.Fatal("mock did not receive params")
	}
	if s.lastEventsParams.BeforeID != id {
		t.Errorf("expected BeforeID=%s, got %q", id, s.lastEventsParams.BeforeID)
	}
	if got := s.lastEventsParams.Before.Format(time.RFC3339Nano); got != "2026-02-01T00:00:00.123456Z" {
		t.Errorf("expected Before with microseconds, got %s", got)
	}
}

// “before_id“ names the row at a “before“ cursor: alone, or not a
// UUID, it is a 400 rather than a query that silently ignores it.
func TestGetEvents_InvalidBeforeID_Returns400(t *testing.T) {
	for name, query := range map[string]string{
		"without before": "/v1/events?from=2026-01-01T00:00:00Z&before_id=0b6f2c3e-8d4a-4c1f-9e7a-5a2b3c4d5e6f",
		"not a uuid":     "/v1/events?from=2026-01-01T00:00:00Z&before=2026-02-01T00:00:00Z&before_id=nope",
	} {
		t.Run(name, func(t *testing.T) {
			s := &mockStore{}
			handler := handlers.EventsListHandler(store.WrapStore(s))
			w := httptest.NewRecorder()
			handler(w, httptest.NewRequest("GET", query, nil))
			if w.Code != http.StatusBadRequest {
				t.Errorf("expected 400, got %d: %s", w.Code, w.Body.String())
			}
			if s.lastEventsParams != nil {
				t.Errorf("store was queried with %+v, want no query", *s.lastEventsParams)
			}
		})
	}
}

func TestGetEvents_InvalidBefore_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z&before=not-a-date", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for invalid before, got %d", w.Code)
	}
}

func TestGetEvents_OrderDesc_ThreadsToStore(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z&order=desc", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if s.lastEventsParams == nil {
		t.Fatal("mock did not receive params")
	}
	if s.lastEventsParams.Order != "desc" {
		t.Errorf("expected Order=desc, got %q", s.lastEventsParams.Order)
	}
}

func TestGetEvents_OrderDefault_IsEmptyString(t *testing.T) {
	// Default order is expressed as the empty string in EventsParams;
	// the store falls back to ASC when Order is not exactly "desc"
	// (case-insensitive). Guards against a handler regression that
	// would pre-populate Order with "asc" and inadvertently close the
	// door on case-insensitive fallbacks in the store.
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)

	if s.lastEventsParams == nil {
		t.Fatal("mock did not receive params")
	}
	if s.lastEventsParams.Order != "" {
		t.Errorf("expected empty Order when unset, got %q", s.lastEventsParams.Order)
	}
}

func TestGetEvents_InvalidOrder_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.EventsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/events?from=2026-01-01T00:00:00Z&order=sideways", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for invalid order, got %d", w.Code)
	}
}

// --- Sessions List Tests ---

func TestSessionsListHandler_DefaultParams(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp store.SessionsResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if resp.Total != 3 {
		t.Errorf("expected total=3, got %d", resp.Total)
	}
	if resp.Limit != 25 {
		t.Errorf("expected default limit=25, got %d", resp.Limit)
	}
	if resp.Offset != 0 {
		t.Errorf("expected default offset=0, got %d", resp.Offset)
	}
}

// An omitted to parameter reaches the store as the zero time, which the
// store reads as no upper bound. Ending the range at the API's clock
// instead dropped a session whose started_at, stamped by Postgres,
// read ahead of that clock.
func TestSessionsListHandler_OmittedTo_IsOpenEnded(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions?from=1970-01-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if s.lastSessionsParams == nil {
		t.Fatal("GetSessions not called")
	}
	if !s.lastSessionsParams.To.IsZero() {
		t.Errorf("expected zero To for an omitted to, got %v", s.lastSessionsParams.To)
	}
}

// With no to parameter there is no end for from to pass, so a from
// ahead of the API's clock is a valid, open-ended range.
func TestSessionsListHandler_FutureFromWithoutTo_Returns200(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	from := time.Now().UTC().Add(time.Hour).Format(time.RFC3339)
	req := httptest.NewRequest("GET", "/v1/sessions?from="+from, nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
}

func TestSessionsListHandler_ExplicitTo_ThreadsToStore(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET",
		"/v1/sessions?from=2026-01-01T00:00:00Z&to=2026-02-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if s.lastSessionsParams == nil {
		t.Fatal("GetSessions not called")
	}
	if got := s.lastSessionsParams.To.Format(time.RFC3339); got != "2026-02-01T00:00:00Z" {
		t.Errorf("expected To=2026-02-01T00:00:00Z, got %s", got)
	}
}

func TestSessionsListHandler_FromAfterTo_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET",
		"/v1/sessions?from=2026-02-01T00:00:00Z&to=2026-01-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for from after to, got %d", w.Code)
	}
}

// A to parameter that parses to the zero time would reach the store as
// "no upper bound", so the handler refuses it instead.
func TestSessionsListHandler_ZeroTo_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET",
		"/v1/sessions?from=0001-01-01T00:00:00Z&to=0001-01-01T00:00:00Z", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for a zero-time to, got %d", w.Code)
	}
	if s.lastSessionsParams != nil {
		t.Error("GetSessions must not be called for a zero-time to")
	}
}

func TestSessionsListHandler_StateFilter(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions?state=active", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp store.SessionsResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	for _, sess := range resp.Sessions {
		if sess.State != "active" {
			t.Errorf("expected all sessions to be active, got %s", sess.State)
		}
	}
}

func TestSessionsListHandler_InvalidState(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions?state=bogus", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for invalid state, got %d", w.Code)
	}
}

func TestSessionsListHandler_InvalidSort(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions?sort=hacker", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for invalid sort, got %d", w.Code)
	}
}

func TestSessionsListHandler_LimitExceedsMax(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions?limit=200", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for limit>100, got %d", w.Code)
	}
}

func TestSessionsListHandler_ErrorTypeFilter_MultiValue(t *testing.T) {
	// The error_type filter accepts multi-value (comma or
	// repeated) and forwards it to the store. The store's EXISTS
	// subquery is covered by integration tests; here we just prove
	// the handler parses and threads the list through.
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET",
		"/v1/sessions?error_type=rate_limit,context_overflow&error_type=timeout",
		nil,
	)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	p := s.lastSessionsParams
	if p == nil {
		t.Fatal("GetSessions not called")
	}
	assertStringSliceEqual(
		t, "error_type", p.ErrorTypes,
		[]string{"rate_limit", "context_overflow", "timeout"},
	)
}

func TestSessionsListHandler_MCPServerFilter_MultiValue(t *testing.T) {
	// ?mcp_server= forwards a comma-or-repeated list of names
	// to params.MCPServers. The store EXISTS subquery against
	// jsonb_array_elements(sessions.context->'mcp_servers') is covered
	// by integration tests; this case proves the handler parses and
	// threads the list through.
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET",
		"/v1/sessions?mcp_server=demo,filesystem&mcp_server=github",
		nil,
	)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	p := s.lastSessionsParams
	if p == nil {
		t.Fatal("GetSessions not called")
	}
	assertStringSliceEqual(
		t, "mcp_server", p.MCPServers,
		[]string{"demo", "filesystem", "github"},
	)
}

func TestSessionsListHandler_ClientTypeFilter_MultiValue(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET",
		"/v1/sessions?client_type=claude_code,flightdeck_sensor",
		nil,
	)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	p := s.lastSessionsParams
	if p == nil {
		t.Fatal("GetSessions not called")
	}
	assertStringSliceEqual(t, "client_type", p.ClientTypes, []string{"claude_code", "flightdeck_sensor"})
}

func TestSessionsListHandler_InvalidClientType(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	// A value outside the client type registry (cursor and the other
	// reserved integrations are registry values, so they are accepted).
	req := httptest.NewRequest("GET", "/v1/sessions?client_type=windsurf", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for invalid client_type, got %d", w.Code)
	}
	for _, want := range []string{"claude_code", "otlp"} {
		if !strings.Contains(w.Body.String(), want) {
			t.Errorf("error should list the registry's values (%s); got %s", want, w.Body.String())
		}
	}
}

// ----- Operator-actionable enrichment facet filters -----

func TestSessionsListHandler_CloseReasonFilter_MultiValue(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET",
		"/v1/sessions?close_reason=normal_exit,directive_shutdown&close_reason=policy_block",
		nil,
	)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	p := s.lastSessionsParams
	if p == nil {
		t.Fatal("GetSessions not called")
	}
	assertStringSliceEqual(t, "close_reason", p.CloseReasons,
		[]string{"normal_exit", "directive_shutdown", "policy_block"})
}

func TestSessionsListHandler_CloseReasonFilter_OutOfBand_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions?close_reason=bogus", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for invalid close_reason, got %d", w.Code)
	}
	if !strings.Contains(w.Body.String(), "normal_exit") {
		t.Errorf("error should list allowed values; got %s", w.Body.String())
	}
}

func TestSessionsListHandler_EstimatedViaFilter_MultiValue(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET", "/v1/sessions?estimated_via=tiktoken,heuristic", nil,
	)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	p := s.lastSessionsParams
	if p == nil {
		t.Fatal("GetSessions not called")
	}
	assertStringSliceEqual(t, "estimated_via", p.EstimatedVias,
		[]string{"tiktoken", "heuristic"})
}

func TestSessionsListHandler_EstimatedViaFilter_OutOfBand_Returns400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions?estimated_via=fancy", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400 for invalid estimated_via, got %d", w.Code)
	}
}

func TestSessionsListHandler_TerminalToggle(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions?terminal=true", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	p := s.lastSessionsParams
	if p == nil {
		t.Fatal("GetSessions not called")
	}
	if !p.TerminalOnly {
		t.Errorf("expected TerminalOnly=true, got %v", p.TerminalOnly)
	}
}

func TestSessionsListHandler_MatchedEntryIDFilter_MultiValue(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET",
		"/v1/sessions?matched_entry_id=11111111-0000-0000-0000-000000000000,22222222-0000-0000-0000-000000000000",
		nil,
	)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	p := s.lastSessionsParams
	if p == nil {
		t.Fatal("GetSessions not called")
	}
	assertStringSliceEqual(t, "matched_entry_id", p.MatchedEntryIDs,
		[]string{
			"11111111-0000-0000-0000-000000000000",
			"22222222-0000-0000-0000-000000000000",
		})
}

func TestSessionsListHandler_OriginatingCallContextFilter_MultiValue(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET",
		"/v1/sessions?originating_call_context=call_tool,read_resource",
		nil,
	)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	p := s.lastSessionsParams
	if p == nil {
		t.Fatal("GetSessions not called")
	}
	assertStringSliceEqual(t, "originating_call_context", p.OriginatingCallContexts,
		[]string{"call_tool", "read_resource"})
}

func TestSessionsListHandler_AcceptsNewSortColumns(t *testing.T) {
	// last_seen_at, model, hostname join the original {started_at,
	// duration, tokens_used, flavor} allow-list. Any of them must
	// 200 through the handler.
	for _, sort := range []string{"last_seen_at", "model", "hostname"} {
		s := &mockStore{}
		handler := handlers.SessionsListHandler(store.WrapStore(s))
		req := httptest.NewRequest(
			"GET", "/v1/sessions?sort="+sort, nil,
		)
		w := httptest.NewRecorder()
		handler(w, req)
		if w.Code != http.StatusOK {
			t.Errorf("sort=%s: expected 200, got %d body=%s",
				sort, w.Code, w.Body.String())
		}
		if s.lastSessionsParams == nil || s.lastSessionsParams.Sort != sort {
			t.Errorf("sort=%s: param not forwarded (%+v)",
				sort, s.lastSessionsParams)
		}
	}
}

func TestSessionsListHandler_QueryFilter(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions?q=research", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp store.SessionsResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	for _, sess := range resp.Sessions {
		if !strings.Contains(strings.ToLower(sess.Flavor), "research") {
			t.Errorf("expected filtered flavor to contain 'research', got %s", sess.Flavor)
		}
	}
}

func TestSessionsListHandler_IncludesContext(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SessionsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/sessions", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp store.SessionsResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if len(resp.Sessions) == 0 {
		t.Fatal("expected at least one session")
	}
	ctx := resp.Sessions[0].Context
	if ctx == nil {
		t.Fatal("expected non-nil context on first session")
	}
	if ctx["os"] != "Linux" {
		t.Errorf("expected context.os=Linux, got %v", ctx["os"])
	}
}

func TestSearchReturnsExtendedSessionFields(t *testing.T) {
	s := &mockStore{}
	handler := handlers.SearchHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/search?q=test", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp store.SearchResults
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if len(resp.Sessions) == 0 {
		t.Fatal("expected at least one session result")
	}
	sess := resp.Sessions[0]
	if sess.Model != "claude-sonnet-4-6" {
		t.Errorf("expected model=claude-sonnet-4-6, got %s", sess.Model)
	}
	if sess.TokensUsed != 3000 {
		t.Errorf("expected tokens_used=3000, got %d", sess.TokensUsed)
	}
	if sess.Context == nil {
		t.Fatal("expected non-nil context")
	}
	if sess.Context["os"] != "Linux" {
		t.Errorf("expected context.os=Linux, got %v", sess.Context["os"])
	}
}

// --- Token CRUD ---

func TestTokensListHandler_ReturnsRows(t *testing.T) {
	s := &mockStore{tokens: []store.AccessTokenRow{{ID: "a", Name: "Dev", Prefix: "ftd_aaaa"}}}
	handler := handlers.AccessTokensListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/tokens", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var out []store.AccessTokenRow
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	if len(out) != 1 || out[0].ID != "a" {
		t.Errorf("expected 1 row with id=a, got %+v", out)
	}
}

func TestTokenCreateHandler_ReturnsPlaintextOnce(t *testing.T) {
	s := &mockStore{}
	handler := handlers.AccessTokenCreateHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/tokens",
		bytes.NewBufferString(`{"name":"Production K8s"}`))
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusCreated {
		t.Fatalf("expected 201, got %d", w.Code)
	}
	var out store.CreatedAccessTokenResponse
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	if out.RawToken == "" {
		t.Error("expected raw token in create response")
	}
	if out.Name != "Production K8s" {
		t.Errorf("expected name passthrough, got %q", out.Name)
	}
	// Subsequent list must NOT include the raw token field -- only
	// the projection. Json-decoding into AccessTokenRow (which has no
	// RawToken field) proves we get the safe shape back.
	listHandler := handlers.AccessTokensListHandler(store.WrapStore(s))
	listReq := httptest.NewRequest("GET", "/v1/tokens", nil)
	listW := httptest.NewRecorder()
	listHandler(listW, listReq)
	if !strings.Contains(listW.Body.String(), out.ID) {
		t.Error("expected new token id in subsequent list response")
	}
	if strings.Contains(listW.Body.String(), out.RawToken) {
		t.Errorf("list response must not leak raw token, body=%s", listW.Body.String())
	}
}

func TestTokenCreateHandler_EmptyName400(t *testing.T) {
	s := &mockStore{}
	handler := handlers.AccessTokenCreateHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/tokens", bytes.NewBufferString(`{"name":""}`))
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestTokenDeleteHandler_DevTokenReturns403(t *testing.T) {
	s := &mockStore{tokens: []store.AccessTokenRow{{ID: devTokenID, Name: "Development Token"}}}
	mux := http.NewServeMux()
	mux.Handle("DELETE /v1/tokens/{id}", handlers.AccessTokenDeleteHandler(store.WrapStore(s)))
	req := httptest.NewRequest("DELETE", "/v1/tokens/"+devTokenID, nil)
	w := httptest.NewRecorder()
	mux.ServeHTTP(w, req)
	if w.Code != http.StatusForbidden {
		t.Errorf("expected 403, got %d", w.Code)
	}
	if !strings.Contains(w.Body.String(), "Development Token") {
		t.Errorf("expected mention of Development Token in body, got %s", w.Body.String())
	}
}

func TestTokenDeleteHandler_UnknownIdReturns404(t *testing.T) {
	s := &mockStore{}
	mux := http.NewServeMux()
	mux.Handle("DELETE /v1/tokens/{id}", handlers.AccessTokenDeleteHandler(store.WrapStore(s)))
	req := httptest.NewRequest("DELETE", "/v1/tokens/"+unknownID, nil)
	w := httptest.NewRecorder()
	mux.ServeHTTP(w, req)
	if w.Code != http.StatusNotFound {
		t.Errorf("expected 404, got %d", w.Code)
	}
}

func TestTokenDeleteHandler_DeletesRealToken(t *testing.T) {
	s := &mockStore{tokens: []store.AccessTokenRow{
		{ID: realTokenID, Name: "Production"},
		{ID: devTokenID, Name: "Development Token"},
	}}
	mux := http.NewServeMux()
	mux.Handle("DELETE /v1/tokens/{id}", handlers.AccessTokenDeleteHandler(store.WrapStore(s)))
	req := httptest.NewRequest("DELETE", "/v1/tokens/"+realTokenID, nil)
	w := httptest.NewRecorder()
	mux.ServeHTTP(w, req)
	if w.Code != http.StatusNoContent {
		t.Errorf("expected 204, got %d", w.Code)
	}
	if len(s.tokens) != 1 || s.tokens[0].ID != devTokenID {
		t.Errorf("expected only dev token to remain, got %+v", s.tokens)
	}
}

func TestTokenRenameHandler_DevToken403(t *testing.T) {
	s := &mockStore{tokens: []store.AccessTokenRow{{ID: devTokenID, Name: "Development Token"}}}
	mux := http.NewServeMux()
	mux.Handle("PATCH /v1/tokens/{id}", handlers.AccessTokenRenameHandler(store.WrapStore(s)))
	req := httptest.NewRequest("PATCH", "/v1/tokens/"+devTokenID, bytes.NewBufferString(`{"name":"Renamed"}`))
	w := httptest.NewRecorder()
	mux.ServeHTTP(w, req)
	if w.Code != http.StatusForbidden {
		t.Errorf("expected 403, got %d", w.Code)
	}
}

func TestTokenRenameHandler_RenamesRealToken(t *testing.T) {
	s := &mockStore{tokens: []store.AccessTokenRow{{ID: realTokenID, Name: "Old"}}}
	mux := http.NewServeMux()
	mux.Handle("PATCH /v1/tokens/{id}", handlers.AccessTokenRenameHandler(store.WrapStore(s)))
	req := httptest.NewRequest("PATCH", "/v1/tokens/"+realTokenID, bytes.NewBufferString(`{"name":"New"}`))
	w := httptest.NewRecorder()
	mux.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("expected 200, got %d", w.Code)
	}
	var got store.AccessTokenRow
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got.Name != "New" {
		t.Errorf("expected name=New, got %q", got.Name)
	}
}

// --- DeleteCustomDirectivesHandler ---

func TestDeleteCustomDirectivesHandler_DeletesMatchingPrefix(t *testing.T) {
	s := &mockStore{customDirectives: []store.CustomDirective{
		{ID: "1", Name: "smoke_foo", Flavor: "f"},
		{ID: "2", Name: "smoke_bar", Flavor: "f"},
		{ID: "3", Name: "prod_keep", Flavor: "f"},
	}}
	handler := handlers.DeleteCustomDirectivesHandler(store.WrapStore(s))
	req := httptest.NewRequest("DELETE", "/v1/directives/custom?name_prefix=smoke_", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var resp handlers.DeleteCustomDirectivesResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if resp.Deleted != 2 {
		t.Errorf("expected deleted=2, got %d", resp.Deleted)
	}
	if len(s.customDirectives) != 1 {
		t.Errorf("expected 1 remaining directive, got %d", len(s.customDirectives))
	}
}

func TestDeleteCustomDirectivesHandler_RequiresNamePrefix(t *testing.T) {
	handler := handlers.DeleteCustomDirectivesHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("DELETE", "/v1/directives/custom", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

// --- PolicyUpdateHandler branch coverage ---

func TestPolicyUpdateHandler_MissingID(t *testing.T) {
	handler := handlers.PolicyUpdateHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("PUT", "/v1/policies/", bytes.NewBufferString(`{}`))
	// No path value set -- handler reads r.PathValue("id") == "".
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestPolicyUpdateHandler_NotFound(t *testing.T) {
	handler := handlers.PolicyUpdateHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("PUT", "/v1/policies/"+unknownID, bytes.NewBufferString(
		`{"scope":"flavor","scope_value":"x","token_limit":100}`,
	))
	req.SetPathValue("id", unknownID)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusNotFound {
		t.Errorf("expected 404, got %d", w.Code)
	}
}

func TestPolicyUpdateHandler_InvalidJSON(t *testing.T) {
	limit := int64(100)
	s := &mockStore{policies: []store.Policy{{ID: testPolicyID, Scope: "flavor", ScopeValue: "x", TokenLimit: &limit}}}
	handler := handlers.PolicyUpdateHandler(store.WrapStore(s))
	req := httptest.NewRequest("PUT", "/v1/policies/"+testPolicyID, bytes.NewBufferString(`{not-json`))
	req.SetPathValue("id", testPolicyID)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestPolicyUpdateHandler_InvalidRequest(t *testing.T) {
	limit := int64(100)
	s := &mockStore{policies: []store.Policy{{ID: testPolicyID, Scope: "flavor", ScopeValue: "x", TokenLimit: &limit}}}
	handler := handlers.PolicyUpdateHandler(store.WrapStore(s))
	body := `{"scope":"flavor","scope_value":"x","token_limit":100,"warn_at_pct":0}`
	req := httptest.NewRequest("PUT", "/v1/policies/"+testPolicyID, bytes.NewBufferString(body))
	req.SetPathValue("id", testPolicyID)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

// --- PolicyDeleteHandler missing-id branch ---

func TestPolicyDeleteHandler_MissingID(t *testing.T) {
	handler := handlers.PolicyDeleteHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("DELETE", "/v1/policies/", nil)
	w := httptest.NewRecorder()
	handler(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

// --- AgentsListHandler ---

func TestAgentsListHandler_200_DefaultParams(t *testing.T) {
	s := &mockStore{agentListResult: &store.AgentListResponse{
		Agents: []store.AgentSummary{
			{AgentID: "a1", AgentName: "alice"},
		},
		Total: 1, Limit: 25, Offset: 0, HasMore: false,
	}}
	h := handlers.AgentsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/agents", nil)
	w := httptest.NewRecorder()
	h(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	var got store.AgentListResponse
	if err := json.NewDecoder(w.Body).Decode(&got); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if got.Total != 1 || len(got.Agents) != 1 {
		t.Errorf("body: %+v", got)
	}
	// Defaults: limit=25, offset=0, sort=last_seen_at, order=desc.
	if s.lastAgentListParams == nil {
		t.Fatal("handler should have called ListAgents")
	}
	p := s.lastAgentListParams
	if p.Limit != 25 || p.Offset != 0 {
		t.Errorf("defaults: limit=%d offset=%d", p.Limit, p.Offset)
	}
	if p.Sort != "last_seen_at" || p.Order != "desc" {
		t.Errorf("defaults: sort=%q order=%q", p.Sort, p.Order)
	}
}

func TestAgentsListHandler_ParsesMultiValueFilters(t *testing.T) {
	s := &mockStore{}
	h := handlers.AgentsListHandler(store.WrapStore(s))
	// Comma-separated AND repeated — handler accepts both.
	req := httptest.NewRequest(
		"GET",
		"/v1/agents?agent_type=coding,production&state=active&state=idle&hostname=h1,h2",
		nil,
	)
	w := httptest.NewRecorder()
	h(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	p := s.lastAgentListParams
	if p == nil {
		t.Fatal("ListAgents not called")
	}
	assertStringSliceEqual(t, "agent_type", p.AgentType, []string{"coding", "production"})
	assertStringSliceEqual(t, "state", p.State, []string{"active", "idle"})
	assertStringSliceEqual(t, "hostname", p.Hostname, []string{"h1", "h2"})
}

func TestAgentsListHandler_400_OnInvalidAgentType(t *testing.T) {
	h := handlers.AgentsListHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("GET", "/v1/agents?agent_type=autonomous", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("expected 400, got %d", w.Code)
	}
	if !strings.Contains(w.Body.String(), "coding, production") {
		t.Errorf("error message should list allowed values; got %s", w.Body.String())
	}
}

func TestAgentsListHandler_400_OnInvalidClientType(t *testing.T) {
	h := handlers.AgentsListHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("GET", "/v1/agents?client_type=bogus", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestAgentsListHandler_400_OnInvalidState(t *testing.T) {
	h := handlers.AgentsListHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("GET", "/v1/agents?state=sleeping", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestAgentsListHandler_400_OnInvalidSort(t *testing.T) {
	h := handlers.AgentsListHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("GET", "/v1/agents?sort=agent_id", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
	if !strings.Contains(w.Body.String(), "last_seen_at") {
		t.Errorf("error should list allowed sort columns; got %s", w.Body.String())
	}
}

func TestAgentsListHandler_400_OnLimitOver100(t *testing.T) {
	h := handlers.AgentsListHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("GET", "/v1/agents?limit=101", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
	if !strings.Contains(w.Body.String(), "maximum of 100") {
		t.Errorf("error body: %s", w.Body.String())
	}
}

func TestAgentsListHandler_400_OnInvalidUpdatedSince(t *testing.T) {
	h := handlers.AgentsListHandler(store.WrapStore(&mockStore{}))
	req := httptest.NewRequest("GET", "/v1/agents?updated_since=not-a-date", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusBadRequest {
		t.Errorf("expected 400, got %d", w.Code)
	}
}

func TestAgentsListHandler_IgnoresUnknownParams(t *testing.T) {
	// Future-compatibility: unknown params must not 400. The handler
	// simply never reads them; they pass through as no-ops.
	s := &mockStore{}
	h := handlers.AgentsListHandler(store.WrapStore(s))
	req := httptest.NewRequest(
		"GET",
		"/v1/agents?fleet_version=42&future_flag=true",
		nil,
	)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusOK {
		t.Errorf("unknown params should be silently ignored; got %d body=%s", w.Code, w.Body.String())
	}
}

func TestAgentsListHandler_500_OnStoreError(t *testing.T) {
	s := &mockStore{agentListErr: fmt.Errorf("pool exhausted")}
	h := handlers.AgentsListHandler(store.WrapStore(s))
	req := httptest.NewRequest("GET", "/v1/agents", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusInternalServerError {
		t.Errorf("expected 500, got %d", w.Code)
	}
	if !strings.Contains(w.Body.String(), "internal server error") {
		t.Errorf("should return generic 500 body; got %s", w.Body.String())
	}
}

func assertStringSliceEqual(t *testing.T, label string, got, want []string) {
	t.Helper()
	if len(got) != len(want) {
		t.Errorf("%s: len mismatch — got %v want %v", label, got, want)
		return
	}
	for i := range want {
		if got[i] != want[i] {
			t.Errorf("%s[%d]: got %q want %q", label, i, got[i], want[i])
		}
	}
}

// --- AdminReconcileAgentsHandler ---

func TestAdminReconcileHandler_200_OnCleanRun(t *testing.T) {
	s := &mockStore{reconcileResult: &store.ReconcileResult{
		AgentsScanned:   5,
		AgentsUpdated:   2,
		CountersUpdated: map[string]int{"total_sessions": 2, "total_tokens": 1},
		DurationMs:      42,
		Errors:          []string{},
	}}
	h := handlers.AdminReconcileAgentsHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/admin/reconcile-agents", nil)
	w := httptest.NewRecorder()
	h(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}
	var got store.ReconcileResult
	if err := json.NewDecoder(w.Body).Decode(&got); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if got.AgentsScanned != 5 || got.AgentsUpdated != 2 {
		t.Errorf("body mismatch: %+v", got)
	}
	if got.CountersUpdated["total_sessions"] != 2 {
		t.Errorf("counters: %+v", got.CountersUpdated)
	}
}

func TestAdminReconcileHandler_207_OnPartialErrors(t *testing.T) {
	s := &mockStore{reconcileResult: &store.ReconcileResult{
		AgentsScanned:   5,
		AgentsUpdated:   3,
		CountersUpdated: map[string]int{"total_sessions": 3},
		DurationMs:      99,
		Errors: []string{
			"agent 00000000-0000-0000-0000-000000000001: tx begin: context canceled",
		},
	}}
	h := handlers.AdminReconcileAgentsHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/admin/reconcile-agents", nil)
	w := httptest.NewRecorder()
	h(w, req)

	if w.Code != http.StatusMultiStatus {
		t.Fatalf("expected 207, got %d", w.Code)
	}
	var got store.ReconcileResult
	if err := json.NewDecoder(w.Body).Decode(&got); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if len(got.Errors) != 1 {
		t.Errorf("expected 1 error in body, got %d", len(got.Errors))
	}
}

func TestAdminReconcileHandler_500_OnFatalError(t *testing.T) {
	s := &mockStore{reconcileErr: fmt.Errorf("list agents: pool timeout")}
	h := handlers.AdminReconcileAgentsHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/admin/reconcile-agents", nil)
	w := httptest.NewRecorder()
	h(w, req)

	if w.Code != http.StatusInternalServerError {
		t.Fatalf("expected 500, got %d", w.Code)
	}
	// Body must not leak internal error details to the client. The
	// slog.Error line records the full string; the response body is
	// the generic "internal server error" used by every other 500
	// path in this package.
	if !strings.Contains(w.Body.String(), "internal server error") {
		t.Errorf("expected generic 500 body, got %s", w.Body.String())
	}
}

func TestAdminReconcileHandler_409_OnConcurrentInvocation(t *testing.T) {
	// Slow mock simulates a reconcile in progress. First request
	// acquires the handler's process-level mutex; second request
	// arrives while the lock is held and must return 409.
	started := make(chan struct{})
	release := make(chan struct{})
	s := &slowReconcileStore{
		started: started,
		release: release,
		result: &store.ReconcileResult{
			AgentsScanned:   1,
			AgentsUpdated:   0,
			CountersUpdated: map[string]int{},
			Errors:          []string{},
		},
	}
	h := handlers.AdminReconcileAgentsHandler(store.WrapStore(s))

	firstDone := make(chan *httptest.ResponseRecorder)
	go func() {
		w := httptest.NewRecorder()
		h(w, httptest.NewRequest("POST", "/v1/admin/reconcile-agents", nil))
		firstDone <- w
	}()
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("first reconcile never started")
	}

	// Second call arrives while the first holds the lock.
	w2 := httptest.NewRecorder()
	h(w2, httptest.NewRequest("POST", "/v1/admin/reconcile-agents", nil))
	if w2.Code != http.StatusConflict {
		t.Errorf("expected 409, got %d body=%s", w2.Code, w2.Body.String())
	}

	close(release)
	w1 := <-firstDone
	if w1.Code != http.StatusOK {
		t.Errorf("first call should return 200, got %d", w1.Code)
	}
}

// slowReconcileStore blocks ReconcileAgents until the test releases it
// so the concurrent-409 test can observe the mutex-held state.
type slowReconcileStore struct {
	mockStore
	started chan struct{}
	release chan struct{}
	result  *store.ReconcileResult
}

func (s *slowReconcileStore) ReconcileAgents(
	_ context.Context,
	_ time.Duration,
) (*store.ReconcileResult, error) {
	close(s.started)
	<-s.release
	return s.result, nil
}

// --- AdminReconcileAgentsHandler — orphan-delete threshold parsing ---

func TestAdminReconcileHandler_DefaultsOrphanThresholdTo30Days(t *testing.T) {
	s := &mockStore{}
	h := handlers.AdminReconcileAgentsHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/admin/reconcile-agents", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	if s.lastReconcileOrphanThreshold != store.DefaultOrphanDeleteThreshold {
		t.Errorf("default orphan threshold not applied: %v", s.lastReconcileOrphanThreshold)
	}
}

func TestAdminReconcileHandler_HonoursOrphanThresholdSecsOverride(t *testing.T) {
	s := &mockStore{}
	h := handlers.AdminReconcileAgentsHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/admin/reconcile-agents?orphan_threshold_secs=3600", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	if s.lastReconcileOrphanThreshold != time.Hour {
		t.Errorf("threshold should be 1h, got %v", s.lastReconcileOrphanThreshold)
	}
}

func TestAdminReconcileHandler_OrphanThresholdZeroSkipsDelete(t *testing.T) {
	s := &mockStore{}
	h := handlers.AdminReconcileAgentsHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/admin/reconcile-agents?orphan_threshold_secs=0", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", w.Code, w.Body.String())
	}
	if s.lastReconcileOrphanThreshold != 0 {
		t.Errorf("0 should pass through verbatim (skip delete), got %v", s.lastReconcileOrphanThreshold)
	}
}

func TestAdminReconcileHandler_400_OnAbsurdlySmallOrphanThreshold(t *testing.T) {
	s := &mockStore{}
	h := handlers.AdminReconcileAgentsHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/admin/reconcile-agents?orphan_threshold_secs=10", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for orphan_threshold_secs<60, got %d", w.Code)
	}
}

func TestAdminReconcileHandler_400_OnMalformedOrphanThreshold(t *testing.T) {
	s := &mockStore{}
	h := handlers.AdminReconcileAgentsHandler(store.WrapStore(s))
	req := httptest.NewRequest("POST", "/v1/admin/reconcile-agents?orphan_threshold_secs=oops", nil)
	w := httptest.NewRecorder()
	h(w, req)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("expected 400, got %d", w.Code)
	}
}

// ----- MCP Protection Policy stubs ------------------------------------
//
// These stubs let the existing mockStore continue to satisfy the
// Querier interface after the MCP policy store added 13 new methods. Tests in this
// file don't exercise MCP policy behaviour; the handler-level MCP
// policy tests live in api/internal/handlers/mcp_policy_test.go and
// mcp_policy_versions_test.go with their own focused stubs.

func (m *mockStore) EnsureGlobalMCPPolicy(_ context.Context) error { return nil }
func (m *mockStore) GetGlobalMCPPolicy(_ context.Context) (*store.MCPPolicy, error) {
	return nil, nil
}
func (m *mockStore) GetMCPPolicy(_ context.Context, _ string) (*store.MCPPolicy, error) {
	return nil, nil
}
func (m *mockStore) CreateMCPPolicy(_ context.Context, _ string, _ store.MCPPolicyMutation, _ []store.MCPPolicyEntry, _ *string) (*store.MCPPolicy, error) {
	return nil, nil
}
func (m *mockStore) UpdateMCPPolicy(_ context.Context, _, _ string, _ store.MCPPolicyMutation, _ []store.MCPPolicyEntry, _ *string, _ map[string]any) (*store.MCPPolicy, error) {
	return nil, nil
}
func (m *mockStore) DeleteMCPPolicy(_ context.Context, _ string, _ *string) error { return nil }
func (m *mockStore) ResolveMCPPolicy(_ context.Context, _, _, _ string) (*store.MCPPolicyResolveResult, error) {
	return nil, nil
}
func (m *mockStore) ListMCPPolicyAuditLog(_ context.Context, _, _, _ string, _, _ *time.Time, _, _ int) ([]store.MCPPolicyAuditLog, error) {
	return nil, nil
}
func (m *mockStore) GetMCPPolicyMetrics(_ context.Context, _, _, _ string) (*store.MCPPolicyMetrics, error) {
	return nil, nil
}
