package processor

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/workers/internal/consumer"
	"github.com/flightdeckhq/flightdeck/workers/internal/metrics"
)

// Codex CLI and Gemini CLI export their telemetry after their
// session-end hook has run; every case here runs for both.
var twoSourceClients = []string{"codex", "gemini_cli"}

// clientRun is one session of a client, driven through the processor
// with events dated by the client's clock.
type clientRun struct {
	t         *testing.T
	db        *storage.DB
	p         *Processor
	client    string
	agentID   string
	sessionID string
	seq       uint64
}

func newClientRun(t *testing.T, db *storage.DB, client string) *clientRun {
	t.Helper()
	r := &clientRun{t: t, db: db, p: newTestProcessor(db), client: client,
		agentID: seedAgent(t, db, "coding", client, "two-sources"), sessionID: randomID(t)}
	cleanupSession(t, db, r.sessionID)
	return r
}

// event builds the session's next event in stream order.
func (r *clientRun) event(eventType string, at time.Time, context map[string]interface{}) consumer.EventPayload {
	r.seq++
	return consumer.EventPayload{
		ID: randomID(r.t), SessionID: r.sessionID, EventType: eventType, Flavor: "two-sources",
		AgentID: r.agentID, AgentType: "coding", ClientType: r.client, AgentName: "two-sources",
		User: "test", Hostname: "test-host", Timestamp: at.Format(time.RFC3339Nano),
		StreamSeq: r.seq, Context: context,
	}
}

func (r *clientRun) call(at time.Time, tokens int) consumer.EventPayload {
	e := r.event("post_call", at, nil)
	e.Model, e.TokensTotal = "gpt-5.5", &tokens
	return e
}

func (r *clientRun) process(events ...consumer.EventPayload) {
	r.t.Helper()
	for _, e := range events {
		if err := r.p.Process(context.Background(), e); err != nil {
			r.t.Fatalf("%s %s: %v", r.client, e.EventType, err)
		}
	}
}

// closeWithoutEnd closes the run with end and removes the stored end:
// the row a release that closed it before it stored the event could
// leave.
func (r *clientRun) closeWithoutEnd(end consumer.EventPayload) {
	r.t.Helper()
	r.process(end)
	if _, err := r.db.ExecContext(context.Background(), `DELETE FROM events WHERE id = $1`, end.ID); err != nil {
		r.t.Fatalf("remove the stored end: %v", err)
	}
}

func (r *clientRun) wantRow(what, state string, tokens int) {
	r.t.Helper()
	var gotState string
	var got int
	var agentTokens int64
	ctx := context.Background()
	if err := r.db.Reader().QueryRowContext(ctx, `SELECT state, tokens_used FROM sessions WHERE session_id = $1`, r.sessionID).
		Scan(&gotState, &got); err != nil {
		r.t.Fatalf("read session: %v", err)
	}
	if err := r.db.Reader().QueryRowContext(ctx, `SELECT total_tokens FROM agents WHERE agent_id = $1`, r.agentID).
		Scan(&agentTokens); err != nil {
		r.t.Fatalf("read agent: %v", err)
	}
	if gotState != state || got != tokens || agentTokens != int64(tokens) {
		r.t.Errorf("%s, %s: state = %s, tokens = %d, agent tokens = %d; want %s with %d on both",
			r.client, what, gotState, got, agentTokens, state, tokens)
	}
}

func (r *clientRun) context() map[string]any {
	r.t.Helper()
	var raw []byte
	if err := r.db.Reader().QueryRowContext(context.Background(),
		`SELECT CAST(context AS TEXT) FROM sessions WHERE session_id = $1`, r.sessionID).Scan(&raw); err != nil {
		r.t.Fatalf("read context: %v", err)
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		r.t.Fatalf("decode context %s: %v", raw, err)
	}
	return doc
}

func (r *clientRun) wantContext(what string, want map[string]any) {
	r.t.Helper()
	if got := r.context(); !reflect.DeepEqual(got, want) {
		r.t.Errorf("%s, %s: context = %v, want %v", r.client, what, got, want)
	}
}

