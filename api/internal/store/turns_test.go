package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// turnSeed writes one agent's runs and events for the turns tests.
type turnSeed struct {
	t                *testing.T
	s                *Store
	agentID          string
	flavor           string
	priced, unpriced string
	base             time.Time
}

func newTurnSeed(t *testing.T, s *Store) *turnSeed {
	t.Helper()
	f := &turnSeed{t: t, s: s, agentID: randomUUID(t), flavor: "test-turns-" + randomUUID(t)[:8],
		base: testNow().Add(-time.Hour)}
	f.priced, f.unpriced = f.flavor+"-priced", f.flavor+"-unpriced"
	seedAgent(t, s, f.agentID, f.base, f.base, 0, 0)
	seedPrice(t, s, f.priced, 3, 15)
	return f
}

// run inserts a run that started sec seconds after base.
func (f *turnSeed) run(parent string, sec int) string {
	f.t.Helper()
	id := randomUUID(f.t)
	var parentID, role *string
	if parent != "" {
		parentID, role = &parent, ptr("Explore")
	}
	seedSessionRow(f.t, f.s, id, f.agentID, f.flavor, parentID, role, `{}`, f.at(sec), 0)
	return id
}

func (f *turnSeed) at(sec int) time.Time { return f.base.Add(time.Duration(sec) * time.Second) }

type turnSeedEvent struct {
	run, kind      string
	sec            int
	model, billing string
	in, out        int
	latency        *int
	tool           string
	payload        map[string]any
}

// event inserts one event and returns its id.
func (f *turnSeed) event(e turnSeedEvent) string {
	f.t.Helper()
	text := func(s string) *string {
		if s == "" {
			return nil
		}
		return &s
	}
	id := randomUUID(f.t)
	var payload *string
	if e.payload != nil {
		payload = ptr(jsonObject(f.t, e.payload))
	}
	var in, out, total *int
	if e.in+e.out > 0 {
		in, out, total = &e.in, &e.out, ptr(e.in+e.out)
	}
	if _, err := f.s.db.ExecContext(context.Background(), `
		INSERT INTO events (id, session_id, flavor, event_type, model, tokens_input, tokens_output,
			tokens_total, billing_mode, latency_ms, tool_name, payload, occurred_at)
		VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)`,
		id, e.run, f.flavor, e.kind, text(e.model), in, out, total, text(e.billing), e.latency,
		text(e.tool), payload, f.at(e.sec)); err != nil {
		f.t.Fatalf("seed %s: %v", e.kind, err)
	}
	return id
}

// call is a priced metered post_call of 1,000 input and 100 output tokens.
func (f *turnSeed) call(run string, sec int, payload map[string]any) string {
	f.t.Helper()
	return f.event(turnSeedEvent{run: run, kind: "post_call", sec: sec, model: f.priced, billing: "metered",
		in: 1000, out: 100, latency: ptr(500), payload: payload})
}

// callCost is what call costs at the seeded price.
const callCost = (1000*3 + 100*15) / 1e6

func (f *turnSeed) turns(p TurnsParams) *SessionTurns {
	f.t.Helper()
	got, err := f.s.GetSessionTurns(context.Background(), p)
	if err != nil || got == nil {
		f.t.Fatalf("GetSessionTurns(%+v) = %v, %v", p, got, err)
	}
	return got
}

