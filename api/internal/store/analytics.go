// Package store -- analytics.go contains all analytics GROUP BY queries.
// SQL lives only in this package per rule 35.
package store

import (
	"context"
	"fmt"
	"log/slog"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

// AnalyticsParams holds validated query parameters for GET /v1/analytics.
type AnalyticsParams struct {
	Metric           string
	GroupBy          string
	GroupBySecondary string
	Range            string
	From             time.Time
	To               time.Time
	Granularity      string
	FilterFlavor     string
	FilterModel      string
	FilterAgentType  string
	FilterProvider   string

	// FilterAgentID scopes the analytics window to events from
	// sessions owned by a single agent. Used by the per-agent
	// landing page to chart one agent's activity. Empty string
	// skips the filter (no AND clause emitted). Handler validates
	// the UUID shape before the value reaches the store.
	FilterAgentID string

	// Sub-agent observability filters. All three compose via
	// AND in the WHERE clause. Each is independent and skipped when
	// unset (empty string for FilterParentSessionID, false for the
	// boolean toggles), so non-sub-agent callers see exactly the
	// unfiltered query shape.
	//
	// FilterParentSessionID scopes the analytics window to children
	// of one specific parent session — used by the per-agent
	// landing page (Roadmap 2 inheritance) to chart a single tree's
	// activity.
	FilterParentSessionID string
	// FilterHasSubAgents (when true) restricts to parent sessions
	// only: those referenced as a parent_session_id by at least one
	// other session.
	FilterHasSubAgents bool
	// FilterIsSubAgent (when true) restricts to child sessions
	// only: parent_session_id IS NOT NULL.
	FilterIsSubAgent bool
}

// DataPoint is a single time series data point. Date is the bucket's
// start in UTC: the calendar date (YYYY-MM-DD) for the day and week
// granularities, the hour (YYYY-MM-DDTHH:00Z) for hour. “Breakdown“
// carries per-secondary-axis segments when the caller passes a
// two-dimension “group_by“. Single-dim queries leave “Breakdown“
// nil — the JSON “omitempty“ keeps the wire shape byte-identical to
// the single-dimension contract for those callers.
type DataPoint struct {
	Date      string            `json:"date"`
	Value     float64           `json:"value"`
	Breakdown []BreakdownBucket `json:"breakdown,omitempty"`
}

// BreakdownBucket is one segment of a two-dim DataPoint. “Key“ is
// the secondary-axis bucket value; “Value“ is the metric aggregate
// for that primary × secondary × time-bucket triple. The sum of all
// Breakdown[].Value within a single DataPoint equals DataPoint.Value
// (the row total), so a chart can render either the stacked or the
// flat representation off the same payload.
type BreakdownBucket struct {
	Key   string  `json:"key"`
	Value float64 `json:"value"`
}

// AnalyticsSeries is one dimension's data (e.g. one flavor's token usage).
type AnalyticsSeries struct {
	Dimension string      `json:"dimension"`
	Total     float64     `json:"total"`
	Data      []DataPoint `json:"data"`
}

// AnalyticsTotals holds aggregate totals across all dimensions.
type AnalyticsTotals struct {
	GrandTotal      float64 `json:"grand_total"`
	PeriodChangePct float64 `json:"period_change_pct"`
}

// AnalyticsResponse is the full response for GET /v1/analytics.
//
// The last three fields are set only for “metric=estimated_cost“ and
// say what the cost leaves out (ARCHITECTURE.md, Cost estimation):
// “ModelsUnpriced“ lists the models of metered calls in the window that
// had neither a price nor a reported cost, “PartialEstimate“ is true
// when that list is non-empty, and “BillingModes“ lists every billing
// mode the window's calls used, so a surface can say that subscription
// usage is not counted.
type AnalyticsResponse struct {
	Metric          string            `json:"metric"`
	GroupBy         string            `json:"group_by"`
	Range           string            `json:"range"`
	Granularity     string            `json:"granularity"`
	Series          []AnalyticsSeries `json:"series"`
	Totals          AnalyticsTotals   `json:"totals"`
	PartialEstimate bool              `json:"partial_estimate,omitempty"`
	ModelsUnpriced  []string          `json:"models_unpriced,omitempty"`
	BillingModes    []string          `json:"billing_modes,omitempty"`
}

// dimensionSource describes how to project a group-by dimension. When
// “needsSessionJoin“ is true and the metric's base table is events,
// the generated query joins “sessions s“ to expose session-only
// columns (host, agent_type) or the unnested framework labels.
// “expr“ is the SQL fragment written into the SELECT list (may
// reference “s.“). “team“ maps onto “flavor“ because there is
// no team column yet.
//
// “fromExtras“ is appended verbatim to the FROM clause when non-
// empty. Used by “framework“ to add the per-backend unnest
// (queries.frameworkLabels) so each label in
// “sessions.context.frameworks“ (an entry's part before the “/“,
// once per session) becomes its own row, and sessions with no
// frameworks still appear under “'unknown'“ via COALESCE.
type dimensionSource struct {
	// exprEvents is the SQL expression for the dimension when the
	// metric's base table is events (with ``sessions s`` joined in
	// when needsSessionJoin).
	exprEvents string
	// exprSessions is the SQL expression when the base table is
	// sessions (no join).
	exprSessions string
	// needsSessionJoin indicates an events-based metric requires a
	// join on ``sessions`` to reach this column.
	needsSessionJoin bool
	// fromExtras is an optional FROM-clause fragment appended after
	// the base table (and the sessions join, if any) without any
	// leading ``,`` or ``AND``. Empty for all dimensions except
	// ``framework``.
	fromExtras string
}

// AnalyticsDimensions lists the group_by values QueryAnalytics accepts
// (CLAUDE.md rule 25), in a stable order.
var AnalyticsDimensions = []string{
	"flavor", "model", "framework", "host", "agent_type", "team", "provider",
	"agent_role", "parent_session_id",
}

// dimensions maps group_by param values to their SQL projection for
// this store's dialect. The provider entry uses the shared
// ProviderCaseSQL from pricing.go so the mapping stays in one place;
// model / flavor columns live on both tables.
//
// The framework dimension groups by the label before the "/" of every
// entry of sessions.context.frameworks, versioned
// ("langchain/0.1.12") or bare ("langchain"), so one framework is one
// series whatever its version and whichever way it was detected; each
// label counts once per session, and a session with an empty or
// missing array still produces one NULL row that COALESCEs to
// 'unknown' instead of being dropped. A session tagged
// ["crewai","langchain"] legitimately counts once under each
// framework -- totals across frameworks can therefore exceed distinct
// sessions, which is the honest answer for a multi-valued dimension.
func (s *Store) dimensions() map[string]dimensionSource {
	fw := s.q.frameworkLabelExpr()
	return map[string]dimensionSource{
		"flavor": {exprEvents: "e.flavor", exprSessions: "s.flavor"},
		"model":  {exprEvents: "e.model", exprSessions: "s.model"},
		"framework": {
			exprEvents:       fw,
			exprSessions:     fw,
			needsSessionJoin: true,
			fromExtras:       s.q.frameworkLabels(),
		},
		"host":       {exprEvents: "s.host", exprSessions: "s.host", needsSessionJoin: true},
		"agent_type": {exprEvents: "s.agent_type", exprSessions: "s.agent_type", needsSessionJoin: true},
		// team maps to flavor until a real team field lands.
		"team":     {exprEvents: "e.flavor", exprSessions: "s.flavor"},
		"provider": {exprEvents: eventProviderSQL, exprSessions: providerCase("s.model")},
		// Sub-agent observability dimensions. Both bake their
		// COALESCE-to-(root) into the expression so the outer
		// ``COALESCE(<dim>, 'unknown')`` in the query builder never
		// overrides the (root) label. Standardising on (root) for these
		// two dims matches the design spec (ARCHITECTURE.md analytics
		// section + CLAUDE.md Rule 25) where
		// "no parent" / "no role" is a meaningful bucket label, not
		// the unknown-data fallback that ``unknown`` implies for the
		// other dimensions.
		//
		// agent_role: framework-supplied role string (CrewAI Agent.role,
		// LangGraph node name, Claude Code Task agent_type). NULL on
		// root sessions and direct-SDK sessions.
		"agent_role": {
			exprEvents:       "COALESCE(s.agent_role, '(root)')",
			exprSessions:     "COALESCE(s.agent_role, '(root)')",
			needsSessionJoin: true,
		},
		// parent_session_id: parent session UUID, NULL on root + direct-
		// SDK sessions, rendered as text.
		"parent_session_id": {
			exprEvents:       "COALESCE(CAST(s.parent_session_id AS TEXT), '(root)')",
			exprSessions:     "COALESCE(CAST(s.parent_session_id AS TEXT), '(root)')",
			needsSessionJoin: true,
		},
	}
}

// providerCase returns the canonical provider mapping as a SQL CASE
// expression over the given model column (e.g. e.model or s.model).
// Mirrors pricing.ProviderCaseSQL but parameterised on the model
// reference so the same logic works whether the base query is on
// events or sessions.
func providerCase(modelCol string) string {
	return strings.ReplaceAll(ProviderCaseSQL, "{id}", "regexp_replace("+modelCol+", '^ft:', '')")
}

// eventProviderSQL is an event's vendor: the provider the client or the
// worker stamped, else the model-prefix rule.
var eventProviderSQL = "COALESCE(e.provider, " + providerCase("e.model") + ")"

// metricSpec describes how a single metric is aggregated.
type metricSpec struct {
	// baseTable is the primary FROM table (events or sessions).
	baseTable string
	// alias is the alias used for baseTable in the generated SQL.
	// Always "e" for events, "s" for sessions; dimensions reference
	// these.
	alias string
	// agg is the SQL aggregate expression.
	agg string
	// fromExtras is a FROM-clause fragment the aggregate needs (the
	// price lookup for estimated_cost), appended after every join, and
	// cte the common table expression that fragment reads, if any.
	fromExtras string
	cte        string
	// timeCol is the column used for the time-bucket and window
	// filter, qualified by alias.
	timeCol string
	// whereClause is a pre-existing WHERE fragment appended with AND.
	// Empty for metrics with no extra filter.
	whereClause string
	// additive says that the values of a window's buckets add up to the
	// aggregate over the whole window, so the window before the chart's,
	// of which only the total is needed, is read without grouping it. An
	// average, a percentile and a distinct count are not: their total is
	// the sum of the bucket values.
	additive bool
}

// subagentMetricNames is the set of sub-agent metrics that operate over
// the parent / child relationship rather than over a single events
// or sessions column. They share a query shape distinct from the
// dynamic-SQL builder used for “tokens“ / “sessions“ / ... —
// the recursive CTE for token sums and the correlated subqueries
// for child_count + first-child latency don't slot into the
// per-bucket aggregate the existing builder produces. “QueryAnalytics“
// dispatches to “querySubagentAnalytics“ when the requested
// metric is in this set.
//
// See the ARCHITECTURE.md analytics endpoint section for the metric
// definitions and the known-performance-characteristic note on the
// recursive CTE.
var subagentMetricNames = map[string]bool{
	"parent_token_sum":                 true,
	"child_token_sum":                  true,
	"child_count":                      true,
	"parent_to_first_child_latency_ms": true,
}

// AnalyticsMetrics lists every metric QueryAnalytics accepts (CLAUDE.md
// rule 26), in a stable order.
var AnalyticsMetrics = []string{
	"tokens", "sessions", "latency_avg", "latency_p50", "latency_p95",
	"policy_events", "estimated_cost",
	"parent_token_sum", "child_token_sum", "child_count", "parent_to_first_child_latency_ms",
}

// IsSubagentMetric reports whether the given metric name is in the
// sub-agent set. Exported so handlers can validate the metric
// against the union of the standard metrics map and this set
// without duplicating the membership check.
func IsSubagentMetric(metric string) bool {
	return subagentMetricNames[metric]
}

// tokenEventFilter restricts a query to the events the tokens metric and
// the per-agent summary's tokens count: the same billed events estimated
// cost prices (billedEventFilter).
const tokenEventFilter = billedEventFilter

// metricSpecs returns the specification for the requested metric.
// “estimated_cost“ is computed from the pricing table; see
// pricing.go.
func (s *Store) metricSpecs() map[string]metricSpec {
	d := s.d
	return map[string]metricSpec{
		"tokens": {
			baseTable: "events", alias: "e",
			agg:         "COALESCE(SUM(e.tokens_total), 0)",
			timeCol:     "e.occurred_at",
			whereClause: tokenEventFilter,
			additive:    true,
		},
		"sessions": {
			baseTable: "sessions", alias: "s",
			agg:     "COUNT(DISTINCT s.session_id)",
			timeCol: "s.started_at",
		},
		"latency_avg": {
			baseTable: "events", alias: "e",
			agg:         "COALESCE(AVG(e.latency_ms), 0)",
			timeCol:     "e.occurred_at",
			whereClause: "e.event_type = 'post_call'",
		},
		"latency_p50": {
			baseTable: "events", alias: "e",
			// The percentile is NULL when the bucket is empty, so
			// COALESCE to 0 for a clean zero series in charts.
			agg:         "COALESCE(" + d.Percentile("0.5", "e.latency_ms") + ", 0)",
			timeCol:     "e.occurred_at",
			whereClause: "e.event_type = 'post_call'",
		},
		"latency_p95": {
			baseTable: "events", alias: "e",
			agg:         "COALESCE(" + d.Percentile("0.95", "e.latency_ms") + ", 0)",
			timeCol:     "e.occurred_at",
			whereClause: "e.event_type = 'post_call'",
		},
		"policy_events": {
			baseTable: "events", alias: "e",
			agg:         "COUNT(*)",
			timeCol:     "e.occurred_at",
			whereClause: "e.event_type IN ('policy_warn', 'policy_block', 'policy_degrade')",
			additive:    true,
		},
		"estimated_cost": {
			baseTable: "events", alias: "e",
			agg:         s.costAggregateSQL(),
			fromExtras:  s.q.priceJoin(),
			cte:         s.q.priceCTE(),
			timeCol:     "e.occurred_at",
			whereClause: costEventFilter,
			additive:    true,
		},
	}
}

// appendBreakdownPoint folds a (bucket, subDim, value) row into a
// series whose Data points carry per-secondary-axis breakdowns.
// Rows arrive ORDER BY dimension, bucket, sub_dimension so the
// last-data-point lookup is O(1): when the most recent point matches
// the bucket, we extend its Breakdown; otherwise we start a new
// point and seed Value as the running row total.
//
// Maintains the invariant that DataPoint.Value == sum of every
// Breakdown[].Value within the same point. A chart can therefore
// render either the stacked breakdown or a flat-Value line off the
// same payload without re-summing client-side.
func appendBreakdownPoint(
	series *AnalyticsSeries,
	bucket time.Time,
	layout string,
	subDim string,
	value float64,
) {
	dateStr := bucket.Format(layout)
	if n := len(series.Data); n > 0 && series.Data[n-1].Date == dateStr {
		// Same primary × bucket → append to the existing point.
		series.Data[n-1].Breakdown = append(
			series.Data[n-1].Breakdown,
			BreakdownBucket{Key: subDim, Value: value},
		)
		series.Data[n-1].Value += value
		return
	}
	series.Data = append(series.Data, DataPoint{
		Date:      dateStr,
		Value:     value,
		Breakdown: []BreakdownBucket{{Key: subDim, Value: value}},
	})
}

// groupByWireValue mirrors the request param as written by the
// caller. Single-dim queries echo back “params.GroupBy“ exactly;
// two-dim queries return “primary,secondary“ so a client can
// re-construct the request from the response without an additional
// round trip. Mirrors the parsing convention in the analytics
// handler.
func groupByWireValue(params AnalyticsParams) string {
	if params.GroupBySecondary == "" {
		return params.GroupBy
	}
	return params.GroupBy + "," + params.GroupBySecondary
}

// timeRange calculates the start and end times for a range string.
func timeRange(rangeStr string, from, to time.Time) (time.Time, time.Time) {
	now := time.Now().UTC()
	switch rangeStr {
	case "today":
		start := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC)
		return start, now
	case "7d":
		return now.AddDate(0, 0, -7), now
	case "30d":
		return now.AddDate(0, 0, -30), now
	case "90d":
		return now.AddDate(0, 0, -90), now
	case "custom":
		return from, to
	default:
		return now.AddDate(0, 0, -30), now
	}
}

