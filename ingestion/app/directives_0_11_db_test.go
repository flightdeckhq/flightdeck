package app

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/auth"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/directive"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/handlers"
	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// recordedClients is the recording tests/integration/test_killswitch.py
// replays too; its "about" says what it holds and how it was made.
const recordedClients = "../../tests/fixtures/directives_clients_0_11.json"

type recordedClient struct {
	Client   string `json:"client"`
	Root     string `json:"root"`
	Child    string `json:"child"`
	Requests []struct {
		Path string         `json:"path"`
		Body map[string]any `json:"body"`
	} `json:"requests"`
}

type anyToken struct{}

func (anyToken) Validate(context.Context, string) (auth.ValidationResult, error) {
	return auth.ValidationResult{Valid: true}, nil
}

type discardPublisher struct{}

func (discardPublisher) Publish(string, []byte) (uint64, error) { return 1, nil }

// The recorded requests of the 0.11.0 sensor and Claude Code plugin,
// replayed against this server on the real directive store: a Stop on the
// root that is pending while the sub-agent's events are posted is not
// handed to any of them (the sensor discards the response to a child's
// start and end, so it would be lost), and the root's own next request
// gets it, with every field 0.11 reads. The plugin's Task call names the
// root as its own parent and is accepted like the rest.
func TestDirectives_0_11ClientsStillReceiveTheRootsStop(t *testing.T) {
	raw, err := os.ReadFile(recordedClients)
	if err != nil {
		t.Fatal(err)
	}
	var recording struct {
		Clients []recordedClient `json:"clients"`
	}
	if err := json.Unmarshal(raw, &recording); err != nil {
		t.Fatal(err)
	}
	if len(recording.Clients) != 2 {
		t.Fatalf("%d recorded clients, want the sensor and the plugin", len(recording.Clients))
	}
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		lookup := &directiveAdapter{store: directive.NewStore(db)}
		mux := http.NewServeMux()
		mux.Handle("/v1/events", handlers.EventsHandler(anyToken{}, discardPublisher{}, lookup, nil, nil))
		mux.Handle("/v1/heartbeat", handlers.HeartbeatHandler(anyToken{}, discardPublisher{}, lookup))
		for _, client := range recording.Clients {
			t.Run(client.Client, func(t *testing.T) { replayStop(t, db, mux, client) })
		}
	})
}

func replayStop(t *testing.T, db *storage.DB, server http.Handler, client recordedClient) {
	ctx := context.Background()
	t.Cleanup(func() {
		_, _ = db.ExecContext(ctx, `DELETE FROM directives WHERE session_id = $1`, client.Root)
	})
	var stopID string
	childEvents := 0
	for i, request := range client.Requests {
		if request.Body["session_id"] == client.Child {
			childEvents++
			if stopID == "" {
				if err := db.QueryRowContext(ctx, `
					INSERT INTO directives (session_id, action, reason, issued_at)
					VALUES ($1, 'shutdown', 'stop the run', $2)
					RETURNING CAST(id AS TEXT)`, client.Root, time.Now().UTC()).Scan(&stopID); err != nil {
					t.Fatal(err)
				}
			}
		}
		if _, dated := request.Body["timestamp"]; dated {
			request.Body["timestamp"] = time.Now().UTC().Format(time.RFC3339)
		}
		body, err := json.Marshal(request.Body)
		if err != nil {
			t.Fatal(err)
		}
		r := httptest.NewRequest(http.MethodPost, request.Path, bytes.NewReader(body))
		r.Header.Set("Authorization", "Bearer t")
		w := httptest.NewRecorder()
		server.ServeHTTP(w, r)
		if w.Code != http.StatusOK {
			t.Fatalf("request %d (%v): %d %s", i, request.Body["event_type"], w.Code, w.Body)
		}
		var resp struct {
			Directive map[string]any `json:"directive"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatal(err)
		}
		if i < len(client.Requests)-1 {
			if resp.Directive != nil {
				t.Fatalf("request %d (%v of %v) took the root's directive: %v",
					i, request.Body["event_type"], request.Body["session_id"], resp.Directive)
			}
			continue
		}
		want := map[string]any{
			"id": stopID, "action": "shutdown", "reason": "stop the run", "grace_period_ms": 5000.0,
			"session_id": strings.ToLower(client.Root),
		}
		for key, value := range want {
			if resp.Directive[key] != value {
				t.Errorf("the root's request got directive %v, want %s = %v", resp.Directive, key, value)
			}
		}
	}
	if childEvents == 0 {
		t.Fatal("the recording holds no sub-agent event")
	}
}
