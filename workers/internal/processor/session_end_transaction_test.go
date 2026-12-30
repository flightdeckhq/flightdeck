package processor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/workers/internal/consumer"
	"github.com/flightdeckhq/flightdeck/workers/internal/metrics"
)

// refuseInserts makes the database refuse every row a session inserts
// into table that meets the condition when (on NEW), until the returned
// lift is called: a fault between two statements of one event, on the
// real store. On Postgres the refusal is the lock timeout a held table
// lock ends in; SQLite has one error for a trigger's refusal, a
// constraint one.
func refuseInserts(t *testing.T, db *storage.DB, table, sessionID, when string) (lift func()) {
	t.Helper()
	ctx := context.Background()
	name := "refuse_" + table + "_" + strings.ReplaceAll(sessionID, "-", "")
	create := []string{fmt.Sprintf(`CREATE TRIGGER %s BEFORE INSERT ON %s
		WHEN NEW.session_id = '%s' AND %s
		BEGIN SELECT RAISE(ABORT, 'refused by the test'); END`, name, table, sessionID, when)}
	drop := []string{`DROP TRIGGER IF EXISTS ` + name}
	if db.Backend == storage.Postgres {
		create = []string{
			fmt.Sprintf(`CREATE FUNCTION %s() RETURNS trigger LANGUAGE plpgsql AS
				$$ BEGIN RAISE EXCEPTION 'refused by the test' USING ERRCODE = '55P03'; END $$`, name),
			fmt.Sprintf(`CREATE TRIGGER %s BEFORE INSERT ON %s FOR EACH ROW
				WHEN (NEW.session_id = '%s' AND %s) EXECUTE FUNCTION %s()`, name, table, sessionID, when, name),
		}
		drop = []string{`DROP TRIGGER IF EXISTS ` + name + ` ON ` + table, `DROP FUNCTION IF EXISTS ` + name + `()`}
	}
	run := func(statements []string) {
		for _, q := range statements {
			if _, err := db.ExecContext(ctx, q); err != nil {
				t.Errorf("%s: %v", q, err)
			}
		}
	}
	run(create)
	t.Cleanup(func() { run(drop) })
	return func() { run(drop) }
}

const isSessionEnd = `NEW.event_type = 'session_end'`

// endRow is what an end leaves on its session: the state, whether
// ended_at and closed_seq are set, and how many ends are stored.
type endRow struct {
	state          string
	ended          bool
	closedSeq      int64
	storedEnds     int
	storedContents int
}

func readEndRow(t *testing.T, db *storage.DB, sessionID string) endRow {
	t.Helper()
	var r endRow
	if err := db.Reader().QueryRowContext(context.Background(), `
		SELECT state, ended_at IS NOT NULL, COALESCE(closed_seq, 0),
		       (SELECT count(*) FROM events e WHERE e.session_id = s.session_id AND e.event_type = 'session_end'),
		       (SELECT count(*) FROM event_content c WHERE c.session_id = s.session_id)
		FROM sessions s WHERE session_id = $1`, sessionID,
	).Scan(&r.state, &r.ended, &r.closedSeq, &r.storedEnds, &r.storedContents); err != nil {
		t.Fatalf("read session %s: %v", sessionID, err)
	}
	return r
}

func wantEndRow(t *testing.T, db *storage.DB, what, sessionID string, want endRow) {
	t.Helper()
	if got := readEndRow(t, db, sessionID); got != want {
		t.Errorf("%s: %+v, want %+v", what, got, want)
	}
}

// endCounts is how many ends were counted as closing nothing: on a row
// closed already, and on one opened by a later start.
type endCounts struct{ duplicate, superseded uint64 }

func readEndCounts() endCounts {
	s := metrics.Snapshot()
	return endCounts{s[metrics.ReasonClosedSessionSkip], s[metrics.ReasonSupersededSessionEnd]}
}

// wantCountedSince compares what was counted since before with want.
func wantCountedSince(t *testing.T, what string, before, want endCounts) {
	t.Helper()
	now := readEndCounts()
	if got := (endCounts{now.duplicate - before.duplicate, now.superseded - before.superseded}); got != want {
		t.Errorf("%s: counted %+v, want %+v", what, got, want)
	}
}

// startedRun processes the session_start (stream sequence 1) of a new
// capture-on run and returns the run's session_end at sequence 5.
func startedRun(t *testing.T, db *storage.DB, p *Processor) (end consumer.EventPayload) {
	t.Helper()
	sessionID := randomID(t)
	agentID := seedAgent(t, db, "coding", "flightdeck_sensor", "session-end-test")
	cleanupSession(t, db, sessionID)
	start := startEvent(sessionID, agentID, true)
	start.StreamSeq = 1
	process(t, p, start)
	end = start
	end.ID, end.EventType, end.StreamSeq, end.Context = randomID(t), "session_end", 5, nil
	return end
}

// A session_end whose event the database refuses closes nothing: a
// reader finds the run open, never closed without its end, however often
// the end is delivered in vain. The delivery that succeeds closes it and
// stores the end.
func TestProcess_ASessionEndThatCannotBeStoredLeavesTheRunOpen(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		end := startedRun(t, db, p)
		p.policy.MarkFired(end.SessionID, "warn")
		open := endRow{state: "active"}

		lift := refuseInserts(t, db, "events", end.SessionID, isSessionEnd)
		for _, final := range []bool{false, true} {
			end.FinalDelivery = final
			err := p.Process(context.Background(), end)
			if err == nil || errors.Is(err, consumer.ErrRetryLater) {
				t.Fatalf("final delivery %v: err = %v, want the database's refusal", final, err)
			}
			wantEndRow(t, db, fmt.Sprintf("refused, final delivery %v", final), end.SessionID, open)
		}
		if !p.policy.HasFired(end.SessionID, "warn") {
			t.Error("a run that did not end lost its policy state")
		}

		lift()
		before := readEndCounts()
		process(t, p, end)
		wantEndRow(t, db, "redelivered", end.SessionID, endRow{state: "closed", ended: true, closedSeq: 5, storedEnds: 1})
		if p.policy.HasFired(end.SessionID, "warn") {
			t.Error("the closed run kept its policy state")
		}
		wantCountedSince(t, "the end that closed the run", before, endCounts{})
	})
}