func TestGetSessionTurns_RowsAndCosts(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		run := f.run("", 0)
		in := map[string]any{"turn_id": "T"}
		f.event(turnSeedEvent{run: run, kind: "session_start", sec: 0})
		// The sensor's estimate repeats the call; a hook's prompt does not.
		f.event(turnSeedEvent{run: run, kind: "pre_call", sec: 1,
			payload: map[string]any{"turn_id": "T", "estimated_via": "tiktoken"}})
		prompt := f.event(turnSeedEvent{run: run, kind: "pre_call", sec: 2, payload: in})
		call := f.call(run, 5, map[string]any{"turn_id": "T", "stop_reason": "tool_use",
			"streaming": map[string]any{"ttft_ms": 420.6}, "provider_metadata": map[string]any{"request_id": "req_1"}})
		sub := f.event(turnSeedEvent{run: run, kind: "post_call", sec: 6, model: f.priced, billing: "subscription", in: 10, payload: in})
		local := f.event(turnSeedEvent{run: run, kind: "post_call", sec: 7, model: f.priced, billing: "local", in: 10, payload: in})
		unpriced := f.event(turnSeedEvent{run: run, kind: "post_call", sec: 8, model: f.unpriced, billing: "metered", in: 10, payload: in})
		mcp := f.event(turnSeedEvent{run: run, kind: "mcp_tool_call", sec: 9, tool: "search",
			payload: map[string]any{"turn_id": "T", "duration_ms": 750, "server_name": "kb",
				"provider_metadata": map[string]any{"request_id": "req_1"},
				"error":             map[string]any{"error_type": "timeout", "error_class": "McpError"}}})
		warn := f.event(turnSeedEvent{run: run, kind: "policy_warn", sec: 10,
			payload: map[string]any{"turn_id": "T", "threshold_pct": 80}})
		failed := f.event(turnSeedEvent{run: run, kind: "llm_error", sec: 11, model: f.priced, billing: "metered", in: 1000,
			payload: map[string]any{"turn_id": "T", "error": map[string]any{"error_type": "stream_error"}}})
		f.event(turnSeedEvent{run: run, kind: "session_end", sec: 12})

		got := f.turns(TurnsParams{SessionID: strings.ToUpper(run)})
		wantKeys(t, got, "turn:T")
		turn := got.Turns[0]
		nodes := map[string]TurnNode{}
		var rowSum float64
		for _, n := range turn.Nodes {
			nodes[n.ID] = n
			if n.CostUSD != nil {
				rowSum += *n.CostUSD
			}
		}
		if len(nodes) != 8 || turn.Nodes[0].ID != prompt {
			t.Fatalf("rows = %v", links(turn))
		}
		const failedCost = 1000 * 3 / 1e6
		if c := nodes[call].CostUSD; c == nil || !near(*c, callCost) {
			t.Errorf("call's cost = %v, want %v", c, callCost)
		}
		if c := nodes[failed].CostUSD; c == nil || !near(*c, failedCost) {
			t.Errorf("failed stream's cost = %v, want %v", c, failedCost)
		}
		for name, id := range map[string]string{"subscription": sub, "local": local, "unpriced": unpriced, "warning": warn} {
			if c := nodes[id].CostUSD; c != nil {
				t.Errorf("%s row costs %v, want null", name, *c)
			}
		}
		if b := nodes[sub].BillingMode; b == nil || *b != "subscription" {
			t.Errorf("billing mode = %v", b)
		}
		if n := nodes[warn]; n.BillingMode != nil || n.TokensInput != nil || n.TokensCacheRead != nil ||
			n.ThresholdPct == nil || *n.ThresholdPct != 80 {
			t.Errorf("warning row = %+v", n)
		}
		if n := nodes[call]; *n.TTFTMs != 421 || *n.StopReason != "tool_use" || *n.LatencyMs != 500 ||
			!n.StartedAt.Equal(f.at(5).Add(-500*time.Millisecond)) || *n.TokensInput != 1000 {
			t.Errorf("call row = %+v", n)
		}
		if n := nodes[mcp]; n.LatencyMs == nil || *n.LatencyMs != 750 || !n.StartedAt.Equal(f.at(9).Add(-750*time.Millisecond)) ||
			*n.ServerName != "kb" || *n.ToolName != "search" || *n.ErrorType != "timeout" || *n.ErrorClass != "McpError" ||
			n.ParentID == nil || *n.ParentID != call {
			t.Errorf("mcp row = %+v", n)
		}
		if turn.ModelCalls != 5 || turn.ToolCalls != 1 || turn.Errors != 2 || turn.PolicyEvents != 1 {
			t.Errorf("counts = %+v", turn)
		}
		if !got.PartialEstimate || !slices.Equal(got.ModelsUnpriced, []string{f.unpriced}) ||
			!slices.Equal(got.BillingModes, []string{"local", "metered", "subscription"}) {
			t.Errorf("coverage = %v %v %v", got.PartialEstimate, got.ModelsUnpriced, got.BillingModes)
		}

		// The same run through the summary every other page reads.
		sum, err := s.AgentSummary(context.Background(), AgentSummaryParams{AgentID: f.agentID, Period: "24h", Bucket: "hour"})
		if err != nil {
			t.Fatal(err)
		}
		if !near(rowSum, sum.Totals.CostUSD) || !near(got.Totals.CostUSD, sum.Totals.CostUSD) ||
			got.Totals.TokensTotal != sum.Totals.Tokens {
			t.Errorf("rows $%v, totals $%v and %d tokens; summary $%v and %d", rowSum,
				got.Totals.CostUSD, got.Totals.TokensTotal, sum.Totals.CostUSD, sum.Totals.Tokens)
		}
	})
}

