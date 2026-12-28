package store

import (
	"context"
	"math"
	"reflect"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

// TestFrameworkDimensionUnnestsLabels guards the fix that made
// group_by=framework report real framework names instead of collapsing
// every row to 'unknown'. The sensor writes framework versions to
// sessions.context.frameworks (a JSON array), so on both backends the
// dimension expression must be the per-backend label of the unnested
// entry and the dimensionSource must contribute the unnest fragment
// that the FROM clause builder appends to the query.
func TestFrameworkDimensionUnnestsLabels(t *testing.T) {
	for _, b := range []storage.Backend{storage.Postgres, storage.SQLite} {
		st := &Store{d: storage.DialectFor(b), q: queriesFor(b)}
		dim, ok := st.dimensions()["framework"]
		if !ok {
			t.Fatalf("%s: dimensions[\"framework\"] is missing", b)
		}
		if dim.exprEvents != st.q.frameworkLabelExpr() || dim.exprSessions != st.q.frameworkLabelExpr() {
			t.Errorf("%s: framework dimension must project the unnested label; got exprEvents=%q exprSessions=%q",
				b, dim.exprEvents, dim.exprSessions)
		}
		if !dim.needsSessionJoin {
			t.Errorf("%s: framework dimension must set needsSessionJoin=true for event-based metrics", b)
		}
		if dim.fromExtras != st.q.frameworkLabels() || dim.fromExtras == "" {
			t.Errorf("%s: framework dimension must carry the unnest join in fromExtras; got %q", b, dim.fromExtras)
		}
		if !strings.Contains(dim.fromExtras, "frameworks") {
			t.Errorf("%s: framework fromExtras must read context.frameworks; got %q", b, dim.fromExtras)
		}
	}
}

// TestNonFrameworkDimensionsHaveNoFromExtras ensures the fromExtras
// escape hatch is only used by the framework dimension. If a future
// dimension needs it, the dimensions map entry and this assertion
// should be updated together.
func TestNonFrameworkDimensionsHaveNoFromExtras(t *testing.T) {
	for _, b := range []storage.Backend{storage.Postgres, storage.SQLite} {
		st := &Store{d: storage.DialectFor(b), q: queriesFor(b)}
		for name, dim := range st.dimensions() {
			if name == "framework" {
				continue
			}
			if dim.fromExtras != "" {
				t.Errorf("%s: dimensions[%q].fromExtras should be empty, got %q", b, name, dim.fromExtras)
			}
		}
	}
}

// TestSubAgentDimensionsBucketNullsAsRoot guards the agent_role and
// parent_session_id projections against the unknown-fallback drift
// the rest of the dimension family uses. The design spec
// (CLAUDE.md Rule 25, ARCHITECTURE.md analytics section) requires
// "(root)" as the null bucket for these two
// dims so the dashboard can label the no-parent / no-role bucket
// with a meaningful term rather than the generic "unknown" the
// other dims use.
func TestSubAgentDimensionsBucketNullsAsRoot(t *testing.T) {
	for _, b := range []storage.Backend{storage.Postgres, storage.SQLite} {
		st := &Store{d: storage.DialectFor(b), q: queriesFor(b)}
		for _, name := range []string{"agent_role", "parent_session_id"} {
			dim, ok := st.dimensions()[name]
			if !ok {
				t.Fatalf("%s: dimensions[%q] is missing", b, name)
			}
			// COALESCE-to-(root) baked into the expression itself so
			// the outer COALESCE(<dim>, 'unknown') in the query builder
			// never overrides the (root) label. Asserting on the
			// expression text catches both regressions: (a) someone
			// dropping the COALESCE, (b) someone changing the literal
			// from "(root)" to "unknown".
			for _, expr := range []string{dim.exprEvents, dim.exprSessions} {
				if !strings.Contains(expr, "COALESCE") {
					t.Errorf("%s: dimensions[%q] expression must wrap the column in COALESCE; got %q", b, name, expr)
				}
				if !strings.Contains(expr, "'(root)'") {
					t.Errorf("%s: dimensions[%q] expression must use '(root)' as null label; got %q", b, name, expr)
				}
			}
			if !dim.needsSessionJoin {
				t.Errorf("%s: dimensions[%q] must set needsSessionJoin=true so events-based metrics can group by it", b, name)
			}
		}
	}
}

// TestParentSessionIDDimensionCastsToText covers the detail that
// parent_session_id is a UUID column on Postgres and the projection
// must cast to text before COALESCE so the result column scans into a
// Go string. Catching the missing cast here is cheaper than a 500 in
// production when an operator first opens the new chart.
func TestParentSessionIDDimensionCastsToText(t *testing.T) {
	for _, b := range []storage.Backend{storage.Postgres, storage.SQLite} {
		st := &Store{d: storage.DialectFor(b), q: queriesFor(b)}
		dim := st.dimensions()["parent_session_id"]
		for _, expr := range []string{dim.exprEvents, dim.exprSessions} {
			if !strings.Contains(expr, "CAST(s.parent_session_id AS TEXT)") {
				t.Errorf("%s: parent_session_id dimension must cast UUID to text before COALESCE; got %q", b, expr)
			}
		}
	}
}

// TestQueryAnalytics_TwoDimRejectsIdenticalAxes validates the
// store-level guard against a primary == secondary group_by. The
// handler also rejects this with a 400, but the store guard is the
// belt-and-suspenders that catches a future internal caller (Roadmap
// landing page, analytics export job) that bypasses the handler.
func TestQueryAnalytics_TwoDimRejectsIdenticalAxes(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		now := time.Now().UTC()
		_, err := s.QueryAnalytics(context.Background(), AnalyticsParams{
			Metric:           "tokens",
			GroupBy:          "flavor",
			GroupBySecondary: "flavor",
			Range:            "custom",
			From:             now.Add(-time.Hour),
			To:               now,
			Granularity:      "day",
		})
		if err == nil {
			t.Fatal("expected error for primary == secondary group_by")
		}
		if !strings.Contains(err.Error(), "must differ") {
			t.Errorf("expected 'must differ' error message; got %v", err)
		}
	})
}

