package store

import (
	"context"
	"encoding/json"
	"os"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// Two agents with activity, one without and an id that names none, asked
// for together: every number is the agent's own, in the order asked for.
func TestAgentSummaries_EachAgentHasItsOwnNumbers(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			ctx := context.Background()
			s := newIsolatedStore(t, b)
			// Two buckets, an hour apart, both inside the 24-hour window.
			late := time.Now().UTC().Truncate(time.Hour).Add(-2 * time.Hour)
			early := late.Add(-time.Hour)
			seedPrice(t, s, "priced", 1000, 2000)

			busy, other, idle, unknown := randomUUID(t), randomUUID(t), randomUUID(t), randomUUID(t)
			for _, id := range []string{busy, other, idle} {
				seedAgent(t, s, id, early, late, 0, 0)
			}
			run := func(agent string) string {
				id := randomUUID(t)
				seedSessionRow(t, s, id, agent, "summaries", nil, nil, `{}`, early, 0)
				return id
			}
			event := func(session, eventType string, model, billing any, tokens, latency int, at time.Time) {
				t.Helper()
				if _, err := s.db.ExecContext(ctx, `
					INSERT INTO events (session_id, flavor, event_type, model, billing_mode, tokens_input, tokens_total, latency_ms, occurred_at)
					VALUES ($1, 'summaries', $2, $3, $4, $5, $5, $6, $7)`,
					session, eventType, model, billing, tokens, latency, at); err != nil {
					t.Fatal(err)
				}
			}
			one, two, third := run(busy), run(busy), run(other)
			run(idle)
			event(one, "post_call", "priced", "metered", 1000, 100, early)
			event(two, "post_call", "priced", "metered", 3000, 300, late)
			event(two, "llm_error", nil, "metered", 0, 0, late)
			event(third, "post_call", "no-price", "metered", 50, 900, late)
			event(third, "post_call", "priced", "subscription", 70, 900, late)

			want := []AgentSummaryResponse{
				{AgentID: other, Period: "24h", Bucket: "hour",
					Totals: AgentSummaryTotals{Tokens: 120, Sessions: 1, LatencyP50MS: 900, LatencyP95MS: 900,
						PartialEstimate: true, ModelsUnpriced: []string{"no-price"}, BillingModes: []string{"metered", "subscription"}},
					Series: []AgentSummarySeriesPoint{{TS: late, Tokens: 120, Sessions: 1, LatencyP95MS: 900}}},
				{AgentID: idle, Period: "24h", Bucket: "hour",
					Totals: AgentSummaryTotals{ModelsUnpriced: []string{}, BillingModes: []string{}},
					Series: []AgentSummarySeriesPoint{}},
				{AgentID: strings.ToUpper(busy), Period: "24h", Bucket: "hour",
					Totals: AgentSummaryTotals{Tokens: 4000, Errors: 1, Sessions: 2, CostUSD: 4, LatencyP50MS: 200, LatencyP95MS: 290,
						ModelsUnpriced: []string{}, BillingModes: []string{"metered"}},
					Series: []AgentSummarySeriesPoint{
						{TS: early, Tokens: 1000, Sessions: 1, CostUSD: 1, LatencyP95MS: 100},
						{TS: late, Tokens: 3000, Errors: 1, Sessions: 1, CostUSD: 3, LatencyP95MS: 300}}},
			}
			got, err := s.AgentSummaries(ctx, []string{other, unknown, idle, strings.ToUpper(busy)}, "24h", "hour")
			if err != nil {
				t.Fatal(err)
			}
			if got.Period != "24h" || got.Bucket != "hour" || len(got.Summaries) != len(want) {
				t.Fatalf("got %+v, want the three agents that exist", got)
			}
			for i := range want {
				if g, w := asJSON(t, got.Summaries[i]), asJSON(t, want[i]); g != w {
					t.Errorf("summary %d\n got %s\nwant %s", i, g, w)
				}
			}

			none, err := s.AgentSummaries(ctx, []string{unknown}, "7d", "day")
			if err != nil {
				t.Fatal(err)
			}
			if g := asJSON(t, none); g != `{"period":"7d","bucket":"day","summaries":[]}` {
				t.Errorf("only an unknown agent: %s", g)
			}
			if _, err := s.AgentSummaries(ctx, []string{busy}, "7d", "month"); err == nil {
				t.Error("a bucket outside hour, day and week is accepted")
			}
		})
	}
}