// A row stored without a billing mode takes its client type's default, as
// every other cost does.
func TestGetSessionTurns_BillingModeOfAnOldRow(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		run := f.run("", 0)
		f.event(turnSeedEvent{run: run, kind: "post_call", sec: 1, model: f.priced, in: 1000})
		if _, err := s.db.ExecContext(context.Background(),
			`UPDATE sessions SET client_type = 'claude_code' WHERE session_id = $1`, run); err != nil {
			t.Fatal(err)
		}
		n := f.turns(TurnsParams{SessionID: run}).Turns[0].Nodes[0]
		if n.CostUSD != nil || n.BillingMode == nil || *n.BillingMode != "subscription" {
			t.Errorf("cost %v, billing %v; want null and subscription", n.CostUSD, n.BillingMode)
		}
	})
}

// Every call a run's turns show costs what Analytics says it costs, and is
// unpriced when Analytics lists its model, whatever the call's shape: no
// price, no model, no billing mode, a cloud platform, a retired model. The
// same holds for the sums of a sub-agent's calls.
func TestGetSessionTurns_CostsAreThoseOfAnalytics(t *testing.T) {
	end := time.Date(2026, 11, 20, 12, 0, 0, 0, time.UTC)
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			ctx := context.Background()
			s := newIsolatedStore(t, b)
			seedCostShapes(t, s, end)
			// The runs' calls are of the same times, hours apart. A second
			// between the runs lets a window hold one event of all three.
			flavors := scanStrings(t, s, `SELECT flavor FROM sessions ORDER BY flavor`)
			for i, flavor := range flavors {
				if _, err := s.db.ExecContext(ctx, `UPDATE events SET occurred_at = `+
					s.d.AddInterval("occurred_at", strconv.Itoa(i))+` WHERE flavor = $1`, flavor); err != nil {
					t.Fatal(err)
				}
			}
			tx, err := s.readTx(ctx)
			if err != nil {
				t.Fatal(err)
			}
			defer func() { _ = tx.Rollback() }()

			type figure struct {
				cost     float64
				unpriced bool
			}
			group := func(model, billing *string) string { return jsonObject(t, []*string{model, billing}) }
			priced, unpriced, notMetered := 0, 0, 0
			for _, flavor := range flavors {
				run := scanStrings(t, s, `SELECT CAST(session_id AS TEXT) FROM sessions WHERE flavor = $1`, flavor)[0]
				got, err := s.GetSessionTurns(ctx, TurnsParams{SessionID: run})
				if err != nil {
					t.Fatal(err)
				}
				rows := map[string]*float64{}
				for _, n := range got.Turns[0].Nodes {
					rows[n.ID] = n.CostUSD
				}
				events, err := s.turnEvents(ctx, tx, run)
				if err != nil {
					t.Fatal(err)
				}
				if len(rows) != len(events) || got.Turns[0].NodesOmitted != 0 {
					t.Fatalf("%s: %d rows for %d events", flavor, len(rows), len(events))
				}

				groups := map[string]figure{}
				for _, e := range events {
					name := fmt.Sprintf("%s: %s %s at %v", flavor, e.eventType, group(e.model, e.billing), e.occurredAt)
					chart, err := s.QueryAnalytics(ctx, AnalyticsParams{Metric: "estimated_cost", GroupBy: "model",
						Range: "custom", Granularity: "day", From: e.occurredAt, To: e.occurredAt.Add(time.Millisecond)})
					if err != nil {
						t.Fatal(err)
					}
					want := figure{chart.Totals.GrandTotal, chart.PartialEstimate}
					// A sum counts 0 for a call without a cost, a row shows none.
					cost := rows[e.id]
					if (cost == nil) != (want.cost == 0) || cost != nil && !sameNumber(*cost, want.cost) {
						t.Errorf("%s costs %s, Analytics says %v", name, jsonObject(t, cost), want.cost)
					}
					if e.unpriced != want.unpriced {
						t.Errorf("%s: unpriced %v, Analytics says %v", name, e.unpriced, want.unpriced)
					}
					var modes []string
					if e.billing != nil {
						modes = []string{*e.billing}
					}
					if !slices.Equal(modes, chart.BillingModes) {
						t.Errorf("%s: Analytics says %q", name, chart.BillingModes)
					}
					switch {
					case cost != nil:
						priced++
					case e.unpriced:
						unpriced++
					case e.billing != nil && *e.billing != "metered":
						notMetered++
					}
					sum := groups[group(e.model, e.billing)]
					groups[group(e.model, e.billing)] = figure{sum.cost + want.cost, sum.unpriced || want.unpriced}
				}

				window, err := s.costCoverage(ctx, end.Add(-90*24*time.Hour), end.Add(time.Hour), "''", "", "AND e.session_id = $3", run)
				if err != nil {
					t.Fatal(err)
				}
				all := window[""]
				slices.Sort(all.ModelsUnpriced) // the database's order is its collation's
				if !slices.Equal(got.ModelsUnpriced, all.ModelsUnpriced) || !slices.Equal(got.BillingModes, all.BillingModes) {
					t.Errorf("%s: lists %q and %q, Analytics %q and %q", flavor,
						got.ModelsUnpriced, got.BillingModes, all.ModelsUnpriced, all.BillingModes)
				}

				spend, err := s.turnSpend(ctx, tx, []*turnChild{{id: run, runs: []string{run}}})
				if err != nil {
					t.Fatal(err)
				}
				if len(spend) != len(groups) {
					t.Errorf("%s: %d sums of %d models and billing modes", flavor, len(spend), len(groups))
				}
				for _, r := range spend {
					want := groups[group(r.model, r.billing)]
					if !sameNumber(r.totals.CostUSD, want.cost) || r.unpriced != want.unpriced {
						t.Errorf("%s: the calls of %s cost %v, unpriced %v; Analytics says %v and %v", flavor,
							group(r.model, r.billing), r.totals.CostUSD, r.unpriced, want.cost, want.unpriced)
					}
				}
			}
			if priced == 0 || unpriced == 0 || notMetered == 0 {
				t.Errorf("compared %d priced, %d unpriced and %d calls that are not metered; want some of each",
					priced, unpriced, notMetered)
			}
		})
	}
}

