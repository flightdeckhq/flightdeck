package store

import (
	"context"
	"reflect"
	"slices"
	"sort"
	"strings"
	"testing"
	"time"
)

// clientMCPServers are the values a client could send as
// context.mcp_servers, with the server names the sessions list reads
// from each. Ingestion does not check them, so one session of any of
// these shapes must not fail a read that covers it.
var clientMCPServers = []struct {
	label, json string
	names       []string
}{
	{"names", `["alpha", "beta"]`, []string{"alpha", "beta"}},
	{"objects", `[{"name": "alpha", "transport": "stdio"}, {"name": "gamma"}]`, []string{"alpha", "gamma"}},
	{"names and objects", `["alpha", {"name": "alpha"}, {"name": "gamma"}]`, []string{"alpha", "gamma"}},
	{"json text", `["{\"name\": \"x\"}", "[1]"]`, []string{`[1]`, `{"name": "x"}`}},
	{"scalars", `[5, 1.5, true, null]`, []string{}},
	{"nested arrays", `[["alpha"], [{"name": "alpha"}], [], "delta"]`, []string{"delta"}},
	{"odd names", `[{"name": 5}, {"name": true}, {"name": null}, {"name": ["n"]}, {"transport": "stdio"}]`, []string{"5", `["n"]`, "true"}},
	{"object", `{"name": "alpha"}`, []string{}},
	{"string", `"alpha"`, []string{}},
	{"number", `7`, []string{}},
	{"null", `null`, []string{}},
	{"empty", `[]`, []string{}},
}

// oddFrameworks is a context.frameworks a client could send by mistake.
const oddFrameworks = `["langchain/0.3", 5, true, null, ["n/1"], {"name": "crewai"}]`

// seedClientContexts stores one session per clientMCPServers entry, all
// of one new agent and flavor, and returns their ids by label. Each has
// an event whose text fields hold numbers and objects.
func seedClientContexts(t *testing.T, s *Store) (flavor, agentID string, ids map[string]string) {
	t.Helper()
	now := testNow()
	flavor = "shapes-" + randomUUID(t)[:8]
	agentID = randomUUID(t)
	seedAgent(t, s, agentID, now, now, len(clientMCPServers), 0)
	ids = map[string]string{}
	for i, c := range clientMCPServers {
		id := randomUUID(t)
		ids[c.label] = id
		seedSessionRow(t, s, id, agentID, flavor, nil, nil,
			`{"os": "Linux", "frameworks": `+oddFrameworks+`, "mcp_servers": `+c.json+`}`,
			now.Add(-time.Duration(i)*time.Second), 10)
		if _, err := s.db.ExecContext(context.Background(), `
			INSERT INTO events (id, session_id, flavor, event_type, occurred_at, payload)
			VALUES ($1, $2, $3, 'llm_error', $4, $5)`,
			randomUUID(t), id, flavor, now,
			`{"error": {"error_type": 5}, "estimated_via": 1, "originating_call_context": {"k": "v"}}`); err != nil {
			t.Fatalf("seed event: %v", err)
		}
	}
	return flavor, agentID, ids
}

func TestSessionsList_ReadsServerNamesFromAnyClientShape(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		flavor, _, ids := seedClientContexts(t, s)
		resp, err := s.GetSessions(context.Background(), SessionsParams{Flavors: []string{flavor}, Limit: 100})
		if err != nil {
			t.Fatalf("GetSessions: %v", err)
		}
		if len(resp.Sessions) != len(clientMCPServers) {
			t.Fatalf("listed %d sessions, want %d", len(resp.Sessions), len(clientMCPServers))
		}
		byID := map[string]SessionListItem{}
		for _, item := range resp.Sessions {
			byID[item.SessionID] = item
		}
		for _, c := range clientMCPServers {
			got := byID[ids[c.label]]
			if !reflect.DeepEqual(got.MCPServerNames, c.names) {
				t.Errorf("%s: mcp_server_names = %q, want %q", c.label, got.MCPServerNames, c.names)
			}
			if !reflect.DeepEqual(got.ErrorTypes, []string{"5"}) {
				t.Errorf("%s: error_types = %q, want the number as text", c.label, got.ErrorTypes)
			}
		}
	})
}

func TestSessionsList_MCPServerFilterMatchesAnyClientShape(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		flavor, _, ids := seedClientContexts(t, s)
		for server, labels := range map[string][]string{
			"alpha": {"names", "objects", "names and objects"},
			"beta":  {"names"},
			"delta": {"nested arrays"},
			"5":     {"odd names"},
			"none":  {},
		} {
			resp, err := s.GetSessions(context.Background(), SessionsParams{
				Flavors: []string{flavor}, MCPServers: []string{server}, Limit: 100,
			})
			if err != nil {
				t.Fatalf("filter %s: %v", server, err)
			}
			got, want := []string{}, []string{}
			for _, item := range resp.Sessions {
				got = append(got, item.SessionID)
			}
			for _, label := range labels {
				want = append(want, ids[label])
			}
			sort.Strings(got)
			sort.Strings(want)
			if !reflect.DeepEqual(got, want) || resp.Total != len(want) {
				t.Errorf("filter %s: %d sessions (total %d), want those of %v", server, len(got), resp.Total, labels)
			}
		}
	})
}

