package main

import (
	"context"
	"encoding/json"
	"net/http"
	"path/filepath"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/ingestion/identity"
	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
	"github.com/flightdeckhq/flightdeck/internal/agenthook"
	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

// testHookAgent is an agent with a handler, which the binary the tests run
// has in place of the real ones: a start, a tool call with content and an
// end, as its input names them.
var testHookAgent = agenthook.Agent{ID: "codex", Handle: func(ctx context.Context, r *agenthook.Run) []byte {
	var in struct {
		SessionID string `json:"session_id"`
	}
	_ = json.Unmarshal(r.Input, &in)
	e := agenthook.Event{Session: in.SessionID, Unique: r.Event, Turn: "turn-1"}
	switch r.Event {
	case "SessionStart":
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
	}
	if sent, err := r.Post(ctx, e); err != nil || !sent {
		return []byte("not sent")
	}
	return []byte("sent")
}}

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
			for _, event := range []string{"SessionStart", "PreToolUse", "SessionEnd"} {
				in, _ := json.Marshal(map[string]string{"hook_event_name": event, "session_id": name})
				if got := runAgentHook(t, env, string(in), "codex", agenthook.ConfigFlag, place.File); got != "sent" {
					t.Fatalf("%s: %q\n%s", event, got, c.out.String())
				}
			}

			id := identity.UUID5(identity.NamespaceFlightdeck, identity.SessionName("codex", name))
			var got struct {
				Session struct {
					State, Flavor, Host string
					AgentName           string `json:"agent_name"`
					ClientType          string `json:"client_type"`
					CapturePrompts      *bool  `json:"capture_prompts"`
				} `json:"session"`
				Events         []struct {
					ID         string         `json:"id"`
					EventType  string         `json:"event_type"`
					HasContent bool           `json:"has_content"`
					Payload    map[string]any `json:"payload"`
				} `json:"events"`
			}
			waitFor(t, "the closed session with its events", storeTimeout, func() bool {
				return c.get(t, "/api/v1/sessions/"+id, token, &got) == http.StatusOK && len(got.Events) == 3 && got.Session.State == "closed"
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