// Bucket label layouts: the calendar date for day and week buckets,
// the UTC hour for hour buckets (DataPoint.Date).
const (
	dayLabel  = "2006-01-02"
	hourLabel = "2006-01-02T15:00Z"
)

// bucketSQL is the time-bucket expression of a series and the layout
// its label takes: timeCol truncated to the granularity, taken as a
// UTC date (DateOf) for day and week so the buckets of both engines
// are the same calendar days whatever the session time zone, and as
// the truncated timestamp for hour.
func (s *Store) bucketSQL(granularity, timeCol string) (expr, layout string, err error) {
	unit, ok := truncUnit(granularity)
	if !ok || unit == storage.TruncMonth {
		return "", "", fmt.Errorf("invalid granularity: %s", granularity)
	}
	if unit == storage.TruncHour {
		return s.d.DateTrunc(unit, timeCol), hourLabel, nil
	}
	return s.d.DateOf(s.d.DateTrunc(unit, timeCol)), dayLabel, nil
}

// seriesRow is one row of a series query, scanned on either shape.
type seriesRow struct {
	dim, subDim string
	bucket      time.Time
	value       float64
}

// scanSeriesRows walks a series query's rows into fn, with the
// two-key or three-key shape. The bucket comes back as a date or
// timestamptz on Postgres and as text on SQLite; storage.Time reads
// every shape.
func scanSeriesRows(rows interface {
	Next() bool
	Scan(dest ...any) error
	Err() error
}, hasSecondary bool, fn func(seriesRow)) error {
	for rows.Next() {
		var r seriesRow
		var bucket storage.Time
		var err error
		if hasSecondary {
			err = rows.Scan(&r.dim, &r.subDim, &bucket, &r.value)
		} else {
			err = rows.Scan(&r.dim, &bucket, &r.value)
		}
		if err != nil {
			return err
		}
		r.bucket = bucket.Time.UTC()
		fn(r)
	}
	return rows.Err()
}

