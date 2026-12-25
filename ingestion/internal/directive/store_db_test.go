package directive

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

func randomUUID(t *testing.T) string {
	t.Helper()
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		t.Fatal(err)
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
}

// seedSession stores a session of flavor and removes it when the test
// ends.
func seedSession(t *testing.T, db *storage.DB, id, flavor string) {
	t.Helper()
	if _, err := db.ExecContext(context.Background(), `
		INSERT INTO sessions (session_id, flavor, agent_type, state)
		VALUES ($1, $2, 'coding', 'active')`, id, flavor); err != nil {
		t.Fatalf("seed session: %v", err)
	}
	t.Cleanup(func() {
		_, _ = db.ExecContext(context.Background(), `DELETE FROM directives WHERE session_id = $1 OR flavor = $2`, id, flavor)
		_, _ = db.ExecContext(context.Background(), `DELETE FROM sessions WHERE session_id = $1`, id)
	})
}

// seedDirective stores a directive addressed to the session (or, with an
// empty id, to the flavor), issued at issuedAt, and returns its id.
func seedDirective(t *testing.T, db *storage.DB, sessionID, flavor, action string, issuedAt time.Time, payload string) string {
	t.Helper()
	var session *string
	if sessionID != "" {
		session = &sessionID
	}
	var raw *string
	if payload != "" {
		raw = &payload
	}
	var id string
	if err := db.QueryRowContext(context.Background(), `
		INSERT INTO directives (session_id, flavor, action, reason, grace_period_ms, issued_at, degrade_to, payload)
		VALUES ($1, $2, $3, 'test', 1500, $4, $5, $6)
		RETURNING CAST(id AS TEXT)`,
		session, flavor, action, issuedAt, nil, raw).Scan(&id); err != nil {
		t.Fatalf("seed directive: %v", err)
	}
	return id
}

// LookupPending takes the oldest undelivered directive addressed to the
// session or to its flavor, marks it delivered so a second lookup does
// not return it, carries the payload through, leaves another session's
// directive of the same flavor alone, and answers nil when nothing is
// pending; the session id may come in upper case.
func TestLookupPendingOnBothBackends(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		s := NewStore(db)
		flavor := "directive-test-" + randomUUID(t)[:8]
		mine, other := randomUUID(t), randomUUID(t)
		seedSession(t, db, mine, flavor)
		seedSession(t, db, other, flavor)

		if d, err := s.LookupPending(ctx, []string{mine}); err != nil || d != nil {
			t.Fatalf("LookupPending with nothing pending = %+v, %v; want nil, nil", d, err)
		}

		base := time.Date(2026, 11, 8, 12, 0, 0, 0, time.UTC)
		custom := seedDirective(t, db, mine, flavor, "custom", base.Add(2*time.Minute),
			`{"directive_name":"reload","fingerprint":"abc","parameters":{"level":2}}`)
		shutdown := seedDirective(t, db, mine, flavor, "shutdown", base, "")
		forFlavor := seedDirective(t, db, "", flavor, "degrade", base.Add(time.Minute), "")
		theirs := seedDirective(t, db, other, flavor, "shutdown", base.Add(-time.Hour), "")

		var got []string
		for range 3 {
			d, err := s.LookupPending(ctx, []string{strings.ToUpper(mine)})
			if err != nil {
				t.Fatal(err)
			}
			if d == nil {
				t.Fatalf("LookupPending returned nil after %d directives", len(got))
			}
			got = append(got, d.ID)
			// The flavor's directive included: it names the session that
			// took it.
			if d.SessionID != strings.ToUpper(mine) {
				t.Errorf("directive %s names session %q, want the id as asked, %q", d.ID, d.SessionID, strings.ToUpper(mine))
			}
			switch d.ID {
			case shutdown:
				if d.Action != "shutdown" || d.Reason != "test" || d.GracePeriodMs != 1500 || d.Payload != nil {
					t.Errorf("shutdown directive = %+v", d)
				}
			case custom:
				var payload map[string]any
				if d.Payload == nil || json.Unmarshal(*d.Payload, &payload) != nil || payload["directive_name"] != "reload" {
					t.Errorf("custom directive payload = %v", d.Payload)
				}
			}
		}
		if want := []string{shutdown, forFlavor, custom}; strings.Join(got, ",") != strings.Join(want, ",") {
			t.Fatalf("delivered %v, want the oldest first: %v", got, want)
		}
		if d, err := s.LookupPending(ctx, []string{mine}); err != nil || d != nil {
			t.Fatalf("LookupPending after all were delivered = %+v, %v; want nil", d, err)
		}

		// The other session's directive was left for its own lookup.
		d, err := s.LookupPending(ctx, []string{other})
		if err != nil || d == nil || d.ID != theirs {
			t.Fatalf("the other session's lookup = %+v, %v; want its own directive %s", d, err, theirs)
		}
		var delivered int
		if err := db.Reader().QueryRowContext(ctx,
			`SELECT count(*) FROM directives WHERE flavor = $1 AND delivered_at IS NOT NULL`, flavor).Scan(&delivered); err != nil {
			t.Fatal(err)
		}
		if delivered != 4 {
			t.Fatalf("%d directives marked delivered, want all 4", delivered)
		}
	})
}

