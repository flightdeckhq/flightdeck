// Package server provides the HTTP server for the query API.
package server

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	apidocs "github.com/flightdeckhq/flightdeck/api/docs"
	"github.com/flightdeckhq/flightdeck/api/internal/auth"
	"github.com/flightdeckhq/flightdeck/api/internal/handlers"
	"github.com/flightdeckhq/flightdeck/api/internal/metrics"
	"github.com/flightdeckhq/flightdeck/api/internal/request"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
	"github.com/flightdeckhq/flightdeck/api/internal/ws"
	httpSwagger "github.com/swaggo/http-swagger/v2"
)

// publicPathPrefix is the path the query API is published at behind the
// edge proxy or Ingress (see withPublicPrefix).
const publicPathPrefix = "/api"

// ReadTimeout bounds a request's read (headers and body); the flightdeck
// binary applies it on its /api routes other than the WebSocket, to each
// request that has a body. The query API's request bodies are small JSON
// documents (policies, directives, tokens), so 15 seconds is a stall,
// not a slow upload.
const (
	ReadTimeout = 15 * time.Second
	// WriteTimeout intentionally omitted -- WebSocket connections are
	// long-lived and a global write timeout kills them after N seconds.
	// The WebSocket write pump sets a deadline for each message.
	// REST routes are protected by withRESTTimeout per-handler.
	serverIdleTimeout = 120 * time.Second
	restTimeout       = 30 * time.Second
)

// New creates the HTTP server with all routes registered.
//
// validator MUST be non-nil. The sensor-facing endpoints
// (POST /v1/directives/sync and POST /v1/directives/register) are
// mounted behind bearer-token auth via this validator.
// Passing nil panics on construction so a future refactor cannot
// silently disable authentication on those endpoints. Use
// NewForTesting if you need an unauthenticated server in tests.
//
// corsOrigin must be either "*" or a parseable absolute URL with a
// non-empty scheme and host. Anything else fails fast at startup
// rather than rendering a non-functional CORS surface in
// production.
//
// durations records the latency of every request the router serves,
// labelled by the pattern it matched; nil records nothing.
func New(addr string, s store.Querier, hub *ws.Hub, validator *auth.Validator, corsOrigin string, durations *metrics.RequestDurations) *http.Server {
	if validator == nil {
		panic("server: validator must not be nil. Pass auth.NewValidator() in production or use NewForTesting() in tests.")
	}
	if err := validateCORSOrigin(corsOrigin); err != nil {
		panic(fmt.Sprintf("server: %v", err))
	}
	return newServer(addr, s, hub, validator, corsOrigin, durations)
}

// validateCORSOrigin enforces the documented contract on
// FLIGHTDECK_CORS_ORIGIN: either the wildcard "*" or an absolute
// URL such as "https://app.example.com". An empty string, a
// hostname-only value, or a path-only value would be silently
// echoed by the browser as an invalid Access-Control-Allow-Origin
// and break CORS for every user agent.
func validateCORSOrigin(origin string) error {
	if origin == "" {
		return fmt.Errorf("CORS origin must not be empty (use \"*\" for any origin)")
	}
	if origin == "*" {
		return nil
	}
	u, err := url.Parse(origin)
	if err != nil {
		return fmt.Errorf("CORS origin %q is not a valid URL: %w", origin, err)
	}
	if u.Scheme == "" || u.Host == "" {
		return fmt.Errorf("CORS origin %q must include scheme and host (e.g. https://app.example.com)", origin)
	}
	return nil
}

// NewForTesting builds a server with sync/register endpoints mounted
// WITHOUT auth. Intended for tests that exercise handler wiring through
// the real ServeMux without needing a Postgres-backed token validator.
// Never call this from production code paths.
func NewForTesting(addr string, s store.Querier, hub *ws.Hub, corsOrigin string, durations *metrics.RequestDurations) *http.Server {
	return newServer(addr, s, hub, nil, corsOrigin, durations)
}

