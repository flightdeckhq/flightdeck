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
