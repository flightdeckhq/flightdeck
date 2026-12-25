package app

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// The lifecycle tests run on every backend storagetest covers: SQLite
// always (a migrated file in the test's temp directory), Postgres when
// TEST_POSTGRES_URL names a database (scripts/go-db-tests.sh). Every
// store, the revocation listener and the GenAI assembler run on the
// storage database of either. The bus is an embedded server
// (app_test.go).

// runTimeout bounds how long a test waits for Run to return after the
// context is cancelled: ShutdownTimeout plus margin for the test box.
const runTimeout = 20 * time.Second

func freeAddr(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := ln.Addr().String()
	_ = ln.Close()
	return addr
}

func waitHealthy(t *testing.T, addr string) {
	t.Helper()
	deadline := time.Now().Add(runTimeout)
	for time.Now().Before(deadline) {
		resp, err := http.Get(fmt.Sprintf("http://%s/health", addr))
		if err == nil {
			_ = resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return
			}
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("%s did not answer /health within %s", addr, runTimeout)
}

func awaitRun(t *testing.T, done <-chan error) error {
	t.Helper()
	select {
	case err := <-done:
		return err
	case <-time.After(runTimeout):
		t.Fatalf("Run did not return within %s of the context ending", runTimeout)
		return nil
	}
}

func TestRun_StopsOnCancelAndLeavesInjectedConnectionsOpen(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		nc := embeddedNATS(t)
		cfg := testConfig()
		cfg.ListenAddr = freeAddr(t)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a, err := New(ctx, cfg, Deps{DB: db, NATS: nc})
		if err != nil {
			t.Fatal(err)
		}
		if a.ownsDB || a.ownsNATS {
			t.Fatalf("ownsDB=%v ownsNATS=%v: New owns only what it opened", a.ownsDB, a.ownsNATS)
		}
		done := make(chan error, 1)
		go func() { done <- a.Run(ctx) }()
		waitHealthy(t, cfg.ListenAddr)

		cancel()
		if err := awaitRun(t, done); err != nil {
			t.Fatalf("Run returned %v on a cancelled context, want nil", err)
		}
		if err := db.Reader().PingContext(context.Background()); err != nil {
			t.Fatalf("the injected storage DB was closed by Run: %v", err)
		}
		if !nc.IsConnected() {
			t.Fatal("the injected NATS connection was closed by Run")
		}
		if _, err := http.Get(fmt.Sprintf("http://%s/health", cfg.ListenAddr)); err == nil {
			t.Fatal("the listener is still serving after Run returned")
		}
	})
}

// The flightdeck binary passes the one bus its services share; the app
// subscribes on it and leaves it open. A bus the app created itself is
// closed when Run returns.
func TestRun_LeavesAnInjectedBusOpenAndClosesItsOwn(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		nc := embeddedNATS(t)
		run := func(deps Deps) *App {
			t.Helper()
			cfg := testConfig()
			cfg.ListenAddr = freeAddr(t)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			a, err := New(ctx, cfg, deps)
			if err != nil {
				t.Fatal(err)
			}
			done := make(chan error, 1)
			go func() { done <- a.Run(ctx) }()
			waitHealthy(t, cfg.ListenAddr)
			cancel()
			if err := awaitRun(t, done); err != nil {
				t.Fatal(err)
			}
			return a
		}

		injected := storage.NewBus(db)
		t.Cleanup(func() { _ = injected.Close() })
		a := run(Deps{DB: db, Bus: injected, NATS: nc})
		if a.ownsBus || a.bus != injected {
			t.Fatalf("ownsBus=%v: an injected bus is used as is and never owned", a.ownsBus)
		}
		if err := injected.Publish(context.Background(), "storagetest_after_run", "x"); err != nil {
			t.Fatalf("the injected bus was closed by Run: %v", err)
		}

		b, err := New(context.Background(), testConfig(), Deps{DB: db, NATS: nc})
		if err != nil {
			t.Fatal(err)
		}
		own := b.bus
		if !b.ownsBus || own == nil {
			t.Fatal("New must create and own a bus when none is injected")
		}
		b.closeOwned()
		if b.bus != nil || b.ownsBus {
			t.Fatal("closeOwned must close and forget the bus New created")
		}
		if err := own.Publish(context.Background(), "storagetest_after_run", "x"); !errors.Is(err, storage.ErrBusClosed) {
			t.Fatalf("publish on the bus New created: %v, want ErrBusClosed", err)
		}
		if err := db.Reader().PingContext(context.Background()); err != nil {
			t.Fatalf("closeOwned closed the injected database: %v", err)
		}
	})
}