// seriesFold folds a series query's rows, which arrive ordered by
// dimension, bucket and sub-dimension, into the response series, in
// first-seen dimension order, labelling buckets with layout.
type seriesFold struct {
	hasSecondary bool
	layout       string
	series       map[string]*AnalyticsSeries
	order        []string
	total        float64
}

func newSeriesFold(hasSecondary bool, layout string) *seriesFold {
	return &seriesFold{hasSecondary: hasSecondary, layout: layout, series: map[string]*AnalyticsSeries{}}
}

func (f *seriesFold) add(r seriesRow) {
	series, exists := f.series[r.dim]
	if !exists {
		series = &AnalyticsSeries{Dimension: r.dim}
		f.series[r.dim] = series
		f.order = append(f.order, r.dim)
	}
	if f.hasSecondary {
		appendBreakdownPoint(series, r.bucket, f.layout, r.subDim, r.value)
	} else {
		series.Data = append(series.Data, DataPoint{
			Date:  r.bucket.Format(f.layout),
			Value: r.value,
		})
	}
	series.Total += r.value
	f.total += r.value
}

// result returns the series and the grand total.
func (f *seriesFold) result() ([]AnalyticsSeries, float64) {
	series := make([]AnalyticsSeries, 0, len(f.order))
	for _, d := range f.order {
		series = append(series, *f.series[d])
	}
	return series, f.total
}

