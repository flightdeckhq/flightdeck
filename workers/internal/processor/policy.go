package processor

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

const (
	blockThresholdPct = 100

	// policyCacheTTL is how long a policy read from the database is
	// used before it is read again, and so how long an edited or deleted
	// policy can stay in force. Policies are edited by hand and rarely;
	// five minutes spares a busy fleet the reads.
	policyCacheTTL = 5 * time.Minute

	// absentPolicyTTL is how long "this scope has no policy" is
	// remembered. It bounds how long a policy created for a running
	// agent waits to apply, and that agent may be the one overspending,
	// so it is much shorter than policyCacheTTL; at 30 seconds a scope
	// without a policy still costs one indexed read per window, not one
	// per call.
	absentPolicyTTL = 30 * time.Second
)

// CachedPolicy holds one scope's policy, or that the scope has none,
// with its load timestamp for TTL expiry.
type CachedPolicy struct {
	absent       bool // the scope has no policy; the limits are unset
	TokenLimit   *int64
	WarnAtPct    *int
	DegradeAtPct *int
	DegradeTo    *string
	BlockAtPct   *int
	LoadedAt     time.Time
}

func (cp *CachedPolicy) fresh(now time.Time) bool {
	ttl := policyCacheTTL
	if cp.absent {
		ttl = absentPolicyTTL
	}
	return now.Sub(cp.LoadedAt) < ttl
}

// PolicyEvaluator checks token thresholds after each post_call event.
// Uses an in-memory cache, one entry per scope and scope value, to avoid
// per-event policy queries; entries expire after policyCacheTTL or
// absentPolicyTTL.
// Its SQL is the common subset of both dialects: reads run on the
// database's read handle, the directive insert on the writer.
type PolicyEvaluator struct {
	db      *storage.DB
	cache   map[string]*CachedPolicy
	sweptAt time.Time // when expired entries were last removed
	cacheMu sync.RWMutex
	fired   map[string]map[string]bool // session_id -> directive_type -> fired
	firedMu sync.RWMutex

	// now and query are the clock and the policy read; tests replace
	// them to move time and to count reads.
	now   func() time.Time
	query func(ctx context.Context, scope, scopeValue string) (*CachedPolicy, error)
}

// NewPolicyEvaluator creates a PolicyEvaluator with an empty cache.
func NewPolicyEvaluator(db *storage.DB) *PolicyEvaluator {
	pe := &PolicyEvaluator{
		db:    db,
		cache: make(map[string]*CachedPolicy),
		fired: make(map[string]map[string]bool),
		now:   time.Now,
	}
	pe.query = pe.queryPolicy
	return pe
}

func policyKey(scope, scopeValue string) string { return scope + ":" + scopeValue }

// InvalidateCache removes what is cached for a flavor and for the org.
func (pe *PolicyEvaluator) InvalidateCache(flavor string) {
	pe.cacheMu.Lock()
	defer pe.cacheMu.Unlock()
	delete(pe.cache, policyKey("flavor", flavor))
	delete(pe.cache, policyKey("org", ""))
}

// ForgetSession drops all per-session state (the fired-directives set
// and the session-scoped policy cache entry) when a session closes.
// Without this, the fired map is keyed on unbounded session_id values
// and never shrinks, so a flood of distinct session ids -- which an
// attacker on the message bus can manufacture -- grows it without limit
// (memory-exhaustion DoS). Called from the session_end path.
func (pe *PolicyEvaluator) ForgetSession(sessionID string) {
	pe.firedMu.Lock()
	delete(pe.fired, sessionID)
	pe.firedMu.Unlock()

	pe.cacheMu.Lock()
	delete(pe.cache, policyKey("session", sessionID))
	pe.cacheMu.Unlock()
}

// getPolicy returns the effective policy for a session: the most
// specific one that exists, in the order session, flavor, org, or nil
// when no scope has one. A scope that is not cached is read before a
// wider scope is considered, so a cached org policy never hides a flavor
// or session policy. A failed read is returned rather than taken for
// "no policy", which would put the wider scope's limits on the session.
func (pe *PolicyEvaluator) getPolicy(ctx context.Context, flavor, sessionID string) (*CachedPolicy, error) {
	for _, s := range []struct{ scope, value string }{
		{"session", sessionID},
		{"flavor", flavor},
		{"org", ""},
	} {
		if s.value == "" && s.scope != "org" {
			continue
		}
		policy, err := pe.scopePolicy(ctx, s.scope, s.value)
		if err != nil {
			return nil, err
		}
		if !policy.absent {
			return policy, nil
		}
	}
	return nil, nil
}

