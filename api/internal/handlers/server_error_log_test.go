package handlers

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"go/ast"
	"go/parser"
	"go/token"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/auth"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
	"github.com/flightdeckhq/flightdeck/api/internal/ws"
	"github.com/flightdeckhq/flightdeck/storage"
)

// errStoreDown is the failure the store of these tests answers with.
var errStoreDown = errors.New("malformed JSON (1)")

// failingStore fails the one method it names and answers the others with
// the least a handler needs to go on.
type failingStore struct {
	store.Querier
	method string
}

func (f failingStore) err(method string) error {
	if method == f.method {
		return errStoreDown
	}
	return nil
}

func (f failingStore) GetAgentFleet(context.Context, int, int, string) ([]store.AgentSummary, int, error) {
	return nil, 0, f.err("GetAgentFleet")
}

func (f failingStore) GetContextFacets(context.Context) (map[string][]store.ContextFacetValue, error) {
	return nil, f.err("GetContextFacets")
}

func (f failingStore) ListAgents(context.Context, store.AgentListParams) (*store.AgentListResponse, error) {
	return nil, f.err("ListAgents")
}

func (f failingStore) ListAgentFamilies(context.Context, store.AgentFamiliesParams) (*store.AgentFamiliesResponse, error) {
	return nil, f.err("ListAgentFamilies")
}

func (f failingStore) GetAgentByID(context.Context, string) (*store.AgentSummary, error) {
	return &store.AgentSummary{}, f.err("GetAgentByID")
}

func (f failingStore) AgentSummary(context.Context, store.AgentSummaryParams) (*store.AgentSummaryResponse, error) {
	return nil, f.err("AgentSummary")
}

func (f failingStore) AgentSummaries(context.Context, []string, string, string) (*store.AgentSummariesResponse, error) {
	return nil, f.err("AgentSummaries")
}

func (f failingStore) GetSessions(context.Context, store.SessionsParams) (*store.SessionsResponse, error) {
	return nil, f.err("GetSessions")
}

func (f failingStore) GetSession(context.Context, string) (*store.Session, error) {
	return &store.Session{}, f.err("GetSession")
}

func (f failingStore) GetSessionEvents(context.Context, string, int) ([]store.Event, error) {
	return nil, f.err("GetSessionEvents")
}

func (f failingStore) GetSessionAttachments(context.Context, string) ([]time.Time, error) {
	return nil, f.err("GetSessionAttachments")
}

func (f failingStore) GetSessionTurns(context.Context, store.TurnsParams) (*store.SessionTurns, error) {
	return nil, f.err("GetSessionTurns")
}

func (f failingStore) GetEvents(context.Context, store.EventsParams) (*store.EventsResponse, error) {
	return nil, f.err("GetEvents")
}

func (f failingStore) GetEventFacets(context.Context, store.EventsParams) (*store.EventFacets, error) {
	return nil, f.err("GetEventFacets")
}

func (f failingStore) GetEventContent(context.Context, string) (*store.EventContent, error) {
	return nil, f.err("GetEventContent")
}

func (f failingStore) Search(context.Context, string) (*store.SearchResults, error) {
	return nil, f.err("Search")
}

func (f failingStore) QueryAnalytics(context.Context, store.AnalyticsParams) (*store.AnalyticsResponse, error) {
	return nil, f.err("QueryAnalytics")
}

func (f failingStore) GetEffectivePolicy(context.Context, string, string) (*store.Policy, error) {
	return nil, f.err("GetEffectivePolicy")
}

func (f failingStore) GetPolicies(context.Context) ([]store.Policy, error) {
	return nil, f.err("GetPolicies")
}

func (f failingStore) GetPolicyByID(context.Context, string) (*store.Policy, error) {
	return &store.Policy{}, f.err("GetPolicyByID")
}

func (f failingStore) UpsertPolicy(context.Context, store.Policy) (*store.Policy, error) {
	return nil, f.err("UpsertPolicy")
}

func (f failingStore) UpdatePolicy(context.Context, string, store.Policy) (*store.Policy, error) {
	return nil, f.err("UpdatePolicy")
}