// foldSeries runs a series query and folds its rows into the response
// series, and returns the grand total.
func (s *Store) foldSeries(ctx context.Context, query string, args []any, hasSecondary bool, layout string) ([]AnalyticsSeries, float64, error) {
	rows, err := s.reader().QueryContext(ctx, query, args...)
	if err != nil {
		return nil, 0, err
	}
	defer func() { _ = rows.Close() }()
	fold := newSeriesFold(hasSecondary, layout)
	if err := scanSeriesRows(rows, hasSecondary, fold.add); err != nil {
		return nil, 0, err
	}
	series, total := fold.result()
	return series, total, nil
}

// QueryAnalytics runs the analytics query and returns the full response.
func (s *Store) QueryAnalytics(ctx context.Context, params AnalyticsParams) (*AnalyticsResponse, error) {
	dimensions := s.dimensions()
	dim, ok := dimensions[params.GroupBy]
	if !ok {
		return nil, fmt.Errorf("invalid group_by: %s", params.GroupBy)
	}
	// Optional secondary dimension. Validated against
	// the same locked vocabulary as the primary dim so the two-dim
	// path inherits the dimension whitelist without duplication.
	var secDim dimensionSource
	hasSecondary := params.GroupBySecondary != ""
	if hasSecondary {
		var ok2 bool
		secDim, ok2 = dimensions[params.GroupBySecondary]
		if !ok2 {
			return nil, fmt.Errorf("invalid group_by secondary: %s", params.GroupBySecondary)
		}
		// Reject secondary == primary — two identical axes would
		// produce one bucket per primary key (the secondary collapses
		// to itself) which is meaningless and almost certainly a
		// caller bug. Better to surface the error than silently
		// return a flat single-axis chart with extra payload weight.
		if params.GroupBySecondary == params.GroupBy {
			return nil, fmt.Errorf(
				"group_by primary and secondary must differ; both = %s",
				params.GroupBy)
		}
	}
	// Sub-agent metrics dispatch to a dedicated query path
	// because their shape (recursive CTE for parent_token_sum /
	// child_token_sum, correlated subqueries for child_count and
	// parent_to_first_child_latency_ms) doesn't fit the standard
	// per-bucket aggregate builder below.
	if subagentMetricNames[params.Metric] {
		return s.querySubagentAnalytics(ctx, params, dim, secDim, hasSecondary)
	}
	specs := s.metricSpecs()
	spec, ok := specs[params.Metric]
	if !ok {
		return nil, fmt.Errorf("invalid metric: %s", params.Metric)
	}
	bucket, layout, err := s.bucketSQL(params.Granularity, spec.timeCol)
	if err != nil {
		return nil, err
	}

	start, end := timeRange(params.Range, params.From, params.To)
	prevStart := start.Add(-(end.Sub(start)))

	// Pick the dimension expression for the metric's base table and
	// decide whether we need to join sessions in.
	var dimExpr string
	needsJoin := false
	if spec.baseTable == "events" {
		dimExpr = dim.exprEvents
		needsJoin = dim.needsSessionJoin
	} else {
		dimExpr = dim.exprSessions
	}

	fromClause := fmt.Sprintf("%s %s", spec.baseTable, spec.alias)
	if needsJoin {
		fromClause = "events e JOIN sessions s ON e.session_id = s.session_id"
	}

	// Filters. All filter columns (flavor, model, agent_type) live on
	// events for event-based metrics (flavor/model are on events
	// directly) except agent_type which needs the join we might have
	// already added. For consistency, use session-side columns when
	// joined so the filter matches the dimension source.
	filterArgs := []any{start, end}
	argIdx := 3
	var filterSQL string

	if params.FilterFlavor != "" {
		filterSQL += fmt.Sprintf(" AND %s.flavor = $%d", spec.alias, argIdx)
		filterArgs = append(filterArgs, params.FilterFlavor)
		argIdx++
	}
	if params.FilterModel != "" {
		filterSQL += fmt.Sprintf(" AND %s.model = $%d", spec.alias, argIdx)
		filterArgs = append(filterArgs, params.FilterModel)
		argIdx++
	}
	if params.FilterAgentType != "" {
		// agent_type is on sessions; if we don't already have the
		// join, add it specifically for this filter.
		if spec.baseTable == "events" && !needsJoin {
			fromClause = "events e JOIN sessions s ON e.session_id = s.session_id"
			needsJoin = true
		}
		aliasForFilter := "s"
		if spec.baseTable == "sessions" {
			aliasForFilter = spec.alias
		}
		filterSQL += fmt.Sprintf(" AND %s.agent_type = $%d", aliasForFilter, argIdx)
		filterArgs = append(filterArgs, params.FilterAgentType)
		argIdx++
	}
	if params.FilterAgentID != "" {
		// agent_id lives on sessions; same join-on-demand pattern as
		// FilterAgentType so event-based metrics can still narrow to
		// one agent. The id is normalised to the canonical spelling
		// both backends store (the handler has already validated its
		// shape).
		if spec.baseTable == "events" && !needsJoin {
			fromClause = "events e JOIN sessions s ON e.session_id = s.session_id"
			needsJoin = true
		}
		aliasForFilter := "s"
		if spec.baseTable == "sessions" {
			aliasForFilter = spec.alias
		}
		filterSQL += fmt.Sprintf(" AND %s.agent_id = $%d", aliasForFilter, argIdx)
		filterArgs = append(filterArgs, uuidArg(params.FilterAgentID))
		argIdx++
	}

	// Append per-dimension FROM-clause extras (the framework unnest)
	// after any sessions JOIN has been materialised above.
	// fromExtras is a bare SQL fragment (whitespace-separated, no
	// leading comma or AND) so it can be appended unchanged.
	if dim.fromExtras != "" {
		fromClause = fromClause + " " + dim.fromExtras
	}
	if params.FilterProvider != "" {
		// provider is a derived expression, not a column, so we filter
		// on the CASE directly using the same model column the
		// dimension uses.
		providerExpr := eventProviderSQL
		if spec.baseTable == "sessions" {
			providerExpr = providerCase("s.model")
		}
		filterSQL += fmt.Sprintf(" AND (%s) = $%d", providerExpr, argIdx)
		filterArgs = append(filterArgs, params.FilterProvider)
		argIdx++
	}

	// Sub-agent observability filters. All three reference
	// sessions columns (parent_session_id, sessions self-join for
	// has_sub_agents); ensure the sessions join is present when the
	// metric's base table is events. The "s" alias is the join's,
	// matching the agent_type filter convention above.
	subagentFiltersActive := params.FilterParentSessionID != "" ||
		params.FilterHasSubAgents || params.FilterIsSubAgent
	if subagentFiltersActive && spec.baseTable == "events" && !needsJoin {
		fromClause = "events e JOIN sessions s ON e.session_id = s.session_id"
		needsJoin = true
	}
	subagentAlias := "s"
	if spec.baseTable == "sessions" {
		subagentAlias = spec.alias
	}
	if params.FilterParentSessionID != "" {
		filterSQL += fmt.Sprintf(
			" AND %s.parent_session_id = $%d", subagentAlias, argIdx)
		filterArgs = append(filterArgs, uuidArg(params.FilterParentSessionID))
		// No argIdx++ here — the IS NOT NULL / EXISTS branches below
		// don't bind a positional parameter. Adding a future filter
		// that does bind requires re-introducing the increment in
		// the same edit.
	}
	// TOPOLOGY composition. When both filters are set, OR them so
	// the pair reads as "any sub-agent relationship". Single-flag paths
	// preserved exactly. See sessions.go for the same logic on the
	// list endpoint.
	switch {
	case params.FilterIsSubAgent && params.FilterHasSubAgents:
		filterSQL += fmt.Sprintf(
			" AND (%s.parent_session_id IS NOT NULL OR "+
				"EXISTS (SELECT 1 FROM sessions child "+
				"WHERE child.parent_session_id = %s.session_id))",
			subagentAlias, subagentAlias)
	case params.FilterIsSubAgent:
		// Hits the partial index sessions_parent_session_id_idx.
		filterSQL += fmt.Sprintf(
			" AND %s.parent_session_id IS NOT NULL", subagentAlias)
	case params.FilterHasSubAgents:
		filterSQL += fmt.Sprintf(
			" AND EXISTS (SELECT 1 FROM sessions child "+
				"WHERE child.parent_session_id = %s.session_id)",
			subagentAlias)
	}

	whereAnd := ""
	if spec.whereClause != "" {
		whereAnd = spec.whereClause + " AND "
	}

	// Resolve the secondary dim's expression. The secondary axis
	// always picks from the same alias set as the primary because
	// both end up in the same SELECT list; the join requirements
	// already accumulated above (needsSessionJoin or
	// subagentFiltersActive) cover the case where the secondary
	// needs the sessions join even when the primary doesn't.
	var secDimExpr string
	if hasSecondary {
		if spec.baseTable == "events" {
			secDimExpr = secDim.exprEvents
			if secDim.needsSessionJoin && !needsJoin && !subagentFiltersActive {
				fromClause = "events e JOIN sessions s ON e.session_id = s.session_id"
			}
		} else {
			secDimExpr = secDim.exprSessions
		}
		// The secondary's FROM-clause extras (the framework unnest),
		// unless the primary already added the same fragment.
		// Without them a framework secondary axis projects an alias no
		// FROM item defines.
		if secDim.fromExtras != "" && secDim.fromExtras != dim.fromExtras {
			fromClause = fromClause + " " + secDim.fromExtras
		}
	}

	// Main series query. Time bucket rounds down to the chosen
	// granularity (day default). COALESCE(dim, 'unknown') keeps null
	// model / framework values from collapsing into a single empty
	// dimension label.
	//
	// Two-dim shape: when ``hasSecondary``, the SELECT
	// projects three keys (primary, secondary, bucket) and the GROUP
	// BY follows. Single-dim queries take the original two-key
	// shape. The fold loop walks the rows once and dispatches
	// on row arity so the standard / two-dim paths share scan
	// machinery rather than duplicating the cursor management.
	//
	if spec.fromExtras != "" {
		fromClause = fromClause + " " + spec.fromExtras
	}
	//nolint:gosec // dimExpr / secDimExpr from the validated
	// whitelist; spec strings come from the metricSpecs map;
	// params.Granularity is validated by the handler and bucketSQL.
	var seriesSQL string
	isCost := params.Metric == "estimated_cost"
	// The coverage of a cost chart describes the whole window, whatever
	// the chart's filters (ARCHITECTURE.md, Cost estimation), so a
	// filtered chart may name a model or mode outside its filter. The
	// series query reads the whole window only when there is no filter.
	filtered := filterSQL != ""
	switch {
	case isCost:
		var sub string
		if hasSecondary {
			sub = "COALESCE(" + secDimExpr + ", 'unknown')"
		}
		seriesSQL = s.costSeriesSQL("COALESCE("+dimExpr+", 'unknown')", sub, bucket, fromClause,
			fmt.Sprintf("%s%s >= $1 AND %s < $2 %s", whereAnd, spec.timeCol, spec.timeCol, filterSQL), !filtered)
	case hasSecondary:
		seriesSQL = fmt.Sprintf(`
			SELECT COALESCE(%s, 'unknown') AS dimension,
			       COALESCE(%s, 'unknown') AS sub_dimension,
			       %s AS bucket,
			       %s AS value
			FROM %s
			WHERE %s%s >= $1 AND %s < $2 %s
			GROUP BY dimension, sub_dimension, bucket
			ORDER BY dimension, bucket, sub_dimension
		`, dimExpr, secDimExpr, bucket,
			spec.agg, fromClause, whereAnd, spec.timeCol,
			spec.timeCol, filterSQL)
	default:
		seriesSQL = fmt.Sprintf(`
			SELECT COALESCE(%s, 'unknown') AS dimension,
			       %s AS bucket,
			       %s AS value
			FROM %s
			WHERE %s%s >= $1 AND %s < $2 %s
			GROUP BY dimension, bucket
			ORDER BY dimension, bucket
		`, dimExpr, bucket, spec.agg, fromClause,
			whereAnd, spec.timeCol, spec.timeCol, filterSQL)
	}

	var series []AnalyticsSeries
	var grandTotal float64
	var coverage CostCoverage
	if isCost {
		series, grandTotal, coverage, err = s.costSeries(ctx, seriesSQL, filterArgs, hasSecondary, layout)
	} else {
		series, grandTotal, err = s.foldSeries(ctx, seriesSQL, filterArgs, hasSecondary, layout)
	}
	if err != nil {
		return nil, fmt.Errorf("analytics query: %w", err)
	}

	// Previous-period grand total for period_change_pct, over the window
	// immediately before this one. An additive metric needs one
	// aggregate over the same rows (the same joins, so an event counts
	// once per framework there too); any other runs the series query
	// again and sums its values per dimension and bucket exactly like
	// grand_total, so the two numbers are comparable.
	prevArgs := append([]any{prevStart, start}, filterArgs[2:]...)
	var prevTotal float64
	if spec.additive {
		totalSQL := withCTEs(fmt.Sprintf("SELECT %s FROM %s WHERE %s%s >= $1 AND %s < $2 %s",
			spec.agg, fromClause, whereAnd, spec.timeCol, spec.timeCol, filterSQL), spec.cte)
		err = s.reader().QueryRowContext(ctx, totalSQL, prevArgs...).Scan(&prevTotal)
	} else {
		prevTotal, err = s.sumSeriesValues(ctx, seriesSQL, prevArgs, hasSecondary)
	}
	if err != nil {
		slog.Warn("analytics previous-period total query failed; reporting 0% change", "err", err)
		prevTotal = 0
	}

	var changePct float64
	if prevTotal > 0 {
		changePct = ((grandTotal - prevTotal) / prevTotal) * 100
	}

	resp := &AnalyticsResponse{
		Metric:      params.Metric,
		GroupBy:     groupByWireValue(params),
		Range:       params.Range,
		Granularity: params.Granularity,
		Series:      series,
		Totals: AnalyticsTotals{
			GrandTotal:      grandTotal,
			PeriodChangePct: changePct,
		},
	}

	// For estimated_cost, say what the number leaves out: the models
	// of metered calls with no price, and the billing modes in use.
	if isCost {
		if filtered {
			window, err := s.costCoverage(ctx, start, end, "''", "", "")
			if err != nil {
				return nil, err
			}
			coverage = window[""]
		}
		resp.ModelsUnpriced = coverage.ModelsUnpriced
		resp.PartialEstimate = len(coverage.ModelsUnpriced) > 0
		resp.BillingModes = coverage.BillingModes
	}

	return resp, nil
}

