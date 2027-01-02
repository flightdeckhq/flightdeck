// MCP Protection Policy store tests. Use the same newTestStore +
// dbURLForTest pattern as agents_reconcile_test.go. Tests skip
// cleanly when no TEST_POSTGRES_URL / FLIGHTDECK_POSTGRES_URL is
// set so `go test ./...` stays green on workstations without a
// running dev stack.
//
// Each test creates an isolated fixture (random flavor name) so
// concurrent test runs don't collide on the (scope, scope_value)
// uniqueness invariant. t.Cleanup wipes after each test.

package store

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/api/mcpidentity"
	"github.com/flightdeckhq/flightdeck/storage"
)

// fingerprintLiteral stands for an entry's fingerprint. The store takes
// fingerprints from the handler, so store tests can use any 16+ hex string.
func fingerprintLiteral(seed string) string {
	// Stable per-seed pseudo-fingerprint sufficient for store
	// uniqueness — store tests don't validate the hash itself,
	// only that lookups by fingerprint hit the right row.
	const padding = "0000000000000000"
	out := strings.Repeat("0", 16) + seed
	if len(out) < 64 {
		out += strings.Repeat("0", 64-len(out))
	}
	_ = padding
	return out[:64]
}

func uniqueFlavor(t *testing.T) string {
	t.Helper()
	return "test-mcp-" + randomUUID(t)[:8]
}

func cleanupMCPPolicyByFlavor(t *testing.T, s *Store, flavor string) {
	t.Helper()
	ctx := context.Background()
	if _, err := s.db.ExecContext(ctx,
		`DELETE FROM mcp_policies WHERE scope = 'flavor' AND scope_value = $1`,
		flavor); err != nil {
		t.Logf("cleanup mcp_policies: %v", err)
	}
}

func TestEnsureGlobalMCPPolicyIdempotent(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		// First call may insert (or no-op if a prior test / API run
		// already created the singleton). Both calls return nil.
		if err := store.EnsureGlobalMCPPolicy(ctx); err != nil {
			t.Fatalf("first ensure: %v", err)
		}
		if err := store.EnsureGlobalMCPPolicy(ctx); err != nil {
			t.Fatalf("second ensure (idempotency): %v", err)
		}

		// Verify exactly one global row exists.
		var count int
		if err := store.db.Reader().QueryRowContext(ctx,
			`SELECT count(*) FROM mcp_policies WHERE scope = 'global'`,
		).Scan(&count); err != nil {
			t.Fatalf("count global: %v", err)
		}
		if count != 1 {
			t.Errorf("expected 1 global policy, got %d", count)
		}
	})
}

// TestGlobalMCPPolicySeededByMigration asserts the post-migration
// invariant from migration 000019: a fresh dev stack has the global
// policy row present without anyone calling EnsureGlobalMCPPolicy.
// This guards the cold-boot race where api boots before workers has
// applied migrations -- the seed migration is the single writer that
// guarantees the row exists, and this test fails loudly if the seed
// is dropped, mode drifts off the blocklist default, or
// block_on_uncertainty drifts off false.
func TestGlobalMCPPolicySeededByMigration(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		var (
			count              int
			mode               *string
			blockOnUncertainty bool
		)
		if err := store.db.Reader().QueryRowContext(ctx, `
			SELECT count(*) FROM mcp_policies WHERE scope = 'global'
		`).Scan(&count); err != nil {
			t.Fatalf("count global rows: %v", err)
		}
		if count != 1 {
			t.Fatalf("expected exactly 1 global mcp_policies row post-migration, got %d", count)
		}

		if err := store.db.Reader().QueryRowContext(ctx, `
			SELECT mode, block_on_uncertainty
			  FROM mcp_policies
			 WHERE scope = 'global'
		`).Scan(&mode, &blockOnUncertainty); err != nil {
			t.Fatalf("read global row: %v", err)
		}
		if mode == nil || *mode != "blocklist" {
			t.Errorf("seed mode = %v, want \"blocklist\"", mode)
		}
		if blockOnUncertainty {
			t.Errorf("seed block_on_uncertainty = true, want false")
		}
	})
}