// scopePolicy returns one scope's entry, from the cache while it is
// fresh and from the database otherwise.
func (pe *PolicyEvaluator) scopePolicy(ctx context.Context, scope, scopeValue string) (*CachedPolicy, error) {
	key := policyKey(scope, scopeValue)
	pe.cacheMu.RLock()
	cached, ok := pe.cache[key]
	pe.cacheMu.RUnlock()
	if ok && cached.fresh(pe.now()) {
		return cached, nil
	}
	policy, err := pe.query(ctx, scope, scopeValue)
	if err != nil {
		return nil, err
	}
	policy.LoadedAt = pe.now()
	pe.cacheMu.Lock()
	defer pe.cacheMu.Unlock()
	pe.sweepExpired(policy.LoadedAt)
	pe.cache[key] = policy
	return policy, nil
}

// sweepExpired removes expired entries, at most once per
// absentPolicyTTL. Every session and flavor that makes a call gets an
// entry, and a session that never ends is never forgotten by
// ForgetSession, so without the sweep the cache would only grow. The
// caller holds cacheMu.
func (pe *PolicyEvaluator) sweepExpired(now time.Time) {
	if now.Sub(pe.sweptAt) < absentPolicyTTL {
		return
	}
	pe.sweptAt = now
	for key, cached := range pe.cache {
		if !cached.fresh(now) {
			delete(pe.cache, key)
		}
	}
}

// queryPolicy reads one scope's policy, or an absent one when the scope
// has none.
func (pe *PolicyEvaluator) queryPolicy(ctx context.Context, scope, scopeValue string) (*CachedPolicy, error) {
	var cp CachedPolicy
	err := pe.db.Reader().QueryRowContext(ctx, `
		SELECT token_limit, warn_at_pct, degrade_at_pct, degrade_to, block_at_pct
		FROM token_policies WHERE scope = $1 AND scope_value = $2
	`, scope, scopeValue).Scan(
		&cp.TokenLimit, &cp.WarnAtPct, &cp.DegradeAtPct, &cp.DegradeTo, &cp.BlockAtPct,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return &CachedPolicy{absent: true}, nil
	}
	if err != nil {
		return nil, fmt.Errorf("read the %s policy: %w", scope, err)
	}
	return &cp, nil
}

// HasFired checks if a directive type has already fired for a session.
//
// Deprecated for production use. This + MarkFired form a TOCTOU
// pair — if two goroutines run HasFired/MarkFired concurrently they
// can both observe “false“ and both fire. Use [CheckAndMarkFired]
// for atomic check-and-set. Retained as exported only for tests
// that legitimately need to inspect or seed firing state without
// triggering the atomic semantics.
func (pe *PolicyEvaluator) HasFired(sessionID, directiveType string) bool {
	pe.firedMu.RLock()
	defer pe.firedMu.RUnlock()
	if m, ok := pe.fired[sessionID]; ok {
		return m[directiveType]
	}
	return false
}

// MarkFired records that a directive type has fired for a session.
//
// Deprecated for production use. Production code MUST use
// [CheckAndMarkFired] for atomic check-and-set. Retained only for
// tests that need to seed firing state.
func (pe *PolicyEvaluator) MarkFired(sessionID, directiveType string) {
	pe.firedMu.Lock()
	defer pe.firedMu.Unlock()
	if pe.fired[sessionID] == nil {
		pe.fired[sessionID] = make(map[string]bool)
	}
	pe.fired[sessionID][directiveType] = true
}

// CheckAndMarkFired atomically checks if a directive type has fired and marks it.
// Returns true if the caller should fire the directive (was not previously fired).
// This avoids the TOCTOU race between separate HasFired/MarkFired calls.
func (pe *PolicyEvaluator) CheckAndMarkFired(sessionID, directiveType string) bool {
	pe.firedMu.Lock()
	defer pe.firedMu.Unlock()
	if pe.fired[sessionID] == nil {
		pe.fired[sessionID] = make(map[string]bool)
	}
	if pe.fired[sessionID][directiveType] {
		return false
	}
	pe.fired[sessionID][directiveType] = true
	return true
}

