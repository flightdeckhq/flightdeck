package store

import (
	"context"
	"fmt"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// The queries the scale check rewrote, in the shape they had before,
// run beside the current ones on a seeded history: the rewrite must
// return the same rows, in the same order, on both backends.

// seededStore is a store on a history of a few thousand events written
// by storagetest.SeedScale, in a database of its own.
func seededStore(t *testing.T, b storage.Backend) (*Store, *storagetest.ScaleStats) {
	t.Helper()
	db := storagetest.OpenIsolated(t, b)
	stats, err := storagetest.SeedScale(context.Background(), db, storagetest.ScaleSpec{
		Events: 800, Seed: 11, End: time.Date(2026, 11, 20, 12, 0, 0, 0, time.UTC),
	})
	if err != nil {
		t.Fatal(err)
	}
	return New(db, storage.NewBus(db)), stats
}

// recentSessionsBeforeRewrite is GetRecentSessionsByAgentIDs' query as
// it was: every per-run column computed for every run of the agents,
// before the rank filter.
func (s *Store) recentSessionsBeforeRewrite() string {
	return `
		SELECT
			t.session_id, t.flavor, t.agent_type, t.agent_id,
			t.agent_name, t.client_type, t.host, t.model, t.framework,
			t.state,
			t.started_at, t.ended_at, t.last_seen_at, t.tokens_used,
			t.token_limit, t.capture_enabled,
			t.parent_session_id, t.parent_agent_id, t.agent_role,
			` + s.closeReasonsSQL("t.session_key") + ` AS close_reasons
		FROM (
			SELECT
				s.session_id AS session_key,
				CAST(s.session_id AS TEXT) AS session_id,
				s.flavor, s.agent_type,
				CAST(s.agent_id AS TEXT) AS agent_id,
				s.agent_name, s.client_type, s.host, s.model, s.framework,
				s.state, s.started_at, s.ended_at, s.last_seen_at, s.tokens_used,
				s.token_limit,
				` + captureEnabledSQL("s.session_id") + ` AS capture_enabled,
				CAST(s.parent_session_id AS TEXT) AS parent_session_id,
				CAST(parent_s.agent_id AS TEXT) AS parent_agent_id,
				s.agent_role,
				ROW_NUMBER() OVER (
					PARTITION BY s.agent_id
					ORDER BY s.started_at DESC, s.session_id ASC
				) AS rn
			FROM sessions s
			LEFT JOIN sessions parent_s
				ON parent_s.session_id = s.parent_session_id
			WHERE ` + s.d.InUUIDArray("s.agent_id", "$1") + `
		) t
		WHERE t.rn <= $2
		ORDER BY t.agent_id, t.started_at DESC, t.session_id ASC
	`
}

func TestRecentSessionsRewrite_ReturnsTheSameRows(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			s, stats := seededStore(t, b)
			ctx := context.Background()
			var ids []string
			rows, err := s.reader().QueryContext(ctx, `SELECT CAST(agent_id AS TEXT) FROM agents ORDER BY agent_id`)
			if err != nil {
				t.Fatal(err)
			}
			for rows.Next() {
				var id string
				if err := rows.Scan(&id); err != nil {
					t.Fatal(err)
				}
				ids = append(ids, id)
			}
			_ = rows.Close()
			if len(ids) != stats.Agents || len(ids) < 10 {
				t.Fatalf("%d agents, want the seeded %d", len(ids), stats.Agents)
			}

			// The seed re-attaches one Claude Code run in ten, which can be
			// none of so few: one agent's newest run is re-attached here.
			newest, err := s.GetRecentSessionsByAgentIDs(ctx, ids[:1], 1)
			if err != nil || len(newest[ids[0]]) != 1 {
				t.Fatalf("the newest run of %s: %v, %v", ids[0], newest, err)
			}
			for i := range 2 {
				run := newest[ids[0]][0]
				if _, err := s.db.ExecContext(ctx, `INSERT INTO session_attachments (id, session_id, attached_at) VALUES ($1, $2, $3)`,
					randomUUID(t), run.SessionID, run.StartedAt.Add(time.Duration(i+1)*time.Minute)); err != nil {
					t.Fatal(err)
				}
			}

			for _, perAgent := range []int{1, RecentSessionsPerAgent, 50} {
				got, err := s.GetRecentSessionsByAgentIDs(ctx, ids, perAgent)
				if err != nil {
					t.Fatal(err)
				}
				want := map[string][]RecentSession{}
				old, err := s.reader().QueryContext(ctx, s.recentSessionsBeforeRewrite(), s.d.ArrayArg(ids), perAgent)
				if err != nil {
					t.Fatal(err)
				}
				n := 0
				for old.Next() {
					var r RecentSession
					var closeReasons jsonStrings
					if err := old.Scan(
						&r.SessionID, &r.Flavor, &r.AgentType, &r.AgentID,
						&r.AgentName, &r.ClientType, &r.Host, &r.Model,
						&r.Framework, &r.State,
						&r.StartedAt, &r.EndedAt, &r.LastSeenAt, &r.TokensUsed,
						&r.TokenLimit, &r.CaptureEnabled,
						&r.ParentSessionID, &r.ParentAgentID, &r.AgentRole,
						&closeReasons,
					); err != nil {
						t.Fatal(err)
					}
					r.CloseReasons = closeReasons.strings()
					want[*r.AgentID] = append(want[*r.AgentID], r)
					n++
				}
				_ = old.Close()
				if n == 0 {
					t.Fatal("the old query returned no rows")
				}
				// The old query had no attachments and no end reason: each
				// run's own history and its newest end, one read per run,
				// are what the batched reads must equal.
				reattached, ended, withReason := 0, 0, 0
				for _, runs := range want {
					for i := range runs {
						all, err := s.GetSessionAttachments(ctx, runs[i].SessionID)
						if err != nil {
							t.Fatal(err)
						}
						if len(all) > 0 {
							reattached++
						}
						runs[i].Attachments = append([]time.Time{}, all[max(0, len(all)-MaxListedAttachments):]...)

						newest, err := s.GetEvents(ctx, EventsParams{
							SessionID: runs[i].SessionID, EventTypes: []string{"session_end"}, Order: "desc", Limit: 1,
						})
						if err != nil {
							t.Fatal(err)
						}
						for _, e := range newest.Events {
							ended++
							if reason, ok := e.Payload["end_reason"].(string); ok {
								withReason++
								runs[i].EndReason = reason
							}
						}
					}
				}
				if reattached == 0 {
					t.Fatal("no run was re-attached")
				}
				if withReason == 0 || withReason == ended {
					t.Fatalf("%d of %d newest ends name a reason, want some with one and some without", withReason, ended)
				}
				if !reflect.DeepEqual(got, want) {
					t.Errorf("perAgent=%d: the rewritten query returns other rows than the old one", perAgent)
				}
			}
		})
	}
}

