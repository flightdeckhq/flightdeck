package store

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// fleetFixture builds a fleet in a database of its own, so a listing
// holds the test's agents and no others. Agents are named; the test reads
// names back.
type fleetFixture struct {
	t   *testing.T
	s   *Store
	now time.Time
	ids map[string]string
}

// agentSpec is an agent of the fixture. Empty fields get a value no test
// filters by.
type agentSpec struct {
	agentType, clientType, user, host string
	// seenAgo is how long ago the agent was last seen.
	seenAgo time.Duration
}

// runSpec is a run of an agent, started startedAgo ago.
type runSpec struct {
	startedAgo       time.Duration
	state            string
	framework, model string
	context          string
	parentRun        string
}

func eachFleet(t *testing.T, fn func(t *testing.T, f *fleetFixture)) {
	t.Helper()
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			fn(t, &fleetFixture{t: t, s: newIsolatedStore(t, b), now: testNow(), ids: map[string]string{}})
		})
	}
}

func (f *fleetFixture) agent(name string, spec agentSpec) {
	f.t.Helper()
	def := func(v, d string) string {
		if v == "" {
			return d
		}
		return v
	}
	id := randomUUID(f.t)
	f.ids[name] = id
	seen := f.now.Add(-spec.seenAgo)
	if _, err := f.s.db.ExecContext(context.Background(), `
		INSERT INTO agents (agent_id, agent_type, client_type, agent_name, user_name, hostname,
			first_seen_at, last_seen_at, total_sessions, total_tokens)
		VALUES ($1, $2, $3, $4, $5, $6, $7, $7, 1, 0)`,
		id, def(spec.agentType, "production"), def(spec.clientType, "flightdeck_sensor"), name,
		def(spec.user, "someone"), def(spec.host, "somewhere"), seen); err != nil {
		f.t.Fatalf("agent %s: %v", name, err)
	}
}

// run adds a run to the agent named agent and returns its id.
func (f *fleetFixture) run(agent string, spec runSpec) string {
	f.t.Helper()
	id := randomUUID(f.t)
	started := f.now.Add(-spec.startedAgo)
	orNil := func(v string) any {
		if v == "" {
			return nil
		}
		return v
	}
	state, contextJSON := spec.state, spec.context
	if state == "" {
		state = "closed"
	}
	if contextJSON == "" {
		contextJSON = `{}`
	}
	if _, err := f.s.db.ExecContext(context.Background(), `
		INSERT INTO sessions (session_id, agent_id, flavor, state, started_at, last_seen_at,
			tokens_used, agent_type, client_type, parent_session_id, framework, model, context)
		VALUES ($1, $2, 'fleet', $3, $4, $4, 0, 'production', 'flightdeck_sensor', $5, $6, $7, $8)`,
		id, f.ids[agent], state, started, orNil(spec.parentRun), orNil(spec.framework),
		orNil(spec.model), contextJSON); err != nil {
		f.t.Fatalf("run of %s: %v", agent, err)
	}
	return id
}

func (f *fleetFixture) event(run, eventType, billing string, tokens, latency int, ago time.Duration) {
	f.t.Helper()
	if _, err := f.s.db.ExecContext(context.Background(), `
		INSERT INTO events (session_id, flavor, event_type, model, billing_mode, tokens_input, tokens_total, latency_ms, occurred_at)
		VALUES ($1, 'fleet', $2, 'priced', $3, $4, $4, $5, $6)`,
		run, eventType, billing, tokens, latency, f.now.Add(-ago)); err != nil {
		f.t.Fatalf("event: %v", err)
	}
}

func (f *fleetFixture) list(params AgentFamiliesParams) *AgentFamiliesResponse {
	f.t.Helper()
	if params.Limit == 0 {
		params.Limit = 100
	}
	resp, err := f.s.ListAgentFamilies(context.Background(), params)
	if err != nil {
		f.t.Fatalf("ListAgentFamilies(%+v): %v", params, err)
	}
	return resp
}

// names are the page's rows, a sub-agent indented under its family's head.
func (f *fleetFixture) names(resp *AgentFamiliesResponse) []string {
	var out []string
	for _, a := range resp.Agents {
		if a.RootAgentID != "" {
			out = append(out, "  "+a.AgentName)
		} else {
			out = append(out, a.AgentName)
		}
	}
	return out
}

func (f *fleetFixture) want(resp *AgentFamiliesResponse, want ...string) {
	f.t.Helper()
	if got := f.names(resp); !slices.Equal(got, want) {
		f.t.Errorf("rows\n got %q\nwant %q", got, want)
	}
}

