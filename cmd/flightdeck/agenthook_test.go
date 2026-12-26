package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/ingestion/identity"
	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
	"github.com/flightdeckhq/flightdeck/internal/agenthook"
	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

// The events of the test's handler beside a start, a tool call and an end.
const (
	heartbeatHook = "Heartbeat" // asks for the session's directive
	callHook      = "ModelCall" // reports a call of testCallTokens
	gateHook      = "Gate"      // prints the refusal of a stopped session
	turnEndHook   = "Stop"      // ends a stopped session
)

const testCallTokens = 60

// testHookAgent is an agent with a handler, which the binary the tests run
// has in place of the real ones: a start, which lifts a stop, a tool call
// with content and an end, as its input names them, a heartbeat after the
// start and by itself, and the events above.
var testHookAgent = agenthook.Agent{ID: "codex", Words: testHookWords, Handle: func(ctx context.Context, r *agenthook.Run) []byte {
	var in struct {
		SessionID string `json:"session_id"`
		Unique    string `json:"unique"`
	}
	_ = json.Unmarshal(r.Input, &in)
	e := agenthook.Event{Session: in.SessionID, Unique: r.Event + in.Unique, Turn: "turn-1"}
	switch r.Event {
	case "SessionStart":
		if err := r.LiftStop(ctx, in.SessionID); err != nil {
			return []byte(err.Error())
		}
		e.Type = "session_start"
		e.Fields = map[string]any{"context": map[string]any{"codex_session_id": in.SessionID, "telemetry": "hooks"}}
	case "PreToolUse":
		e.Type = "tool_call"
		e.Fields = map[string]any{"tool_name": "Bash", "tool_input": "ls"}
		e.Text = map[string]any{"content": map[string]any{
			"provider": "codex", "model": "", "messages": []any{}, "response": map[string]any{"text": "a file"},
		}}
	case "SessionEnd":
		e.Type = "session_end"
		e.Fields = map[string]any{"close_reason": "normal_exit"}
	case heartbeatHook:
		if !r.Heartbeat(ctx, in.SessionID, "") {
			return []byte("no heartbeat")
		}
		return []byte("asked")
	case callHook:
		e.Type = "post_call"
		e.Fields = map[string]any{"model": "gpt-5.5", "tokens_input": testCallTokens - 10, "tokens_output": 10, "tokens_total": testCallTokens}
	case gateHook:
		return []byte(r.Gate(ctx, e))
	case turnEndHook:
		if r.EndStopped(ctx, e) {
			return []byte("ended")
		}
		return []byte("goes on")
	}
	if sent, err := r.Post(ctx, e); err != nil || !sent {
		return []byte("not sent")
	}
	if e.Type == "session_start" && !r.Heartbeat(ctx, in.SessionID, "") {
		return []byte("no heartbeat")
	}
	return []byte("sent")
}}

func testHookWords(agenthook.Directive) agenthook.Words {
	return agenthook.Words{Name: "Codex CLI", Integration: "test's hooks", StopEffect: "refused", WarnOutcome: "told", AfterStop: "Start again."}
}

// runAgentHook runs one hook through the binary and returns what it printed.
func runAgentHook(t *testing.T, env []string, stdin string, args ...string) string {
	t.Helper()
	cmd, out := command(append([]string{agenthook.Subcommand}, args...)...)
	cmd.Env = append(cmd.Env, env...)
	cmd.Stdin = strings.NewReader(stdin)
	if err := cmd.Run(); err != nil {
		t.Errorf("agent-hook %q: %v", args, err)
	}
	return out.String()
}

// An older or a mistyped command line, which the server's flags would
// answer with exit status 2, is exit status 0 and silence here.
func TestBinary_AgentHookNeverFails(t *testing.T) {
	for _, args := range [][]string{{}, {"--help"}, {"codex"}, {"nobody", "Stop"}, {"codex", "--config", "/nowhere"}, {"codex", "--listen", "x"}} {
		if out := runAgentHook(t, nil, "{}", args...); out != "" {
			t.Errorf("agent-hook %q printed %q", args, out)
		}
	}
}

