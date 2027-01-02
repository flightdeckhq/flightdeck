package app

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/api/internal/handlers"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
	"github.com/flightdeckhq/flightdeck/api/mcpidentity"
	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// policyClient changes one policy as the dashboard does: it reads the whole
// policy, changes one entry and sends all of it back.
type policyClient struct {
	t      *testing.T
	flavor string // "" is the global policy
	store  *store.Store
}

func (c policyClient) read() store.MCPPolicy {
	c.t.Helper()
	handler := handlers.GetMCPPolicyHandler(c.store)
	if c.flavor == "" {
		handler = handlers.GetGlobalMCPPolicyHandler(c.store)
	}
	var policy store.MCPPolicy
	if rec := c.serve(handler, http.MethodGet, nil); rec.Code != http.StatusOK {
		c.t.Fatalf("GET = %d %s", rec.Code, rec.Body)
	} else if err := json.Unmarshal(rec.Body.Bytes(), &policy); err != nil {
		c.t.Fatal(err)
	}
	return policy
}

// put sends the policy with its entries changed, and returns the status and
// the body.
func (c policyClient) put(change func([]store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation) (int, string) {
	c.t.Helper()
	policy := c.read()
	mut := store.MCPPolicyMutation{Mode: policy.Mode, BlockOnUncertainty: policy.BlockOnUncertainty}
	for _, e := range policy.Entries {
		mut.Entries = append(mut.Entries, store.MCPPolicyEntryMutation{
			ServerURL: e.ServerURLCanonical, ServerName: e.ServerName, EntryKind: e.EntryKind, Enforcement: e.Enforcement,
		})
	}
	mut.Entries = change(mut.Entries)
	body, err := json.Marshal(mut)
	if err != nil {
		c.t.Fatal(err)
	}
	handler := handlers.UpdateMCPPolicyHandler(c.store)
	if c.flavor == "" {
		handler = handlers.UpdateGlobalMCPPolicyHandler(c.store)
	}
	rec := c.serve(handler, http.MethodPut, body)
	return rec.Code, rec.Body.String()
}

func (c policyClient) serve(handler http.HandlerFunc, method string, body []byte) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, "/v1/mcp-policies/x", bytes.NewReader(body))
	req.SetPathValue("flavor", c.flavor)
	rec := httptest.NewRecorder()
	handler(rec, req)
	return rec
}

func (c policyClient) addresses() []string {
	c.t.Helper()
	var out []string
	for _, e := range c.read().Entries {
		out = append(out, e.ServerURLCanonical)
	}
	slices.Sort(out)
	return out
}

