package store

import (
	"errors"
	"fmt"
	"math"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"
)

// The rules of ARCHITECTURE.md, Turns of a run, on rows written by hand.

var turnBase = time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)

func atMs(ms int64) time.Time { return turnBase.Add(time.Duration(ms) * time.Millisecond) }

type evOpt func(*turnEvent)

// ev is an event that ended ms after turnBase.
func ev(id, eventType string, ms int64, opts ...evOpt) *turnEvent {
	e := &turnEvent{id: id, eventType: eventType, occurredAt: atMs(ms)}
	for _, o := range opts {
		o(e)
	}
	return e
}

func took(ms int64) evOpt     { return func(e *turnEvent) { e.latencyMs = &ms } }
func inTurn(id string) evOpt  { return func(e *turnEvent) { e.turnID = &id } }
func follows(id string) evOpt { return func(e *turnEvent) { e.originatingID = &id } }
func request(id string) evOpt { return func(e *turnEvent) { e.requestID = &id } }
func named(tool string) evOpt { return func(e *turnEvent) { e.toolName = &tool } }
func failed(class string) evOpt {
	return func(e *turnEvent) { e.errorType, e.errorClass = ptr("other"), &class }
}

// spent makes the event a metered call of 10 tokens that cost usd.
func spent(usd float64) evOpt {
	return func(e *turnEvent) {
		e.isCall, e.billing, e.cost = true, ptr("metered"), &usd
		e.model, e.tokensTotal, e.tokensInput = ptr("m"), ptr(int64(10)), ptr(int64(10))
	}
}

func child(id string, starts ...turnStart) *turnChild {
	c := &turnChild{id: id, state: "closed", starts: starts, runs: []string{id}}
	if len(starts) > 0 {
		c.startedAt = starts[0].at
		c.lastEvent = starts[len(starts)-1].at
	}
	return c
}

func start(id string, ms int64, turnID, origin string) turnStart {
	s := turnStart{id: id, at: atMs(ms)}
	if turnID != "" {
		s.turnID = &turnID
	}
	if origin != "" {
		s.originatingID = &origin
	}
	return s
}

// spend is what run sessionID did between two times under turnID.
func spend(c *turnChild, sessionID, turnID string, from, to int64, usd float64) turnSpendRow {
	r := turnSpendRow{
		child: c, sessionID: sessionID, model: ptr("m"), billing: ptr("metered"),
		first: atMs(from), last: atMs(to), totals: TurnTotals{TokensTotal: 100, CostUSD: usd},
	}
	if turnID != "" {
		r.turnID = &turnID
	}
	return r
}

// build renders every turn of the run on one page.
func build(t *testing.T, events []*turnEvent, children []*turnChild, spends ...turnSpendRow) *SessionTurns {
	t.Helper()
	tree := arrangeTurns("run", events, children, false)
	return tree.render(turnPage{0, len(tree.groups)}, spends)
}

func turnKeys(s *SessionTurns) []string {
	keys := []string{}
	for _, turn := range s.Turns {
		keys = append(keys, turn.Key)
	}
	return keys
}

func wantKeys(t *testing.T, s *SessionTurns, want ...string) {
	t.Helper()
	if got := turnKeys(s); !slices.Equal(got, want) {
		t.Fatalf("turns = %v, want %v", got, want)
	}
}

func turnOf(t *testing.T, s *SessionTurns, key string) Turn {
	t.Helper()
	for _, turn := range s.Turns {
		if turn.Key == key {
			return turn
		}
	}
	t.Fatalf("no turn %s in %v", key, turnKeys(s))
	return Turn{}
}

// links renders a turn as "id<parent", oldest first ("id" on the turn).
func links(turn Turn) []string {
	out := []string{}
	for _, n := range turn.Nodes {
		if n.ParentID == nil {
			out = append(out, n.ID)
		} else {
			out = append(out, n.ID+"<"+*n.ParentID)
		}
	}
	return out
}

func wantLinks(t *testing.T, turn Turn, want ...string) {
	t.Helper()
	if got := links(turn); !slices.Equal(got, want) {
		t.Errorf("%s rows = %v, want %v", turn.Key, got, want)
	}
}

// wantWhole fails when a row's parent is not in the turn's rows.
func wantWhole(t *testing.T, turn Turn) {
	t.Helper()
	ids := map[string]bool{}
	for _, n := range turn.Nodes {
		ids[n.ID] = true
	}
	for _, n := range turn.Nodes {
		if n.ParentID != nil && !ids[*n.ParentID] {
			t.Fatalf("%s: %s sits under %s, which is not in the answer", turn.Key, n.ID, *n.ParentID)
		}
	}
}