func TestGetGlobalMCPPolicyAlwaysReturns(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		if err := store.EnsureGlobalMCPPolicy(ctx); err != nil {
			t.Fatalf("ensure: %v", err)
		}
		policy, err := store.GetGlobalMCPPolicy(ctx)
		if err != nil {
			t.Fatalf("GetGlobalMCPPolicy: %v", err)
		}
		if policy == nil {
			t.Fatal("expected non-nil global policy")
		}
		if policy.Scope != "global" {
			t.Errorf("scope = %q, want global", policy.Scope)
		}
		if policy.ScopeValue != nil {
			t.Errorf("scope_value = %v, want nil", policy.ScopeValue)
		}
		if policy.Mode == nil || (*policy.Mode != "blocklist" && *policy.Mode != "allowlist") {
			t.Errorf("mode = %v, want blocklist or allowlist", policy.Mode)
		}
	})
}

func TestCreateMCPPolicyRoundTrip(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })

		mut := MCPPolicyMutation{BlockOnUncertainty: true}
		enforce := "block"
		resolved := []MCPPolicyEntry{{
			ServerURLCanonical: "https://maps.example.com/sse",
			ServerName:         "maps",
			Fingerprint:        fingerprintLiteral("maps"),
			EntryKind:          "allow",
			Enforcement:        &enforce,
		}}

		created, err := store.CreateMCPPolicy(ctx, flavor, mut, resolved, nil)
		if err != nil {
			t.Fatalf("CreateMCPPolicy: %v", err)
		}
		if !created.BlockOnUncertainty {
			t.Errorf("BlockOnUncertainty = false, want true")
		}
		if len(created.Entries) != 1 {
			t.Fatalf("entries len = %d, want 1", len(created.Entries))
		}

		fetched, err := store.GetMCPPolicy(ctx, flavor)
		if err != nil {
			t.Fatalf("GetMCPPolicy: %v", err)
		}
		if fetched == nil || fetched.ID != created.ID {
			t.Fatalf("fetch round-trip mismatch")
		}
		if len(fetched.Entries) != 1 || fetched.Entries[0].ServerName != "maps" {
			t.Errorf("entry round-trip mismatch: %+v", fetched.Entries)
		}
	})
}

func TestCreateMCPPolicyRejectsDuplicateFlavor(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })

		mut := MCPPolicyMutation{BlockOnUncertainty: false}
		if _, err := store.CreateMCPPolicy(ctx, flavor, mut, nil, nil); err != nil {
			t.Fatalf("first create: %v", err)
		}
		_, err := store.CreateMCPPolicy(ctx, flavor, mut, nil, nil)
		if err != ErrMCPPolicyAlreadyExists {
			t.Errorf("expected ErrMCPPolicyAlreadyExists, got %v", err)
		}
	})
}

func TestUpdateMCPPolicyReplacesEntries(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })

		mut := MCPPolicyMutation{BlockOnUncertainty: false}
		if _, err := store.CreateMCPPolicy(ctx, flavor, mut, nil, nil); err != nil {
			t.Fatalf("create: %v", err)
		}

		mut2 := MCPPolicyMutation{BlockOnUncertainty: true}
		enforce := "warn"
		entries := []MCPPolicyEntry{{
			ServerURLCanonical: "https://x.example.com",
			ServerName:         "x",
			Fingerprint:        fingerprintLiteral("x"),
			EntryKind:          "deny",
			Enforcement:        &enforce,
		}}
		updated, err := store.UpdateMCPPolicy(ctx, "flavor", flavor, mut2, entries, nil, nil)
		if err != nil {
			t.Fatalf("update: %v", err)
		}
		if !updated.BlockOnUncertainty {
			t.Errorf("BlockOnUncertainty = false after update, want true")
		}
		if len(updated.Entries) != 1 {
			t.Errorf("entry count after update = %d, want 1", len(updated.Entries))
		}
	})
}

