package handlers_test

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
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

// A malformed directive_session_ids, and a session that names itself as
// its parent in either case, is a 400 naming the field; nothing is
// published and no directive is used up.
func TestEventsHandler_RefusesBadDirectiveSessionsAndASelfParent(t *testing.T) {
	const list, parent = "directive_session_ids", "parent_session_id"
	for _, tc := range []struct {
		name  string
		field string
		value any
	}{
		{"a string", list, dirRootID},
		{"an object", list, map[string]any{"0": dirRootID}},
		{"a bad id", list, []any{dirRootID, "not-a-uuid"}},
		{"a number in the list", list, []any{42}},
		{"a null in the list", list, []any{nil}},
		{"seventeen ids", list, uuids(17)},
		{"itself", parent, dirChildID},
		{"itself in upper case", parent, strings.ToUpper(dirChildID)},
	} {
		t.Run(tc.field+" "+tc.name, func(t *testing.T) {
			store := &mockDirStore{}
			code, resp, published := postDirectiveEvent(t, store, childCall(map[string]any{tc.field: tc.value}))
			if msg, _ := resp["error"].(string); code != http.StatusBadRequest || !strings.Contains(msg, tc.field) {
				t.Errorf("status %d, body %v; want 400 naming %s", code, resp, tc.field)
			}
			if len(published) != 0 || len(store.asked) != 0 {
				t.Errorf("a refused event published %d and looked up %v", len(published), store.asked)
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