// newServer is the unexported builder shared by New and NewForTesting.
// validator may be nil; when nil the sync/register endpoints mount
// without auth (NewForTesting only -- New panics before reaching here).
func newServer(addr string, s store.Querier, hub *ws.Hub, validator *auth.Validator, corsOrigin string, durations *metrics.RequestDurations) *http.Server {
	mux := http.NewServeMux()

	// gate wraps REST handlers with the 30s timeout AND the
	// bearer-token auth middleware: every /v1 endpoint
	// must present a valid token. /health and /docs/ remain open so
	// container healthchecks and the Swagger UI still work without
	// credentials. The WebSocket /v1/stream is gated separately --
	// http.TimeoutHandler is incompatible with hijacking, but auth
	// must still apply; see below.
	gate := func(h http.Handler) http.Handler {
		if validator != nil {
			h = auth.Middleware(validator, h)
		}
		return withRESTTimeout(h)
	}

	// REST routes -- all require a valid bearer token.
	mux.Handle("GET /v1/fleet", gate(handlers.FleetHandler(s)))
	mux.Handle("GET /v1/agents", gate(handlers.AgentsListHandler(s)))
	// Per-agent activity summary.
	mux.Handle("GET /v1/agents/{agent_id}/summary",
		gate(handlers.AgentSummaryHandler(s)))
	mux.Handle("GET /v1/agents/summaries", gate(handlers.AgentSummariesHandler(s)))
	mux.Handle("GET /v1/agents/families", gate(handlers.AgentFamiliesHandler(s)))
	mux.Handle("GET /v1/sessions", gate(handlers.SessionsListHandler(s)))
	mux.Handle("GET /v1/sessions/", gate(handlers.SessionsHandler(s)))
	mux.Handle("GET /v1/sessions/{id}/turns", gate(handlers.SessionTurnsHandler(s)))
	mux.Handle("GET /v1/events/", gate(handlers.ContentHandler(s)))
	mux.Handle("GET /v1/policy", gate(handlers.EffectivePolicyHandler(s)))
	mux.Handle("GET /v1/policies", gate(handlers.PoliciesListHandler(s)))
	mux.Handle("POST /v1/policies", gate(handlers.PolicyCreateHandler(s)))
	mux.Handle("PUT /v1/policies/{id}", gate(handlers.PolicyUpdateHandler(s)))
	mux.Handle("DELETE /v1/policies/{id}", gate(handlers.PolicyDeleteHandler(s)))
	mux.Handle("GET /v1/pricing/models", gate(handlers.DegradeTargetsHandler(s)))
	mux.Handle("POST /v1/directives", gate(handlers.CreateDirectiveHandler(s)))

	mux.Handle("POST /v1/directives/sync", gate(handlers.SyncDirectivesHandler(s)))
	mux.Handle("POST /v1/directives/register", gate(handlers.RegisterDirectivesHandler(s)))

	mux.Handle("GET /v1/directives/custom", gate(handlers.GetCustomDirectivesHandler(s)))
	// The bulk-delete of custom directives is a dev/test-only helper
	// (it can wipe arbitrary custom_directives rows by name_prefix).
	// Mirror the tok_dev gate: mount it only when ENVIRONMENT=dev so a
	// production token cannot invoke it. In every other environment the
	// route is absent and a DELETE returns 404.
	if os.Getenv("ENVIRONMENT") == "dev" {
		mux.Handle("DELETE /v1/directives/custom", gate(handlers.DeleteCustomDirectivesHandler(s)))
	}
	mux.Handle("GET /v1/events", gate(handlers.EventsListHandler(s)))
	mux.Handle("GET /v1/analytics", gate(handlers.AnalyticsHandler(s)))
	mux.Handle("GET /v1/search", gate(handlers.SearchHandler(s)))

	// Token management. All four require a valid bearer token;
	// the delete/rename handlers additionally refuse the seed tok_dev
	// row with a 403. The POST response is the only place the
	// plaintext token is ever exposed.
	mux.Handle("GET /v1/access-tokens", gate(handlers.AccessTokensListHandler(s)))
	mux.Handle("POST /v1/access-tokens", gate(handlers.AccessTokenCreateHandler(s)))
	mux.Handle("DELETE /v1/access-tokens/{id}", gate(handlers.AccessTokenDeleteHandler(s)))
	mux.Handle("PATCH /v1/access-tokens/{id}", gate(handlers.AccessTokenRenameHandler(s)))

	// Operational endpoints. Single-tier auth: every authenticated
	// bearer token gets full access. Production deployers guard the
	// dashboard origin at the network boundary.
	mux.Handle("POST /v1/admin/reconcile-agents",
		gate(handlers.AdminReconcileAgentsHandler(s)))

	// MCP Protection Policy. All endpoints (read + mutation) require
	// a valid bearer token; no separate admin scope.
	mux.Handle("GET /v1/mcp-policies/global",
		gate(handlers.GetGlobalMCPPolicyHandler(s)))
	mux.Handle("GET /v1/mcp-policies/resolve",
		gate(handlers.ResolveMCPPolicyHandler(s)))
	mux.Handle("GET /v1/mcp-policies/templates",
		gate(handlers.ListMCPPolicyTemplatesHandler()))
	mux.Handle("GET /v1/mcp-policies/{flavor}",
		gate(handlers.GetMCPPolicyHandler(s)))
	mux.Handle("GET /v1/mcp-policies/{flavor}/audit-log",
		gate(handlers.ListMCPPolicyAuditLogHandler(s)))
	mux.Handle("GET /v1/mcp-policies/{flavor}/metrics",
		gate(handlers.GetMCPPolicyMetricsHandler(s)))
	mux.Handle("POST /v1/mcp-policies/{flavor}",
		gate(handlers.CreateMCPPolicyHandler(s)))
	mux.Handle("PUT /v1/mcp-policies/global",
		gate(handlers.UpdateGlobalMCPPolicyHandler(s)))
	mux.Handle("PUT /v1/mcp-policies/{flavor}",
		gate(handlers.UpdateMCPPolicyHandler(s)))
	mux.Handle("DELETE /v1/mcp-policies/{flavor}",
		gate(handlers.DeleteMCPPolicyHandler(s)))
	mux.Handle("POST /v1/mcp-policies/{flavor}/apply_template",
		gate(handlers.ApplyMCPPolicyTemplateHandler(s)))

	mux.Handle("GET /health", withRESTTimeout(handlers.HealthHandler()))

	// Swagger UI. The swag/v2 v2.0.0-rc5 + http-swagger v2.0.2
	// runtime combination this project pins has a broken dynamic
	// ``doc.json`` endpoint that returns 500 when the UI tries to
	// fetch its spec. We work around it by serving the static
	// ``swagger.json`` (embedded into the docs package via
	// ``go:embed``) at a stable path and pointing httpSwagger at it.
	// The Go-1.22 method-prefixed pattern ``GET /docs/swagger.json``
	// is more specific than ``GET /docs/`` so it wins precedence.
	mux.HandleFunc("GET /docs/swagger.json", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(apidocs.SwaggerJSON)
	})
	mux.Handle("GET /docs/", httpSwagger.Handler(
		httpSwagger.URL("/api/docs/swagger.json"),
	))

	// /v1/stream is intentionally NOT wrapped in withRESTTimeout --
	// WebSocket connections are long-lived and the timeout would kill
	// them after restTimeout. The WebSocket write pump sets a write
	// deadline for each message. Auth is handled inside the handler
	// because the upgrade handshake needs to accept the token via
	// either the Authorization header or a ?token= query parameter,
	// and the generic auth.Middleware only checks the header path.
	mux.Handle("GET /v1/stream", handlers.StreamHandler(hub, validator))

	return &http.Server{
		Addr: addr,
		// The latency middleware sits inside withPublicPrefix, which
		// hands the router a copy of the request: the router writes the
		// matched pattern to that copy, so the middleware must see the
		// same one. It sits inside withCORS, which answers preflights
		// without routing them, and outside withRecovery so a panic
		// counts as the 500 the recovery answers.
		Handler: withPublicPrefix(withCORS(metrics.Middleware(durations,
			withLogging(withRecovery(mux))), corsOrigin), publicPathPrefix),
		ReadTimeout: ReadTimeout,
		IdleTimeout: serverIdleTimeout,
	}
}

