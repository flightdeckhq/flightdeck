package processor

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/workers/internal/writer"
)

// contentMarker stands, in capturedInline, for captured content.
const contentMarker = "captured-content-marker"

// capturedInline lists, as the client sends them, an event for each field
// that a client fills only while the run's capture is on, or with text
// that can quote captured content, and that the worker keeps in
// events.payload. contentMarker is in every such field. Read off the
// capture gates of the sensor, the Claude Code plugin and the
// OpenTelemetry receiver: a client field that can hold content and is
// stored inline gets an event here and its removal in
// writer.RemoveInlineContent in the same change.
//
// gated says that the worker itself drops the content of a run with
// capture off; for the others the client's own gate is the only one.
var capturedInline = []struct {
	name, wire string
	gated      bool
}{
	{"a resource's body", `{"event_type":"mcp_resource_read","server_name":"files","resource_uri":"file:///a","content_bytes":3,
		"content":{"contents":[{"text":"MARK"}]}}`, true},
	{"an older client's MCP call", `{"event_type":"mcp_tool_call","server_name":"files","tool_name":"t",
		"arguments":{"q":"MARK"},"result":{"r":"MARK"}}`, false},
	{"an older client's MCP prompt", `{"event_type":"mcp_prompt_get","server_name":"files","prompt_name":"p",
		"arguments":{"q":"MARK"},"rendered":[{"text":"MARK"}]}`, false},
	{"a failed mcp_tool_list", `{"event_type":"mcp_tool_list","error":{"error_type":"other","message":"MARK","data":{"d":"MARK"}}}`, false},
	{"a failed mcp_tool_call", `{"event_type":"mcp_tool_call","client_type":"flightdeck_sensor","tool_name":"t","error":{"error_type":"other","message":"MARK","data":["MARK"]}}`, false},
	{"a failed mcp_resource_list", `{"event_type":"mcp_resource_list","error":{"error_type":"other","message":"MARK","data":"MARK"}}`, false},
	{"a failed mcp_resource_read", `{"event_type":"mcp_resource_read","error":{"error_type":"other","message":"MARK","data":"MARK"}}`, false},
	{"a failed mcp_prompt_list", `{"event_type":"mcp_prompt_list","error":{"error_type":"other","message":"MARK","data":"MARK"}}`, false},
	{"a failed mcp_prompt_get", `{"event_type":"mcp_prompt_get","error":{"error_type":"other","message":"MARK","data":"MARK"}}`, false},
	{"a failed tool", `{"event_type":"tool_call","client_type":"claude_code","tool_name":"Bash","error":{"error_type":"other","error_class":"PluginToolError","message":"MARK"}}`, true},
	{"a sub-agent's task", `{"event_type":"session_start","capture_prompts":true,"incoming_message":{"body":{"task":"MARK"},"captured_at":"2026-12-25T00:00:00Z"}}`, false},
	{"a sub-agent's answer and failure", `{"event_type":"session_end","state":"error","outgoing_message":{"body":"MARK","captured_at":"2026-12-25T00:00:00Z"},
		"error":{"type":"ValueError","message":"MARK"}}`, false},
	{"the sensor's model error", `{"event_type":"llm_error","error":{"error_type":"other","error_message":"BadRequestError: MARK"}}`, false},
	{"the plugin's model error", `{"event_type":"llm_error","error":{"error_type":"other","error_message":"StopFailure: rate_limit: MARK"}}`, false},
	{"the receiver's model error", `{"event_type":"llm_error","error":{"error_type":"other","error_message":"Claude Code API error (HTTP 400): MARK"}}`, false},
	{"a permission prompt", `{"event_type":"session_signal","signal":"permission_requested","signal_data":{"tool_name":"Bash",
		"command":"MARK","file_path":"MARK","query":"MARK","pattern":"MARK","prompt":"MARK","truncated":"MARK"}}`, true},
	{"a refused call", `{"event_type":"session_signal","signal":"permission_denied","signal_data":{"tool_name":"Bash","reason":"[r]","command":"MARK"}}`, true},
	{"a skill's shell command", `{"event_type":"session_signal","signal":"skill_command_requested","signal_data":{"tool_name":"Bash",
		"command_name":"pr-summary","command_source":"projectSettings","invoked_by":"user","command":"MARK","truncated":"MARK"}}`, true},
}