func filterBy(key string, values ...string) AgentFamiliesParams {
	return AgentFamiliesParams{Filters: map[string][]string{key: values}, Sort: "agent_name", Order: "asc"}
}

// Every agent of a fleet larger than the 200 the fleet endpoint returns is
// on one page, and on one only, whichever page size reads it.
func TestListAgentFamilies_PagesThroughEveryAgent(t *testing.T) {
	eachFleet(t, func(t *testing.T, f *fleetFixture) {
		const fleet = 230
		var want []string
		for i := range fleet {
			name := fmt.Sprintf("agent-%03d", i)
			// Every third agent ties with the one before it on last_seen_at.
			f.agent(name, agentSpec{seenAgo: time.Duration(i-i%3/2) * time.Hour})
			want = append(want, name)
		}
		for _, limit := range []int{50, 100} {
			var got []string
			for offset := 0; ; {
				resp := f.list(AgentFamiliesParams{Limit: limit, Offset: offset})
				if resp.Total != fleet || resp.FleetTotal != fleet || resp.Offset != offset || resp.Limit != limit {
					t.Fatalf("limit %d: page at %d says total %d of %d, offset %d, limit %d",
						limit, offset, resp.Total, resp.FleetTotal, resp.Offset, resp.Limit)
				}
				got = append(got, f.names(resp)...)
				offset += len(resp.Agents)
				if !resp.HasMore {
					break
				}
			}
			slices.Sort(got)
			if !slices.Equal(got, want) {
				t.Errorf("limit %d: %d rows over all pages, want each of the %d agents once", limit, len(got), fleet)
			}
		}

		// The first page has the newest, and an offset past the end, or
		// inside a page, gives the page it belongs to.
		if got := f.names(f.list(AgentFamiliesParams{Limit: 50})); got[0] != "agent-000" {
			t.Errorf("first row is %s, want the agent seen last", got[0])
		}
		for offset, start := range map[int]int{49: 0, 50: 50, 99: 50, 229: 200, 230: 200, 1 << 40: 200} {
			if resp := f.list(AgentFamiliesParams{Limit: 50, Offset: offset}); resp.Offset != start {
				t.Errorf("offset %d is on the page at %d, want %d", offset, resp.Offset, start)
			}
		}
		// The agent seen longest ago is found by its name.
		f.want(f.list(AgentFamiliesParams{Query: "agent-229"}), "agent-229")
	})
}

func TestListAgentFamilies_EmptyFleet(t *testing.T) {
	eachFleet(t, func(t *testing.T, f *fleetFixture) {
		got := asJSON(t, f.list(AgentFamiliesParams{Offset: 50, Limit: 25}))
		for _, part := range []string{
			`"agents":[]`, `"relatives":[]`, `"total":0`, `"fleet_total":0`, `"limit":25`, `"offset":0`, `"has_more":false`,
			`"state":{"values":[],"more":0}`,
		} {
			if !strings.Contains(got, part) {
				t.Errorf("%s lacks %s", got, part)
			}
		}
	})
}

