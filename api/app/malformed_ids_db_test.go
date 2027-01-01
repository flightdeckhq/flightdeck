package app

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/api/internal/server"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
	"github.com/flightdeckhq/flightdeck/api/internal/ws"
	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// unknownID is a UUID no row of any test database has.
const unknownID = "deadbeef-0000-4000-8000-00000000dead"

// idRequests are the requests that name a row by an id the database stores
// as a UUID. ID stands for the id in the target or the body, name is how
// the refusal names it, and unknown is the answer to a UUID that names no
// row.
var idRequests = []struct {
	method, target, body string
	name                 string
	unknown              int
}{
	{"GET", "/v1/sessions?agent_id=ID", "", "agent_id", http.StatusOK},
	{"GET", "/v1/sessions?parent_session_id=ID", "", "parent_session_id", http.StatusOK},
	{"GET", "/v1/sessions/ID", "", "session id", http.StatusNotFound},
	{"GET", "/v1/sessions/ID/turns", "", "session id", http.StatusNotFound},
	{"GET", "/v1/agents/ID/summary", "", "agent_id", http.StatusNotFound},
	{"GET", "/v1/agents/summaries?agent_id=ID", "", "agent_id", http.StatusOK},
	{"GET", "/v1/agents/families?agent_id=ID", "", "agent_id", http.StatusOK},
	{"GET", "/v1/events?from=2026-01-01T00:00:00Z&session_id=ID", "", "session_id", http.StatusOK},
	{"GET", "/v1/events?from=2026-01-01T00:00:00Z&facets=true&session_id=ID", "", "session_id", http.StatusOK},
	{"GET", "/v1/events?from=2026-01-01T00:00:00Z&agent_id=ID", "", "agent_id", http.StatusOK},
	{"GET", "/v1/events?from=2026-01-01T00:00:00Z&before=2026-02-01T00:00:00Z&before_id=ID", "", "before_id", http.StatusOK},
	{"GET", "/v1/events/ID/content", "", "event id", http.StatusNotFound},
	{"GET", "/v1/analytics?filter_agent_id=ID", "", "filter_agent_id", http.StatusOK},
	{"GET", "/v1/analytics?filter_parent_session_id=ID", "", "filter_parent_session_id", http.StatusOK},
	{"PUT", "/v1/policies/ID", `{"scope":"flavor","scope_value":"malformed-ids-test"}`, "policy id", http.StatusNotFound},
	{"DELETE", "/v1/policies/ID", "", "policy id", http.StatusNotFound},
	{"PATCH", "/v1/access-tokens/ID", `{"name":"malformed-ids-test"}`, "token id", http.StatusNotFound},
	{"DELETE", "/v1/access-tokens/ID", "", "token id", http.StatusNotFound},
	{"POST", "/v1/directives", `{"action":"shutdown","session_id":"ID"}`, "session_id", http.StatusCreated},
	{"POST", "/v1/directives", `{"action":"shutdown","agent_id":"ID"}`, "agent_id", http.StatusNotFound},
}

// malformedIDs are values that are no UUID in the 36-character form.
// Postgres itself reads the last two as UUIDs, and SQLite does not.
var malformedIDs = map[string]string{
	"text":            "not-a-uuid",
	"not hexadecimal": "zzzzzzzz-0000-4000-8000-000000000000",
	"one digit short": unknownID[:35],
	"one digit long":  unknownID + "0",
	"SQL":             "' OR 1=1 --",
	"no hyphens":      strings.ReplaceAll(unknownID, "-", ""),
	"in braces":       "{" + unknownID + "}",
}

// Every id that the database stores as a UUID is refused with a 400 that
// names it when it is not one, on both databases, and a UUID that names no
// row keeps the endpoint's own answer, so a client can tell the two apart.
func TestAnIDThatIsNotAUUIDIsRefused(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		bus := storage.NewBus(db)
		t.Cleanup(func() { _ = bus.Close() })
		s := store.New(db, bus)
		// A directive for an unknown session is stored.
		t.Cleanup(func() {
			if _, err := db.ExecContext(context.Background(), "DELETE FROM directives WHERE session_id = $1", unknownID); err != nil {
				t.Errorf("remove the test's directives: %v", err)
			}
		})
		api := server.NewForTesting(":0", s, ws.NewHub(s), "*", nil).Handler
		serve := func(method, target, body, id string) *httptest.ResponseRecorder {
			escape := url.PathEscape
			if strings.Contains(target, "?") {
				escape = url.QueryEscape
			}
			rec := httptest.NewRecorder()
			api.ServeHTTP(rec, httptest.NewRequest(method, strings.Replace(target, "ID", escape(id), 1),
				strings.NewReader(strings.Replace(body, "ID", id, 1))))
			return rec
		}
		for _, tc := range idRequests {
			t.Run(tc.method+" "+tc.target+" "+tc.name, func(t *testing.T) {
				for what, id := range malformedIDs {
					rec := serve(tc.method, tc.target, tc.body, id)
					var answer struct {
						Error string `json:"error"`
					}
					if err := json.Unmarshal(rec.Body.Bytes(), &answer); err != nil {
						t.Errorf("%s: the answer is not JSON: %s", what, rec.Body)
					}
					if want := tc.name + " must be a UUID"; rec.Code != http.StatusBadRequest || answer.Error != want {
						t.Errorf("%s: %d %q, want 400 %q", what, rec.Code, answer.Error, want)
					}
				}
				for what, id := range map[string]string{"lower case": unknownID, "upper case": strings.ToUpper(unknownID)} {
					if rec := serve(tc.method, tc.target, tc.body, id); rec.Code != tc.unknown {
						t.Errorf("an unknown UUID in %s: %d, want %d (%s)", what, rec.Code, tc.unknown, rec.Body)
					}
				}
			})
		}
	})
}