// An end that carries content (a sub-agent's reply) is one write with
// its content too. Content the database can never store is dropped, and
// the end still closes the run. SQLite reports a trigger's refusal as a
// constraint, which is such a case; Postgres' lock timeout is a failure
// worth retrying, and leaves the run open.
func TestProcess_ASessionEndAndItsContentAreOneWrite(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		end := startedRun(t, db, p)
		end.HasContent, end.Content = true, json.RawMessage(`{"provider":"anthropic","messages":[],"response":{"text":"done"}}`)

		lift := refuseInserts(t, db, "event_content", end.SessionID, "NEW.event_id IS NOT NULL")
		err := p.Process(context.Background(), end)
		closed := endRow{state: "closed", ended: true, closedSeq: 5, storedEnds: 1}
		if db.Backend == storage.SQLite {
			if err != nil {
				t.Fatalf("content that can never be stored: %v", err)
			}
			wantEndRow(t, db, "stored without its content", end.SessionID, closed)
			return
		}
		if err == nil {
			t.Fatal("a transient failure of the content's insert was not returned")
		}
		wantEndRow(t, db, "content refused", end.SessionID, endRow{state: "active"})
		lift()
		process(t, p, end)
		closed.storedContents = 1
		wantEndRow(t, db, "redelivered", end.SessionID, closed)
	})
}

// An end that closes nothing is stored all the same: a duplicate of the
// end that closed the run, whether it was published after that end or
// before it, and one published before the row's current run began. Only
// the last is counted as superseded.
func TestProcess_AnEndThatClosesNothingIsStored(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		end := startedRun(t, db, p)
		process(t, p, end)

		before := readEndCounts()
		later := end
		later.ID, later.StreamSeq = randomID(t), 7
		process(t, p, later)
		wantEndRow(t, db, "a later end", end.SessionID, endRow{state: "closed", ended: true, closedSeq: 7, storedEnds: 2})
		wantCountedSince(t, "a later end", before, endCounts{duplicate: 1})
		earlier := end
		earlier.ID, earlier.StreamSeq = randomID(t), 3
		process(t, p, earlier)
		wantEndRow(t, db, "an earlier end", end.SessionID, endRow{state: "closed", ended: true, closedSeq: 7, storedEnds: 3})
		wantCountedSince(t, "an earlier end", before, endCounts{duplicate: 2})

		resumed := end
		resumed.ID, resumed.EventType, resumed.StreamSeq = randomID(t), "session_start", 9
		process(t, p, resumed)
		superseded := end
		superseded.ID, superseded.StreamSeq = randomID(t), 8
		process(t, p, superseded)
		wantEndRow(t, db, "an end of the run before", end.SessionID, endRow{state: "active", storedEnds: 4})
		wantCountedSince(t, "an end of the run before", before, endCounts{duplicate: 2, superseded: 1})
	})
}

// An end that reaches the worker before its session has a row waits for
// it, and closes the run once the start has written the row.
func TestProcess_AnEndAheadOfItsStartClosesTheRunWhenRedelivered(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		sessionID := randomID(t)
		agentID := seedAgent(t, db, "coding", "flightdeck_sensor", "session-end-test")
		cleanupSession(t, db, sessionID)
		start := startEvent(sessionID, agentID, true)
		start.StreamSeq = 1
		end := start
		end.ID, end.EventType, end.StreamSeq = randomID(t), "session_end", 5

		before := readEndCounts()
		if err := p.Process(context.Background(), end); !errors.Is(err, consumer.ErrRetryLater) {
			t.Fatalf("an end without a row: err = %v, want ErrRetryLater", err)
		}
		process(t, p, start)
		wantEndRow(t, db, "started", sessionID, endRow{state: "active"})
		process(t, p, end)
		wantEndRow(t, db, "the end redelivered", sessionID, endRow{state: "closed", ended: true, closedSeq: 5, storedEnds: 1})
		wantCountedSince(t, "the end redelivered", before, endCounts{})
	})
}

// A row that no agent owns is claimed before its end is stored, so an end
// the database refuses leaves the run open and owned, and its redelivery
// closes the run without counting it for the agent again.
func TestProcess_AStubWhoseEndIsRefusedIsClaimedOnce(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		f := newStubFamily(t, db)
		process(t, p, f.childStart())
		end := f.parentEvent("session_end")
		end.ID, end.StreamSeq = randomID(t), 5

		lift := refuseInserts(t, db, "events", f.parentSID, isSessionEnd)
		want := func(what string, row endRow) {
			t.Helper()
			wantEndRow(t, db, what, f.parentSID, row)
			if owner := sessionOwner(t, db, f.parentSID); owner != f.parentAgent {
				t.Errorf("%s: owner = %q, want %s", what, owner, f.parentAgent)
			}
			if n := agentSessions(t, db, f.parentAgent); n != 1 {
				t.Errorf("%s: total_sessions = %d, want 1", what, n)
			}
		}
		if err := p.Process(context.Background(), end); err == nil {
			t.Fatal("the database's refusal was not returned")
		}
		want("refused", endRow{state: "active"})
		lift()
		process(t, p, end)
		want("redelivered", endRow{state: "closed", ended: true, closedSeq: 5, storedEnds: 1})
	})
}
