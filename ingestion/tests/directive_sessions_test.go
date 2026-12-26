package handlers_test

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/handlers"
)

const (
	dirChildID = "aaaaaaaa-2222-4222-8222-222222222222"
	dirRootID  = "bbbbbbbb-3333-4333-8333-333333333333"
)

// childCall is a sub-agent's post_call, with extra set on it.
func childCall(extra map[string]any) map[string]any {
	p := map[string]any{
		"session_id":        dirChildID,
		"parent_session_id": dirRootID,
		"agent_role":        "researcher",
		"event_type":        "post_call",
		"agent_id":          "11111111-1111-4111-8111-111111111111",
		"agent_type":        "production",
		"client_type":       "flightdeck_sensor",
	}
	for k, v := range extra {
		p[k] = v
	}
	return p
}

// postDirectiveEvent sends payload to an events handler over store and
// returns the status, the decoded body and what was published.
func postDirectiveEvent(t *testing.T, store *mockDirStore, payload map[string]any) (int, map[string]any, [][]byte) {
	t.Helper()
	body, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	pub := &mockPublisher{}
	req := httptest.NewRequest("POST", "/v1/events", bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handlers.EventsHandler(&mockValidator{valid: true}, pub, store, nil, nil)(w, req)
	var resp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode %s: %v", w.Body, err)
	}
	return w.Code, resp, pub.published
}

func uuids(n int) []string {
	out := make([]string, n)
	for i := range out {
		out[i] = fmt.Sprintf("cccccccc-0000-4000-8000-%012d", i)
	}
	return out
}

// The lookup covers the event's own session first, then the sessions the
// event lists. A parent alone lists nothing: a client that did not ask
// may discard the response to a sub-agent's event, and a directive is
// delivered once.
func TestEventsHandler_LooksUpTheSessionsTheEventLists(t *testing.T) {
	sixteen := uuids(16)
	for _, tc := range []struct {
		name  string
		extra map[string]any
		want  []string
	}{
		{"parent only", nil, []string{dirChildID}},
		{"null list", map[string]any{"directive_session_ids": nil}, []string{dirChildID}},
		{"empty list", map[string]any{"directive_session_ids": []string{}}, []string{dirChildID}},
		{"root listed", map[string]any{"directive_session_ids": []string{dirRootID}}, []string{dirChildID, dirRootID}},
		{"sixteen listed", map[string]any{"directive_session_ids": sixteen}, append([]string{dirChildID}, sixteen...)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := &mockDirStore{}
			code, resp, published := postDirectiveEvent(t, store, childCall(tc.extra))
			if code != http.StatusOK || len(published) != 1 {
				t.Fatalf("status %d, %d published: %v", code, len(published), resp)
			}
			if len(store.asked) != 1 || !slices.Equal(store.asked[0], tc.want) {
				t.Errorf("looked up %v, want %v once", store.asked, tc.want)
			}
		})
	}
}

// A malformed directive_session_ids is a 400 naming the field; nothing is
// published and no directive is used up.
func TestEventsHandler_RefusesBadDirectiveSessions(t *testing.T) {
	const list = "directive_session_ids"
	for _, tc := range []struct {
		name  string
		value any
	}{
		{"a string", dirRootID},
		{"an object", map[string]any{"0": dirRootID}},
		{"a bad id", []any{dirRootID, "not-a-uuid"}},
		{"a number in the list", []any{42}},
		{"a null in the list", []any{nil}},
		{"seventeen ids", uuids(17)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := &mockDirStore{}
			code, resp, published := postDirectiveEvent(t, store, childCall(map[string]any{list: tc.value}))
			if msg, _ := resp["error"].(string); code != http.StatusBadRequest || !strings.Contains(msg, list) {
				t.Errorf("status %d, body %v; want 400 naming %s", code, resp, list)
			}
			if len(published) != 0 || len(store.asked) != 0 {
				t.Errorf("a refused event published %d and looked up %v", len(published), store.asked)
			}
		})
	}
}

