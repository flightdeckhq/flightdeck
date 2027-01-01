package store

import (
	"cmp"
	"context"
	"database/sql"
	"fmt"
	"slices"
	"strings"
	"time"
)

// agent_families.go answers GET /v1/agents/families, the listing of the
// Agents page: every agent of the fleet in whole families (an agent and
// the sub-agents under it), filtered, searched, sorted and cut into
// pages.
//
// The listing is decided in Go over one light row per agent, not in SQL.
// Which agent heads a family depends on which of its ancestors pass the
// filters, a page never splits a family, and the sidebar counts every
// agent per value of thirteen dimensions: each needs the whole roster
// whatever page is asked for, and the walk up a chain of parents has no
// plain SQL form. Only the rows of the page are then read in full. It
// also gives names one meaning on both databases: letters of any
// alphabet match without regard to case, which ILike does for ASCII only.

// agentFacetSpec is one filter dimension of the listing: its name as a
// query parameter and as a key of the facets, and the values an agent has
// in it. An agent without a value matches no filter on the dimension and
// counts under no value of it.
type agentFacetSpec struct {
	Key    string
	values func(a *rosterAgent) []string
}

func oneValue(get func(a *rosterAgent) string) func(a *rosterAgent) []string {
	return func(a *rosterAgent) []string {
		if v := get(a); v != "" {
			return []string{v}
		}
		return nil
	}
}

// agentFacetSpecs are the filter dimensions. The runtime-context ones are
// the agent's latest run's, and a framework is one of its
// RecentSessionsPerAgent newest runs', as the listed row shows them.
var agentFacetSpecs = []agentFacetSpec{
	{"state", oneValue(func(a *rosterAgent) string { return a.state })},
	{"agent_type", oneValue(func(a *rosterAgent) string { return a.agentType })},
	{"client_type", oneValue(func(a *rosterAgent) string { return a.clientType })},
	{"framework", func(a *rosterAgent) []string { return a.frameworks }},
	{"hostname", oneValue(func(a *rosterAgent) string { return a.hostname })},
	{"user", oneValue(func(a *rosterAgent) string { return a.user })},
	{"os", oneValue(func(a *rosterAgent) string { return a.os })},
	{"arch", oneValue(func(a *rosterAgent) string { return a.arch })},
	{"git_branch", oneValue(func(a *rosterAgent) string { return a.gitBranch })},
	{"git_repo", oneValue(func(a *rosterAgent) string { return a.gitRepo })},
	{"orchestration", oneValue(func(a *rosterAgent) string { return a.orchestration })},
	{"python_version", oneValue(func(a *rosterAgent) string { return a.pythonVersion })},
	{"process_name", oneValue(func(a *rosterAgent) string { return a.processName })},
}

// AgentFacetKeys names the filter dimensions, in the sidebar's order.
var AgentFacetKeys = func() []string {
	keys := make([]string, len(agentFacetSpecs))
	for i, spec := range agentFacetSpecs {
		keys[i] = spec.Key
	}
	return keys
}()

// AgentFamilySorts names the sort columns, in the table's order. The
// columns ending in _7d order by the figures AgentSummaries returns for
// the period 7d.
var AgentFamilySorts = []string{
	"agent_name", "state", "topology", "tokens_7d", "latency_p95_7d",
	"errors_7d", "sessions_7d", "cost_usd_7d", "last_seen_at",
}

// AgentFamiliesParams selects a page of the listing. The handler has
// checked the vocabulary of every field.
type AgentFamiliesParams struct {
	// AgentIDs narrows the listing to these agents; empty means all.
	AgentIDs []string
	// Filters holds the accepted values per dimension (AgentFacetKeys):
	// one of them within a dimension, all dimensions together.
	Filters map[string][]string
	// Query is the free text: a substring, in any letter case, of the
	// name, a value of any dimension but the state, or the model of one of
	// the newest runs.
	Query string
	// Sort is one of AgentFamilySorts; empty means last_seen_at.
	Sort string
	// Order is asc or desc; empty means desc.
	Order string
	// Limit is how many agents a page holds at most. A family larger than
	// that is a page of its own.
	Limit int
	// Offset names the page by the place of any agent on it.
	Offset int
}

