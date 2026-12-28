package writer

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

// The clients with two sources are named here and in the registry; a
// renamed id would silently switch both rules off.
func TestTwoSourceClientTypesAreRegistered(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "client_types.json"))
	if err != nil {
		t.Fatalf("read contracts/client_types.json: %v", err)
	}
	var reg struct {
		ClientTypes []struct {
			ID string `json:"id"`
		} `json:"client_types"`
	}
	if err := json.Unmarshal(raw, &reg); err != nil {
		t.Fatalf("parse contracts/client_types.json: %v", err)
	}
	registered := map[string]bool{}
	for _, c := range reg.ClientTypes {
		registered[c.ID] = true
	}
	for _, id := range twoSourceClientTypes {
		if !registered[id] || !HasTwoSources(id) {
			t.Errorf("%s: registered = %v, HasTwoSources = %v; want both true", id, registered[id], HasTwoSources(id))
		}
	}
	for _, id := range []string{"claude_code", "flightdeck_sensor", "otlp", "opencode", "copilot", "cursor", ""} {
		if HasTwoSources(id) {
			t.Errorf("HasTwoSources(%q) = true, want false", id)
		}
	}
}

// sessionOf seeds a session of clientType with the given context (empty
// stores NULL).
func sessionOf(t *testing.T, db *storage.DB, clientType, contextJSON string) string {
	t.Helper()
	sessionID := testSession(t, db)
	var doc any
	if contextJSON != "" {
		doc = contextJSON
	}
	if _, err := db.ExecContext(context.Background(),
		`UPDATE sessions SET client_type = $2, context = $3 WHERE session_id = $1`, sessionID, clientType, doc); err != nil {
		t.Fatalf("seed context: %v", err)
	}
	return sessionID
}

func contextText(t *testing.T, db *storage.DB, sessionID string) string {
	t.Helper()
	var raw *string
	if err := db.Reader().QueryRowContext(context.Background(),
		`SELECT CAST(context AS TEXT) FROM sessions WHERE session_id = $1`, sessionID).Scan(&raw); err != nil {
		t.Fatalf("read context: %v", err)
	}
	if raw == nil {
		return ""
	}
	return *raw
}

func sameJSON(t *testing.T, got, want string) bool {
	t.Helper()
	var a, b any
	if json.Unmarshal([]byte(got), &a) != nil || json.Unmarshal([]byte(want), &b) != nil {
		return false
	}
	return reflect.DeepEqual(a, b)
}

func TestMergeSessionContext_KeyByKey(t *testing.T) {
	const incoming = `{"os":"Linux","nested":{"b":2},"gone":null,"key.with \"quotes\"":[1,"x"],"big":12345678901234567}`
	each(t, func(t *testing.T, db *storage.DB) {
		w, _ := newTestWriter(db)
		for _, clientType := range twoSourceClientTypes {
			for _, tc := range []struct {
				name, stored string
				merge        ContextMerge
				want         string
			}{
				{"no context yet", "", KeepStored, incoming},
				{"an empty context", `{}`, KeepStored, incoming},
				{"fills what is missing and changes nothing", `{"os":"Darwin","nested":{"a":1},"gone":"here","kept":null}`, KeepStored,
					`{"os":"Darwin","nested":{"a":1},"gone":"here","kept":null,"key.with \"quotes\"":[1,"x"],"big":12345678901234567}`},
				{"a stored null is a stored key", `{"os":null}`, KeepStored,
					`{"os":null,"nested":{"b":2},"gone":null,"key.with \"quotes\"":[1,"x"],"big":12345678901234567}`},
				{"replaces its keys whole and keeps the rest", `{"os":"Darwin","nested":{"a":1},"gone":"here","kept":true}`, ReplaceStored,
					`{"os":"Linux","nested":{"b":2},"gone":null,"kept":true,"key.with \"quotes\"":[1,"x"],"big":12345678901234567}`},
			} {
				sessionID := sessionOf(t, db, clientType, tc.stored)
				for range 2 { // repeating a merge changes nothing
					if err := w.MergeSessionContext(context.Background(), sessionID, []byte(incoming), tc.merge); err != nil {
						t.Fatalf("%s, %s: %v", clientType, tc.name, err)
					}
					if got := contextText(t, db, sessionID); !sameJSON(t, got, tc.want) {
						t.Errorf("%s, %s: context = %s, want %s", clientType, tc.name, got, tc.want)
					}
				}
			}
		}
	})
}