func TestDeleteMCPPolicyPreservesAuditLog(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })

		if _, err := store.CreateMCPPolicy(ctx, flavor,
			MCPPolicyMutation{BlockOnUncertainty: false}, nil, nil); err != nil {
			t.Fatalf("create: %v", err)
		}
		if err := store.DeleteMCPPolicy(ctx, flavor, nil); err != nil {
			t.Fatalf("delete: %v", err)
		}

		// Policy gone
		if p, err := store.GetMCPPolicy(ctx, flavor); err != nil {
			t.Fatalf("get after delete: %v", err)
		} else if p != nil {
			t.Errorf("expected nil policy after delete, got %+v", p)
		}

		// Audit log row survives with policy_id NULL after the SET NULL
		// cascade.
		var count int
		if err := store.db.Reader().QueryRowContext(ctx,
			`SELECT count(*) FROM mcp_policy_audit_log
			   WHERE event_type = 'policy_deleted'
			     AND payload->>'flavor' = $1`, flavor,
		).Scan(&count); err != nil {
			t.Fatalf("count audit: %v", err)
		}
		if count == 0 {
			t.Errorf("expected audit-log row to survive delete")
		}
	})
}

func TestResolveMCPPolicyPrecedence(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		if err := store.EnsureGlobalMCPPolicy(ctx); err != nil {
			t.Fatalf("ensure global: %v", err)
		}

		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })

		flavorEntryFP := fingerprintLiteral("flavor-only")
		globalEntryFP := fingerprintLiteral("global-only")
		unmatchedFP := fingerprintLiteral("unmatched")

		enforce := "block"
		flavorEntries := []MCPPolicyEntry{{
			ServerURLCanonical: "https://flavor.example.com",
			ServerName:         "flavor-srv",
			Fingerprint:        flavorEntryFP,
			EntryKind:          "deny",
			Enforcement:        &enforce,
		}}
		if _, err := store.CreateMCPPolicy(ctx, flavor,
			MCPPolicyMutation{BlockOnUncertainty: false}, flavorEntries, nil); err != nil {
			t.Fatalf("create flavor: %v", err)
		}

		// Seed a global entry directly (avoiding mutation of the
		// shared global policy in test concurrency would require a
		// separate test database; a single global row is acceptable
		// for local sequential test runs).
		globalPolicy, err := store.GetGlobalMCPPolicy(ctx)
		if err != nil {
			t.Fatalf("get global: %v", err)
		}
		if _, err := store.db.ExecContext(ctx, `
			INSERT INTO mcp_policy_entries (policy_id, server_url_canonical,
			    server_name, fingerprint, entry_kind, enforcement)
			VALUES ($1, $2, $3, $4, 'allow', NULL)`,
			globalPolicy.ID, "https://global.example.com", "global-srv", globalEntryFP); err != nil {
			t.Fatalf("seed global entry: %v", err)
		}
		t.Cleanup(func() {
			_, _ = store.db.ExecContext(ctx,
				`DELETE FROM mcp_policy_entries WHERE fingerprint = $1`, globalEntryFP)
		})

		// Step 1: flavor entry wins
		r, err := store.ResolveMCPPolicy(ctx, flavor, "https://flavor.example.com", flavorEntryFP)
		if err != nil {
			t.Fatalf("resolve flavor: %v", err)
		}
		if r.DecisionPath != "flavor_entry" {
			t.Errorf("decision_path = %q, want flavor_entry", r.DecisionPath)
		}
		if r.Decision != "block" {
			t.Errorf("decision = %q, want block", r.Decision)
		}

		// Step 2: global entry catches when flavor has no opinion
		r, err = store.ResolveMCPPolicy(ctx, flavor, "https://global.example.com", globalEntryFP)
		if err != nil {
			t.Fatalf("resolve global: %v", err)
		}
		if r.DecisionPath != "global_entry" {
			t.Errorf("decision_path = %q, want global_entry", r.DecisionPath)
		}
		if r.Decision != "allow" {
			t.Errorf("decision = %q, want allow", r.Decision)
		}

		// Step 3: mode default applies to truly unknown URLs
		r, err = store.ResolveMCPPolicy(ctx, flavor, "https://unmatched.example.com", unmatchedFP)
		if err != nil {
			t.Fatalf("resolve mode default: %v", err)
		}
		if r.DecisionPath != "mode_default" {
			t.Errorf("decision_path = %q, want mode_default", r.DecisionPath)
		}
	})
}