// statusClientClosedRequest is the status of a request the client
// cancelled: nginx's code for it, since HTTP defines none. Nobody is left
// to read it. It is what the latency histogram counts, as a 4xx.
const statusClientClosedRequest = 499

// withRESTTimeout wraps a handler in http.TimeoutHandler so any
// non-WebSocket REST endpoint has a maximum response time. This
// matters because the server-level WriteTimeout was removed to
// keep the WebSocket stream alive.
//
// TimeoutHandler answers 503 when the request's context ends, whoever
// ended it, and 200 for a handler that wrote nothing because the client
// had gone. A request the client cancelled gets
// statusClientClosedRequest instead of either. The time limit is set on
// the context here, where cancelledWriter can read it: TimeoutHandler sets
// its own, a moment later and so without effect, on a context it does not
// share.
func withRESTTimeout(h http.Handler) http.Handler {
	limited := http.TimeoutHandler(h, restTimeout, `{"error":"request timeout"}`)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), restTimeout)
		defer cancel()
		limited.ServeHTTP(&cancelledWriter{ResponseWriter: w, ctx: ctx}, r.WithContext(ctx))
	})
}

// cancelledWriter writes statusClientClosedRequest in place of any status
// once the client has cancelled the request ctx belongs to.
type cancelledWriter struct {
	http.ResponseWriter
	ctx context.Context
}

func (w *cancelledWriter) WriteHeader(code int) {
	if request.EndedByClient(w.ctx) {
		code = statusClientClosedRequest
	}
	w.ResponseWriter.WriteHeader(code)
}