// Evaluate checks the session's token usage against the effective policy.
// Writes warn, degrade, or shutdown directives to the directives table.
func (pe *PolicyEvaluator) Evaluate(ctx context.Context, sessionID string) error {
	var tokensUsed int
	var flavor string
	err := pe.db.Reader().QueryRowContext(ctx, `
		SELECT tokens_used, flavor FROM sessions WHERE session_id = $1
	`, sessionID).Scan(&tokensUsed, &flavor)
	if err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return nil
		}
		return err
	}

	policy, err := pe.getPolicy(ctx, flavor, sessionID)
	if err != nil {
		return err
	}
	if policy == nil || policy.TokenLimit == nil || *policy.TokenLimit <= 0 {
		return nil
	}

	limit := *policy.TokenLimit
	// Multiply before divide preserves precision but
	// is safe from overflow at any realistic input. tokensUsed is
	// the per-session running total (int from sessions table), and
	// int64.Max is ~9.2e18, so tokensUsed would need to exceed
	// ~9.2e16 (two orders of magnitude beyond any conceivable LLM
	// session) before the multiplication overflows int64. The DB
	// column itself caps at INT (2.1e9) so the mul is always safe.
	pctUsed := (int64(tokensUsed) * 100) / limit

	// Check block threshold
	blockPct := int64(blockThresholdPct)
	if policy.BlockAtPct != nil {
		blockPct = int64(*policy.BlockAtPct)
	}
	if pctUsed >= blockPct {
		return pe.writeStop(ctx, sessionID)
	}

	// Check degrade threshold (fire-once per session, atomic check-and-mark)
	if policy.DegradeAtPct != nil && pctUsed >= int64(*policy.DegradeAtPct) {
		if pe.CheckAndMarkFired(sessionID, "degrade") {
			return pe.writeDirective(ctx, sessionID, flavor, "degrade", "token_budget_degrade", policy.DegradeTo)
		}
	}

	// Check warn threshold (fire-once per session, atomic check-and-mark)
	if policy.WarnAtPct != nil && pctUsed >= int64(*policy.WarnAtPct) {
		if pe.CheckAndMarkFired(sessionID, "warn") {
			return pe.writeDirective(ctx, sessionID, flavor, "warn", "token_budget_warning", nil)
		}
	}

	return nil
}

// writeStopSQL stores a stop for the session $1 unless one is pending for
// it, whoever issued that one. A delivered stop does not count: the
// session went on calling, so it is told again. Nor does one issued at or
// before $2, which has expired and will never be delivered. The writing statement
// makes the check itself; two worker replicas running it for one session
// at the same moment can still both write, which costs that session one
// stop more.
const writeStopSQL = `
	INSERT INTO directives (session_id, flavor, action, reason, issued_by)
	SELECT s.session_id, s.flavor, 'shutdown', 'token_budget_exceeded', 'policy_evaluator'
	FROM sessions s
	WHERE s.session_id = $1
	  AND NOT EXISTS (
		SELECT 1 FROM directives d
		WHERE d.session_id = s.session_id AND d.action = 'shutdown'
		  AND d.delivered_at IS NULL AND d.issued_at > $2
	  )`

// writeStop tells a session past its block threshold to stop. It runs for
// every call past the threshold.
func (pe *PolicyEvaluator) writeStop(ctx context.Context, sessionID string) error {
	res, err := pe.db.ExecContext(ctx, writeStopSQL, sessionID,
		time.Now().UTC().Add(-storage.DirectiveLifetime))
	if err != nil {
		return err
	}
	if n, err := res.RowsAffected(); err != nil || n == 0 {
		return err
	}
	slog.Info("policy directive issued", "session_id", sessionID, "action", "shutdown", "reason", "token_budget_exceeded")
	return nil
}

// writeDirective stores a warn or a degrade. The caller writes each once
// per session (CheckAndMarkFired).
func (pe *PolicyEvaluator) writeDirective(
	ctx context.Context,
	sessionID, flavor, action, reason string,
	degradeTo *string,
) error {
	query := `INSERT INTO directives (session_id, flavor, action, reason, degrade_to, issued_by) VALUES ($1, $2, $3, $4, $5, 'policy_evaluator')`
	_, err := pe.db.ExecContext(ctx, query, sessionID, flavor, action, reason, degradeTo)
	if err != nil {
		return err
	}

	// Uncapped: action and reason are literals Evaluate picks, and the
	// session_id passed the consumer's check; none is payload text.
	slog.Info("policy directive issued", "session_id", sessionID, "action", action, "reason", reason)
	return nil
}