func eachClient(t *testing.T, clients []string, fn func(t *testing.T, r *clientRun)) {
	t.Helper()
	each(t, func(t *testing.T, db *storage.DB) {
		for _, client := range clients {
			t.Run(client, func(t *testing.T) { fn(t, newClientRun(t, db, client)) })
		}
	})
}

// A call published after its session's end counts once when it is dated
// at or before that end and not when it is dated after it, whatever the
// difference between the user's clock and the server's.
func TestProcess_LateCallCountsByItsDate(t *testing.T) {
	for _, skew := range []time.Duration{0, -time.Hour, time.Hour} {
		t.Run("client clock "+skew.String(), func(t *testing.T) {
			eachClient(t, twoSourceClients, func(t *testing.T, r *clientRun) {
				end := minutesAgo(1).Add(skew)
				r.process(r.event("session_start", end.Add(-time.Minute), nil), r.event("session_end", end, nil))

				before := r.call(end.Add(-time.Second), 10)
				r.process(before)
				r.wantRow("a call dated before the end", "closed", 10)
				r.process(before) // redelivered, or exported twice
				r.wantRow("the same call again", "closed", 10)
				r.process(r.call(end, 5))
				r.wantRow("a call dated at the end", "closed", 15)
				r.process(r.call(end.Add(time.Second), 100))
				r.wantRow("a call dated after the end", "closed", 15)
				if n := countRows(t, r.db, `SELECT count(*) FROM events WHERE session_id = $1 AND event_type = 'post_call'`, r.sessionID); n != 3 {
					t.Errorf("post_call rows = %d, want 3 (each call stored once)", n)
				}
			})
		})
	}
}

// A call that finds its run closed without a stored end is redelivered,
// and counts once the end is there.
func TestProcess_LateCallWaitsUntilItsEndIsStored(t *testing.T) {
	eachClient(t, twoSourceClients, func(t *testing.T, r *clientRun) {
		ctx := context.Background()
		end := minutesAgo(1)
		r.process(r.event("session_start", end.Add(-time.Minute), nil))
		endEvent := r.event("session_end", end, nil)
		r.closeWithoutEnd(endEvent)
		skips := metrics.Snapshot()[metrics.ReasonClosedSessionSkip]
		call := r.call(end.Add(-time.Second), 10)
		if err := r.p.Process(ctx, call); !errors.Is(err, consumer.ErrRetryLater) {
			t.Fatalf("a call before its end is stored: err = %v, want ErrRetryLater", err)
		}
		if got := metrics.Snapshot()[metrics.ReasonClosedSessionSkip] - skips; got != 0 {
			t.Errorf("a waiting call is not a closed-session skip; skips = %d", got)
		}
		r.wantRow("while it waits", "closed", 0)
		r.process(endEvent, call)
		r.wantRow("redelivered", "closed", 10)
	})
}

// On the last delivery a call whose end never got stored leaves its
// tokens out, says so, and is stored as an event.
func TestProcess_LateCallOnTheLastDeliverySaysItsTokensAreLeftOut(t *testing.T) {
	eachClient(t, twoSourceClients, func(t *testing.T, r *clientRun) {
		end := minutesAgo(1)
		r.process(r.event("session_start", end.Add(-time.Minute), nil))
		r.closeWithoutEnd(r.event("session_end", end, nil))
		var logged bytes.Buffer
		previous := slog.Default()
		slog.SetDefault(slog.New(slog.NewTextHandler(&logged, nil)))
		t.Cleanup(func() { slog.SetDefault(previous) })
		call := r.call(end.Add(-time.Second), 10)
		call.FinalDelivery = true
		r.process(call)
		r.wantRow("last delivery", "closed", 0)
		if !strings.Contains(logged.String(), "left out the tokens of a late call") {
			t.Errorf("the log does not say the tokens were left out: %s", logged.String())
		}
		if n := countRows(t, r.db, `SELECT count(*) FROM events WHERE session_id = $1 AND event_type = 'post_call'`, r.sessionID); n != 1 {
			t.Errorf("post_call rows = %d, want 1", n)
		}
	})
}

