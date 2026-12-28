package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"testing"
	"time"
)

// TestRunRows_EndReason covers the end_reason of the run rows of both
// listings (GetSessions and the fleet's recent sessions): the reason of
// the run's newest session_end, whatever order the ends were stored in,
// and no field at all for a run without an end or whose newest end names
// no reason. A parent row include_parents adds has it too.
func TestRunRows_EndReason(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		ctx := context.Background()
		now := testNow()
		agentID := randomUUID(t)
		flavor := "test-end-reason-" + agentID[:8]
		seedAgent(t, s, agentID, now.Add(-time.Hour), now, 0, 0)

		var ids []string
		// Registered after seedAgent's cleanup, so it runs first: the
		// events go before the sessions they reference.
		t.Cleanup(func() {
			_, _ = s.db.ExecContext(ctx, `DELETE FROM events WHERE `+s.d.InUUIDArray("session_id", "$1"), s.d.ArrayArg(ids))
		})
		want := map[string]string{}
		seedRun := func(state, reason string, startedAt time.Time, parent *string) string {
			t.Helper()
			id := randomUUID(t)
			if _, err := s.db.ExecContext(ctx, `
				INSERT INTO sessions (
					session_id, agent_id, flavor, state,
					started_at, last_seen_at, tokens_used,
					agent_type, client_type, parent_session_id
				) VALUES ($1, $2, $3, $4, $5, $5, 0, 'coding', 'claude_code', $6)
			`, id, agentID, flavor, state, startedAt, parent); err != nil {
				t.Fatalf("seed session: %v", err)
			}
			ids = append(ids, id)
			want[id] = reason
			return id
		}
		event := func(eventID, sessionID, eventType, payload string, at time.Time) {
			t.Helper()
			if _, err := s.db.ExecContext(ctx, `
				INSERT INTO events (id, session_id, flavor, event_type, payload, occurred_at)
				VALUES ($1, $2, $3, $4, $5, $6)
			`, eventID, sessionID, flavor, eventType, payload, at); err != nil {
				t.Fatalf("seed event: %v", err)
			}
		}
		end := func(sessionID, payload string, at time.Time) {
			t.Helper()
			event(randomUUID(t), sessionID, "session_end", payload, at)
		}
		early, late := now.Add(-20*time.Minute), now.Add(-10*time.Minute)

		// The parent started before the page's window, its child in it.
		parent := seedRun("closed", "interrupted", now.Add(-48*time.Hour), nil)
		end(parent, `{"end_reason": "interrupted"}`, now.Add(-47*time.Hour))
		child := seedRun("closed", "clear", now.Add(-30*time.Minute), &parent)
		end(child, `{"close_reason": "normal_exit", "end_reason": "clear"}`, late)
		// Only an end's reason counts, not one another event carries.
		event(randomUUID(t), child, "tool_call", `{"end_reason": "not an end"}`, now)

		noEnd := seedRun("active", "", now.Add(-30*time.Minute), nil)
		event(randomUUID(t), noEnd, "tool_call", `{"end_reason": "not an end"}`, late)
		unnamed := seedRun("closed", "", now.Add(-30*time.Minute), nil)
		end(unnamed, `{"close_reason": "normal_exit"}`, late)
		empty := seedRun("closed", "", now.Add(-30*time.Minute), nil)
		end(empty, `{"end_reason": ""}`, late)

		// Ended, resumed and ended again: the later end's, also when it
		// was stored first, and nothing when the later one names none.
		again := seedRun("closed", "logout", now.Add(-30*time.Minute), nil)
		end(again, `{"end_reason": "logout"}`, late)
		end(again, `{"end_reason": "interrupted"}`, early)
		finished := seedRun("closed", "", now.Add(-30*time.Minute), nil)
		end(finished, `{"end_reason": "interrupted"}`, early)
		end(finished, `{}`, late)
		// Resumed and still open: the end before the resume is the newest.
		resumed := seedRun("active", "clear", now.Add(-30*time.Minute), nil)
		end(resumed, `{"end_reason": "clear"}`, early)
		event(randomUUID(t), resumed, "session_start", `{}`, late)

		// Two ends at one time: the higher id, as GET /v1/events orders them.
		tied := seedRun("closed", "other", now.Add(-30*time.Minute), nil)
		tail := randomUUID(t)[1:]
		event("f"+tail, tied, "session_end", `{"end_reason": "other"}`, late)
		event("1"+tail, tied, "session_end", `{"end_reason": "logout"}`, late)

		check := func(listing, id, got string, row any) {
			t.Helper()
			if got != want[id] {
				t.Errorf("%s, run %s: end_reason %q, want %q", listing, id, got, want[id])
			}
			raw, err := json.Marshal(row)
			if err != nil {
				t.Fatal(err)
			}
			var wire map[string]json.RawMessage
			if err := json.Unmarshal(raw, &wire); err != nil {
				t.Fatal(err)
			}
			if _, present := wire["end_reason"]; present != (want[id] != "") {
				t.Errorf("%s, run %s: end_reason present is %v, want it only with a reason (%q)", listing, id, present, want[id])
			}
		}

		resp, err := s.GetSessions(ctx, SessionsParams{
			From: now.Add(-2 * time.Hour), AgentID: agentID, Limit: 100, IncludeParents: true,
		})
		if err != nil {
			t.Fatalf("GetSessions: %v", err)
		}
		if len(resp.Sessions) != len(want) {
			t.Errorf("GetSessions returned %d runs, want %d, the parent included", len(resp.Sessions), len(want))
		}
		for _, row := range resp.Sessions {
			check("GetSessions", row.SessionID, row.EndReason, row)
		}

		recent, err := s.GetRecentSessionsByAgentIDs(ctx, []string{agentID}, len(want))
		if err != nil {
			t.Fatalf("GetRecentSessionsByAgentIDs: %v", err)
		}
		if len(recent[agentID]) != len(want) {
			t.Errorf("recent sessions returned %d runs, want %d", len(recent[agentID]), len(want))
		}
		for _, row := range recent[agentID] {
			check("GetRecentSessionsByAgentIDs", row.SessionID, row.EndReason, row)
		}
	})
}

// countingQueryer counts the statements read through it.
type countingQueryer struct {
	queryer
	statements int
}

func (c *countingQueryer) QueryContext(ctx context.Context, query string, args ...any) (*sql.Rows, error) {
	c.statements++
	return c.queryer.QueryContext(ctx, query, args...)
}

// A listing's end reasons cost one statement whatever the number of its
// rows, and none for a page without rows.
func TestEndReasonsBySession_OneStatementPerListing(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		for _, c := range []struct{ rows, statements int }{{0, 0}, {1, 1}, {100, 1}} {
			ids := make([]string, c.rows)
			for i := range ids {
				ids[i] = randomUUID(t)
			}
			q := &countingQueryer{queryer: s.reader()}
			got, err := s.endReasonsBySession(context.Background(), q, ids)
			if err != nil || len(got) != 0 {
				t.Errorf("%d unknown runs: %v, %v; want no reasons", c.rows, got, err)
			}
			if q.statements != c.statements {
				t.Errorf("%d runs took %d statements, want %d", c.rows, q.statements, c.statements)
			}
		}
	})
}