func withRecovery(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer func() {
			if err := recover(); err != nil {
				slog.Error("panic recovered", "err", err, "path", r.URL.Path)
				http.Error(w, `{"error":"internal server error"}`, http.StatusInternalServerError)
			}
		}()
		next.ServeHTTP(w, r)
	})
}

func withLogging(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		next.ServeHTTP(w, r)
		slog.Debug("request", "method", r.Method, "path", r.URL.Path, "duration", time.Since(start))
	})
}

func withCORS(next http.Handler, origin string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Access-Control-Allow-Origin", origin)
		w.Header().Set("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
		w.Header().Set("Access-Control-Allow-Headers", "Content-Type, Authorization")
		// A browser hides every response header outside the CORS
		// safelist from a page on another origin unless it is listed
		// here; the dashboard reads how many runs a directive reached.
		w.Header().Set("Access-Control-Expose-Headers", handlers.DirectiveCountHeader)
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		next.ServeHTTP(w, r)
	})
}

// withPublicPrefix serves the routes registered on next both at their
// own paths and under prefix, the path the service is published at
// (/api/v1/fleet reaches the same handler as /v1/fleet). Every edge
// forwards the path unchanged: a Kubernetes Ingress because rewriting
// it is specific to each ingress controller, the compose nginx so that
// a redirect built from the request as received keeps the prefix. The
// service therefore strips the prefix itself.
//
// The prefix must be the whole first segment of the escaped path, so
// /apifoo and a prefix followed by an encoded slash are left alone and
// 404; an escaped spelling of the prefix itself is accepted, as nginx
// would. A redirect the mux answers for a prefixed request (a missing
// trailing slash, an unclean path) keeps the prefix in its Location so
// the client stays on this service.
func withPublicPrefix(next http.Handler, prefix string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rest, ok := stripPathPrefix(r.URL, prefix)
		if !ok {
			next.ServeHTTP(w, r)
			return
		}
		r2 := new(http.Request)
		*r2 = *r
		r2.URL = rest
		next.ServeHTTP(&prefixRedirectWriter{ResponseWriter: w, prefix: prefix}, r2)
	})
}

// stripPathPrefix returns a copy of u without prefix when prefix is the
// whole first segment of u's escaped path, keeping the rest's escaping
// (an encoded slash further down stays encoded).
func stripPathPrefix(u *url.URL, prefix string) (*url.URL, bool) {
	escaped := u.EscapedPath()
	if !strings.HasPrefix(escaped, "/") {
		return nil, false
	}
	first, restEscaped := escaped, "/"
	if i := strings.IndexByte(escaped[1:], '/'); i >= 0 {
		first, restEscaped = escaped[:i+1], escaped[i+1:]
	}
	if decoded, err := url.PathUnescape(first); err != nil || decoded != prefix {
		return nil, false
	}
	restPath, err := url.PathUnescape(restEscaped)
	if err != nil {
		return nil, false
	}
	out := *u
	out.Path, out.RawPath = restPath, ""
	if out.EscapedPath() != restEscaped {
		out.RawPath = restEscaped
	}
	return &out, true
}

// prefixRedirectWriter puts the public prefix back on the path-only
// Location of a redirect answered for a prefixed request.
type prefixRedirectWriter struct {
	http.ResponseWriter
	prefix string
}

func (w *prefixRedirectWriter) WriteHeader(code int) {
	if code >= 300 && code < 400 {
		h := w.Header()
		loc := h.Get("Location")
		// A Location that already starts with the prefix was built from
		// the request as sent (http-swagger reads RequestURI) and is
		// left alone: neither service has a route of its own under its
		// prefix, so it cannot be a bare path that needs one.
		alreadyPrefixed := loc == w.prefix || strings.HasPrefix(loc, w.prefix+"/")
		if strings.HasPrefix(loc, "/") && !strings.HasPrefix(loc, "//") && !alreadyPrefixed {
			h.Set("Location", w.prefix+loc)
		}
	}
	w.ResponseWriter.WriteHeader(code)
}

// Unwrap lets http.ResponseController reach the underlying writer.
func (w *prefixRedirectWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

// Flush passes through to the underlying writer when it can flush.
func (w *prefixRedirectWriter) Flush() {
	if f, ok := w.ResponseWriter.(http.Flusher); ok {
		f.Flush()
	}
}

// Hijack passes through to the underlying writer, which the WebSocket
// upgrade needs.
func (w *prefixRedirectWriter) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	h, ok := w.ResponseWriter.(http.Hijacker)
	if !ok {
		return nil, nil, errors.New("response writer does not support hijacking")
	}
	return h.Hijack()
}