// =====================================================================
// Sub-agent-aware analytics
// =====================================================================
//
// The four sub-agent metrics — parent_token_sum, child_token_sum,
// child_count, parent_to_first_child_latency_ms — operate over the
// parent / child relationship rather than over a single events or
// sessions column. Their query shape can't slot into the standard
// per-bucket aggregate builder above:
//
//   * parent_token_sum and child_token_sum need a recursive walk of
//     the parent_session_id tree to roll up tokens across a parent's
//     entire descendant set.
//   * child_count needs a per-parent COUNT(children) — a correlated
//     subquery, not a base-table aggregate.
//   * parent_to_first_child_latency_ms needs MIN(child.started_at)
//     per parent, then a difference against parent.started_at.
//
// This function builds a single CTE chain that materialises a
// per-session metric column then aggregates by time bucket and
// dimension. Filters and dimensions reuse the same SessionsParams
// vocabulary as the standard path (so caller code is uniform), but
// the SQL is bespoke per the metric's shape.
//
// Known performance characteristic: the recursive CTE for
// parent_token_sum / child_token_sum walks the descendant set per
// session; cost grows with descendant fan-out. At 100k+ session
// scales this is the path that benefits from a denorm rollup
// column or a materialised view — deferred per the design doc's
// "ship the correct query, optimise when production load shows
// the ceiling" note. The standard analytics path stays
// recursive-CTE-free.

