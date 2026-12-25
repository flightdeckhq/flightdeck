package writer

import (
	"fmt"
	"strconv"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

// LockTimeout is how long a statement on the worker's Postgres
// connections waits for a row lock before Postgres aborts it. It sits
// under the consumer's ten-second processing deadline: when the deadline
// cancels a message, the driver closes the connection without cancelling
// the statement on the server, so without this bound the backend would
// stay blocked on the lock, holding a connection, until the lock was
// released. SQLite has no row locks: its one writer connection queues
// writes in Go and its busy timeout covers an out-of-process writer.
const LockTimeout = 8 * time.Second

// DatabaseURL returns the URL the worker opens its database with: a
// Postgres URL gains lock_timeout, which the storage module sets on
// every connection it opens with the URL; a SQLite URL is returned
// unchanged. A lock_timeout the operator put in the URL, as a parameter
// or inside options, is kept, and so is the rest of the URL
// (storage.WithPostgresSetting).
func DatabaseURL(rawURL string) (string, error) {
	backend, err := storage.BackendOf(rawURL)
	if err != nil {
		return "", err
	}
	if backend != storage.Postgres {
		return rawURL, nil
	}
	withTimeout, err := storage.WithPostgresSetting(rawURL, "lock_timeout", strconv.FormatInt(LockTimeout.Milliseconds(), 10))
	if err != nil {
		return "", fmt.Errorf("postgres url: %w", err)
	}
	return withTimeout, nil
}