func (f failingStore) DeletePolicy(context.Context, string) error { return f.err("DeletePolicy") }

func (f failingStore) DegradeTargets(context.Context) ([]store.PricedModel, error) {
	return nil, f.err("DegradeTargets")
}

func (f failingStore) IsDegradeTarget(context.Context, string) (bool, error) {
	return true, f.err("IsDegradeTarget")
}

func (f failingStore) CreateDirective(context.Context, store.Directive) (*store.Directive, error) {
	return nil, f.err("CreateDirective")
}

func (f failingStore) CreateDirectives(context.Context, store.Directive, []string) ([]store.Directive, error) {
	return nil, f.err("CreateDirectives")
}

func (f failingStore) GetDirectiveTargetsForAgent(context.Context, store.AgentDirectiveTargetQuery) ([]string, error) {
	return []string{anID}, f.err("GetDirectiveTargetsForAgent")
}

func (f failingStore) GetActiveSessionIDsByFlavor(context.Context, string) ([]string, error) {
	return []string{anID}, f.err("GetActiveSessionIDsByFlavor")
}

func (f failingStore) SyncDirectives(context.Context, string, []string) ([]string, error) {
	return nil, f.err("SyncDirectives")
}

func (f failingStore) RegisterDirectives(context.Context, []store.CustomDirective) error {
	return f.err("RegisterDirectives")
}

func (f failingStore) GetCustomDirectives(context.Context, string) ([]store.CustomDirective, error) {
	return nil, f.err("GetCustomDirectives")
}

func (f failingStore) CustomDirectiveExists(context.Context, string, string) (bool, error) {
	return true, f.err("CustomDirectiveExists")
}

func (f failingStore) DeleteCustomDirectivesByNamePrefix(context.Context, string) (int64, error) {
	return 0, f.err("DeleteCustomDirectivesByNamePrefix")
}

func (f failingStore) ListAccessTokens(context.Context) ([]store.AccessTokenRow, error) {
	return nil, f.err("ListAccessTokens")
}

func (f failingStore) CreateAccessToken(context.Context, string) (*store.CreatedAccessTokenResponse, error) {
	return nil, f.err("CreateAccessToken")
}

func (f failingStore) DeleteAccessToken(context.Context, string) error {
	return f.err("DeleteAccessToken")
}

func (f failingStore) RenameAccessToken(context.Context, string, string) (*store.AccessTokenRow, error) {
	return nil, f.err("RenameAccessToken")
}

func (f failingStore) ReconcileAgents(context.Context, time.Duration) (*store.ReconcileResult, error) {
	return nil, f.err("ReconcileAgents")
}

func (f failingStore) GetGlobalMCPPolicy(context.Context) (*store.MCPPolicy, error) {
	return &store.MCPPolicy{}, f.err("GetGlobalMCPPolicy")
}

func (f failingStore) GetMCPPolicy(context.Context, string) (*store.MCPPolicy, error) {
	return &store.MCPPolicy{}, f.err("GetMCPPolicy")
}

func (f failingStore) CreateMCPPolicy(context.Context, string, store.MCPPolicyMutation, []store.MCPPolicyEntry, *string) (*store.MCPPolicy, error) {
	return nil, f.err("CreateMCPPolicy")
}

func (f failingStore) UpdateMCPPolicy(context.Context, string, string, store.MCPPolicyMutation, []store.MCPPolicyEntry, *string, map[string]any) (*store.MCPPolicy, error) {
	return nil, f.err("UpdateMCPPolicy")
}

func (f failingStore) DeleteMCPPolicy(context.Context, string, *string) error {
	return f.err("DeleteMCPPolicy")
}

func (f failingStore) ResolveMCPPolicy(context.Context, string, string, string) (*store.MCPPolicyResolveResult, error) {
	return nil, f.err("ResolveMCPPolicy")
}

func (f failingStore) ListMCPPolicyAuditLog(context.Context, string, string, string, *time.Time, *time.Time, int, int) ([]store.MCPPolicyAuditLog, error) {
	return nil, f.err("ListMCPPolicyAuditLog")
}

