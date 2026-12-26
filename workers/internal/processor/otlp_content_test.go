package processor

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/workers/internal/consumer"
)

// secretText marks every piece of content these tests put in an event.
// None of it may reach the database once it is withheld.
const secretText = "s3cret"

// otlpCase is an event with content and what is left of its fields.
type otlpCase struct {
	name  string
	event string // the wire fields beside the identity
	// leftError is the stored error block, "" when the event has none.
	leftError string
}

var otlpCases = []otlpCase{
	{"a call", `{"event_type":"post_call","tokens_total":7,"has_content":true,"content":{"provider":"anthropic","model":"m","system":null,"messages":[{"role":"user","content":"s3cret"}],"tools":null,"response":{}}}`, ""},
	{"a tool", `{"event_type":"tool_call","tool_name":"Bash","has_content":true,"content":{"provider":"anthropic","model":"m","system":null,"messages":[],"tools":null,"response":{},"tool_input":{"command":"s3cret"}},"error":{"error_type":"other","error_class":"ClaudeCodeToolError","message":"s3cret: denied"}}`,
		`{"error_type":"other","error_class":"ClaudeCodeToolError","message":"<redacted>"}`},
	{"an MCP tool", `{"event_type":"mcp_tool_call","tool_name":"read","server_name":"fs","arguments":{"path":"s3cret"},"result":{"content":["s3cret"]},"error":{"error_type":"other","message":"s3cret"}}`,
		`{"error_type":"other","message":"<redacted>"}`},
	{"an MCP prompt", `{"event_type":"mcp_prompt_get","server_name":"fs","prompt_name":"p","arguments":{"a":"s3cret"},"rendered":["s3cret"]}`, ""},
	{"a tool with MCP fields", `{"event_type":"tool_call","tool_name":"Bash","arguments":{"command":"s3cret"},"result":"s3cret","rendered":"s3cret"}`, ""},
	{"inline MCP content", `{"event_type":"mcp_resource_read","server_name":"fs","content":{"text":"s3cret"}}`, ""},
	{"sub-agent messages", `{"event_type":"tool_call","tool_name":"Task","incoming_message":{"body":"s3cret","captured_at":"2026-12-25T00:00:00Z"},"outgoing_message":{"body":{"x":"s3cret"},"captured_at":"2026-12-25T00:00:00Z"}}`, ""},
	{"an overflowed sub-agent message", `{"event_type":"tool_call","tool_name":"Task","has_content":true,"content":{"provider":"anthropic","model":"m","system":null,"messages":[{"role":"user","content":"s3cret"}],"tools":null,"response":{}},"outgoing_message":{"has_content":true,"content_bytes":9000}}`, ""},
	{"a model error", `{"event_type":"llm_error","error":{"error_type":"overloaded","http_status":529,"error_message":"Claude Code API error (HTTP 529): s3cret: s3cret"}}`,
		`{"error_type":"overloaded","http_status":529,"error_message":"Claude Code API error (HTTP 529)"}`},
	{"a tool error that is a string", `{"event_type":"tool_call","tool_name":"Bash","error":"s3cret"}`, `"<redacted>"`},
	{"a tool message that is an object", `{"event_type":"tool_call","tool_name":"Bash","error":{"message":{"stderr":"s3cret"}}}`, `{"message":"<redacted>"}`},
	{"a permission prompt", `{"event_type":"session_signal","signal":"permission_requested","signal_data":{"tool_name":"Bash","command":"s3cret"}}`, ""},
	{"a refused call", `{"event_type":"session_signal","signal":"permission_denied","signal_data":{"tool_name":"Bash","tool_use_id":"toolu_1","reason":"[r]","file_path":"s3cret"}}`, ""},
	{"a skill's command", `{"event_type":"session_signal","signal":"skill_command_requested","signal_data":{"tool_name":"Bash","command_name":"pr","command_source":"projectSettings","invoked_by":"user","command":"s3cret","truncated":"command"}}`, ""},
	{"a failed run", `{"event_type":"session_end","state":"error","close_reason":"normal_exit","error":{"error_type":"other","error_class":"ValueError","message":"s3cret"}}`,
		`{"error_type":"other","error_class":"ValueError"}`},
}

// leftSignalData is the stored signal_data of the otlpCases that are
// signals, by case name: what the call was about stays, its input goes.
var leftSignalData = map[string]string{
	"a permission prompt": `{"tool_name":"Bash"}`,
	"a refused call":      `{"tool_name":"Bash","tool_use_id":"toolu_1","reason":"[r]"}`,
	"a skill's command":   `{"tool_name":"Bash","command_name":"pr","command_source":"projectSettings","invoked_by":"user"}`,
}