func near(a, b float64) bool { return math.Abs(a-b) < 1e-9 }

func TestTurns_ReportedTurnsOverlap(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("a1", "post_call", 100, took(100), inTurn("A")),
		ev("b1", "post_call", 150, took(100), inTurn("B")),
		ev("at", "tool_call", 200, took(20), inTurn("A")),
		ev("bt", "tool_call", 210, took(20), inTurn("B")),
		ev("a2", "post_call", 400, took(100), inTurn("A")),
	}, nil)
	wantKeys(t, got, "turn:B", "turn:A")
	a, b := turnOf(t, got, "turn:A"), turnOf(t, got, "turn:B")
	wantLinks(t, a, "a1", "at<a1", "a2")
	wantLinks(t, b, "b1", "bt<b1")
	if a.Source != "reported" || *a.Number != 1 || *b.Number != 2 || a.DurationMs != 400 {
		t.Errorf("A = %+v", a)
	}
	if got.TurnCount != 2 || got.HasMore || got.EventsCutBefore != nil {
		t.Errorf("page = %+v", got)
	}
}

func TestTurns_PromptsWithoutIDsInferTurns(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("c0", "post_call", 10, took(5)), // before the first stored prompt
		ev("p1", "pre_call", 20),
		ev("c1", "post_call", 50, took(20)),
		ev("t1", "tool_call", 60, took(5)),
		ev("p2", "pre_call", 100),
		ev("c2", "post_call", 150, took(20)),
	}, nil)
	wantKeys(t, got, "prompt:p2", "prompt:p1", "none")
	wantLinks(t, turnOf(t, got, "prompt:p1"), "p1", "c1", "t1<c1")
	wantLinks(t, turnOf(t, got, "none"), "c0")
	if s := turnOf(t, got, "prompt:p1").Source; s != "inferred" {
		t.Errorf("source = %s", s)
	}
}

// A run that began on an old client and went on with a new one.
func TestTurns_OldAndNewRows(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("p1", "pre_call", 0),
		ev("c1", "post_call", 50, took(20)),
		ev("p2", "pre_call", 100, inTurn("T")),
		ev("c2", "post_call", 150, took(20), inTurn("T")),
		ev("answer", "directive_result", 160),
		ev("signal", "session_signal", 170),
		ev("warn", "policy_warn", 175),
		ev("stray", "post_call", 200, took(10)),
		ev("strayTool", "tool_call", 210),
	}, nil)
	wantKeys(t, got, "none", "turn:T", "prompt:p1")
	wantLinks(t, turnOf(t, got, "prompt:p1"), "p1", "c1")
	wantLinks(t, turnOf(t, got, "turn:T"), "p2", "c2", "answer", "signal", "warn")
	wantLinks(t, turnOf(t, got, "none"), "stray", "strayTool<stray")
}

func TestTurns_NoIDsAtAllIsOneGroup(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("c1", "post_call", 50, took(20)),
		ev("t1", "tool_call", 50, follows("c1")),
		ev("s", "session_signal", 60),
		ev("c2", "embeddings", 90, took(20)),
	}, nil)
	wantKeys(t, got, "none")
	wantLinks(t, got.Turns[0], "c1", "t1<c1", "s", "c2")
}

func TestTurns_QueuedPromptIsASecondRow(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("p1", "pre_call", 0, inTurn("T")),
		ev("c1", "post_call", 50, took(20), inTurn("T")),
		ev("p2", "pre_call", 60, inTurn("T")),
	}, nil)
	wantKeys(t, got, "turn:T")
	wantLinks(t, got.Turns[0], "p1", "c1", "p2")
}

// Claude Code can write a tool's result before the call's own record.
func TestTurns_ToolThatEndsBeforeItsCall(t *testing.T) {
	events := func(opt evOpt) []*turnEvent {
		return []*turnEvent{
			ev("c1", "post_call", 50, took(40), request("r1"), inTurn("T")),
			ev("tool", "tool_call", 190, took(10), opt, inTurn("T")),
			ev("c2", "post_call", 200, took(100), request("r2"), inTurn("T")),
		}
	}
	wantLinks(t, build(t, events(request("r2")), nil).Turns[0], "c1", "c2", "tool<c2")
	wantLinks(t, build(t, events(follows("c2")), nil).Turns[0], "c1", "c2", "tool<c2")
	// The event id wins over the request id; an id not in the run counts
	// for nothing; and no id leaves the newest call that had ended.
	both := func(e *turnEvent) { follows("c1")(e); request("r2")(e) }
	wantLinks(t, build(t, events(both), nil).Turns[0], "c1", "c2", "tool<c1")
	unknown := func(e *turnEvent) { follows("gone")(e); request("r2")(e) }
	wantLinks(t, build(t, events(unknown), nil).Turns[0], "c1", "c2", "tool<c2")
	wantLinks(t, build(t, events(request("gone")), nil).Turns[0], "c1", "c2", "tool<c1")
}

