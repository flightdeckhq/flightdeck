package handlers

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

// familiesStore records the listing asked for.
type familiesStore struct {
	store.Querier
	asked *store.AgentFamiliesParams
}

func (f *familiesStore) ListAgentFamilies(_ context.Context, p store.AgentFamiliesParams) (*store.AgentFamiliesResponse, error) {
	f.asked = &p
	return &store.AgentFamiliesResponse{
		Agents: []store.AgentFamilyRow{{AgentSummary: store.AgentSummary{AgentID: "a", AgentName: "child"}, RootAgentID: "r"}},
		Total:  1, FleetTotal: 7, Limit: p.Limit,
	}, nil
}

func getFamilies(t *testing.T, query string) (*store.AgentFamiliesParams, *httptest.ResponseRecorder) {
	t.Helper()
	s := &familiesStore{}
	w := httptest.NewRecorder()
	AgentFamiliesHandler(s)(w, httptest.NewRequest(http.MethodGet, "/v1/agents/families"+query, nil))
	return s.asked, w
}

func TestAgentFamiliesHandler_Defaults(t *testing.T) {
	asked, w := getFamilies(t, "")
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body)
	}
	want := store.AgentFamiliesParams{Filters: map[string][]string{}, Sort: "last_seen_at", Order: "desc", Limit: 25}
	if !reflect.DeepEqual(*asked, want) {
		t.Errorf("asked %+v, want %+v", *asked, want)
	}
	var body struct {
		Agents []map[string]any `json:"agents"`
		Total  int              `json:"total"`
		Fleet  int              `json:"fleet_total"`
	}
	if err := json.NewDecoder(w.Body).Decode(&body); err != nil {
		t.Fatal(err)
	}
	// The row's own fields and its family's head are side by side.
	if len(body.Agents) != 1 || body.Agents[0]["agent_name"] != "child" || body.Agents[0]["root_agent_id"] != "r" ||
		body.Total != 1 || body.Fleet != 7 {
		t.Errorf("body %+v", body)
	}
}

func TestAgentFamiliesHandler_ReadsEveryParameter(t *testing.T) {
	const id = "11111111-1111-4111-8111-111111111111"
	q := url.Values{
		"q": {"  100%_a,b "}, "agent_id": {id}, "sort": {"cost_usd_7d"}, "order": {"asc"}, "limit": {"100"}, "offset": {"350"},
	}
	filters := map[string][]string{
		"state": {"active", "idle"}, "agent_type": {"coding"}, "client_type": {"otlp", "cursor"},
	}
	for _, key := range store.AgentFacetKeys {
		if filters[key] == nil {
			// A value is taken whole, commas and all.
			filters[key] = []string{key + ", one", key + " two"}
		}
		q[key] = filters[key]
	}
	q.Add("git_branch", "")

	asked, w := getFamilies(t, "?"+q.Encode())
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body)
	}
	want := store.AgentFamiliesParams{
		AgentIDs: []string{id}, Filters: filters, Query: "100%_a,b",
		Sort: "cost_usd_7d", Order: "asc", Limit: 100, Offset: 350,
	}
	if !reflect.DeepEqual(*asked, want) {
		t.Errorf("asked\n     %+v\nwant %+v", *asked, want)
	}
	for _, sort := range store.AgentFamilySorts {
		if _, w := getFamilies(t, "?sort="+sort); w.Code != http.StatusOK {
			t.Errorf("sort %s: status %d", sort, w.Code)
		}
	}
}

func TestAgentFamiliesHandler_RefusesWhatItCannotRead(t *testing.T) {
	tooMany := "?" + strings.Repeat("agent_id=11111111-1111-4111-8111-111111111111&", 101)
	for query, reason := range map[string]string{
		"?state=awake":                    "invalid state: awake",
		"?state=active,idle":              "invalid state: active,idle",
		"?agent_type=autonomous":          "invalid agent_type: autonomous",
		"?client_type=netscape":           "invalid client_type: netscape",
		"?agent_id=42":                    "agent_id must be a UUID",
		tooMany:                           "too many agent_id values: at most 100",
		"?sort=total_tokens":              "invalid sort: total_tokens",
		"?order=up":                       "order must be asc or desc",
		"?limit=0":                        "limit must be a positive integer",
		"?limit=ten":                      "limit must be a positive integer",
		"?limit=101":                      "limit exceeds maximum of 100",
		"?offset=-1":                      "offset must be a non-negative integer",
		"?offset=99999999999999999999999": "offset must be a non-negative integer",
	} {
		asked, w := getFamilies(t, query)
		if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), reason) {
			t.Errorf("%.60s: %d %s, want a 400 that says %q", query, w.Code, w.Body, reason)
		}
		if asked != nil {
			t.Errorf("%.60s: the store was asked", query)
		}
	}
}