// Sub-agents over several turns, one with a sub-agent of its own: what the
// pages show adds up to what the runs spent.
func TestGetSessionTurns_SubAgentsAddUpOverPages(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		run := f.run("", 0)
		turn := func(id string) map[string]any { return map[string]any{"turn_id": id} }
		tools := map[string]string{}
		for i, id := range []string{"A", "B", "C"} {
			f.call(run, 100*i+10, turn(id))
			tools[id] = f.event(turnSeedEvent{run: run, kind: "tool_call", sec: 100*i + 11, tool: "Agent", payload: turn(id)})
		}
		starts := func(child string, sec int, payload map[string]any) {
			f.event(turnSeedEvent{run: child, kind: "session_start", sec: sec, payload: payload})
		}
		// Started in A, woken in B, resumed in C.
		kid := f.run(run, 12)
		starts(kid, 12, map[string]any{"turn_id": "A", "originating_event_id": tools["A"]})
		starts(kid, 212, map[string]any{"turn_id": "C", "originating_event_id": tools["C"]})
		f.call(kid, 13, turn("A"))
		f.call(kid, 113, turn("B"))
		f.call(kid, 213, turn("C"))
		f.event(turnSeedEvent{run: kid, kind: "post_call", sec: 214, model: f.unpriced, billing: "metered", in: 5, payload: turn("C")})
		grandkid := f.run(kid, 14)
		starts(grandkid, 14, turn("A"))
		f.call(grandkid, 15, turn("A"))
		f.call(grandkid, 115, turn("B"))
		// No ids at all, and no session_start stored.
		silent := f.run(run, 120)
		f.call(silent, 121, nil)
		f.call(silent, 250, nil)

		var keys []string
		spent := map[string]float64{}
		params := TurnsParams{SessionID: run, Limit: 1}
		for {
			page := f.turns(params)
			if len(page.Turns) != 1 || page.TurnCount != 3 {
				t.Fatalf("page after %q = %v of %d", params.Before, turnKeys(page), page.TurnCount)
			}
			keys = append(keys, page.Turns[0].Key)
			spent[page.Turns[0].Key] = page.Turns[0].SubAgentTotals.CostUSD
			if params.Before == "" && (!page.PartialEstimate || !slices.Equal(page.ModelsUnpriced, []string{f.unpriced})) {
				t.Errorf("a sub-agent's unpriced model is not reported: %v", page.ModelsUnpriced)
			}
			if !page.HasMore {
				break
			}
			params.Before = page.Turns[0].Key
		}
		if !slices.Equal(keys, []string{"turn:C", "turn:B", "turn:A"}) {
			t.Fatalf("paged %v", keys)
		}
		for key, calls := range map[string]float64{"turn:A": 2, "turn:B": 4, "turn:C": 1} {
			if !near(spent[key], calls*callCost) {
				t.Errorf("%s: sub-agents spent %v, want %v calls' worth", key, spent[key], calls)
			}
		}

		a := f.turns(TurnsParams{SessionID: run, Turn: "turn:A"})
		wantKeys(t, a, "turn:A")
		row := runRow(t, a.Turns[0])
		if row.SessionID != kid || row.ParentID == nil || *row.ParentID != tools["A"] || row.Run.ChildCount != 1 ||
			row.Run.State != "closed" || *row.Run.AgentRole != "Explore" || row.Run.Continued {
			t.Errorf("run row = %+v %+v", row, row.Run)
		}
		// The key opens the same turn in the sub-agent's own turns.
		own := f.turns(TurnsParams{SessionID: kid, Turn: *row.Run.TurnKey})
		if !near(own.Turns[0].Totals.CostUSD, callCost) || !near(own.Turns[0].SubAgentTotals.CostUSD, callCost) {
			t.Errorf("the sub-agent's own turn = %+v", own.Turns[0])
		}
	})
}