func TestTurns_ToolGoesToItsCallsTurn(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("c1", "post_call", 50, took(40), inTurn("A")),
		ev("c2", "post_call", 100, took(20), inTurn("B")),
		ev("tool", "tool_call", 120, took(5), inTurn("B"), follows("C1")), // ids compare in lower case
		ev("late", "tool_call", 130, inTurn("gone"), follows("c1")),
	}, nil)
	// The turn whose only event moved away is not a turn.
	wantKeys(t, got, "turn:B", "turn:A")
	wantLinks(t, turnOf(t, got, "turn:A"), "c1", "tool<c1", "late<c1")
	if n := turnOf(t, got, "turn:A").ToolCalls; n != 2 {
		t.Errorf("tool calls = %d, want 2", n)
	}
}

func TestTurns_ToolTimesCompareToTheMillisecond(t *testing.T) {
	call := ev("c1", "post_call", 50, took(40), inTurn("T"))
	call.occurredAt = call.occurredAt.Add(400 * time.Microsecond)
	got := build(t, []*turnEvent{call, ev("tool", "tool_call", 60, took(10), inTurn("T"))}, nil)
	wantLinks(t, got.Turns[0], "c1", "tool<c1")

	early := build(t, []*turnEvent{call, ev("tool", "tool_call", 60, took(11), inTurn("T"))}, nil)
	wantLinks(t, early.Turns[0], "c1", "tool")
}

func TestTurns_ParentLoopsAreCut(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("self", "tool_call", 10, follows("self"), inTurn("T")),
		ev("x", "tool_call", 20, follows("y"), inTurn("T")),
		ev("y", "tool_call", 30, follows("z"), inTurn("U")),
		ev("z", "tool_call", 40, follows("x"), inTurn("T")),
		ev("tail", "tool_call", 50, follows("x"), inTurn("T")),
	}, nil)
	total := 0
	for _, turn := range got.Turns {
		wantWhole(t, turn)
		total += len(turn.Nodes)
		parents := map[string]string{}
		for _, n := range turn.Nodes {
			if n.ParentID != nil {
				parents[n.ID] = *n.ParentID
			}
		}
		for id := range parents {
			steps := 0
			for n, ok := id, true; ok; n, ok = parents[n] {
				if steps++; steps > 5 {
					t.Fatalf("%s is still in a loop: %v", id, parents)
				}
			}
		}
	}
	if total != 5 {
		t.Errorf("%d rows, want all 5", total)
	}
}

func TestTurns_TiesAreOrderedByID(t *testing.T) {
	events := []*turnEvent{
		ev("b", "session_signal", 10, inTurn("T")),
		ev("c", "session_signal", 10, inTurn("T")),
		ev("a", "session_signal", 10, inTurn("T")),
	}
	wantLinks(t, build(t, events, nil).Turns[0], "a", "b", "c")
	slices.Reverse(events)
	wantLinks(t, build(t, events, nil).Turns[0], "a", "b", "c")
}

func TestTurns_MCPCallUnderTheToolCallThatAsked(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("c", "post_call", 50, took(40), inTurn("T")),
		ev("q1", "tool_call", 51, named("search"), follows("c"), inTurn("T")),
		ev("q2", "tool_call", 52, named("mcp__kb__search"), follows("c"), inTurn("T")),
		ev("q3", "tool_call", 53, named("research"), follows("c"), inTurn("T")),
		ev("m1", "mcp_tool_call", 70, took(5), named("search"), follows("c"), inTurn("T")),
		ev("m2", "mcp_tool_call", 80, took(5), named("search"), follows("c"), inTurn("T")),
		ev("m3", "mcp_tool_call", 90, took(5), named("search"), follows("c"), inTurn("T")),
		ev("list", "mcp_tool_list", 95, took(5), follows("c"), inTurn("T")),
	}, nil)
	turn := got.Turns[0]
	wantLinks(t, turn, "c", "q1<c", "q2<c", "q3<c", "m1<q1", "m2<q2", "m3<c", "list<c")
	if turn.ToolCalls != 4 {
		t.Errorf("tool calls = %d, want 4: three asked for, and one run nothing asked for", turn.ToolCalls)
	}
}