// TestQueryAnalytics_TwoDimRejectsInvalidSecondary covers the
// validation symmetry: the secondary axis goes through the same
// dimensions whitelist as the primary. Anything outside the locked
// list is a 400-equivalent error from the store.
func TestQueryAnalytics_TwoDimRejectsInvalidSecondary(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		now := time.Now().UTC()
		_, err := s.QueryAnalytics(context.Background(), AnalyticsParams{
			Metric:           "tokens",
			GroupBy:          "flavor",
			GroupBySecondary: "made_up_dim",
			Range:            "custom",
			From:             now.Add(-time.Hour),
			To:               now,
			Granularity:      "day",
		})
		if err == nil {
			t.Fatal("expected error for invalid secondary group_by")
		}
		if !strings.Contains(err.Error(), "secondary") {
			t.Errorf("expected 'secondary' error message; got %v", err)
		}
	})
}

// TestQueryAnalytics_SingleDimRegression confirms that a single-dim
// query with the new code path returns DataPoints with NO
// “Breakdown“ field set. The wire shape promise is
// "Single-dim queries (no comma) preserve the single-axis wire shape
// exactly"; the omitempty tag handles the JSON layer, but the Go
// struct must also reflect the contract so a future caller reading
// .Breakdown.Length can rely on it being 0.
func TestQueryAnalytics_SingleDimRegression(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {

		ctx := context.Background()
		now := time.Now().UTC().Truncate(time.Millisecond)
		flavor := "test-subagent-single-" + randomUUID(t)[:8]

		// Seed an agent first to satisfy the sessions.agent_id FK,
		// then a session + a post_call event so the query has data
		// to chart. State=closed so the row doesn't interact with
		// the reconciler in the shared test DB.
		agentID := randomUUID(t)
		seedAgent(t, s, agentID, now.Add(-1*time.Hour), now.Add(-30*time.Minute), 1, 100)
		sessionID := randomUUID(t)
		if _, err := s.db.ExecContext(ctx, `
			INSERT INTO sessions (
				session_id, agent_id, flavor, state,
				started_at, last_seen_at, tokens_used,
				agent_type, client_type
			) VALUES (
				$1, $2, $3, 'closed',
				$4, $4, 100,
				'production', 'flightdeck_sensor'
			)
		`, sessionID, agentID, flavor, now.Add(-30*time.Minute)); err != nil {
			t.Fatalf("seed session: %v", err)
		}
		if _, err := s.db.ExecContext(ctx, `
			INSERT INTO events (
				id, session_id, flavor, event_type, model,
				tokens_total, occurred_at, has_content
			) VALUES (
				gen_random_uuid(), $1, $2, 'post_call', 'claude-sonnet-4-6',
				100, $3, false
			)
		`, sessionID, flavor, now.Add(-30*time.Minute)); err != nil {
			t.Fatalf("seed event: %v", err)
		}
		t.Cleanup(func() {
			_, _ = s.db.ExecContext(ctx, `DELETE FROM events WHERE session_id = $1`, sessionID)
		})

		resp, err := s.QueryAnalytics(ctx, AnalyticsParams{
			Metric:      "tokens",
			GroupBy:     "flavor",
			Range:       "custom",
			From:        now.Add(-time.Hour),
			To:          now,
			Granularity: "day",
			// FilterFlavor scopes us to our seeded fixture so other
			// concurrent test data in the shared dev DB doesn't bleed
			// into the assertion.
			FilterFlavor: flavor,
		})
		if err != nil {
			t.Fatalf("QueryAnalytics: %v", err)
		}
		if len(resp.Series) != 1 {
			t.Fatalf("expected 1 series, got %d", len(resp.Series))
		}
		for _, dp := range resp.Series[0].Data {
			if dp.Breakdown != nil {
				t.Errorf("single-dim DataPoint must have nil Breakdown; got %+v", dp.Breakdown)
			}
		}
	})
}