func (f failingStore) GetMCPPolicyMetrics(context.Context, string, string, string) (*store.MCPPolicyMetrics, error) {
	return nil, f.err("GetMCPPolicyMetrics")
}

// anID is a UUID for the requests that need one.
const anID = "11111111-1111-4111-8111-111111111111"

const (
	aPolicy    = `{"scope":"flavor","scope_value":"f","degrade_to":"m"}`
	anMCPState = `{"block_on_uncertainty":false,"entries":[]}`
	aGlobal    = `{"mode":"allowlist","block_on_uncertainty":false,"entries":[]}`
	aSync      = `{"flavor":"f","directives":[{"name":"n","fingerprint":"p"}]}`
	byFlavor   = `{"action":"shutdown_flavor","flavor":"f"}`
	custom     = `{"action":"custom","session_id":"` + anID + `","directive_name":"n","fingerprint":"p"}`
)

// failingCalls are the places where a handler logs that a call to the store
// failed: the request that reaches the place, the call that fails there and
// the message it logs. A failure logged as a warning leaves the answer
// whole but for the part that is missing.
var failingCalls = []struct {
	pattern, target, body string
	handler               func(store.Querier) http.HandlerFunc
	method, message       string
	warning               bool
}{
	{"GET /v1/fleet", "/v1/fleet", "", FleetHandler, "GetAgentFleet", "get fleet error", false},
	{"GET /v1/fleet", "/v1/fleet", "", FleetHandler, "GetContextFacets", "get context facets error", true},
	{"GET /v1/agents", "/v1/agents", "", AgentsListHandler, "ListAgents", "list agents error", false},
	{"GET /v1/agents/families", "/v1/agents/families", "", AgentFamiliesHandler, "ListAgentFamilies", "list agent families error", false},
	{"GET /v1/agents/{id}/summary", "/v1/agents/" + anID + "/summary", "", AgentSummaryHandler, "GetAgentByID", "agent summary lookup error", false},
	{"GET /v1/agents/{id}/summary", "/v1/agents/" + anID + "/summary", "", AgentSummaryHandler, "AgentSummary", "agent summary query error", false},
	{"GET /v1/agents/summaries", "/v1/agents/summaries?agent_id=" + anID, "", AgentSummariesHandler, "AgentSummaries", "agent summaries query error", false},
	{"GET /v1/sessions", "/v1/sessions", "", SessionsListHandler, "GetSessions", "list sessions error", false},
	{"GET /v1/sessions/", "/v1/sessions/" + anID, "", SessionsHandler, "GetSession", "get session error", false},
	{"GET /v1/sessions/", "/v1/sessions/" + anID, "", SessionsHandler, "GetSessionEvents", "get session events error", false},
	{"GET /v1/sessions/", "/v1/sessions/" + anID, "", SessionsHandler, "GetSessionAttachments", "get session attachments error", true},
	{"GET /v1/sessions/{id}/turns", "/v1/sessions/" + anID + "/turns", "", SessionTurnsHandler, "GetSessionTurns", "get session turns error", false},
	{"GET /v1/events", "/v1/events?from=2026-01-01T00:00:00Z", "", EventsListHandler, "GetEvents", "list events error", false},
	{"GET /v1/events", "/v1/events?from=2026-01-01T00:00:00Z&facets=true", "", EventsListHandler, "GetEventFacets", "event facets error", false},
	{"GET /v1/events/", "/v1/events/" + anID + "/content", "", ContentHandler, "GetEventContent", "get event content error", false},
	{"GET /v1/search", "/v1/search?q=x", "", SearchHandler, "Search", "search error", false},
	{"GET /v1/analytics", "/v1/analytics", "", AnalyticsHandler, "QueryAnalytics", "analytics query error", false},
	{"GET /v1/policy", "/v1/policy", "", EffectivePolicyHandler, "GetEffectivePolicy", "get effective policy error", false},
	{"GET /v1/policies", "/v1/policies", "", PoliciesListHandler, "GetPolicies", "list policies error", false},
	{"POST /v1/policies", "/v1/policies", aPolicy, PolicyCreateHandler, "IsDegradeTarget", "degrade target check error", false},
	{"POST /v1/policies", "/v1/policies", aPolicy, PolicyCreateHandler, "UpsertPolicy", "create policy error", false},
	{"PUT /v1/policies/{id}", "/v1/policies/" + anID, aPolicy, PolicyUpdateHandler, "GetPolicyByID", "get policy error", false},
	{"PUT /v1/policies/{id}", "/v1/policies/" + anID, aPolicy, PolicyUpdateHandler, "UpdatePolicy", "update policy error", false},
	{"DELETE /v1/policies/{id}", "/v1/policies/" + anID, "", PolicyDeleteHandler, "DeletePolicy", "delete policy error", false},
	{"GET /v1/pricing/models", "/v1/pricing/models", "", DegradeTargetsHandler, "DegradeTargets", "list degrade targets error", false},
	{"POST /v1/directives", "/v1/directives", custom, CreateDirectiveHandler, "CustomDirectiveExists", "custom directive exists check error", false},
	{"POST /v1/directives", "/v1/directives", custom, CreateDirectiveHandler, "CreateDirective", "create directive error", false},
	{"POST /v1/directives", "/v1/directives", `{"action":"shutdown","agent_id":"` + anID + `"}`, CreateDirectiveHandler, "GetDirectiveTargetsForAgent", "get agent directive targets error", false},
	{"POST /v1/directives", "/v1/directives", byFlavor, CreateDirectiveHandler, "GetActiveSessionIDsByFlavor", "get active sessions error", false},
	{"POST /v1/directives", "/v1/directives", byFlavor, CreateDirectiveHandler, "CreateDirectives", "create directives error", false},
	{"POST /v1/directives/sync", "/v1/directives/sync", aSync, SyncDirectivesHandler, "SyncDirectives", "sync directives error", false},
	{"POST /v1/directives/register", "/v1/directives/register", aSync, RegisterDirectivesHandler, "RegisterDirectives", "register directives error", false},
	{"GET /v1/directives/custom", "/v1/directives/custom", "", GetCustomDirectivesHandler, "GetCustomDirectives", "get custom directives error", false},
	{"DELETE /v1/directives/custom", "/v1/directives/custom?name_prefix=x", "", DeleteCustomDirectivesHandler, "DeleteCustomDirectivesByNamePrefix", "delete custom directives error", false},
	{"GET /v1/access-tokens", "/v1/access-tokens", "", AccessTokensListHandler, "ListAccessTokens", "list tokens error", false},
	{"POST /v1/access-tokens", "/v1/access-tokens", `{"name":"n"}`, AccessTokenCreateHandler, "CreateAccessToken", "create token error", false},
	{"DELETE /v1/access-tokens/{id}", "/v1/access-tokens/" + anID, "", AccessTokenDeleteHandler, "DeleteAccessToken", "delete token error", false},
	{"PATCH /v1/access-tokens/{id}", "/v1/access-tokens/" + anID, `{"name":"n"}`, AccessTokenRenameHandler, "RenameAccessToken", "rename token error", false},
	{"POST /v1/admin/reconcile-agents", "/v1/admin/reconcile-agents", "", AdminReconcileAgentsHandler, "ReconcileAgents", "reconcile agents fatal", false},
	{"GET /v1/mcp-policies/global", "/v1/mcp-policies/global", "", GetGlobalMCPPolicyHandler, "GetGlobalMCPPolicy", "get global mcp policy", false},
	{"PUT /v1/mcp-policies/global", "/v1/mcp-policies/global", aGlobal, UpdateGlobalMCPPolicyHandler, "GetGlobalMCPPolicy", "read global mcp policy for an update", false},
	{"PUT /v1/mcp-policies/global", "/v1/mcp-policies/global", aGlobal, UpdateGlobalMCPPolicyHandler, "UpdateMCPPolicy", "update global mcp policy", false},
	{"GET /v1/mcp-policies/{flavor}", "/v1/mcp-policies/f", "", GetMCPPolicyHandler, "GetMCPPolicy", "get mcp policy", false},
	{"POST /v1/mcp-policies/{flavor}", "/v1/mcp-policies/f", anMCPState, CreateMCPPolicyHandler, "CreateMCPPolicy", "create mcp policy", false},
	{"PUT /v1/mcp-policies/{flavor}", "/v1/mcp-policies/f", anMCPState, UpdateMCPPolicyHandler, "GetMCPPolicy", "read mcp policy for an update", false},
	{"PUT /v1/mcp-policies/{flavor}", "/v1/mcp-policies/f", anMCPState, UpdateMCPPolicyHandler, "UpdateMCPPolicy", "update mcp policy", false},
	{"DELETE /v1/mcp-policies/{flavor}", "/v1/mcp-policies/f", "", DeleteMCPPolicyHandler, "DeleteMCPPolicy", "delete mcp policy", false},
	{"GET /v1/mcp-policies/resolve", "/v1/mcp-policies/resolve?server_url=https://h.example/mcp", "", ResolveMCPPolicyHandler, "ResolveMCPPolicy", "resolve mcp policy", false},
	{"GET /v1/mcp-policies/{flavor}/audit-log", "/v1/mcp-policies/f/audit-log", "", ListMCPPolicyAuditLogHandler, "ListMCPPolicyAuditLog", "list mcp policy audit log", false},
	{"GET /v1/mcp-policies/{flavor}/metrics", "/v1/mcp-policies/f/metrics", "", GetMCPPolicyMetricsHandler, "GetMCPPolicyMetrics", "mcp policy metrics", false},
	{"POST /v1/mcp-policies/{flavor}/apply_template", "/v1/mcp-policies/f/apply_template", `{"template":"strict-baseline"}`, ApplyMCPPolicyTemplateHandler, "UpdateMCPPolicy", "apply template", false},
}