// processWire sends the event through Process in a session of its own
// whose capture is set, and returns the stored row.
func processWire(t *testing.T, db *storage.DB, p *Processor, agentID, wire string, capture bool) (payload []byte, hasContent bool, holdsContent *bool) {
	t.Helper()
	ctx := context.Background()
	sessionID := randomID(t)
	cleanupSession(t, db, sessionID)
	e := startEvent(sessionID, agentID, capture)
	if err := json.Unmarshal([]byte(strings.ReplaceAll(wire, "MARK", contentMarker)), &e); err != nil {
		t.Fatal(err)
	}
	e.ID, e.CapturePrompts = randomID(t), capture
	if e.EventType != "session_start" {
		if err := p.Process(ctx, startEvent(sessionID, agentID, capture)); err != nil {
			t.Fatal(err)
		}
	}
	if err := p.Process(ctx, e); err != nil {
		t.Fatal(err)
	}
	if err := db.Reader().QueryRowContext(ctx,
		`SELECT payload, has_content, holds_content FROM events WHERE id = $1`, e.ID).Scan(&payload, &hasContent, &holdsContent); err != nil {
		t.Fatalf("read the stored event: %v", err)
	}
	return payload, hasContent, holdsContent
}

// Every inline field of a run with capture on is stored, marks the row as
// holding content, and is gone after RemoveInlineContent.
func TestProcess_InlineContentIsKnownAndRemovable(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		agentID := seedTestAgent(t, db)
		for _, tc := range capturedInline {
			payload, hasContent, holds := processWire(t, db, p, agentID, tc.wire, true)
			var e struct {
				EventType string `json:"event_type"`
			}
			if err := json.Unmarshal([]byte(tc.wire), &e); err != nil {
				t.Fatal(err)
			}
			if got, want := strings.Count(string(payload), contentMarker), strings.Count(tc.wire, "MARK"); got != want {
				t.Errorf("%s: %d of %d marked fields were stored: %s", tc.name, got, want, payload)
			}
			if hasContent || holds == nil || !*holds {
				t.Errorf("%s: has_content = %v, holds_content = %v; want false and true", tc.name, hasContent, show(holds))
			}
			out, held, err := writer.RemoveInlineContent(e.EventType, payload)
			if err != nil || !held {
				t.Errorf("%s: held = %v, err = %v", tc.name, held, err)
			}
			if strings.Contains(string(out), contentMarker) {
				t.Errorf("%s: content left after the removal: %s", tc.name, out)
			}
		}
	})
}

// With capture off the row holds content exactly when some was stored.
func TestProcess_HoldsContentWithCaptureOff(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		agentID := seedTestAgent(t, db)
		for _, tc := range capturedInline {
			payload, _, holds := processWire(t, db, p, agentID, tc.wire, false)
			if stored := strings.Contains(string(payload), contentMarker); stored == tc.gated {
				t.Errorf("%s: content stored = %v with capture off, the worker's gate covers it = %v", tc.name, stored, tc.gated)
			}
			if holds == nil || *holds == tc.gated {
				t.Errorf("%s: holds_content = %v, want %v", tc.name, show(holds), !tc.gated)
			}
		}
	})
}

// An event with an event_content row holds content; one with metadata
// only holds none; and what capture off drops is not counted.
func TestProcess_HoldsContentFollowsEventContent(t *testing.T) {
	const call = `{"event_type":"post_call","model":"claude-sonnet-4-6","stop_reason":"end_turn","has_content":true,
		"content":{"provider":"anthropic","model":"claude-sonnet-4-6","messages":[],"response":{"text":"MARK"}}}`
	each(t, func(t *testing.T, db *storage.DB) {
		p := newTestProcessor(db)
		agentID := seedTestAgent(t, db)
		for _, tc := range []struct {
			name, wire          string
			capture, has, holds bool
		}{
			{"a captured call", call, true, true, true},
			{"a call with capture off", call, false, false, false},
			{"a call without content", `{"event_type":"post_call","model":"m","stop_reason":"end_turn"}`, true, false, false},
			{"content that cannot be stored", `{"event_type":"post_call","has_content":true,"content":{"provider":"anthropic","messages":[]}}`, true, false, false},
			{"a large sub-agent answer", `{"event_type":"session_end","has_content":true,
				"outgoing_message":{"has_content":true,"content_bytes":9000,"captured_at":"t"},
				"content":{"provider":"flightdeck-subagent","model":"","response":{"body":"MARK"}}}`, true, true, true},
			{"a session's start", `{"event_type":"session_start"}`, true, false, false},
			{"a settings change", `{"event_type":"session_signal","signal":"config_changed","signal_data":{"file_path":"/s"}}`, true, false, false},
			{"a model error's class", `{"event_type":"llm_error","error":{"error_type":"other","error_message":"BadRequestError"}}`, false, false, false},
		} {
			_, has, holds := processWire(t, db, p, agentID, tc.wire, tc.capture)
			if has != tc.has || holds == nil || *holds != tc.holds {
				t.Errorf("%s: has_content = %v, holds_content = %v; want %v and %v", tc.name, has, show(holds), tc.has, tc.holds)
			}
		}
	})
}

func show(b *bool) string {
	switch {
	case b == nil:
		return "NULL"
	case *b:
		return "true"
	default:
		return "false"
	}
}
