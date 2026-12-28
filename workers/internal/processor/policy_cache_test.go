package processor

import (
	"context"
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

// policyProbe is an evaluator on a real database whose clock the test
// moves and whose policy reads it counts.
type policyProbe struct {
	*PolicyEvaluator
	clock time.Time
	reads []string // the scopes read since the last take
	fail  error    // when set, every read fails with it
}

func newPolicyProbe(db *storage.DB) *policyProbe {
	p := &policyProbe{PolicyEvaluator: NewPolicyEvaluator(db), clock: time.Now()}
	p.now = func() time.Time { return p.clock }
	read := p.query
	p.query = func(ctx context.Context, scope, value string) (*CachedPolicy, error) {
		p.reads = append(p.reads, scope)
		if p.fail != nil {
			return nil, p.fail
		}
		return read(ctx, scope, value)
	}
	return p
}

// want checks the token limit in force for the session (0: no policy)
// and the scopes the lookup read.
func (p *policyProbe) want(t *testing.T, when, flavor, sessionID string, limit int64, reads ...string) {
	t.Helper()
	p.reads = nil
	policy, err := p.getPolicy(context.Background(), flavor, sessionID)
	if err != nil {
		t.Fatalf("%s: %v", when, err)
	}
	var got int64
	if policy != nil {
		got = *policy.TokenLimit
	}
	if got != limit {
		t.Errorf("%s: limit in force = %d, want %d", when, got, limit)
	}
	if fmt.Sprint(p.reads) != fmt.Sprint(reads) {
		t.Errorf("%s: scopes read = %v, want %v", when, p.reads, reads)
	}
}

func setPolicy(t *testing.T, db *storage.DB, scope, value string, limit int64) {
	t.Helper()
	ctx := context.Background()
	if _, err := db.ExecContext(ctx, `
		INSERT INTO token_policies (scope, scope_value, token_limit) VALUES ($1, $2, $3)
		ON CONFLICT (scope, scope_value) DO UPDATE SET token_limit = excluded.token_limit`, scope, value, limit); err != nil {
		t.Fatalf("set the %s policy: %v", scope, err)
	}
	t.Cleanup(func() {
		_, _ = db.ExecContext(ctx, `DELETE FROM token_policies WHERE scope = $1 AND scope_value = $2`, scope, value)
	})
}

func dropPolicy(t *testing.T, db *storage.DB, scope, value string) {
	t.Helper()
	if _, err := db.ExecContext(context.Background(),
		`DELETE FROM token_policies WHERE scope = $1 AND scope_value = $2`, scope, value); err != nil {
		t.Fatalf("delete the %s policy: %v", scope, err)
	}
}

// Whatever scope's policy is cached first, each session gets the most
// specific policy that exists, and a repeated lookup reads nothing.
func TestGetPolicy_MostSpecificInEveryOrderOfArrival(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		flavor := "policy-order-" + randomID(t)
		own, inFlavor, other := randomID(t), randomID(t), randomID(t)
		setPolicy(t, db, "org", "", 1000)
		setPolicy(t, db, "flavor", flavor, 200)
		setPolicy(t, db, "session", own, 30)

		type lookup struct {
			flavor, session string
			limit           int64
		}
		bySession := lookup{flavor, own, 30}
		byFlavor := lookup{flavor, inFlavor, 200}
		byOrg := lookup{"another-" + flavor, other, 1000}
		for _, order := range [][]lookup{
			{byOrg, byFlavor, bySession}, {byOrg, bySession, byFlavor},
			{byFlavor, byOrg, bySession}, {byFlavor, bySession, byOrg},
			{bySession, byOrg, byFlavor}, {bySession, byFlavor, byOrg},
		} {
			p := newPolicyProbe(db)
			for _, l := range order {
				policy, err := p.getPolicy(context.Background(), l.flavor, l.session)
				if err != nil {
					t.Fatal(err)
				}
				if policy == nil || *policy.TokenLimit != l.limit {
					t.Errorf("order %v: %+v got %+v", order, l, policy)
				}
			}
			for _, l := range order {
				p.want(t, "repeated", l.flavor, l.session, l.limit)
			}
		}
	})
}

// A scope without a policy is remembered too, so a session with no
// policy at all costs no read per call either.
func TestGetPolicy_NoPolicyIsCachedForTheShortTime(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newPolicyProbe(db)
		flavor, session := "policy-none-"+randomID(t), randomID(t)
		p.want(t, "first call", flavor, session, 0, "session", "flavor", "org")
		p.clock = p.clock.Add(absentPolicyTTL - time.Millisecond)
		p.want(t, "inside the window", flavor, session, 0)
		p.clock = p.clock.Add(time.Millisecond)
		p.want(t, "after the window", flavor, session, 0, "session", "flavor", "org")
		// A call that names no flavor reads no flavor policy.
		p.want(t, "no flavor", "", session, 0)
	})
}

// Policies created mid-session apply once the remembered absence
// expires, each above the wider one that is still cached.
func TestGetPolicy_CreatedMidSession(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newPolicyProbe(db)
		flavor, session := "policy-created-"+randomID(t), randomID(t)
		setPolicy(t, db, "org", "", 1000)
		p.want(t, "org only", flavor, session, 1000, "session", "flavor", "org")

		setPolicy(t, db, "flavor", flavor, 200)
		p.want(t, "flavor policy just created", flavor, session, 1000)
		p.clock = p.clock.Add(absentPolicyTTL)
		p.want(t, "flavor policy after the window", flavor, session, 200, "session", "flavor")

		setPolicy(t, db, "session", session, 30)
		p.clock = p.clock.Add(absentPolicyTTL)
		p.want(t, "session policy after the window", flavor, session, 30, "session")
		p.want(t, "nothing changed", flavor, session, 30)
	})
}