// Nothing asked for the MCP call, so it does not nest.
func TestTurns_MCPCallWithoutACallStaysOnTheTurn(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("q", "tool_call", 10, named("search"), inTurn("T")),
		ev("m", "mcp_tool_call", 20, named("search"), inTurn("T")),
	}, nil)
	wantLinks(t, got.Turns[0], "q", "m")
}

func TestTurns_CallsSitOnTheTurnUnlessATool(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("c1", "post_call", 50, took(40), spent(1), inTurn("T")),
		ev("err", "llm_error", 51, follows("c1"), inTurn("T")),
		ev("block", "policy_block", 52, follows("c1"), inTurn("T")),
		ev("agent", "tool_call", 90, took(30), follows("c1"), inTurn("T")),
		ev("sub", "post_call", 80, took(10), follows("agent"), spent(2), inTurn("other")),
	}, nil)
	wantKeys(t, got, "turn:T")
	turn := got.Turns[0]
	wantLinks(t, turn, "c1", "err", "block", "agent<c1", "sub<agent")
	if turn.ModelCalls != 2 || turn.Errors != 1 || turn.PolicyEvents != 1 || !near(turn.Totals.CostUSD, 3) {
		t.Errorf("turn = %+v", turn)
	}
}

func TestTurns_FailedToolsCountAsErrors(t *testing.T) {
	got := build(t, []*turnEvent{
		ev("t", "tool_call", 10, failed("PluginToolError"), inTurn("T")),
		ev("m", "mcp_tool_call", 20, failed("McpError"), inTurn("T")),
		ev("ok", "tool_call", 30, inTurn("T")),
	}, nil)
	if n := got.Turns[0].Errors; n != 2 {
		t.Errorf("errors = %d, want 2", n)
	}
}

func TestTurns_SubAgentInTwoTurns(t *testing.T) {
	events := []*turnEvent{
		ev("a", "post_call", 100, took(50), spent(1), inTurn("A")),
		ev("tool-a", "tool_call", 200, took(90), follows("a"), inTurn("A")),
		ev("b", "post_call", 1000, took(50), spent(1), inTurn("B")),
		ev("tool-b", "tool_call", 1200, took(90), follows("b"), inTurn("B")),
	}
	for name, tc := range map[string]struct {
		starts     []turnStart
		secondLink string
	}{
		"woken":   {[]turnStart{start("s1", 120, "A", "tool-a")}, "run:kid:turn:B"},
		"resumed": {[]turnStart{start("s1", 120, "A", "tool-a"), start("s2", 1130, "B", "tool-b")}, "run:kid:turn:B<tool-b"},
	} {
		t.Run(name, func(t *testing.T) {
			kid := child("kid", tc.starts...)
			got := build(t, events, []*turnChild{kid},
				spend(kid, "kid", "A", 130, 190, 3), spend(kid, "kid", "B", 1140, 1190, 5))
			a, b := turnOf(t, got, "turn:A"), turnOf(t, got, "turn:B")
			wantLinks(t, a, "a", "tool-a<a", "run:kid:turn:A<tool-a")
			if !slices.Contains(links(b), tc.secondLink) {
				t.Errorf("B rows = %v, want %s", links(b), tc.secondLink)
			}
			runA, runB := runRow(t, a), runRow(t, b)
			if runA.Run.Continued || !runB.Run.Continued {
				t.Errorf("continued = %v, %v; want false, true", runA.Run.Continued, runB.Run.Continued)
			}
			if !near(a.SubAgentTotals.CostUSD, 3) || !near(b.SubAgentTotals.CostUSD, 5) || !near(got.Totals.CostUSD, 2) {
				t.Errorf("costs: A %v, B %v, own %v", a.SubAgentTotals.CostUSD, b.SubAgentTotals.CostUSD, got.Totals.CostUSD)
			}
			if runA.Run.TurnKey == nil || *runA.Run.TurnKey != "turn:A" || *runB.Run.TurnKey != "turn:B" {
				t.Errorf("turn keys = %v, %v", runA.Run.TurnKey, runB.Run.TurnKey)
			}
			if *runA.LatencyMs != 70 || !runA.StartedAt.Equal(atMs(120)) || !runA.OccurredAt.Equal(atMs(190)) {
				t.Errorf("A's row runs %v to %v (%d ms)", runA.StartedAt, runA.OccurredAt, *runA.LatencyMs)
			}
		})
	}
}

func runRow(t *testing.T, turn Turn) TurnNode {
	t.Helper()
	for _, n := range turn.Nodes {
		if n.Kind == "run" {
			return n
		}
	}
	t.Fatalf("%s has no run row: %v", turn.Key, links(turn))
	return TurnNode{}
}

