package handlers

import (
	"bytes"
	"context"
	"errors"
	"go/ast"
	"go/parser"
	"go/token"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

// errStoreDown is the failure the store of these tests answers with.
var errStoreDown = errors.New("malformed JSON (1)")

type failingStore struct{ store.Querier }

func (failingStore) GetSessions(context.Context, store.SessionsParams) (*store.SessionsResponse, error) {
	return nil, errStoreDown
}

func (failingStore) GetEvents(context.Context, store.EventsParams) (*store.EventsResponse, error) {
	return nil, errStoreDown
}

func (failingStore) GetEventFacets(context.Context, store.EventsParams) (*store.EventFacets, error) {
	return nil, errStoreDown
}

func (failingStore) Search(context.Context, string) (*store.SearchResults, error) {
	return nil, errStoreDown
}

// failingReads are the reads the dashboard cancels when a search text or a
// filter changes, each on a store that fails it.
var failingReads = []struct {
	name, target string
	handler      http.HandlerFunc
}{
	{"sessions", "/v1/sessions", SessionsListHandler(failingStore{})},
	{"events", "/v1/events?from=2026-01-01T00:00:00Z", EventsListHandler(failingStore{})},
	{"event facets", "/v1/events?from=2026-01-01T00:00:00Z&facets=true", EventsListHandler(failingStore{})},
	{"search", "/v1/search?q=x", SearchHandler(failingStore{})},
}

// serveRead sends handler a request for target under ctx and returns its
// answer and everything it logged, debug lines included.
func serveRead(ctx context.Context, t *testing.T, handler http.Handler, target string) (*httptest.ResponseRecorder, string) {
	t.Helper()
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(previous)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequestWithContext(ctx, http.MethodGet, target, nil))
	return rec, logs.String()
}

// A list request the store fails is answered with the generic message
// and logs the cause. One that ran out of time is such a failure, whether
// its deadline passed or the client gave up a moment before it, as the
// dashboard does.
func TestListHandlers_LogTheCauseOfA500(t *testing.T) {
	expired, cancel := context.WithDeadline(t.Context(), time.Unix(0, 0))
	defer cancel()
	givenUp, giveUp := context.WithTimeout(t.Context(), time.Second)
	giveUp()
	for _, tc := range failingReads {
		for state, ctx := range map[string]context.Context{
			"in time": t.Context(), "timed out": expired, "given up at the time limit": givenUp,
		} {
			t.Run(tc.name+" "+state, func(t *testing.T) {
				rec, logs := serveRead(ctx, t, tc.handler, tc.target)
				if rec.Code != http.StatusInternalServerError {
					t.Fatalf("status = %d, want 500 (%s)", rec.Code, rec.Body)
				}
				if strings.Contains(rec.Body.String(), errStoreDown.Error()) {
					t.Errorf("the response names the cause: %s", rec.Body)
				}
				if !strings.Contains(logs, "level=ERROR") || !strings.Contains(logs, errStoreDown.Error()) {
					t.Errorf("the log lacks the cause: %q", logs)
				}
			})
		}
	}
}

// A list request the client cancelled logs no error, whatever the store
// says of the query it cut short, and gets no answer. The debug line
// keeps the cause. The request has the REST timeout's 30 seconds left.
func TestListHandlers_ACancelledRequestIsNoError(t *testing.T) {
	cancelled, cancel := context.WithTimeout(t.Context(), 30*time.Second)
	cancel()
	for _, tc := range failingReads {
		t.Run(tc.name, func(t *testing.T) {
			rec, logs := serveRead(cancelled, t, tc.handler, tc.target)
			if strings.Contains(logs, "level=ERROR") {
				t.Errorf("a cancelled request logged an error: %q", logs)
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

// Every place in this package that answers 500 logs an error first, in
// the same block or switch case, so a new handler cannot leave the cause
// out.
func TestEvery500IsLogged(t *testing.T) {
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	fset := token.NewFileSet()
	answers := 0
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
			}
			logged := false
			for _, stmt := range stmts {
				expr, ok := stmt.(*ast.ExprStmt)
				if !ok {
					continue
				}
				call, ok := expr.X.(*ast.CallExpr)
				if !ok {
					continue
				}
				if isSelector(call.Fun, "slog", "Error") {
					logged = true
				}
				for _, arg := range call.Args {
					if !isSelector(arg, "http", "StatusInternalServerError") {
						continue
					}
					answers++
					if !logged {
						t.Errorf("%s answers 500 without slog.Error before it", fset.Position(call.Pos()))
					}
				}
			}
			return true
		})
	}
	if answers == 0 {
		t.Fatal("found no 500 answer: the scan no longer matches how handlers write one")
	}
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