func TestGetSessionTurns_PageSizes(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		run := f.run("", 0)
		const turns = 55
		for i := 1; i <= turns; i++ {
			f.call(run, i, map[string]any{"turn_id": strconv.Itoa(i)})
		}
		// The sizes ARCHITECTURE.md states, not the constants.
		for limit, want := range map[int]int{0: 20, -1: 20, 7: 7, 50: 50, 1000: 50} {
			got := f.turns(TurnsParams{SessionID: run, Limit: limit})
			if len(got.Turns) != want || got.TurnCount != turns || !got.HasMore ||
				got.Turns[0].Key != "turn:"+strconv.Itoa(turns) {
				t.Errorf("limit %d: %d of %d turns from %s, more %v; want %d from the newest", limit,
					len(got.Turns), got.TurnCount, got.Turns[0].Key, got.HasMore, want)
			}
		}
	})
}

// A sub-agent that ended in one turn still has a row in the next when a run
// below it went on working there.
func TestGetSessionTurns_WorkBelowAnEndedSubAgent(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		run := f.run("", 0)
		turn := func(id string) map[string]any { return map[string]any{"turn_id": id} }
		f.call(run, 10, turn("A"))
		f.call(run, 100, turn("B"))
		kid := f.run(run, 11)
		f.call(kid, 12, turn("A"))
		grandkid := f.run(kid, 13)
		f.call(grandkid, 110, turn("B"))

		b := f.turns(TurnsParams{SessionID: run, Turn: "turn:B"}).Turns[0]
		if !near(b.SubAgentTotals.CostUSD, callCost) {
			t.Fatalf("turn B: sub-agents spent %v, want one call's worth (%v)", b.SubAgentTotals.CostUSD, callCost)
		}
		if row := runRow(t, b); row.SessionID != kid || !row.Run.Continued {
			t.Errorf("run row = %+v %+v", row, row.Run)
		}
	})
}