// Every other read that covers the sessions or their events answers.
func TestReadsSurviveAnyClientContextShape(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		ctx := context.Background()
		flavor, agentID, ids := seedClientContexts(t, s)
		from, to := testNow().Add(-time.Hour), testNow().Add(time.Hour)
		events := EventsParams{Flavor: flavor, From: from, To: to, Limit: 100}
		reads := map[string]func() error{
			"events":         func() error { _, err := s.GetEvents(ctx, events); return err },
			"event facets":   func() error { _, err := s.GetEventFacets(ctx, events); return err },
			"context facets": func() error { _, err := s.GetContextFacets(ctx); return err },
			"search":         func() error { _, err := s.Search(ctx, flavor); return err },
			"search server":  func() error { _, err := s.Search(ctx, "langchain"); return err },
			"agents":         func() error { _, err := s.ListAgents(ctx, AgentListParams{Limit: 100}); return err },
			"fleet":          func() error { _, _, err := s.GetAgentFleet(ctx, 100, 0, ""); return err },
			"recent sessions": func() error {
				_, err := s.GetRecentSessionsByAgentIDs(ctx, []string{agentID}, 20)
				return err
			},
			"directive targets": func() error {
				_, err := s.GetDirectiveTargetsForAgent(ctx, AgentDirectiveTargetQuery{AgentID: agentID})
				return err
			},
			"frameworks filter": func() error {
				_, err := s.GetSessions(ctx, SessionsParams{Flavors: []string{flavor}, Frameworks: []string{"langchain/0.3"}, Limit: 100})
				return err
			},
			"list search": func() error {
				_, err := s.GetSessions(ctx, SessionsParams{Flavors: []string{flavor}, Query: "langchain", Limit: 100})
				return err
			},
		}
		for _, metric := range []string{"sessions", "tokens", "child_count"} {
			reads["analytics "+metric] = func() error {
				_, err := s.QueryAnalytics(ctx, AnalyticsParams{
					Metric: metric, GroupBy: "framework", Granularity: "day", Range: "custom",
					From: from, To: to, FilterFlavor: flavor,
				})
				return err
			}
		}
		for label, id := range ids {
			reads["session "+label] = func() error { _, err := s.GetSession(ctx, id); return err }
		}
		for name, read := range reads {
			if err := read(); err != nil {
				t.Errorf("%s: %v", name, err)
			}
		}
	})
}

// The nine runtime-context keys are strings in every client. A run that
// holds another JSON type there fails neither the Fleet's facets nor the
// event facets, and the other runs' values still count.
func TestFacetsSurviveAnyRuntimeContextValue(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		ctx := context.Background()
		now := testNow()
		agentID := randomUUID(t)
		flavor := "facet-types-" + randomUUID(t)[:8]
		values := []string{`"plain"`, `5`, `1.5`, `true`, `null`, `["a", 5]`, `{"k": "v"}`, `""`}
		seedAgent(t, s, agentID, now, now, len(values), 0)
		for _, v := range values {
			members := make([]string, len(runtimeContextKeys))
			for i, key := range runtimeContextKeys {
				members[i] = `"` + key + `": ` + v
			}
			id := randomUUID(t)
			seedSessionRow(t, s, id, agentID, flavor, nil, nil, "{"+strings.Join(members, ", ")+"}", now, 0)
			if _, err := s.db.ExecContext(ctx, `
				INSERT INTO events (id, session_id, flavor, event_type, occurred_at, payload)
				VALUES ($1, $2, $3, 'pre_call', $4, '{}')`, randomUUID(t), id, flavor, now); err != nil {
				t.Fatalf("seed event: %v", err)
			}
		}
		fleet, err := s.GetContextFacets(ctx)
		if err != nil {
			t.Fatalf("GetContextFacets: %v", err)
		}
		for _, key := range runtimeContextKeys {
			if len(fleet[key]) == 0 {
				t.Errorf("%s: no fleet facet values", key)
			}
		}
		events, err := s.GetEventFacets(ctx, EventsParams{
			Flavor: flavor, From: now.Add(-time.Hour), To: now.Add(time.Hour), Limit: 100,
		})
		if err != nil {
			t.Fatalf("GetEventFacets: %v", err)
		}
		if !slices.Contains(events.OS, EventFacetValue{Value: "plain", Count: 1}) {
			t.Errorf("os facet = %+v, want the plain value counted once", events.OS)
		}
	})
}
