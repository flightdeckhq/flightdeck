package storage_test

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
)

// withQuery adds a raw query parameter to the test database's URL.
func withQuery(rawURL, pair string) string {
	if strings.Contains(rawURL, "?") {
		return rawURL + "&" + pair
	}
	return rawURL + "?" + pair
}

// A URL that carries `options` with several -c settings, one of them a
// quoted name with a space, opens a database whose every connection has
// them and Flightdeck's own settings: the pool, a pool Share adds, and
// the bus, whose LISTEN connection is dialled with the same URL.
func TestPostgresSettings_ReachTheServerBesideTheOperatorsOptions(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	raw := withQuery(storagetest.PostgresURL(t),
		"options=-c%20work_mem%3D7MB%20-c%20search_path%3D%22a%5C%20b%22%2Cpublic")
	for _, setting := range [][2]string{{"jit", "off"}, {"lock_timeout", "8000"}} {
		var err error
		if raw, err = storage.WithPostgresSetting(raw, setting[0], setting[1]); err != nil {
			t.Fatal(err)
		}
	}

	db, err := storage.Open(ctx, raw)
	if err != nil {
		t.Fatalf("open: %v", err)
	}
	defer func() { _ = db.Close() }()
	shared, err := db.Share(ctx)
	if err != nil {
		t.Fatalf("share: %v", err)
	}
	defer func() { _ = shared.Close() }()

	for setting, want := range map[string]string{
		"jit": "off", "lock_timeout": "8s", "work_mem": "7MB", "search_path": `"a b",public`,
	} {
		for name, h := range map[string]*storage.DB{"Open": db, "Share": shared} {
			if got := queryString(t, h, "SELECT current_setting($1)", setting); got != want {
				t.Errorf("%s: %s = %q, want %q", name, setting, got, want)
			}
		}
	}

	bus := storage.NewBus(db)
	defer func() { _ = bus.Close() }()
	ch, err := bus.Subscribe(ctx, "fd_postgres_settings")
	if err != nil {
		t.Fatalf("subscribe: %v", err)
	}
	if err := bus.Publish(ctx, "fd_postgres_settings", "hello"); err != nil {
		t.Fatalf("publish: %v", err)
	}
	select {
	case got := <-ch:
		if got != "hello" {
			t.Errorf("received %q, want hello", got)
		}
	case <-ctx.Done():
		t.Error("the bus delivered nothing")
	}
}

// A value Postgres refuses fails the open, rather than leaving
// connections without the setting.
func TestPostgresSettings_ARefusedValueFailsTheOpen(t *testing.T) {
	raw := withQuery(storagetest.PostgresURL(t), "jit=sideways")
	db, err := storage.Open(context.Background(), raw)
	if err == nil {
		_ = db.Close()
		t.Fatal("opened with jit=sideways")
	}
	if !strings.Contains(err.Error(), "connection settings") {
		t.Errorf("err = %v, want one that names the connection settings", err)
	}
}