// A call dated ahead of the server's clock, as far as ingestion accepts
// one, is in the agent's numbers at once: totals, cost coverage and
// series. One dated past that bound, which ingestion refuses, is not.
func TestAgentSummary_CountsACallFromAClockThatRunsAhead(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			ctx := context.Background()
			s := newIsolatedStore(t, b)
			now := testNow()
			agent, session := randomUUID(t), randomUUID(t)
			seedAgent(t, s, agent, now, now, 0, 0)
			seedSessionRow(t, s, session, agent, "ahead", nil, nil, `{}`, now, 0)
			// Half a minute inside the bound and a minute outside it.
			for tokens, lead := range map[int]time.Duration{
				100: clientClockLead - 30*time.Second,
				7:   clientClockLead + time.Minute,
			} {
				if _, err := s.db.ExecContext(ctx, `
					INSERT INTO events (session_id, flavor, event_type, model, billing_mode, tokens_input, tokens_total, latency_ms, occurred_at)
					VALUES ($1, 'ahead', 'post_call', 'no-price', 'metered', $2, $2, 40, $3)`,
					session, tokens, now.Add(lead)); err != nil {
					t.Fatal(err)
				}
			}
			got, err := s.AgentSummary(ctx, AgentSummaryParams{AgentID: agent, Period: "1h", Bucket: "day"})
			if err != nil {
				t.Fatal(err)
			}
			want := AgentSummaryTotals{Tokens: 100, Sessions: 1, LatencyP50MS: 40, LatencyP95MS: 40,
				PartialEstimate: true, ModelsUnpriced: []string{"no-price"}, BillingModes: []string{"metered"}}
			if !reflect.DeepEqual(got.Totals, want) {
				t.Errorf("totals\n got %+v\nwant %+v", got.Totals, want)
			}
			if len(got.Series) != 1 || got.Series[0].Tokens != 100 {
				t.Errorf("series = %+v, want the one call", got.Series)
			}
		})
	}
}

// The summary's window ends where ingestion stops accepting an event's
// date.
func TestClientClockLead_IsIngestionsBound(t *testing.T) {
	src, err := os.ReadFile("../../../ingestion/internal/handlers/events.go")
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile(`(?m)^\s*maxClockSkewFuture\s*=\s*(\d+) \* time\.Minute$`).FindSubmatch(src)
	if m == nil {
		t.Fatal("ingestion no longer declares maxClockSkewFuture in minutes")
	}
	if minutes, _ := strconv.Atoi(string(m[1])); time.Duration(minutes)*time.Minute != clientClockLead {
		t.Errorf("clientClockLead is %s, ingestion accepts %d minutes", clientClockLead, minutes)
	}
}

// Several agents at once get what each gets alone, over every price and
// billing shape.
func TestAgentSummaries_EqualTheSingleSummaries(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			ctx := context.Background()
			s := newIsolatedStore(t, b)
			seedCostShapes(t, s, testNow().Add(-time.Minute))
			agents := scanStrings(t, s, `SELECT CAST(agent_id AS TEXT) FROM agents ORDER BY agent_id DESC`)
			if len(agents) != 3 {
				t.Fatalf("%d agents, want 3", len(agents))
			}
			for _, w := range [][2]string{{"30d", "day"}, {"30d", "week"}, {"7d", "hour"}} {
				got, err := s.AgentSummaries(ctx, agents, w[0], w[1])
				if err != nil {
					t.Fatal(err)
				}
				if len(got.Summaries) != len(agents) {
					t.Fatalf("%v: %d summaries, want %d", w, len(got.Summaries), len(agents))
				}
				for i, agent := range agents {
					alone, err := s.AgentSummary(ctx, AgentSummaryParams{AgentID: agent, Period: w[0], Bucket: w[1]})
					if err != nil {
						t.Fatal(err)
					}
					if w[0] == "30d" && (len(alone.Series) == 0 || alone.Totals.CostUSD == 0) {
						t.Errorf("%v: agent %d has nothing to compare", w, i)
					}
					if !sameSummary(got.Summaries[i], *alone) {
						t.Errorf("%v: agent %d\ntogether %+v\n   alone %+v", w, i, got.Summaries[i], *alone)
					}
				}
			}
		})
	}
}

// sameSummary compares two summaries, the costs to the precision a sum of
// floats in another order keeps.
func sameSummary(a, b AgentSummaryResponse) bool {
	if !sameNumber(a.Totals.CostUSD, b.Totals.CostUSD) || len(a.Series) != len(b.Series) {
		return false
	}
	a.Totals.CostUSD = b.Totals.CostUSD
	a.Series = slices.Clone(a.Series)
	for i := range a.Series {
		if !sameNumber(a.Series[i].CostUSD, b.Series[i].CostUSD) {
			return false
		}
		a.Series[i].CostUSD = b.Series[i].CostUSD
	}
	return reflect.DeepEqual(a, b)
}

func asJSON(t *testing.T, v any) string {
	t.Helper()
	raw, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}