// TestQueryAnalytics_TwoDimParentRoleBreakdown is the canonical
// integration test for the two-dimension group_by contract. Seed one parent
// session with two child sessions of different roles (Researcher /
// Writer); each child contributes tokens; assert the response
// returns one series per parent (one in this case) whose DataPoints
// carry a Breakdown[] with two entries summing to the row total.
func TestQueryAnalytics_TwoDimParentRoleBreakdown(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {

		ctx := context.Background()
		now := time.Now().UTC().Truncate(time.Millisecond)
		parentSessionID := randomUUID(t)
		parentFlavor := "test-subagent-parent-" + randomUUID(t)[:8]
		childResearcher := randomUUID(t)
		childWriter := randomUUID(t)

		// Three agents (parent + two children) so the sessions.agent_id
		// FKs all resolve. Each agent uses its own ID; the identity derivation
		// creates a distinct agent_id per (5-tuple + role) pair so the
		// child sessions land under fresh agents anyway.
		parentAgentID := randomUUID(t)
		researcherAgentID := randomUUID(t)
		writerAgentID := randomUUID(t)
		seedAgent(t, s, parentAgentID, now.Add(-2*time.Hour), now.Add(-30*time.Minute), 1, 0)
		seedAgent(t, s, researcherAgentID, now.Add(-2*time.Hour), now.Add(-30*time.Minute), 1, 250)
		seedAgent(t, s, writerAgentID, now.Add(-2*time.Hour), now.Add(-30*time.Minute), 1, 100)

		// Parent session — closed root with no parent linkage.
		if _, err := s.db.ExecContext(ctx, `
			INSERT INTO sessions (
				session_id, agent_id, flavor, state,
				started_at, last_seen_at, tokens_used,
				agent_type, client_type
			) VALUES (
				$1, $2, $3, 'closed',
				$4, $4, 0,
				'production', 'flightdeck_sensor'
			)
		`, parentSessionID, parentAgentID, parentFlavor, now.Add(-1*time.Hour)); err != nil {
			t.Fatalf("seed parent: %v", err)
		}
		t.Cleanup(func() {
			_, _ = s.db.ExecContext(ctx, `DELETE FROM events WHERE session_id IN ($1, $2, $3)`,
				parentSessionID, childResearcher, childWriter)
		})

		// Two child sessions under the same parent, different roles.
		for _, c := range []struct {
			id      string
			agentID string
			role    string
			toks    int
		}{
			{childResearcher, researcherAgentID, "Researcher", 250},
			{childWriter, writerAgentID, "Writer", 100},
		} {
			if _, err := s.db.ExecContext(ctx, `
				INSERT INTO sessions (
					session_id, agent_id, flavor, state,
					started_at, last_seen_at, tokens_used,
					agent_type, client_type,
					parent_session_id, agent_role
				) VALUES (
					$1, $2, $3, 'closed',
					$4, $4, $5,
					'production', 'flightdeck_sensor',
					$6, $7
				)
			`, c.id, c.agentID, parentFlavor+"-child", now.Add(-30*time.Minute), c.toks,
				parentSessionID, c.role); err != nil {
				t.Fatalf("seed child %s: %v", c.role, err)
			}
			if _, err := s.db.ExecContext(ctx, `
				INSERT INTO events (
					id, session_id, flavor, event_type, model,
					tokens_total, occurred_at, has_content
				) VALUES (
					gen_random_uuid(), $1, $2, 'post_call', 'claude-sonnet-4-6',
					$3, $4, false
				)
			`, c.id, parentFlavor+"-child", c.toks, now.Add(-30*time.Minute)); err != nil {
				t.Fatalf("seed event for %s: %v", c.role, err)
			}
		}

		resp, err := s.QueryAnalytics(ctx, AnalyticsParams{
			Metric:           "tokens",
			GroupBy:          "parent_session_id",
			GroupBySecondary: "agent_role",
			Range:            "custom",
			From:             now.Add(-2 * time.Hour),
			To:               now,
			Granularity:      "day",
			// Restrict to children only so the (root) bucket from the
			// parent session itself doesn't show up in the result.
			FilterIsSubAgent: true,
		})
		if err != nil {
			t.Fatalf("QueryAnalytics: %v", err)
		}

		// Find the series for our parent.
		var got *AnalyticsSeries
		for i := range resp.Series {
			if resp.Series[i].Dimension == parentSessionID {
				got = &resp.Series[i]
				break
			}
		}
		if got == nil {
			t.Fatalf("expected a series with dimension=%s; got %d series",
				parentSessionID, len(resp.Series))
		}

		if len(got.Data) != 1 {
			t.Fatalf("expected 1 DataPoint per parent in this window; got %d", len(got.Data))
		}
		dp := got.Data[0]
		if len(dp.Breakdown) != 2 {
			t.Fatalf("expected 2 breakdown entries (Researcher + Writer); got %d", len(dp.Breakdown))
		}

		// Sum-equals-Value invariant: DataPoint.Value must equal the
		// sum of Breakdown[].Value within the same point. The
		// dashboard relies on this to render either flat or stacked
		// representations without re-summing client-side.
		var bdSum float64
		bdMap := map[string]float64{}
		for _, b := range dp.Breakdown {
			bdSum += b.Value
			bdMap[b.Key] = b.Value
		}
		if dp.Value != bdSum {
			t.Errorf("DataPoint.Value=%v should equal sum of Breakdown=%v", dp.Value, bdSum)
		}
		if bdMap["Researcher"] != 250 {
			t.Errorf("Researcher tokens=%v, want 250", bdMap["Researcher"])
		}
		if bdMap["Writer"] != 100 {
			t.Errorf("Writer tokens=%v, want 100", bdMap["Writer"])
		}

		// Wire metadata: GroupBy in the response must echo the request
		// shape so the dashboard can re-derive the request from a
		// reloaded URL.
		if resp.GroupBy != "parent_session_id,agent_role" {
			t.Errorf("response.GroupBy=%q, want %q", resp.GroupBy, "parent_session_id,agent_role")
		}
	})
}

