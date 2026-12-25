package store

// Arranges the rows turns.go reads into turns (ARCHITECTURE.md, Turns of a
// run). Nothing here reads the database, so every rule is tested on rows
// written by hand. It works in two steps, because which sub-agents' spend
// to read depends on which turns are asked for: arrangeTurns puts every
// event and sub-agent start in its turn, page picks turns, and render adds
// the spend and writes the rows.

import (
	"slices"
	"sort"
	"strings"
	"time"
)

const (
	turnReported = "reported"
	turnInferred = "inferred"
	turnNone     = "none"
)

// turnEvent is one stored event of the run.
type turnEvent struct {
	id, eventType       string
	occurredAt          time.Time
	latencyMs           *int64
	model, toolName     *string
	serverName          *string
	hasContent          bool
	tokensInput         *int64
	tokensOutput        *int64
	tokensTotal         *int64
	tokensCacheRead     *int64
	tokensCacheCreation *int64
	tokensReasoning     *int64
	isCall              bool // carries provider-billed tokens (costEventFilter)
	billing             *string
	cost                *float64
	unpriced            bool
	turnID              *string
	originatingID       *string
	requestID           *string
	ttftMs              *int64
	stopReason          *string
	errorType           *string
	errorClass          *string
	signal              *string
	signalData          map[string]any
	thresholdPct        *int64
	directiveAction     *string
	directiveStatus     *string
}

// startedAt is when the event began: its time minus its latency.
func (e *turnEvent) startedAt() time.Time {
	if e.latencyMs == nil {
		return e.occurredAt
	}
	return e.occurredAt.Add(-time.Duration(*e.latencyMs) * time.Millisecond)
}

func (e *turnEvent) totals() TurnTotals {
	if !e.isCall {
		return TurnTotals{}
	}
	t := TurnTotals{
		TokensInput: zeroIfNil(e.tokensInput), TokensOutput: zeroIfNil(e.tokensOutput),
		TokensCacheRead: zeroIfNil(e.tokensCacheRead), TokensCacheCreation: zeroIfNil(e.tokensCacheCreation),
		TokensReasoning: zeroIfNil(e.tokensReasoning), TokensTotal: zeroIfNil(e.tokensTotal),
	}
	if e.cost != nil {
		t.CostUSD = *e.cost
	}
	return t
}

func zeroIfNil(n *int64) int64 {
	if n == nil {
		return 0
	}
	return *n
}

// turnChild is a run the run started, and what is below it.
type turnChild struct {
	id, state            string
	agentName, agentRole *string
	startedAt            time.Time
	endedAt              *time.Time
	starts               []turnStart
	runs                 []string // itself and every run below it
	childCount           int
	lastEvent            time.Time // of any of runs; zero when none has one

	first *turnGroup              // the turn it first ran in; nil when that was not read
	rows  map[*turnGroup]*turnRow // its row in each turn
}

// turnStart is one session_start of a sub-agent run.
type turnStart struct {
	id            string
	at            time.Time
	turnID        *string
	originatingID *string
}

// firstStart is when the run began.
func (c *turnChild) firstStart() time.Time {
	if len(c.starts) == 0 {
		return c.startedAt
	}
	return c.starts[0].at
}

// turnSpendRow is what one run did under one turn id, model and billing
// mode. sessionID is child itself or a run below it.
type turnSpendRow struct {
	child          *turnChild
	sessionID      string
	turnID         *string
	model, billing *string
	first, last    time.Time
	totals         TurnTotals
	unpriced       bool
}

// turnGroup is a turn being put together.
type turnGroup struct {
	key, source string
	partial     bool
	start, end  time.Time
	items       []*turnItem
	rows        []*turnRow
}

func (g *turnGroup) cover(start, end time.Time) {
	if g.start.IsZero() || start.Before(g.start) {
		g.start = start
	}
	if end.After(g.end) {
		g.end = end
	}
}

// size is how many rows the turn has.
func (g *turnGroup) size() int { return len(g.items) + len(g.rows) }

// turnItem is an event on its way to a turn.
type turnItem struct {
	ev     *turnEvent
	start  time.Time
	group  *turnGroup
	parent *turnItem
	// nested marks an mcp_tool_call shown under the tool_call that asked
	// for it, so the two count as one.
	nested bool
	state  int8 // settle's mark
}

