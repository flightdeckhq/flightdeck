package store

import (
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// eachStore runs fn once per covered backend (storagetest.Each), with a
// Store on a migrated database: SQLite always, in a file of the test's
// own; Postgres when TEST_POSTGRES_URL names a database. The Postgres
// database is shared by the package's tests, so every test keeps to
// rows it created (random ids, unique flavors) and removes them in
// t.Cleanup.
func eachStore(t *testing.T, fn func(t *testing.T, s *Store)) {
	t.Helper()
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		fn(t, New(db, storage.NewBus(db)))
	})
}

// testNow is the current time at the millisecond, the precision both
// backends keep, so a timestamp written and read back compares equal.
func testNow() time.Time {
	return time.Now().UTC().Truncate(time.Millisecond)
}

// jsonObject renders v as JSON text for a JSON column argument.
func jsonObject(t *testing.T, v any) string {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal %v: %v", v, err)
	}
	return string(b)
}

// facetSeed is a store on a database of its own with one agent, and a
// function that adds a run with the given state and context.
func facetSeed(t *testing.T, b storage.Backend) (*Store, func(state, contextJSON string) string) {
	t.Helper()
	db := storagetest.OpenIsolated(t, b)
	s := New(db, storage.NewBus(db))
	agentID := randomUUID(t)
	seedAgent(t, s, agentID, testNow(), testNow(), 1, 0)
	return s, func(state, contextJSON string) string {
		t.Helper()
		id := randomUUID(t)
		seedSessionRow(t, s, id, agentID, "facets", nil, nil, contextJSON, testNow(), 0)
		if _, err := s.db.ExecContext(context.Background(),
			`UPDATE sessions SET state = $2 WHERE session_id = $1`, id, state); err != nil {
			t.Fatal(err)
		}
		return id
	}
}

// The context facets are the nine runtime-context keys, counted over
// runs of every state. What a context holds besides them (values that
// differ per run, arrays) is not a facet, and neither is a JSON null.
func TestGetContextFacets_NineKeysOverEveryState(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			s, add := facetSeed(t, b)
			for i, state := range []string{"active", "closed", "lost"} {
				add(state, fmt.Sprintf(`{"os":"Linux","arch":"arm64","hostname":"host-%d","user":"ada",
					"git_branch":"main","git_repo":"web","orchestration":"docker","python_version":"3.12.7",
					"process_name":"python3","pid":%d,"git_commit":"abc123%d","claude_code_session_id":"s-%d",
					"node_version":"24","supports_directives":true,"frameworks":["crewai/0.42.0"],
					"mcp_servers":[{"name":"fs"}]}`, i, 100+i, i, i))
			}
			add("closed", `{"os":"Darwin","arch":null,"user":null}`)
			add("closed", `{}`)

			got, err := s.GetContextFacets(context.Background())
			if err != nil {
				t.Fatalf("GetContextFacets: %v", err)
			}
			want := map[string][]ContextFacetValue{
				"os":             {{Value: "Linux", Count: 3}, {Value: "Darwin", Count: 1}},
				"arch":           {{Value: "arm64", Count: 3}},
				"hostname":       {{Value: "host-0", Count: 1}, {Value: "host-1", Count: 1}, {Value: "host-2", Count: 1}},
				"user":           {{Value: "ada", Count: 3}},
				"git_branch":     {{Value: "main", Count: 3}},
				"git_repo":       {{Value: "web", Count: 3}},
				"orchestration":  {{Value: "docker", Count: 3}},
				"python_version": {{Value: "3.12.7", Count: 3}},
				"process_name":   {{Value: "python3", Count: 3}},
			}
			if !reflect.DeepEqual(got, want) {
				t.Errorf("context facets = %v, want %v", got, want)
			}
		})
	}
}

// A database without a run, and one whose runs have none of the keys,
// have no context facets.
func TestGetContextFacets_AbsentKeys(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			s, add := facetSeed(t, b)
			for range 2 {
				got, err := s.GetContextFacets(context.Background())
				if err != nil {
					t.Fatal(err)
				}
				if got == nil || len(got) != 0 {
					t.Errorf("context facets = %v, want an empty map", got)
				}
				add("active", `{"pid": 7}`)
			}
		})
	}
}

// Every facet returns its 50 highest counts, ties by value: the
// Fleet's context facets, and the /events facets of a run dimension and
// of an event dimension. The user facet has more than one value: an
// unquoted column of that name reads as the database role on Postgres.
func TestFacets_ReturnTheMostCommonValues(t *testing.T) {
	// limit is the documented cap (GET /v1/fleet's description), spelled
	// out so that changing the constant fails here.
	const limit, extra, repeated = 50, 5, 3
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			s, add := facetSeed(t, b)
			ctx := context.Background()
			name := func(i int) string { return fmt.Sprintf("v-%02d", i) }
			run := func(i int) {
				id := add("closed", `{"user":"`+name(i)+`"}`)
				if _, err := s.db.ExecContext(ctx, `
					INSERT INTO events (id, session_id, flavor, event_type, model, payload, occurred_at, has_content)
					VALUES ($1, $2, 'facets', 'post_call', $3, '{}', $4, false)`,
					randomUUID(t), id, name(i), testNow()); err != nil {
					t.Fatal(err)
				}
			}
			// The last values by name are the most common ones.
			total := limit + extra
			for i := range total {
				run(i)
				if i >= total-repeated {
					run(i)
				}
			}
			var want []EventFacetValue
			for i := total - repeated; i < total; i++ {
				want = append(want, EventFacetValue{Value: name(i), Count: 2})
			}
			for i := range limit - repeated {
				want = append(want, EventFacetValue{Value: name(i), Count: 1})
			}

			events, err := s.GetEventFacets(ctx, EventsParams{From: testNow().Add(-time.Hour), To: testNow().Add(time.Hour)})
			if err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(events.User, want) {
				t.Errorf("events user facet = %v, want %v", events.User, want)
			}
			if !reflect.DeepEqual(events.Model, want) {
				t.Errorf("events model facet = %v, want %v", events.Model, want)
			}
			fleet, err := s.GetContextFacets(ctx)
			if err != nil {
				t.Fatal(err)
			}
			got := []EventFacetValue{}
			for _, v := range fleet["user"] {
				got = append(got, EventFacetValue(v))
			}
			if !reflect.DeepEqual(got, want) {
				t.Errorf("fleet user facet = %v, want %v", got, want)
			}
		})
	}
}
