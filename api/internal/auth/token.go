// Package auth provides Bearer token validation for the query API.
//
// Mirrors ingestion/internal/auth in behavior -- the two services
// share the access_tokens table and must agree byte-for-byte on which
// tokens are accepted. The only difference is the surface: ingestion
// handlers consume ValidationResult directly so they can inject the
// resolved token id/name into the NATS payload for session_start
// events; the query API only needs a 401-or-pass gate, so this
// package also exports a chi-free http.Handler middleware.
//
// The package reads access_tokens through the storage boundary, so it
// runs on SQLite and Postgres alike: the SQL below is the common
// subset of both dialects, and the one construct that differs (the
// current time) comes from the Dialect.
//
// See the Authentication section of ARCHITECTURE.md for the full
// model.
package auth

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/request"
	"github.com/flightdeckhq/flightdeck/storage"
)

const (
	cacheTTL     = 60 * time.Second
	cacheMaxSize = 1000
	// devTokenRaw is the development-only sentinel bearer token.
	// It is ONLY accepted when ENVIRONMENT=dev (or the legacy
	// FLIGHTDECK_DEV=1). In every other environment, presenting
	// "tok_dev" yields a 401 with devTokenReject. There is no path
	// where this constant authenticates outside dev mode -- see
	// Validate() below for the env-gate. CI and the local dev stack
	// run in dev mode on purpose, so the tests pass without secret
	// material.
	devTokenRaw      = "tok_dev"
	devTokenReject   = "tok_dev is only valid in development mode. Create a production token in the Settings page."
	productionPrefix = "ftd_"
	prefixLen        = 8
)

// The validator's queries. Ids are read as text on both backends
// (CAST is a no-op on SQLite, where the column is text) and bound as
// text when matched, which Postgres compares against its uuid column.
const (
	queryDevToken = `SELECT CAST(id AS TEXT), name FROM access_tokens WHERE name = 'Development Token' LIMIT 1`
	queryByPrefix = `SELECT CAST(id AS TEXT), name, token_hash, salt FROM access_tokens WHERE prefix = $1`
	// queryTouchLastUsed takes the dialect's current-time expression.
	queryTouchLastUsed = `UPDATE access_tokens SET last_used_at = %s WHERE id = $1`
)

// ValidationResult mirrors ingestion/internal/auth.ValidationResult.
// Single-tier auth: every valid bearer token has equal access; there
// is no admin/viewer distinction.
type ValidationResult struct {
	Valid  bool
	ID     string
	Name   string
	Reason string
}

type cacheEntry struct {
	result  ValidationResult
	validAt time.Time
}

// dbQuerier is the narrow database surface the validator needs.
// Implemented by sqlQuerier over storage.DB in production and by fakes
// in tests.
type dbQuerier interface {
	QueryRow(ctx context.Context, query string, args ...any) rowScanner
	Query(ctx context.Context, query string, args ...any) (rowsIter, error)
	Exec(ctx context.Context, query string, args ...any) error
}

type rowScanner interface {
	Scan(dest ...any) error
}

// rowsIter is the minimal *sql.Rows surface used to iterate candidate
// rows during ftd_ prefix lookup.
type rowsIter interface {
	Next() bool
	Scan(dest ...any) error
	Close()
	Err() error
}

// errNoDatabase is what a validator built without a database answers
// every lookup with.
var errNoDatabase = errors.New("auth: validator has no database")

// sqlQuerier runs the validator's reads on the database's read handle
// and its one write (last_used_at) on the writer. A nil db makes every
// call fail with errNoDatabase instead of dereferencing it.
type sqlQuerier struct {
	db *storage.DB
}

// errRow is a row whose Scan fails with a fixed error.
type errRow struct{ err error }

func (r errRow) Scan(...any) error { return r.err }

func (q *sqlQuerier) QueryRow(ctx context.Context, query string, args ...any) rowScanner {
	if q.db == nil {
		return errRow{err: errNoDatabase}
	}
	return q.db.Reader().QueryRowContext(ctx, query, args...)
}

func (q *sqlQuerier) Query(ctx context.Context, query string, args ...any) (rowsIter, error) {
	if q.db == nil {
		return nil, errNoDatabase
	}
	rows, err := q.db.Reader().QueryContext(ctx, query, args...)
	if err != nil {
		return nil, err
	}
	return &sqlRows{rows: rows}, nil
}

func (q *sqlQuerier) Exec(ctx context.Context, query string, args ...any) error {
	if q.db == nil {
		return errNoDatabase
	}
	_, err := q.db.ExecContext(ctx, query, args...)
	return err
}