// A resumed session's second run is compared with its own end: while
// that is not stored, the first run's end does not stand in for it.
func TestProcess_LateCallOfAResumedRunIsComparedWithThatRunsEnd(t *testing.T) {
	eachClient(t, twoSourceClients, func(t *testing.T, r *clientRun) {
		ctx := context.Background()
		first, second := minutesAgo(10), minutesAgo(1)
		r.process(r.event("session_start", first.Add(-time.Minute), nil), r.event("session_end", first, nil),
			r.event("session_start", second.Add(-time.Minute), nil))
		endEvent := r.event("session_end", second, nil)
		r.closeWithoutEnd(endEvent)
		call := r.call(second.Add(-time.Second), 10)
		if err := r.p.Process(ctx, call); !errors.Is(err, consumer.ErrRetryLater) {
			t.Fatalf("before the second end is stored: err = %v, want ErrRetryLater", err)
		}
		r.process(endEvent, call)
		r.wantRow("the second run's last call", "closed", 10)
	})
}

// A session the reaper closed is resumed by a record of the agent: the
// receiver publishes a start first, which opens the row, and the run's
// calls count once, with the server's clock (the reaped end's date)
// ahead of the user's or behind it.
func TestProcess_AReapedSessionIsResumedByARecord(t *testing.T) {
	for _, skew := range []time.Duration{time.Hour, -time.Hour} {
		t.Run("server clock "+skew.String(), func(t *testing.T) {
			eachClient(t, twoSourceClients, func(t *testing.T, r *clientRun) {
				ctx := context.Background()
				now := minutesAgo(1)
				r.process(r.event("session_start", now.Add(-48*time.Hour), nil))
				if _, err := r.db.ExecContext(ctx, `UPDATE sessions SET state = 'closed', ended_at = $2 WHERE session_id = $1`,
					r.sessionID, now.Add(skew)); err != nil {
					t.Fatal(err)
				}
				if _, err := r.db.ExecContext(ctx, `
					INSERT INTO events (session_id, flavor, event_type, payload, occurred_at)
					VALUES ($1, 'two-sources', 'session_end', '{"close_reason":"orphan_timeout"}', $2)`,
					r.sessionID, now.Add(skew)); err != nil {
					t.Fatal(err)
				}
				start := r.event("session_start", now, map[string]interface{}{"telemetry": "otlp"})
				call := r.call(now, 10)
				if err := r.p.Process(ctx, call); !errors.Is(err, consumer.ErrRetryLater) {
					t.Fatalf("a call ahead of its start: err = %v, want ErrRetryLater", err)
				}
				r.process(start, call, call)
				r.wantRow("resumed", "active", 10)
			})
		})
	}
}

// A run's calls published in order, and a call its sequence places
// before the end, count as for every client.
func TestProcess_TwoSourceCallPublishedBeforeTheEndCountsBySequence(t *testing.T) {
	eachClient(t, twoSourceClients, func(t *testing.T, r *clientRun) {
		end := minutesAgo(1)
		start := r.event("session_start", end.Add(-time.Minute), nil)
		inTime := r.call(end.Add(-time.Second), 3)
		overtaken := r.call(end.Add(time.Second), 4) // dated after, published before
		r.process(start, inTime, r.event("session_end", end, nil), overtaken)
		r.wantRow("published before the end", "closed", 7)
	})
}

// Every other client keeps its rule: a call published after the end is
// left out at once, whatever its date, and the context stored first is
// kept whole, byte for byte.
func TestProcess_OtherClientsKeepTheirRules(t *testing.T) {
	eachClient(t, []string{"claude_code", "flightdeck_sensor"}, func(t *testing.T, r *clientRun) {
		text := func() (raw string) {
			t.Helper()
			if err := r.db.Reader().QueryRowContext(context.Background(),
				`SELECT CAST(context AS TEXT) FROM sessions WHERE session_id = $1`, r.sessionID).Scan(&raw); err != nil {
				t.Fatal(err)
			}
			return raw
		}
		end := minutesAgo(1)
		r.process(r.event("session_start", end.Add(-time.Minute), map[string]interface{}{"os": "Linux"}))
		stored := text()
		other := map[string]interface{}{"os": "Darwin", "telemetry": "otlp+hooks", "new": "key"}
		r.process(r.event("pre_call", end.Add(-50*time.Second), other),
			r.event("session_start", end.Add(-40*time.Second), other),
			r.event("session_end", end, nil),
			r.event("pre_call", end.Add(-time.Second), other),
			r.call(end.Add(-time.Second), 10))
		r.wantRow("published after the end", "closed", 0)
		if got := text(); got != stored {
			t.Errorf("%s: context = %s, want %s untouched", r.client, got, stored)
		}

		// Without a stored end the call is skipped at once too.
		unstored := newClientRun(t, r.db, r.client)
		unstored.process(unstored.event("session_start", end.Add(-time.Minute), nil))
		unstored.closeWithoutEnd(unstored.event("session_end", end, nil))
		unstored.process(unstored.call(end.Add(-time.Second), 10))
		unstored.wantRow("its end not stored", "closed", 0)
	})
}