func TestListMCPPolicyAuditLog(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })

		if _, err := store.CreateMCPPolicy(ctx, flavor,
			MCPPolicyMutation{BlockOnUncertainty: false}, nil, nil); err != nil {
			t.Fatalf("create: %v", err)
		}
		if _, err := store.UpdateMCPPolicy(ctx, "flavor", flavor,
			MCPPolicyMutation{BlockOnUncertainty: true}, nil, nil, nil); err != nil {
			t.Fatalf("update: %v", err)
		}

		logs, err := store.ListMCPPolicyAuditLog(ctx, "flavor", flavor, "", nil, nil, 50, 0)
		if err != nil {
			t.Fatalf("list audit log: %v", err)
		}
		if len(logs) < 2 {
			t.Errorf("expected >= 2 audit-log rows (create + update), got %d", len(logs))
		}
		// Most recent first
		if logs[0].EventType != "policy_updated" {
			t.Errorf("first log event_type = %q, want policy_updated", logs[0].EventType)
		}
	})
}

// Audit-log rows that share an occurred_at still list in a fixed order.
// On SQLite the timestamp has millisecond precision, so consecutive
// changes can share it, and the row id is a random UUID: the list must
// then follow insertion order, newest first. On Postgres rows of one
// change share the transaction's timestamp, and two reads must agree.
func TestListMCPPolicyAuditLog_SameInstantRowsKeepAStableOrder(t *testing.T) {
	// sameInstantRows is enough rows that a random tie-break would
	// misorder at least one pair on all but one run in 20! (about 4e-19).
	const sameInstantRows = 20
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()
		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })

		policy, err := store.CreateMCPPolicy(ctx, flavor,
			MCPPolicyMutation{BlockOnUncertainty: false}, nil, nil)
		if err != nil {
			t.Fatalf("create: %v", err)
		}
		// One instant for every row, later than the create's own row.
		instant := testNow().Add(time.Hour).UTC().Truncate(time.Millisecond)
		want := make([]string, 0, sameInstantRows)
		for i := 0; i < sameInstantRows; i++ {
			payload := fmt.Sprintf(`{"n": %d}`, i)
			if _, err := store.db.ExecContext(ctx, `
				INSERT INTO mcp_policy_audit_log (policy_id, event_type, payload, occurred_at)
				VALUES ($1, 'policy_updated', $2, $3)`,
				policy.ID, payload, instant); err != nil {
				t.Fatalf("insert audit row %d: %v", i, err)
			}
			want = append([]string{payload}, want...) // newest first
		}

		list := func() []string {
			logs, err := store.ListMCPPolicyAuditLog(ctx, "flavor", flavor, "policy_updated", nil, nil, 50, 0)
			if err != nil {
				t.Fatalf("list audit log: %v", err)
			}
			got := make([]string, 0, len(logs))
			for _, l := range logs {
				got = append(got, strings.ReplaceAll(string(l.Payload), " ", ""))
			}
			return got
		}
		first := list()
		if len(first) != sameInstantRows {
			t.Fatalf("listed %d rows, want %d", len(first), sameInstantRows)
		}
		if second := list(); !slices.Equal(first, second) {
			t.Errorf("two reads disagree on the order:\n%v\n%v", first, second)
		}
		if store.db.Backend == storage.SQLite {
			for i := range want {
				want[i] = strings.ReplaceAll(want[i], " ", "")
			}
			if !slices.Equal(first, want) {
				t.Errorf("order is not newest-inserted first:\n got %v\nwant %v", first, want)
			}
		}
	})
}

