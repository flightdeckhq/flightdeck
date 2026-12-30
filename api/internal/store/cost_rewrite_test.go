package store

import (
	"context"
	"fmt"
	"math"
	"reflect"
	"slices"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// The analytics queries as they were before the price of a model was
// looked up once per model and platform: a lookup per event, the
// previous window as a second series, two coverage probes, SQLite's
// dates through strftime and its framework labels compared entry by
// entry. They run beside QueryAnalytics on a history that holds every
// shape of call the formula tells apart.

func priceJoinBeforeRewrite(b storage.Backend) string {
	choose := `FROM model_pricing p
		WHERE ` + costEventFilter + `
		  AND p.model_id IN (e.model, ` + undatedModelSQL("e.model") + `)
		  AND p.platform IN (` + platformFamilySQL + `, 'direct')
		ORDER BY (p.model_id = e.model) DESC, (p.platform = 'direct') ASC
		LIMIT 1`
	if b == storage.SQLite {
		return `LEFT JOIN model_pricing mp ON mp.rowid = (SELECT p.rowid ` + choose + `)`
	}
	return `LEFT JOIN LATERAL (SELECT p.* ` + choose + `) mp ON TRUE`
}

func frameworkLabelsBeforeRewrite(s *Store) string {
	return strings.Replace(s.q.frameworkLabels(), "fw.key IS NULL OR fw.key = 0 OR", "fw.key IS NULL OR", 1)
}

func dayBeforeRewrite(s *Store, col string) string {
	if s.db.Backend == storage.SQLite {
		return `date(strftime('%Y-%m-%dT00:00:00.000Z', ` + col + `))`
	}
	return s.d.DateOf(s.d.DateTrunc(storage.TruncDay, col))
}

const unpricedModelsBeforeRewrite = `
	SELECT DISTINCT k.model FROM (
		SELECT DISTINCT e.model, ` + platformFamilySQL + ` AS family
		FROM events e
		WHERE ` + costEventFilter + `
		  AND e.occurred_at >= $1 AND e.occurred_at < $2
		  AND e.model IS NOT NULL
		  AND e.cost_reported IS NULL
		  AND %s = 'metered'
	) k
	WHERE NOT EXISTS (
		SELECT 1 FROM model_pricing p
		WHERE p.model_id IN (k.model, regexp_replace(k.model, '-([0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})$', ''))
		  AND p.platform IN (k.family, 'direct')
	)
	ORDER BY k.model
	LIMIT 50`

func billingModesBeforeRewrite() string {
	return `SELECT DISTINCT ` + effectiveBillingSQL + ` AS mode
		FROM events e
		WHERE ` + costEventFilter + ` AND e.occurred_at >= $1 AND e.occurred_at < $2
		ORDER BY mode`
}

func scanStrings(t *testing.T, s *Store, query string, args ...any) []string {
	t.Helper()
	rows, err := s.reader().QueryContext(context.Background(), query, args...)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = rows.Close() }()
	var out []string
	for rows.Next() {
		var v string
		if err := rows.Scan(&v); err != nil {
			t.Fatal(err)
		}
		out = append(out, v)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	return out
}

// analyticsBeforeRewrite answers p (a custom range, by day) with the old
// queries. filter is p's filters as SQL over e and s, from $3 on.
func analyticsBeforeRewrite(t *testing.T, s *Store, p AnalyticsParams, filter string, filterArgs []any) *AnalyticsResponse {
	t.Helper()
	ctx := context.Background()
	dims := s.dimensions()
	spec := s.metricSpecs()[p.Metric]
	second := p.GroupBySecondary != ""
	expr := func(d dimensionSource) string {
		if spec.baseTable == "sessions" {
			return d.exprSessions
		}
		return d.exprEvents
	}
	from := "events e JOIN sessions s ON e.session_id = s.session_id"
	if spec.baseTable == "sessions" {
		from = "sessions s"
	}
	if p.GroupBy == "framework" || p.GroupBySecondary == "framework" {
		from += " " + frameworkLabelsBeforeRewrite(s)
	}
	if p.Metric == "estimated_cost" {
		from += " " + priceJoinBeforeRewrite(s.db.Backend)
	}
	where := "TRUE"
	if spec.whereClause != "" {
		where = spec.whereClause
	}
	sub, group := "", ""
	if second {
		sub = "COALESCE(" + expr(dims[p.GroupBySecondary]) + ", 'unknown') AS sub_dimension,"
		group = "sub_dimension, "
	}
	order := "dimension, bucket"
	if second {
		order += ", sub_dimension"
	}
	query := fmt.Sprintf(`
		SELECT COALESCE(%s, 'unknown') AS dimension, %s %s AS bucket, %s AS value
		FROM %s
		WHERE %s AND %s >= $1 AND %s < $2 %s
		GROUP BY dimension, %s bucket
		ORDER BY %s`, expr(dims[p.GroupBy]), sub, dayBeforeRewrite(s, spec.timeCol), spec.agg,
		from, where, spec.timeCol, spec.timeCol, filter, group, order)

	series, total, err := s.foldSeries(ctx, query, append([]any{p.From, p.To}, filterArgs...), second, dayLabel)
	if err != nil {
		t.Fatalf("old query: %v", err)
	}
	previous, err := s.sumSeriesValues(ctx, query,
		append([]any{p.From.Add(-p.To.Sub(p.From)), p.From}, filterArgs...), second)
	if err != nil {
		t.Fatalf("old previous window: %v", err)
	}
	resp := &AnalyticsResponse{Series: series, Totals: AnalyticsTotals{GrandTotal: total}}
	if previous > 0 {
		resp.Totals.PeriodChangePct = (total - previous) / previous * 100
	}
	if p.Metric == "estimated_cost" {
		resp.ModelsUnpriced = scanStrings(t, s, fmt.Sprintf(unpricedModelsBeforeRewrite, effectiveBillingSQL), p.From, p.To)
		resp.PartialEstimate = len(resp.ModelsUnpriced) > 0
		resp.BillingModes = scanStrings(t, s, billingModesBeforeRewrite(), p.From, p.To)
	}
	return resp
}

// sameNumber allows for the order in which two plans add floats up.
func sameNumber(a, b float64) bool {
	return math.Abs(a-b) <= 1e-9*math.Max(1e-3, math.Max(math.Abs(a), math.Abs(b)))
}

// analyticsDiff names the first difference between two answers.
func analyticsDiff(got, want *AnalyticsResponse) string {
	if !sameNumber(got.Totals.GrandTotal, want.Totals.GrandTotal) {
		return fmt.Sprintf("total %v, want %v", got.Totals.GrandTotal, want.Totals.GrandTotal)
	}
	if math.Abs(got.Totals.PeriodChangePct-want.Totals.PeriodChangePct) > 1e-6 {
		return fmt.Sprintf("change %v%%, want %v%%", got.Totals.PeriodChangePct, want.Totals.PeriodChangePct)
	}
	if !reflect.DeepEqual(got.ModelsUnpriced, want.ModelsUnpriced) || got.PartialEstimate != want.PartialEstimate {
		return fmt.Sprintf("unpriced %q, want %q", got.ModelsUnpriced, want.ModelsUnpriced)
	}
	if !reflect.DeepEqual(got.BillingModes, want.BillingModes) {
		return fmt.Sprintf("billing modes %q, want %q", got.BillingModes, want.BillingModes)
	}
	if len(got.Series) != len(want.Series) {
		return fmt.Sprintf("%d series, want %d", len(got.Series), len(want.Series))
	}
	for i, w := range want.Series {
		g := got.Series[i]
		if g.Dimension != w.Dimension || !sameNumber(g.Total, w.Total) || len(g.Data) != len(w.Data) {
			return fmt.Sprintf("series %d is %s (%v, %d points), want %s (%v, %d points)",
				i, g.Dimension, g.Total, len(g.Data), w.Dimension, w.Total, len(w.Data))
		}
		for j, wp := range w.Data {
			gp := g.Data[j]
			if gp.Date != wp.Date || !sameNumber(gp.Value, wp.Value) || len(gp.Breakdown) != len(wp.Breakdown) {
				return fmt.Sprintf("%s point %d = %+v, want %+v", w.Dimension, j, gp, wp)
			}
			for k, wb := range wp.Breakdown {
				if gb := gp.Breakdown[k]; gb.Key != wb.Key || !sameNumber(gb.Value, wb.Value) {
					return fmt.Sprintf("%s %s breakdown %d = %+v, want %+v", w.Dimension, wp.Date, k, gb, wb)
				}
			}
		}
	}
	return ""
}

// costShapesCatalogue is a small catalogue in litellm's format with
// retired entries: one beside a current key of the same row, one alone,
// and one on a cloud platform whose model has a current direct price.
const costShapesCatalogue = `{"models": {
	"azure/shape-both": {"litellm_provider": "azure", "mode": "chat", "retired": true,
		"deprecation_date": "2026-01-01", "input_cost_per_token": 1e-06, "output_cost_per_token": 1e-06},
	"azure/eu/shape-both": {"litellm_provider": "azure", "mode": "chat",
		"input_cost_per_token": 5e-06, "output_cost_per_token": 7e-06},
	"azure/shape-gone": {"litellm_provider": "azure", "mode": "chat", "retired": true,
		"deprecation_date": "2026-01-01", "input_cost_per_token": 2e-06, "output_cost_per_token": 3e-06},
	"azure/shape-moved": {"litellm_provider": "azure", "mode": "chat", "retired": true,
		"deprecation_date": "2026-01-01", "input_cost_per_token": 11e-06, "output_cost_per_token": 13e-06}
}}`

// seedCostShapes prices the store from the vendored catalogue and the
// rows above, and gives the history one run on a metered client and one
// on a subscription client, each with every shape of call, in the last
// thirty days and in the thirty before.
func seedCostShapes(t *testing.T, s *Store, end time.Time) {
	t.Helper()
	ctx := context.Background()
	catalogue, err := catalogueRows()
	if err != nil {
		t.Fatal(err)
	}
	small, err := parseCatalogue([]byte(costShapesCatalogue))
	if err != nil {
		t.Fatal(err)
	}
	if len(small) != 3 {
		t.Fatalf("the small catalogue gives %d rows, want 3", len(small))
	}
	rows := slices.Concat(catalogue, small)
	price := func(model, platform string, input float64, more func(*PriceRow)) {
		r := PriceRow{ModelID: model, Platform: platform, Provider: "other", Source: "override",
			Input: input, Output: input * 5, CacheRead: input / 10, CacheWrite5m: input * 1.25, CacheWrite1h: input * 2}
		if more != nil {
			more(&r)
		}
		rows = append(rows, r)
	}
	price("shape-moved", "direct", 17, nil)
	price("shape-a", "direct", 3, func(r *PriceRow) {
		r.PriorityMultiplier, r.FastMultiplier = float(1.75), float(6)
	})
	price("shape-a", "bedrock", 4, nil)
	price("shape-a-20260115", "direct", 30, nil)
	price("shape-tier", "direct", 2, func(r *PriceRow) {
		r.TierThreshold, r.TierInput, r.TierOutput, r.Reasoning = count(1000), float(4), float(15), float(12)
	})
	price("shape-cloud-only", "vertex", 9, nil)

	loaded := pricingRows
	pricingRows = rows
	t.Cleanup(func() { pricingRows = loaded })
	if err := SyncPricingTable(ctx, s.db); err != nil {
		t.Fatal(err)
	}

	type shape struct {
		model, platform, billing any
		eventType                string
		in, out                  int
		reported                 any
		payload                  string
	}
	shapes := []shape{
		{model: "shape-a"},
		{model: "shape-a", platform: "bedrock"},
		{model: "shape-a", platform: "bedrock-mantle"},
		{model: "shape-a", platform: "vertex"},
		{model: "shape-a", platform: "foundry"},
		{model: "shape-a", platform: "gw.example.com"},
		// The exact dated id, the fallback to the undated one in both
		// spellings, and the undated id's row on a cloud platform.
		{model: "shape-a-20260115"},
		{model: "shape-a-20260115", platform: "bedrock"},
		{model: "shape-a-20250929"},
		{model: "shape-a-2025-09-29", platform: "bedrock"},
		// Retired entries: beside a current key, alone, and on the call's
		// own platform while the direct price is current.
		{model: "shape-both", platform: "azure"},
		{model: "shape-gone", platform: "azure"},
		{model: "shape-gone"},
		{model: "shape-moved", platform: "azure"},
		{model: "shape-moved"},
		{model: "claude-3-opus", platform: "vertex"},
		// No price: anywhere, on the call's platform only, for a model
		// with no name, and in calls that are not metered.
		{model: "shape-unknown"},
		{model: "Shape-Unknown", platform: "azure"},
		{model: "shape-cloud-only", platform: "vertex"},
		{model: "shape-cloud-only"},
		{model: ""},
		{model: "shape-unknown-subscription", billing: "subscription"},
		{model: "shape-unknown-local", billing: "local"},
		{model: "shape-unknown-reported", reported: 0.25},
		{model: nil},
		{model: nil, reported: 0.125},
		// Billing modes: the client type's default, and the others.
		{model: "shape-a", billing: "default"},
		{model: "shape-unknown-default", billing: "default"},
		{model: "shape-a", billing: "subscription"},
		{model: "shape-a", billing: "local"},
		{model: "shape-a", reported: 0.5},
		// The payload's multipliers, fees and one-hour cache writes.
		{model: "shape-a", payload: `{"service_tier":"batch"}`},
		{model: "shape-a", payload: `{"service_tier":"priority","inference_geo":"us"}`},
		{model: "shape-a", payload: `{"speed":"fast","inference_scope":"regional"}`},
		{model: "shape-a", payload: `{"server_tool_use":{"web_search_requests":3}}`},
		{model: "shape-a", payload: `{"tokens_cache_creation_1h":20}`},
		// The context tier, below and above, and the reasoning rate.
		{model: "shape-tier", in: 1000},
		{model: "shape-tier", in: 1001},
		// What is billed without a post_call, and what is not billed.
		{model: "shape-a", eventType: "embeddings"},
		{model: "shape-a", eventType: "llm_error"},
		{model: "shape-unknown-failed", eventType: "llm_error"},
		{model: "shape-unknown-refused", eventType: "llm_error", in: -1},
		{model: "shape-unknown-tool", eventType: "tool_call"},
		{model: "shape-a", eventType: "policy_warn"},
	}
	for i, run := range []struct{ client, flavor, context string }{
		{"flightdeck_sensor", "cost-shapes", `{"frameworks":["langchain/0.3.1","crewai/0.5","langchain/0.2","","crewai"]}`},
		{"claude_code", "cost-shapes-sub", `{"frameworks":["crewai/0.5","crewai/0.6"]}`},
		{"flightdeck_sensor", "cost-shapes-bare", `{"frameworks":[]}`},
	} {
		session, agent := randomUUID(t), randomUUID(t)
		seedAgent(t, s, agent, end.Add(-60*24*time.Hour), end, 1, 0)
		seedSessionRow(t, s, session, agent, run.flavor, nil, nil, run.context, end.Add(-50*24*time.Hour), 0)
		if _, err := s.db.ExecContext(ctx, `UPDATE sessions SET client_type = $2 WHERE session_id = $1`, session, run.client); err != nil {
			t.Fatal(err)
		}
		for j, c := range shapes {
			billing := c.billing
			switch billing {
			case nil:
				billing = "metered"
			case "default":
				billing = nil
			}
			if c.eventType == "" {
				c.eventType = "post_call"
			}
			if c.payload == "" {
				c.payload = "{}"
			}
			var source any
			if c.reported != nil {
				source = "agent"
			}
			for k, at := range []time.Time{end.Add(-time.Duration(j+1) * 13 * time.Hour), end.Add(-32*24*time.Hour - time.Duration(j)*7*time.Hour)} {
				in, out := c.in, c.out
				if in == 0 {
					in = 200 + 10*j + i + 100*k
				}
				if out == 0 {
					out = 40 + j
				}
				if in < 0 {
					in, out = 0, 0
				}
				if _, err := s.db.ExecContext(ctx, `
					INSERT INTO events (session_id, flavor, event_type, model, platform, billing_mode, cost_reported, cost_source,
						tokens_input, tokens_output, tokens_total, tokens_cache_read, tokens_cache_creation, tokens_reasoning,
						latency_ms, payload, occurred_at)
					VALUES ($1, $2, $3, $4, $5, $6, $7, $8, CAST($9 AS INTEGER), CAST($10 AS INTEGER),
						CAST($9 AS INTEGER) + CAST($10 AS INTEGER), $11, $12, $13, $14, $15, $16)`,
					session, run.flavor, c.eventType, c.model, c.platform, billing, c.reported, source,
					in, out, in/4, in/5, out/3, 100+j, c.payload, at); err != nil {
					t.Fatalf("seed shape %d: %v", j, err)
				}
			}
		}
	}
}

func TestAnalyticsRewrite_ReturnsTheSameAnswers(t *testing.T) {
	end := time.Date(2026, 11, 20, 12, 0, 0, 0, time.UTC)
	day := 24 * time.Hour
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			s, stats := seededStore(t, b)
			roughenSeed(t, s)
			seedCostShapes(t, s, end)

			groupings := [][2]string{
				{"framework", "model"}, {"model", "framework"}, {"model", "provider"},
				{"agent_role", "framework"}, {"parent_session_id", "agent_role"},
			}
			for _, dim := range AnalyticsDimensions {
				groupings = append(groupings, [2]string{dim, ""})
			}
			filters := []struct {
				name   string
				params AnalyticsParams
				sql    string
				args   []any
			}{
				{"no filter", AnalyticsParams{}, "", nil},
				{"flavor", AnalyticsParams{FilterFlavor: "cost-shapes"}, "AND e.flavor = $3", []any{"cost-shapes"}},
				{"model", AnalyticsParams{FilterModel: "shape-a"}, "AND e.model = $3", []any{"shape-a"}},
				{"agent type and agent", AnalyticsParams{FilterAgentType: "coding", FilterAgentID: stats.Agent},
					"AND s.agent_type = $3 AND s.agent_id = $4", []any{"coding", stats.Agent}},
				{"provider", AnalyticsParams{FilterProvider: "anthropic"}, "AND (" + eventProviderSQL + ") = $3", []any{"anthropic"}},
				{"sub-agents", AnalyticsParams{FilterIsSubAgent: true}, "AND s.parent_session_id IS NOT NULL", nil},
			}
			windows := []struct {
				name     string
				from, to time.Time
			}{
				{"30 days", end.Add(-30 * day), end},
				{"half a year", end.Add(-180 * day), end},
				{"empty", end.Add(400 * day), end.Add(430 * day)},
			}
			changed := map[string]int{}
			for _, metric := range []string{"estimated_cost", "tokens", "policy_events", "latency_p95", "sessions"} {
				for _, f := range filters {
					if metric == "sessions" && f.name != "no filter" {
						continue
					}
					for _, w := range windows {
						for _, by := range groupings {
							p := f.params
							p.Metric, p.GroupBy, p.GroupBySecondary = metric, by[0], by[1]
							p.Range, p.Granularity, p.From, p.To = "custom", "day", w.from, w.to
							name := fmt.Sprintf("%s by %s,%s, %s, %s", metric, by[0], by[1], f.name, w.name)
							got, err := s.QueryAnalytics(context.Background(), p)
							if err != nil {
								t.Fatalf("%s: %v", name, err)
							}
							want := analyticsBeforeRewrite(t, s, p, f.sql, f.args)
							if diff := analyticsDiff(got, want); diff != "" {
								t.Errorf("%s: %s", name, diff)
							}
							if w.name == "empty" {
								if len(got.Series) != 0 || got.ModelsUnpriced != nil || got.BillingModes != nil {
									t.Errorf("%s: an empty window answers %+v", name, got)
								}
								continue
							}
							if f.name == "no filter" && len(got.Series) == 0 {
								t.Errorf("%s: no series to compare", name)
							}
							if got.Totals.PeriodChangePct != 0 {
								changed[metric]++
							}
						}
					}
				}
			}
			for _, metric := range []string{"estimated_cost", "tokens", "policy_events", "latency_p95", "sessions"} {
				if changed[metric] == 0 {
					t.Errorf("%s: no window before had a total to compare", metric)
				}
			}
		})
	}
}