// logBuffer is a buffer that a goroutine of the code under test, such as
// the hub's, may still write to while the test reads it.
type logBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *logBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *logBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// captureLogs runs do and returns everything it logged, debug lines
// included.
func captureLogs(do func()) string {
	var logs logBuffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(previous)
	do()
	return logs.String()
}

// serveFailing sends the request of failingCalls[i] under ctx and returns
// its answer and what it logged.
func serveFailing(ctx context.Context, i int) (*httptest.ResponseRecorder, string) {
	tc := failingCalls[i]
	mux := http.NewServeMux()
	mux.HandleFunc(tc.pattern, tc.handler(failingStore{method: tc.method}))
	method, _, _ := strings.Cut(tc.pattern, " ")
	rec := httptest.NewRecorder()
	logs := captureLogs(func() {
		mux.ServeHTTP(rec, httptest.NewRequestWithContext(ctx, method, tc.target, strings.NewReader(tc.body)))
	})
	return rec, logs
}

// A request the store fails is answered with the generic message and logs
// the cause. One that ran out of time is such a failure, whether its
// deadline passed or the client gave up a moment before it, as the
// dashboard does.
func TestHandlers_LogTheCauseOfAFailure(t *testing.T) {
	expired, cancel := context.WithDeadline(t.Context(), time.Unix(0, 0))
	defer cancel()
	givenUp, giveUp := context.WithTimeout(t.Context(), time.Second)
	giveUp()
	for i, tc := range failingCalls {
		for state, ctx := range map[string]context.Context{
			"in time": t.Context(), "timed out": expired, "given up at the time limit": givenUp,
		} {
			t.Run(tc.message+" "+state, func(t *testing.T) {
				rec, logs := serveFailing(ctx, i)
				status, level := http.StatusInternalServerError, "level=ERROR"
				if tc.warning {
					status, level = http.StatusOK, "level=WARN"
				}
				if rec.Code != status {
					t.Fatalf("status = %d, want %d (%s)", rec.Code, status, rec.Body)
				}
				if strings.Contains(rec.Body.String(), errStoreDown.Error()) {
					t.Errorf("the response names the cause: %s", rec.Body)
				}
				if !strings.Contains(logs, level) || !strings.Contains(logs, tc.message) || !strings.Contains(logs, errStoreDown.Error()) {
					t.Errorf("want %s, %q and the cause in the log, got %q", level, tc.message, logs)
				}
			})
		}
	}
}

