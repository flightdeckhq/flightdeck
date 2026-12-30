package app

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/store"
	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
	"github.com/gorilla/websocket"
)

// The lifecycle tests run against a migrated database on every covered
// backend (storagetest.Each); the loops Run starts subscribe to the bus
// and run queries, which a dummy URL cannot serve.

// runTimeout bounds how long a test waits for Run to return after the
// context is cancelled: ShutdownTimeout plus margin for the test box.
const runTimeout = 20 * time.Second

// freeAddr returns a loopback address nothing listens on right now.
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

// waitHealthy polls GET /health on addr until it answers 200.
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

func TestRun_StopsOnCancelAndLeavesAnInjectedDBOpen(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		addr := freeAddr(t)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a, err := New(ctx, Config{ListenAddr: addr, CORSOrigin: "*", ShutdownTimeout: 10 * time.Second}, Deps{DB: db})
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() { done <- a.Run(ctx) }()
		waitHealthy(t, addr)

		cancel()
		if err := awaitRun(t, done); err != nil {
			t.Fatalf("Run returned %v on a cancelled context, want nil", err)
		}
		if err := db.PingContext(context.Background()); err != nil {
			t.Fatalf("the injected database was closed by Run: %v", err)
		}
		if _, err := http.Get(fmt.Sprintf("http://%s/health", addr)); err == nil {
			t.Fatal("the listener is still serving after Run returned")
		}
	})
}

// The flightdeck binary passes the one bus its services share. The
// store publishes on that bus (a deleted token is announced there, so
// the ingestion validator in the same process hears it on SQLite, where
// each bus is private to whoever created it), and Run leaves it open.
func TestRun_PublishesOnTheInjectedBusAndLeavesItOpen(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		bus := storage.NewBus(db)
		t.Cleanup(func() { _ = bus.Close() })
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a, err := New(ctx, Config{CORSOrigin: "*", ShutdownTimeout: 10 * time.Second}, Deps{DB: db, Bus: bus})
		if err != nil {
			t.Fatal(err)
		}
		if a.ownsBus || a.ownsDB {
			t.Fatalf("ownsBus=%v ownsDB=%v: New owns nothing it was given", a.ownsBus, a.ownsDB)
		}
		revoked, err := bus.Subscribe(ctx, storage.ChannelAccessTokenRevoked)
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() { done <- a.Run(ctx) }()

		created, err := a.store.CreateAccessToken(ctx, "injected-bus-test")
		if err != nil {
			t.Fatal(err)
		}
		if err := a.store.DeleteAccessToken(ctx, created.ID); err != nil {
			t.Fatal(err)
		}
		select {
		case id := <-revoked:
			if id != created.ID {
				t.Fatalf("revocation of %q announced, want %q", id, created.ID)
			}
		case <-time.After(runTimeout):
			t.Fatal("the deleted token was not announced on the injected bus")
		}

		cancel()
		if err := awaitRun(t, done); err != nil {
			t.Fatal(err)
		}
		if err := bus.Publish(context.Background(), "storagetest_after_run", "x"); err != nil {
			t.Fatalf("the injected bus was closed by Run: %v", err)
		}
	})
}

// deafBus refuses every subscription to the fleet channel, as a Postgres
// that takes no LISTEN connection does, so the hub is never subscribed.
type deafBus struct{ storage.Bus }

func (b deafBus) Subscribe(ctx context.Context, channel string) (<-chan string, error) {
	if channel == storage.ChannelFleet {
		return nil, errors.New("no fleet subscription in this test")
	}
	return b.Bus.Subscribe(ctx, channel)
}

