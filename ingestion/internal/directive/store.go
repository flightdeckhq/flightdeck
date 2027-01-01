// Package directive provides fast lookup for pending control-plane
// directives. It reads and marks directives through the storage
// boundary, so it runs on SQLite and Postgres alike: its statements are
// the common subset of both dialects.
package directive

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

// MaxLookupSessions is the most sessions one lookup covers: the event's
// own and the 16 others it may list (handlers validates that bound).
// Agent trees are one to three levels deep, so 16 ancestors is generous,
// and the bound keeps the prepared statements to one per list length.
const MaxLookupSessions = 17

// Directive is the response-envelope payload returned to the sensor.
// SessionID is the session it was addressed to; for one addressed to a
// flavor with no session, the session whose lookup took it.
type Directive struct {
	ID            string           `json:"id"`
	SessionID     string           `json:"session_id"`
	Action        string           `json:"action"`
	Reason        string           `json:"reason"`
	DegradeTo     *string          `json:"degrade_to,omitempty"`
	GracePeriodMs int              `json:"grace_period_ms"`
	Payload       *json.RawMessage `json:"payload,omitempty"`
}

// Store reads and marks directives.
type Store struct {
	db *storage.DB
	// takePending[n-1] is queryTakePending for db's backend and a lookup
	// over n sessions.
	takePending [MaxLookupSessions]string
	// takePendingForRun is queryTakePendingForRun for db's backend.
	takePendingForRun string
}

// NewStore creates a directive Store.
func NewStore(db *storage.DB) *Store {
	s := &Store{db: db, takePendingForRun: queryTakePendingForRun(db.Dialect)}
	for i := range s.takePending {
		s.takePending[i] = queryTakePending(db.Dialect, i+1)
	}
	return s
}

// queryTakePending marks the oldest undelivered directive addressed to
// one of n sessions ($3 onwards), or to the first one's flavor with no
// session, delivered and returns it with the session it is addressed to
// (empty for a flavor's). One issued at or before $2 has expired and is
// not taken. It is one statement whatever n is: on SQLite every
// UPDATE takes the write lock, so one lookup per session would multiply
// that on the hot path. The ids are read as text on both backends (CAST
// is a no-op on SQLite, where the columns are text) and the session ids
// are bound as text, which Postgres compares against its uuid column. Two
// lookups that share a session cannot both take one row: the outer WHERE
// repeats delivered_at IS NULL, so on Postgres (READ COMMITTED) the
// lookup that waited on the row lock re-checks the updated row and
// updates nothing, and on SQLite the one writer runs them in turn.
//
// Directives issued at the same instant are delivered in the order they
// were issued: issued_at resolves one millisecond on SQLite, where two
// directives for one session can share it, so the dialect's insertion
// order breaks the tie (on Postgres, their ids).
func queryTakePending(d storage.Dialect, n int) string {
	params := make([]string, n)
	for i := range params {
		params[i] = "$" + strconv.Itoa(i+3)
	}
	return takeOldest(pendingFor(d, strings.Join(params, ", ")))
}

// takeOldest marks the oldest of the undelivered directives that pending
// selects delivered and returns it.
func takeOldest(pending string) string {
	return `
	UPDATE directives
	SET delivered_at = $1
	WHERE id = (
		SELECT id FROM (` + pending + `
		) AS pending
		ORDER BY issued_at ASC, position ASC
		LIMIT 1
	)
	AND delivered_at IS NULL
	RETURNING ` + directiveColumns
}

// directiveColumns is what both statements return, in the order take
// scans it.
const directiveColumns = `CAST(id AS TEXT), COALESCE(CAST(session_id AS TEXT), ''), action, COALESCE(reason, ''), degrade_to, grace_period_ms, payload`

// orderColumns is what takeOldest orders the pending directives by.
func orderColumns(d storage.Dialect) string {
	return `id, issued_at, ` + d.InsertionOrder("", "id") + ` AS position`
}

// notExpired is the term that leaves out the directives issued at or
// before $2, the moment storage.DirectiveLifetime ago.
const notExpired = ` AND issued_at > $2`

// pendingFor selects the undelivered directives addressed to one of
// sessions (a list of parameters), or to the flavor of the session $3
// with no session, that have not expired. The two are branches of a UNION ALL, not terms of an
// OR, for which SQLite reads every undelivered directive.
//
// Both branches search the index on session_id. The CAST keeps SQLite
// from the one on flavor, which it prefers while it has no statistics on
// the table: a directive for a session stores the flavor too, so that
// index leads to every directive pending in the flavor. On Postgres the
// CAST is a no-op.
func pendingFor(d storage.Dialect, sessions string) string {
	return `
			SELECT ` + orderColumns(d) + ` FROM directives
			WHERE session_id IN (` + sessions + `) AND delivered_at IS NULL` + notExpired + `
			UNION ALL
			SELECT ` + orderColumns(d) + ` FROM directives
			WHERE session_id IS NULL AND CAST(flavor AS TEXT) = (
				SELECT flavor FROM sessions WHERE session_id = $3
			)
			AND delivered_at IS NULL` + notExpired
}