// A sub-agent that reports no ids, or ids the run does not have, is counted
// whole in the turn it began in, once.
func TestTurns_SubAgentWithoutIDsIsCountedOnce(t *testing.T) {
	kid := child("kid", start("s1", 20, "", ""), start("s2", 120, "", ""))
	got := build(t, []*turnEvent{
		ev("p1", "pre_call", 0), ev("c1", "post_call", 15, took(10)),
		ev("p2", "pre_call", 100), ev("c2", "post_call", 115, took(10)),
	}, []*turnChild{kid},
		spend(kid, "kid", "", 30, 200, 3), spend(kid, "kid", "unknown", 40, 50, 4))
	first, second := turnOf(t, got, "prompt:p1"), turnOf(t, got, "prompt:p2")
	wantLinks(t, first, "p1", "c1", "run:kid:prompt:p1")
	wantLinks(t, second, "p2", "c2")
	row := runRow(t, first)
	if !near(row.Run.Totals.CostUSD, 7) || row.Run.Totals.TokensTotal != 200 || row.Run.TurnKey != nil || row.Run.Continued {
		t.Errorf("row = %+v", row.Run)
	}
	// The turn lasts as long as what it started.
	if !first.EndedAt.Equal(atMs(200)) || first.DurationMs != 200 {
		t.Errorf("turn ends %v after %d ms", first.EndedAt, first.DurationMs)
	}
}

func TestTurns_FirstStartWithoutIDFollowsTheEventItNames(t *testing.T) {
	kid := child("kid", start("s1", 140, "", "a"))
	got := build(t, []*turnEvent{
		ev("a", "tool_call", 200, took(100), inTurn("A")),
		ev("b", "post_call", 130, took(5), inTurn("B")),
	}, []*turnChild{kid})
	wantLinks(t, turnOf(t, got, "turn:A"), "a", "run:kid:turn:A<a")
}

func TestTurns_GrandchildSpendIsItsParents(t *testing.T) {
	kid := child("kid", start("s1", 20, "A", ""))
	kid.runs = append(kid.runs, "grandkid")
	kid.childCount = 1
	got := build(t, []*turnEvent{
		ev("a", "post_call", 10, spent(1), inTurn("A")),
		ev("b", "post_call", 500, spent(1), inTurn("B")),
	}, []*turnChild{kid},
		spend(kid, "grandkid", "A", 30, 40, 2), spend(kid, "kid", "A", 25, 45, 1), spend(kid, "grandkid", "B", 510, 520, 7))
	a, b := runRow(t, turnOf(t, got, "turn:A")), runRow(t, turnOf(t, got, "turn:B"))
	if !near(a.Run.Totals.CostUSD, 3) || !near(b.Run.Totals.CostUSD, 7) || a.Run.ChildCount != 1 {
		t.Errorf("A %+v, B %+v", a.Run, b.Run)
	}
	// Only the grandchild worked in B, so the child's own turns lack it.
	if a.Run.TurnKey == nil || b.Run.TurnKey != nil {
		t.Errorf("turn keys = %v, %v", a.Run.TurnKey, b.Run.TurnKey)
	}
}

func TestTurns_SubAgentStartsAloneMakeATurn(t *testing.T) {
	one, two := child("one", start("s1", 10, "A", "")), child("two", start("s2", 20, "A", "gone"))
	lost := child("lost")
	lost.startedAt = atMs(30)
	got := build(t, nil, []*turnChild{one, two, lost}, spend(one, "one", "A", 11, 15, 1))
	wantKeys(t, got, "turn:A")
	wantLinks(t, got.Turns[0], "run:one:turn:A", "run:two:turn:A", "run:lost:turn:A")
	if got.Turns[0].ModelCalls != 0 || !near(got.Turns[0].SubAgentTotals.CostUSD, 1) {
		t.Errorf("turn = %+v", got.Turns[0])
	}
}