// turnRow is a sub-agent's row in one turn.
type turnRow struct {
	child       *turnChild
	parent      *turnItem
	first, last time.Time
	totals      TurnTotals
	ownTurnID   bool // the sub-agent's own events carry the turn's id
	billing     map[string]bool
	unpriced    map[string]bool
}

func (r *turnRow) cover(first, last time.Time) {
	if r.first.IsZero() || first.Before(r.first) {
		r.first = first
	}
	if last.After(r.last) {
		r.last = last
	}
}

// turnTree is a run arranged into turns, oldest first.
type turnTree struct {
	runID     string
	cutBefore *time.Time
	items     []*turnItem
	children  []*turnChild
	groups    []*turnGroup
	byKey     map[string]*turnGroup
}

// isTurnTool tells the events that are a tool at work: placed under the
// model call that asked for them.
func isTurnTool(eventType string) bool {
	switch eventType {
	case "tool_call", "mcp_tool_list", "mcp_tool_call", "mcp_resource_list", "mcp_resource_read",
		"mcp_prompt_list", "mcp_prompt_get", "policy_mcp_warn", "policy_mcp_block":
		return true
	}
	return false
}

// isTurnModelCall tells the events that report a request to a model,
// failed ones included.
func isTurnModelCall(eventType string) bool {
	switch eventType {
	case "post_call", "embeddings", "llm_error":
		return true
	}
	return false
}

func isTurnPolicyEvent(eventType string) bool { return strings.HasPrefix(eventType, "policy_") }

// arrangeTurns puts each event and each sub-agent start in its turn. cut
// says the run has older events than these.
func arrangeTurns(runID string, events []*turnEvent, children []*turnChild, cut bool) *turnTree {
	t := &turnTree{runID: runID, children: children, byKey: map[string]*turnGroup{}}
	byID := make(map[string]*turnItem, len(events))
	var oldest *turnItem
	for _, ev := range events {
		it := &turnItem{ev: ev, start: ev.startedAt()}
		t.items = append(t.items, it)
		byID[ev.id] = it
		if oldest == nil || ev.occurredAt.Before(oldest.ev.occurredAt) ||
			ev.occurredAt.Equal(oldest.ev.occurredAt) && ev.id < oldest.ev.id {
			oldest = it
		}
	}
	if cut && oldest != nil {
		at := oldest.ev.occurredAt
		t.cutBefore = &at
	}
	sort.Slice(t.items, func(i, j int) bool {
		a, b := t.items[i], t.items[j]
		if !a.start.Equal(b.start) {
			return a.start.Before(b.start)
		}
		return a.ev.id < b.ev.id
	})

	starts := t.childStarts()
	t.assignTurns(starts)
	t.linkByID(byID)
	t.settle()
	t.placeToolsByTime()
	t.settle()
	t.nestMCPCalls()

	for _, it := range t.items {
		it.group.items = append(it.group.items, it)
		it.group.cover(it.start, it.ev.occurredAt)
	}
	for _, s := range starts {
		s.place(byID)
	}
	for key, g := range t.byKey {
		if g.size() == 0 {
			// Every event of the turn moved to the turn of its call.
			delete(t.byKey, key)
			continue
		}
		t.groups = append(t.groups, g)
	}
	sort.Slice(t.groups, func(i, j int) bool {
		a, b := t.groups[i], t.groups[j]
		if !a.start.Equal(b.start) {
			return a.start.Before(b.start)
		}
		return a.key < b.key
	})
	if cut && oldest != nil {
		oldest.group.partial = true
	}
	return t
}

// turnChildStart is a sub-agent start on its way to a turn.
type turnChildStart struct {
	turnStart
	child *turnChild
	first bool
	group *turnGroup
}

