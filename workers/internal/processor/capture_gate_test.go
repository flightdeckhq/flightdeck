package processor

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/workers/internal/consumer"
)

// stripExtraContent is the capture-posture guard for the inline content
// sink (MCP content projected into events.payload). These tests pin its
// behaviour: content is removed when capture is off, unrelated payload
// keys survive, and an all-content blob collapses to a NULL payload.
func TestStripExtraContent(t *testing.T) {
	tests := []struct {
		name string
		in   string
		want string // "" means nil expected
	}{
		{"removes content, keeps others", `{"content":{"secret":"x"},"streaming":{"ttft":5}}`, `{"streaming":{"ttft":5}}`},
		{"content-only collapses to nil", `{"content":{"secret":"x"}}`, ""},
		{"no content key unchanged", `{"streaming":{"ttft":5}}`, `{"streaming":{"ttft":5}}`},
		{"empty input unchanged", ``, ""},
		{"invalid json returned as-is", `{not json`, `{not json`},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := stripExtraContent([]byte(tt.in))
			if tt.want == "" {
				if got != nil && string(got) != "" {
					t.Fatalf("want nil/empty, got %q", string(got))
				}
				return
			}
			if string(got) != tt.want {
				t.Fatalf("want %q, got %q", tt.want, string(got))
			}
		})
	}
}

const permissionInput = `{"tool_name":"Bash","tool_use_id":"toolu_1","reason":"[Data Exfiltration]","mcp_server":"files",` +
	`"command":"cat /secret","file_path":"/secret","query":"q","pattern":"p","prompt":"words","truncated":"command","a_newer_field":"x"}`

// A skill's shell command, in the keys the plugin sends for it and one a
// newer plugin might add.
const skillCommandInput = `{"tool_name":"Bash","command_name":"pr-summary","command_source":"projectSettings","invoked_by":"user",` +
	`"command":"cat /secret","truncated":"command","a_newer_field":"x"}`

func permissionSignal(sessionID, agentID, signal, data string, final bool) consumer.EventPayload {
	return consumer.EventPayload{
		SessionID: sessionID, EventType: "session_signal", Flavor: "replica-test",
		AgentID: agentID, AgentType: "coding", ClientType: "claude_code",
		AgentName: "replica-test", User: "test", Hostname: "test-host",
		Signal: signal, SignalData: json.RawMessage(data),
		Timestamp:     time.Now().UTC().Format(time.RFC3339),
		FinalDelivery: final,
	}
}

// storedSignal reads the one stored signal's payload.
func storedSignal(t *testing.T, db *storage.DB, sessionID string) map[string]any {
	t.Helper()
	var raw []byte
	if err := db.Reader().QueryRowContext(context.Background(),
		`SELECT payload FROM events WHERE session_id = $1 AND event_type = 'session_signal'`, sessionID).Scan(&raw); err != nil {
		t.Fatalf("read the stored signal: %v", err)
	}
	var payload map[string]any
	if err := json.Unmarshal(raw, &payload); err != nil {
		t.Fatalf("payload %s: %v", raw, err)
	}
	return payload
}

// The tool input a signal carries is stored only for a run whose capture
// is on; what was asked, refused or run is always stored.
func TestProcess_SignalToolInputFollowsTheRunsCapture(t *testing.T) {
	permissionMetadata := map[string]any{
		"tool_name": "Bash", "tool_use_id": "toolu_1", "reason": "[Data Exfiltration]", "mcp_server": "files",
	}
	cases := []struct {
		signal, sent string
		metadata     map[string]any
	}{
		{"permission_requested", permissionInput, permissionMetadata},
		{"permission_denied", permissionInput, permissionMetadata},
		{"skill_command_requested", skillCommandInput, map[string]any{
			"tool_name": "Bash", "command_name": "pr-summary", "command_source": "projectSettings", "invoked_by": "user",
		}},
	}
	each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		p := newTestProcessor(db)
		agentID := seedTestAgent(t, db)
		for _, tc := range cases {
			signal := tc.signal
			var whole map[string]any
			if err := json.Unmarshal([]byte(tc.sent), &whole); err != nil {
				t.Fatal(err)
			}
			for _, capture := range []bool{true, false} {
				sessionID := randomID(t)
				cleanupSession(t, db, sessionID)
				e := permissionSignal(sessionID, agentID, signal, tc.sent, false)
				// Ahead of its start the run's capture is not known yet.
				if err := p.Process(ctx, e); !errors.Is(err, consumer.ErrRetryLater) {
					t.Fatalf("%s before the start: err = %v, want ErrRetryLater", signal, err)
				}
				if err := p.Process(ctx, startEvent(sessionID, agentID, capture)); err != nil {
					t.Fatal(err)
				}
				if err := p.Process(ctx, e); err != nil {
					t.Fatal(err)
				}
				want := tc.metadata
				if capture {
					want = whole
				}
				got := storedSignal(t, db, sessionID)
				if got["signal"] != signal || !reflect.DeepEqual(got["signal_data"], want) {
					t.Errorf("%s with capture=%v stored %v, want signal_data %v", signal, capture, got, want)
				}
			}
		}
	})
}