// AgentFamilyRow is one agent of the listing. RootAgentID is the agent
// that heads its family, absent on the head itself.
type AgentFamilyRow struct {
	AgentSummary
	RootAgentID string `json:"root_agent_id,omitempty"`
}

// AgentFacet counts the agents per value of one dimension: the
// facetTopN highest counts, by count descending and then by value, and
// any value the request filters by. More is how many further values the
// fleet has.
type AgentFacet struct {
	Values []ContextFacetValue `json:"values"`
	More   int                 `json:"more"`
}

// AgentFamiliesResponse is the payload of GET /v1/agents/families.
type AgentFamiliesResponse struct {
	// Agents are the page's rows: each family's head followed by the rest
	// of its family, with recent_sessions as on GET /v1/fleet.
	Agents []AgentFamilyRow `json:"agents"`
	// Relatives are the members of the page's families that the filters
	// left out, so a client can name the parent and the sub-agents of
	// every row.
	Relatives []AgentSummary `json:"relatives"`
	// Total is how many agents match; FleetTotal is how many there are.
	Total      int `json:"total"`
	FleetTotal int `json:"fleet_total"`
	Limit      int `json:"limit"`
	// Offset is the place of the page's first agent, which is at or before
	// the offset asked for.
	Offset  int  `json:"offset"`
	HasMore bool `json:"has_more"`
	// Facets counts every agent of the fleet, whatever the filters, per
	// dimension (AgentFacetKeys).
	Facets map[string]AgentFacet `json:"facets"`
}

// rosterAgent is what the listing is decided on, one per agent.
type rosterAgent struct {
	id, name, agentType, clientType, user, hostname, state string
	lastSeen                                               time.Time

	// The latest run's context, "" where it names no value.
	os, arch, gitBranch, gitRepo, orchestration, pythonVersion, processName string

	// Of the RecentSessionsPerAgent newest runs: the distinct frameworks
	// and models, and the agent whose run started the newest one that
	// another agent's run started.
	frameworks, models []string
	parentID           string

	// sortKey is the active column's number; sortName is set instead when
	// the column is the name.
	sortKey  float64
	sortName string
}

// ListAgentFamilies returns one page of the Agents page's listing.
func (s *Store) ListAgentFamilies(ctx context.Context, params AgentFamiliesParams) (*AgentFamiliesResponse, error) {
	roster, err := s.agentRoster(ctx)
	if err != nil {
		return nil, err
	}
	if err := s.setSortKeys(ctx, roster, params.Sort); err != nil {
		return nil, err
	}

	matched := matchAgents(roster, params)
	page := pageOfFamilies(groupFamilies(matched, strings.EqualFold(params.Order, "asc")), params.Limit, params.Offset)
	resp := &AgentFamiliesResponse{
		Agents:     make([]AgentFamilyRow, 0, len(page.rows)),
		Relatives:  []AgentSummary{},
		Total:      len(matched),
		FleetTotal: len(roster),
		Limit:      params.Limit,
		Offset:     page.offset,
		HasMore:    page.offset+len(page.rows) < len(matched),
		Facets:     agentFacets(roster, params.Filters),
	}

	relatives := relativesOf(page.rows, roster)
	ids := make([]string, 0, len(page.rows)+len(relatives))
	for _, row := range page.rows {
		ids = append(ids, row.agent.id)
	}
	ids = append(ids, relatives...)
	full, err := s.agentRowsByID(ctx, ids)
	if err != nil {
		return nil, err
	}
	// An agent deleted since the roster was read has no row any more.
	for _, row := range page.rows {
		if a, ok := full[row.agent.id]; ok {
			resp.Agents = append(resp.Agents, AgentFamilyRow{AgentSummary: a, RootAgentID: row.rootID})
		}
	}
	for _, id := range relatives {
		if a, ok := full[id]; ok {
			resp.Relatives = append(resp.Relatives, a)
		}
	}
	return resp, nil
}