// childStarts lists the starts that put a sub-agent in a turn: every one
// with a turn id, and the run's first. A start older than the events read
// is left out, as those events are: its turn is not known.
func (t *turnTree) childStarts() []*turnChildStart {
	var out []*turnChildStart
	for _, c := range t.children {
		c.rows = map[*turnGroup]*turnRow{}
		sort.Slice(c.starts, func(i, j int) bool {
			if !c.starts[i].at.Equal(c.starts[j].at) {
				return c.starts[i].at.Before(c.starts[j].at)
			}
			return c.starts[i].id < c.starts[j].id
		})
		list := c.starts
		if len(list) == 0 {
			// Its session_start was lost.
			list = []turnStart{{id: c.id, at: c.startedAt}}
		}
		for i, s := range list {
			if t.cutBefore != nil && s.at.Before(*t.cutBefore) || i > 0 && s.turnID == nil {
				continue
			}
			out = append(out, &turnChildStart{turnStart: s, child: c, first: i == 0})
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if !out[i].at.Equal(out[j].at) {
			return out[i].at.Before(out[j].at)
		}
		return out[i].id < out[j].id
	})
	return out
}

// assignTurns walks events and starts in the order they began and gives
// each the turn its own fields and the walk so far say.
func (t *turnTree) assignTurns(starts []*turnChildStart) {
	var current *turnGroup // the newest turn that has begun
	begin := func(key, source string) *turnGroup {
		g := t.byKey[key]
		if g == nil {
			g = &turnGroup{key: key, source: source}
			t.byKey[key] = g
			if source != turnNone {
				current = g
			}
		}
		return g
	}
	ei, si := 0, 0
	for ei < len(t.items) || si < len(starts) {
		if si < len(starts) && (ei == len(t.items) || starts[si].at.Before(t.items[ei].start) ||
			starts[si].at.Equal(t.items[ei].start) && starts[si].id < t.items[ei].ev.id) {
			s := starts[si]
			si++
			switch {
			case s.turnID != nil:
				s.group = begin("turn:"+*s.turnID, turnReported)
			case current != nil:
				s.group = current
			default:
				s.group = begin(turnNone, turnNone)
			}
			continue
		}
		it := t.items[ei]
		ei++
		kind := it.ev.eventType
		switch {
		case it.ev.turnID != nil:
			it.group = begin("turn:"+*it.ev.turnID, turnReported)
		case kind == "pre_call":
			it.group = begin("prompt:"+it.ev.id, turnInferred)
		case current != nil && (current.source == turnInferred || !isTurnTool(kind) && !isTurnModelCall(kind)):
			it.group = current
		default:
			it.group = begin(turnNone, turnNone)
		}
	}
}

// linkByID sets the parents that ids name: a tool's call, by event id or by
// the provider's request id, and the tool a model call ran inside.
func (t *turnTree) linkByID(byID map[string]*turnItem) {
	byRequest := map[string]*turnItem{}
	for _, it := range t.items {
		if it.ev.eventType == "post_call" && it.ev.requestID != nil {
			byRequest[*it.ev.requestID] = it
		}
	}
	for _, it := range t.items {
		var named *turnItem
		if it.ev.originatingID != nil {
			named = byID[strings.ToLower(*it.ev.originatingID)]
		}
		switch {
		case isTurnTool(it.ev.eventType):
			if named == nil && it.ev.requestID != nil {
				named = byRequest[*it.ev.requestID]
			}
			it.parent = named
		case isTurnModelCall(it.ev.eventType):
			if named != nil && (named.ev.eventType == "tool_call" || named.ev.eventType == "mcp_tool_call") {
				it.parent = named
			}
		}
	}
}

// settle cuts every loop in the parent links, moving the event where the
// walk closed the loop to its turn, and puts each event in the turn of the
// event it is under.
func (t *turnTree) settle() {
	const onPath, done = 1, 2
	for _, it := range t.items {
		it.state = 0
	}
	var path []*turnItem
	for _, it := range t.items {
		path = path[:0]
		for n := it; n != nil && n.state != done; n = n.parent {
			n.state = onPath
			path = append(path, n)
			if n.parent != nil && n.parent.state == onPath {
				n.parent = nil
			}
		}
		for _, n := range slices.Backward(path) {
			if n.parent != nil {
				n.group = n.parent.group
			}
			n.state = done
		}
	}
}

