package processor

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
	"github.com/flightdeckhq/flightdeck/workers/internal/consumer"
)

// stopRun is a session of a flavor whose policy blocks at 50 tokens.
type stopRun struct {
	t         *testing.T
	db        *storage.DB
	p         *Processor
	sessionID string
	call      consumer.EventPayload
}

func newStopRun(t *testing.T, db *storage.DB, flavor string) *stopRun {
	t.Helper()
	r := &stopRun{t: t, db: db, p: newTestProcessor(db), sessionID: randomID(t)}
	agentID := seedTestAgent(t, db)
	cleanupSession(t, db, r.sessionID)
	t.Cleanup(func() {
		_, _ = db.ExecContext(context.Background(), `DELETE FROM directives WHERE session_id = $1`, r.sessionID)
	})
	start := startEvent(r.sessionID, agentID, false)
	start.Flavor = flavor
	process(t, r.p, start)
	tokens := 100
	r.call = contentCall(r.sessionID, agentID, false)
	r.call.Flavor, r.call.TokensTotal, r.call.HasContent, r.call.Content = flavor, &tokens, false, nil
	return r
}

func (r *stopRun) calls(n int) {
	r.t.Helper()
	for range n {
		r.call.ID = randomID(r.t)
		process(r.t, r.p, r.call)
	}
}

func (r *stopRun) deliver() {
	r.t.Helper()
	if _, err := r.db.ExecContext(context.Background(), `
		UPDATE directives SET delivered_at = `+r.db.Dialect.Now()+`
		WHERE session_id = $1 AND delivered_at IS NULL`, r.sessionID); err != nil {
		r.t.Fatalf("deliver: %v", err)
	}
}

func (r *stopRun) want(what string, pending, stored int) {
	r.t.Helper()
	const stops = `SELECT count(*) FROM directives WHERE session_id = $1 AND action = 'shutdown'`
	gotPending := countRows(r.t, r.db, stops+` AND delivered_at IS NULL`, r.sessionID)
	if got := countRows(r.t, r.db, stops, r.sessionID); gotPending != pending || got != stored {
		r.t.Errorf("%s: %d stops pending of %d, want %d of %d", what, gotPending, got, pending, stored)
	}
}

// A session past its block limit has one stop pending however many calls
// it makes. A delivered stop is followed by another when the session
// goes on calling, and another session of the flavor has a stop of its
// own.
func TestEvaluate_OneStopIsPendingPerSession(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		flavor := "policy-stop-" + randomID(t)
		setPolicy(t, db, "flavor", flavor, 50)
		r, other := newStopRun(t, db, flavor), newStopRun(t, db, flavor)
		r.want("before any call", 0, 0)
		r.calls(51)
		r.want("51 calls past the limit", 1, 1)
		other.want("a session that made none", 0, 0)
		other.calls(2)
		other.want("the flavor's other session", 1, 1)

		var row struct{ flavor, reason, issuedBy string }
		if err := db.Reader().QueryRowContext(context.Background(), `
			SELECT flavor, reason, issued_by FROM directives WHERE session_id = $1`, r.sessionID,
		).Scan(&row.flavor, &row.reason, &row.issuedBy); err != nil {
			t.Fatal(err)
		}
		if row.flavor != flavor || row.reason != "token_budget_exceeded" || row.issuedBy != "policy_evaluator" {
			t.Errorf("stop = %+v", row)
		}

		r.deliver()
		r.want("delivered", 0, 1)
		r.calls(3)
		r.want("three calls after the delivered stop", 1, 2)
	})
}

// An operator's stop that waits for the session is a stop: the limit
// adds none beside it.
func TestEvaluate_AnOperatorsPendingStopIsEnough(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		flavor := "policy-stop-" + randomID(t)
		setPolicy(t, db, "flavor", flavor, 50)
		r := newStopRun(t, db, flavor)
		if _, err := db.ExecContext(context.Background(), `
			INSERT INTO directives (session_id, flavor, action, reason, issued_by)
			VALUES ($1, $2, 'shutdown', 'kill switch', 'dashboard')`, r.sessionID, flavor); err != nil {
			t.Fatal(err)
		}
		r.calls(2)
		r.want("beside the operator's", 1, 1)
	})
}

// A stop that waited storage.DirectiveLifetime for the session has expired
// and will not be delivered, so the next call past the limit writes
// another. One a little younger still counts.
func TestEvaluate_AnExpiredStopIsNotPending(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		flavor := "policy-stop-" + randomID(t)
		setPolicy(t, db, "flavor", flavor, 50)
		r := newStopRun(t, db, flavor)
		age := func(d time.Duration) {
			t.Helper()
			if _, err := db.ExecContext(context.Background(),
				`UPDATE directives SET issued_at = $2 WHERE session_id = $1`,
				r.sessionID, time.Now().UTC().Add(-d)); err != nil {
				t.Fatal(err)
			}
		}
		r.calls(1)
		age(storage.DirectiveLifetime - time.Minute)
		r.calls(1)
		r.want("a stop about to expire", 1, 1)
		age(storage.DirectiveLifetime + time.Minute)
		r.calls(2)
		r.want("an expired stop", 2, 2)
	})
}

// On SQLite the check for a pending stop, which every call past a limit
// makes, searches the session's own directives.
func TestWriteStop_ReadsOnlyTheSessionsDirectivesOnSQLite(t *testing.T) {
	db := storagetest.OpenSQLite(t)
	rows, err := db.QueryContext(context.Background(), "EXPLAIN QUERY PLAN "+writeStopSQL, randomID(t), time.Now().UTC())
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = rows.Close() }()
	var plan []string
	for rows.Next() {
		var id, parent, unused int
		var step string
		if err := rows.Scan(&id, &parent, &unused, &step); err != nil {
			t.Fatal(err)
		}
		plan = append(plan, step)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(plan, "\n"); !strings.Contains(got, "SEARCH d USING INDEX directives_session_pending_idx (session_id=?)") {
		t.Errorf("plan:\n%s", got)
	}
}
