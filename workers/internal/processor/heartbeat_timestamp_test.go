package processor

import (
	"log/slog"
	"testing"

	"github.com/flightdeckhq/flightdeck/storage"
)

// A heartbeat's body is its session's id, so one without a timestamp is
// stored with no word in the log. A timestamp that does not parse still
// gets the warning, on a heartbeat too, and so does any other event
// without one.
func TestProcess_AHeartbeatWithoutATimestampIsNotLogged(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		sessionID, agentID := randomID(t), seedTestAgent(t, db)
		cleanupSession(t, db, sessionID)
		process(t, p, startEvent(sessionID, agentID, false))

		for _, tc := range []struct {
			name, eventType, timestamp string
			lines                      int
		}{
			{"a heartbeat without a timestamp", "heartbeat", "", 0},
			{"a heartbeat with a malformed one", "heartbeat", "yesterday", 1},
			{"a call without a timestamp", "post_call", "", 1},
		} {
			var logs lockedBuffer
			previous := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
			e := contentCall(sessionID, agentID, false)
			e.ID, e.EventType, e.Timestamp = randomID(t), tc.eventType, tc.timestamp
			e.HasContent, e.Content, e.TokensTotal = false, nil, nil
			process(t, p, e)
			slog.SetDefault(previous)
			if got := logs.linesWith("not RFC3339"); len(got) != tc.lines {
				t.Errorf("%s: %d lines, want %d: %v", tc.name, len(got), tc.lines, got)
			}
			if n := countRows(t, db, `SELECT count(*) FROM events WHERE id = $1`, e.ID); n != 1 {
				t.Errorf("%s: stored %d times, want once", tc.name, n)
			}
		}
	})
}