func TestGetMCPPolicyMetricsEmptyByDefault(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })

		if _, err := store.CreateMCPPolicy(ctx, flavor,
			MCPPolicyMutation{BlockOnUncertainty: false}, nil, nil); err != nil {
			t.Fatalf("create: %v", err)
		}
		metrics, err := store.GetMCPPolicyMetrics(ctx, "flavor", flavor, "24h")
		if err != nil {
			t.Fatalf("metrics: %v", err)
		}
		if len(metrics.WarnsPerServer) != 0 || len(metrics.BlocksPerServer) != 0 {
			t.Errorf("expected empty per-server metrics for a policy with no events, got %+v", metrics)
		}
		if metrics.Period != "24h" {
			t.Errorf("period = %q, want 24h", metrics.Period)
		}
	})
}

func TestGetMCPPolicyMetricsRejectsBadPeriod(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		if _, err := store.GetMCPPolicyMetrics(ctx, "flavor", "x", "garbage"); err == nil {
			t.Errorf("expected error for invalid period")
		}
	})
}

func TestUpdateMissingPolicyReturnsNotFound(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		flavor := "test-mcp-missing-" + randomUUID(t)[:8]
		_, err := store.UpdateMCPPolicy(ctx, "flavor", flavor,
			MCPPolicyMutation{BlockOnUncertainty: false}, nil, nil, nil)
		if err != ErrMCPPolicyNotFound {
			t.Errorf("expected ErrMCPPolicyNotFound, got %v", err)
		}
	})
}

// TestMigration000020DroppedVersioningSchema asserts the no-version-history
// invariants: “mcp_policy_versions“ table doesn't exist and
// “mcp_policies“ has no “version“ column. Mirrors the global-policy seed-
// migration regression test pattern. Guards against a future
// rollback or accidental migration revert.
func TestMigration000020DroppedVersioningSchema(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		// Each engine's catalogue: information_schema on Postgres,
		// sqlite_master and PRAGMA table_info on SQLite.
		tableSQL := `SELECT count(*) FROM information_schema.tables
			 WHERE table_schema = 'public' AND table_name = 'mcp_policy_versions'`
		columnSQL := `SELECT count(*) FROM information_schema.columns
			 WHERE table_schema = 'public' AND table_name = 'mcp_policies' AND column_name = 'version'`
		if store.db.Backend == storage.SQLite {
			tableSQL = `SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = 'mcp_policy_versions'`
			columnSQL = `SELECT count(*) FROM pragma_table_info('mcp_policies') WHERE name = 'version'`
		}

		var tableCount int
		if err := store.db.Reader().QueryRowContext(ctx, tableSQL).Scan(&tableCount); err != nil {
			t.Fatalf("query catalogue for table: %v", err)
		}
		if tableCount != 0 {
			t.Errorf("mcp_policy_versions table still exists post-migration 000020")
		}

		var colCount int
		if err := store.db.Reader().QueryRowContext(ctx, columnSQL).Scan(&colCount); err != nil {
			t.Fatalf("query catalogue for column: %v", err)
		}
		if colCount != 0 {
			t.Errorf("mcp_policies.version column still exists post-migration 000020")
		}
	})
}

func TestResolveMCPPolicyMatchesOnURLAndPicksTheStrictestEntry(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()

		if err := store.EnsureGlobalMCPPolicy(ctx); err != nil {
			t.Fatalf("ensure global: %v", err)
		}
		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })

		// Two entries for one URL under different names: an allow and a
		// deny that warns. The URL matches whatever name the server reports
		// (or none), and the stricter entry wins.
		warn := "warn"
		entries := []MCPPolicyEntry{
			{
				ServerURLCanonical: "https://shared.example.com/mcp",
				ServerName:         "old-name",
				Fingerprint:        fingerprintLiteral("shared-allow"),
				EntryKind:          "allow",
			},
			{
				ServerURLCanonical: "https://shared.example.com/mcp",
				ServerName:         "new-name",
				Fingerprint:        fingerprintLiteral("shared-warn"),
				EntryKind:          "deny",
				Enforcement:        &warn,
			},
		}
		if _, err := store.CreateMCPPolicy(ctx, flavor,
			MCPPolicyMutation{BlockOnUncertainty: false}, entries, nil); err != nil {
			t.Fatalf("create flavor: %v", err)
		}

		r, err := store.ResolveMCPPolicy(ctx, flavor, "https://shared.example.com/mcp", fingerprintLiteral("renamed"))
		if err != nil {
			t.Fatalf("resolve: %v", err)
		}
		if r.DecisionPath != "flavor_entry" || r.Decision != "warn" {
			t.Errorf("got %s / %s, want flavor_entry / warn", r.DecisionPath, r.Decision)
		}
	})
}

