package processor

import (
	"context"
	"testing"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/workers/internal/consumer"
)

// A session's model is that of its conversation: a background request of
// Claude Code's fills an empty one and never replaces one. Events of
// clients that name no query_source replace it as they come.
func TestHandlePostCall_SessionModelIsTheConversations(t *testing.T) {
	const main, small = "claude-opus-5-5", "claude-haiku-4-5"
	type call struct{ eventType, model, source string }
	cases := []struct {
		name  string
		child bool
		calls []call
		want  string
	}{
		{"background after the conversation", false, []call{{"post_call", main, "sdk"}, {"post_call", small, "compact"}}, main},
		{"background before the conversation", false, []call{{"post_call", small, "compact"}, {"post_call", main, "sdk"}}, main},
		{"background alone", false, []call{{"post_call", small, "compact"}}, small},
		{"failed background request", false, []call{{"post_call", main, "sdk"}, {"llm_error", small, "compact"}}, main},
		{"failed conversation request", false, []call{{"post_call", small, "sdk"}, {"llm_error", main, "sdk"}}, main},
		{"terminal", false, []call{{"post_call", small, "repl_main_thread"}, {"post_call", main, "repl_main_thread:x"}, {"post_call", small, "compact"}}, main},
		{"a source that only starts like sdk", false, []call{{"post_call", main, "sdk"}, {"post_call", small, "sdk_other"}}, main},
		{"a sub-agent's request on its parent", false, []call{{"post_call", main, "sdk"}, {"post_call", small, "agent:builtin:x"}}, main},
		{"sub-agent", true, []call{{"post_call", small, "agent:builtin:x"}, {"post_call", main, "agent:custom"}, {"post_call", small, "compact"}, {"post_call", small, "sdk"}}, main},
		{"no query_source", false, []call{{"post_call", small, ""}, {"post_call", main, ""}}, main},
		{"no query_source, sub-agent", true, []call{{"post_call", small, ""}, {"post_call", main, ""}}, main},
		{"the plugin's compaction, then a model switch", false, []call{{"post_call", small, ""}, {"post_call", "claude-sonnet-4-6", "compact"}, {"session_signal", main, ""}}, main},
	}
	each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		sp := newTestSessionProcessor(db)
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				insert := func(parent any) string {
					id := randomID(t)
					if _, err := db.ExecContext(ctx, `
						INSERT INTO sessions (session_id, flavor, agent_type, state, parent_session_id)
						VALUES ($1, 'processor-test', 'coding', 'active', $2)`, id, parent); err != nil {
						t.Fatalf("seed session: %v", err)
					}
					cleanupSession(t, db, id)
					return id
				}
				parentID := ""
				sessionID := insert(nil)
				if tc.child {
					parentID = sessionID
					sessionID = insert(parentID)
				}
				for _, c := range tc.calls {
					e := consumer.EventPayload{
						SessionID: sessionID, ParentSessionID: parentID, EventType: c.eventType,
						Flavor: "processor-test", Model: c.model,
						ProviderMetadata: map[string]any{"request_id": "req_1"},
					}
					if c.source != "" {
						e.ProviderMetadata["query_source"] = c.source
					}
					if err := sp.HandlePostCall(ctx, e); err != nil {
						t.Fatalf("%s: %v", c.eventType, err)
					}
				}
				var model string
				if err := db.Reader().QueryRowContext(ctx,
					`SELECT model FROM sessions WHERE session_id = $1`, sessionID).Scan(&model); err != nil {
					t.Fatalf("read session: %v", err)
				}
				if model != tc.want {
					t.Errorf("session model = %q, want %q", model, tc.want)
				}
			})
		}
	})
}