// A request the client cancelled logs no error and no warning, whatever
// the store says of the call it cut short, and gets no answer. The debug
// line keeps the cause. The request has the REST timeout's 30 seconds left.
func TestHandlers_ACancelledRequestIsNoError(t *testing.T) {
	cancelled, cancel := context.WithTimeout(t.Context(), 30*time.Second)
	cancel()
	for i, tc := range failingCalls {
		t.Run(tc.message, func(t *testing.T) {
			rec, logs := serveFailing(cancelled, i)
			if strings.Contains(logs, "level=ERROR") || strings.Contains(logs, "level=WARN") {
				t.Errorf("a cancelled request logged a failure: %q", logs)
			}
			if !strings.Contains(logs, "level=DEBUG") || !strings.Contains(logs, errStoreDown.Error()) {
				t.Errorf("the debug line lacks the cause: %q", logs)
			}
			if rec.Body.Len() != 0 {
				t.Errorf("a cancelled request was answered: %s", rec.Body)
			}
		})
	}
}

// goneWriter is a connection the client closes while it is being upgraded.
type goneWriter struct {
	*httptest.ResponseRecorder
	close func()
}

func (w goneWriter) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	w.close()
	return nil, nil, errStoreDown
}

// The stream logs a failed token lookup, a hub that is not listening and a
// failed upgrade, and none of them when it was the client that left.
func TestStreamHandler_ACancelledRequestIsNoError(t *testing.T) {
	listening := ws.NewHub(nil)
	go listening.Run(t.Context())
	go listening.ListenNotify(t.Context(), storage.NewInProcessBus())
	for _, tc := range []struct {
		name, message, level string
		hub                  *ws.Hub
		validator            *auth.Validator
		atUpgrade            bool // the request ends during the upgrade, not before it
	}{
		{"token lookup", "stream auth error", "level=ERROR", listening, auth.NewValidator(nil), false},
		{"hub not listening", "stream refused", "level=WARN", ws.NewHub(nil), nil, false},
		{"upgrade", "websocket upgrade error", "level=ERROR", listening, nil, true},
	} {
		serve := func(ctx context.Context, end func()) (*httptest.ResponseRecorder, string) {
			r := httptest.NewRequestWithContext(ctx, http.MethodGet, "/v1/stream", nil)
			for name, value := range map[string]string{
				"Authorization": "Bearer ftd_00000000000000000000000000000000",
				"Connection":    "Upgrade", "Upgrade": "websocket",
				"Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
			} {
				r.Header.Set(name, value)
			}
			rec := httptest.NewRecorder()
			if !tc.atUpgrade {
				end()
				end = func() {}
			}
			return rec, captureLogs(func() { StreamHandler(tc.hub, tc.validator)(goneWriter{rec, end}, r) })
		}
		t.Run(tc.name+" fails", func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			if tc.hub != listening {
				// The wait for the hub ends at once and is a failure.
				ctx, cancel = context.WithDeadline(t.Context(), time.Unix(0, 0))
				defer cancel()
			}
			if _, logs := serve(ctx, func() {}); !strings.Contains(logs, tc.level) || !strings.Contains(logs, tc.message) {
				t.Errorf("want %s and %q in the log, got %q", tc.level, tc.message, logs)
			}
		})
		t.Run(tc.name+" cancelled", func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			rec, logs := serve(ctx, cancel)
			if strings.Contains(logs, "level=ERROR") || strings.Contains(logs, "level=WARN") {
				t.Errorf("a cancelled request logged a failure: %q", logs)
			}
			if !strings.Contains(logs, "level=DEBUG") {
				t.Errorf("no debug line for the cancelled request: %q", logs)
			}
			if !tc.atUpgrade && rec.Body.Len() != 0 {
				t.Errorf("a cancelled request was answered: %s", rec.Body)
			}
		})
	}
}