// facetBeforeRewrite is a facet as it was: a grouped scan of the window
// of its own, every event joined to its run when the value is the run's.
func facetBeforeRewrite(expr, filtered string, ofRun bool) string {
	join := ""
	if ofRun {
		join = "JOIN sessions s ON s.session_id = f.session_id"
	}
	return fmt.Sprintf(`
		SELECT v, COUNT(*) AS c FROM (
			SELECT %s AS v
			FROM %s f %s
		) d
		WHERE v IS NOT NULL AND v <> ''
		GROUP BY v
		ORDER BY c DESC, v ASC
		LIMIT %d
	`, expr, filtered, join, facetTopN)
}

func scanFacet(t *testing.T, s *Store, query string, args []any) []EventFacetValue {
	t.Helper()
	rows, err := s.reader().QueryContext(context.Background(), query, args...)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = rows.Close() }()
	out := []EventFacetValue{}
	for rows.Next() {
		var fv EventFacetValue
		if err := rows.Scan(&fv.Value, &fv.Count); err != nil {
			t.Fatal(err)
		}
		out = append(out, fv)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	return out
}

// roughenSeed gives a seeded history what SeedScale does not write:
// events without a model or a billing mode, calls on cloud platforms, a
// server name in the plugin's old spelling, and empty and null values.
func roughenSeed(t *testing.T, s *Store) {
	t.Helper()
	exec := func(query string, args ...any) {
		t.Helper()
		res, err := s.db.ExecContext(context.Background(), query, args...)
		if err != nil {
			t.Fatalf("%s: %v", query, err)
		}
		if n, _ := res.RowsAffected(); n == 0 {
			t.Fatalf("%s: changed no rows", query)
		}
	}
	id := "CAST(id AS TEXT)"
	exec(`UPDATE events SET model = NULL WHERE event_type = 'post_call' AND ` + id + ` LIKE '1%'`)
	exec(`UPDATE events SET billing_mode = NULL WHERE ` + id + ` LIKE '2%'`)
	exec(`UPDATE events SET platform = 'bedrock' WHERE event_type = 'post_call' AND ` + id + ` LIKE '3%'`)
	exec(`UPDATE events SET platform = 'vertex' WHERE event_type = 'post_call' AND ` + id + ` LIKE '4%'`)
	exec(`UPDATE events SET model = '' WHERE event_type = 'post_call' AND ` + id + ` LIKE '5%'`)
	exec(`UPDATE events SET payload = '{"server_name":"plugin_acme_fs"}' WHERE event_type = 'mcp_tool_call' AND ` + id + ` < '8'`)
	exec(`UPDATE events SET payload = '{"error":null,"terminal":null,"server_name":""}' WHERE event_type = 'tool_call' AND ` + id + ` LIKE '7%'`)
	sid := "CAST(session_id AS TEXT)"
	exec(`UPDATE sessions SET context = '{"os":null,"arch":"","user":"root"}' WHERE ` + sid + ` LIKE '1%'`)
	exec(`UPDATE sessions SET context = NULL WHERE ` + sid + ` LIKE '2%'`)
}

