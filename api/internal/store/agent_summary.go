package store

import (
	"context"
	"fmt"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

// AgentSummaryParams selects the window + bucketing for
// “GET /v1/agents/{id}/summary“. The handler validates every
// field's vocabulary before reaching the store; the store trusts
// its caller for that layer.
type AgentSummaryParams struct {
	// AgentID is the UUID the handler already validated against
	// uuidRE. Empty is rejected at the handler layer; the store
	// never sees an empty value in normal flow but emits a
	// well-formed query either way.
	AgentID string
	// Period is one of ``1h``, ``24h``, ``7d``, ``30d``. Drives
	// the lower bound of the window (``now - period``); its end is
	// clientClockLead after now. The handler rejects unknown values.
	Period string
	// Bucket is one of ``hour``, ``day``, ``week`` and feeds the
	// time truncation. Default is derived from Period at the
	// handler layer.
	Bucket string
}

// AgentSummaryTotals carries the across-the-window aggregates the
// per-agent landing page renders in its summary tiles. “Errors“
// counts “llm_error“ events and failed “tool_call“ events
// (errorEventFilter) only — policy events
// (policy_block / policy_warn / policy_degrade / policy_mcp_*)
// are enforcement decisions, not failures, and live on a separate
// dashboard surface. “Sessions“ is distinct session_id across
// events in the window (every session that had activity counts,
// regardless of when it started — operators read "sessions" as
// "agents that were active here", not "sessions started here").
type AgentSummaryTotals struct {
	Tokens       int64   `json:"tokens"`
	Errors       int64   `json:"errors"`
	Sessions     int64   `json:"sessions"`
	CostUSD      float64 `json:"cost_usd"`
	LatencyP50MS int64   `json:"latency_p50_ms"`
	LatencyP95MS int64   `json:"latency_p95_ms"`
	// What CostUSD leaves out (ARCHITECTURE.md, Cost estimation): the
	// models of metered calls with no price, whether there were any,
	// and every billing mode the agent's calls used.
	PartialEstimate bool     `json:"partial_estimate"`
	ModelsUnpriced  []string `json:"models_unpriced"`
	BillingModes    []string `json:"billing_modes"`
}

// AgentSummarySeriesPoint is one per-bucket row in the time
// series the chart renders. p50 is intentionally absent here —
// charts plot p95 (the operator-actionable headline number) and
// the summary tile carries p50 for context.
type AgentSummarySeriesPoint struct {
	// TS is the bucket's start, truncated to the requested
	// granularity. Serialised as RFC 3339 / ISO 8601 by Go's default
	// JSON encoder.
	TS           time.Time `json:"ts"`
	Tokens       int64     `json:"tokens"`
	Errors       int64     `json:"errors"`
	Sessions     int64     `json:"sessions"`
	CostUSD      float64   `json:"cost_usd"`
	LatencyP95MS int64     `json:"latency_p95_ms"`
}

// AgentSummaryResponse is the full “GET /v1/agents/{id}/summary“
// payload. “Series“ is always non-nil (empty slice for agents
// with no activity in the window) so the dashboard's chart code
// never has to distinguish “null“ from “[]“.
type AgentSummaryResponse struct {
	AgentID string                    `json:"agent_id"`
	Period  string                    `json:"period"`
	Bucket  string                    `json:"bucket"`
	Totals  AgentSummaryTotals        `json:"totals"`
	Series  []AgentSummarySeriesPoint `json:"series"`
}

// AgentSummariesResponse is the “GET /v1/agents/summaries“ payload:
// one summary per agent asked for that exists, in the order asked for.
// “Summaries“ is always non-nil.
type AgentSummariesResponse struct {
	Period    string                 `json:"period"`
	Bucket    string                 `json:"bucket"`
	Summaries []AgentSummaryResponse `json:"summaries"`
}

// clientClockLead is how far past the server's present moment a summary's
// window ends: as far ahead as ingestion accepts an event's timestamp
// (maxClockSkewFuture in its handlers; a test keeps the two equal). An
// agent whose clock runs ahead of the server's dates its newest calls
// there, and a window that ended now would leave them out.
const clientClockLead = 5 * time.Minute

// agentSummaryPeriodToDuration maps the four supported period
// vocabulary values to their lower-bound offsets. Centralised so
// the handler's validation list and the store's window
// computation can never drift.
func agentSummaryPeriodToDuration(period string) (time.Duration, bool) {
	switch period {
	case "1h":
		return time.Hour, true
	case "24h":
		return 24 * time.Hour, true
	case "7d":
		return 7 * 24 * time.Hour, true
	case "30d":
		return 30 * 24 * time.Hour, true
	}
	return 0, false
}

// agentSummaryWindow is the window a summary of period covers now: from
// period ago until clientClockLead ahead. The listing of agents sorts its
// _7d columns over it too, so that its order is that of the cells.
func agentSummaryWindow(period string) (start, end time.Time, ok bool) {
	dur, ok := agentSummaryPeriodToDuration(period)
	now := time.Now().UTC()
	return now.Add(-dur), now.Add(clientClockLead), ok
}

// truncUnit maps a validated bucket / granularity name onto the
// dialect's truncation unit.
func truncUnit(name string) (storage.TruncUnit, bool) {
	switch name {
	case "hour":
		return storage.TruncHour, true
	case "day":
		return storage.TruncDay, true
	case "week":
		return storage.TruncWeek, true
	case "month":
		return storage.TruncMonth, true
	}
	return "", false
}

// AgentSummary is agentSummaries for one agent. An agent that does not
// exist gets zero totals and an empty series, like an idle one: the
// handler has already answered 404 for it.
func (s *Store) AgentSummary(
	ctx context.Context, params AgentSummaryParams,
) (*AgentSummaryResponse, error) {
	out, err := s.agentSummaries(ctx, []string{params.AgentID}, params.Period, params.Bucket)
	if err != nil {
		return nil, err
	}
	return &out[0], nil
}

// AgentSummaries returns the summary of each agent of agentIDs that
// exists, in that order. The handler has validated the ids, removed
// duplicates and bounded their number.
func (s *Store) AgentSummaries(
	ctx context.Context, agentIDs []string, period, bucket string,
) (*AgentSummariesResponse, error) {
	resp := &AgentSummariesResponse{Period: period, Bucket: bucket, Summaries: []AgentSummaryResponse{}}
	known, err := s.existingAgents(ctx, agentIDs)
	if err != nil {
		return nil, err
	}
	if len(known) == 0 {
		return resp, nil
	}
	if resp.Summaries, err = s.agentSummaries(ctx, known, period, bucket); err != nil {
		return nil, err
	}
	return resp, nil
}

// existingAgents returns the ids of agentIDs that name an agent, in
// their order and spelling.
func (s *Store) existingAgents(ctx context.Context, agentIDs []string) ([]string, error) {
	rows, err := s.reader().QueryContext(ctx, `
		SELECT CAST(agent_id AS TEXT) FROM agents WHERE `+s.d.InUUIDArray("agent_id", "$1"),
		s.d.ArrayArg(uuidArgs(agentIDs)))
	if err != nil {
		return nil, fmt.Errorf("agent summaries lookup: %w", err)
	}
	defer func() { _ = rows.Close() }()
	exists := map[string]bool{}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, fmt.Errorf("agent summaries lookup: %w", err)
		}
		exists[id] = true
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("agent summaries lookup: %w", err)
	}
	var known []string
	for _, id := range agentIDs {
		if exists[uuidArg(id)] {
			known = append(known, id)
		}
	}
	return known, nil
}