// Directives issued at the same instant are delivered in a fixed order:
// on SQLite, whose timestamps resolve a millisecond and so tie under
// any burst, the order they were issued in; on Postgres, which keeps no
// insertion order, by id. Without the tie-break the pick among them was
// whatever the scan met first.
func TestLookupPendingBreaksAnIssuedAtTie(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		s := NewStore(db)
		flavor := "directive-tie-" + randomUUID(t)[:8]
		session := randomUUID(t)
		seedSession(t, db, session, flavor)

		issuedAt := time.Date(2026, 11, 8, 12, 0, 0, 0, time.UTC)
		const directives = 12
		issued := make([]string, 0, directives)
		for i := range directives {
			// Alternately addressed to the flavor and to the session:
			// the lookup reads the two kinds through different
			// predicates, so the order the scan meets them in is not
			// the order they were issued in.
			addressee := session
			if i%2 == 0 {
				addressee = ""
			}
			issued = append(issued, seedDirective(t, db, addressee, flavor, "custom", issuedAt, `{"directive_name":"tie"}`))
		}
		// One issued earlier, seeded last: the tie-break never overrides
		// the timestamp.
		earlier := seedDirective(t, db, session, flavor, "shutdown", issuedAt.Add(-time.Second), "")

		want := append([]string{}, issued...)
		if db.Backend == storage.Postgres {
			slices.Sort(want)
		}
		want = append([]string{earlier}, want...)

		got := make([]string, 0, len(want))
		for range want {
			d, err := s.LookupPending(ctx, []string{session})
			if err != nil {
				t.Fatal(err)
			}
			if d == nil {
				t.Fatalf("LookupPending returned nil after %d of %d directives", len(got), len(want))
			}
			got = append(got, d.ID)
		}
		if !slices.Equal(got, want) {
			t.Fatalf("delivered\n%v\nwant\n%v", got, want)
		}
	})
}

// Many lookups for one session race for one pending directive: exactly
// one takes it on both backends. On Postgres the lookups that waited on
// the row lock re-check the updated row under READ COMMITTED and find
// it delivered; on SQLite the one writer runs them in turn.
func TestLookupPendingConcurrentLookupsDeliverOnce(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		s := NewStore(db)
		flavor := "directive-race-" + randomUUID(t)[:8]
		mine := randomUUID(t)
		seedSession(t, db, mine, flavor)
		const rounds, lookups = 5, 8
		for range rounds {
			id := seedDirective(t, db, mine, flavor, "shutdown", time.Now().UTC(), "")
			start := make(chan struct{})
			got := make(chan *Directive, lookups)
			var wg sync.WaitGroup
			for range lookups {
				wg.Add(1)
				go func() {
					defer wg.Done()
					<-start
					d, err := s.LookupPending(ctx, []string{mine})
					if err != nil {
						t.Errorf("LookupPending: %v", err)
					}
					got <- d
				}()
			}
			close(start)
			wg.Wait()
			close(got)
			var delivered []string
			for d := range got {
				if d != nil {
					delivered = append(delivered, d.ID)
				}
			}
			if len(delivered) != 1 || delivered[0] != id {
				t.Fatalf("%d lookups delivered %v, want exactly one delivery of %s", lookups, delivered, id)
			}
		}
	})
}

