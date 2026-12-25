package app

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"path/filepath"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
	"github.com/flightdeckhq/flightdeck/workers/internal/writer"
	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
)

// The lifecycle tests run against a migrated database on every covered
// backend (storagetest): the reconciler and the backfill query the
// schema. The bus is an embedded nats-server with no listener and no
// FLIGHTDECK stream, so the consumer waits for the stream until the
// context ends, as it does when the workers start before ingestion.

// runTimeout bounds how long a test waits for Run to return after the
// context is cancelled: ShutdownTimeout plus margin for the test box.
const runTimeout = 20 * time.Second

func embeddedNATS(t *testing.T) *nats.Conn {
	t.Helper()
	ns, err := server.NewServer(&server.Options{
		DontListen: true, JetStream: true, StoreDir: t.TempDir(), NoSigs: true,
		JetStreamMaxMemory: 64 << 20, JetStreamMaxStore: 256 << 20,
	})
	if err != nil {
		t.Fatal(err)
	}
	go ns.Start()
	if !ns.ReadyForConnections(10 * time.Second) {
		t.Fatal("embedded NATS did not start")
	}
	t.Cleanup(ns.Shutdown)
	nc, err := nats.Connect("", nats.InProcessServer(ns))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	return nc
}

func schemaVersion(t *testing.T, url string) uint {
	t.Helper()
	version, dirty, err := storage.SchemaVersion(context.Background(), url)
	if err != nil || dirty {
		t.Fatalf("schema version: %d dirty=%v err=%v", version, dirty, err)
	}
	return version
}

func testConfig() Config {
	return Config{
		WorkerPoolSize:     2,
		ReconcilerInterval: time.Second,
		OrphanTimeout:      24 * time.Hour,
		ShutdownTimeout:    10 * time.Second,
	}
}

// startGrace is how long runUntilCancelled lets Run start before the
// context ends. Run must open the configured database (when none is
// injected) and spawn its loops under a live context, so the context
// cannot be cancelled in advance; the loops themselves only wait for
// the stream, so the grace need only cover the open and the spawn,
// which take milliseconds, and the join and the close run after it.
const startGrace = 2 * time.Second

// runUntilCancelled runs Run on a context that ends after startGrace
// and checks Run returns cleanly within the shutdown timeout.
func runUntilCancelled(t *testing.T, cfg Config, deps Deps) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), startGrace)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- Run(ctx, cfg, deps) }()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("Run returned %v on a cancelled context, want nil", err)
		}
	case <-time.After(startGrace + runTimeout):
		t.Fatalf("Run did not return within %s of the context ending", runTimeout)
	}
}

func TestRun_DoesNotMigrateAndLeavesInjectedConnectionsOpen(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		nc := embeddedNATS(t)
		before := schemaVersion(t, db.URL())
		bus := storage.NewBus(db)
		t.Cleanup(func() { _ = bus.Close() })
		runUntilCancelled(t, testConfig(), Deps{DB: db, Bus: bus, NATS: nc})
		if after := schemaVersion(t, db.URL()); after != before {
			t.Fatalf("schema version went from %d to %d: Run migrated", before, after)
		}
		if err := bus.Publish(context.Background(), "storagetest_after_run", "x"); err != nil {
			t.Fatalf("the injected bus was closed by Run: %v", err)
		}
		if err := db.PingContext(context.Background()); err != nil {
			t.Fatalf("the injected database was closed by Run: %v", err)
		}
		if !nc.IsConnected() {
			t.Fatal("the injected NATS connection was closed by Run")
		}
	})
}

// With no database injected, Run opens the configured URL itself (the
// standalone binary's path) on either backend and closes it again.
func TestRun_OpensTheConfiguredDatabaseWhenNoneIsInjected(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		cfg := testConfig()
		cfg.PostgresURL = db.URL()
		runUntilCancelled(t, cfg, Deps{NATS: embeddedNATS(t)})
	})
}