func TestEventFacetsRewrite_ReturnsTheSameCounts(t *testing.T) {
	end := time.Date(2026, 11, 20, 12, 0, 0, 0, time.UTC)
	year := end.Add(-365 * 24 * time.Hour)
	// How many facets have values, at least, so that a comparison of
	// empty lists cannot pass for one of counts.
	const most, some = 17, 6
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			s, _ := seededStore(t, b)
			roughenSeed(t, s)
			for _, c := range []struct {
				name     string
				params   EventsParams
				nonEmpty int
			}{
				{"year", EventsParams{From: year, To: end}, most},
				{"30 days", EventsParams{From: end.Add(-30 * 24 * time.Hour), To: end}, some},
				{"flavor", EventsParams{From: year, To: end, Flavor: "claude-code"}, some},
				{"event types", EventsParams{From: year, To: end, EventTypes: []string{"post_call", "tool_call"}}, some},
				{"query", EventsParams{From: year, To: end, Query: "claude"}, some},
				{"context filter", EventsParams{From: year, To: end, OSValues: []string{"Linux"}, Users: []string{"root", "svc-agents"}}, some},
				{"framework filter", EventsParams{From: year, To: end, Frameworks: []string{"crewai"}}, some},
				{"empty window", EventsParams{From: end.Add(time.Hour), To: end.Add(2 * time.Hour)}, 0},
			} {
				t.Run(c.name, func(t *testing.T) {
					got, err := s.GetEventFacets(context.Background(), c.params)
					if err != nil {
						t.Fatal(err)
					}
					conditions, args := s.buildEventsWhere(c.params)
					filtered := fmt.Sprintf("(SELECT * FROM events WHERE %s)", strings.Join(conditions, " AND "))
					exprs := s.eventFacetExprs()
					if len(exprs) != len(eventFacetDims) {
						t.Errorf("%d facet expressions for %d facets", len(exprs), len(eventFacetDims))
					}
					nonEmpty := 0
					for _, dim := range eventFacetDims {
						values := *dim.dest(got)
						want := scanFacet(t, s, facetBeforeRewrite(exprs[dim.name], filtered, dim.ofRun), args)
						if len(want) > 0 {
							nonEmpty++
						}
						if !reflect.DeepEqual(values, want) {
							t.Errorf("facet %s = %v, the old query gives %v", dim.name, values, want)
						}
					}
					if nonEmpty < c.nonEmpty || (c.nonEmpty == 0 && nonEmpty > 0) {
						t.Errorf("%d facets have values, want %d", nonEmpty, c.nonEmpty)
					}
				})
			}
		})
	}
}