func TestGetSessionTurns_ChildCountIsDirectChildren(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		run := f.run("", 0)
		kid := f.run(run, 1)
		grandkid := f.run(kid, 2)
		f.run(kid, 3)
		f.run(grandkid, 4)
		if n := runRow(t, f.turns(TurnsParams{SessionID: run}).Turns[0]).Run.ChildCount; n != 2 {
			t.Errorf("child_count = %d, want the 2 it started itself of the 3 below it", n)
		}
	})
}

func TestGetSessionTurns_KeepsTheNewestSubAgents(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		ctx := context.Background()
		run := f.run("", 0)
		const kept = 5000 // as ARCHITECTURE.md states, not the constant
		// The i-th sub-agent started i seconds before the run; its id is
		// the prefix and a number of twelve digits.
		prefix := randomUUID(t)[:24]
		const firstID = 100000000000
		kid := func(i int) string { return prefix + strconv.Itoa(firstID+i) }
		id := "'" + prefix + "' || CAST(" + strconv.Itoa(firstID) + " + n.i AS TEXT)"
		if s.d.Backend() == storage.Postgres {
			id = "CAST(" + id + " AS UUID)"
		}
		t.Cleanup(func() {
			_, _ = s.db.ExecContext(ctx, `DELETE FROM events WHERE session_id IN ($1, $2)`, kid(1), kid(kept+1))
			_, _ = s.db.ExecContext(ctx, `DELETE FROM sessions WHERE parent_session_id = $1`, run)
		})
		if _, err := s.db.ExecContext(ctx, `
			INSERT INTO sessions (session_id, agent_id, flavor, state, started_at, last_seen_at,
				tokens_used, agent_type, client_type, parent_session_id)
			WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < `+strconv.Itoa(kept+1)+`)
			SELECT `+id+`, s.agent_id, s.flavor, 'closed', `+s.d.AddInterval("s.started_at", "-n.i")+`, s.last_seen_at,
				0, s.agent_type, s.client_type, s.session_id
			FROM n, sessions s WHERE s.session_id = $1`, run); err != nil {
			t.Fatal(err)
		}
		f.call(kid(1), 1, nil)
		f.call(kid(kept+1), 1, nil)
		f.call(kid(kept+1), 2, nil)

		turn := f.turns(TurnsParams{SessionID: run}).Turns[0]
		if rows := len(turn.Nodes) + turn.NodesOmitted; rows != kept {
			t.Errorf("%d sub-agents, want %d", rows, kept)
		}
		// One call is the newest sub-agent's, two are the oldest's.
		if !near(turn.SubAgentTotals.CostUSD, callCost) {
			t.Errorf("sub-agents spent %v, want the newest one's call (%v)", turn.SubAgentTotals.CostUSD, callCost)
		}
	})
}

// Parent links that loop must neither hang the walk nor count the run's own
// calls as a sub-agent's.
func TestGetSessionTurns_LoopInTheParentLinks(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		run := f.run("", 0)
		kid := f.run(run, 1)
		link := func(child, parent string) {
			if _, err := s.db.ExecContext(context.Background(),
				`UPDATE sessions SET parent_session_id = $2 WHERE session_id = $1`, child, parent); err != nil {
				t.Fatal(err)
			}
		}
		t.Cleanup(func() {
			_, _ = s.db.ExecContext(context.Background(),
				`UPDATE sessions SET parent_session_id = NULL WHERE session_id = $1`, run)
		})
		link(run, kid)
		f.call(run, 2, nil)
		f.call(kid, 3, nil)
		got := f.turns(TurnsParams{SessionID: run})
		if !near(got.Totals.CostUSD, callCost) || !near(got.Turns[0].SubAgentTotals.CostUSD, callCost) {
			t.Errorf("own %v, sub-agents %v; want one call each", got.Totals.CostUSD, got.Turns[0].SubAgentTotals.CostUSD)
		}
		link(run, run)
		if got = f.turns(TurnsParams{SessionID: run}); len(got.Turns[0].Nodes) != 2 {
			t.Errorf("a run that is its own parent: rows %v", links(got.Turns[0]))
		}
	})
}