func TestListAgentFamilies_Search(t *testing.T) {
	eachFleet(t, func(t *testing.T, f *fleetFixture) {
		for _, name := range []string{
			"100% done", "1000 done", "snake_case", "snakeXcase", `back\slash`, "it's", `say "hi"`,
			"École-Ünïcode", "日本語エージェント", "Robert'); DROP TABLE agents;--",
		} {
			f.agent(name, agentSpec{})
		}
		f.agent("by-fields", agentSpec{agentType: "coding", clientType: "claude_code", user: "Marguerite", host: "Build-Box-7"})
		f.run("by-fields", runSpec{startedAgo: time.Hour, framework: "crewai", model: "claude-opus-4-1",
			context: `{"os":"Plan9","arch":"riscv64","git_branch":"feat/login","git_repo":"acme/site","orchestration":"nomad","python_version":"3.14.1","process_name":"worker.py"}`})

		for query, want := range map[string][]string{
			"100%":             {"100% done"},
			"snake_":           {"snake_case"},
			`back\`:            {`back\slash`},
			"it's":             {"it's"},
			`"hi"`:             {`say "hi"`},
			"école-ÜNÏ":        {"École-Ünïcode"},
			"本語":               {"日本語エージェント"},
			"'); DROP TABLE":   {"Robert'); DROP TABLE agents;--"},
			"  SNAKE_CASE  ":   {"snake_case"},
			"claude_code":      {"by-fields"},
			"coding":           {"by-fields"},
			"marguerite":       {"by-fields"},
			"build-box":        {"by-fields"},
			"crewai":           {"by-fields"},
			"opus-4-1":         {"by-fields"},
			"plan9":            {"by-fields"},
			"riscv":            {"by-fields"},
			"feat/login":       {"by-fields"},
			"acme/":            {"by-fields"},
			"nomad":            {"by-fields"},
			"3.14":             {"by-fields"},
			"worker.py":        {"by-fields"},
			"closed":           nil, // the state is a filter, not text of the agent
			"no such agent":    nil,
			"%":                {"100% done"},
			"snakeXcase\x00no": nil,
		} {
			resp := f.list(AgentFamiliesParams{Query: query, Sort: "agent_name", Order: "asc"})
			if got := f.names(resp); !slices.Equal(got, want) || resp.Total != len(want) {
				t.Errorf("search %q: %q (total %d), want %q", query, got, resp.Total, want)
			}
			if resp.FleetTotal != 11 {
				t.Errorf("search %q: fleet_total %d, want 11", query, resp.FleetTotal)
			}
		}
	})
}

// Each of the thirteen dimensions filters, one value of a dimension is
// enough, and every dimension must agree. A context filter reads the
// latest run, which is what the row shows.
func TestListAgentFamilies_Filters(t *testing.T) {
	eachFleet(t, func(t *testing.T, f *fleetFixture) {
		f.agent("a", agentSpec{agentType: "coding", clientType: "claude_code", user: "ana", host: "h1"})
		f.agent("b", agentSpec{user: "ben", host: "h2"})
		f.agent("c", agentSpec{user: "cleo", host: "h, 3"})
		f.run("a", runSpec{startedAgo: 2 * time.Hour, context: `{"os":"Linux"}`})
		f.run("a", runSpec{startedAgo: time.Hour, state: "active", framework: "crewai",
			context: `{"os":"Darwin","arch":"arm64","git_branch":"main","git_repo":"r1","orchestration":"k8s","python_version":"3.12","process_name":"p1"}`})
		f.run("b", runSpec{startedAgo: time.Hour, framework: "langchain",
			context: `{"os":"Linux","arch":"x86_64","git_branch":"dev","git_repo":"r2","orchestration":"docker","python_version":"3.13","process_name":"p2"}`})
		f.run("b", runSpec{startedAgo: 3 * time.Hour, framework: "crewai"})

		for _, tc := range []struct {
			params AgentFamiliesParams
			want   []string
		}{
			{filterBy("state", "active"), []string{"a"}},
			{filterBy("state", "closed", "active"), []string{"a", "b"}},
			{filterBy("agent_type", "production"), []string{"b", "c"}},
			{filterBy("client_type", "claude_code"), []string{"a"}},
			{filterBy("framework", "langchain"), []string{"b"}},
			{filterBy("framework", "crewai"), []string{"a", "b"}},
			{filterBy("hostname", "h, 3"), []string{"c"}},
			{filterBy("user", "ana", "cleo"), []string{"a", "c"}},
			{filterBy("os", "Linux"), []string{"b"}},
			{filterBy("os", "Darwin"), []string{"a"}},
			{filterBy("arch", "arm64"), []string{"a"}},
			{filterBy("git_branch", "dev"), []string{"b"}},
			{filterBy("git_repo", "r1"), []string{"a"}},
			{filterBy("orchestration", "docker"), []string{"b"}},
			{filterBy("python_version", "3.13"), []string{"b"}},
			{filterBy("process_name", "p1"), []string{"a"}},
			{filterBy("process_name", "p"), nil},
			{AgentFamiliesParams{Sort: "agent_name", Order: "asc", Filters: map[string][]string{
				"framework": {"crewai"}, "os": {"Linux"}}}, []string{"b"}},
			{AgentFamiliesParams{Sort: "agent_name", Order: "asc", Query: "r2", Filters: map[string][]string{
				"user": {"ana", "ben"}}}, []string{"b"}},
			{AgentFamiliesParams{Sort: "agent_name", Order: "asc",
				AgentIDs: []string{strings.ToUpper(f.ids["c"]), f.ids["a"], randomUUID(t)}}, []string{"a", "c"}},
		} {
			resp := f.list(tc.params)
			if got := f.names(resp); !slices.Equal(got, tc.want) || resp.Total != len(tc.want) {
				t.Errorf("%v ids %d q %q: %q (total %d), want %q",
					tc.params.Filters, len(tc.params.AgentIDs), tc.params.Query, got, resp.Total, tc.want)
			}
		}
	})
}

// A family is an agent and every sub-agent under it at any depth, however
// long ago each was seen, in the order of the sort, and is never split
// over two pages.
func TestListAgentFamilies_FamiliesAreWhole(t *testing.T) {
	eachFleet(t, func(t *testing.T, f *fleetFixture) {
		year := 365 * 24 * time.Hour
		f.agent("m-parent", agentSpec{seenAgo: time.Minute})
		f.agent("z-old-child", agentSpec{seenAgo: year})
		f.agent("a-grandchild", agentSpec{seenAgo: 2 * year})
		f.agent("k-lone", agentSpec{seenAgo: time.Hour})
		f.agent("n-lone", agentSpec{seenAgo: 2 * time.Hour})
		top := f.run("m-parent", runSpec{startedAgo: year})
		// The parent's five newest runs started no sub-agent.
		for i := range RecentSessionsPerAgent {
			f.run("m-parent", runSpec{startedAgo: time.Duration(i+1) * time.Minute})
		}
		middle := f.run("z-old-child", runSpec{startedAgo: year, parentRun: top})
		f.run("a-grandchild", runSpec{startedAgo: year, parentRun: middle})

		byName := AgentFamiliesParams{Sort: "agent_name", Order: "asc"}
		f.want(f.list(byName), "k-lone", "m-parent", "  a-grandchild", "  z-old-child", "n-lone")
		f.want(f.list(AgentFamiliesParams{Sort: "agent_name", Order: "desc"}),
			"n-lone", "m-parent", "  z-old-child", "  a-grandchild", "k-lone")
		// Newest first: the family stands where its parent does.
		f.want(f.list(AgentFamiliesParams{}), "m-parent", "  z-old-child", "  a-grandchild", "k-lone", "n-lone")
		if resp := f.list(byName); len(resp.Relatives) != 0 {
			t.Errorf("nothing is left out, yet relatives holds %d agents", len(resp.Relatives))
		}

		// Pages of two and of three: the family of three is on one page.
		for limit, pages := range map[int][][]string{
			2: {{"k-lone"}, {"m-parent", "  a-grandchild", "  z-old-child"}, {"n-lone"}},
			3: {{"k-lone"}, {"m-parent", "  a-grandchild", "  z-old-child"}, {"n-lone"}},
			4: {{"k-lone", "m-parent", "  a-grandchild", "  z-old-child"}, {"n-lone"}},
		} {
			offset := 0
			for i, want := range pages {
				resp := f.list(AgentFamiliesParams{Sort: "agent_name", Order: "asc", Limit: limit, Offset: offset})
				f.want(resp, want...)
				if resp.Offset != offset || resp.HasMore != (i < len(pages)-1) {
					t.Errorf("limit %d page %d: offset %d has_more %v", limit, i, resp.Offset, resp.HasMore)
				}
				offset += len(resp.Agents)
			}
		}

		// A filter that leaves the parent out keeps the sub-agent, as the
		// head of its own family, and names the others as relatives.
		found := f.list(AgentFamiliesParams{Query: "grandchild"})
		f.want(found, "a-grandchild")
		var relatives []string
		for _, r := range found.Relatives {
			relatives = append(relatives, r.AgentName)
		}
		slices.Sort(relatives)
		if !slices.Equal(relatives, []string{"m-parent", "z-old-child"}) {
			t.Errorf("relatives %q, want the rest of the family", relatives)
		}
		if got := f.list(AgentFamiliesParams{Query: "lone"}).Relatives; len(got) != 0 {
			t.Errorf("agents without a family have %d relatives", len(got))
		}
	})
}

// The _7d columns sort by the figures the table's cells show, and the
// other columns by what the row holds.
func TestListAgentFamilies_Sorts(t *testing.T) {
	eachFleet(t, func(t *testing.T, f *fleetFixture) {
		seedPrice(t, f.s, "priced", 1000, 2000)
		hour := time.Hour
		f.agent("Busy", agentSpec{seenAgo: 1 * hour})
		f.agent("calm", agentSpec{seenAgo: 3 * hour})
		f.agent("Plan", agentSpec{seenAgo: 2 * hour})
		f.agent("idle", agentSpec{seenAgo: 9 * hour})
		f.agent("Ahead", agentSpec{seenAgo: 12 * hour})
		busy := f.run("Busy", runSpec{startedAgo: 2 * hour, state: "active"})
		busy2 := f.run("Busy", runSpec{startedAgo: 1 * hour})
		calm := f.run("calm", runSpec{startedAgo: 3 * hour, state: "stale"})
		plan := f.run("Plan", runSpec{startedAgo: 2 * hour, state: "lost", parentRun: busy})
		f.run("idle", runSpec{startedAgo: 9 * hour, state: "idle"})
		ahead := f.run("Ahead", runSpec{startedAgo: 12 * hour, state: "closed"})

		f.event(busy, "post_call", "metered", 500, 100, hour)
		f.event(busy2, "post_call", "metered", 500, 200, hour)
		f.event(busy2, "llm_error", "metered", 0, 0, hour)
		f.event(busy2, "llm_error", "metered", 0, 0, hour)
		f.event(calm, "post_call", "metered", 3000, 900, hour)
		f.event(plan, "post_call", "subscription", 7000, 50, hour)
		f.event(plan, "llm_error", "subscription", 0, 0, hour)
		// Dated by a clock that runs ahead of the server's: the cells count it.
		f.event(ahead, "post_call", "metered", 9000, 1200, -3*time.Minute)
		// Outside the window: no column may count it.
		f.event(calm, "post_call", "metered", 90000, 90000, 8*24*hour)

		figures := map[string]func(AgentSummaryTotals) float64{
			"tokens_7d":      func(t AgentSummaryTotals) float64 { return float64(t.Tokens) },
			"latency_p95_7d": func(t AgentSummaryTotals) float64 { return float64(t.LatencyP95MS) },
			"errors_7d":      func(t AgentSummaryTotals) float64 { return float64(t.Errors) },
			"sessions_7d":    func(t AgentSummaryTotals) float64 { return float64(t.Sessions) },
			"cost_usd_7d":    func(t AgentSummaryTotals) float64 { return t.CostUSD },
		}
		for _, tc := range []struct {
			sort string
			desc []string
		}{
			{"agent_name", []string{"Plan", "idle", "calm", "Busy", "Ahead"}},
			{"state", []string{"Busy", "idle", "calm", "Ahead", "Plan"}},
			{"topology", []string{"Busy", "Plan"}},
			{"tokens_7d", []string{"Ahead", "Plan", "calm", "Busy", "idle"}},
			{"latency_p95_7d", []string{"Ahead", "calm", "Busy", "Plan", "idle"}},
			{"errors_7d", []string{"Busy", "Plan"}},
			{"sessions_7d", []string{"Busy"}},
			// Plan's calls ran on a subscription: below the $0.00 of idle.
			{"cost_usd_7d", []string{"Ahead", "calm", "Busy", "idle", "Plan"}},
			{"last_seen_at", []string{"Busy", "Plan", "calm", "idle", "Ahead"}},
			{"", []string{"Busy", "Plan", "calm", "idle", "Ahead"}},
		} {
			// Each agent alone, so the order is the sort's and not a family's.
			order := func(direction string) (names, ids []string) {
				page, err := f.s.agentRoster(context.Background())
				if err != nil {
					t.Fatal(err)
				}
				if err := f.s.setSortKeys(context.Background(), page, tc.sort); err != nil {
					t.Fatal(err)
				}
				for _, a := range page {
					a.parentID = ""
				}
				for _, family := range groupFamilies(page, direction == "asc") {
					names = append(names, family[0].agent.name)
					ids = append(ids, family[0].agent.id)
				}
				return names, ids
			}
			desc, ids := order("desc")
			// Ties follow the id, so only the leading distinct keys are named.
			if !slices.Equal(desc[:len(tc.desc)], tc.desc) {
				t.Errorf("%s desc: %q, want %q first", tc.sort, desc, tc.desc)
			}
			asc, _ := order("asc")
			if asc[len(asc)-1] != tc.desc[0] {
				t.Errorf("%s asc ends on %q, want %q", tc.sort, asc[len(asc)-1], tc.desc[0])
			}
			if figure := figures[tc.sort]; figure != nil && tc.sort != "cost_usd_7d" {
				shown, err := f.s.AgentSummaries(context.Background(), ids, "7d", "day")
				if err != nil {
					t.Fatal(err)
				}
				for i := 1; i < len(ids); i++ {
					if a, b := figure(shown.Summaries[i-1].Totals), figure(shown.Summaries[i].Totals); a < b {
						t.Errorf("%s desc: %v is above %v", tc.sort, a, b)
					}
				}
			}
		}
		if _, err := f.s.ListAgentFamilies(context.Background(), AgentFamiliesParams{Sort: "nope", Limit: 1}); err == nil {
			t.Error("an unknown sort column is accepted")
		}
	})
}

// The facets count the whole fleet whatever is filtered, hold the most
// common values, say how many more there are, and always hold the values
// the request filters by.
func TestListAgentFamilies_Facets(t *testing.T) {
	eachFleet(t, func(t *testing.T, f *fleetFixture) {
		for i := range facetTopN + 5 {
			f.agent(fmt.Sprintf("agent-%02d", i), agentSpec{host: fmt.Sprintf("host-%02d", i), user: "team"})
		}
		f.agent("twin", agentSpec{host: "host-54", user: "solo"})

		resp := f.list(AgentFamiliesParams{Filters: map[string][]string{"user": {"solo"}, "hostname": {"host-53", "gone"}}})
		if resp.Total != 0 || resp.FleetTotal != facetTopN+6 {
			t.Errorf("total %d of %d", resp.Total, resp.FleetTotal)
		}
		if got, want := asJSON(t, resp.Facets["user"]), `{"values":[{"value":"team","count":55},{"value":"solo","count":1}],"more":0}`; got != want {
			t.Errorf("user facet %s, want %s", got, want)
		}
		hosts := resp.Facets["hostname"]
		if len(hosts.Values) != facetTopN+2 || hosts.More != 4 {
			t.Fatalf("%d hosts and %d more, want the %d most common, the two filtered by, and 4 more",
				len(hosts.Values), hosts.More, facetTopN)
		}
		if hosts.Values[0] != (ContextFacetValue{Value: "host-54", Count: 2}) {
			t.Errorf("first host %+v, want the most common", hosts.Values[0])
		}
		if got := hosts.Values[facetTopN:]; got[0].Value != "host-53" || got[1] != (ContextFacetValue{Value: "gone", Count: 0}) {
			t.Errorf("filtered hosts %+v", got)
		}
		for _, key := range AgentFacetKeys {
			if resp.Facets[key].Values == nil {
				t.Errorf("no %s facet", key)
			}
		}
	})
}

// A listed row is the row GET /v1/fleet returns for the agent, its recent
// runs with it.
func TestListAgentFamilies_RowsAreTheFleetRows(t *testing.T) {
	eachFleet(t, func(t *testing.T, f *fleetFixture) {
		f.agent("parent", agentSpec{seenAgo: time.Minute})
		f.agent("child", agentSpec{seenAgo: time.Hour})
		run := f.run("parent", runSpec{startedAgo: time.Hour, model: "m", context: `{"os":"Linux","telemetry":"otlp"}`})
		f.run("child", runSpec{startedAgo: time.Hour, parentRun: run, framework: "crewai"})
		fleet, _, err := f.s.GetAgentFleet(context.Background(), 200, 0, "")
		if err != nil {
			t.Fatal(err)
		}
		listed := f.list(AgentFamiliesParams{}).Agents
		if len(listed) != 2 || listed[1].RootAgentID != f.ids["parent"] {
			t.Fatalf("listed %q", f.names(f.list(AgentFamiliesParams{})))
		}
		for i := range fleet {
			if got, want := asJSON(t, listed[i].AgentSummary), asJSON(t, fleet[i]); got != want {
				t.Errorf("row %d\n got %s\nwant %s", i, got, want)
			}
		}
	})
}

// Parents that form a loop leave every agent listed once.
func TestFamilyRoots_LoopAndMissingParent(t *testing.T) {
	agents := []*rosterAgent{
		{id: "a", parentID: "b"}, {id: "b", parentID: "a"}, {id: "under", parentID: "a"},
		{id: "orphan", parentID: "gone"}, {id: "top"}, {id: "mid", parentID: "top"}, {id: "leaf", parentID: "mid"},
	}
	roots := familyRoots(agents)
	want := map[string]string{"a": "a", "b": "b", "under": "under", "orphan": "orphan", "top": "top", "mid": "top", "leaf": "top"}
	for id, root := range want {
		if roots[id] != root {
			t.Errorf("%s is under %s, want %s", id, roots[id], root)
		}
	}
	rows := 0
	for _, family := range groupFamilies(agents, true) {
		rows += len(family)
	}
	if rows != len(agents) {
		t.Errorf("%d rows for %d agents", rows, len(agents))
	}
}