const subagentRecursiveCTE = `
	WITH RECURSIVE descendants AS (
		-- Anchor: every session is the root of its own subtree.
		SELECT
			session_id AS root_id,
			session_id,
			COALESCE(tokens_used, 0) AS tokens_used
		FROM sessions
		UNION ALL
		-- Recursive step: walk parent_session_id downward. Hits the
		-- partial index sessions_parent_session_id_idx on each
		-- iteration so the per-parent walk is as cheap as the
		-- index allows.
		SELECT
			d.root_id,
			c.session_id,
			COALESCE(c.tokens_used, 0)
		FROM descendants d
		JOIN sessions c ON c.parent_session_id = d.session_id
	),
	subtree_tokens AS (
		SELECT
			root_id,
			SUM(tokens_used) AS total_tokens,
			SUM(CASE WHEN session_id = root_id THEN 0
			         ELSE tokens_used END) AS child_tokens
		FROM descendants
		GROUP BY root_id
	)
`

// sumSeriesValues runs a series-shaped query (the SELECT list used by
// the main and sub-agent series queries) over an alternate window and
// returns the sum of its per-bucket values. The previous-period total
// of a metric that is not additive (metricSpec) is computed this way so
// it has the same shape as grand_total: a single whole-window AVG or
// percentile is not comparable to a sum of per-bucket values.
func (s *Store) sumSeriesValues(
	ctx context.Context, query string, args []any, hasSecondary bool,
) (float64, error) {
	rows, err := s.reader().QueryContext(ctx, query, args...)
	if err != nil {
		return 0, err
	}
	defer func() { _ = rows.Close() }()
	var total float64
	err = scanSeriesRows(rows, hasSecondary, func(r seriesRow) { total += r.value })
	return total, err
}