// TestQueryAnalytics_TwoDimEmptyResult verifies the response shape
// when the time window contains no rows at all. Series must be
// empty (no series, no NaN totals); the request should not error.
// Charts depend on this shape to render the empty-state copy
// without a special-case for "missing series" vs "explicitly
// empty".
func TestQueryAnalytics_TwoDimEmptyResult(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		// Custom range strictly in the future → guaranteed zero rows.
		now := time.Now().UTC()
		resp, err := s.QueryAnalytics(context.Background(), AnalyticsParams{
			Metric:           "tokens",
			GroupBy:          "parent_session_id",
			GroupBySecondary: "agent_role",
			Range:            "custom",
			From:             now.Add(24 * time.Hour),
			To:               now.Add(48 * time.Hour),
			Granularity:      "day",
		})
		if err != nil {
			t.Fatalf("QueryAnalytics empty: %v", err)
		}
		if len(resp.Series) != 0 {
			t.Errorf("expected 0 series in empty window; got %d", len(resp.Series))
		}
		if resp.Totals.GrandTotal != 0 {
			t.Errorf("expected grand_total=0 in empty window; got %v", resp.Totals.GrandTotal)
		}
	})
}

// TestQueryAnalytics_ConcurrentRequestsAreSafe runs the 2-dim path
// from many goroutines simultaneously. The store has been shared-
// pool-safe since v0.1.0 but the new query-builder branches add
// shared mutable state (filterArgs, fromClause string-building) that
// must not be touched outside per-call locals. A regression here
// would manifest as randomly mis-bucketed rows or a crash under
// load — neither shows up in single-threaded tests.
func TestQueryAnalytics_ConcurrentRequestsAreSafe(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {

		now := time.Now().UTC()
		params := AnalyticsParams{
			Metric:           "tokens",
			GroupBy:          "parent_session_id",
			GroupBySecondary: "agent_role",
			Range:            "custom",
			From:             now.Add(-1 * time.Hour),
			To:               now,
			Granularity:      "day",
		}

		const goroutines = 8
		const iterations = 5
		var wg sync.WaitGroup
		errCh := make(chan error, goroutines*iterations)
		for i := 0; i < goroutines; i++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for j := 0; j < iterations; j++ {
					if _, err := s.QueryAnalytics(context.Background(), params); err != nil {
						errCh <- err
						return
					}
				}
			}()
		}
		wg.Wait()
		close(errCh)
		for err := range errCh {
			if err != nil {
				t.Errorf("concurrent QueryAnalytics: %v", err)
			}
		}
	})
}

// TestAppendBreakdownPoint_SumInvariant covers the in-memory fold
// loop that turns SQL rows into the breakdown shape. Pure unit test
// — no DB needed. Catches off-by-one regressions in the "append to
// existing point vs start a new one" branch.
func TestAppendBreakdownPoint_SumInvariant(t *testing.T) {
	bucket1 := time.Date(2026, 5, 1, 0, 0, 0, 0, time.UTC)
	bucket2 := time.Date(2026, 5, 2, 0, 0, 0, 0, time.UTC)
	series := &AnalyticsSeries{Dimension: "p1"}
	appendBreakdownPoint(series, bucket1, dayLabel, "Researcher", 100)
	appendBreakdownPoint(series, bucket1, dayLabel, "Writer", 50)
	appendBreakdownPoint(series, bucket2, dayLabel, "Researcher", 25)
	if len(series.Data) != 2 {
		t.Fatalf("expected 2 DataPoints; got %d", len(series.Data))
	}
	if series.Data[0].Value != 150 {
		t.Errorf("bucket1 Value=%v, want 150 (100+50)", series.Data[0].Value)
	}
	if len(series.Data[0].Breakdown) != 2 {
		t.Errorf("bucket1 breakdown len=%d, want 2", len(series.Data[0].Breakdown))
	}
	if series.Data[1].Value != 25 {
		t.Errorf("bucket2 Value=%v, want 25", series.Data[1].Value)
	}
	if len(series.Data[1].Breakdown) != 1 {
		t.Errorf("bucket2 breakdown len=%d, want 1", len(series.Data[1].Breakdown))
	}
}