// Hooks against the real server: a session with its events, none of what a
// variable says, and content only where it is on.
func TestBinary_AgentHookReportsASession(t *testing.T) {
	port := freePort(t)
	c := start(t, "127.0.0.1:"+port, port, tempDir(t))
	token := c.dashboardToken(t)
	for name, capture := range map[string]bool{"content on": true, "content off": false} {
		t.Run(name, func(t *testing.T) {
			place, err := agentfiles.Of(filepath.Join(tempDir(t), datadir.AgentsDir, "codex.json"))
			if err != nil {
				t.Fatal(err)
			}
			if err := place.Save(agentfiles.File{Server: c.base, User: "ana", Hostname: "ana-laptop", Flavor: "codex", CapturePrompts: capture}); err != nil {
				t.Fatal(err)
			}
			env := []string{"FLIGHTDECK_SERVER=http://127.0.0.1:9", "FLIGHTDECK_TOKEN=wrong", "FLIGHTDECK_HOSTNAME=other", "FLIGHTDECK_CAPTURE_PROMPTS=true"}
			hook := func(event string) string {
				in, _ := json.Marshal(map[string]string{"hook_event_name": event, "session_id": name})
				// Behind the byte-order marks Windows PowerShell puts before it.
				return runAgentHook(t, env, "\ufeff\ufeff"+string(in), "codex", agenthook.ConfigFlag, place.File)
			}
			posts := func(events ...string) {
				t.Helper()
				for _, event := range events {
					if got := hook(event); got != "sent" {
						t.Fatalf("%s: %q\n%s", event, got, c.out.String())
					}
				}
			}
			posts("SessionStart", "PreToolUse")
			id := identity.UUID5(identity.NamespaceFlightdeck, identity.SessionName("codex", name))
			waitFor(t, "the session", storeTimeout, func() bool { return c.get(t, "/api/v1/sessions/"+id, token, nil) == http.StatusOK })
			// Stops are off in the saved file: the directive is ignored.
			c.createShutdown(t, token, id)
			for range 2 {
				if beat := hook(heartbeatHook); beat != "asked" {
					t.Errorf("the heartbeat: %q", beat)
				}
			}
			if refusal := hook(gateHook); refusal != "" {
				t.Errorf("stops are off, and the gate says %q", refusal)
			}
			posts("SessionEnd")

			var got struct {
				Session struct {
					State, Flavor, Host string
					AgentName           string `json:"agent_name"`
					ClientType          string `json:"client_type"`
					CapturePrompts      *bool  `json:"capture_prompts"`
				} `json:"session"`
				Events []struct {
					ID         string         `json:"id"`
					EventType  string         `json:"event_type"`
					HasContent bool           `json:"has_content"`
					Payload    map[string]any `json:"payload"`
				} `json:"events"`
			}
			// Three posted ones and the three heartbeats, which are stored too.
			waitFor(t, "the closed session with its events", storeTimeout, func() bool {
				return c.get(t, "/api/v1/sessions/"+id, token, &got) == http.StatusOK && len(got.Events) == 6 && got.Session.State == "closed"
			})
			s := got.Session
			if s.Flavor != "codex" || s.Host != "ana-laptop" || s.AgentName != "ana@ana-laptop" || s.ClientType != "codex" ||
				s.CapturePrompts == nil || *s.CapturePrompts != capture {
				t.Errorf("session = %+v", s)
			}
			for _, e := range got.Events {
				var turn any
				content := http.StatusNotFound
				if e.EventType == "tool_call" {
					turn = "turn-1"
					if capture {
						content = http.StatusOK
					}
				}
				if e.Payload["turn_id"] != turn {
					t.Errorf("%s: turn_id = %v, want %v", e.EventType, e.Payload["turn_id"], turn)
				}
				if code := c.get(t, "/api/v1/events/"+e.ID+"/content", token, nil); code != content || e.HasContent != (content == http.StatusOK) {
					t.Errorf("%s: content answers %d (has_content %v), want %d", e.EventType, code, e.HasContent, content)
				}
			}
		})
	}
}