// An edited policy is read again after policyCacheTTL, and a deleted one
// gives way to the next wider scope then.
func TestGetPolicy_EditedAndDeletedMidSession(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newPolicyProbe(db)
		flavor, session := "policy-deleted-"+randomID(t), randomID(t)
		setPolicy(t, db, "org", "", 1000)
		setPolicy(t, db, "session", session, 30)
		p.want(t, "first call", flavor, session, 30, "session")

		setPolicy(t, db, "session", session, 40)
		p.clock = p.clock.Add(policyCacheTTL - time.Millisecond)
		p.want(t, "edited, still cached", flavor, session, 30)
		p.clock = p.clock.Add(time.Millisecond)
		p.want(t, "edited, expired", flavor, session, 40, "session")

		dropPolicy(t, db, "session", session)
		p.clock = p.clock.Add(policyCacheTTL)
		p.want(t, "deleted, expired", flavor, session, 1000, "session", "flavor", "org")
	})
}

// A failed read is an error, not "no policy": it neither falls through
// to the wider scope's limits nor is remembered.
func TestGetPolicy_FailedReadIsNotAnAbsentPolicy(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newPolicyProbe(db)
		flavor, session := "policy-error-"+randomID(t), randomID(t)
		setPolicy(t, db, "org", "", 1000)
		p.want(t, "org cached", flavor, session, 1000, "session", "flavor", "org")
		setPolicy(t, db, "session", session, 30)
		p.clock = p.clock.Add(absentPolicyTTL)

		p.fail = errors.New("database is away")
		if policy, err := p.getPolicy(context.Background(), flavor, session); !errors.Is(err, p.fail) || policy != nil {
			t.Fatalf("getPolicy = %+v, %v; want the read's error", policy, err)
		}
		p.fail = nil
		p.want(t, "database back", flavor, session, 30, "session")
	})
}

// Entries of sessions that never end are swept once expired, and a
// closed session's entry goes at once.
func TestPolicyCache_StaysBounded(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newPolicyProbe(db)
		flavor := "policy-bounded-" + randomID(t)
		for range 50 {
			p.want(t, "a session's first call", flavor, randomID(t), 0, p.firstReads()...)
		}
		p.clock = p.clock.Add(absentPolicyTTL)
		last := randomID(t)
		p.want(t, "after the window", flavor, last, 0, "session", "flavor", "org")
		if n := len(p.cache); n != 3 {
			t.Errorf("entries after the sweep = %d, want 3 (session, flavor, org)", n)
		}
		p.ForgetSession(last)
		if _, ok := p.cache[policyKey("session", last)]; ok {
			t.Error("a closed session's entry is still cached")
		}
		p.InvalidateCache(flavor)
		if n := len(p.cache); n != 0 {
			t.Errorf("entries after InvalidateCache = %d, want 0", n)
		}
	})
}

// firstReads is what a new session's first lookup reads: its own scope,
// and the shared ones only while they are not cached.
func (p *policyProbe) firstReads() []string {
	if len(p.cache) == 0 {
		return []string{"session", "flavor", "org"}
	}
	return []string{"session"}
}

// Through the whole evaluator: an org policy cached by another flavor's
// call does not stop a session its flavor policy allows, and the
// reverse, whichever call comes first.
func TestEvaluate_OrgAndFlavorPolicyInBothOrders(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		for _, orgFirst := range []bool{true, false} {
			t.Run(fmt.Sprintf("org first %v", orgFirst), func(t *testing.T) {
				p := newTestProcessor(db)
				agentID := seedTestAgent(t, db)
				roomy := "policy-roomy-" + randomID(t)
				setPolicy(t, db, "org", "", 50)
				setPolicy(t, db, "flavor", roomy, 1_000_000)
				call := func(flavor string) string {
					sessionID := randomID(t)
					cleanupSession(t, db, sessionID)
					t.Cleanup(func() { _, _ = db.ExecContext(ctx, `DELETE FROM directives WHERE session_id = $1`, sessionID) })
					start := startEvent(sessionID, agentID, false)
					start.Flavor = flavor
					post := contentCall(sessionID, agentID, false)
					tokens := 100
					post.Flavor, post.TokensTotal, post.HasContent, post.Content = flavor, &tokens, false, nil
					if err := p.Process(ctx, start); err != nil {
						t.Fatal(err)
					}
					if err := p.Process(ctx, post); err != nil {
						t.Fatal(err)
					}
					return sessionID
				}
				var inRoomy, inOrg string
				if orgFirst {
					inOrg = call("policy-tight-" + randomID(t))
					inRoomy = call(roomy)
				} else {
					inRoomy = call(roomy)
					inOrg = call("policy-tight-" + randomID(t))
				}
				const shutdowns = `SELECT count(*) FROM directives WHERE session_id = $1 AND action = 'shutdown'`
				if n := countRows(t, db, shutdowns, inOrg); n != 1 {
					t.Errorf("session under the org policy: shutdowns = %d, want 1", n)
				}
				if n := countRows(t, db, shutdowns, inRoomy); n != 0 {
					t.Errorf("session its flavor policy allows: shutdowns = %d, want 0", n)
				}
			})
		}
	})
}