func TestGetSessionTurns_UnknownRunAndTurn(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		ctx := context.Background()
		if got, err := s.GetSessionTurns(ctx, TurnsParams{SessionID: randomUUID(t)}); got != nil || err != nil {
			t.Errorf("unknown run: %v, %v", got, err)
		}
		run := f.run("", 0)
		empty := f.turns(TurnsParams{SessionID: run})
		if raw, _ := json.Marshal(empty); !strings.Contains(string(raw), `"turns":[]`) ||
			!strings.Contains(string(raw), `"models_unpriced":[]`) || !strings.Contains(string(raw), `"billing_modes":[]`) {
			t.Errorf("a run without events = %s", raw)
		}
		for _, p := range []TurnsParams{{SessionID: run, Before: "turn:x"}, {SessionID: run, Turn: "none"}} {
			if _, err := s.GetSessionTurns(ctx, p); !errors.Is(err, ErrTurnNotFound) {
				t.Errorf("%+v: %v, want ErrTurnNotFound", p, err)
			}
		}
	})
}

// Captured text reaches events.payload and event_content in many places.
// None of it may be in the answer.
func TestGetSessionTurns_NoCapturedText(t *testing.T) {
	const marker = "CAPTURED-TEXT-MARKER"
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		run := f.run("", 0)
		kid := f.run(run, 1)
		f.event(turnSeedEvent{run: kid, kind: "session_start", sec: 1,
			payload: map[string]any{"incoming_message": map[string]any{"body": marker}}})
		f.event(turnSeedEvent{run: kid, kind: "session_end", sec: 9,
			payload: map[string]any{"outgoing_message": map[string]any{"body": marker}}})
		input := map[string]any{"command": marker, "query": marker, "pattern": marker, "prompt": marker,
			"file_path": marker, "tool_name": "Bash", "reason": "[Data Exfiltration]"}
		for i, signal := range []string{"permission_requested", "permission_denied", "skill_command_requested", "made_up"} {
			f.event(turnSeedEvent{run: run, kind: "session_signal", sec: 2 + i,
				payload: map[string]any{"signal": signal, "signal_data": input}})
		}
		f.event(turnSeedEvent{run: run, kind: "tool_call", sec: 10, tool: "Bash", payload: map[string]any{
			"error": map[string]any{"error_type": "other", "error_class": "PluginToolError", "message": marker}}})
		f.event(turnSeedEvent{run: run, kind: "llm_error", sec: 11, payload: map[string]any{
			"error": map[string]any{"error_type": "api_error", "error_message": marker}}})
		f.event(turnSeedEvent{run: run, kind: "mcp_resource_read", sec: 12, payload: map[string]any{
			"server_name": "kb", "resource_uri": marker, "content": map[string]any{"text": marker}}})
		f.event(turnSeedEvent{run: run, kind: "mcp_prompt_get", sec: 13, payload: map[string]any{
			"arguments": map[string]any{"q": marker}, "rendered": []any{marker}}})
		f.event(turnSeedEvent{run: run, kind: "directive_result", sec: 14, payload: map[string]any{
			"directive_action": "custom", "directive_status": "error", "error": marker, "result": marker}})
		call := f.call(run, 15, nil)
		ctx := context.Background()
		if _, err := s.db.ExecContext(ctx, `
			INSERT INTO event_content (event_id, session_id, provider, model, system_prompt, messages, response)
			VALUES ($1, $2, 'anthropic', 'm', $3, $4, $4)`, call, run, marker, `["`+marker+`"]`); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _, _ = s.db.ExecContext(ctx, `DELETE FROM event_content WHERE session_id = $1`, run) })

		raw, err := json.Marshal(f.turns(TurnsParams{SessionID: run}))
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(raw), marker) {
			t.Errorf("captured text is in the answer: %s", raw)
		}
		for _, want := range []string{`"tool_name":"Bash"`, `"reason":"[Data Exfiltration]"`, `"signal":"made_up"`,
			`"directive_status":"error"`, `"error_class":"PluginToolError"`} {
			if !strings.Contains(string(raw), want) {
				t.Errorf("%s is not in the answer", want)
			}
		}
	})
}