// A stop from the API and a token budget's, each learned, acknowledged and
// ended by hooks against the real server: the call after the stop counts,
// and nothing after the end reaches the session until it is started again.
func TestBinary_AgentHookIsStopped(t *testing.T) {
	port := freePort(t)
	c := start(t, "127.0.0.1:"+port, port, tempDir(t))
	token := c.dashboardToken(t)
	for name, tc := range map[string]struct {
		refusal string
		events  []string
	}{
		"operator": {
			"Flightdeck: an operator stopped this session. Start again.",
			[]string{"session_start", "tool_call", "directive_result", "post_call", "session_end"},
		},
		"budget": {
			"Flightdeck: this session reached its token budget. Start again.",
			[]string{"session_start", "post_call", "directive_result", "policy_block", "post_call", "session_end"},
		},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			place, err := agentfiles.Of(filepath.Join(tempDir(t), datadir.AgentsDir, "codex.json"))
			if err != nil {
				t.Fatal(err)
			}
			if err := place.Save(agentfiles.File{Server: c.base, User: "ana", Hostname: "ana-laptop", Flavor: "codex", CapturePrompts: true, Enforcement: true}); err != nil {
				t.Fatal(err)
			}
			hook := func(event, unique, want string) {
				t.Helper()
				in, _ := json.Marshal(map[string]string{"hook_event_name": event, "session_id": name, "unique": unique})
				if got := runAgentHook(t, nil, string(in), "codex", agenthook.ConfigFlag, place.File); got != want {
					t.Fatalf("%s%s: %q, want %q\n%s", event, unique, got, want, c.out.String())
				}
			}
			id := identity.UUID5(identity.NamespaceFlightdeck, identity.SessionName("codex", name))
			tokens := testCallTokens
			hook("SessionStart", "", "sent")
			waitFor(t, "the session", storeTimeout, func() bool { return c.get(t, "/api/v1/sessions/"+id, token, nil) == http.StatusOK })
			hook(turnEndHook, "", "goes on")
			if name == "operator" {
				c.createShutdown(t, token, id)
				hook("PreToolUse", "", "sent") // its answer brings the stop
			} else {
				c.create(t, token, "/api/v1/policies", map[string]any{"scope": "session", "scope_value": id, "token_limit": testCallTokens, "block_at_pct": 100})
				tokens += testCallTokens
				hook(callHook, "1", "sent")
				// The worker writes the stop after the call was answered, so
				// the gate's heartbeat brings it.
				waitFor(t, "the budget's stop", storeTimeout, func() bool {
					in, _ := json.Marshal(map[string]string{"hook_event_name": gateHook, "session_id": name})
					return runAgentHook(t, nil, string(in), "codex", agenthook.ConfigFlag, place.File) != ""
				})
			}
			hook(gateHook, "", tc.refusal)
			hook(callHook, "2", "sent")
			hook(turnEndHook, "", "ended")
			hook(turnEndHook, "", "ended")
			hook("PreToolUse", "late", "not sent")
			hook(gateHook, "", tc.refusal)

			type detail struct {
				Session struct {
					State      string
					TokensUsed int `json:"tokens_used"`
				} `json:"session"`
				Events []struct {
					EventType string         `json:"event_type"`
					Payload   map[string]any `json:"payload"`
				} `json:"events"`
			}
			var got detail
			var stored []string
			// Not only until the row is closed: the end is stored after that.
			waitFor(t, "the stopped session's events", storeTimeout, func() bool {
				got, stored = detail{}, nil
				if c.get(t, "/api/v1/sessions/"+id, token, &got) != http.StatusOK {
					return false
				}
				for _, e := range got.Events {
					if e.EventType != "heartbeat" {
						stored = append(stored, e.EventType)
					}
				}
				return len(stored) >= len(tc.events)
			})
			if got.Session.State != "closed" || got.Session.TokensUsed != tokens {
				t.Errorf("%s with %d tokens, want closed with %d, the call after the stop among them", got.Session.State, got.Session.TokensUsed, tokens)
			}
			for _, e := range got.Events {
				if e.EventType == "session_end" && e.Payload["close_reason"] != "directive_shutdown" {
					t.Errorf("the end's close_reason is %v", e.Payload["close_reason"])
				}
				if e.EventType == "directive_result" && e.Payload["directive_status"] != "acknowledged" {
					t.Errorf("the acknowledgement: %v", e.Payload)
				}
			}
			if !slices.Equal(stored, tc.events) {
				t.Errorf("stored %q, want %q", stored, tc.events)
			}

			hook("SessionStart", "again", "sent")
			waitFor(t, "the restarted session", storeTimeout, func() bool {
				got = detail{}
				return c.get(t, "/api/v1/sessions/"+id, token, &got) == http.StatusOK && got.Session.State == "active"
			})
		})
	}
}

// createShutdown stores a shutdown directive for one session.
func (c *child) createShutdown(t *testing.T, token, sessionID string) {
	t.Helper()
	c.create(t, token, "/api/v1/directives", map[string]any{"action": "shutdown", "session_id": sessionID})
}

// create posts body to a route of the API that answers 201.
func (c *child) create(t *testing.T, token, path string, value map[string]any) {
	t.Helper()
	body, _ := json.Marshal(value)
	req, err := http.NewRequest(http.MethodPost, c.base+path, bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusCreated {
		t.Fatalf("POST %s: %d\n%s", path, resp.StatusCode, c.out.String())
	}
}

// The hook command is for agents: the help does not offer it to people.
func TestBinary_TheHelpDoesNotNameAgentHook(t *testing.T) {
	cmd, out := command("--help")
	if err := cmd.Run(); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(out.String(), agenthook.Subcommand) {
		t.Error("the help names agent-hook")
	}
}