// An event that names its own session as its parent, in either case, is
// accepted and published without a parent, its other fields unchanged. A
// real parent is published as sent.
func TestEventsHandler_PublishesASelfParentAsNoParent(t *testing.T) {
	for _, tc := range []struct {
		name   string
		parent any
		want   any
	}{
		{"itself", dirChildID, nil},
		{"itself in upper case", strings.ToUpper(dirChildID), nil},
		{"another session", dirRootID, dirRootID},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sent := childCall(map[string]any{
				"event_type": "tool_call", "tool_name": "Task", "parent_session_id": tc.parent,
			})
			code, resp, published := postDirectiveEvent(t, &mockDirStore{}, sent)
			if code != http.StatusOK || len(published) != 1 {
				t.Fatalf("status %d, %d published: %v", code, len(published), resp)
			}
			var got map[string]any
			if err := json.Unmarshal(published[0], &got); err != nil {
				t.Fatal(err)
			}
			sent["parent_session_id"] = tc.want
			if !maps.Equal(got, sent) {
				t.Errorf("published %v, want %v", got, sent)
			}
		})
	}
}

// Handing out another session's directive leaves one log line, at the
// default level, with both ids; the event's own directive leaves none,
// whatever the case of its id.
func TestEventsHandler_LogsADirectiveTakenForAnotherSession(t *testing.T) {
	const line = "directive of another session delivered"
	for _, tc := range []struct {
		name      string
		addressee string
		want      int
	}{
		{"the root's", dirRootID, 1},
		{"its own", dirChildID, 0},
		{"its own in upper case", strings.ToUpper(dirChildID), 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logs bytes.Buffer
			previous := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
			t.Cleanup(func() { slog.SetDefault(previous) })

			store := &mockDirStore{directive: &handlers.DirectiveResponse{
				ID: "directive-1", SessionID: tc.addressee, Action: "shutdown",
			}}
			code, resp, _ := postDirectiveEvent(t, store, childCall(map[string]any{
				"directive_session_ids": []string{dirRootID},
			}))
			if code != http.StatusOK || resp["directive"] == nil {
				t.Fatalf("status %d: %v", code, resp)
			}
			if n := strings.Count(logs.String(), line); n != tc.want {
				t.Fatalf("%d lines, want %d: %q", n, tc.want, logs.String())
			}
			if tc.want == 0 {
				return
			}
			for _, field := range []string{
				"event_session_id=" + dirChildID,
				"directive_session_id=" + dirRootID,
				"directive_id=directive-1",
			} {
				if !strings.Contains(logs.String(), field) {
					t.Errorf("the line lacks %s: %q", field, logs.String())
				}
			}
		})
	}
}

// features is on every accepted event's response: with a directive,
// without one, and when the lookup failed. directive.session_id is the
// addressee the store reported.
func TestEventsHandler_ResponseNamesTheAddresseeAndTheFeatures(t *testing.T) {
	for _, tc := range []struct {
		name  string
		store *mockDirStore
		want  any
	}{
		{"no directive", &mockDirStore{}, nil},
		{"lookup failed", &mockDirStore{err: errors.New("database is down")}, nil},
		{"root's directive", &mockDirStore{directive: &handlers.DirectiveResponse{
			ID: "d", SessionID: dirRootID, Action: "shutdown",
		}}, dirRootID},
	} {
		t.Run(tc.name, func(t *testing.T) {
			code, resp, _ := postDirectiveEvent(t, tc.store, childCall(map[string]any{
				"directive_session_ids": []string{dirRootID},
			}))
			if code != http.StatusOK {
				t.Fatalf("status %d: %v", code, resp)
			}
			if got, _ := resp["features"].([]any); len(got) != 1 || got[0] != "child_directives" {
				t.Errorf("features = %v, want [child_directives]", resp["features"])
			}
			var got any
			if d, ok := resp["directive"].(map[string]any); ok {
				got = d["session_id"]
			}
			if got != tc.want {
				t.Errorf("directive.session_id = %v, want %v", got, tc.want)
			}
		})
	}
}