// A stream request that waits for the hub is refused when the API is told
// to stop; it does not hold the listener's drain until its own wait ends.
func TestRun_AStopEndsAStreamsWaitForTheHub(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		logs := captureLogs(t)
		bus := storage.NewBus(db)
		t.Cleanup(func() { _ = bus.Close() })
		addr := freeAddr(t)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a, err := New(ctx, Config{ListenAddr: addr, CORSOrigin: "*", ShutdownTimeout: 10 * time.Second}, Deps{DB: db, Bus: deafBus{bus}})
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() { done <- a.Run(ctx) }()
		waitHealthy(t, addr)
		created, err := a.store.CreateAccessToken(ctx, "waiting-stream-test")
		if err != nil {
			t.Fatal(err)
		}

		status := make(chan int, 1)
		go func() {
			resp, err := http.Get(fmt.Sprintf("http://%s/v1/stream?token=%s", addr, created.RawToken))
			if err != nil {
				t.Errorf("GET /v1/stream: %v", err)
				status <- 0
				return
			}
			_ = resp.Body.Close()
			status <- resp.StatusCode
		}()
		// The handler logs this before it waits, so the request is in
		// flight when the stop comes.
		waitForLine(t, logs, "stream: token sourced from query parameter")
		cancel()
		if err := awaitRun(t, done); err != nil {
			t.Fatal(err)
		}
		if got := <-status; got != http.StatusServiceUnavailable {
			t.Errorf("status %d, want 503", got)
		}
		// The reason tells the stop from the end of the wait.
		if line := waitForLine(t, logs, "stream refused"); !strings.Contains(line, "the server is shutting down") {
			t.Errorf("the request was not ended by the stop: %s", line)
		}
	})
}

// pausedBus counts the fleet subscriptions asked for and holds every one
// after the first until resume is closed, so a test decides when the hub is
// subscribed again. lose ends the first one the way SQLite's in-process bus
// can end one, with its context.
type pausedBus struct {
	storage.Bus
	lose   context.CancelFunc
	asked  atomic.Int32
	again  chan struct{} // closed when the hub asks for the second one
	resume chan struct{}
}

func (b *pausedBus) Subscribe(ctx context.Context, channel string) (<-chan string, error) {
	if channel != storage.ChannelFleet {
		return b.Bus.Subscribe(ctx, channel)
	}
	switch b.asked.Add(1) {
	case 1:
		ctx, b.lose = context.WithCancel(ctx)
	case 2:
		close(b.again)
		fallthrough
	default:
		select {
		case <-b.resume:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	return b.Bus.Subscribe(ctx, channel)
}

// terminateFleetListener drops the LISTEN connection of the fleet channel
// on this database from the server's side, as a restart or a failover does.
func terminateFleetListener(t *testing.T, db *storage.DB) {
	t.Helper()
	var dropped int
	if err := db.QueryRowContext(context.Background(), `
		SELECT COUNT(*) FILTER (WHERE pg_terminate_backend(pid)) FROM pg_stat_activity
		WHERE datname = current_database() AND query = 'LISTEN "' || $1 || '"'`,
		storage.ChannelFleet).Scan(&dropped); err != nil {
		t.Fatal(err)
	}
	if dropped != 1 {
		t.Fatalf("%d fleet LISTEN connections terminated, want 1", dropped)
	}
}

// When the hub's subscription is lost, on Postgres because its LISTEN
// connection is dropped, an open stream is closed with a code that says so.
// The client that comes back is let in only once the hub is subscribed
// again, and hears what is announced from then on.
func TestRun_ALostSubscriptionClosesTheStreams(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		inner := storage.NewBus(db)
		t.Cleanup(func() { _ = inner.Close() })
		bus := &pausedBus{Bus: inner, again: make(chan struct{}), resume: make(chan struct{})}
		addr := freeAddr(t)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a, err := New(ctx, Config{ListenAddr: addr, CORSOrigin: "*", ShutdownTimeout: 10 * time.Second}, Deps{DB: db, Bus: bus})
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() { done <- a.Run(ctx) }()
		waitHealthy(t, addr)
		created, err := a.store.CreateAccessToken(ctx, "lost-subscription-test")
		if err != nil {
			t.Fatal(err)
		}
		type stream struct {
			conn *websocket.Conn
			err  error
		}
		open := func() stream {
			conn, _, err := websocket.DefaultDialer.Dial(fmt.Sprintf("ws://%s/v1/stream?token=%s", addr, created.RawToken), nil)
			if err == nil {
				t.Cleanup(func() { _ = conn.Close() })
				err = conn.SetReadDeadline(time.Now().Add(runTimeout))
			}
			return stream{conn, err}
		}

		first := open()
		if first.err != nil {
			t.Fatal(first.err)
		}
		if db.Backend == storage.Postgres {
			terminateFleetListener(t, db)
		} else {
			bus.lose()
		}
		if _, msg, err := first.conn.ReadMessage(); !websocket.IsCloseError(err, websocket.CloseServiceRestart) {
			t.Fatalf("read %q, %v; want the stream closed with code %d", msg, err, websocket.CloseServiceRestart)
		}

		// The client comes back at once. The hub asks for its next
		// subscription three seconds later, and until it has it the client
		// is not let in.
		reopened := make(chan stream, 1)
		go func() { reopened <- open() }()
		select {
		case <-bus.again:
		case <-time.After(runTimeout):
			t.Fatal("the hub did not subscribe again")
		}
		select {
		case s := <-reopened:
			t.Fatalf("the stream reopened (error %v) while the hub was not subscribed", s.err)
		default:
		}
		close(bus.resume)
		second := <-reopened
		if second.err != nil {
			t.Fatal(second.err)
		}
		if err := inner.Publish(ctx, storage.ChannelFleet, store.NotifyDirectiveRegistered); err != nil {
			t.Fatal(err)
		}
		if _, msg, err := second.conn.ReadMessage(); err != nil || string(msg) != `{"type":"directives_changed"}` {
			t.Fatalf("read %q, %v; want the change announced after the stream reopened", msg, err)
		}
		cancel()
		if err := awaitRun(t, done); err != nil {
			t.Fatal(err)
		}
	})
}