// placeToolsByTime puts each tool no id placed under the newest call of its
// turn that had ended when the tool began. Latencies are whole
// milliseconds, so times are compared at that precision.
func (t *turnTree) placeToolsByTime() {
	calls := map[*turnGroup][]*turnItem{}
	for _, it := range t.items {
		if it.ev.eventType == "post_call" {
			calls[it.group] = append(calls[it.group], it)
		}
	}
	ended := func(it *turnItem) time.Time { return it.ev.occurredAt.Truncate(time.Millisecond) }
	for _, list := range calls {
		sort.SliceStable(list, func(i, j int) bool { return ended(list[i]).Before(ended(list[j])) })
	}
	for _, it := range t.items {
		if it.parent != nil || !isTurnTool(it.ev.eventType) {
			continue
		}
		list, began := calls[it.group], it.start.Truncate(time.Millisecond)
		after := sort.Search(len(list), func(i int) bool { return ended(list[i]).After(began) })
		if after > 0 {
			it.parent = list[after-1]
		}
	}
}

// nestMCPCalls puts each mcp_tool_call under the tool_call of the same model
// call that asked for it: the sensor reports both the model's request and
// the client's run of it. Each tool_call takes one.
func (t *turnTree) nestMCPCalls() {
	asked := map[*turnItem][]*turnItem{}
	for _, it := range t.items {
		if it.ev.eventType == "tool_call" && it.ev.toolName != nil && it.parent != nil {
			asked[it.parent] = append(asked[it.parent], it)
		}
	}
	for _, it := range t.items {
		if it.ev.eventType != "mcp_tool_call" || it.ev.toolName == nil || it.parent == nil {
			continue
		}
		list := asked[it.parent]
		for i, tool := range list {
			if *tool.ev.toolName == *it.ev.toolName || strings.HasSuffix(*tool.ev.toolName, "__"+*it.ev.toolName) {
				asked[it.parent] = slices.Delete(list, i, i+1)
				it.parent, it.nested = tool, true
				break
			}
		}
	}
}

// place gives the sub-agent its row in the start's turn, under the event
// the start names when that is in the turn. A start without a turn id is in
// the turn of the event it names.
func (s *turnChildStart) place(byID map[string]*turnItem) {
	var named *turnItem
	if s.originatingID != nil {
		named = byID[strings.ToLower(*s.originatingID)]
	}
	if s.turnID == nil && named != nil {
		s.group = named.group
	}
	row := s.child.row(s.group)
	if row.parent == nil && named != nil && named.group == s.group {
		row.parent = named
	}
	row.cover(s.at, s.at)
	s.group.cover(s.at, s.at)
	if s.first {
		s.child.first = s.group
	}
}

// row is the sub-agent's row in g, made when it has none.
func (c *turnChild) row(g *turnGroup) *turnRow {
	r := c.rows[g]
	if r == nil {
		r = &turnRow{child: c, billing: map[string]bool{}, unpriced: map[string]bool{}}
		c.rows[g] = r
		g.rows = append(g.rows, r)
	}
	return r
}

// turnPage is a range of turnTree.groups, [from, to).
type turnPage struct{ from, to int }

// page picks the turn named turn, or the limit turns before the one named
// before, or the newest ones. It stops before a turn that takes the page
// past turnsMaxNodes rows, but always holds one.
func (t *turnTree) page(before, turn string, limit int) (turnPage, error) {
	find := func(key string) int {
		return slices.IndexFunc(t.groups, func(g *turnGroup) bool { return g.key == key })
	}
	to := len(t.groups)
	switch {
	case turn != "":
		i := find(turn)
		if i < 0 {
			return turnPage{}, ErrTurnNotFound
		}
		return turnPage{i, i + 1}, nil
	case before != "":
		if to = find(before); to < 0 {
			return turnPage{}, ErrTurnNotFound
		}
	}
	return t.fit(turnPage{max(0, to-limit), to}), nil
}

// fit drops a page's oldest turns until its rows are within turnsMaxNodes
// or one turn is left.
func (t *turnTree) fit(p turnPage) turnPage {
	nodes := 0
	for i := p.to - 1; i >= p.from; i-- {
		nodes += t.groups[i].size()
		if nodes > turnsMaxNodes && i < p.to-1 {
			return turnPage{i + 1, p.to}
		}
	}
	return p
}

// activeChildren lists the sub-agents that were at work at any time from
// the page's earliest start to its latest end, so may have spent something
// in its turns. The newest turn has no end yet.
func (t *turnTree) activeChildren(p turnPage) []*turnChild {
	if p.from == p.to {
		return nil
	}
	var from, to time.Time
	for _, g := range t.groups[p.from:p.to] {
		if from.IsZero() || g.start.Before(from) {
			from = g.start
		}
		if g.end.After(to) {
			to = g.end
		}
	}
	newest := p.to == len(t.groups)
	var out []*turnChild
	for _, c := range t.children {
		began, last := c.firstStart(), c.lastEvent
		if last.Before(began) {
			last = began
		}
		if !last.Before(from) && (newest || !began.After(to)) {
			out = append(out, c)
		}
	}
	return out
}

