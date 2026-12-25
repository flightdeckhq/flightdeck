package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

// recordedPrompts is a recorded Claude Code run whose exports carry the
// user's prompt.
const recordedPrompts = "../../tests/fixtures/otlp/claude-code-2.1.316/bash-json-prompts"

// recordedLogs returns the recording's log exports as an exporter that
// declares capture would send them now: each resource names flavor and
// declares capture, and every record is moved so that the last one is a
// second old, inside the window ingestion accepts. records is how many
// log records they hold.
func recordedLogs(t *testing.T, flavor string) (exports [][]byte, records int) {
	t.Helper()
	paths, err := filepath.Glob(filepath.Join(recordedPrompts, "*-logs.json"))
	if err != nil || len(paths) == 0 {
		t.Fatalf("no log exports in %s (%v)", recordedPrompts, err)
	}
	var docs []map[string]any
	var all []map[string]any
	latest := int64(0)
	for _, path := range paths {
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var doc map[string]any
		if err := json.Unmarshal(data, &doc); err != nil {
			t.Fatalf("%s: %v", path, err)
		}
		docs = append(docs, doc)
		for _, rl := range doc["resourceLogs"].([]any) {
			resource := rl.(map[string]any)["resource"].(map[string]any)
			attrs := resource["attributes"].([]any)
			for key, value := range map[string]string{"flightdeck.capture_prompts": "true", "flightdeck.flavor": flavor} {
				attrs = append(attrs, map[string]any{"key": key, "value": map[string]any{"stringValue": value}})
			}
			resource["attributes"] = attrs
			for _, sl := range rl.(map[string]any)["scopeLogs"].([]any) {
				for _, r := range sl.(map[string]any)["logRecords"].([]any) {
					record := r.(map[string]any)
					all = append(all, record)
					latest = max(latest, nanos(t, record["timeUnixNano"]))
				}
			}
		}
	}
	shift := time.Now().Add(-time.Second).UnixNano() - latest
	for _, record := range all {
		for _, key := range []string{"timeUnixNano", "observedTimeUnixNano"} {
			record[key] = strconv.FormatInt(nanos(t, record[key])+shift, 10)
		}
	}
	for _, doc := range docs {
		body, err := json.Marshal(doc)
		if err != nil {
			t.Fatal(err)
		}
		exports = append(exports, body)
	}
	return exports, len(all)
}

func nanos(t *testing.T, v any) int64 {
	t.Helper()
	s, _ := v.(string)
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil {
		t.Fatalf("a record's time is %v: %v", v, err)
	}
	return n
}

// postLogs sends one OTLP log export and returns what partial_success
// says: the rejected count and the message.
func (c *child) postLogs(t *testing.T, token string, body []byte) (rejected int, message string) {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, c.base+"/ingest/v1/logs", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST /ingest/v1/logs: %v", err)
	}
	defer func() { _ = resp.Body.Close() }()
	data, err := io.ReadAll(resp.Body)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /ingest/v1/logs: %d %s (%v)", resp.StatusCode, data, err)
	}
	var answer struct {
		PartialSuccess struct {
			Rejected json.Number `json:"rejectedLogRecords"`
			Message  string      `json:"errorMessage"`
		} `json:"partialSuccess"`
	}
	// OTLP's JSON spells a 64-bit count as a string; json.Number takes
	// both spellings.
	if err := json.Unmarshal(data, &answer); err != nil {
		t.Fatalf("POST /ingest/v1/logs answered %s: %v", data, err)
	}
	if n := answer.PartialSuccess.Rejected; n != "" {
		if rejected, err = strconv.Atoi(n.String()); err != nil {
			t.Fatal(err)
		}
	}
	return rejected, answer.PartialSuccess.Message
}

// What the flag or its variable decides reaches both services: a recorded
// export that declares capture keeps its content only while the setting
// is declared, and the flag wins over the variable each way.
func TestBinary_OTLPContent(t *testing.T) {
	const withheld = "content not stored: content capture is off on this server"
	for _, tc := range []struct {
		name string
		env  string
		args []string
		off  bool
	}{
		{"the flag turns it off", "declared", []string{"--otlp-content", "off"}, true},
		{"the variable turns it off", "off", nil, true},
		{"the flag wins over the variable", "off", []string{"--otlp-content", "declared"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			port := freePort(t)
			c := startWithEnv(t, []string{"FLIGHTDECK_OTLP_CONTENT=" + tc.env}, "127.0.0.1:"+port, port, tempDir(t), tc.args...)
			token := c.dashboardToken(t)
			const flavor = "otlp-content"
			exports, records := recordedLogs(t, flavor)
			stored := records
			for _, body := range exports {
				rejected, message := c.postLogs(t, token, body)
				stored -= rejected
				if strings.Contains(message, withheld) != tc.off {
					t.Errorf("the exporter was told %q; withheld should be %v", message, tc.off)
				}
			}
			// The mapped records, and the session_start the receiver adds.
			stored++
			waitFor(t, "the exported events", storeTimeout, func() bool { return c.storedEvents(t, token, flavor) == stored })

			var page struct {
				Events []struct {
					ID        string `json:"id"`
					EventType string `json:"event_type"`
				} `json:"events"`
			}
			path := "/api/v1/events?from=1970-01-01T00:00:00Z&limit=100&flavor=" + flavor
			if code := c.get(t, path, token, &page); code != http.StatusOK || len(page.Events) != stored {
				t.Fatalf("GET %s: %d with %d events, want %d", path, code, len(page.Events), stored)
			}
			withContent := 0
			for _, e := range page.Events {
				switch code := c.get(t, "/api/v1/events/"+e.ID+"/content", token, nil); code {
				case http.StatusOK:
					withContent++
				case http.StatusNotFound:
				default:
					t.Errorf("the content of a %s: %d", e.EventType, code)
				}
			}
			if (withContent == 0) != tc.off {
				t.Errorf("%d of %d events have content with content off = %v", withContent, stored, tc.off)
			}

			setting := "setting=declared"
			if tc.off {
				setting = "setting=off"
			}
			said := 0
			for _, line := range strings.Split(c.out.String(), "\n") {
				if strings.Contains(line, "otlp content capture") && strings.Contains(line, setting) {
					said++
				}
			}
			if said != 2 {
				t.Errorf("%d services logged %s at start, want ingestion and the workers:\n%s", said, setting, c.out.String())
			}
		})
	}
}