// agentRoster reads the light row of every agent, in no particular order.
func (s *Store) agentRoster(ctx context.Context) ([]*rosterAgent, error) {
	contextKey := func(key string) string {
		return "COALESCE(CAST(" + s.d.JSONText("latest.context", key) + " AS TEXT), '')"
	}
	rows, err := s.reader().QueryContext(ctx, `
		SELECT CAST(a.agent_id AS TEXT), a.agent_name, a.agent_type, a.client_type,
			a.user_name, a.hostname, COALESCE(a.rollup_state, ''), a.last_seen_at,
			`+contextKey("os")+`, `+contextKey("arch")+`,
			`+contextKey("git_branch")+`, `+contextKey("git_repo")+`,
			`+contextKey("orchestration")+`, `+contextKey("python_version")+`,
			`+contextKey("process_name")+agentFrom)
	if err != nil {
		return nil, fmt.Errorf("agent roster: %w", err)
	}
	defer func() { _ = rows.Close() }()
	var roster []*rosterAgent
	byID := map[string]*rosterAgent{}
	for rows.Next() {
		a := &rosterAgent{}
		if err := rows.Scan(&a.id, &a.name, &a.agentType, &a.clientType,
			&a.user, &a.hostname, &a.state, &a.lastSeen,
			&a.os, &a.arch, &a.gitBranch, &a.gitRepo,
			&a.orchestration, &a.pythonVersion, &a.processName); err != nil {
			return nil, fmt.Errorf("agent roster scan: %w", err)
		}
		roster = append(roster, a)
		byID[a.id] = a
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("agent roster rows: %w", err)
	}
	if err := s.readRecentRuns(ctx, byID); err != nil {
		return nil, err
	}
	return roster, nil
}

// readRecentRuns fills in what the listing takes from each agent's
// RecentSessionsPerAgent newest runs, the ones recent_sessions returns.
func (s *Store) readRecentRuns(ctx context.Context, byID map[string]*rosterAgent) error {
	rows, err := s.reader().QueryContext(ctx, `
		SELECT CAST(a.agent_id AS TEXT), COALESCE(r.framework, ''), COALESCE(r.model, ''),
			COALESCE(CAST(parent.agent_id AS TEXT), '')
		FROM agents a
		`+s.q.newestRunsJoin("$1")+`
		LEFT JOIN sessions parent ON parent.session_id = r.parent_session_id
		ORDER BY a.agent_id, r.started_at DESC, r.session_id ASC`, RecentSessionsPerAgent)
	if err != nil {
		return fmt.Errorf("agent roster runs: %w", err)
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var id, framework, model, parentID string
		if err := rows.Scan(&id, &framework, &model, &parentID); err != nil {
			return fmt.Errorf("agent roster runs scan: %w", err)
		}
		a := byID[id]
		if a == nil { // created since the roster was read
			continue
		}
		if framework != "" && !slices.Contains(a.frameworks, framework) {
			a.frameworks = append(a.frameworks, framework)
		}
		if model != "" && !slices.Contains(a.models, model) {
			a.models = append(a.models, model)
		}
		if a.parentID == "" && parentID != id {
			a.parentID = parentID
		}
	}
	if err := rows.Err(); err != nil {
		return fmt.Errorf("agent roster runs rows: %w", err)
	}
	return nil
}