// setGlobalPolicy replaces the global policy for one test.
func setGlobalPolicy(t *testing.T, s *Store, mode string, entries []MCPPolicyEntry) {
	t.Helper()
	ctx := context.Background()
	if err := s.EnsureGlobalMCPPolicy(ctx); err != nil {
		t.Fatalf("ensure global: %v", err)
	}
	before, err := s.GetGlobalMCPPolicy(ctx)
	if err != nil {
		t.Fatalf("get global: %v", err)
	}
	put := func(mode *string, uncertainty bool, entries []MCPPolicyEntry) error {
		_, err := s.UpdateMCPPolicy(ctx, "global", "",
			MCPPolicyMutation{Mode: mode, BlockOnUncertainty: uncertainty}, entries, nil, nil)
		return err
	}
	t.Cleanup(func() {
		if err := put(before.Mode, before.BlockOnUncertainty, before.Entries); err != nil {
			t.Errorf("restore global: %v", err)
		}
	})
	if err := put(&mode, false, entries); err != nil {
		t.Fatalf("set global: %v", err)
	}
}

// policyEntry is an entry as the database holds it. enforcement "" is
// none.
func policyEntry(address, kind, enforcement string) MCPPolicyEntry {
	e := MCPPolicyEntry{
		ServerURLCanonical: address,
		ServerName:         "srv",
		Fingerprint:        fingerprintLiteral(address),
		EntryKind:          kind,
	}
	if enforcement != "" {
		e.Enforcement = &enforcement
	}
	return e
}

func TestResolveMCPPolicyComparesShownForms(t *testing.T) {
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()
		setGlobalPolicy(t, store, "blocklist", nil)
		flavor := uniqueFlavor(t)
		t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })
		if _, err := store.CreateMCPPolicy(ctx, flavor, MCPPolicyMutation{}, []MCPPolicyEntry{
			policyEntry("https://${MCP_HOST:-mcp.example.com}/mcp", "deny", ""),
			// As versions that decoded the path, and read a WebSocket URL as
			// a command, stored them.
			policyEntry("https://old.example.com/a b/mcp", "deny", ""),
			policyEntry("stdio://wss://ws.example.com/mcp?x=1", "deny", ""),
			policyEntry("named://claude.ai/My Docs", "deny", ""),
			policyEntry("${API_BASE_URL:-https://api.example.com}/mcp", "deny", ""),
			policyEntry("${TOOLS}/server", "deny", ""),
		}, nil); err != nil {
			t.Fatalf("create flavor: %v", err)
		}
		for shown, want := range map[string]string{
			"https://${MCP_HOST}/mcp":           "flavor_entry",
			"https://old.example.com/a%20b/mcp": "flavor_entry",
			"wss://ws.example.com/mcp":          "flavor_entry",
			"named://claude.ai/My Docs":         "flavor_entry",
			// The entry's own shown form, and what a caller that does not
			// know it for a URL makes of it.
			"${API_BASE_URL}/mcp":         "flavor_entry",
			"stdio://${API_BASE_URL}/mcp": "flavor_entry",
			// The other way round: only the query had a URL as its default.
			"${TOOLS}/server":             "flavor_entry",
			"stdio://${API_BASE_URL}/sse": "mode_default",
			"https://${OTHER_HOST}/mcp":   "mode_default",
			"https://mcp.example.com/mcp": "mode_default",
			"named://claude.ai/my docs":   "mode_default",
		} {
			r, err := store.ResolveMCPPolicy(ctx, flavor, shown, "fp")
			if err != nil {
				t.Fatalf("resolve %q: %v", shown, err)
			}
			if r.DecisionPath != want {
				t.Errorf("%q: decision_path = %q, want %q", shown, r.DecisionPath, want)
			}
		}
	})
}

