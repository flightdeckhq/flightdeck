package writer

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

// twoSourceClientTypes are the clients whose sessions are described by
// two sources: the agent's own OpenTelemetry logs, exported after its
// session-end hook has run, and Flightdeck's hooks. Their late calls
// count by date (AddTokensByDate) and their context is merged key by
// key (MergeSessionContext). Every other client keeps the rules of
// AddTokensBeforeEnd and UpgradeSessionContext: old versions of the
// Claude Code plugin send a call again under a new id, which a
// comparison by date would count twice.
var twoSourceClientTypes = []string{"codex", "gemini_cli"}

// twoSourceClientsSQL is twoSourceClientTypes as an SQL list, so each
// statement also checks the client of the row it touches.
var twoSourceClientsSQL = "('" + strings.Join(twoSourceClientTypes, "', '") + "')"

// HasTwoSources reports whether clientType is described by both its own
// telemetry and Flightdeck's hooks.
func HasTwoSources(clientType string) bool {
	return slices.Contains(twoSourceClientTypes, clientType)
}

// ContextMerge says which side keeps a key that both the stored and the
// incoming context have.
type ContextMerge int

const (
	// KeepStored adds the keys the row lacks and changes none.
	KeepStored ContextMerge = iota
	// ReplaceStored writes every incoming key and keeps the others.
	ReplaceStored
)

// The Postgres merges: in a || b, b's value wins for a key in both.
var (
	mergeContextKeepStoredSQL = `
		UPDATE sessions
		SET context = $2::jsonb || COALESCE(context, '{}'::jsonb)
		WHERE session_id = $1::uuid AND client_type IN ` + twoSourceClientsSQL
	mergeContextReplaceStoredSQL = `
		UPDATE sessions
		SET context = COALESCE(context, '{}'::jsonb) || $2::jsonb
		WHERE session_id = $1::uuid AND client_type IN ` + twoSourceClientsSQL
)

// MergeSessionContext merges contextJSON (a JSON object) into the
// context of a two-source client's session, top-level key by key. Rows
// of other clients are left alone. Repeating a merge changes nothing.
func (w *Writer) MergeSessionContext(ctx context.Context, sessionID string, contextJSON []byte, merge ContextMerge) error {
	if len(contextJSON) == 0 {
		return nil
	}
	sessionID = canonicalUUID(sessionID)
	var err error
	if w.db.Backend == storage.SQLite {
		err = w.mergeSessionContextSQLite(ctx, sessionID, contextJSON, merge)
	} else {
		query := mergeContextKeepStoredSQL
		if merge == ReplaceStored {
			query = mergeContextReplaceStoredSQL
		}
		_, err = w.db.ExecContext(ctx, query, sessionID, string(contextJSON))
	}
	if err != nil {
		return fmt.Errorf("merge session context %s: %w", sessionID, err)
	}
	return nil
}

// mergeSessionContextSQLite reads, merges and writes the context in one
// write transaction, which holds the write lock from BEGIN. SQLite has
// no shallow merge of two documents: json_patch also merges nested
// objects and deletes keys whose value is null. Values are carried as
// raw JSON, so none is re-encoded as another number or type.
func (w *Writer) mergeSessionContextSQLite(ctx context.Context, sessionID string, contextJSON []byte, merge ContextMerge) error {
	tx, err := w.db.BeginTx(ctx, nil)
	if err != nil {
		return fmt.Errorf("begin: %w", err)
	}
	defer func() { _ = tx.Rollback() }()
	var storedJSON string
	err = tx.QueryRowContext(ctx, `
		SELECT COALESCE(context, '{}') FROM sessions
		WHERE session_id = $1 AND client_type IN `+twoSourceClientsSQL, sessionID).Scan(&storedJSON)
	if errors.Is(err, sql.ErrNoRows) {
		return nil
	}
	if err != nil {
		return err
	}
	var stored, incoming map[string]json.RawMessage
	if err := json.Unmarshal([]byte(storedJSON), &stored); err != nil {
		return fmt.Errorf("decode stored context: %w", err)
	}
	if err := json.Unmarshal(contextJSON, &incoming); err != nil {
		return fmt.Errorf("decode event context: %w", err)
	}
	merged := make(map[string]json.RawMessage, len(stored)+len(incoming))
	first, last := incoming, stored
	if merge == ReplaceStored {
		first, last = stored, incoming
	}
	for _, side := range []map[string]json.RawMessage{first, last} {
		for key, value := range side {
			merged[key] = value
		}
	}
	mergedJSON, err := json.Marshal(merged)
	if err != nil {
		return fmt.Errorf("encode merged context: %w", err)
	}
	if _, err := tx.ExecContext(ctx, `UPDATE sessions SET context = $2 WHERE session_id = $1`,
		sessionID, string(mergedJSON)); err != nil {
		return err
	}
	return tx.Commit()
}