// wireEvent decodes an event as the consumer does and gives it an id and
// the test agent's identity.
func wireEvent(t *testing.T, fields, sessionID, agentID, clientType string) consumer.EventPayload {
	t.Helper()
	var e consumer.EventPayload
	if err := json.Unmarshal([]byte(fields), &e); err != nil {
		t.Fatal(err)
	}
	e.ID, e.SessionID, e.Flavor = randomID(t), sessionID, "otlp-content-test"
	e.AgentID, e.AgentType, e.ClientType = agentID, "coding", clientType
	e.AgentName, e.User, e.Hostname = "otlp-content-test", "test", "test-host"
	e.Timestamp = time.Now().UTC().Format(time.RFC3339)
	return e
}

// startSession stores a session_start, without the ceiling, so its row
// says what capture says.
func startSession(t *testing.T, db *storage.DB, agentID, clientType, telemetry string, capture bool) string {
	t.Helper()
	sessionID := randomID(t)
	cleanupSession(t, db, sessionID)
	start := wireEvent(t, `{"event_type":"session_start"}`, sessionID, agentID, clientType)
	start.CapturePrompts = capture
	if telemetry != "" {
		start.Context = map[string]interface{}{"telemetry": telemetry}
	}
	if err := newTestProcessor(db).Process(context.Background(), start); err != nil {
		t.Fatalf("session_start: %v", err)
	}
	return sessionID
}

// storedEvent reads an event's payload and everything stored of its
// content as one text.
func storedEvent(t *testing.T, db *storage.DB, eventID string) (payload map[string]json.RawMessage, hasContent bool, everything string) {
	t.Helper()
	ctx := context.Background()
	var raw string
	if err := db.Reader().QueryRowContext(ctx,
		`SELECT COALESCE(CAST(payload AS TEXT), '{}'), has_content FROM events WHERE id = $1`, eventID).Scan(&raw, &hasContent); err != nil {
		t.Fatalf("read the event: %v", err)
	}
	if err := json.Unmarshal([]byte(raw), &payload); err != nil {
		t.Fatal(err)
	}
	var rows int
	if err := db.Reader().QueryRowContext(ctx, `SELECT count(*) FROM event_content WHERE event_id = $1`, eventID).Scan(&rows); err != nil {
		t.Fatal(err)
	}
	if rows > 0 {
		raw += " and an event_content row"
	}
	return payload, hasContent, raw
}

func sameJSON(t *testing.T, a, b string) bool {
	t.Helper()
	var x, y any
	if json.Unmarshal([]byte(a), &x) != nil || json.Unmarshal([]byte(b), &y) != nil {
		return false
	}
	return reflect.DeepEqual(x, y)
}

func offProcessor(db *storage.DB) *Processor {
	return NewProcessor(db, storage.NewBus(db), WithOTLPContentOff())
}

// With OTLP content off, an event of a session that came over OTLP is
// stored without its content, whatever the session's row says about
// capture and whichever channel sent the event.
func TestProcess_OTLPContentOffStoresNoContentOfAnOTLPSession(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := offProcessor(db)
		for _, s := range []struct {
			name, clientType, telemetry string
			capture                     bool
		}{
			{"otlp", "claude_code", "otlp", true},
			{"otlp with hooks", "codex", "otlp+hooks", true},
			{"capture off", "claude_code", "otlp", false},
			{"the otlp client type", "otlp", "", true},
		} {
			agentID := seedAgent(t, db, "coding", s.clientType, "otlp-content-test")
			for _, c := range otlpCases {
				t.Run(s.name+"/"+c.name, func(t *testing.T) {
					sessionID := startSession(t, db, agentID, s.clientType, s.telemetry, s.capture)
					e := wireEvent(t, c.event, sessionID, agentID, s.clientType)
					if err := p.Process(context.Background(), e); err != nil {
						t.Fatal(err)
					}
					payload, hasContent, everything := storedEvent(t, db, e.ID)
					if hasContent || strings.Contains(everything, secretText) || strings.Contains(everything, "event_content row") {
						t.Errorf("has_content %v, stored %s", hasContent, everything)
					}
					for _, gone := range []string{"content", "incoming_message", "outgoing_message", "arguments", "result", "rendered"} {
						if v, has := payload[gone]; has {
							t.Errorf("%s = %s is still there", gone, v)
						}
					}
					if got := string(payload["error"]); c.leftError == "" && got != "" || c.leftError != "" && !sameJSON(t, got, c.leftError) {
						t.Errorf("error = %s, want %s", got, c.leftError)
					}
					if got, want := string(payload["signal_data"]), leftSignalData[c.name]; got != want && !sameJSON(t, got, want) {
						t.Errorf("signal_data = %s, want %s", got, want)
					}
				})
			}
		}
	})
}