// matchingCase is one server and one entry of the identity algorithm's
// cases, which the sensor and the plugin decide too.
type matchingCase struct {
	ID      string           `json:"id"`
	Entry   string           `json:"entry"`
	Kind    mcpidentity.Kind `json:"kind"`
	Text    string           `json:"text"`
	Applies []string         `json:"applies"`
	Preview []string         `json:"preview"`
}

type sharedCases struct {
	Matching  []matchingCase `json:"matching"`
	Decisions []decisionCase `json:"decisions"`
}

func loadSharedCases(t *testing.T) sharedCases {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "mcp_identity_vectors.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file sharedCases
	if err := json.Unmarshal(data, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.Matching) == 0 || len(file.Decisions) == 0 {
		t.Fatal("contracts/mcp_identity_vectors.json holds no matching cases or no decisions")
	}
	return file
}

// A client decides on the server's address and the agent's environment. The
// API is given the shown form alone, so it answers some cases otherwise.
func TestResolveMCPPolicyAnswersTheSharedCases(t *testing.T) {
	cases := loadSharedCases(t).Matching
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()
		setGlobalPolicy(t, store, "blocklist", nil)
		for _, tc := range cases {
			want := tc.Preview
			if want == nil {
				want = tc.Applies
			}
			shown := mcpidentity.ShownForm(tc.Text, tc.Kind, "srv")
			got := []string{}
			for kind, mode := range map[string]string{"allow": "allowlist", "deny": "blocklist"} {
				if _, err := store.UpdateMCPPolicy(ctx, "global", "", MCPPolicyMutation{Mode: &mode},
					[]MCPPolicyEntry{policyEntry(tc.Entry, kind, "")}, nil, nil); err != nil {
					t.Fatalf("%s: set global: %v", tc.ID, err)
				}
				r, err := store.ResolveMCPPolicy(ctx, "", shown, "fp")
				if err != nil {
					t.Fatalf("%s: resolve: %v", tc.ID, err)
				}
				if r.DecisionPath == "global_entry" {
					got = append(got, kind)
				}
			}
			slices.Sort(got)
			if !slices.Equal(got, want) {
				t.Errorf("%s: entry %q for %q: applies to %q, want %q", tc.ID, tc.Entry, shown, got, want)
			}
		}
	})
}

// decisionCase is a command with a credential, and entries for both of its
// forms, which the sensor and the plugin decide too. Entries are an address and
// what it says: allow, warn or block.
type decisionCase struct {
	ID              string      `json:"id"`
	Mode            string      `json:"mode"`
	Flavor          [][2]string `json:"flavor"`
	Global          [][2]string `json:"global"`
	Text            string      `json:"text"`
	Decision        string      `json:"decision"`
	Path            string      `json:"path"`
	PreviewDecision string      `json:"preview_decision"`
	PreviewPath     string      `json:"preview_path"`
}