func TestRun_ClosesTheDatabaseItOpened(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		nc := embeddedNATS(t)
		cfg := testConfig()
		cfg.PostgresURL = db.URL()
		cfg.ListenAddr = freeAddr(t)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a, err := New(ctx, cfg, Deps{NATS: nc})
		if err != nil {
			t.Fatal(err)
		}
		if !a.ownsDB {
			t.Fatal("New must own the database it opened")
		}
		ownedDB := a.db
		done := make(chan error, 1)
		go func() { done <- a.Run(ctx) }()
		waitHealthy(t, cfg.ListenAddr)
		cancel()
		if err := awaitRun(t, done); err != nil {
			t.Fatal(err)
		}
		if a.db != nil || a.ownsDB {
			t.Fatal("Run must close and forget the database it opened")
		}
		if err := ownedDB.Reader().PingContext(context.Background()); err == nil {
			t.Fatal("the storage DB Run opened still answers after Run returned")
		}
		if !nc.IsConnected() {
			t.Fatal("the injected NATS connection was closed")
		}
	})
}

func TestRun_ListenerBindFailureIsReturned(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		nc := embeddedNATS(t)
		busy, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = busy.Close() }()
		cfg := testConfig()
		cfg.ListenAddr = busy.Addr().String()
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a, err := New(ctx, cfg, Deps{DB: db, NATS: nc})
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() { done <- a.Run(ctx) }()
		err = awaitRun(t, done)
		if err == nil || !strings.Contains(err.Error(), "ingestion server") {
			t.Fatalf("Run on a busy port returned %v, want the listener's error", err)
		}
		if err := db.Reader().PingContext(context.Background()); err != nil || !nc.IsConnected() {
			t.Fatalf("injected connections were closed: ping=%v connected=%v", err, nc.IsConnected())
		}
	})
}

// toolExport is a recorded Pydantic AI export (an agent, its calls and a
// tool) that declares capture, moved to end now under a trace id of its
// own; without its root span when root is false, so that its trace waits
// for one instead of being assembled.
func toolExport(t *testing.T, traceID string, root bool) []byte {
	t.Helper()
	raw, err := os.ReadFile("../../tests/fixtures/otlp/pydantic-ai-2.64.0/tool-json/001-traces.json")
	if err != nil {
		t.Fatal(err)
	}
	var export map[string]any
	if err := json.Unmarshal(raw, &export); err != nil {
		t.Fatal(err)
	}
	list := func(v any, key string) []any {
		l, _ := v.(map[string]any)[key].([]any)
		return l
	}
	nanos := func(v any) int64 {
		n, err := strconv.ParseInt(fmt.Sprint(v), 10, 64)
		if err != nil {
			t.Fatal(err)
		}
		return n
	}
	var spans []map[string]any
	var latest int64
	for _, rs := range list(export, "resourceSpans") {
		res := rs.(map[string]any)["resource"].(map[string]any)
		res["attributes"] = append(list(res, "attributes"), map[string]any{
			"key": "flightdeck.capture_prompts", "value": map[string]any{"stringValue": "true"},
		})
		for _, ss := range list(rs, "scopeSpans") {
			kept := []any{}
			for _, sp := range list(ss, "spans") {
				span := sp.(map[string]any)
				if parent, _ := span["parentSpanId"].(string); parent == "" && !root {
					continue
				}
				latest = max(latest, nanos(span["endTimeUnixNano"]))
				spans = append(spans, span)
				kept = append(kept, span)
			}
			ss.(map[string]any)["spans"] = kept
		}
	}
	if len(spans) == 0 {
		t.Fatal("the recording has no spans")
	}
	shift := time.Now().UnixNano() - latest
	for _, span := range spans {
		span["traceId"] = traceID
		for _, k := range []string{"startTimeUnixNano", "endTimeUnixNano"} {
			span[k] = strconv.FormatInt(nanos(span[k])+shift, 10)
		}
	}
	body, err := json.Marshal(export)
	if err != nil {
		t.Fatal(err)
	}
	return body
}