// ownFaults are the errors logged for a fault that no request can cause or
// cut short: a file or a value of the binary's own, a row that is missing.
var ownFaults = map[string]bool{
	"read template": true, "parse template yaml": true, "marshal custom directive payload error": true,
	"global mcp policy missing": true, "create directives wrote no rows": true,
}

// Every place in this package that answers 500 logs an error first, in
// the same block or switch case, so a new handler cannot leave the cause
// out. Every error it logs is preceded there by the question whether the
// client cancelled the request, and is one of the calls the tests above
// make, so a new handler cannot leave those out either, whichever way it
// logs the error (see logsAnError).
func TestEvery500IsLoggedAndEveryErrorAsksForACancelledRequest(t *testing.T) {
	tested := map[string]bool{"stream auth error": true, "websocket upgrade error": true}
	for _, tc := range failingCalls {
		tested[tc.message] = true
	}
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	fset := token.NewFileSet()
	answers, errorLines := 0, 0
	scanned := map[*ast.CallExpr]bool{} // the calls that log an error, read in their block
	for _, file := range files {
		if strings.HasSuffix(file, "_test.go") {
			continue
		}
		parsed, err := parser.ParseFile(fset, file, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		ast.Inspect(parsed, func(n ast.Node) bool {
			var stmts []ast.Stmt
			switch n := n.(type) {
			case *ast.BlockStmt:
				stmts = n.List
			case *ast.CaseClause:
				stmts = n.Body
			case *ast.CallExpr:
				if logsAnError(n) && !scanned[n] {
					t.Errorf("%s logs an error in a place this scan does not read: make the call a statement of its own", fset.Position(n.Pos()))
				}
			}
			logged, asked := false, false
			for _, stmt := range stmts {
				if question, ok := stmt.(*ast.IfStmt); ok {
					if call, ok := question.Cond.(*ast.CallExpr); ok && isSelector(call.Fun, "request", "Cancelled") {
						asked = true
					}
					continue
				}
				expr, ok := stmt.(*ast.ExprStmt)
				if !ok {
					continue
				}
				call, ok := expr.X.(*ast.CallExpr)
				if !ok {
					continue
				}
				if logsAnError(call) {
					logged, scanned[call] = true, true
					errorLines++
					message := loggedMessage(call)
					if !asked && !ownFaults[message] {
						t.Errorf("%s logs an error without request.Cancelled before it", fset.Position(call.Pos()))
					}
					if !tested[message] && !ownFaults[message] {
						t.Errorf("%s logs %q, which failingCalls does not reach", fset.Position(call.Pos()), message)
					}
				}
				for _, arg := range call.Args {
					if !isSelector(arg, "http", "StatusInternalServerError") {
						continue
					}
					answers++
					if !logged {
						t.Errorf("%s answers 500 without logging an error before it", fset.Position(call.Pos()))
					}
				}
			}
			return true
		})
	}
	if answers == 0 || errorLines == 0 {
		t.Fatal("found no 500 answer or no logged error: the scan no longer matches how handlers write one")
	}
}

// logsAnError reports whether call logs at error level: Error or
// ErrorContext of slog or of a logger value, or Log or LogAttrs given
// slog.LevelError. An error's own Error method takes no argument, and
// http.Error writes an answer.
func logsAnError(call *ast.CallExpr) bool {
	sel, ok := call.Fun.(*ast.SelectorExpr)
	if !ok || len(call.Args) == 0 {
		return false
	}
	switch sel.Sel.Name {
	case "Error", "ErrorContext":
		return !isSelector(sel, "http", "Error")
	case "Log", "LogAttrs":
		return slices.ContainsFunc(call.Args, func(arg ast.Expr) bool { return isSelector(arg, "slog", "LevelError") })
	}
	return false
}

// loggedMessage is the message of a call that logs, its first argument
// that is a string literal, or "" when it has none.
func loggedMessage(call *ast.CallExpr) string {
	for _, arg := range call.Args {
		if lit, ok := arg.(*ast.BasicLit); ok && lit.Kind == token.STRING {
			return strings.Trim(lit.Value, "\"`")
		}
	}
	return ""
}

// isSelector reports whether e is pkg.name.
func isSelector(e ast.Expr, pkg, name string) bool {
	sel, ok := e.(*ast.SelectorExpr)
	if !ok || sel.Sel.Name != name {
		return false
	}
	id, ok := sel.X.(*ast.Ident)
	return ok && id.Name == pkg
}
