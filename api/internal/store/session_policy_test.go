package store

import (
	"context"
	"strings"
	"testing"
)

// A session policy is stored under the session's id as the sessions have
// it, in lower case: the workers compare the two as text. It is found by
// either spelling, and moving a policy to a session stores it the same
// way. A flavor keeps its case.
func TestSessionPolicy_IsStoredUnderTheSessionsSpelling(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		ctx := context.Background()
		limit := int64(1000)
		id, moved := randomUUID(t), randomUUID(t)
		flavor := "Session-Policy-" + id[:8]
		policy, err := s.UpsertPolicy(ctx, Policy{Scope: "session", ScopeValue: strings.ToUpper(id), TokenLimit: &limit})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = s.DeletePolicy(ctx, policy.ID) })
		if policy.ScopeValue != id {
			t.Errorf("stored as %q, want %q", policy.ScopeValue, id)
		}
		for _, asked := range []string{id, strings.ToUpper(id)} {
			got, err := s.GetEffectivePolicy(ctx, flavor, asked)
			if err != nil || got == nil || got.ID != policy.ID {
				t.Errorf("effective policy of %s = %+v, %v; want %s", asked, got, err, policy.ID)
			}
		}

		updated, err := s.UpdatePolicy(ctx, policy.ID, Policy{Scope: "session", ScopeValue: strings.ToUpper(moved), TokenLimit: &limit})
		if err != nil || updated.ScopeValue != moved {
			t.Errorf("moved to another session: %+v, %v; want %q", updated, err, moved)
		}
		updated, err = s.UpdatePolicy(ctx, policy.ID, Policy{Scope: "flavor", ScopeValue: flavor, TokenLimit: &limit})
		if err != nil || updated.ScopeValue != flavor {
			t.Errorf("moved to a flavor: %+v, %v; want %q", updated, err, flavor)
		}
	})
}

// A session policy that an earlier release stored has the case, or the
// text, its creator gave it. A client that asks with that same text, as the
// sensor does with the session id it was started with, still gets it. A
// policy stored in lower case comes first, and a text nothing was stored
// under falls through to the flavor's.
func TestGetEffectivePolicy_FindsASessionPolicyStoredAsGiven(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		ctx := context.Background()
		flavorLimit := int64(7)
		flavor := "session-policy-" + randomUUID(t)[:8]
		forFlavor, err := s.UpsertPolicy(ctx, Policy{Scope: "flavor", ScopeValue: flavor, TokenLimit: &flavorLimit})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = s.DeletePolicy(ctx, forFlavor.ID) })

		upper := strings.ToUpper(randomUUID(t))
		mixed := strings.ToUpper(upper[:18]) + strings.ToLower(upper[18:])
		text := "My-Run-" + randomUUID(t)[:8]
		for _, older := range []string{upper, mixed, text} {
			var id string
			if err := s.db.QueryRowContext(ctx, `
				INSERT INTO token_policies (scope, scope_value, token_limit) VALUES ('session', $1, 100)
				RETURNING CAST(id AS TEXT)`, older).Scan(&id); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = s.DeletePolicy(ctx, id) })
			got, err := s.GetEffectivePolicy(ctx, flavor, older)
			if err != nil || got == nil || got.ID != id || got.ScopeValue != older {
				t.Errorf("the policy stored for %q = %+v, %v; want %s", older, got, err, id)
			}
		}

		if got, err := s.GetEffectivePolicy(ctx, flavor, strings.ToLower(upper)); err != nil || got == nil || got.ID != forFlavor.ID {
			t.Errorf("an id nothing was stored under = %+v, %v; want the flavor's policy", got, err)
		}
		limit := int64(200)
		lower, err := s.UpsertPolicy(ctx, Policy{Scope: "session", ScopeValue: upper, TokenLimit: &limit})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = s.DeletePolicy(ctx, lower.ID) })
		if got, err := s.GetEffectivePolicy(ctx, flavor, upper); err != nil || got == nil || got.ID != lower.ID {
			t.Errorf("with one stored in lower case too = %+v, %v; want that one, %s", got, err, lower.ID)
		}
	})
}