// matches reports whether the agent passes the filters and the free text.
func (a *rosterAgent) matches(filters map[string][]string, query string) bool {
	for _, spec := range agentFacetSpecs {
		wanted := filters[spec.Key]
		if len(wanted) == 0 {
			continue
		}
		if !slices.ContainsFunc(spec.values(a), func(v string) bool { return slices.Contains(wanted, v) }) {
			return false
		}
	}
	if query == "" {
		return true
	}
	holds := func(v string) bool { return strings.Contains(strings.ToLower(v), query) }
	if holds(a.name) || slices.ContainsFunc(a.models, holds) {
		return true
	}
	for _, spec := range agentFacetSpecs {
		if spec.Key != "state" && slices.ContainsFunc(spec.values(a), holds) {
			return true
		}
	}
	return false
}

func matchAgents(roster []*rosterAgent, params AgentFamiliesParams) []*rosterAgent {
	ids := map[string]bool{}
	for _, id := range params.AgentIDs {
		ids[uuidArg(id)] = true
	}
	query := strings.ToLower(strings.TrimSpace(params.Query))
	var matched []*rosterAgent
	for _, a := range roster {
		if (len(ids) == 0 || ids[a.id]) && a.matches(params.Filters, query) {
			matched = append(matched, a)
		}
	}
	return matched
}

// familyRoots maps each agent to the head of its family among agents: its
// farthest ancestor reached without leaving agents. An agent whose parent
// is not among them heads a family of its own, so a filter never hides a
// sub-agent with its parent. Parents that form a loop, which no client
// sends, leave each of its agents the head of its own family.
func familyRoots(agents []*rosterAgent) map[string]string {
	byID := make(map[string]*rosterAgent, len(agents))
	for _, a := range agents {
		byID[a.id] = a
	}
	roots := make(map[string]string, len(agents))
	for _, a := range agents {
		root := a
		seen := map[string]bool{a.id: true}
		for {
			parent := byID[root.parentID]
			if parent == nil {
				break
			}
			if seen[parent.id] {
				root = a
				break
			}
			seen[parent.id] = true
			root = parent
		}
		roots[a.id] = root.id
	}
	return roots
}

// listedAgent is one row of the listing: an agent and the head of its
// family, "" for the head.
type listedAgent struct {
	agent  *rosterAgent
	rootID string
}

// groupFamilies puts agents into families and both the families and the
// members of each in the order of their sort keys. A family takes its
// head's place, and its head comes first whatever its members' keys.
func groupFamilies(agents []*rosterAgent, ascending bool) [][]listedAgent {
	compare := func(a, b *rosterAgent) int {
		c := cmp.Or(cmp.Compare(a.sortKey, b.sortKey), cmp.Compare(a.sortName, b.sortName))
		if !ascending {
			c = -c
		}
		// The id makes the order total, so no agent is on two pages.
		return cmp.Or(c, cmp.Compare(a.id, b.id))
	}
	ordered := slices.Clone(agents)
	slices.SortFunc(ordered, compare)

	roots := familyRoots(agents)
	members := map[string][]listedAgent{}
	for _, a := range ordered {
		if root := roots[a.id]; root != a.id {
			members[root] = append(members[root], listedAgent{agent: a, rootID: root})
		}
	}
	var families [][]listedAgent
	for _, a := range ordered {
		if roots[a.id] == a.id {
			families = append(families, append([]listedAgent{{agent: a}}, members[a.id]...))
		}
	}
	return families
}

// familyPage is the rows of one page and the place of its first.
type familyPage struct {
	rows   []listedAgent
	offset int
}

// pageOfFamilies packs whole families into pages of at most limit agents
// and returns the page that holds the agent at offset, or the last page
// when the listing is shorter.
func pageOfFamilies(families [][]listedAgent, limit, offset int) familyPage {
	var page familyPage
	for _, family := range families {
		if len(page.rows) > 0 && len(page.rows)+len(family) > limit {
			next := page.offset + len(page.rows)
			if offset < next {
				break
			}
			page = familyPage{offset: next}
		}
		page.rows = append(page.rows, family...)
	}
	return page
}