func TestResolveMCPPolicyDecidesAboutACommandWithACredentialAsAClientDoes(t *testing.T) {
	cases := loadSharedCases(t).Decisions
	entries := func(pairs [][2]string) []MCPPolicyEntry {
		var out []MCPPolicyEntry
		for _, pair := range pairs {
			if pair[1] == "allow" {
				out = append(out, policyEntry(pair[0], "allow", ""))
			} else {
				out = append(out, policyEntry(pair[0], "deny", pair[1]))
			}
		}
		return out
	}
	eachStore(t, func(t *testing.T, store *Store) {
		ctx := context.Background()
		for _, tc := range cases {
			setGlobalPolicy(t, store, tc.Mode, entries(tc.Global))
			flavor := uniqueFlavor(t)
			t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })
			if _, err := store.CreateMCPPolicy(ctx, flavor, MCPPolicyMutation{}, entries(tc.Flavor), nil); err != nil {
				t.Fatalf("%s: create flavor: %v", tc.ID, err)
			}
			if tc.PreviewDecision == "" {
				tc.PreviewDecision, tc.PreviewPath = tc.Decision, tc.Path
			}
			r, err := store.ResolveMCPPolicy(ctx, flavor, mcpidentity.ShownForm(tc.Text, mcpidentity.KindCommand, "srv"), "fp")
			if err != nil {
				t.Fatalf("%s: resolve: %v", tc.ID, err)
			}
			if r.Decision != tc.PreviewDecision || r.DecisionPath != tc.PreviewPath {
				t.Errorf("%s: %s / %s, want %s / %s", tc.ID, r.Decision, r.DecisionPath, tc.PreviewDecision, tc.PreviewPath)
			}
		}
	})
}

func TestResolveMCPPolicyGivesAnUnreadableURLTheStrictestDecision(t *testing.T) {
	const url = "https://a.example.com/mcp"
	allow := policyEntry(url, "allow", "")
	warn := policyEntry(url, "deny", "warn")
	ask := policyEntry(url, "deny", "interactive")
	deny := policyEntry(url, "deny", "")
	for _, tc := range []struct {
		name           string
		mode           string
		global, flavor []MCPPolicyEntry
		decision, path string
	}{
		{"no entries, blocklist", "blocklist", nil, nil, "allow", "mode_default"},
		{"no entries, allowlist", "allowlist", nil, nil, "block", "mode_default"},
		{"an allow entry lets nothing through", "allowlist", []MCPPolicyEntry{allow}, []MCPPolicyEntry{allow}, "block", "mode_default"},
		{"a global deny counts beside a flavor allow", "blocklist", []MCPPolicyEntry{deny}, []MCPPolicyEntry{allow}, "block", "global_entry"},
		{"a warning is stricter than the default", "blocklist", []MCPPolicyEntry{warn}, nil, "warn", "global_entry"},
		{"the global policy can be the stricter", "blocklist", []MCPPolicyEntry{deny}, []MCPPolicyEntry{warn}, "block", "global_entry"},
		{"the flavor can be the stricter", "blocklist", []MCPPolicyEntry{warn}, []MCPPolicyEntry{ask}, "interactive", "flavor_entry"},
		{"the mode can be the stricter", "allowlist", []MCPPolicyEntry{warn}, []MCPPolicyEntry{ask}, "block", "mode_default"},
		{"equal decisions name the flavor's", "allowlist", []MCPPolicyEntry{deny}, []MCPPolicyEntry{deny}, "block", "flavor_entry"},
		{"entries that are no URL do not count", "blocklist", []MCPPolicyEntry{
			policyEntry("stdio://npx srv", "deny", ""), policyEntry("named://claude.ai/x", "deny", ""),
		}, nil, "allow", "mode_default"},
		{"an entry that may be a URL counts", "blocklist", []MCPPolicyEntry{
			policyEntry("${BASE}/mcp", "deny", ""),
		}, nil, "block", "global_entry"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			eachStore(t, func(t *testing.T, store *Store) {
				ctx := context.Background()
				setGlobalPolicy(t, store, tc.mode, tc.global)
				flavor := uniqueFlavor(t)
				t.Cleanup(func() { cleanupMCPPolicyByFlavor(t, store, flavor) })
				if _, err := store.CreateMCPPolicy(ctx, flavor, MCPPolicyMutation{}, tc.flavor, nil); err != nil {
					t.Fatalf("create flavor: %v", err)
				}
				r, err := store.ResolveMCPPolicy(ctx, flavor, "named://unreadable/srv", "fp")
				if err != nil {
					t.Fatalf("resolve: %v", err)
				}
				if r.Decision != tc.decision || r.DecisionPath != tc.path {
					t.Errorf("got %s / %s, want %s / %s", r.Decision, r.DecisionPath, tc.decision, tc.path)
				}
			})
		})
	}
}