// CallTiming says how a call's date compares with the end of its
// session's latest run.
type CallTiming int

const (
	// EndNotStored: the run has no stored end to compare with. The reaper
	// closed it, and its end carries the server's clock, or a release
	// that closed a row before it stored the end's event did.
	EndNotStored CallTiming = iota
	// BeforeEnd: the call is dated at or before the run's end.
	BeforeEnd
	// AfterEnd: the call is dated after it, or its date is unknown.
	AfterEnd
)

// callTimingSQL reads the session's latest stored start and latest
// stored end that its client sent, and compares $2, the call's date,
// with the end. The end is the latest run's only when no start is dated
// after it. The database compares the dates, so the call's has the
// stored end's precision. Both dates are the client's; ended_at, the
// server's clock, is not read. The %s is the event's close_reason,
// which tells an end the reaper wrote.
const callTimingSQL = `
	SELECT COALESCE(run_end IS NOT NULL AND (run_start IS NULL OR run_start <= run_end), false),
	       COALESCE($2 <= run_end, false)
	FROM (
	  SELECT max(CASE WHEN event_type = 'session_start' THEN occurred_at END) AS run_start,
	         max(CASE WHEN event_type = 'session_end' AND COALESCE(%s, '') <> 'orphan_timeout'
	                  THEN occurred_at END) AS run_end
	  FROM events
	  WHERE session_id = $1 AND event_type IN ('session_start', 'session_end')
	) AS run`

// CallTiming compares a call's date with the end of its session's
// latest run. A zero occurredAt (a timestamp that did not parse) is
// never before the end.
func (w *Writer) CallTiming(ctx context.Context, sessionID string, occurredAt time.Time) (CallTiming, error) {
	var stored, before bool
	err := w.db.Reader().QueryRowContext(ctx, w.q.callTiming, canonicalUUID(sessionID), timeParam(occurredAt)).
		Scan(&stored, &before)
	switch {
	case err != nil:
		return EndNotStored, fmt.Errorf("compare a call with the end of %s: %w", sessionID, err)
	case !stored:
		return EndNotStored, nil
	case before:
		return BeforeEnd, nil
	}
	return AfterEnd, nil
}

// AddTokensByDate adds the tokens of a call dated at or before its
// session's end (CallTiming) to a two-source client's session. The
// session's state and last_seen_at do not move. It returns whether the
// row matched. The state is not checked: a start that re-opens the
// session after the comparison does not take the call out of the run
// that ended.
func (w *Writer) AddTokensByDate(ctx context.Context, sessionID string, delta int) (bool, error) {
	res, err := w.db.ExecContext(ctx, `
		UPDATE sessions
		SET tokens_used = tokens_used + $1
		WHERE session_id = $2 AND client_type IN `+twoSourceClientsSQL, delta, canonicalUUID(sessionID))
	if err != nil {
		return false, fmt.Errorf("add tokens by date for %s: %w", sessionID, err)
	}
	return rowsAffected(res) == 1, nil
}