// agentSummaries runs the totals, coverage and series queries for the
// named agents over the requested period and returns one summary per id,
// in the order of agentIDs (each once). The queries share the same
// FROM / WHERE shape and are grouped by agent; running them sequentially
// keeps each plan simple and avoids forcing the planner to fold totals
// into the per-bucket aggregate (which would either need a window
// function or a CTE that some operators would have to re-explain on
// call).
//
// Latency percentiles use “event_type = 'post_call'“ only —
// matching the existing analytics convention for “latency_p50“
// / “latency_p95“ in analytics.go. Errors count the error events
// errorEventFilter matches (“llm_error“ and failed “tool_call“);
// policy events are excluded.
func (s *Store) agentSummaries(
	ctx context.Context, agentIDs []string, period, bucketName string,
) ([]AgentSummaryResponse, error) {
	start, end, ok := agentSummaryWindow(period)
	if !ok {
		return nil, fmt.Errorf("invalid period: %s", period)
	}
	unit, ok := truncUnit(bucketName)
	if !ok || bucketName == "month" {
		return nil, fmt.Errorf("invalid bucket: %s", bucketName)
	}

	d := s.d

	// An agent the queries return no row for had no activity.
	out := make([]AgentSummaryResponse, len(agentIDs))
	byID := make(map[string]*AgentSummaryResponse, len(agentIDs))
	for i, id := range agentIDs {
		out[i] = AgentSummaryResponse{
			AgentID: id,
			Period:  period,
			Bucket:  bucketName,
			Totals:  AgentSummaryTotals{ModelsUnpriced: []string{}, BillingModes: []string{}},
			Series:  []AgentSummarySeriesPoint{},
		}
		byID[uuidArg(id)] = &out[i]
	}

	costExpr := s.costAggregateSQL()
	errorFilter := s.errorEventFilter()

	// Per-metric aggregates as CASE expressions (a FILTER clause has
	// no SQLite spelling): tokens over the billed events, errors over
	// errorEventFilter, latency percentiles over post_call rows only
	// (the CASE yields NULL for the rest, which the percentile skips).
	tokensAgg := "COALESCE(SUM(CASE WHEN " + tokenEventFilter + " THEN e.tokens_total END), 0)"
	errorsAgg := "COUNT(CASE WHEN " + errorFilter + " THEN 1 END)"
	postCallLatency := "CASE WHEN e.event_type = 'post_call' THEN e.latency_ms END"

	const sessionJoin = "JOIN sessions s ON e.session_id = s.session_id"
	const agentKey = "CAST(s.agent_id AS TEXT)"
	from := `
		FROM events e
		` + sessionJoin + `
		` + s.q.priceJoin() + `
		WHERE ` + d.InUUIDArray("s.agent_id", "$1") + `
		  AND e.occurred_at >= $2
		  AND e.occurred_at < $3`
	agents := d.ArrayArg(uuidArgs(agentIDs))

	// Totals query.
	//
	// The cost expression (costAggregateSQL) carries its own filter to
	// the priced events (post_call, embeddings and failed streams'
	// llm_error), whatever row the price lookup (queries.priceJoin)
	// finds for another event, so the query can scan every event of
	// the agents. Tokens count the same calls and failed streams as the
	// analytics tokens metric (tokenEventFilter).
	//
	// COUNT(DISTINCT session_id) is unfiltered: an agent's
	// "sessions in the window" is every session that emitted at
	// least one event regardless of event type — matching the
	// operator-facing definition recorded in
	// AgentSummaryTotals's docstring.
	totalsSQL := withCTEs(`
		SELECT
			`+agentKey+` AS agent,
			`+tokensAgg+` AS tokens,
			`+errorsAgg+` AS errors,
			COUNT(DISTINCT e.session_id) AS sessions,
			COALESCE(`+costExpr+`, 0) AS cost_usd,
			COALESCE(`+d.Percentile("0.5", postCallLatency)+`, 0) AS p50,
			COALESCE(`+d.Percentile("0.95", postCallLatency)+`, 0) AS p95`+from+`
		GROUP BY s.agent_id
	`, s.q.priceCTE())
	totals, err := s.reader().QueryContext(ctx, totalsSQL, agents, start, end)
	if err != nil {
		return nil, fmt.Errorf("agent summary totals: %w", err)
	}
	defer func() { _ = totals.Close() }()
	for totals.Next() {
		var agent string
		var t AgentSummaryTotals
		var p50, p95 float64
		if err := totals.Scan(&agent, &t.Tokens, &t.Errors, &t.Sessions, &t.CostUSD, &p50, &p95); err != nil {
			return nil, fmt.Errorf("agent summary totals scan: %w", err)
		}
		t.LatencyP50MS = int64(p50)
		t.LatencyP95MS = int64(p95)
		t.ModelsUnpriced, t.BillingModes = []string{}, []string{}
		byID[agent].Totals = t
	}
	if err := totals.Err(); err != nil {
		return nil, fmt.Errorf("agent summary totals rows: %w", err)
	}

	coverage, err := s.costCoverage(ctx, start, end, agentKey,
		sessionJoin, "AND "+d.InUUIDArray("s.agent_id", "$3"), agents)
	if err != nil {
		return nil, fmt.Errorf("agent summary: %w", err)
	}
	for agent, c := range coverage {
		t := &byID[agent].Totals
		t.ModelsUnpriced = nonNil(c.ModelsUnpriced)
		t.PartialEstimate = len(c.ModelsUnpriced) > 0
		t.BillingModes = nonNil(c.BillingModes)
	}

	// Series query. The bucket name was validated against the
	// hour/day/week whitelist above, so the truncation unit is safe
	// to render. Buckets with no rows simply don't appear; the chart
	// code handles the gap rather than the query padding with zeros.
	seriesSQL := withCTEs(`
		SELECT
			`+agentKey+` AS agent,
			`+d.DateTrunc(unit, "e.occurred_at")+` AS bucket,
			`+tokensAgg+` AS tokens,
			`+errorsAgg+` AS errors,
			COUNT(DISTINCT e.session_id) AS sessions,
			COALESCE(`+costExpr+`, 0) AS cost_usd,
			COALESCE(`+d.Percentile("0.95", postCallLatency)+`, 0) AS p95`+from+`
		GROUP BY s.agent_id, bucket
		ORDER BY s.agent_id, bucket
	`, s.q.priceCTE())
	series, err := s.reader().QueryContext(ctx, seriesSQL, agents, start, end)
	if err != nil {
		return nil, fmt.Errorf("agent summary series: %w", err)
	}
	defer func() { _ = series.Close() }()
	for series.Next() {
		var agent string
		var pt AgentSummarySeriesPoint
		var bucket storage.Time
		var p95 float64
		if err := series.Scan(&agent, &bucket, &pt.Tokens, &pt.Errors, &pt.Sessions, &pt.CostUSD, &p95); err != nil {
			return nil, fmt.Errorf("agent summary series scan: %w", err)
		}
		pt.TS = bucket.Time.UTC()
		pt.LatencyP95MS = int64(p95)
		resp := byID[agent]
		resp.Series = append(resp.Series, pt)
	}
	if err := series.Err(); err != nil {
		return nil, fmt.Errorf("agent summary series rows: %w", err)
	}

	return out, nil
}

// nonNil returns s, or an empty slice for nil, so a JSON field renders
// as [] rather than null.
func nonNil(s []string) []string {
	if s == nil {
		return []string{}
	}
	return s
}