// seedSessionRow inserts one closed session with optional parent,
// role and context for the analytics tests below. tokens lands on
// sessions.tokens_used, which the sub-agent metrics read.
func seedSessionRow(
	t *testing.T, s *Store, sessionID, agentID, flavor string,
	parentID, role *string, contextJSON string, startedAt time.Time, tokens int,
) {
	t.Helper()
	ctx := context.Background()
	if _, err := s.db.ExecContext(ctx, `
		INSERT INTO sessions (
			session_id, agent_id, flavor, state, started_at, last_seen_at,
			tokens_used, agent_type, client_type, parent_session_id,
			agent_role, context
		) VALUES (
			$1, $2, $3, 'closed', $4, $4,
			$5, 'production', 'flightdeck_sensor', $6,
			$7, $8
		)
	`, sessionID, agentID, flavor, startedAt, tokens, parentID, role, contextJSON); err != nil {
		t.Fatalf("seed session %s: %v", sessionID, err)
	}
	t.Cleanup(func() {
		_, _ = s.db.ExecContext(ctx, `DELETE FROM events WHERE session_id = $1`, sessionID)
		_, _ = s.db.ExecContext(ctx, `DELETE FROM sessions WHERE session_id = $1`, sessionID)
	})
}

// TestQueryAnalytics_SubagentMetricsAcceptFrameworkDimension pins the
// sub-agent query path's FROM clause: the framework dimension projects
// the “fw“ alias of a LATERAL unnest, and without that join every
// sub-agent metric grouped by framework failed with "column fw does
// not exist".
func TestQueryAnalytics_SubagentMetricsAcceptFrameworkDimension(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {

		ctx := context.Background()
		now := time.Now().UTC().Truncate(time.Millisecond)
		flavor := "test-subagent-framework-" + randomUUID(t)[:8]
		agentID := randomUUID(t)
		seedAgent(t, s, agentID, now.Add(-2*time.Hour), now.Add(-30*time.Minute), 2, 300)
		parentID := randomUUID(t)
		childID := randomUUID(t)
		researcher := "Researcher"
		seedSessionRow(t, s, parentID, agentID, flavor, nil, nil,
			`{"frameworks": ["langgraph/0.6.11"]}`, now.Add(-40*time.Minute), 100)
		seedSessionRow(t, s, childID, agentID, flavor, &parentID, &researcher,
			`{"frameworks": ["langgraph/0.6.11"]}`, now.Add(-39*time.Minute), 200)

		for _, metric := range []string{
			"parent_token_sum", "child_token_sum", "child_count", "parent_to_first_child_latency_ms",
		} {
			resp, err := s.QueryAnalytics(ctx, AnalyticsParams{
				Metric: metric, GroupBy: "framework", Range: "custom",
				From: now.Add(-time.Hour), To: now, Granularity: "day",
				FilterFlavor: flavor,
			})
			if err != nil {
				t.Fatalf("%s grouped by framework: %v", metric, err)
			}
			if len(resp.Series) != 1 || resp.Series[0].Dimension != "langgraph" {
				t.Fatalf("%s: expected one series for langgraph, got %+v", metric, resp.Series)
			}
		}
		// Two-dim shape with framework as the secondary axis takes the
		// same join.
		if _, err := s.QueryAnalytics(ctx, AnalyticsParams{
			Metric: "child_count", GroupBy: "flavor", GroupBySecondary: "framework",
			Range: "custom", From: now.Add(-time.Hour), To: now, Granularity: "day",
			FilterFlavor: flavor,
		}); err != nil {
			t.Fatalf("child_count flavor x framework: %v", err)
		}
	})
}

// TestQueryAnalytics_FrameworkDimensionGroupsByLabel pins one series per
// framework whatever its version and however it was detected: the
// sensor's init-time detection stores a versioned entry
// (`langchain/1.6.10`), its detection after init() a bare one
// (`langchain`), and both count under `langchain`, once per
// session even when a session lists the label twice.
func TestQueryAnalytics_FrameworkDimensionGroupsByLabel(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {

		ctx := context.Background()
		now := time.Now().UTC().Truncate(time.Millisecond)
		flavor := "test-framework-label-" + randomUUID(t)[:8]
		agentID := randomUUID(t)
		seedAgent(t, s, agentID, now.Add(-2*time.Hour), now.Add(-30*time.Minute), 5, 500)
		for i, contextJSON := range []string{
			`{"frameworks": ["langchain/1.6.10"]}`,
			`{"frameworks": ["langchain"]}`,
			`{"frameworks": ["claude_agent_sdk/0.2.168", "langchain/1.4.4"]}`,
			`{"frameworks": ["langchain/1.0.0", "langchain"]}`,
			`{}`,
		} {
			seedSessionRow(t, s, randomUUID(t), agentID, flavor, nil, nil, contextJSON,
				now.Add(-time.Duration(40-i)*time.Minute), 100)
		}

		resp, err := s.QueryAnalytics(ctx, AnalyticsParams{
			Metric: "sessions", GroupBy: "framework", Range: "custom",
			From: now.Add(-time.Hour), To: now, Granularity: "day",
			FilterFlavor: flavor,
		})
		if err != nil {
			t.Fatalf("sessions grouped by framework: %v", err)
		}
		got := map[string]float64{}
		for _, series := range resp.Series {
			got[series.Dimension] = series.Total
		}
		want := map[string]float64{"langchain": 4, "claude_agent_sdk": 1, "unknown": 1}
		if len(got) != len(want) {
			t.Fatalf("series = %v, want %v", got, want)
		}
		for dim, total := range want {
			if got[dim] != total {
				t.Errorf("series %q total = %v, want %v (all series: %v)", dim, got[dim], total, got)
			}
		}

		// The same labels on the secondary axis, which needs the framework
		// unnest in its FROM clause whatever the primary is: a sessions
		// metric (flavor x framework) and an events metric (model x
		// framework, the events joined to their sessions).
		for _, primary := range []string{"flavor", "model"} {
			metric := "sessions"
			if primary == "model" {
				metric = "tokens"
			}
			two, err := s.QueryAnalytics(ctx, AnalyticsParams{
				Metric: metric, GroupBy: primary, GroupBySecondary: "framework",
				Range: "custom", From: now.Add(-time.Hour), To: now, Granularity: "day",
				FilterFlavor: flavor,
			})
			if err != nil {
				t.Fatalf("%s grouped by %s x framework: %v", metric, primary, err)
			}
			if primary != "flavor" {
				continue // no events were seeded; the query must only run
			}
			keys := map[string]float64{}
			for _, series := range two.Series {
				for _, point := range series.Data {
					for _, bucket := range point.Breakdown {
						keys[bucket.Key] += bucket.Value
					}
				}
			}
			for dim, total := range want {
				if keys[dim] != total {
					t.Errorf("%s x framework: bucket %q = %v, want %v (all: %v)", primary, dim, keys[dim], total, keys)
				}
			}
		}
	})
}

