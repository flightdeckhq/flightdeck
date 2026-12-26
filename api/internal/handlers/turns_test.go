// The routing, the parameters and the statuses of
// GET /v1/sessions/{id}/turns, through the server's own router. What the
// answer holds is the store's (api/internal/store/turns_test.go).

package handlers_test

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/api/internal/server"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

const (
	turnsRunID    = "550e8400-e29b-41d4-a716-446655440000"
	turnsPromptID = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
)

// turnsStub answers GetSessionTurns and records what it was asked; any
// other store call panics.
type turnsStub struct {
	store.Querier
	answer *store.SessionTurns
	err    error
	asked  []store.TurnsParams
}

func (q *turnsStub) GetSessionTurns(_ context.Context, p store.TurnsParams) (*store.SessionTurns, error) {
	q.asked = append(q.asked, p)
	return q.answer, q.err
}

func getTurns(q *turnsStub, path string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	server.NewForTesting("", q, nil, "", nil).Handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
	return rec
}

func turnsError(t *testing.T, rec *httptest.ResponseRecorder) string {
	t.Helper()
	var body map[string]string
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("not an error document: %s", rec.Body)
	}
	return body["error"]
}

func TestSessionTurnsHandler_PassesTheParametersOn(t *testing.T) {
	odd := "turn:a&b%c#d;e+f=g?h/i"
	for query, want := range map[string]store.TurnsParams{
		"":                                       {},
		"?limit=":                                {},
		"?limit=1":                               {Limit: 1},
		"?limit=50":                              {Limit: 50},
		"?turn=" + url.QueryEscape(odd):          {Turn: odd},
		"?turn=none":                             {Turn: "none"},
		"?limit=5&before=turn:t-1":               {Limit: 5, Before: "turn:t-1"},
		"?before=" + url.QueryEscape(odd):        {Before: odd},
		"?before=prompt:" + turnsPromptID:        {Before: "prompt:" + turnsPromptID},
		"?turn=turn:" + strings.Repeat("x", 128): {Turn: "turn:" + strings.Repeat("x", 128)},
	} {
		// Both the bare path and the one the API is published at.
		for _, prefix := range []string{"", "/api"} {
			q := &turnsStub{answer: &store.SessionTurns{SessionID: turnsRunID}}
			rec := getTurns(q, prefix+"/v1/sessions/"+turnsRunID+"/turns"+query)
			if rec.Code != http.StatusOK {
				t.Errorf("%s%s: status %d: %s", prefix, query, rec.Code, rec.Body)
				continue
			}
			want.SessionID = turnsRunID
			if len(q.asked) != 1 || q.asked[0] != want {
				t.Errorf("%s%s: the store was asked %+v, want %+v", prefix, query, q.asked, want)
			}
		}
	}
}

func TestSessionTurnsHandler_RefusesWithoutAskingTheStore(t *testing.T) {
	for path, want := range map[string]string{
		"not-a-uuid/turns":                                          "UUID",
		turnsRunID + "x/turns":                                      "UUID",
		turnsRunID + "/turns?limit=0":                               "limit",
		turnsRunID + "/turns?limit=-1":                              "limit",
		turnsRunID + "/turns?limit=51":                              "limit",
		turnsRunID + "/turns?limit=ten":                             "limit",
		turnsRunID + "/turns?before=turn:a&turn=turn:b":             "together",
		turnsRunID + "/turns?before=none&turn=":                     "together",
		turnsRunID + "/turns?before=":                               "before must be",
		turnsRunID + "/turns?turn=":                                 "turn must be",
		turnsRunID + "/turns?turn=abc":                              "turn must be",
		turnsRunID + "/turns?turn=turn:":                            "turn must be",
		turnsRunID + "/turns?turn=turn:a+b":                         "turn must be", // a bare + is a space
		turnsRunID + "/turns?turn=turn:%C3%A9":                      "turn must be",
		turnsRunID + "/turns?turn=turn:a%0A":                        "turn must be",
		turnsRunID + "/turns?turn=turn:" + strings.Repeat("x", 129): "turn must be",
		turnsRunID + "/turns?before=prompt:1":                       "before must be",
		turnsRunID + "/turns?before=None":                           "before must be",
		turnsRunID + "/turns?turn=turn:100%":                        "URL-encode",
		turnsRunID + "/turns?turn=turn:a;b":                         "URL-encode",
	} {
		q := &turnsStub{}
		rec := getTurns(q, "/v1/sessions/"+path)
		if rec.Code != http.StatusBadRequest {
			t.Errorf("%s: status %d, want 400", path, rec.Code)
			continue
		}
		if msg := turnsError(t, rec); !strings.Contains(msg, want) {
			t.Errorf("%s: %q does not say %q", path, msg, want)
		}
		if len(q.asked) != 0 {
			t.Errorf("%s: the store was asked", path)
		}
	}
}

func TestSessionTurnsHandler_StoreOutcomes(t *testing.T) {
	for name, tc := range map[string]struct {
		err    error
		status int
		want   string
	}{
		"no such run":  {nil, http.StatusNotFound, "session not found"},
		"no such turn": {store.ErrTurnNotFound, http.StatusBadRequest, "no turn"},
		"failure":      {errors.New("SECRET dsn"), http.StatusInternalServerError, "internal server error"},
	} {
		rec := getTurns(&turnsStub{err: tc.err}, "/v1/sessions/"+turnsRunID+"/turns?turn=none")
		if rec.Code != tc.status {
			t.Errorf("%s: status %d, want %d", name, rec.Code, tc.status)
		}
		if msg := turnsError(t, rec); !strings.Contains(msg, tc.want) || strings.Contains(msg, "SECRET") {
			t.Errorf("%s: error %q", name, msg)
		}
	}
}

func TestSessionTurnsHandler_WritesTheAnswerAsJSON(t *testing.T) {
	rec := getTurns(&turnsStub{answer: &store.SessionTurns{
		SessionID: turnsRunID, TurnCount: 1, ModelsUnpriced: []string{}, BillingModes: []string{},
		Turns: []store.Turn{{Key: "turn:a&b", Source: "reported", Nodes: []store.TurnNode{}}},
	}}, "/v1/sessions/"+turnsRunID+"/turns")
	if got := rec.Header().Get("Content-Type"); got != "application/json" {
		t.Errorf("content type %q", got)
	}
	var body struct {
		SessionID string `json:"session_id"`
		Turns     []struct {
			Key    string           `json:"key"`
			Number *int             `json:"number"`
			Nodes  []map[string]any `json:"nodes"`
		} `json:"turns"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if body.SessionID != turnsRunID || len(body.Turns) != 1 || body.Turns[0].Key != "turn:a&b" ||
		body.Turns[0].Number != nil || body.Turns[0].Nodes == nil {
		t.Errorf("answer %s", rec.Body)
	}
}
