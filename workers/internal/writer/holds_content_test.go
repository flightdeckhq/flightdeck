package writer

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

var resentContent = json.RawMessage(`{"provider":"anthropic","model":"m","messages":[],"response":{"text":"hi"}}`)

// A copy of a stored event under the same id and time writes its content
// only while the stored event says it has some: it completes an event
// whose content row is missing and never brings removed content back.
func TestInsertEventWithContent_AResentCopy(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		w, _ := newTestWriter(db)
		sessionID := testSession(t, db)
		row := func() EventRow {
			return EventRow{
				SensorEventID: newUUID(t), SessionID: sessionID, Flavor: "writer-test", EventType: "post_call",
				HasContent: true, OccurredAt: time.Now().UTC(),
			}
		}
		insert := func(r EventRow) {
			t.Helper()
			if id, err := w.InsertEventWithContent(ctx, r, resentContent); err != nil || id != r.SensorEventID {
				t.Fatalf("insert: id %q, err %v", id, err)
			}
		}
		exec := func(query, id string) {
			t.Helper()
			if _, err := db.ExecContext(ctx, query, id); err != nil {
				t.Fatal(err)
			}
		}
		want := func(what string, r EventRow, contentRows int, has, holds bool) {
			t.Helper()
			var n int
			if err := db.Reader().QueryRowContext(ctx, `SELECT count(*) FROM event_content WHERE event_id = $1`, r.SensorEventID).Scan(&n); err != nil {
				t.Fatal(err)
			}
			var gotHas, gotHolds bool
			if err := db.Reader().QueryRowContext(ctx, `SELECT has_content, holds_content FROM events WHERE id = $1`, r.SensorEventID).Scan(&gotHas, &gotHolds); err != nil {
				t.Fatal(err)
			}
			if n != contentRows || gotHas != has || gotHolds != holds {
				t.Errorf("%s: %d content rows, has_content %v, holds_content %v; want %d, %v, %v", what, n, gotHas, gotHolds, contentRows, has, holds)
			}
		}

		stored := row()
		insert(stored)
		insert(stored)
		want("content in place", stored, 1, true, true)

		exec(`DELETE FROM event_content WHERE event_id = $1`, stored.SensorEventID)
		insert(stored)
		want("content row missing", stored, 1, true, true)

		exec(`DELETE FROM event_content WHERE event_id = $1`, stored.SensorEventID)
		exec(`UPDATE events SET has_content = FALSE, holds_content = FALSE WHERE id = $1`, stored.SensorEventID)
		insert(stored)
		want("content removed", stored, 0, false, false)

		bare := row()
		bare.HasContent = false
		if _, err := w.InsertEvent(ctx, bare); err != nil {
			t.Fatal(err)
		}
		bare.HasContent = true
		insert(bare)
		want("stored without content", bare, 0, false, false)
	})
}

// The session_end the reconciler writes itself is marked as looked at.
func TestReapOrphanedLostSessions_ItsEventHoldsNoContent(t *testing.T) {
	each(t, func(t *testing.T, shared *storage.DB) {
		ctx := context.Background()
		db := isolatedDB(t, shared)
		w, _ := newTestWriter(db)
		if _, err := db.ExecContext(ctx, `
			INSERT INTO sessions (session_id, flavor, agent_type, state, last_seen_at)
			VALUES ($1, 'writer-test', 'coding', 'lost', $2)`, newUUID(t), ago(2*time.Hour)); err != nil {
			t.Fatal(err)
		}
		if n, err := w.ReapOrphanedLostSessions(ctx, time.Hour); err != nil || n != 1 {
			t.Fatalf("reaped %d, err %v; want 1", n, err)
		}
		var total, none int
		if err := db.Reader().QueryRowContext(ctx,
			`SELECT count(*), count(CASE WHEN holds_content IS FALSE THEN 1 END) FROM events`).Scan(&total, &none); err != nil {
			t.Fatal(err)
		}
		if total != 1 || none != 1 {
			t.Errorf("%d events, %d with holds_content false; want 1 and 1", total, none)
		}
	})
}