// parentSessionDimension is the group_by value whose series are parent
// sessions.
const parentSessionDimension = "parent_session_id"

// firstChildSQL is true for a session s that its parent started first;
// of siblings that started in the same millisecond, for the one with the
// lowest id, so a parent has exactly one. The siblings are ranked once
// for the whole query, not once per session, so a parent with thousands
// of sub-agents costs no more than as many small ones.
const firstChildSQL = `s.session_id IN (SELECT ranked.session_id FROM (
			SELECT session_id, ROW_NUMBER() OVER (
				PARTITION BY parent_session_id ORDER BY started_at, session_id) AS place
			FROM sessions WHERE parent_session_id IS NOT NULL) ranked
		WHERE ranked.place = 1)`

// subagentMetricUnderParentExpr is subagentMetricExpr for a query with
// parent_session_id on one of its axes. A session s that has a parent is
// then in its parent's series, so its row is what s adds to the metric
// of that parent, not the metric of s as a parent. A session without a
// parent is in the (root) series and keeps the metric of its own.
func (s *Store) subagentMetricUnderParentExpr(metric string) (selectExpr, aggregate, whereExtra string) {
	ownExpr, aggregate, ownWhere := s.subagentMetricExpr(metric)
	var share string
	switch metric {
	case "child_token_sum":
		// Per-row: s and everything below it are the parent's
		// descendants.
		share = "COALESCE(st.total_tokens, 0)"
	case "child_count":
		share = "1"
	case "parent_to_first_child_latency_ms":
		// Per-row: ms from the parent's start to the start of s, for the
		// parent's first child only, so a parent has one value.
		share = s.d.SecondsBetween("s.started_at", `(SELECT p.started_at FROM sessions p
		          WHERE p.session_id = s.parent_session_id)`) + " * 1000"
		whereExtra = " AND ((s.parent_session_id IS NULL" + ownWhere + ")" +
			" OR (s.parent_session_id IS NOT NULL AND " + firstChildSQL + "))"
	default:
		// parent_token_sum: the row's whole subtree already is what s
		// adds to its parent. The parent's own tokens are in no row of
		// its series; they count in the series the parent itself is in.
		return ownExpr, aggregate, ownWhere
	}
	return "CASE WHEN s.parent_session_id IS NULL THEN " + ownExpr + " ELSE " + share + " END", aggregate, whereExtra
}

// subagentMetricExpr returns the per-session SQL expression, the
// aggregate and an extra WHERE fragment (empty for most metrics) for
// the sub-agent metric of a session as a parent.
func (s *Store) subagentMetricExpr(metric string) (selectExpr, aggregate, whereExtra string) {
	switch metric {
	case "parent_token_sum":
		// Per-row: total tokens across this session's subtree.
		// Aggregate: SUM at bucket+dimension.
		return "COALESCE(st.total_tokens, 0)", "SUM", ""
	case "child_token_sum":
		// Per-row: tokens contributed by descendants only.
		// Aggregate: SUM.
		return "COALESCE(st.child_tokens, 0)", "SUM", ""
	case "child_count":
		// Per-row: direct-child count for this session. Correlated
		// subquery (no recursion needed for direct children).
		// Aggregate: SUM at bucket+dimension (total children
		// surfaced by parents in the bucket).
		return `(SELECT COUNT(*) FROM sessions c
		         WHERE c.parent_session_id = s.session_id)`, "SUM", ""
	case "parent_to_first_child_latency_ms":
		// Per-row: ms between this session's started_at and the
		// earliest direct-child started_at. The WHERE fragment keeps
		// only sessions that spawned at least one child, so the
		// average is "across parents that actually spawned someone"
		// and a bucket of childless sessions yields no row instead of
		// a NULL the scanner cannot read.
		return s.d.SecondsBetween(`(SELECT MIN(c.started_at) FROM sessions c
		          WHERE c.parent_session_id = s.session_id)`, "s.started_at") + " * 1000", "AVG",
			" AND EXISTS (SELECT 1 FROM sessions c WHERE c.parent_session_id = s.session_id)"
	}
	return "", "", ""
}

