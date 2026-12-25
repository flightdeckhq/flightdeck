package store

import (
	"context"
	"encoding/json"
	"fmt"
	"testing"
	"time"
)

// TestGetSessions_AttachmentCount exercises the attachment_count
// correlated-subquery column added for the agent drawer Runs-tab
// attached pill. Seeds one agent with two sessions — one
// re-attached three times, one never re-attached — and asserts
// the listing projects the count per row.
func TestGetSessions_AttachmentCount(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		ctx := context.Background()
		now := time.Now().UTC().Truncate(time.Millisecond)

		agentID := randomUUID(t)
		seedAgent(t, s, agentID, now.Add(-time.Hour), now.Add(-10*time.Minute), 2, 200)

		attached := randomUUID(t)
		lone := randomUUID(t)
		flavor := "test-attachment-count-" + randomUUID(t)[:8]

		for _, sid := range []string{attached, lone} {
			if _, err := s.db.ExecContext(ctx, `
				INSERT INTO sessions (
					session_id, agent_id, flavor, state,
					started_at, last_seen_at, tokens_used,
					agent_type, client_type
				) VALUES (
					$1, $2, $3, 'closed',
					$4, $4, 100,
					'coding', 'flightdeck_sensor'
				)
			`, sid, agentID, flavor, now.Add(-30*time.Minute)); err != nil {
				t.Fatalf("seed session: %v", err)
			}
		}

		// Three re-attachments for the first session; none for the second.
		for i := 0; i < 3; i++ {
			if _, err := s.db.ExecContext(ctx, `
				INSERT INTO session_attachments (session_id, attached_at)
				VALUES ($1, $2)
			`, attached, now.Add(time.Duration(-25+i)*time.Minute)); err != nil {
				t.Fatalf("seed attachment %d: %v", i, err)
			}
		}

		resp, err := s.GetSessions(ctx, SessionsParams{
			From:    now.Add(-2 * time.Hour),
			To:      now,
			AgentID: agentID,
			Limit:   100,
		})
		if err != nil {
			t.Fatalf("GetSessions: %v", err)
		}

		byID := make(map[string]int, len(resp.Sessions))
		for _, row := range resp.Sessions {
			byID[row.SessionID] = row.AttachmentCount
		}
		if got, ok := byID[attached]; !ok {
			t.Fatalf("re-attached session missing from listing")
		} else if got != 3 {
			t.Errorf("attached session attachment_count=%d, want 3", got)
		}
		if got, ok := byID[lone]; !ok {
			t.Fatalf("lone session missing from listing")
		} else if got != 0 {
			t.Errorf("lone session attachment_count=%d, want 0", got)
		}
	})
}