func TestTurns_Pages(t *testing.T) {
	var events []*turnEvent
	for i := range 7 {
		events = append(events, ev(fmt.Sprintf("p%d", i), "pre_call", int64(i*100)))
	}
	tree := arrangeTurns("run", events, nil, false)
	var got []string
	before := ""
	for {
		p, err := tree.page(before, "", 3)
		if err != nil {
			t.Fatal(err)
		}
		page := tree.render(p, nil)
		got = append(got, turnKeys(page)...)
		if !page.HasMore {
			break
		}
		before = page.Turns[len(page.Turns)-1].Key
	}
	want := []string{"prompt:p6", "prompt:p5", "prompt:p4", "prompt:p3", "prompt:p2", "prompt:p1", "prompt:p0"}
	if !slices.Equal(got, want) {
		t.Errorf("paged = %v, want %v", got, want)
	}

	p, err := tree.page("", "prompt:p2", 3)
	if err != nil {
		t.Fatal(err)
	}
	one := tree.render(p, nil)
	wantKeys(t, one, "prompt:p2")
	if *one.Turns[0].Number != 3 || one.TurnCount != 7 {
		t.Errorf("one = %+v", one)
	}
	// Nothing is older than the oldest.
	p, err = tree.page("prompt:p0", "", 3)
	if last := tree.render(p, nil); err != nil || len(last.Turns) != 0 || last.HasMore || last.Turns == nil {
		t.Errorf("before the oldest: %+v, %v", last, err)
	}
	for _, key := range [][2]string{{"prompt:nope", ""}, {"", "prompt:nope"}} {
		if _, err := tree.page(key[0], key[1], 3); !errors.Is(err, ErrTurnNotFound) {
			t.Errorf("page(%v) = %v, want ErrTurnNotFound", key, err)
		}
	}
}

func TestTurns_APageEndsAtTheRowLimit(t *testing.T) {
	var events []*turnEvent
	for _, turn := range []string{"A", "B", "C"} {
		for i := range turnsMaxNodes / 2 {
			at := int64(len(events)) * 10
			events = append(events, ev(fmt.Sprintf("%s%04d", turn, i), "session_signal", at, inTurn(turn)))
		}
	}
	tree := arrangeTurns("run", events, nil, false)
	p, _ := tree.page("", "", 20)
	got := tree.render(p, nil)
	wantKeys(t, got, "turn:C", "turn:B")
	if !got.HasMore || got.TurnCount != 3 {
		t.Errorf("page = has_more %v, count %d", got.HasMore, got.TurnCount)
	}
	// A sub-agent row found with the spend takes the page over the limit.
	kid := child("kid", start("s", 5, "A", ""))
	tree = arrangeTurns("run", events, []*turnChild{kid}, false)
	p, _ = tree.page("", "", 20)
	got = tree.render(p, []turnSpendRow{spend(kid, "kid", "C", int64(len(events)*10), int64(len(events)*10+5), 1)})
	wantKeys(t, got, "turn:C")
}

func TestTurns_ALongTurnKeepsWholeNewestRows(t *testing.T) {
	var events []*turnEvent
	calls := turnsMaxNodes / 2
	for i := range calls {
		id := fmt.Sprintf("c%04d", i)
		at := int64(i) * 100
		events = append(events,
			ev(id, "post_call", at, spent(1), inTurn("T")),
			ev(id+"x", "tool_call", at+10, follows(id), inTurn("T")),
			ev(id+"y", "tool_call", at+20, follows(id), inTurn("T")))
	}
	got := build(t, events, nil)
	turn := got.Turns[0]
	wantWhole(t, turn)
	// Three rows a call: 666 whole calls fit, a 667th does not.
	if len(turn.Nodes) != 1998 || turn.NodesOmitted != 3*calls-1998 {
		t.Errorf("%d rows, %d omitted", len(turn.Nodes), turn.NodesOmitted)
	}
	if first := turn.Nodes[0].ID; first != fmt.Sprintf("c%04d", calls-666) {
		t.Errorf("oldest row kept = %s", first)
	}
	if turn.ModelCalls != calls || turn.ToolCalls != 2*calls || !near(turn.Totals.CostUSD, float64(calls)) {
		t.Errorf("counts must cover the whole turn: %d calls, %d tools, $%v", turn.ModelCalls, turn.ToolCalls, turn.Totals.CostUSD)
	}
}

func TestTurns_OneCallWithMoreRowsThanTheLimit(t *testing.T) {
	events := []*turnEvent{
		ev("old", "post_call", 0, inTurn("T")),
		ev("c", "post_call", 10, inTurn("T")),
	}
	n := turnsMaxNodes + 500
	for i := range n {
		tool := fmt.Sprintf("t%05d", i)
		events = append(events, ev(tool, "tool_call", int64(100+i*2), follows("c"), inTurn("T")))
	}
	// The newest row sits two levels down, under the oldest tool.
	events = append(events, ev("deep", "post_call", int64(100+n*2), follows("t00000"), inTurn("T")))
	turn := build(t, events, nil).Turns[0]
	wantWhole(t, turn)
	if len(turn.Nodes) != turnsMaxNodes || turn.NodesOmitted != len(events)-turnsMaxNodes {
		t.Errorf("%d rows, %d omitted", len(turn.Nodes), turn.NodesOmitted)
	}
	ids := map[string]bool{}
	for _, node := range turn.Nodes {
		ids[node.ID] = true
	}
	for id, want := range map[string]bool{
		"c": true, "deep": true, "t00000": true, "t00001": false, "old": false, fmt.Sprintf("t%05d", n-1): true,
	} {
		if ids[id] != want {
			t.Errorf("%s kept = %v, want %v", id, ids[id], want)
		}
	}
}