// On the last delivery, with the run's capture still unknown, the input
// is dropped rather than stored.
func TestProcess_PermissionSignalInputIsDroppedWhileCaptureIsUnknown(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		agentID, sessionID := seedTestAgent(t, db), randomID(t)
		cleanupSession(t, db, sessionID)
		if err := p.Process(context.Background(),
			permissionSignal(sessionID, agentID, "permission_requested", `{"tool_name":"Bash","command":"cat /secret"}`, true)); err != nil {
			t.Fatal(err)
		}
		want := map[string]any{"tool_name": "Bash"}
		if got := storedSignal(t, db, sessionID); !reflect.DeepEqual(got["signal_data"], want) {
			t.Errorf("signal_data = %v, want %v", got["signal_data"], want)
		}
	})
}

// The same key names are metadata on another signal: a settings change
// keeps its file's path, and waits for nothing.
func TestProcess_OtherSignalsKeepTheirDataWithCaptureOff(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		p := newTestProcessor(db)
		agentID, sessionID := seedTestAgent(t, db), randomID(t)
		cleanupSession(t, db, sessionID)
		if err := p.Process(ctx, startEvent(sessionID, agentID, false)); err != nil {
			t.Fatal(err)
		}
		if err := p.Process(ctx, permissionSignal(sessionID, agentID, "config_changed",
			`{"source":"user_settings","file_path":"/settings.json"}`, false)); err != nil {
			t.Fatal(err)
		}
		want := map[string]any{"source": "user_settings", "file_path": "/settings.json"}
		if got := storedSignal(t, db, sessionID); !reflect.DeepEqual(got["signal_data"], want) {
			t.Errorf("signal_data = %v, want %v", got["signal_data"], want)
		}
	})
}

func TestSignalInputNeedsCaptureCheck(t *testing.T) {
	cases := []struct {
		name, eventType, signal, data string
		want                          bool
		kept                          string
	}{
		{"tool input", "session_signal", "permission_requested", `{"tool_name":"Bash","command":"ls"}`, true, `{"tool_name":"Bash"}`},
		{"input only", "session_signal", "permission_denied", `{"command":"ls"}`, true, ""},
		{"metadata only", "session_signal", "permission_denied", `{"tool_name":"Bash","reason":"config"}`, false, `{"reason":"config","tool_name":"Bash"}`},
		{"no data", "session_signal", "permission_denied", ``, false, ""},
		{"null data", "session_signal", "permission_denied", `null`, false, ""},
		{"not an object", "session_signal", "permission_requested", `"cat /secret"`, true, ""},
		{"another signal", "session_signal", "config_changed", `{"file_path":"/x"}`, false, ""},
		{"another event type", "tool_call", "permission_requested", `{"command":"ls"}`, false, ""},
	}
	for _, tc := range cases {
		e := consumer.EventPayload{EventType: tc.eventType, Signal: tc.signal, SignalData: json.RawMessage(tc.data)}
		if got := signalInputNeedsCaptureCheck(e); got != tc.want {
			t.Errorf("%s: needs the check = %v, want %v", tc.name, got, tc.want)
		}
		if got := string(signalMetadataOnly(e.SignalData)); got != tc.kept {
			t.Errorf("%s: kept %q, want %q", tc.name, got, tc.kept)
		}
	}
}