// The setting reaches the assembler and the staging store New builds:
// traces staged with their content by a process that kept it, one ready
// to assemble and one still waiting for its root, are left to a process
// started with content off, which publishes the first without content and
// deletes what both had staged.
func TestRun_OTLPContentOffDropsWhatWasStagedBefore(t *testing.T) {
	t.Setenv("ENVIRONMENT", "dev") // tok_dev authenticates the export
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		if _, err := db.ExecContext(ctx, `DELETE FROM otlp_traces`); err != nil {
			t.Fatal(err)
		}
		count := func(query string) (n int) {
			t.Helper()
			if err := db.Reader().QueryRowContext(ctx, query).Scan(&n); err != nil {
				t.Fatal(err)
			}
			return n
		}
		nc := embeddedNATS(t)

		// The process before the restart never runs, so it assembles
		// nothing.
		before, err := New(ctx, testConfig(), Deps{DB: db, NATS: nc})
		if err != nil {
			t.Fatal(err)
		}
		for _, body := range [][]byte{
			toolExport(t, "0123456789abcdef0123456789abcdef", true),
			toolExport(t, "fedcba9876543210fedcba9876543210", false),
		} {
			req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer tok_dev")
			w := httptest.NewRecorder()
			before.Handler().ServeHTTP(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("%d %s", w.Code, w.Body)
			}
		}
		before.closeOwned()
		if n := count(`SELECT COUNT(DISTINCT trace_id) FROM otlp_span_content`); n != 2 {
			t.Fatalf("%d traces staged with content, want 2", n)
		}

		sub, err := nc.SubscribeSync("events.>")
		if err != nil {
			t.Fatal(err)
		}
		cfg := testConfig()
		cfg.OTLPContentOff = true
		after, err := New(ctx, cfg, Deps{DB: db, NATS: nc})
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() { done <- after.Run(ctx) }()
		var kinds []string
		for !slices.Contains(kinds, "session_end") {
			msg, err := sub.NextMsg(runTimeout)
			if err != nil {
				t.Fatalf("after %v: %v", kinds, err)
			}
			var p map[string]any
			if err := json.Unmarshal(msg.Data, &p); err != nil {
				t.Fatal(err)
			}
			kind, _ := p["event_type"].(string)
			kinds = append(kinds, kind)
			if p["has_content"] != false || p["content"] != nil {
				t.Errorf("%s carries content: %s", kind, msg.Data)
			}
			if kind == "session_start" && p["capture_prompts"] != false {
				t.Errorf("the session says capture_prompts=%v", p["capture_prompts"])
			}
		}
		if !slices.Contains(kinds, "post_call") || !slices.Contains(kinds, "tool_call") {
			t.Errorf("published %v, want the run's calls and tool", kinds)
		}
		// The start's sweep ran before the first claim.
		if n := count(`SELECT COUNT(*) FROM otlp_span_content`); n != 0 {
			t.Errorf("%d records still have staged content", n)
		}
		if n := count(`SELECT COUNT(*) FROM otlp_traces WHERE pending AND root_seen_at IS NULL`); n != 1 {
			t.Errorf("%d traces wait for their root, want 1", n)
		}
		cancel()
		if err := awaitRun(t, done); err != nil {
			t.Fatal(err)
		}
	})
}

// The setting reaches the receiver New builds: a recorded trace that
// declares capture is staged with its content by default and as metadata
// only with content off, on every backend, and the start logs which.
func TestNew_OTLPContentOffStagesNoContent(t *testing.T) {
	t.Setenv("ENVIRONMENT", "dev") // tok_dev authenticates the export
	raw, err := os.ReadFile("../../tests/fixtures/otlp/pydantic-ai-2.64.0/tool-json/001-traces.json")
	if err != nil {
		t.Fatal(err)
	}
	var export struct {
		ResourceSpans []map[string]any `json:"resourceSpans"`
	}
	if err := json.Unmarshal(raw, &export); err != nil {
		t.Fatal(err)
	}
	for _, rs := range export.ResourceSpans {
		res := rs["resource"].(map[string]any)
		res["attributes"] = append(res["attributes"].([]any), map[string]any{
			"key": "flightdeck.capture_prompts", "value": map[string]any{"stringValue": "true"},
		})
	}
	body, err := json.Marshal(map[string]any{"resourceSpans": export.ResourceSpans})
	if err != nil {
		t.Fatal(err)
	}
	for _, off := range []bool{false, true} {
		t.Run(fmt.Sprintf("off=%v", off), func(t *testing.T) {
			storagetest.Each(t, func(t *testing.T, db *storage.DB) {
				var logs bytes.Buffer
				prev := slog.Default()
				slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
				t.Cleanup(func() { slog.SetDefault(prev) })
				ctx := context.Background()
				if _, err := db.ExecContext(ctx, `DELETE FROM otlp_traces`); err != nil {
					t.Fatal(err)
				}

				cfg := testConfig()
				cfg.OTLPContentOff = off
				a, err := New(ctx, cfg, Deps{DB: db, NATS: embeddedNATS(t)})
				if err != nil {
					t.Fatal(err)
				}
				defer a.closeOwned()
				req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer tok_dev")
				w := httptest.NewRecorder()
				a.Handler().ServeHTTP(w, req)
				if w.Code != http.StatusOK || strings.Contains(w.Body.String(), "content not stored") != off {
					t.Fatalf("%d %s", w.Code, w.Body)
				}

				count := func(query string) (n int) {
					t.Helper()
					if err := db.QueryRowContext(ctx, query).Scan(&n); err != nil {
						t.Fatal(err)
					}
					return n
				}
				if count(`SELECT COUNT(*) FROM otlp_spans`) == 0 {
					t.Fatal("nothing was staged")
				}
				if n := count(`SELECT COUNT(*) FROM otlp_span_content`); (n == 0) != off {
					t.Errorf("%d records staged with content", n)
				}
				if n := count(`SELECT COUNT(*) FROM otlp_traces WHERE capture`); (n == 0) != off {
					t.Errorf("%d traces staged with capture on", n)
				}
				setting := map[bool]string{false: "declared", true: "off"}[off]
				if !strings.Contains(logs.String(), `msg="otlp content capture" setting=`+setting+"\n") {
					t.Errorf("the start does not log setting=%s:\n%s", setting, logs.String())
				}
			})
		})
	}
}