// What the shapes are priced at and what is listed as unpriced, stated
// rather than compared with the old queries.
func TestEstimatedCost_ShapesAreRecognised(t *testing.T) {
	end := time.Date(2026, 11, 20, 12, 0, 0, 0, time.UTC)
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			s := newIsolatedStore(t, b)
			seedCostShapes(t, s, end)
			p := AnalyticsParams{Metric: "estimated_cost", GroupBy: "model", Range: "custom", Granularity: "day",
				From: end.Add(-30 * 24 * time.Hour), To: end}
			all, err := s.QueryAnalytics(context.Background(), p)
			if err != nil {
				t.Fatal(err)
			}
			unpriced := slices.Clone(all.ModelsUnpriced)
			sort.Strings(unpriced)
			if want := []string{"", "Shape-Unknown", "shape-cloud-only", "shape-gone", "shape-unknown",
				"shape-unknown-default", "shape-unknown-failed"}; !slices.Equal(unpriced, want) {
				t.Errorf("unpriced = %q, want %q", unpriced, want)
			}
			if want := []string{"local", "metered", "subscription"}; !slices.Equal(all.BillingModes, want) {
				t.Errorf("billing modes = %q, want %q", all.BillingModes, want)
			}

			// The coverage is the window's, whatever the chart shows.
			p.FilterModel = "shape-a"
			p.FilterFlavor = "cost-shapes"
			filtered, err := s.QueryAnalytics(context.Background(), p)
			if err != nil {
				t.Fatal(err)
			}
			if !slices.Equal(filtered.ModelsUnpriced, all.ModelsUnpriced) || !slices.Equal(filtered.BillingModes, all.BillingModes) {
				t.Errorf("a filtered chart lists %q and %q, the whole window has %q and %q",
					filtered.ModelsUnpriced, filtered.BillingModes, all.ModelsUnpriced, all.BillingModes)
			}

			// A retired price beside a current one of the same row, and a
			// retired one alone: input rate times input, and so on.
			rates := map[string][2]float64{}
			rows, err := s.reader().QueryContext(context.Background(), withCTEs(`
				SELECT DISTINCT e.model, mp.input, mp.output FROM events e `+s.q.priceJoin()+`
				WHERE `+costEventFilter+` AND e.platform = 'azure' AND NOT (`+s.q.noPriceRow()+`)`, s.q.priceCTE()))
			if err != nil {
				t.Fatal(err)
			}
			defer func() { _ = rows.Close() }()
			for rows.Next() {
				var model string
				var r [2]float64
				if err := rows.Scan(&model, &r[0], &r[1]); err != nil {
					t.Fatal(err)
				}
				rates[model] = r
			}
			if err := rows.Err(); err != nil {
				t.Fatal(err)
			}
			if len(rates) != 3 || !approx(rates["shape-both"][0], 5) || !approx(rates["shape-gone"][0], 2) || !approx(rates["shape-moved"][0], 11) {
				t.Errorf("azure rates = %v, want shape-both at the current 5, shape-gone at the retired 2 and shape-moved at its own platform's 11", rates)
			}
		})
	}
}

