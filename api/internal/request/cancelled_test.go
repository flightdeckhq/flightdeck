package request

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// Only a request the client ended, with more than timeLimitMargin of its
// time left, counts as cancelled, whatever the error says. Its one log
// line is at debug level and leaves out the query string, which can hold
// what the user searched for.
func TestCancelled(t *testing.T) {
	cause := errors.New("interrupted (9)")
	open := func(ctx context.Context) (context.Context, context.CancelFunc) { return context.WithCancel(ctx) }
	limit := func(d time.Duration) func(context.Context) (context.Context, context.CancelFunc) {
		return func(ctx context.Context) (context.Context, context.CancelFunc) { return context.WithTimeout(ctx, d) }
	}
	for name, tc := range map[string]struct {
		start func(context.Context) (context.Context, context.CancelFunc)
		end   bool // the client ends the request
		want  bool
	}{
		"running, no time limit":           {open, false, false},
		"running":                          {limit(time.Minute), false, false},
		"cancelled, no time limit":         {open, true, true},
		"cancelled early":                  {limit(time.Minute), true, true},
		"cancelled just before the limit":  {limit(timeLimitMargin), true, false},
		"out of time":                      {limit(-time.Second), false, false},
		"out of time, then also cancelled": {limit(-time.Second), true, false},
	} {
		t.Run(name, func(t *testing.T) {
			var logs bytes.Buffer
			previous := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
			defer slog.SetDefault(previous)

			ctx, cancel := tc.start(t.Context())
			defer cancel()
			if tc.end {
				cancel()
			}
			r := httptest.NewRequestWithContext(ctx, http.MethodGet, "/v1/search?q=private", nil)
			if got := Cancelled(r, cause); got != tc.want {
				t.Fatalf("Cancelled = %v, want %v", got, tc.want)
			}
			if !tc.want {
				if logs.Len() != 0 {
					t.Errorf("logged %q for a request that was not cancelled", logs.String())
				}
				return
			}
			line := logs.String()
			if strings.Count(line, "\n") != 1 || !strings.Contains(line, "level=DEBUG") ||
				!strings.Contains(line, "path=/v1/search ") || !strings.Contains(line, cause.Error()) {
				t.Errorf("want one debug line with the path and the cause, got %q", line)
			}
			if strings.Contains(line, "private") {
				t.Errorf("the line holds the query string: %q", line)
			}
		})
	}
}