// TestRunRows_Attachments covers the attachments field of the run rows
// of both listings (GetSessions and the fleet's recent sessions): an
// empty array for a run that was never re-attached, the times of a
// re-attached run oldest first whatever order they were written in, the
// newest MaxListedAttachments of a run with more, and a parent row that
// include_parents adds to the page.
func TestRunRows_Attachments(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		ctx := context.Background()
		now := time.Now().UTC().Truncate(time.Millisecond)

		agentID := randomUUID(t)
		seedAgent(t, s, agentID, now.Add(-time.Hour), now, 5, 500)
		flavor := "test-attachments-" + randomUUID(t)[:8]
		seedRun := func(startedAt time.Time, parent *string) string {
			t.Helper()
			id := randomUUID(t)
			if _, err := s.db.ExecContext(ctx, `
				INSERT INTO sessions (
					session_id, agent_id, flavor, state,
					started_at, last_seen_at, tokens_used,
					agent_type, client_type, parent_session_id
				) VALUES ($1, $2, $3, 'closed', $4, $4, 100, 'coding', 'flightdeck_sensor', $5)
			`, id, agentID, flavor, startedAt, parent); err != nil {
				t.Fatalf("seed session: %v", err)
			}
			return id
		}
		attach := func(id string, at time.Time) {
			t.Helper()
			if _, err := s.db.ExecContext(ctx,
				`INSERT INTO session_attachments (session_id, attached_at) VALUES ($1, $2)`, id, at); err != nil {
				t.Fatalf("seed attachment: %v", err)
			}
		}

		// The parent started before the page's window, its child in it.
		parent := seedRun(now.Add(-48*time.Hour), nil)
		child := seedRun(now.Add(-30*time.Minute), &parent)
		lone := seedRun(now.Add(-31*time.Minute), nil)
		several := seedRun(now.Add(-32*time.Minute), nil)
		many := seedRun(now.Add(-33*time.Minute), nil)

		want := map[string][]time.Time{
			child:   {},
			lone:    {},
			parent:  {now.Add(-40 * time.Hour)},
			several: {now.Add(-25 * time.Minute), now.Add(-20 * time.Minute), now.Add(-15 * time.Minute)},
		}
		attach(parent, want[parent][0])
		for _, i := range []int{1, 2, 0} {
			attach(several, want[several][i])
		}
		const extra = 3
		for i := 0; i < MaxListedAttachments+extra; i++ {
			at := now.Add(-10*time.Minute + time.Duration(i)*time.Second)
			attach(many, at)
			if i >= extra {
				want[many] = append(want[many], at)
			}
		}

		check := func(listing, id string, got []time.Time) {
			t.Helper()
			if got == nil {
				t.Errorf("%s, run %s: attachments is nil, which encodes as null", listing, id)
			}
			if g, w := fmt.Sprint(millis(got)), fmt.Sprint(millis(want[id])); g != w {
				t.Errorf("%s, run %s: attachments\n got %s\nwant %s", listing, id, g, w)
			}
		}

		resp, err := s.GetSessions(ctx, SessionsParams{
			From: now.Add(-2 * time.Hour), To: now, AgentID: agentID, Limit: 100, IncludeParents: true,
		})
		if err != nil {
			t.Fatalf("GetSessions: %v", err)
		}
		seen := map[string]SessionListItem{}
		for _, row := range resp.Sessions {
			seen[row.SessionID] = row
			check("GetSessions", row.SessionID, row.Attachments)
		}
		if len(seen) != len(want) {
			t.Errorf("GetSessions returned %d runs, want %d, the parent included", len(seen), len(want))
		}
		if got := seen[many].AttachmentCount; got != MaxListedAttachments+extra {
			t.Errorf("attachment_count=%d, want all %d", got, MaxListedAttachments+extra)
		}

		recent, err := s.GetRecentSessionsByAgentIDs(ctx, []string{agentID}, RecentSessionsPerAgent)
		if err != nil {
			t.Fatalf("GetRecentSessionsByAgentIDs: %v", err)
		}
		if len(recent[agentID]) != len(want) {
			t.Errorf("recent sessions returned %d runs, want %d", len(recent[agentID]), len(want))
		}
		for _, row := range recent[agentID] {
			check("GetRecentSessionsByAgentIDs", row.SessionID, row.Attachments)
			if row.SessionID != lone {
				continue
			}
			raw, err := json.Marshal(row)
			if err != nil {
				t.Fatal(err)
			}
			var wire map[string]json.RawMessage
			if err := json.Unmarshal(raw, &wire); err != nil {
				t.Fatal(err)
			}
			if string(wire["attachments"]) != "[]" {
				t.Errorf("attachments of a run never re-attached encodes as %q, want []", wire["attachments"])
			}
		}

		// A page without rows asks for no attachments and is not an error.
		empty, err := s.GetSessions(ctx, SessionsParams{From: now.Add(time.Hour), AgentID: agentID, Limit: 100})
		if err != nil || len(empty.Sessions) != 0 {
			t.Errorf("empty page: %v, %+v", err, empty)
		}
	})
}

func millis(times []time.Time) []int64 {
	out := make([]int64, len(times))
	for i, at := range times {
		out[i] = at.UnixMilli()
	}
	return out
}