// TestQueryAnalytics_SubagentLatencySkipsChildlessParents pins the
// latency metric's behaviour on a bucket that mixes a childless
// session with a real parent: the childless row contributes no
// NULL to the average (which previously broke the scan with "cannot
// scan NULL into *float64") and the average reflects the real
// parent only.
func TestQueryAnalytics_SubagentLatencySkipsChildlessParents(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {

		ctx := context.Background()
		now := time.Now().UTC().Truncate(time.Millisecond)
		flavor := "test-subagent-latency-" + randomUUID(t)[:8]
		agentID := randomUUID(t)
		seedAgent(t, s, agentID, now.Add(-2*time.Hour), now.Add(-30*time.Minute), 3, 300)
		lonerID := randomUUID(t)
		parentID := randomUUID(t)
		childID := randomUUID(t)
		writer := "Writer"
		seedSessionRow(t, s, lonerID, agentID, flavor, nil, nil, `{}`, now.Add(-45*time.Minute), 100)
		seedSessionRow(t, s, parentID, agentID, flavor, nil, nil, `{}`, now.Add(-40*time.Minute), 100)
		seedSessionRow(t, s, childID, agentID, flavor, &parentID, &writer, `{}`,
			now.Add(-40*time.Minute).Add(1500*time.Millisecond), 100)

		// The loner alone: no parent spawned anything, so the metric has
		// no series at all rather than a NULL row.
		resp, err := s.QueryAnalytics(ctx, AnalyticsParams{
			Metric: "parent_to_first_child_latency_ms", GroupBy: "flavor", Range: "custom",
			From: now.Add(-50 * time.Minute), To: now.Add(-42 * time.Minute), Granularity: "day",
			FilterFlavor: flavor,
		})
		if err != nil {
			t.Fatalf("latency over childless window: %v", err)
		}
		if len(resp.Series) != 0 {
			t.Fatalf("expected no series for a childless window, got %+v", resp.Series)
		}

		// Loner + parent in one bucket: the average is the parent's 1500ms.
		resp, err = s.QueryAnalytics(ctx, AnalyticsParams{
			Metric: "parent_to_first_child_latency_ms", GroupBy: "flavor", Range: "custom",
			From: now.Add(-time.Hour), To: now, Granularity: "day",
			FilterFlavor: flavor,
		})
		if err != nil {
			t.Fatalf("latency over mixed window: %v", err)
		}
		if len(resp.Series) != 1 || len(resp.Series[0].Data) != 1 {
			t.Fatalf("expected one series with one bucket, got %+v", resp.Series)
		}
		if got := resp.Series[0].Data[0].Value; got < 1499 || got > 1501 {
			t.Fatalf("expected ~1500ms latency, got %v", got)
		}
	})
}