// newIsolatedStore is a store on an empty database of its own.
func newIsolatedStore(t *testing.T, b storage.Backend) *Store {
	t.Helper()
	db := storagetest.OpenIsolated(t, b)
	return New(db, storage.NewBus(db))
}

// More unpriced models than the answer lists: the first fifty in the
// database's order of names, from the chart's own rows, from the read a
// filtered chart adds, and per agent.
func TestCostCoverage_ListsTheFirstFiftyUnpricedModels(t *testing.T) {
	const listed = 50
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			ctx := context.Background()
			s := newIsolatedStore(t, b)
			now := testNow()
			agents := []string{randomUUID(t), randomUUID(t)}
			for i, agent := range agents {
				seedAgent(t, s, agent, now.Add(-2*time.Hour), now, 1, 0)
				session := randomUUID(t)
				seedSessionRow(t, s, session, agent, fmt.Sprintf("flavor-%d", i), nil, nil, `{}`, now.Add(-time.Hour), 0)
				models := []string{"only-the-second-agents"}
				if i == 0 {
					models = nil
					// Names whose order depends on the collation.
					for j := range 60 {
						models = append(models, fmt.Sprintf("%s-%02d", []string{"m", "M", "m_x", "é"}[j%4], j))
					}
				}
				for _, model := range models {
					// Twice, on two platforms: listed once.
					for _, platform := range []string{"bedrock", "openai"} {
						if _, err := s.db.ExecContext(ctx, `
							INSERT INTO events (session_id, flavor, event_type, model, platform, tokens_input, tokens_total, billing_mode, occurred_at)
							VALUES ($1, $2, 'post_call', $3, $4, 10, 10, 'metered', $5)`,
							session, fmt.Sprintf("flavor-%d", i), model, platform, now.Add(-30*time.Minute)); err != nil {
							t.Fatal(err)
						}
					}
				}
			}
			p := AnalyticsParams{Metric: "estimated_cost", GroupBy: "flavor", Range: "custom", Granularity: "day",
				From: now.Add(-time.Hour), To: now}
			want := scanStrings(t, s, fmt.Sprintf(unpricedModelsBeforeRewrite, effectiveBillingSQL), p.From, p.To)
			if len(want) != listed {
				t.Fatalf("the old probe lists %d models, want %d", len(want), listed)
			}
			for _, flavor := range []string{"", "flavor-1"} {
				p.FilterFlavor = flavor
				got, err := s.QueryAnalytics(ctx, p)
				if err != nil {
					t.Fatal(err)
				}
				if !slices.Equal(got.ModelsUnpriced, want) {
					t.Errorf("filter %q lists %q, want %q", flavor, got.ModelsUnpriced, want)
				}
			}
			first, err := s.AgentSummary(ctx, AgentSummaryParams{AgentID: agents[0], Period: "24h", Bucket: "hour"})
			if err != nil {
				t.Fatal(err)
			}
			if n := len(first.Totals.ModelsUnpriced); n != listed || slices.Contains(first.Totals.ModelsUnpriced, "only-the-second-agents") {
				t.Errorf("the first agent lists %d models: %q", n, first.Totals.ModelsUnpriced)
			}
			second, err := s.AgentSummary(ctx, AgentSummaryParams{AgentID: agents[1], Period: "24h", Bucket: "hour"})
			if err != nil {
				t.Fatal(err)
			}
			if !slices.Equal(second.Totals.ModelsUnpriced, []string{"only-the-second-agents"}) {
				t.Errorf("the second agent lists %q", second.Totals.ModelsUnpriced)
			}
			// Asked for together, each agent has its own fifty.
			both, err := s.AgentSummaries(ctx, agents, "24h", "hour")
			if err != nil {
				t.Fatal(err)
			}
			if len(both.Summaries) != 2 ||
				!slices.Equal(both.Summaries[0].Totals.ModelsUnpriced, first.Totals.ModelsUnpriced) ||
				!slices.Equal(both.Summaries[1].Totals.ModelsUnpriced, second.Totals.ModelsUnpriced) {
				t.Errorf("together the agents list %+v", both.Summaries)
			}
		})
	}
}