type sqlRows struct{ rows *sql.Rows }

func (r *sqlRows) Next() bool             { return r.rows.Next() }
func (r *sqlRows) Scan(dest ...any) error { return r.rows.Scan(dest...) }
func (r *sqlRows) Close()                 { _ = r.rows.Close() }
func (r *sqlRows) Err() error             { return r.rows.Err() }

type envLookup func(string) string

// Validator checks bearer tokens against salted hashes in access_tokens.
type Validator struct {
	db    dbQuerier
	cache map[string]cacheEntry
	mu    sync.RWMutex
	// generation counts cache invalidations (Invalidate, Flush). A
	// lookup that missed the cache records it before querying the
	// database and caches its result only if no invalidation happened
	// meanwhile, so a revocation that lands while the query is in
	// flight cannot be overwritten by the stale result.
	generation uint64
	env        envLookup
	// touchLastUsedQuery is queryTouchLastUsed with the dialect's
	// current time filled in.
	touchLastUsedQuery string
	// onListening, when set (tests only), runs each time the revocation
	// listener has subscribed and flushed the cache.
	onListening func()
}

// NewValidator creates a Validator backed by the given database. A nil
// db builds a validator whose lookups fail with an error when first
// used (a server that only exercises the unauthenticated paths needs
// no database).
func NewValidator(db *storage.DB) *Validator {
	var dialect storage.Dialect
	if db != nil {
		dialect = db.Dialect
	}
	return newValidatorWithDB(&sqlQuerier{db: db}, dialect, os.Getenv)
}

// newValidatorWithDB creates a Validator with a custom dbQuerier,
// dialect and env lookup (for testing). A nil dialect means Postgres.
func newValidatorWithDB(db dbQuerier, dialect storage.Dialect, env envLookup) *Validator {
	if env == nil {
		env = os.Getenv
	}
	if dialect == nil {
		dialect = storage.DialectFor(storage.Postgres)
	}
	return &Validator{
		db:                 db,
		cache:              make(map[string]cacheEntry),
		env:                env,
		touchLastUsedQuery: fmt.Sprintf(queryTouchLastUsed, dialect.Now()),
	}
}

// Validate resolves rawToken against access_tokens by its salted SHA-256 hash.
func (v *Validator) Validate(ctx context.Context, rawToken string) (ValidationResult, error) {
	if rawToken == "" {
		return ValidationResult{}, nil
	}

	v.mu.RLock()
	entry, found := v.cache[cacheKey(rawToken)]
	generation := v.generation
	v.mu.RUnlock()
	if found && time.Since(entry.validAt) < cacheTTL {
		return entry.result, nil
	}

	result, err := v.resolve(ctx, rawToken)
	if err != nil {
		return ValidationResult{}, err
	}

	if result.Valid || result.Reason != "" {
		v.mu.Lock()
		if v.generation == generation {
			if len(v.cache) >= cacheMaxSize {
				v.evictOldest()
			}
			v.cache[cacheKey(rawToken)] = cacheEntry{result: result, validAt: time.Now()}
		}
		v.mu.Unlock()
	}

	return result, nil
}

func (v *Validator) resolve(ctx context.Context, rawToken string) (ValidationResult, error) {
	if rawToken == devTokenRaw {
		if v.env("ENVIRONMENT") != "dev" {
			return ValidationResult{Valid: false, Reason: devTokenReject}, nil
		}
		var id, name string
		err := v.db.QueryRow(ctx, queryDevToken).Scan(&id, &name)
		if err != nil {
			return ValidationResult{}, fmt.Errorf("lookup tok_dev row: %w", err)
		}
		v.touchLastUsed(ctx, id)
		return ValidationResult{Valid: true, ID: id, Name: name}, nil
	}

	if strings.HasPrefix(rawToken, productionPrefix) && len(rawToken) >= prefixLen {
		prefix := rawToken[:prefixLen]
		rows, err := v.db.Query(ctx, queryByPrefix, prefix)
		if err != nil {
			return ValidationResult{}, fmt.Errorf("token prefix lookup: %w", err)
		}
		defer rows.Close()

		for rows.Next() {
			var id, name, tokenHash, salt string
			if err := rows.Scan(&id, &name, &tokenHash, &salt); err != nil {
				return ValidationResult{}, fmt.Errorf("scan candidate: %w", err)
			}
			if constantTimeEqual(hashWithSalt(salt, rawToken), tokenHash) {
				v.touchLastUsed(ctx, id)
				return ValidationResult{Valid: true, ID: id, Name: name}, nil
			}
		}
		if err := rows.Err(); err != nil {
			return ValidationResult{}, fmt.Errorf("iterate candidates: %w", err)
		}
		return ValidationResult{Valid: false}, nil
	}

	return ValidationResult{Valid: false}, nil
}

