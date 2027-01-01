package server

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"testing"
	"testing/synctest"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/metrics"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

// pipeListener accepts in-memory connections. Everything it touches
// lives inside a synctest bubble, so the server's real timeouts pass in
// fake time.
type pipeListener struct {
	conns  chan net.Conn
	closed chan struct{}
}

func (l *pipeListener) Accept() (net.Conn, error) {
	select {
	case c := <-l.conns:
		return c, nil
	case <-l.closed:
		return nil, net.ErrClosed
	}
}

func (l *pipeListener) Close() error   { close(l.closed); return nil }
func (l *pipeListener) Addr() net.Addr { return &net.TCPAddr{} }

func (l *pipeListener) dial(context.Context, string, string) (net.Conn, error) {
	client, server := net.Pipe()
	l.conns <- server
	return client, nil
}

// slowAnalytics answers an analytics query after take, or with the
// request's own error when that ends first, as a database driver does.
type slowAnalytics struct {
	store.Querier
	take time.Duration
}

func (s slowAnalytics) QueryAnalytics(ctx context.Context, _ store.AnalyticsParams) (*store.AnalyticsResponse, error) {
	select {
	case <-time.After(s.take):
		return &store.AnalyticsResponse{}, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// A REST request has the documented thirty seconds: one that takes
// twenty, or a second under the limit, is answered, and one past it gets
// the documented 503 body at thirty seconds. The server's shorter
// ReadTimeout bounds reading the request and must not end it sooner,
// which would show as a 503 with no body.
func TestRESTRequestsHaveThirtySeconds(t *testing.T) {
	for name, tc := range map[string]struct {
		take       time.Duration
		wantStatus int
		wantAfter  time.Duration
		wantBody   string
	}{
		"twenty seconds":         {20 * time.Second, http.StatusOK, 20 * time.Second, ""},
		"a second under":         {29 * time.Second, http.StatusOK, 29 * time.Second, ""},
		"longer than the budget": {time.Hour, http.StatusServiceUnavailable, 30 * time.Second, `{"error":"request timeout"}`},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				srv := NewForTesting(":0", slowAnalytics{take: tc.take}, nil, "*", nil)
				l := &pipeListener{conns: make(chan net.Conn), closed: make(chan struct{})}
				served := make(chan error, 1)
				go func() { served <- srv.Serve(l) }()
				transport := &http.Transport{DialContext: l.dial}

				start := time.Now()
				resp, err := (&http.Client{Transport: transport}).Get("http://api/v1/analytics?metric=tokens&group_by=model")
				if err != nil {
					t.Fatal(err)
				}
				body, err := io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				if err != nil {
					t.Fatal(err)
				}
				if resp.StatusCode != tc.wantStatus {
					t.Errorf("status %d, want %d (body %q)", resp.StatusCode, tc.wantStatus, body)
				}
				if tc.wantBody != "" && string(body) != tc.wantBody {
					t.Errorf("body %q, want %q", body, tc.wantBody)
				}
				if took := time.Since(start); took != tc.wantAfter {
					t.Errorf("answered after %s, want %s", took, tc.wantAfter)
				}

				transport.CloseIdleConnections()
				_ = srv.Close()
				if err := <-served; !errors.Is(err, http.ErrServerClosed) {
					t.Errorf("Serve: %v", err)
				}
			})
		})
	}
}

// deafAnalytics never answers an analytics query and does not notice that
// the request ended, so the time limit's handler is the one that writes.
type deafAnalytics struct {
	store.Querier
	release chan struct{}
}

func (s deafAnalytics) QueryAnalytics(ctx context.Context, _ store.AnalyticsParams) (*store.AnalyticsResponse, error) {
	<-s.release
	return nil, ctx.Err()
}

// A request the client cancelled is counted as a 4xx, whether its handler
// noticed and wrote nothing or the time limit's handler answered for it.
// One that ran out of time is a 5xx, also when the client gave up on it
// in its last seconds.
func TestACancelledRequestCountsAs4xxAndATimeoutAs5xx(t *testing.T) {
	for name, tc := range map[string]struct {
		giveUp time.Duration // the client's own limit
		class  string
	}{
		"cancelled after a second":             {time.Second, "4xx"},
		"cancelled with six seconds left":      {24 * time.Second, "4xx"},
		"given up with three seconds left":     {27 * time.Second, "5xx"},
		"waited for until the server's answer": {time.Hour, "5xx"},
	} {
		for handler, newStore := range map[string]func(chan struct{}) store.Querier{
			"a handler that notices":      func(chan struct{}) store.Querier { return slowAnalytics{take: time.Hour} },
			"a handler that does not yet": func(release chan struct{}) store.Querier { return deafAnalytics{release: release} },
		} {
			t.Run(name+", "+handler, func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					durations := metrics.NewRequestDurations()
					release := make(chan struct{})
					srv := NewForTesting(":0", newStore(release), nil, "*", durations)
					l := &pipeListener{conns: make(chan net.Conn), closed: make(chan struct{})}
					served := make(chan error, 1)
					go func() { served <- srv.Serve(l) }()
					transport := &http.Transport{DialContext: l.dial}

					client := &http.Client{Transport: transport, Timeout: tc.giveUp}
					resp, err := client.Get("http://api/v1/analytics?metric=tokens&group_by=model")
					if err == nil {
						_ = resp.Body.Close()
					}
					synctest.Wait()
					for _, class := range []string{"2xx", "4xx", "5xx"} {
						want := uint64(0)
						if class == tc.class {
							want = 1
						}
						if got := durations.Count("/v1/analytics", http.MethodGet, class); got != want {
							t.Errorf("%d requests counted as %s, want %d", got, class, want)
						}
					}

					close(release)
					transport.CloseIdleConnections()
					_ = srv.Close()
					if err := <-served; !errors.Is(err, http.ErrServerClosed) {
						t.Errorf("Serve: %v", err)
					}
				})
			})
		}
	}
}