// Version 0.11 stored spellings that are refused today. The entries of one
// policy that have them are changed one by one, each time with a request that
// holds all of them.
func TestAPolicyWithOlderEntriesCanBeChangedEntryByEntry(t *testing.T) {
	const (
		first  = "https://::1:8080/mcp"
		second = "https://bücher.example/mcp"
		third  = "http://127.1:9000/mcp"
		socket = "stdio://wss://ws.example/s"
	)
	older := []string{first, second, third, socket}
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		bus := storage.NewBus(db)
		t.Cleanup(func() { _ = bus.Close() })
		s := store.New(db, bus)
		var entries []store.MCPPolicyEntry
		for _, address := range older {
			entries = append(entries, store.MCPPolicyEntry{
				ServerURLCanonical: address, ServerName: "srv", EntryKind: "deny",
				Fingerprint: mcpidentity.FingerprintShort(address, "srv"),
			})
		}
		if err := s.EnsureGlobalMCPPolicy(ctx); err != nil {
			t.Fatal(err)
		}
		global := policyClient{t: t, store: s}
		before := global.read()
		t.Cleanup(func() {
			if _, err := s.UpdateMCPPolicy(ctx, "global", "", store.MCPPolicyMutation{Mode: before.Mode}, before.Entries, nil, nil); err != nil {
				t.Error(err)
			}
		})
		if _, err := s.UpdateMCPPolicy(ctx, "global", "", store.MCPPolicyMutation{Mode: before.Mode}, entries, nil, nil); err != nil {
			t.Fatal(err)
		}
		const flavor = "older-mcp-entries"
		if _, err := s.CreateMCPPolicy(ctx, flavor, store.MCPPolicyMutation{}, entries, nil); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = s.DeleteMCPPolicy(ctx, flavor, nil) })

		for _, c := range []policyClient{global, {t: t, flavor: flavor, store: s}} {
			change := func(what string, f func([]store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation, want ...string) {
				t.Helper()
				if code, body := c.put(f); code != http.StatusOK {
					t.Fatalf("policy %q, %s: %d %s", c.flavor, what, code, body)
				}
				slices.Sort(want)
				if got := c.addresses(); !slices.Equal(got, want) {
					t.Fatalf("policy %q, %s: holds %q, want %q", c.flavor, what, got, want)
				}
			}
			at := func(entries []store.MCPPolicyEntryMutation, address string) int {
				return slices.IndexFunc(entries, func(e store.MCPPolicyEntryMutation) bool { return e.ServerURL == address })
			}
			change("add an entry", func(e []store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation {
				return append(e, store.MCPPolicyEntryMutation{ServerURL: "https://New.example/mcp?k=1", ServerName: "srv", EntryKind: "deny"})
			}, append([]string{"https://new.example/mcp"}, older...)...)
			change("type one again", func(e []store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation {
				e[at(e, first)].ServerURL = "https://[::1]:8080/mcp"
				return e
			}, "https://[::1]:8080/mcp", "https://new.example/mcp", second, third, socket)
			change("delete one", func(e []store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation {
				return slices.Delete(e, at(e, second), at(e, second)+1)
			}, "https://[::1]:8080/mcp", "https://new.example/mcp", third, socket)
			warn := "warn"
			change("another enforcement and name", func(e []store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation {
				e[at(e, third)].Enforcement, e[at(e, third)].ServerName = &warn, "renamed"
				return e
			}, "https://[::1]:8080/mcp", "https://new.example/mcp", third, socket)

			for _, e := range c.read().Entries {
				if e.ServerURLCanonical == third && (e.ServerName != "renamed" || e.Enforcement == nil || *e.Enforcement != warn) {
					t.Errorf("policy %q: the entry kept its text and lost its change: %+v", c.flavor, e)
				}
			}
			// Deleted above, so it is new here.
			code, body := c.put(func(e []store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation {
				return append(e, store.MCPPolicyEntryMutation{ServerURL: second, ServerName: "srv", EntryKind: "deny"})
			})
			if code != http.StatusBadRequest || !strings.Contains(body, "entry[4]: server_url cannot be read for certain") {
				t.Errorf("policy %q, a new entry in an old spelling: %d %s", c.flavor, code, body)
			}
			if got := len(c.addresses()); got != 4 {
				t.Errorf("policy %q: %d entries after a refusal, want the 4 it had", c.flavor, got)
			}
		}
	})
}

// An entry that version 0.12.2 stored has the credential that was typed among a
// command's arguments. It is kept until it is typed again; what is typed now is
// stored without one, and the preview knows both.
func TestAnEntryForACommandIsStoredWithoutTheCredentialInItsArguments(t *testing.T) {
	const (
		secret = "planted-SECRET-4c1f"
		older  = "stdio://npx mcp-remote https://h.example/mcp --header Authorization: Bearer " + secret
		typed  = `npx mcp-remote https://h.example/mcp --header "Authorization: Bearer ` + secret + `"`
		stored = "stdio://npx mcp-remote https://h.example/mcp --header Authorization: <redacted>"
	)
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		bus := storage.NewBus(db)
		t.Cleanup(func() { _ = bus.Close() })
		s := store.New(db, bus)
		if err := s.EnsureGlobalMCPPolicy(ctx); err != nil {
			t.Fatal(err)
		}
		const flavor = "mcp-command-credentials"
		held := []store.MCPPolicyEntry{{
			ServerURLCanonical: older, ServerName: "srv", EntryKind: "deny",
			Fingerprint: mcpidentity.FingerprintShort(older, "srv"),
		}}
		if _, err := s.CreateMCPPolicy(ctx, flavor, store.MCPPolicyMutation{}, held, nil); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = s.DeleteMCPPolicy(ctx, flavor, nil) })
		c := policyClient{t: t, flavor: flavor, store: s}
		resolve := func(address string) store.MCPPolicyResolveResult {
			t.Helper()
			query := url.Values{"flavor": {flavor}, "server_name": {"srv"}, "server_url": {address}}
			req := httptest.NewRequest(http.MethodGet, "/v1/mcp-policies/resolve?"+query.Encode(), nil)
			rec := httptest.NewRecorder()
			handlers.ResolveMCPPolicyHandler(s)(rec, req)
			if rec.Code != http.StatusOK || strings.Contains(rec.Body.String(), secret) {
				t.Fatalf("resolve %q: %d %s", address, rec.Code, rec.Body)
			}
			var result store.MCPPolicyResolveResult
			if err := json.Unmarshal(rec.Body.Bytes(), &result); err != nil {
				t.Fatal(err)
			}
			return result
		}
		// The address as it is typed, and as a session shows it.
		blocked := func(what string) {
			t.Helper()
			for _, address := range []string{older, typed, stored} {
				if r := resolve(address); r.Decision != "block" || r.DecisionPath != "flavor_entry" || r.ServerURL != stored {
					t.Errorf("%s, %q: %+v", what, address, r)
				}
			}
		}
		add := func(address, name string) func([]store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation {
			return func(e []store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation {
				return append(e, store.MCPPolicyEntryMutation{ServerURL: address, ServerName: name, EntryKind: "deny"})
			}
		}

		blocked("the older entry")
		if code, body := c.put(add("https://new.example/mcp", "new")); code != http.StatusOK {
			t.Fatalf("add another entry: %d %s", code, body)
		}
		if got := c.addresses(); !slices.Equal(got, []string{"https://new.example/mcp", older}) {
			t.Fatalf("the policy holds %q, want the older entry as it was", got)
		}
		if code, body := c.put(add(typed, "srv")); code != http.StatusBadRequest || !strings.Contains(body, "the same server and name as entry[") {
			t.Errorf("the same server typed beside the older entry: %d %s", code, body)
		}
		if code, body := c.put(add(typed, "other")); code != http.StatusOK || !strings.Contains(body, `"server_url":`) {
			t.Fatalf("the same server under another name: %d %s", code, body)
		}
		blocked("both entries")

		code, body := c.put(func(e []store.MCPPolicyEntryMutation) []store.MCPPolicyEntryMutation {
			at := slices.IndexFunc(e, func(e store.MCPPolicyEntryMutation) bool { return e.ServerURL == older })
			e[at].ServerURL = typed
			return e
		})
		if code != http.StatusOK || strings.Contains(body, secret) {
			t.Fatalf("type the older entry again: %d %s", code, body)
		}
		if got := c.addresses(); !slices.Equal(got, []string{"https://new.example/mcp", stored, stored}) {
			t.Errorf("the policy holds %q", got)
		}
		blocked("the entry typed again")
		if r := resolve(strings.ReplaceAll(stored, "h.example", "other.example")); r.Decision != "allow" {
			t.Errorf("another server: %+v", r)
		}

		// No entry can be for a command that cannot be read, however it is typed.
		for address, shown := range map[string]string{
			"npx srv --token " + secret + strings.Repeat(` " '`, 15_000): "stdio://npx <redacted>",
			"sh -c \"srv --token " + secret + "\"":                       "stdio://sh <redacted>",
			"npx <redacted>":                                             "stdio://npx <redacted>",
		} {
			code, body := c.put(add(address, "unread"))
			if code != http.StatusBadRequest || !strings.Contains(body, "the command in server_url cannot be read for certain") ||
				strings.Contains(body, secret) {
				t.Errorf("an entry for %.40q: %d %.300s", address, code, body)
			}
			if r := resolve(address); r.ServerURL != shown || r.DecisionPath != "mode_default" {
				t.Errorf("resolve %.40q: %+v", address, r)
			}
		}

		// A line for a shell is kept as it is when its credential is a reference,
		// and the preview finds the entry as an event shows the server.
		const line = `sh -c API_KEY=${API_KEY};srv --header "X-Key: ${API_KEY}"`
		if code, body := c.put(add(`sh -c "API_KEY=${API_KEY};srv --header \"X-Key: ${API_KEY}\""`, "line")); code != http.StatusOK {
			t.Fatalf("a line with a reference: %d %s", code, body)
		}
		if got := c.addresses(); !slices.Contains(got, line) {
			t.Errorf("the policy holds %q, want %q", got, line)
		}
		if r := resolve("stdio://" + line); r.ServerURL != "stdio://"+line || r.DecisionPath != "flavor_entry" {
			t.Errorf("the preview of a line with a reference: %+v", r)
		}
	})
}