// contextFacetsBeforeRewrite is GetContextFacets' query as it was: every
// key of every session's context, uncapped.
func contextFacetsBeforeRewrite(b storage.Backend) string {
	if b == storage.SQLite {
		return `
		WITH context_pairs AS (
			SELECT kv.key AS key, kv.value AS value, kv.type AS type
			FROM sessions, json_each(sessions.context) AS kv
			WHERE sessions.context IS NOT NULL
		),
		expanded AS (
			SELECT cp.key AS key, el.value AS val
			FROM context_pairs cp, json_each(cp.value) AS el
			WHERE cp.type = 'array'
			UNION ALL
			SELECT cp.key AS key,
			       CASE cp.type WHEN 'true' THEN 'true' WHEN 'false' THEN 'false'
			            ELSE CAST(cp.value AS TEXT) END AS val
			FROM context_pairs cp
			WHERE cp.type <> 'array'
		)
		SELECT key, val AS value, COUNT(*) AS count
		FROM expanded
		WHERE val IS NOT NULL
		GROUP BY key, val
		ORDER BY key ASC, count DESC, val ASC`
	}
	return `
		WITH context_pairs AS (
			SELECT key, value
			FROM sessions, jsonb_each(context)
			WHERE context IS NOT NULL
		)
		SELECT key, val AS value, COUNT(*) AS count
		FROM context_pairs,
		     LATERAL (
		         SELECT jsonb_array_elements_text(value) AS val
		         WHERE jsonb_typeof(value) = 'array'
		         UNION ALL
		         SELECT value #>> '{}' AS val
		         WHERE jsonb_typeof(value) <> 'array'
		     ) expanded
		WHERE val IS NOT NULL
		GROUP BY key, val
		ORDER BY key ASC, count DESC, val ASC`
}

// The nine keys' counts are the old query's, which also listed the
// per-run keys.
func TestContextFacetsRewrite_ReturnsTheSameCounts(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			s, _ := seededStore(t, b)
			roughenSeed(t, s)
			ctx := context.Background()
			got, err := s.GetContextFacets(ctx)
			if err != nil {
				t.Fatal(err)
			}
			rows, err := s.reader().QueryContext(ctx, contextFacetsBeforeRewrite(b))
			if err != nil {
				t.Fatal(err)
			}
			defer func() { _ = rows.Close() }()
			old := map[string][]ContextFacetValue{}
			for rows.Next() {
				var key string
				var v ContextFacetValue
				if err := rows.Scan(&key, &v.Value, &v.Count); err != nil {
					t.Fatal(err)
				}
				old[key] = append(old[key], v)
			}
			if err := rows.Err(); err != nil {
				t.Fatal(err)
			}
			if len(old["pid"]) < 20 || len(old["frameworks"]) == 0 {
				t.Errorf("the old query lists %d process ids and %d frameworks; the seed lacks what clients send",
					len(old["pid"]), len(old["frameworks"]))
			}
			want := map[string][]ContextFacetValue{}
			for _, key := range runtimeContextKeys {
				values := old[key]
				if len(values) == 0 {
					t.Errorf("no seeded run has %s", key)
					continue
				}
				want[key] = values[:min(len(values), facetTopN)]
			}
			if !reflect.DeepEqual(got, want) {
				t.Errorf("context facets = %v, the old query gives %v", got, want)
			}
		})
	}
}
