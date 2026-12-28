package storage_test

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// The migrations that add events.holds_content with retention_state, and
// the index on the events that may hold content.
const (
	holdsContentMigration     = "000039_events_holds_content"
	heldContentIndexMigration = "000040_events_held_content_index"
	// removalWait is how far ahead 000039 sets the first removal on a
	// database that already holds an event.
	removalWait = 7 * 24 * time.Hour
)

// The first removal is due at once on a database that was empty when it
// was migrated, and seven days later on one that held an event, whose
// rows are then marked as not looked at. Down removes the column, the
// table and the index and keeps the events.
func TestMigration_HoldsContent_UpDownUp(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			ctx := context.Background()
			rawURL := freshDatabase(t, b)
			before := time.Now()
			if err := storage.Migrate(ctx, rawURL); err != nil {
				t.Fatal(err)
			}
			db, err := storage.Open(ctx, rawURL)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = db.Close() })

			// clockSlack allows for a database server whose clock is not
			// the test's; a minute is far from the seven days compared.
			const clockSlack = time.Minute
			removalStarts := func(stage string, want time.Time) {
				t.Helper()
				if n := queryInt(t, db, `SELECT COUNT(*) FROM retention_state`); n != 1 {
					t.Fatalf("%s: retention_state has %d rows, want 1", stage, n)
				}
				var at storage.Time
				if err := db.QueryRowContext(ctx, `SELECT removal_starts_at FROM retention_state`).Scan(&at); err != nil {
					t.Fatal(err)
				}
				if at.Time.Before(want.Add(-clockSlack)) || at.Time.After(want.Add(time.Since(before)+clockSlack)) {
					t.Errorf("%s: removal_starts_at = %s, want about %s", stage, at.Time, want)
				}
			}
			removalStarts("empty database", before)
			for _, singleton := range []string{"TRUE", "FALSE"} {
				if _, err := db.ExecContext(ctx,
					`INSERT INTO retention_state (singleton, removal_starts_at) SELECT `+singleton+`, removal_starts_at FROM retention_state`); err == nil {
					t.Errorf("a second retention_state row with singleton = %s was accepted", singleton)
				}
			}

			mustExec(t, db, migrationFile(t, b, heldContentIndexMigration+".down.sql"))
			mustExec(t, db, migrationFile(t, b, holdsContentMigration+".down.sql"))
			for _, q := range []string{`SELECT holds_content FROM events`, `SELECT removal_starts_at FROM retention_state`} {
				if _, err := db.ExecContext(ctx, q); err == nil {
					t.Errorf("%q still works after the down files", q)
				}
			}

			sessionID := "5a5a5a5a-0000-4000-8000-000000000039"
			mustExec(t, db, `INSERT INTO sessions (session_id, flavor, agent_type) VALUES ($1, 'migration-39', 'coding')`, sessionID)
			mustExec(t, db, `INSERT INTO events (session_id, flavor, event_type) VALUES ($1, 'migration-39', 'post_call')`, sessionID)

			mustExec(t, db, migrationFile(t, b, holdsContentMigration+".up.sql"))
			mustExec(t, db, migrationFile(t, b, heldContentIndexMigration+".up.sql"))
			removalStarts("a database with an event", before.Add(removalWait))
			// Postgres reads so small a table whole, so the plan is asked of
			// SQLite, which matches the index's condition by its spelling.
			if b == storage.SQLite {
				var id, parent, unused int
				var plan string
				if err := db.QueryRowContext(ctx, `EXPLAIN QUERY PLAN
					SELECT id FROM events WHERE holds_content IS NOT FALSE AND occurred_at < '2027-01-01T00:00:00.000Z'
					ORDER BY occurred_at LIMIT 10`).Scan(&id, &parent, &unused, &plan); err != nil {
					t.Fatal(err)
				}
				if !strings.Contains(plan, "events_held_content_idx") {
					t.Errorf("the oldest events that may hold content are read with %q, want events_held_content_idx", plan)
				}
			}
			if n := queryInt(t, db, `SELECT COUNT(*) FROM events WHERE holds_content IS NULL`); n != 1 {
				t.Errorf("%d events with holds_content NULL after up, want the 1 stored before it", n)
			}
		})
	}
}