func TestTurns_ARunWithMoreEventsThanAreRead(t *testing.T) {
	events := []*turnEvent{
		ev("a2", "post_call", 100, took(10), inTurn("A")),
		ev("b1", "post_call", 200, took(10), inTurn("B")),
	}
	// One began before the events read, one inside them.
	early := child("early", start("s1", 50, "gone", ""))
	early.lastEvent = atMs(210)
	late := child("late", start("s2", 150, "A", ""))
	tree := arrangeTurns("run", events, []*turnChild{early, late}, true)
	p, _ := tree.page("", "", 20)
	got := tree.render(p, []turnSpendRow{
		spend(early, "early", "gone", 60, 70, 100),
		spend(early, "early", "", 60, 70, 100),
		spend(early, "early", "B", 205, 210, 4),
	})
	wantKeys(t, got, "turn:B", "turn:A")
	a, b := turnOf(t, got, "turn:A"), turnOf(t, got, "turn:B")
	if !a.Partial || b.Partial || a.Number != nil || b.Number != nil {
		t.Errorf("partial %v %v, numbers %v %v", a.Partial, b.Partial, a.Number, b.Number)
	}
	if got.EventsCutBefore == nil || !got.EventsCutBefore.Equal(atMs(100)) {
		t.Errorf("events_cut_before = %v", got.EventsCutBefore)
	}
	if row := runRow(t, b); !row.Run.Continued || !near(b.SubAgentTotals.CostUSD, 4) || !near(a.SubAgentTotals.CostUSD, 0) {
		t.Errorf("B's sub-agent = %+v, A spent %v", row.Run, a.SubAgentTotals.CostUSD)
	}
}

func TestTurns_ActiveChildren(t *testing.T) {
	events := []*turnEvent{
		ev("a", "post_call", 100, took(100), inTurn("A")),
		ev("b", "post_call", 1100, took(100), inTurn("B")),
		ev("c", "post_call", 2100, took(100), inTurn("C")),
	}
	kid := func(id, turn string, from, to int64) *turnChild {
		c := child(id, start("s-"+id, from, turn, ""))
		c.lastEvent = atMs(to)
		return c
	}
	tree := arrangeTurns("run", events, []*turnChild{
		kid("inA", "A", 50, 90), kid("AtoB", "A", 60, 1050), kid("inC", "C", 2050, 9000),
	}, false)
	for key, want := range map[string][]string{
		"turn:A": {"inA", "AtoB"}, "turn:B": {"AtoB"}, "turn:C": {"inC"},
	} {
		p, err := tree.page("", key, 1)
		if err != nil {
			t.Fatal(err)
		}
		got := []string{}
		for _, c := range tree.activeChildren(p) {
			got = append(got, c.id)
		}
		if !slices.Equal(got, want) {
			t.Errorf("%s: active = %v, want %v", key, got, want)
		}
	}
}

// The newest turn is still going: a sub-agent of an older turn may have been
// woken for it after its last event so far.
func TestTurns_ActiveChildrenOfTheNewestTurn(t *testing.T) {
	late := child("late", start("s", 5000, "A", ""))
	tree := arrangeTurns("run", []*turnEvent{
		ev("a", "post_call", 100, inTurn("A")), ev("b", "post_call", 1100, inTurn("B")),
	}, []*turnChild{late}, false)
	p, err := tree.page("", "turn:B", 1)
	if err != nil {
		t.Fatal(err)
	}
	if got := tree.activeChildren(p); len(got) != 1 {
		t.Errorf("active = %v, want the late sub-agent", got)
	}
}

