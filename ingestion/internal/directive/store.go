// Package directive provides fast lookup for pending control-plane
// directives. It reads and marks directives through the storage
// boundary, so it runs on SQLite and Postgres alike: its one statement
// is the common subset of both dialects.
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
}

// NewStore creates a directive Store.
func NewStore(db *storage.DB) *Store {
	s := &Store{db: db}
	for i := range s.takePending {
		s.takePending[i] = queryTakePending(db.Dialect, i+1)
	}
	return s
}

// queryTakePending marks the oldest undelivered directive addressed to
// one of n sessions ($2 onwards), or to the first one's flavor with no
// session, delivered and returns it with the session it is addressed to
// (empty for a flavor's). It is one statement whatever n is: on SQLite every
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
		params[i] = "$" + strconv.Itoa(i+2)
	}
	return `
	UPDATE directives
	SET delivered_at = $1
	WHERE id = (
		SELECT id FROM directives
		WHERE (session_id IN (` + strings.Join(params, ", ") + `) OR (session_id IS NULL AND flavor = (
			SELECT flavor FROM sessions WHERE session_id = $2
		)))
		AND delivered_at IS NULL
		ORDER BY issued_at ASC, ` + d.InsertionOrder("", "id") + ` ASC
		LIMIT 1
	)
	AND delivered_at IS NULL
	RETURNING CAST(id AS TEXT), COALESCE(CAST(session_id AS TEXT), ''), action, COALESCE(reason, ''), degrade_to, grace_period_ms, payload`
}

// LookupPending returns the oldest undelivered directive for the sessions
// an event asks for: its own, sessionIDs[0], and any others it listed. It
// is one addressed to any of them, or one addressed to the first one's
// flavor with no session. Age alone decides between them. A row for
// another session of the same flavor is never returned, since that
// session's own lookup must take it. Returns nil if none exist. Marks the
// directive as delivered atomically.
func (s *Store) LookupPending(ctx context.Context, sessionIDs []string) (*Directive, error) {
	if len(sessionIDs) == 0 || len(sessionIDs) > MaxLookupSessions {
		return nil, fmt.Errorf("lookup pending directive: %d sessions, want 1 to %d", len(sessionIDs), MaxLookupSessions)
	}
	var (
		d       Directive
		payload []byte
	)
	args := make([]any, 0, len(sessionIDs)+1)
	args = append(args, time.Now().UTC())
	for _, id := range sessionIDs {
		// Lower case: the canonical form the SQLite CHECK enforces, and
		// the one Postgres' uuid type normalises to; the handlers accept
		// hex digits of either case.
		args = append(args, strings.ToLower(id))
	}
	err := s.db.QueryRowContext(ctx, s.takePending[len(sessionIDs)-1], args...).
		Scan(&d.ID, &d.SessionID, &d.Action, &d.Reason, &d.DegradeTo, &d.GracePeriodMs, &payload)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("lookup pending directive: %w", err)
	}
	d.SessionID = asAsked(d.SessionID, sessionIDs)
	if payload != nil {
		raw := json.RawMessage(payload)
		d.Payload = &raw
	}
	return &d, nil
}

// asAsked is the taken row's session in the spelling the caller used for
// it, so a client can compare it with the ids it sent. A row addressed to
// a flavor names no session and belongs to the first one.
func asAsked(rowSession string, sessionIDs []string) string {
	for _, id := range sessionIDs {
		if strings.EqualFold(id, rowSession) {
			return id
		}
	}
	return sessionIDs[0]
}