// queryTakePendingForRun is queryTakePending for the session $3 and every
// session below it in the parent_session_id tree that is not closed. The
// walk goes through closed sessions, which may have open ones under them,
// and UNION, unlike UNION ALL, ends it should the parents form a cycle.
//
// The sub-agents' directives are a branch of their own too: Postgres does
// not use the index on session_id for an OR with an IN (subquery) term
// and reads at least every pending directive instead.
func queryTakePendingForRun(d storage.Dialect) string {
	return takeOldest(pendingFor(d, "$3") + `
			UNION ALL
			SELECT ` + orderColumns(d) + ` FROM directives
			WHERE session_id IN (
				WITH RECURSIVE below(session_id, state) AS (
					SELECT session_id, state FROM sessions WHERE parent_session_id = $3
					UNION
					SELECT s.session_id, s.state FROM sessions s
					JOIN below ON s.parent_session_id = below.session_id
				)
				SELECT session_id FROM below WHERE state <> 'closed'
			)
			AND delivered_at IS NULL` + notExpired)
}

// LookupPending returns the oldest undelivered directive for the sessions
// an event asks for: its own, sessionIDs[0], and any others it listed. It
// is one addressed to any of them, or one addressed to the first one's
// flavor with no session. Age alone decides between them. A row for
// another session of the same flavor is never returned, since that
// session's own lookup must take it, and neither is one older than
// storage.DirectiveLifetime, which has expired. Returns nil if none
// exist. Marks the directive as delivered atomically.
func (s *Store) LookupPending(ctx context.Context, sessionIDs []string) (*Directive, error) {
	if len(sessionIDs) == 0 || len(sessionIDs) > MaxLookupSessions {
		return nil, fmt.Errorf("lookup pending directive: %d sessions, want 1 to %d", len(sessionIDs), MaxLookupSessions)
	}
	args := append(make([]any, 0, len(sessionIDs)+2), lookupTimes()...)
	for _, id := range sessionIDs {
		// Lower case: the canonical form the SQLite CHECK enforces, and
		// the one Postgres' uuid type normalises to; the handlers accept
		// hex digits of either case.
		args = append(args, strings.ToLower(id))
	}
	return s.take(ctx, s.takePending[len(sessionIDs)-1], args, sessionIDs)
}

// LookupPendingForRun is LookupPending for a session and its sub-agents,
// at any depth, that are not closed: the oldest undelivered directive
// addressed to one of them, or to the session's flavor with no session.
// The directive names the session it was addressed to.
func (s *Store) LookupPendingForRun(ctx context.Context, sessionID string) (*Directive, error) {
	args := append(lookupTimes(), strings.ToLower(sessionID))
	return s.take(ctx, s.takePendingForRun, args, []string{sessionID})
}

// lookupTimes are the first two parameters of both statements: the moment
// of the delivery, and the one at or before which a directive that is
// still undelivered was issued too long ago.
func lookupTimes() []any {
	now := time.Now().UTC()
	return []any{now, now.Add(-storage.DirectiveLifetime)}
}

// take runs one of the store's statements and returns the directive it
// marked delivered, or nil when it marked none. asked is the sessions the
// caller named, its own first.
func (s *Store) take(ctx context.Context, query string, args []any, asked []string) (*Directive, error) {
	var (
		d       Directive
		payload []byte
	)
	err := s.db.QueryRowContext(ctx, query, args...).
		Scan(&d.ID, &d.SessionID, &d.Action, &d.Reason, &d.DegradeTo, &d.GracePeriodMs, &payload)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("lookup pending directive: %w", err)
	}
	d.SessionID = asAsked(d.SessionID, asked)
	if payload != nil {
		raw := json.RawMessage(payload)
		d.Payload = &raw
	}
	return &d, nil
}

// asAsked is the taken row's session in the spelling the caller used for
// it, so a client can compare it with the ids it sent, or as stored when
// the caller did not name it. A row addressed to a flavor names no session
// and belongs to the first one.
func asAsked(rowSession string, sessionIDs []string) string {
	for _, id := range sessionIDs {
		if strings.EqualFold(id, rowSession) {
			return id
		}
	}
	if rowSession != "" {
		return rowSession
	}
	return sessionIDs[0]
}