func TestGetSessionTurns_ReadsTheNewestEventsOfALongRun(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		f := newTurnSeed(t, s)
		run := f.run("", 0)
		signals := func(n int) {
			t.Helper()
			// The i-th row is i seconds before base.
			if _, err := s.db.ExecContext(context.Background(), `
				INSERT INTO events (session_id, flavor, event_type, occurred_at)
				WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < `+jsonObject(t, n)+`)
				SELECT s.session_id, s.flavor, 'session_signal', `+s.d.AddInterval("s.started_at", "-n.i")+`
				FROM n, sessions s WHERE s.session_id = $1`, run); err != nil {
				t.Fatal(err)
			}
		}
		signals(turnsMaxEvents)
		got := f.turns(TurnsParams{SessionID: run})
		if got.EventsCutBefore != nil || got.Turns[0].Partial || got.Turns[0].Number == nil {
			t.Errorf("a run of exactly the limit is cut: %v", got.EventsCutBefore)
		}
		f.call(run, 1, map[string]any{"turn_id": "T"})
		got = f.turns(TurnsParams{SessionID: run})
		// The older turn is over the page's row limit on its own.
		wantKeys(t, got, "turn:T")
		if !got.HasMore || got.TurnCount != 2 {
			t.Errorf("has_more %v, %d turns", got.HasMore, got.TurnCount)
		}
		got = f.turns(TurnsParams{SessionID: run, Before: "turn:T"})
		oldest := f.base.Add(-(turnsMaxEvents - 1) * time.Second)
		if got.EventsCutBefore == nil || !got.EventsCutBefore.Equal(oldest) {
			t.Errorf("events_cut_before = %v, want %v", got.EventsCutBefore, oldest)
		}
		group := turnOf(t, got, "none")
		if !group.Partial || group.Number != nil || len(group.Nodes) != turnsMaxNodes ||
			group.NodesOmitted != turnsMaxEvents-1-turnsMaxNodes {
			t.Errorf("partial %v, number %v, %d rows, %d omitted", group.Partial, group.Number, len(group.Nodes), group.NodesOmitted)
		}
	})
}

// Every statement finds its rows through an index: none may read the whole
// events or sessions table for one run.
func TestGetSessionTurns_PlansOnSQLite(t *testing.T) {
	db := storagetest.OpenSQLite(t)
	s := New(db, storage.NewBus(db))
	id := randomUUID(t)
	ids := s.d.ArrayArg([]string{id})
	for name, q := range map[string]struct {
		sql  string
		args []any
		want string
	}{
		"events":      {s.turnEventsSQL(), []any{id, 10}, "SEARCH e USING INDEX events_session_idx"},
		"children":    {s.turnChildrenSQL(), []any{id, 10}, "SEARCH sessions USING INDEX sessions_parent_session_id_idx"},
		"starts":      {s.turnStartsSQL(), []any{ids}, "SEARCH e USING INDEX events_session_idx"},
		"descendants": {s.turnDescendantsSQL(), []any{ids, id}, "events_session_idx"},
		"spend":       {s.turnSpendSQL(), []any{ids}, "SEARCH e USING INDEX events_session_idx"},
	} {
		rows, err := db.Reader().Query("EXPLAIN QUERY PLAN "+q.sql, q.args...)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		var plan []string
		for rows.Next() {
			var a, b, c int
			var detail string
			if err := rows.Scan(&a, &b, &c, &detail); err != nil {
				t.Fatal(err)
			}
			plan = append(plan, detail)
		}
		_ = rows.Close()
		text := strings.Join(plan, "\n")
		if !strings.Contains(text, q.want) || slices.ContainsFunc(plan, func(line string) bool {
			return line == "SCAN e" || line == "SCAN s" || line == "SCAN sessions" || strings.HasPrefix(line, "SCAN e USING")
		}) {
			t.Errorf("%s plan:\n%s", name, text)
		}
	}
}
