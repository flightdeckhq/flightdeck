package handlers_test

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/auth"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/handlers"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/metrics"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/server"
)

// failingValidator fails every token lookup, in the words a database
// driver has for a query that was interrupted.
type failingValidator struct{}

func (failingValidator) Validate(context.Context, string) (auth.ValidationResult, error) {
	return auth.ValidationResult{}, errors.New("token prefix lookup: interrupted (9)")
}

// A token lookup that failed because the client cancelled the request is
// no error: on every route that looks one up it leaves a debug line and a
// 4xx in the latency histogram. A lookup that failed while the client was
// waiting is logged as an error and answered 500.
func TestACancelledTokenLookupIsNotAnError(t *testing.T) {
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(previous)

	gone, cancel := context.WithCancel(t.Context())
	cancel()
	for _, route := range []string{"/v1/events", "/v1/heartbeat", "/v1/logs", "/v1/traces", "/v1/metrics"} {
		t.Run(route, func(t *testing.T) {
			durations := metrics.NewRequestDurations()
			h := server.New(":0", failingValidator{}, &mockPublisher{}, &mockDirStore{}, nil,
				&panickingDialect{}, handlers.DefaultRateLimitPerMinute, durations).Handler
			post := func(ctx context.Context) (*httptest.ResponseRecorder, string) {
				logs.Reset()
				req := httptest.NewRequestWithContext(ctx, http.MethodPost, route, strings.NewReader("{}"))
				req.Header.Set("Authorization", "Bearer tok")
				req.Header.Set("Content-Type", "application/json")
				w := httptest.NewRecorder()
				h.ServeHTTP(w, req)
				return w, logs.String()
			}

			_, log := post(gone)
			if strings.Contains(log, "level=ERROR") || !strings.Contains(log, "request cancelled by the client") {
				t.Errorf("cancelled: want one debug line and no error, got\n%s", log)
			}
			if got := durations.Count(route, http.MethodPost, "4xx"); got != 1 {
				t.Errorf("cancelled: %d requests counted as 4xx, want 1", got)
			}

			w, log := post(t.Context())
			if w.Code != http.StatusInternalServerError || !strings.Contains(log, "level=ERROR") {
				t.Errorf("not cancelled: status %d and log\n%s\nwant 500 and an error line", w.Code, log)
			}
			if got := durations.Count(route, http.MethodPost, "5xx"); got != 1 {
				t.Errorf("not cancelled: %d requests counted as 5xx, want 1", got)
			}
		})
	}
}