func TestRun_ClosesTheDBItOpened(t *testing.T) {
	for _, b := range storagetest.Backends(t) {
		t.Run(string(b), func(t *testing.T) {
			var rawURL string
			switch b {
			case storage.SQLite:
				rawURL = "sqlite://" + filepath.Join(t.TempDir(), "flightdeck.db")
			case storage.Postgres:
				rawURL = storagetest.PostgresURL(t)
			}
			if err := storage.Migrate(context.Background(), rawURL); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			addr := freeAddr(t)
			a, err := New(ctx, Config{ListenAddr: addr, PostgresURL: rawURL, CORSOrigin: "*", ShutdownTimeout: 10 * time.Second}, Deps{})
			if err != nil {
				t.Fatal(err)
			}
			owned, ownedBus := a.db, a.bus
			if !a.ownsBus {
				t.Fatal("New must own the bus it created")
			}
			done := make(chan error, 1)
			go func() { done <- a.Run(ctx) }()
			waitHealthy(t, addr)
			cancel()
			if err := awaitRun(t, done); err != nil {
				t.Fatal(err)
			}
			if a.db != nil || a.ownsDB || a.bus != nil || a.ownsBus {
				t.Fatal("Run must close and forget the database it opened and the bus it created")
			}
			if err := ownedBus.Publish(context.Background(), "storagetest_after_run", "x"); !errors.Is(err, storage.ErrBusClosed) {
				t.Fatalf("publish on the bus Run created: %v, want ErrBusClosed", err)
			}
			if err := owned.PingContext(context.Background()); err == nil {
				t.Fatal("the database Run opened still answers after Run returned")
			}
		})
	}
}

func TestRun_ListenerBindFailureIsReturned(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		busy, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = busy.Close() }()
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		a, err := New(ctx, Config{ListenAddr: busy.Addr().String(), CORSOrigin: "*", ShutdownTimeout: 10 * time.Second}, Deps{DB: db})
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() { done <- a.Run(ctx) }()
		err = awaitRun(t, done)
		if err == nil || !strings.Contains(err.Error(), "query API server") {
			t.Fatalf("Run on a busy port returned %v, want the listener's error", err)
		}
		if err := db.PingContext(context.Background()); err != nil {
			t.Fatalf("the injected database was closed: %v", err)
		}
	})
}

// The bootstrap helpers mint a token through the store and validate it
// through the validator on both backends.
func TestMintAndValidateToken(t *testing.T) {
	storagetest.Each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		raw, err := MintToken(ctx, db, "bootstrap-test")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() {
			_, _ = db.ExecContext(context.Background(), `DELETE FROM access_tokens WHERE name = 'bootstrap-test'`)
		})
		if !strings.HasPrefix(raw, "ftd_") {
			t.Fatalf("minted token %q lacks the ftd_ prefix", raw)
		}
		ok, err := TokenValid(ctx, db, raw)
		if err != nil || !ok {
			t.Fatalf("TokenValid(minted) = %v, %v", ok, err)
		}
		ok, err = TokenValid(ctx, db, "ftd_00000000000000000000000000000000")
		if err != nil || ok {
			t.Fatalf("TokenValid(unknown) = %v, %v", ok, err)
		}
	})
}
