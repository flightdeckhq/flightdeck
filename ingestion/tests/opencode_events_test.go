package handlers_test

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/handlers"
)

// What the OpenCode plugin sends for every recorded run of OpenCode 2 (its
// tests keep these files up to date) is accepted, and published as it was
// sent: a value outside a vocabulary would be stored as "other".
func TestEventsHandler_TakesWhatTheOpenCodePluginSends(t *testing.T) {
	files, err := filepath.Glob(filepath.Join("..", "..", "plugin", "tests", "fixtures", "opencode", "expected", "*.json"))
	if err != nil || len(files) == 0 {
		t.Fatalf("no expected events of the OpenCode plugin: %v", err)
	}
	now := time.Now().UTC().Format(time.RFC3339Nano)
	for _, file := range files {
		t.Run(filepath.Base(file), func(t *testing.T) {
			raw, err := os.ReadFile(file)
			if err != nil {
				t.Fatal(err)
			}
			var events []map[string]any
			if err := json.Unmarshal(raw, &events); err != nil {
				t.Fatal(err)
			}
			if len(events) == 0 {
				t.Fatal("no events")
			}
			for _, event := range events {
				// Recorded once, and refused two days later.
				event["timestamp"] = now
				body, err := json.Marshal(event)
				if err != nil {
					t.Fatal(err)
				}
				pub := &mockPublisher{}
				handler := handlers.EventsHandler(&mockValidator{valid: true}, pub, &mockDirStore{}, &mockSessAttacher{}, nil)
				req := httptest.NewRequest(http.MethodPost, "/v1/events", bytes.NewReader(body))
				req.Header.Set("Authorization", "Bearer valid-token")
				w := httptest.NewRecorder()
				handler(w, req)
				if w.Code != http.StatusOK || len(pub.published) != 1 {
					t.Fatalf("%s: status %d, %d published: %s", event["event_type"], w.Code, len(pub.published), w.Body)
				}
				var published map[string]any
				if err := json.Unmarshal(pub.published[0], &published); err != nil {
					t.Fatal(err)
				}
				for key, sent := range event {
					if !reflect.DeepEqual(published[key], sent) {
						t.Errorf("%s: %s is published as %v, sent as %v", event["event_type"], key, published[key], sent)
					}
				}
			}
		})
	}
}