// A heartbeat asks for its own session only, names the addressee, and
// has no features list.
func TestHeartbeatHandler_NamesTheAddresseeAndAsksForItsOwnSession(t *testing.T) {
	store := &mockDirStore{directive: &handlers.DirectiveResponse{ID: "d", SessionID: dirChildID, Action: "shutdown"}}
	body := `{"session_id":"` + dirChildID + `","directive_session_ids":["` + dirRootID + `"]}`
	req := httptest.NewRequest("POST", "/v1/heartbeat", strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handlers.HeartbeatHandler(&mockValidator{valid: true}, &mockPublisher{}, store)(w, req)
	var resp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil || w.Code != http.StatusOK {
		t.Fatalf("status %d, %s, %v", w.Code, w.Body, err)
	}
	if d, _ := resp["directive"].(map[string]any); d["session_id"] != dirChildID {
		t.Errorf("directive = %v, want session_id %s", resp["directive"], dirChildID)
	}
	if _, has := resp["features"]; has {
		t.Errorf("a heartbeat's response carries features: %v", resp)
	}
	if len(store.asked) != 1 || !slices.Equal(store.asked[0], []string{dirChildID}) {
		t.Errorf("looked up %v, want its own session once", store.asked)
	}
}

// postHeartbeat sends a heartbeat of the root, with value as its
// include_sub_agents unless value is "", and returns the status, the
// decoded response and what was published.
func postHeartbeat(t *testing.T, store *mockDirStore, value string) (int, map[string]any, [][]byte) {
	t.Helper()
	body := `{"session_id":"` + dirRootID + `"`
	if value != "" {
		body += `,"include_sub_agents":` + value
	}
	pub := &mockPublisher{}
	req := httptest.NewRequest("POST", "/v1/heartbeat", strings.NewReader(body+"}"))
	req.Header.Set("Authorization", "Bearer valid-token")
	w := httptest.NewRecorder()
	handlers.HeartbeatHandler(&mockValidator{valid: true}, pub, store)(w, req)
	var resp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode %s: %v", w.Body, err)
	}
	return w.Code, resp, pub.published
}

// include_sub_agents=true asks for the run and nothing else does. A value
// that is not a boolean is a 400 naming the field, and then nothing is
// published and no directive is used up.
func TestHeartbeatHandler_IncludeSubAgents(t *testing.T) {
	for _, tc := range []struct {
		value     string
		code      int
		run, self int
	}{
		{"", http.StatusOK, 0, 1},
		{"null", http.StatusOK, 0, 1},
		{"false", http.StatusOK, 0, 1},
		{"true", http.StatusOK, 1, 0},
		{`"true"`, http.StatusBadRequest, 0, 0},
		{"1", http.StatusBadRequest, 0, 0},
		{"[true]", http.StatusBadRequest, 0, 0},
		{"{}", http.StatusBadRequest, 0, 0},
	} {
		t.Run("value "+tc.value, func(t *testing.T) {
			store := &mockDirStore{}
			code, resp, published := postHeartbeat(t, store, tc.value)
			if code != tc.code {
				t.Fatalf("status %d, want %d: %v", code, tc.code, resp)
			}
			if len(store.askedRuns) != tc.run || len(store.asked) != tc.self {
				t.Errorf("runs asked %v, sessions asked %v; want %d and %d", store.askedRuns, store.asked, tc.run, tc.self)
			}
			if tc.run == 1 && store.askedRuns[0] != dirRootID {
				t.Errorf("asked for the run of %s, want %s", store.askedRuns[0], dirRootID)
			}
			wantPublished := 1
			if tc.code == http.StatusBadRequest {
				wantPublished = 0
				if msg, _ := resp["error"].(string); !strings.Contains(msg, "include_sub_agents") {
					t.Errorf("the error does not name the field: %v", resp)
				}
			}
			if len(published) != wantPublished {
				t.Errorf("%d published, want %d", len(published), wantPublished)
			}
		})
	}
}

// A sub-agent's directive on its root's heartbeat names the sub-agent and
// leaves the same log line as one an event took for another session; the
// root's own leaves none. A failed lookup is still a 200 without one.
func TestHeartbeatHandler_RunDirectiveNamesTheSubAgent(t *testing.T) {
	for _, tc := range []struct {
		name  string
		store *mockDirStore
		want  any
		lines int
	}{
		{"a sub-agent's", &mockDirStore{directive: &handlers.DirectiveResponse{
			ID: "d", SessionID: dirChildID, Action: "shutdown",
		}}, dirChildID, 1},
		{"its own", &mockDirStore{directive: &handlers.DirectiveResponse{
			ID: "d", SessionID: dirRootID, Action: "shutdown",
		}}, dirRootID, 0},
		{"lookup failed", &mockDirStore{err: errors.New("database is down")}, nil, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logs bytes.Buffer
			previous := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
			t.Cleanup(func() { slog.SetDefault(previous) })

			code, resp, _ := postHeartbeat(t, tc.store, "true")
			if code != http.StatusOK {
				t.Fatalf("status %d: %v", code, resp)
			}
			var got any
			if d, ok := resp["directive"].(map[string]any); ok {
				got = d["session_id"]
			}
			if got != tc.want {
				t.Errorf("directive.session_id = %v, want %v", got, tc.want)
			}
			if n := strings.Count(logs.String(), "directive of another session delivered"); n != tc.lines {
				t.Errorf("%d lines, want %d: %q", n, tc.lines, logs.String())
			}
		})
	}
}