// addSpend puts what the sub-agents spent on their rows: in the turn whose
// id it carries, else in the turn the sub-agent first ran in.
func (t *turnTree) addSpend(spend []turnSpendRow) {
	for _, s := range spend {
		var g *turnGroup
		if s.turnID != nil {
			g = t.byKey["turn:"+*s.turnID]
		}
		reported := g != nil
		if g == nil {
			g = s.child.first
		}
		if g == nil {
			continue // its turn is older than the events read
		}
		r := s.child.row(g)
		r.cover(s.first, s.last)
		r.totals.add(s.totals)
		if reported && s.sessionID == s.child.id {
			r.ownTurnID = true
		}
		if s.billing != nil {
			r.billing[*s.billing] = true
			if s.unpriced && *s.billing == "metered" && s.model != nil {
				r.unpriced[*s.model] = true
			}
		}
	}
}

// render writes the page's turns, newest first.
func (t *turnTree) render(p turnPage, spend []turnSpendRow) *SessionTurns {
	t.addSpend(spend)
	p = t.fit(p) // sub-agents that went on working add rows
	out := &SessionTurns{
		SessionID: t.runID, TurnCount: len(t.groups), HasMore: p.from > 0,
		EventsCutBefore: t.cutBefore, Turns: []Turn{},
	}
	billing, unpriced := map[string]bool{}, map[string]bool{}
	for _, it := range t.items {
		out.Totals.add(it.ev.totals())
		if it.ev.billing != nil {
			billing[*it.ev.billing] = true
			if it.ev.unpriced && *it.ev.billing == "metered" && it.ev.model != nil {
				unpriced[*it.ev.model] = true
			}
		}
	}
	for i := p.to - 1; i >= p.from; i-- {
		g := t.groups[i]
		for _, r := range g.rows {
			for mode := range r.billing {
				billing[mode] = true
			}
			for model := range r.unpriced {
				unpriced[model] = true
			}
		}
		turn := t.renderTurn(g)
		if t.cutBefore == nil {
			number := i + 1
			turn.Number = &number
		}
		out.Turns = append(out.Turns, turn)
	}
	out.ModelsUnpriced = sortedKeys(unpriced)
	out.PartialEstimate = len(unpriced) > 0
	if len(out.ModelsUnpriced) > maxUnpricedModels {
		out.ModelsUnpriced = out.ModelsUnpriced[:maxUnpricedModels]
	}
	out.BillingModes = sortedKeys(billing)
	return out
}

func (t *turnTree) renderTurn(g *turnGroup) Turn {
	turn := Turn{Key: g.key, Source: g.source, Partial: g.partial, StartedAt: g.start, EndedAt: g.end}
	nodes := make([]TurnNode, 0, g.size())
	for _, it := range g.items {
		ev := it.ev
		turn.Totals.add(ev.totals())
		if ev.isCall {
			turn.ModelCalls++
		}
		if (ev.eventType == "tool_call" || ev.eventType == "mcp_tool_call") && !it.nested {
			turn.ToolCalls++
		}
		if ev.eventType == "llm_error" || isTurnTool(ev.eventType) && (ev.errorType != nil || ev.errorClass != nil) {
			turn.Errors++
		}
		if isTurnPolicyEvent(ev.eventType) {
			turn.PolicyEvents++
		}
		nodes = append(nodes, t.eventNode(it))
	}
	for _, r := range g.rows {
		turn.SubAgentTotals.add(r.totals)
		if r.last.After(turn.EndedAt) {
			turn.EndedAt = r.last
		}
		nodes = append(nodes, runNode(g, r))
	}
	turn.DurationMs = turn.EndedAt.Sub(turn.StartedAt).Milliseconds()
	sort.Slice(nodes, func(i, j int) bool {
		if !nodes[i].StartedAt.Equal(nodes[j].StartedAt) {
			return nodes[i].StartedAt.Before(nodes[j].StartedAt)
		}
		return nodes[i].ID < nodes[j].ID
	})
	turn.Nodes = trimNodes(nodes, turnsMaxNodes)
	turn.NodesOmitted = len(nodes) - len(turn.Nodes)
	return turn
}