// touchLastUsed stamps the token's last_used_at. The stamp is not
// load-bearing: a failed UPDATE (the SQLite writer busy behind another
// process's statement, a Postgres hiccup) is logged and the token stays
// valid, since the row was just read.
func (v *Validator) touchLastUsed(ctx context.Context, id string) {
	if err := v.db.Exec(ctx, v.touchLastUsedQuery, id); err != nil {
		slog.Warn("token last_used_at not updated", "token_id", id, "err", err)
	}
}

func (v *Validator) evictOldest() {
	oldest := time.Now()
	var oldestKey string
	for k, e := range v.cache {
		if e.validAt.Before(oldest) {
			oldest = e.validAt
			oldestKey = k
		}
	}
	if oldestKey != "" {
		delete(v.cache, oldestKey)
	}
}

// cacheKey derives the in-memory validation-cache key from the raw token.
// The cache is keyed on the SHA-256 of the token, never the plaintext, so the
// bearer secret is not recoverable from a heap dump of the cache map.
func cacheKey(rawToken string) string {
	sum := sha256.Sum256([]byte(rawToken))
	return hex.EncodeToString(sum[:])
}

func hashWithSalt(salt, raw string) string {
	h := sha256.Sum256([]byte(salt + raw))
	return hex.EncodeToString(h[:])
}

func constantTimeEqual(a, b string) bool {
	return subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1
}

// validationResultCtxKey is the request-context key under which a
// successful Middleware run stashes the [ValidationResult] for
// downstream handlers (notably the MCP policy audit-log writer) to
// read without calling Validate again.
type validationResultCtxKey struct{}

// ValidationResultFromContext returns the ValidationResult that
// [Middleware] stashed for the current request, or zero-value +
// false if the request did not pass through Middleware.
func ValidationResultFromContext(ctx context.Context) (ValidationResult, bool) {
	v, ok := ctx.Value(validationResultCtxKey{}).(ValidationResult)
	return v, ok
}

// ContextWithValidationResult is a test-only mirror of [Middleware]'s
// internal context write. Production code MUST go through Middleware;
// callers that need to unit-test a handler in isolation use this to
// inject a synthetic ValidationResult without spinning up the full
// validator + bearer-token round-trip.
func ContextWithValidationResult(ctx context.Context, r ValidationResult) context.Context {
	return context.WithValue(ctx, validationResultCtxKey{}, r)
}

// Middleware returns an http.Handler that requires a valid Bearer
// token. On missing or invalid tokens it writes a JSON 401 and never
// calls next. When the validator surfaces a specific Reason (e.g.
// tok_dev rejected outside dev mode), that reason is used verbatim in
// the 401 body so operators see the actionable message.
//
// On success the resolved [ValidationResult] is stashed in the
// request context so downstream handlers can read the authenticated
// token id (e.g. for audit-log attribution).
func Middleware(v *Validator, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		if raw == "" || raw == r.Header.Get("Authorization") {
			writeJSONError(w, http.StatusUnauthorized, "missing bearer token")
			return
		}
		result, err := v.Validate(r.Context(), raw)
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("token lookup error", "err", err)
			writeJSONError(w, http.StatusInternalServerError, "auth lookup error")
			return
		}
		if !result.Valid {
			reason := result.Reason
			if reason == "" {
				reason = "invalid token"
			}
			writeJSONError(w, http.StatusUnauthorized, reason)
			return
		}
		ctx := context.WithValue(r.Context(), validationResultCtxKey{}, result)
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

func writeJSONError(w http.ResponseWriter, code int, msg string) {
	// Quote the message via JSON marshaling so embedded quotes don't
	// break the wire format. The old implementation concatenated the
	// string directly; now that Reason carries user-facing sentences
	// with punctuation, we defer to encoding/json.
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	b, mErr := jsonMarshalError(msg)
	if mErr != nil {
		_, _ = w.Write([]byte(`{"error":"internal error"}`))
		return
	}
	_, _ = w.Write(b)
}

func jsonMarshalError(msg string) ([]byte, error) {
	return []byte(fmt.Sprintf(`{"error":%q}`, msg)), nil
}