// Migrate on a fresh SQLite file creates the schema; on a migrated
// database it is a no-op that leaves the version where it is.
func TestMigrate_AppliesTheEmbeddedSetOfTheURLsBackend(t *testing.T) {
	url := "sqlite://" + filepath.Join(t.TempDir(), "fresh.db")
	if v := schemaVersion(t, url); v != 0 {
		t.Fatalf("a new file reports version %d, want 0", v)
	}
	if err := Migrate(Config{PostgresURL: url}, Deps{}); err != nil {
		t.Fatalf("migrate: %v", err)
	}
	if v := schemaVersion(t, url); v == 0 {
		t.Fatal("no migration applied")
	}
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		before := schemaVersion(t, db.URL())
		if err := Migrate(Config{PostgresURL: db.URL()}, Deps{}); err != nil {
			t.Fatalf("migrate a current database: %v", err)
		}
		if after := schemaVersion(t, db.URL()); after != before {
			t.Fatalf("version moved from %d to %d on a current database", before, after)
		}
	})
}

// pollInterval is the pause between two reads of a row a test waits for.
const pollInterval = 20 * time.Millisecond

// Config.OTLPContentOff reaches the processor Run builds: a session that
// was queued with capture on before the workers started is stored with
// capture off, and with capture on when the setting is not off.
func TestRun_OTLPContentOffAppliesToQueuedEvents(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		for _, off := range []bool{true, false} {
			nc := embeddedNATS(t)
			js, err := nc.JetStream()
			if err != nil {
				t.Fatal(err)
			}
			if _, err := js.AddStream(&nats.StreamConfig{Name: "FLIGHTDECK", Subjects: []string{"events.>"}}); err != nil {
				t.Fatal(err)
			}
			sessionID, agentID := writer.NewUUID(), writer.NewUUID()
			t.Cleanup(func() {
				for _, q := range []string{
					`DELETE FROM events WHERE session_id = $1`,
					`DELETE FROM sessions WHERE session_id = $1`,
				} {
					_, _ = db.ExecContext(context.Background(), q, sessionID)
				}
				_, _ = db.ExecContext(context.Background(), `DELETE FROM agents WHERE agent_id = $1`, agentID)
			})
			start, err := json.Marshal(map[string]any{
				"id": writer.NewUUID(), "session_id": sessionID, "event_type": "session_start",
				"agent_id": agentID, "agent_type": "coding", "client_type": "claude_code",
				"agent_name": "queued", "user": "test", "hostname": "test-host", "flavor": "queued",
				"timestamp": time.Now().UTC().Format(time.RFC3339), "capture_prompts": true,
				"context": map[string]any{"telemetry": "otlp"},
			})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := js.Publish("events.session_start", start); err != nil {
				t.Fatal(err)
			}
			cfg := testConfig()
			cfg.OTLPContentOff = off
			bus := storage.NewBus(db)
			t.Cleanup(func() { _ = bus.Close() })
			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan error, 1)
			go func() { done <- Run(ctx, cfg, Deps{DB: db, Bus: bus, NATS: nc}) }()
			var capture bool
			for deadline := time.Now().Add(runTimeout); ; {
				err = db.Reader().QueryRowContext(ctx,
					`SELECT capture_prompts FROM sessions WHERE session_id = $1`, sessionID).Scan(&capture)
				if !errors.Is(err, sql.ErrNoRows) || time.Now().After(deadline) {
					break
				}
				time.Sleep(pollInterval)
			}
			cancel()
			if runErr := <-done; runErr != nil {
				t.Errorf("off=%v: Run returned %v", off, runErr)
			}
			if err != nil {
				t.Fatalf("off=%v: the queued session was not stored: %v", off, err)
			}
			if capture == off {
				t.Errorf("off=%v: the queued session was stored with capture_prompts=%v", off, capture)
			}
		}
	})
}