func (s *Store) querySubagentAnalytics(
	ctx context.Context,
	params AnalyticsParams,
	dim dimensionSource,
	secDim dimensionSource,
	hasSecondary bool,
) (*AnalyticsResponse, error) {
	metricExpr := s.subagentMetricExpr
	if params.GroupBy == parentSessionDimension || params.GroupBySecondary == parentSessionDimension {
		metricExpr = s.subagentMetricUnderParentExpr
	}
	selectExpr, aggregate, whereExtra := metricExpr(params.Metric)
	if selectExpr == "" {
		return nil, fmt.Errorf("invalid sub-agent metric: %s", params.Metric)
	}
	bucket, layout, err := s.bucketSQL(params.Granularity, "s.started_at")
	if err != nil {
		return nil, err
	}

	start, end := timeRange(params.Range, params.From, params.To)
	prevStart := start.Add(-(end.Sub(start)))

	// Sub-agent metrics are session-scoped; the dimension always
	// resolves to the sessions-side expression even if the dim was
	// originally events-flavored. The standard path branches on
	// spec.baseTable; here every metric is sessions-rooted.
	dimExpr := dim.exprSessions
	var secDimExpr string
	if hasSecondary {
		secDimExpr = secDim.exprSessions
	}

	// Filter chain. Sub-agent metrics share the same filter
	// vocabulary as the standard path. parent_session_id /
	// has_sub_agents / is_sub_agent already reference
	// sessions columns and apply directly.
	filterArgs := []any{start, end}
	argIdx := 3
	var filterSQL string

	if params.FilterFlavor != "" {
		filterSQL += fmt.Sprintf(" AND s.flavor = $%d", argIdx)
		filterArgs = append(filterArgs, params.FilterFlavor)
		argIdx++
	}
	if params.FilterModel != "" {
		filterSQL += fmt.Sprintf(" AND s.model = $%d", argIdx)
		filterArgs = append(filterArgs, params.FilterModel)
		argIdx++
	}
	if params.FilterAgentType != "" {
		filterSQL += fmt.Sprintf(" AND s.agent_type = $%d", argIdx)
		filterArgs = append(filterArgs, params.FilterAgentType)
		argIdx++
	}
	if params.FilterAgentID != "" {
		filterSQL += fmt.Sprintf(" AND s.agent_id = $%d", argIdx)
		filterArgs = append(filterArgs, uuidArg(params.FilterAgentID))
		argIdx++
	}
	if params.FilterProvider != "" {
		filterSQL += fmt.Sprintf(" AND (%s) = $%d",
			providerCase("s.model"), argIdx)
		filterArgs = append(filterArgs, params.FilterProvider)
		argIdx++
	}
	if params.FilterParentSessionID != "" {
		filterSQL += fmt.Sprintf(" AND s.parent_session_id = $%d", argIdx)
		filterArgs = append(filterArgs, uuidArg(params.FilterParentSessionID))
		// No argIdx++ here — see comment in QueryAnalytics' main
		// dispatch path for the same chain.
	}
	// TOPOLOGY composition — same OR-when-both rule as the
	// standard analytics + sessions list paths.
	switch {
	case params.FilterIsSubAgent && params.FilterHasSubAgents:
		filterSQL += " AND (s.parent_session_id IS NOT NULL OR " +
			"EXISTS (SELECT 1 FROM sessions child " +
			"WHERE child.parent_session_id = s.session_id))"
	case params.FilterIsSubAgent:
		filterSQL += " AND s.parent_session_id IS NOT NULL"
	case params.FilterHasSubAgents:
		filterSQL += " AND EXISTS (SELECT 1 FROM sessions child " +
			"WHERE child.parent_session_id = s.session_id)"
	}

	// LEFT JOIN subtree_tokens for the two recursive metrics; the
	// child_count and latency metrics ignore it (their per-row
	// expressions are correlated subqueries against sessions
	// directly).
	//
	// The two-dim shape folds a secondary dimension into
	// the GROUP BY exactly like the standard path — see
	// QueryAnalytics for the matching shape. In the canonical pair
	// ``parent_session_id × agent_role`` a sub-agent's row is in its
	// parent's series under its own role; ``filter_is_sub_agent=true``
	// leaves out the (root) series of the sessions without a parent.
	filterSQL += whereExtra

	// The framework dimension projects the label of the per-backend
	// unnest of sessions.context.frameworks; that join has to be in
	// the FROM clause here just as it is on the standard path.
	fromClause := "sessions s LEFT JOIN subtree_tokens st ON st.root_id = s.session_id"
	if dim.fromExtras != "" {
		fromClause += " " + dim.fromExtras
	}
	if hasSecondary && secDim.fromExtras != "" && secDim.fromExtras != dim.fromExtras {
		fromClause += " " + secDim.fromExtras
	}

	//nolint:gosec // dimExpr / selectExpr / aggregate / fromClause from
	// validated whitelists; granularity validated by the handler.
	var seriesSQL string
	if hasSecondary {
		seriesSQL = subagentRecursiveCTE + fmt.Sprintf(`
			SELECT
				COALESCE(%s, 'unknown') AS dimension,
				COALESCE(%s, 'unknown') AS sub_dimension,
				%s AS bucket,
				COALESCE(%s(%s), 0) AS value
			FROM %s
			WHERE s.started_at >= $1 AND s.started_at < $2 %s
			GROUP BY dimension, sub_dimension, bucket
			ORDER BY dimension, bucket, sub_dimension
		`, dimExpr, secDimExpr, bucket, aggregate,
			selectExpr, fromClause, filterSQL)
	} else {
		seriesSQL = subagentRecursiveCTE + fmt.Sprintf(`
			SELECT
				COALESCE(%s, 'unknown') AS dimension,
				%s AS bucket,
				COALESCE(%s(%s), 0) AS value
			FROM %s
			WHERE s.started_at >= $1 AND s.started_at < $2 %s
			GROUP BY dimension, bucket
			ORDER BY dimension, bucket
		`, dimExpr, bucket, aggregate, selectExpr, fromClause, filterSQL)
	}

	series, grandTotal, err := s.foldSeries(ctx, seriesSQL, filterArgs, hasSecondary, layout)
	if err != nil {
		return nil, fmt.Errorf("subagent analytics query: %w", err)
	}

	// Period-over-period grand total: the same series query over the
	// previous window, summed like grand_total (see sumSeriesValues).
	prevArgs := append([]any{prevStart, start}, filterArgs[2:]...)
	prevTotal, err := s.sumSeriesValues(ctx, seriesSQL, prevArgs, hasSecondary)
	if err != nil {
		slog.Warn("subagent analytics previous-period total query failed; reporting 0% change", "err", err)
		prevTotal = 0
	}

	var changePct float64
	if prevTotal > 0 {
		changePct = ((grandTotal - prevTotal) / prevTotal) * 100
	}

	return &AnalyticsResponse{
		Metric:      params.Metric,
		GroupBy:     groupByWireValue(params),
		Range:       params.Range,
		Granularity: params.Granularity,
		Series:      series,
		Totals: AnalyticsTotals{
			GrandTotal:      grandTotal,
			PeriodChangePct: changePct,
		},
	}, nil
}