// TestQueryAnalytics_SubagentMetricsUnderTheirParent pins what the
// sub-agent metrics count when one of the axes is parent_session_id: a
// parent's series holds that parent's own sub-agents, each under its
// role and with everything below it, whether or not they started
// sub-agents themselves.
func TestQueryAnalytics_SubagentMetricsUnderTheirParent(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		ctx := context.Background()
		now := testNow()
		// Midday of the day before, so every run is in one day bucket.
		base := now.Truncate(24 * time.Hour).Add(-12 * time.Hour)
		flavor := "test-under-parent-" + randomUUID(t)[:8]
		agentID := randomUUID(t)
		seedAgent(t, s, agentID, base, now, 11, 0)
		runAs := func(id string, parent *string, role string, after time.Duration, tokens int) string {
			var rolePtr *string
			if role != "" {
				rolePtr = &role
			}
			seedSessionRow(t, s, id, agentID, flavor, parent, rolePtr, `{}`, base.Add(after), tokens)
			return id
		}
		run := func(parent *string, role string, after time.Duration, tokens int) string {
			return runAs(randomUUID(t), parent, role, after, tokens)
		}

		// flat's sub-agents have none of their own.
		flat := run(nil, "", 0, 1000)
		run(&flat, "Writer", 1500*time.Millisecond, 60)
		run(&flat, "Researcher", 4*time.Second, 40)
		// deep's first sub-agent started two.
		deep := run(nil, "", time.Minute, 5000)
		mid := run(&deep, "Researcher", time.Minute+2*time.Second, 100)
		run(&deep, "Writer", time.Minute+5*time.Second, 200)
		run(&deep, "Researcher", time.Minute+9*time.Second, 50)
		run(&mid, "Checker", time.Minute+2700*time.Millisecond, 30)
		run(&mid, "Writer", time.Minute+3*time.Second, 7)
		// twins started its two sub-agents in the same millisecond: the
		// one with the lower id is the first.
		twins := run(nil, "", 2*time.Minute, 10)
		ids := []string{randomUUID(t), randomUUID(t)}
		sort.Strings(ids)
		runAs(ids[0], &twins, "Writer", 2*time.Minute+250*time.Millisecond, 1)
		runAs(ids[1], &twins, "Researcher", 2*time.Minute+250*time.Millisecond, 2)

		query := func(metric, primary, secondary string, onlySubAgents bool) map[[2]string]float64 {
			t.Helper()
			resp, err := s.QueryAnalytics(ctx, AnalyticsParams{
				Metric: metric, GroupBy: primary, GroupBySecondary: secondary,
				Range: "custom", From: base.Add(-time.Hour), To: base.Add(time.Hour), Granularity: "day",
				FilterFlavor: flavor, FilterIsSubAgent: onlySubAgents,
			})
			if err != nil {
				t.Fatalf("%s by %s,%s: %v", metric, primary, secondary, err)
			}
			got := map[[2]string]float64{}
			for _, series := range resp.Series {
				if secondary == "" {
					got[[2]string{series.Dimension, ""}] = math.Round(series.Total)
					continue
				}
				for _, point := range series.Data {
					for _, seg := range point.Breakdown {
						got[[2]string{series.Dimension, seg.Key}] += math.Round(seg.Value)
					}
				}
			}
			return got
		}

		for metric, want := range map[string]map[[2]string]float64{
			// A sub-agent's own tokens and those of the runs below it.
			"child_token_sum": {
				{flat, "Writer"}: 60, {flat, "Researcher"}: 40,
				{deep, "Researcher"}: 100 + 30 + 7 + 50, {deep, "Writer"}: 200,
				{mid, "Checker"}: 30, {mid, "Writer"}: 7,
				{twins, "Writer"}: 1, {twins, "Researcher"}: 2,
			},
			// Direct sub-agents only.
			"child_count": {
				{flat, "Writer"}: 1, {flat, "Researcher"}: 1,
				{deep, "Researcher"}: 2, {deep, "Writer"}: 1,
				{mid, "Checker"}: 1, {mid, "Writer"}: 1,
				{twins, "Writer"}: 1, {twins, "Researcher"}: 1,
			},
			// One value per parent, under the role of its first sub-agent.
			"parent_to_first_child_latency_ms": {
				{flat, "Writer"}: 1500, {deep, "Researcher"}: 2000,
				{mid, "Checker"}: 700, {twins, "Writer"}: 250,
			},
		} {
			perParent, swapped := map[[2]string]float64{}, map[[2]string]float64{}
			for k, v := range want {
				perParent[[2]string{k[0], ""}] += v
				swapped[[2]string{k[1], k[0]}] = v
			}
			if got := query(metric, "parent_session_id", "agent_role", true); !reflect.DeepEqual(got, want) {
				t.Errorf("%s by parent and role = %v, want %v", metric, got, want)
			}
			if got := query(metric, "agent_role", "parent_session_id", true); !reflect.DeepEqual(got, swapped) {
				t.Errorf("%s by role and parent = %v, want %v", metric, got, swapped)
			}
			if got := query(metric, "parent_session_id", "", true); !reflect.DeepEqual(got, perParent) {
				t.Errorf("%s by parent = %v, want %v", metric, got, perParent)
			}
		}

		// The runs without a parent stay together in (root), each counted
		// as the parent it is.
		for metric, want := range map[string]float64{
			"child_token_sum":                  60 + 40 + 100 + 30 + 7 + 50 + 200 + 1 + 2,
			"child_count":                      2 + 3 + 2,
			"parent_to_first_child_latency_ms": (1500 + 2000 + 250) / 3,
		} {
			if got := query(metric, "parent_session_id", "", false)[[2]string{"(root)", ""}]; got != want {
				t.Errorf("%s of the runs without a parent = %v, want %v", metric, got, want)
			}
		}
	})
}