// The same events of the plugin's and the sensor's sessions are stored
// alike with and without the setting, and so are an OTLP session's while
// the setting is not off.
func TestProcess_OTLPContentOffLeavesOtherSessionsAlone(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		for _, s := range []struct {
			name, clientType, telemetry string
			p                           *Processor
		}{
			{"plugin", "claude_code", "", offProcessor(db)},
			{"plugin telemetry", "claude_code", "plugin", offProcessor(db)},
			{"a value that only starts alike", "claude_code", "otlpish", offProcessor(db)},
			{"sensor", "flightdeck_sensor", "", offProcessor(db)},
			{"declared", "claude_code", "otlp", newTestProcessor(db)},
		} {
			agentID := seedAgent(t, db, "coding", s.clientType, "otlp-content-test")
			for _, c := range otlpCases {
				t.Run(s.name+"/"+c.name, func(t *testing.T) {
					sessionID := startSession(t, db, agentID, s.clientType, s.telemetry, true)
					e := wireEvent(t, c.event, sessionID, agentID, s.clientType)
					if err := s.p.Process(context.Background(), e); err != nil {
						t.Fatal(err)
					}
					payload, hasContent, _ := storedEvent(t, db, e.ID)
					if hasContent != e.HasContent {
						t.Errorf("has_content = %v, want %v", hasContent, e.HasContent)
					}
					want, err := BuildEventExtra(e)
					if err != nil {
						t.Fatal(err)
					}
					if want == nil {
						want = []byte(`{}`)
					}
					// The worker adds these to a session_end itself.
					delete(payload, "last_event_id")
					delete(payload, "policy_actions_summary")
					got, err := json.Marshal(payload)
					if err != nil {
						t.Fatal(err)
					}
					if !sameJSON(t, string(got), string(want)) {
						t.Errorf("payload = %s, want %s", got, want)
					}
				})
			}
		}
	})
}

// A session_start says itself how it was reported, so a start that was
// queued, or one a hook sends, is stored with capture off.
func TestProcess_OTLPContentOffStoresAStartWithCaptureOff(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		p := offProcessor(db)
		for _, c := range []struct {
			clientType, telemetry string
			want                  bool
		}{
			{"claude_code", "otlp", false},
			{"codex", "otlp+hooks", false},
			{"otlp", "", false},
			{"claude_code", "", true},
			{"claude_code", "plugin", true},
			{"flightdeck_sensor", "otlp", true},
		} {
			agentID := seedAgent(t, db, "coding", c.clientType, "otlp-content-test")
			sessionID := randomID(t)
			cleanupSession(t, db, sessionID)
			start := wireEvent(t, `{"event_type":"session_start","capture_prompts":true,"incoming_message":{"body":"s3cret","captured_at":"2026-12-25T00:00:00Z"}}`,
				sessionID, agentID, c.clientType)
			if c.telemetry != "" {
				start.Context = map[string]interface{}{"telemetry": c.telemetry}
			}
			if err := p.Process(context.Background(), start); err != nil {
				t.Fatalf("%s %q: %v", c.clientType, c.telemetry, err)
			}
			known, capture, err := p.w.SessionCapturePosture(context.Background(), sessionID)
			if err != nil || !known || capture != c.want {
				t.Errorf("%s %q: posture %v (known %v, err %v), want %v", c.clientType, c.telemetry, capture, known, err, c.want)
			}
			if _, _, everything := storedEvent(t, db, start.ID); strings.Contains(everything, secretText) != c.want {
				t.Errorf("%s %q: stored %s", c.clientType, c.telemetry, everything)
			}
		}
	})
}