// The per-agent summary's costs and coverage, against the old lookup.
func TestAgentSummaryRewrite_ReturnsTheSameCosts(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			ctx := context.Background()
			s := newIsolatedStore(t, b)
			seedCostShapes(t, s, testNow().Add(-time.Minute))
			agents := scanStrings(t, s, `SELECT CAST(agent_id AS TEXT) FROM agents ORDER BY agent_id`)
			if len(agents) != 3 {
				t.Fatalf("%d agents, want 3", len(agents))
			}
			for _, agent := range agents {
				got, err := s.AgentSummary(ctx, AgentSummaryParams{AgentID: agent, Period: "30d", Bucket: "day"})
				if err != nil {
					t.Fatal(err)
				}
				// No shape lies near either end of the summary's window, so
				// one worked out here holds the same events.
				from, to := time.Now().UTC().Add(-30*24*time.Hour), time.Now().UTC()
				var want float64
				if err := s.reader().QueryRowContext(ctx, `
					SELECT `+s.costAggregateSQL()+` FROM events e JOIN sessions s ON e.session_id = s.session_id
					`+priceJoinBeforeRewrite(b)+`
					WHERE s.agent_id = $3 AND e.occurred_at >= $1 AND e.occurred_at < $2`, from, to, uuidArg(agent)).Scan(&want); err != nil {
					t.Fatal(err)
				}
				var series float64
				for _, p := range got.Series {
					series += p.CostUSD
				}
				if !sameNumber(got.Totals.CostUSD, want) || !sameNumber(series, want) || want == 0 {
					t.Errorf("cost = %v, series %v, the old lookup gives %v", got.Totals.CostUSD, series, want)
				}
				if !got.Totals.PartialEstimate || !slices.Contains(got.Totals.ModelsUnpriced, "shape-unknown") {
					t.Errorf("unpriced = %q", got.Totals.ModelsUnpriced)
				}
			}
		})
	}
}