// A lookup over an event's session and its ancestors takes the oldest
// directive pending for any of them, the event's own included, and says
// which session it is for. The flavor branch is the event's own session's
// only, and a stranger's directive is never taken, whatever its age.
func TestLookupPendingCoversTheListedSessions(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		s := NewStore(db)
		run := randomUUID(t)[:8]
		childFlavor, rootFlavor := "directive-child-"+run, "directive-root-"+run
		child, parent, root, stranger := randomUUID(t), randomUUID(t), randomUUID(t), randomUUID(t)
		seedSession(t, db, child, childFlavor)
		seedSession(t, db, parent, childFlavor)
		seedSession(t, db, root, rootFlavor)
		seedSession(t, db, stranger, childFlavor)

		base := time.Date(2026, 11, 8, 12, 0, 0, 0, time.UTC)
		strangers := seedDirective(t, db, stranger, childFlavor, "shutdown", base.Add(-time.Hour), "")
		rootFlavors := seedDirective(t, db, "", rootFlavor, "degrade", base.Add(-time.Hour), "")
		type taken struct{ id, session string }
		want := []taken{
			{seedDirective(t, db, root, rootFlavor, "shutdown", base, ""), root},
			{seedDirective(t, db, child, childFlavor, "shutdown", base.Add(time.Minute), ""), child},
			{seedDirective(t, db, parent, childFlavor, "warn", base.Add(2*time.Minute), ""), parent},
			{seedDirective(t, db, "", childFlavor, "degrade", base.Add(3*time.Minute), ""), child},
			{seedDirective(t, db, root, rootFlavor, "custom", base.Add(4*time.Minute), `{"directive_name":"reload"}`), root},
		}

		asked := []string{child, parent, root}
		var got []taken
		for range want {
			d, err := s.LookupPending(ctx, asked)
			if err != nil || d == nil {
				t.Fatalf("after %d directives: %+v, %v", len(got), d, err)
			}
			got = append(got, taken{d.ID, d.SessionID})
		}
		if !slices.Equal(got, want) {
			t.Fatalf("delivered\n%v\nwant\n%v", got, want)
		}
		if d, err := s.LookupPending(ctx, asked); err != nil || d != nil {
			t.Fatalf("a directive nobody asked for was taken: %+v, %v", d, err)
		}
		if d, err := s.LookupPending(ctx, []string{stranger}); err != nil || d == nil || d.ID != strangers {
			t.Fatalf("the stranger's own lookup = %+v, %v; want %s", d, err, strangers)
		}
		if d, err := s.LookupPending(ctx, []string{root}); err != nil || d == nil || d.ID != rootFlavors || d.SessionID != root {
			t.Fatalf("the root's own lookup = %+v, %v; want its flavor's %s", d, err, rootFlavors)
		}
	})
}

// Every list length up to MaxLookupSessions has a statement that reads
// all of its ids: a directive for the last one is found. A longer list,
// and an empty one, is an error.
func TestLookupPendingListLengths(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		s := NewStore(db)
		flavor := "directive-lengths-" + randomUUID(t)[:8]
		last := randomUUID(t)
		seedSession(t, db, last, flavor)
		for n := 1; n <= MaxLookupSessions; n++ {
			asked := make([]string, 0, n)
			for range n - 1 {
				asked = append(asked, randomUUID(t))
			}
			asked = append(asked, last)
			id := seedDirective(t, db, last, flavor, "shutdown", time.Now().UTC(), "")
			d, err := s.LookupPending(ctx, asked)
			if err != nil || d == nil || d.ID != id || d.SessionID != last {
				t.Fatalf("%d sessions: %+v, %v; want directive %s of %s", n, d, err, id, last)
			}
		}
		for _, n := range []int{0, MaxLookupSessions + 1} {
			asked := make([]string, n)
			for i := range asked {
				asked[i] = randomUUID(t)
			}
			if d, err := s.LookupPending(ctx, asked); err == nil || d != nil {
				t.Errorf("%d sessions: %+v, %v; want an error", n, d, err)
			}
		}
	})
}

// Children of one root, each asking for the root's directive with an
// event of its own at the same moment, get it once between them.
func TestLookupPendingSiblingsDeliverTheRootsDirectiveOnce(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		s := NewStore(db)
		flavor := "directive-siblings-" + randomUUID(t)[:8]
		root := randomUUID(t)
		seedSession(t, db, root, flavor)
		const rounds, siblings = 5, 8
		children := make([]string, siblings)
		for i := range children {
			children[i] = randomUUID(t)
			seedSession(t, db, children[i], flavor)
		}
		for range rounds {
			id := seedDirective(t, db, root, flavor, "shutdown", time.Now().UTC(), "")
			start := make(chan struct{})
			got := make(chan *Directive, siblings)
			var wg sync.WaitGroup
			for _, child := range children {
				wg.Go(func() {
					<-start
					d, err := s.LookupPending(ctx, []string{child, root})
					if err != nil {
						t.Errorf("LookupPending: %v", err)
					}
					got <- d
				})
			}
			close(start)
			wg.Wait()
			close(got)
			var delivered []string
			for d := range got {
				if d != nil {
					delivered = append(delivered, d.ID+" for "+d.SessionID)
				}
			}
			if len(delivered) != 1 || delivered[0] != id+" for "+root {
				t.Fatalf("delivered %v, want exactly one: %s for %s", delivered, id, root)
			}
		}
	})
}
