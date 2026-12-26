package router

import (
	"context"
	"io"
	"net"
	"net/http"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	apiapp "github.com/flightdeckhq/flightdeck/api/app"
)

// pipeListener accepts in-memory connections, so that inside a synctest
// bubble a server's real deadlines pass in fake time.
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

// apiRequestTimeout is the query API's own limit on a REST request.
const apiRequestTimeout = 30 * time.Second

// With the read deadline the binary gives /api, a request may take all
// the time the query API allows it, with or without a body: the deadline
// bounds reading the request, and does not cancel it once it is read,
// which the client would see as a 503 with no body.
func TestAPI_ReadDeadlineLeavesARequestItsWholeBudget(t *testing.T) {
	for name, tc := range map[string]struct {
		method     string
		take       time.Duration
		wantStatus int
		wantBody   string
	}{
		"twenty seconds":              {http.MethodGet, 20 * time.Second, http.StatusOK, "done"},
		"twenty seconds, with a body": {http.MethodPost, 20 * time.Second, http.StatusOK, "done"},
		"longer than the budget":      {http.MethodGet, time.Hour, http.StatusServiceUnavailable, "request timeout"},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				slow := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					select {
					case <-time.After(tc.take):
						_, _ = io.WriteString(w, "done")
					case <-r.Context().Done():
					}
				})
				h := New(Config{
					API:            http.TimeoutHandler(slow, apiRequestTimeout, "request timeout"),
					Ingest:         http.NotFoundHandler(),
					UI:             testUI(),
					APIReadTimeout: apiapp.ReadTimeout,
				})
				srv := &http.Server{Handler: h}
				l := &pipeListener{conns: make(chan net.Conn), closed: make(chan struct{})}
				served := make(chan error, 1)
				go func() { served <- srv.Serve(l) }()
				transport := &http.Transport{DialContext: l.dial}

				var sent io.Reader
				if tc.method == http.MethodPost {
					sent = strings.NewReader(`{"flavor":"x"}`)
				}
				req, err := http.NewRequest(tc.method, "http://127.0.0.1/api/v1/analytics", sent)
				if err != nil {
					t.Fatal(err)
				}
				resp, err := (&http.Client{Transport: transport}).Do(req)
				if err != nil {
					t.Fatal(err)
				}
				body, _ := io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				if resp.StatusCode != tc.wantStatus || string(body) != tc.wantBody {
					t.Errorf("%d %q, want %d %q", resp.StatusCode, body, tc.wantStatus, tc.wantBody)
				}

				transport.CloseIdleConnections()
				_ = srv.Close()
				<-served
			})
		})
	}
}