func hooksContext(dir string) map[string]interface{} {
	return map[string]interface{}{"telemetry": "otlp+hooks", "working_dir": dir, "supports_directives": true}
}

func recordContext(version string) map[string]interface{} {
	return map[string]interface{}{"telemetry": "otlp", "supports_directives": false, "agent_version": version}
}

// The hooks' start and the telemetry's give one context in either order.
func TestProcess_TheHooksStartWinsKeyByKeyInEitherOrder(t *testing.T) {
	want := map[string]any{"telemetry": "otlp+hooks", "working_dir": "/repo", "supports_directives": true, "agent_version": "1.0"}
	for _, hooksFirst := range []bool{true, false} {
		eachClient(t, twoSourceClients, func(t *testing.T, r *clientRun) {
			at := minutesAgo(5)
			hooks := r.event("session_start", at, hooksContext("/repo"))
			records := r.event("session_start", at.Add(time.Second), recordContext("1.0"))
			if hooksFirst {
				r.process(hooks, records)
			} else {
				r.process(records, hooks)
			}
			r.wantContext("two starts", want)
			if n := countRows(t, r.db, `SELECT total_sessions FROM agents WHERE agent_id = (SELECT agent_id FROM sessions WHERE session_id = $1)`, r.sessionID); n != 1 {
				t.Errorf("total_sessions = %d, want 1", n)
			}
		})
	}
}

// Any other event only fills what is missing, on an open row and on a
// closed one, and a resume's hook start refreshes the directory.
func TestProcess_AnEventsContextFillsOnlyMissingKeys(t *testing.T) {
	eachClient(t, twoSourceClients, func(t *testing.T, r *clientRun) {
		end := minutesAgo(5)
		r.process(r.event("session_start", end.Add(-time.Minute), hooksContext("/repo")),
			r.event("pre_call", end.Add(-50*time.Second), map[string]interface{}{"working_dir": "/other", "agent_version": "1.0"}))
		want := map[string]any{"telemetry": "otlp+hooks", "working_dir": "/repo", "supports_directives": true, "agent_version": "1.0"}
		r.wantContext("open", want)

		r.process(r.event("session_end", end, nil),
			r.event("pre_call", end.Add(-time.Second), map[string]interface{}{"working_dir": "/other", "terminal_type": "xterm"}))
		want["terminal_type"] = "xterm"
		r.wantContext("closed", want)
		r.wantRow("the fill does not re-open it", "closed", 0)

		r.process(r.event("session_start", end.Add(time.Minute), hooksContext("/moved")))
		want["working_dir"] = "/moved"
		r.wantContext("resumed", want)
	})
}

// A run whose only call arrives after the end shows the model its hook's
// start named.
func TestProcess_AShortRunShowsTheHooksModel(t *testing.T) {
	eachClient(t, twoSourceClients, func(t *testing.T, r *clientRun) {
		end := minutesAgo(1)
		start := r.event("session_start", end.Add(-time.Minute), hooksContext("/repo"))
		start.Model = "gpt-5.5"
		r.process(start, r.event("session_end", end, nil), r.call(end.Add(-time.Second), 10))
		r.wantRow("short run", "closed", 10)
		if n := countRows(t, r.db, `SELECT count(*) FROM sessions WHERE session_id = $1 AND model = 'gpt-5.5'`, r.sessionID); n != 1 {
			t.Error("the session names no model")
		}
	})
}