// relativesOf returns the agents of the whole fleet that are in a family
// with one of rows and are not among them.
func relativesOf(rows []listedAgent, roster []*rosterAgent) []string {
	roots := familyRoots(roster)
	shown := map[string]bool{}
	families := map[string]bool{}
	for _, row := range rows {
		shown[row.agent.id] = true
		families[roots[row.agent.id]] = true
	}
	var relatives []string
	for _, a := range roster {
		if families[roots[a.id]] && !shown[a.id] {
			relatives = append(relatives, a.id)
		}
	}
	slices.Sort(relatives)
	return relatives
}

// agentFacets counts the agents of the roster per value of each
// dimension. The values filtered by are always among them, so a client
// can show what it filters by.
func agentFacets(roster []*rosterAgent, filters map[string][]string) map[string]AgentFacet {
	facets := make(map[string]AgentFacet, len(agentFacetSpecs))
	for _, spec := range agentFacetSpecs {
		counts := map[string]int{}
		for _, a := range roster {
			for _, v := range spec.values(a) {
				counts[v]++
			}
		}
		wanted := filters[spec.Key]
		for _, v := range wanted {
			counts[v] += 0
		}
		all := make([]ContextFacetValue, 0, len(counts))
		for v, n := range counts {
			all = append(all, ContextFacetValue{Value: v, Count: n})
		}
		slices.SortFunc(all, func(a, b ContextFacetValue) int {
			return cmp.Or(cmp.Compare(b.Count, a.Count), cmp.Compare(a.Value, b.Value))
		})
		kept := all[:min(len(all), facetTopN)]
		for _, v := range all[len(kept):] {
			if slices.Contains(wanted, v.Value) {
				kept = append(kept, v)
			}
		}
		facets[spec.Key] = AgentFacet{Values: kept, More: len(all) - len(kept)}
	}
	return facets
}

// agentRowsByID reads the full rows of ids, each with its recent runs, by
// id.
func (s *Store) agentRowsByID(ctx context.Context, ids []string) (map[string]AgentSummary, error) {
	out := make(map[string]AgentSummary, len(ids))
	if len(ids) == 0 {
		return out, nil
	}
	rows, err := s.reader().QueryContext(ctx,
		s.agentProjection()+agentFrom+` WHERE `+s.d.InUUIDArray("a.agent_id", "$1"), s.d.ArrayArg(ids))
	if err != nil {
		return nil, fmt.Errorf("agent rows: %w", err)
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		a, err := scanAgentSummary(rows)
		if err != nil {
			return nil, fmt.Errorf("agent rows scan: %w", err)
		}
		out[a.AgentID] = a
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("agent rows rows: %w", err)
	}
	recent, err := s.GetRecentSessionsByAgentIDs(ctx, ids, RecentSessionsPerAgent)
	if err != nil {
		return nil, fmt.Errorf("agent rows recent sessions: %w", err)
	}
	for id, runs := range recent {
		if a, ok := out[id]; ok {
			a.RecentSessions = runs
			out[id] = a
		}
	}
	return out, nil
}

// agentStateOrder ranks the rolled-up states from the most to the least
// engaged, as AllowedAgentSortColumns does. An agent without a run has
// none and ranks 0.
var agentStateOrder = map[string]float64{"active": 5, "idle": 4, "stale": 3, "closed": 2, "lost": 1}

// agentTopologyOrder ranks the sub-agent graph above the agents outside
// it.
var agentTopologyOrder = map[string]float64{"parent": 3, "child": 2, "lone": 1}