// TestQueryAnalytics_PeriodChangeComparesPreviousWindow pins
// period_change_pct against changes worked out by hand: the previous
// window is read with the same joins, filters and prices as the
// requested one, so a run with two frameworks counts under each in both.
func TestQueryAnalytics_PeriodChangeComparesPreviousWindow(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {

		ctx := context.Background()
		// Noon, so neither window crosses midnight and each is one bucket.
		now := time.Now().UTC().Truncate(24 * time.Hour).Add(-12 * time.Hour)
		flavor := "test-period-change-" + randomUUID(t)[:8]
		agentID := randomUUID(t)
		seedAgent(t, s, agentID, now.Add(-3*time.Hour), now.Add(-30*time.Minute), 2, 650)
		one, two := randomUUID(t), randomUUID(t)
		seedSessionRow(t, s, one, agentID, flavor, nil, nil, `{}`, now.Add(-90*time.Minute), 400)
		seedSessionRow(t, s, two, agentID, flavor, nil, nil,
			`{"frameworks": ["langchain/0.3.1", "crewai/0.5", "langchain/0.2"]}`, now.Add(-90*time.Minute), 250)
		// The events name a model the test prices itself, so estimated
		// cost does not depend on what the shared model_pricing table holds.
		model := flavor + "-model"
		seedPrice(t, s, model, 3, 15)
		previous, current := now.Add(-90*time.Minute), now.Add(-30*time.Minute)
		event := func(session, eventType string, in, out int, at time.Time) {
			t.Helper()
			if _, err := s.db.ExecContext(ctx, `
				INSERT INTO events (
					id, session_id, flavor, event_type, model, tokens_total,
					tokens_input, tokens_output, latency_ms, occurred_at, has_content,
					billing_mode
				) VALUES (
					gen_random_uuid(), $1, $2, $3, $4,
					CAST($5 AS INTEGER) + CAST($6 AS INTEGER), CAST($5 AS INTEGER), CAST($6 AS INTEGER), 250, $7, false, 'metered'
				)
			`, session, flavor, eventType, model, in, out, at); err != nil {
				t.Fatalf("seed event: %v", err)
			}
		}
		// Tokens: 100 then 300 in the first run, 50 then 200 in the
		// second. Cost in units of 1e-6 USD: 300 then 900, and 150 then
		// 100 * 3 + 100 * 15 = 1,800.
		event(one, "post_call", 100, 0, previous)
		event(one, "post_call", 300, 0, current)
		event(two, "post_call", 50, 0, previous)
		event(two, "post_call", 100, 100, current)
		// Policy events: 1 then 1 in the first run, 1 then 4 in the second.
		event(one, "policy_warn", 0, 0, previous)
		event(one, "policy_block", 0, 0, current)
		event(two, "policy_warn", 0, 0, previous)
		for range 4 {
			event(two, "policy_degrade", 0, 0, current)
		}

		change := func(before, after float64) float64 { return (after - before) / before * 100 }
		for metric, want := range map[string]struct{ plain, framework float64 }{
			"tokens":         {change(150, 500), change(100+2*50, 300+2*200)},
			"estimated_cost": {change(450, 2700), change(300+2*150, 900+2*1800)},
			"policy_events":  {change(2, 5), change(1+2*1, 1+2*4)},
			// The same latency in both windows: no change.
			"latency_avg": {0, 0},
			"latency_p95": {0, 0},
		} {
			for _, by := range []struct{ dim, second string }{
				{"flavor", ""}, {"model", ""}, {"framework", ""}, {"host", ""}, {"agent_role", ""},
				{"model", "framework"}, {"framework", "model"}, {"flavor", "agent_role"},
			} {
				resp, err := s.QueryAnalytics(ctx, AnalyticsParams{
					Metric: metric, GroupBy: by.dim, GroupBySecondary: by.second, Range: "custom",
					From: now.Add(-time.Hour), To: now, Granularity: "day",
					FilterFlavor: flavor,
				})
				if err != nil {
					t.Fatalf("%s by %s,%s: %v", metric, by.dim, by.second, err)
				}
				expected := want.plain
				if by.dim == "framework" || by.second == "framework" {
					expected = want.framework
				}
				if got := resp.Totals.PeriodChangePct; math.Abs(got-expected) > 1e-6 {
					t.Errorf("%s by %s,%s: change = %v%%, want %v%%", metric, by.dim, by.second, got, expected)
				}
			}
		}
	})
}

// seedPrice inserts a direct-platform model_pricing row for model and
// removes it after the test.
func seedPrice(t *testing.T, s *Store, model string, input, output float64) {
	t.Helper()
	ctx := context.Background()
	if _, err := s.db.ExecContext(ctx, `
		INSERT INTO model_pricing (model_id, platform, provider, input, output, cache_read,
			cache_write_5m, cache_write_1h, source)
		VALUES ($1, 'direct', 'other', $2, $3, $2, $2, $2, 'override')`,
		model, input, output); err != nil {
		t.Fatalf("seed price for %s: %v", model, err)
	}
	t.Cleanup(func() {
		_, _ = s.db.ExecContext(ctx, `DELETE FROM model_pricing WHERE model_id = $1`, model)
	})
}