// While the session's row cannot say how it was reported, an event with
// something to remove waits, an event with nothing to remove does not,
// and on the last delivery the event is stored without its content.
func TestProcess_OTLPContentOffWaitsForAnUnknownSession(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		p := offProcessor(db)
		agentID := seedAgent(t, db, "coding", "claude_code", "otlp-content-test")
		modelError := `{"event_type":"llm_error","error":{"error_type":"overloaded","error_message":"Claude Code API error (HTTP 529): s3cret"}}`

		sessionID := randomID(t)
		cleanupSession(t, db, sessionID)
		e := wireEvent(t, modelError, sessionID, agentID, "claude_code")
		if err := p.Process(ctx, e); !errors.Is(err, consumer.ErrRetryLater) {
			t.Fatalf("no row: err = %v, want ErrRetryLater", err)
		}
		if n := countRows(t, db, `SELECT count(*) FROM sessions WHERE session_id = $1`, sessionID); n != 0 {
			t.Fatalf("a waiting event created %d rows", n)
		}
		bare := wireEvent(t, `{"event_type":"llm_error","error":{"error_type":"overloaded","error_message":"Claude Code API error (HTTP 529)"}}`, sessionID, agentID, "claude_code")
		if err := p.Process(ctx, bare); err != nil {
			t.Fatalf("an error without text: err = %v, want no wait", err)
		}
		if payload, _, _ := storedEvent(t, db, bare.ID); !sameJSON(t, string(payload["error"]), string(bare.Error)) {
			t.Errorf("an error without text was changed to %s", payload["error"])
		}
		// That event created the row, which has no posture yet.
		if err := p.Process(ctx, e); !errors.Is(err, consumer.ErrRetryLater) {
			t.Fatalf("no posture: err = %v, want ErrRetryLater", err)
		}
		e.FinalDelivery = true
		if err := p.Process(ctx, e); err != nil {
			t.Fatalf("last delivery: %v", err)
		}
		if _, _, everything := storedEvent(t, db, e.ID); strings.Contains(everything, secretText) {
			t.Errorf("last delivery stored %s", everything)
		}

		// Without the setting the same event asks nothing and never waits.
		other := randomID(t)
		cleanupSession(t, db, other)
		if err := newTestProcessor(db).Process(ctx, wireEvent(t, modelError, other, agentID, "claude_code")); err != nil {
			t.Errorf("setting not off: err = %v", err)
		}
	})
}

// A failed read is a processing failure while the event can be
// redelivered. On its last delivery the event is not lost to it: it goes
// on without its content.
func TestWithholdOTLPContent_FailedRead(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		p := offProcessor(db)
		e := wireEvent(t, otlpCases[0].event, randomID(t), randomID(t), "claude_code")
		if _, err := p.withholdOTLPContent(ctx, e); err == nil || errors.Is(err, consumer.ErrRetryLater) {
			t.Errorf("err = %v, want the read's error", err)
		}
		e.FinalDelivery = true
		got, err := p.withholdOTLPContent(ctx, e)
		if err != nil || got.HasContent || got.Content != nil {
			t.Errorf("last delivery: err %v, content %s", err, got.Content)
		}
	})
}

// What the setting does not govern is left as sent, and leaves the event
// with nothing to ask about.
func TestStripOTLPContent_LeavesMetadata(t *testing.T) {
	for _, fields := range []string{
		`{"event_type":"post_call","tokens_total":7,"has_content":false,"content":null}`,
		`{"event_type":"tool_call","tool_name":"Bash","error":{"error_type":"other","message":"\u003credacted\u003e"}}`,
		`{"event_type":"tool_call","tool_name":"Bash","error":{"error_type":"other","message":null}}`,
		`{"event_type":"tool_call","tool_name":"Bash","error":null}`,
		`{"event_type":"llm_error","error":{"error_type":"rate_limit","error_message":"openai.RateLimitError"}}`,
		`{"event_type":"session_end","close_reason":"normal_exit","error":{"error_type":"other","error_class":"ValueError"}}`,
		`{"event_type":"session_start","capture_prompts":false}`,
		`{"event_type":"directive_result","result":{"ok":true},"error":"unknown directive: x"}`,
		`{"event_type":"mcp_tool_call","tool_name":"read","arguments":null,"result":null}`,
	} {
		var e consumer.EventPayload
		if err := json.Unmarshal([]byte(fields), &e); err != nil {
			t.Fatal(err)
		}
		if got, changed := stripOTLPContent(e); changed || !reflect.DeepEqual(got, e) {
			t.Errorf("%s: changed %v to %+v", fields, changed, got)
		}
	}
}

// The tokens a failed call was billed for travel in its error block and
// still count when its text is withheld.
func TestProcess_OTLPContentOffKeepsAFailedCallsTokens(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		agentID := seedAgent(t, db, "coding", "otlp", "otlp-content-test")
		sessionID := startSession(t, db, agentID, "otlp", "otlp", true)
		e := wireEvent(t, `{"event_type":"llm_error","error":{"error_type":"other","error_message":"failed: s3cret","partial_tokens_input":40,"partial_tokens_output":2}}`,
			sessionID, agentID, "otlp")
		if err := offProcessor(db).Process(context.Background(), e); err != nil {
			t.Fatal(err)
		}
		if n := tokensUsed(t, db, sessionID); n != 42 {
			t.Errorf("tokens_used = %d, want 42", n)
		}
	})
}