// setSortKeys gives each agent the key of the column sort names.
func (s *Store) setSortKeys(ctx context.Context, roster []*rosterAgent, sort string) error {
	var keys map[string]float64
	var err error
	switch sort {
	case "", "last_seen_at":
		for _, a := range roster {
			a.sortKey = float64(a.lastSeen.UnixMicro())
		}
		return nil
	case "agent_name":
		for _, a := range roster {
			a.sortName = strings.ToLower(a.name)
		}
		return nil
	case "state":
		for _, a := range roster {
			a.sortKey = agentStateOrder[a.state]
		}
		return nil
	case "topology":
		keys, err = s.agentTopologyKeys(ctx)
	default:
		keys, err = s.agentWindowKeys(ctx, sort)
	}
	if err != nil {
		return err
	}
	for _, a := range roster {
		a.sortKey = keys[a.id]
	}
	return nil
}

// agentTopologyKeys ranks every agent by the topology the row shows.
func (s *Store) agentTopologyKeys(ctx context.Context) (map[string]float64, error) {
	rows, err := s.reader().QueryContext(ctx,
		`SELECT CAST(a.agent_id AS TEXT), `+agentTopologySQL+` FROM agents a`)
	if err != nil {
		return nil, fmt.Errorf("agent topology: %w", err)
	}
	defer func() { _ = rows.Close() }()
	keys := map[string]float64{}
	for rows.Next() {
		var id, topology string
		if err := rows.Scan(&id, &topology); err != nil {
			return nil, fmt.Errorf("agent topology scan: %w", err)
		}
		keys[id] = agentTopologyOrder[topology]
	}
	return keys, rows.Err()
}

// agentWindowKeys reads the figure of a _7d column for every agent with
// activity in the last seven days: the aggregate agentSummaries computes
// for it, over the same window.
func (s *Store) agentWindowKeys(ctx context.Context, sort string) (map[string]float64, error) {
	var aggregate, filter, priceJoin, priceCTE string
	switch sort {
	case "tokens_7d":
		aggregate, filter = "SUM(e.tokens_total)", tokenEventFilter
	case "latency_p95_7d":
		aggregate, filter = s.d.Percentile("0.95", "e.latency_ms"), "e.event_type = 'post_call'"
	case "errors_7d":
		aggregate, filter = "COUNT(*)", s.errorEventFilter()
	case "sessions_7d":
		aggregate, filter = "COUNT(DISTINCT e.session_id)", "e.session_id IS NOT NULL"
	case "cost_usd_7d":
		// The table shows an agent whose every call ran on a subscription
		// as a word, not as an amount: it sorts below the agents that
		// spent nothing.
		aggregate = "CASE WHEN COUNT(CASE WHEN " + effectiveBillingSQL + " <> 'subscription' THEN 1 END) = 0" +
			" THEN -1 ELSE " + s.costAggregateSQL() + " END"
		filter = costEventFilter
		priceJoin, priceCTE = s.q.priceJoin(), s.q.priceCTE()
	default:
		return nil, fmt.Errorf("unknown sort column %q", sort)
	}
	window, _ := agentSummaryPeriodToDuration("7d")
	end := time.Now().UTC()
	start := end.Add(-window)

	rows, err := s.reader().QueryContext(ctx, withCTEs(`
		SELECT CAST(s.agent_id AS TEXT), `+aggregate+`
		FROM events e JOIN sessions s ON e.session_id = s.session_id `+priceJoin+`
		WHERE `+filter+` AND s.agent_id IS NOT NULL
		  AND e.occurred_at >= $1 AND e.occurred_at < $2
		GROUP BY s.agent_id`, priceCTE), start, end)
	if err != nil {
		return nil, fmt.Errorf("agent %s: %w", sort, err)
	}
	defer func() { _ = rows.Close() }()
	keys := map[string]float64{}
	for rows.Next() {
		var id string
		var figure sql.NullFloat64
		if err := rows.Scan(&id, &figure); err != nil {
			return nil, fmt.Errorf("agent %s scan: %w", sort, err)
		}
		keys[id] = figure.Float64
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("agent %s rows: %w", sort, err)
	}
	return keys, nil
}
