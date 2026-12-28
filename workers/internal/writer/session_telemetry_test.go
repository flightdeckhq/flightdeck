package writer

import (
	"context"
	"testing"

	"github.com/flightdeckhq/flightdeck/storage"
)

// SessionTelemetry answers from the row's context once its session_start
// has stored a capture posture, and says "not known" before that.
func TestSessionTelemetry(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		w, _ := newTestWriter(db)
		for _, c := range []struct {
			name             string
			context, capture any
			want             string
			known            bool
		}{
			{"otlp", `{"telemetry":"otlp","os":"Linux"}`, true, "otlp", true},
			{"capture off", `{"telemetry":"otlp+hooks"}`, false, "otlp+hooks", true},
			{"no telemetry key", `{"os":"Linux"}`, true, "", true},
			{"null telemetry", `{"telemetry":null}`, true, "", true},
			{"no context", nil, true, "", true},
			{"no posture yet", `{"telemetry":"otlp"}`, nil, "otlp", false},
			{"a stub", nil, nil, "", false},
		} {
			sessionID := testSession(t, db)
			if _, err := db.ExecContext(ctx, `UPDATE sessions SET context = $2, capture_prompts = $3 WHERE session_id = $1`,
				sessionID, c.context, c.capture); err != nil {
				t.Fatal(err)
			}
			got, known, err := w.SessionTelemetry(ctx, sessionID)
			if err != nil || got != c.want || known != c.known {
				t.Errorf("%s: %q, known %v, err %v; want %q, %v", c.name, got, known, err, c.want, c.known)
			}
		}
		if got, known, err := w.SessionTelemetry(ctx, newUUID(t)); got != "" || known || err != nil {
			t.Errorf("no row: %q, known %v, err %v", got, known, err)
		}
		cancelled, cancel := context.WithCancel(ctx)
		cancel()
		if _, _, err := w.SessionTelemetry(cancelled, newUUID(t)); err == nil {
			t.Error("a failed read must be an error, not an unknown session")
		}
	})
}