func TestTurns_Coverage(t *testing.T) {
	call := func(model, billing string, unpriced bool) evOpt {
		return func(e *turnEvent) {
			e.isCall, e.model, e.billing, e.unpriced = true, &model, &billing, unpriced
		}
	}
	kid := child("kid", start("s", 5, "T", ""))
	row := spend(kid, "kid", "T", 6, 7, 0)
	row.model, row.unpriced = ptr("z-model"), true
	got := build(t, []*turnEvent{
		ev("a", "post_call", 10, spent(1), inTurn("T")),
		ev("b", "post_call", 20, call("b-model", "metered", true), inTurn("T")),
		ev("c", "post_call", 30, call("sub-model", "subscription", false), inTurn("T")),
	}, []*turnChild{kid}, row)
	if !got.PartialEstimate || !slices.Equal(got.ModelsUnpriced, []string{"b-model", "z-model"}) {
		t.Errorf("unpriced = %v (%v)", got.ModelsUnpriced, got.PartialEstimate)
	}
	if !slices.Equal(got.BillingModes, []string{"metered", "subscription"}) {
		t.Errorf("billing modes = %v", got.BillingModes)
	}
	empty := build(t, nil, nil)
	if empty.ModelsUnpriced == nil || empty.BillingModes == nil || empty.Turns == nil || empty.PartialEstimate {
		t.Errorf("an empty run must give empty lists: %+v", empty)
	}
}

func TestTurns_UnpricedModelsAreCut(t *testing.T) {
	var events []*turnEvent
	for i := range maxUnpricedModels + 1 {
		events = append(events, ev(fmt.Sprint(i), "post_call", int64(i), inTurn("T"), func(e *turnEvent) {
			e.isCall, e.unpriced, e.billing, e.model = true, true, ptr("metered"), ptr(fmt.Sprintf("m%03d", i))
		}))
	}
	got := build(t, events, nil)
	if n := len(got.ModelsUnpriced); n != maxUnpricedModels || got.ModelsUnpriced[0] != "m000" || !got.PartialEstimate {
		t.Errorf("%d unpriced models from %v, partial %v", n, got.ModelsUnpriced[0], got.PartialEstimate)
	}
}

// signal_data can hold what a user typed or a tool was given.
func TestTurns_SignalDataKeysHoldNoCapturedText(t *testing.T) {
	captured := []string{"command", "query", "pattern", "prompt", "file_path"}
	for signal, keys := range turnSignalKeys {
		for _, key := range keys {
			if slices.Contains(captured, key) {
				t.Errorf("%s returns %s", signal, key)
			}
		}
		raw := `{"` + strings.Join(captured, `": "SECRET", "`) + `": "SECRET", "` + strings.Join(keys, `": "ok", "`) + `": "ok"}`
		got := turnSignalData(&signal, &raw)
		if len(got) != len(keys) || strings.Contains(fmt.Sprint(got), "SECRET") {
			t.Errorf("%s: %v, want only %v", signal, got, keys)
		}
	}
	raw := `{"command": "SECRET", "source": "x"}`
	if got := turnSignalData(ptr("new_signal"), &raw); got != nil {
		t.Errorf("an unknown signal returned %v", got)
	}
	nested := `{"trigger": {"command": "SECRET"}}`
	if got := turnSignalData(ptr("context_compacted"), &nested); got != nil {
		t.Errorf("a nested value returned %v", got)
	}
}

// What the one-line descriptions of these signals read, written out here so
// that a key missing from turnSignalKeys is seen.
func TestTurns_SignalDataKeysOfTheOneLineDescriptions(t *testing.T) {
	for signal, tc := range map[string]struct {
		raw  string
		want map[string]any
	}{
		"turn_ended": {
			`{"outcome": "interrupted", "interrupted_by": "user", "reason": "permission_denied", "via": "terminal",
			  "is_error": false, "duration_ms": 12400, "model_turns": 3, "cost_reported": 0.0123}`,
			map[string]any{"outcome": "interrupted", "interrupted_by": "user", "reason": "permission_denied",
				"is_error": false, "duration_ms": 12400.0, "model_turns": 3.0, "cost_reported": 0.0123},
		},
		"skill_command_requested": {
			`{"tool_name": "Bash", "command_name": "/pr-summary", "command_source": "project", "invoked_by": "user", "command": "SECRET"}`,
			map[string]any{"tool_name": "Bash", "command_name": "/pr-summary"},
		},
	} {
		if got := turnSignalData(&signal, &tc.raw); !reflect.DeepEqual(got, tc.want) {
			t.Errorf("%s: %v, want %v", signal, got, tc.want)
		}
	}
}

func TestTurnNumber(t *testing.T) {
	for text, want := range map[string]*int64{
		"420": ptr(int64(420)), "12.6": ptr(int64(13)), "0": ptr(int64(0)), "x": nil, "NaN": nil, "1e300": nil,
	} {
		if got := turnNumber(&text); !reflect.DeepEqual(got, want) {
			t.Errorf("turnNumber(%q) = %v", text, got)
		}
	}
	if turnNumber(nil) != nil {
		t.Error("turnNumber(nil) is not nil")
	}
}