func (t *turnTree) eventNode(it *turnItem) TurnNode {
	ev := it.ev
	n := TurnNode{
		Kind: "event", ID: ev.id, SessionID: t.runID, EventType: &ev.eventType,
		StartedAt: it.start, OccurredAt: ev.occurredAt, LatencyMs: ev.latencyMs,
		Model: ev.model, ToolName: ev.toolName, ServerName: ev.serverName,
		TokensInput: ev.tokensInput, TokensOutput: ev.tokensOutput,
		TokensCacheRead: ev.tokensCacheRead, TokensCacheCreation: ev.tokensCacheCreation,
		TokensReasoning: ev.tokensReasoning, BillingMode: ev.billing, CostUSD: ev.cost,
		TTFTMs: ev.ttftMs, StopReason: ev.stopReason, ErrorType: ev.errorType, ErrorClass: ev.errorClass,
		Signal: ev.signal, SignalData: ev.signalData, ThresholdPct: ev.thresholdPct,
		DirectiveAction: ev.directiveAction, DirectiveStatus: ev.directiveStatus, HasContent: ev.hasContent,
	}
	if it.parent != nil {
		n.ParentID = &it.parent.ev.id
	}
	return n
}

func runNode(g *turnGroup, r *turnRow) TurnNode {
	c := r.child
	active := r.last.Sub(r.first).Milliseconds()
	n := TurnNode{
		Kind: "run", ID: "run:" + c.id + ":" + g.key, SessionID: c.id,
		StartedAt: r.first, OccurredAt: r.last, LatencyMs: &active,
		Run: &TurnRun{
			AgentName: c.agentName, AgentRole: c.agentRole, State: c.state,
			StartedAt: c.firstStart(), EndedAt: c.endedAt, ChildCount: c.childCount,
			Continued: c.first != g, Totals: r.totals,
		},
	}
	if r.ownTurnID {
		n.Run.TurnKey = &g.key
	}
	if r.parent != nil {
		n.ParentID = &r.parent.ev.id
	}
	return n
}

// trimNodes cuts a turn's rows, oldest first, to at most limit: the newest
// top-level rows, each with everything under it, until the next would not
// fit; or, when the newest alone is over, its newest rows with all their
// ancestors. So a row's parent is always kept with it.
func trimNodes(nodes []TurnNode, limit int) []TurnNode {
	if len(nodes) <= limit {
		return nodes
	}
	index := make(map[string]int, len(nodes))
	for i := range nodes {
		index[nodes[i].ID] = i
	}
	parent := make([]int, len(nodes))
	root := make([]int, len(nodes))
	for i := range nodes {
		parent[i], root[i] = -1, -1
		if nodes[i].ParentID != nil {
			parent[i] = index[*nodes[i].ParentID]
		}
	}
	members := map[int][]int{} // by top-level row, oldest first
	var path []int
	for i := range nodes {
		path = path[:0]
		n := i
		for root[n] < 0 && parent[n] >= 0 {
			path = append(path, n)
			n = parent[n]
		}
		top := n
		if root[n] >= 0 {
			top = root[n]
		}
		root[n] = top
		for _, p := range path {
			root[p] = top
		}
		members[top] = append(members[top], i)
	}

	keep := make([]bool, len(nodes))
	kept := 0
	for i := len(nodes) - 1; i >= 0; i-- {
		if parent[i] >= 0 {
			continue
		}
		if kept+len(members[i]) <= limit {
			for _, m := range members[i] {
				keep[m] = true
			}
			kept += len(members[i])
			continue
		}
		if kept == 0 {
			keep[i], kept = true, 1
			for _, m := range slices.Backward(members[i]) {
				path = path[:0]
				for n := m; !keep[n]; n = parent[n] {
					path = append(path, n)
				}
				if kept+len(path) > limit {
					break
				}
				for _, p := range path {
					keep[p] = true
				}
				kept += len(path)
			}
		}
		break
	}
	out := make([]TurnNode, 0, kept)
	for i := range nodes {
		if keep[i] {
			out = append(out, nodes[i])
		}
	}
	return out
}