func TestTwoSourceWritesLeaveOtherClientsAlone(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		w, _ := newTestWriter(db)
		ctx := context.Background()
		for _, clientType := range []string{"claude_code", "flightdeck_sensor", "otlp"} {
			sessionID := sessionOf(t, db, clientType, `{"os":"Linux"}`)
			before := contextText(t, db, sessionID)
			for _, merge := range []ContextMerge{KeepStored, ReplaceStored} {
				if err := w.MergeSessionContext(ctx, sessionID, []byte(`{"os":"Darwin","new":1}`), merge); err != nil {
					t.Fatal(err)
				}
			}
			if got := contextText(t, db, sessionID); got != before {
				t.Errorf("%s: context = %s, want %s untouched", clientType, got, before)
			}
			if added, err := w.AddTokensByDate(ctx, sessionID, 5); err != nil || added {
				t.Errorf("%s: AddTokensByDate = %v, %v; want false", clientType, added, err)
			}
		}
	})
}

func TestCallTiming(t *testing.T) {
	end := ago(time.Hour)
	at := func(d time.Duration) time.Time { return end.Add(d) }
	type event struct {
		eventType, payload string
		at                 time.Time
	}
	start := event{"session_start", `{}`, at(-time.Minute)}
	hookEnd := event{"session_end", `{"close_reason":"normal_exit"}`, end}
	reaped := func(d time.Duration) event {
		return event{"session_end", `{"close_reason":"orphan_timeout"}`, at(d)}
	}
	each(t, func(t *testing.T, db *storage.DB) {
		w, _ := newTestWriter(db)
		ctx := context.Background()
		for _, tc := range []struct {
			name   string
			events []event
			call   time.Time
			want   CallTiming
		}{
			{"before the end", []event{start, hookEnd}, at(-time.Millisecond), BeforeEnd},
			{"exactly at the end", []event{start, hookEnd}, end, BeforeEnd},
			{"after the end", []event{start, hookEnd}, at(time.Millisecond), AfterEnd},
			{"an unknown date", []event{start, hookEnd}, time.Time{}, AfterEnd},
			{"an end without a start or a payload", []event{{"session_end", "", end}}, end, BeforeEnd},
			{"no event at all", nil, end, EndNotStored},
			{"the end is not stored", []event{start}, end, EndNotStored},
			{"only the previous run's end is stored", []event{start, hookEnd, {"session_start", `{}`, at(time.Minute)}}, at(-time.Second), EndNotStored},
			{"the latest of two ends counts", []event{start, hookEnd, {"session_end", `{}`, at(time.Minute)}}, at(time.Second), BeforeEnd},
			{"the reaper's end, its clock ahead", []event{start, reaped(time.Hour)}, end, EndNotStored},
			{"the reaper's end, its clock behind", []event{start, reaped(-time.Hour)}, end, EndNotStored},
			{"the client's end beside the reaper's", []event{start, reaped(time.Hour), hookEnd}, at(time.Second), AfterEnd},
		} {
			sessionID := sessionOf(t, db, "codex", "")
			for _, e := range tc.events {
				var payload any
				if e.payload != "" {
					payload = e.payload
				}
				if _, err := db.ExecContext(ctx, `
					INSERT INTO events (session_id, flavor, event_type, payload, occurred_at)
					VALUES ($1, 'writer-test', $2, $3, $4)`, sessionID, e.eventType, payload, e.at); err != nil {
					t.Fatalf("%s: seed: %v", tc.name, err)
				}
			}
			got, err := w.CallTiming(ctx, sessionID, tc.call)
			if err != nil || got != tc.want {
				t.Errorf("%s: timing = %v, %v; want %v", tc.name, got, err, tc.want)
			}
		}
	})
}
