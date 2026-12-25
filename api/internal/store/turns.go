package store

// Reads what a run's turns are built from (ARCHITECTURE.md, Turns of a
// run): its events with each call's cost, its sub-agent runs and what
// those spent. turns_build.go arranges the rows.

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strconv"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

const (
	// turnsMaxEvents is how many of a run's newest events its turns are
	// built from. Reading and pricing 20,000 takes about 0.1 s on SQLite,
	// so a run past it, a daemon up for weeks, still answers quickly.
	turnsMaxEvents = 20000
	// turnsMaxNodes is how many rows one answer holds: about a megabyte
	// of JSON, and more rows than a drawer can usefully show.
	turnsMaxNodes = 2000
	// turnsMaxChildren is how many sub-agent runs are considered, newest
	// first. Finding 5,000 and what is below them takes about 0.2 s on
	// Postgres; a run with more is a daemon, whose newest ones matter.
	turnsMaxChildren = 5000
	// turnsDefaultLimit is a page of turns when the caller names no size:
	// a screenful of closed turns in the run drawer.
	turnsDefaultLimit = 20
	// TurnsMaxLimit is the largest page a caller may ask for, and the
	// handler refuses a larger one. Past it the sub-agents of most of a run
	// are priced for one answer.
	TurnsMaxLimit = 50
)

// ErrTurnNotFound is returned by GetSessionTurns when Before or Turn names
// no turn of the run.
var ErrTurnNotFound = errors.New("turn not found")

// TurnsParams selects a page of a run's turns.
type TurnsParams struct {
	SessionID string
	// Limit is how many turns: turnsDefaultLimit when zero or less, at
	// most TurnsMaxLimit.
	Limit int
	// Before is the key of the oldest turn the caller holds: the page is
	// the turns before it. Empty for the newest page.
	Before string
	// Turn is the key of the one turn to return. It wins over Before.
	Turn string
}

// TurnTotals is what a set of model calls used. CostUSD counts the metered
// calls that have a price or a reported cost, and is 0 when there are none.
type TurnTotals struct {
	TokensInput         int64   `json:"tokens_input"`
	TokensOutput        int64   `json:"tokens_output"`
	TokensCacheRead     int64   `json:"tokens_cache_read"`
	TokensCacheCreation int64   `json:"tokens_cache_creation"`
	TokensReasoning     int64   `json:"tokens_reasoning"`
	TokensTotal         int64   `json:"tokens_total"`
	CostUSD             float64 `json:"cost_usd"`
}

func (t *TurnTotals) add(o TurnTotals) {
	t.TokensInput += o.TokensInput
	t.TokensOutput += o.TokensOutput
	t.TokensCacheRead += o.TokensCacheRead
	t.TokensCacheCreation += o.TokensCacheCreation
	t.TokensReasoning += o.TokensReasoning
	t.TokensTotal += o.TokensTotal
	t.CostUSD += o.CostUSD
}

// SessionTurns is a page of a run's turns, newest first.
type SessionTurns struct {
	SessionID string `json:"session_id"`
	// TurnCount is how many turns the events read make, the group of
	// events without a turn included.
	TurnCount int `json:"turn_count"`
	// HasMore is true when the run has turns older than this page's.
	HasMore bool `json:"has_more"`
	// EventsCutBefore is the time of the oldest event read, when the run
	// has more events than are read; null otherwise.
	EventsCutBefore *time.Time `json:"events_cut_before"`
	// Totals is the run's own calls, over the events read.
	Totals TurnTotals `json:"totals"`
	// PartialEstimate, ModelsUnpriced and BillingModes say what the costs
	// leave out, over the run's own calls and the sub-agent rows returned.
	PartialEstimate bool     `json:"partial_estimate"`
	ModelsUnpriced  []string `json:"models_unpriced"`
	BillingModes    []string `json:"billing_modes"`
	Turns           []Turn   `json:"turns"`
}

// Turn is everything one prompt, or one top-level run of an agent
// framework, caused in a run.
type Turn struct {
	Key string `json:"key"`
	// Source is "reported" (the events carry the turn's id), "inferred"
	// (it began at a stored prompt) or "none" (events without a turn).
	Source string `json:"source"`
	// Partial is true when older events of the turn were not read.
	Partial bool `json:"partial"`
	// Number counts from 1, the oldest turn; null when the run's oldest
	// events were not read.
	Number     *int      `json:"number"`
	StartedAt  time.Time `json:"started_at"`
	EndedAt    time.Time `json:"ended_at"`
	DurationMs int64     `json:"duration_ms"`
	ModelCalls int       `json:"model_calls"`
	// ToolCalls counts a tool_call and the mcp_tool_call that ran it once.
	ToolCalls    int `json:"tool_calls"`
	Errors       int `json:"errors"`
	PolicyEvents int `json:"policy_events"`
	// Totals is this run's calls in the turn, SubAgentTotals what its
	// sub-agents, and everything below them, spent in it.
	Totals         TurnTotals `json:"totals"`
	SubAgentTotals TurnTotals `json:"sub_agent_totals"`
	// NodesOmitted is how many older rows of the turn Nodes leaves out.
	NodesOmitted int `json:"nodes_omitted"`
	// Nodes is the turn's rows, oldest first, linked by ParentID.
	Nodes []TurnNode `json:"nodes"`
}

// TurnNode is one row of a turn: an event ("event") or a sub-agent run
// ("run"). It names its fields one by one and never carries an event's
// payload, so no captured text travels with it.
type TurnNode struct {
	Kind string `json:"kind"`
	// ID is the event's id, or run:<session id>:<turn key> on a run row.
	ID        string `json:"id"`
	SessionID string `json:"session_id"`
	// ParentID is the ID of another row of the turn; null on the turn.
	ParentID   *string   `json:"parent_id"`
	EventType  *string   `json:"event_type"`
	StartedAt  time.Time `json:"started_at"`
	OccurredAt time.Time `json:"occurred_at"`
	LatencyMs  *int64    `json:"latency_ms"`
	Model      *string   `json:"model"`
	ToolName   *string   `json:"tool_name"`
	ServerName *string   `json:"server_name"`
	// Tokens, BillingMode and CostUSD are null on a row that is not a
	// model call; CostUSD also when the call is not metered or unpriced.
	TokensInput         *int64   `json:"tokens_input"`
	TokensOutput        *int64   `json:"tokens_output"`
	TokensCacheRead     *int64   `json:"tokens_cache_read"`
	TokensCacheCreation *int64   `json:"tokens_cache_creation"`
	TokensReasoning     *int64   `json:"tokens_reasoning"`
	BillingMode         *string  `json:"billing_mode"`
	CostUSD             *float64 `json:"cost_usd"`
	TTFTMs              *int64   `json:"ttft_ms"`
	StopReason          *string  `json:"stop_reason"`
	ErrorType           *string  `json:"error_type"`
	ErrorClass          *string  `json:"error_class"`
	Signal              *string  `json:"signal"`
	// SignalData holds a fixed few keys per signal (turnSignalKeys), never
	// what a user typed or a tool was given.
	SignalData map[string]any `json:"signal_data"`
	// ThresholdPct is the budget share a token policy event fired at.
	ThresholdPct    *int64   `json:"threshold_pct"`
	DirectiveAction *string  `json:"directive_action"`
	DirectiveStatus *string  `json:"directive_status"`
	HasContent      bool     `json:"has_content"`
	Run             *TurnRun `json:"run"`
}

// TurnRun is the sub-agent run a "run" row stands for.
type TurnRun struct {
	AgentName *string    `json:"agent_name"`
	AgentRole *string    `json:"agent_role"`
	State     string     `json:"state"`
	StartedAt time.Time  `json:"started_at"`
	EndedAt   *time.Time `json:"ended_at"`
	// ChildCount is how many sub-agent runs it started itself.
	ChildCount int `json:"child_count"`
	// Continued is true when the run first worked in an earlier turn.
	Continued bool `json:"continued"`
	// TurnKey is this turn's key in the sub-agent's own turns; null when
	// none of its own events carry the turn's id.
	TurnKey *string `json:"turn_key"`
	// Totals is what the run and every run below it spent in the turn.
	Totals TurnTotals `json:"totals"`
}

// turnSignalKeys lists, per signal, the signal_data keys a turn's row
// returns: those the dashboard's one-line description of the signal reads.
// signal_data can hold captured tool input (command, query, pattern,
// prompt, file_path), which must be on no list; a signal that is not here
// returns none of its keys.
var turnSignalKeys = map[string][]string{
	"context_compaction_started": {"trigger"},
	"context_compacted":          {"trigger"},
	"model_switched":             {"from_model", "to_model", "source"},
	"notification":               {"notification_type"},
	"permission_requested":       {"tool_name"},
	"permission_denied":          {"tool_name", "reason"},
	"command_expanded":           {"command_name", "expansion_type"},
	"skill_command_requested":    {"command_name", "tool_name"},
	"task_created":               {"teammate_name"},
	"task_completed":             {"teammate_name"},
	"teammate_idle":              {"teammate_name"},
	"cwd_changed":                {"new_cwd"},
	"directory_added":            {"directory"},
	"config_changed":             {"source"},
	"agent_handoff":              {"from", "to"},
	"guardrail_tripwire":         {"guardrail", "kind"},
	"elicitation_requested":      {"mcp_server", "action"},
	"elicitation_responded":      {"mcp_server", "action"},
	"turn_ended": {
		"outcome", "interrupted_by", "reason",
		// Figures of the whole turn, from a source that is told them.
		"is_error", "duration_ms", "model_turns", "cost_reported",
	},
}

// turnSignalData cuts a stored signal_data document to the keys
// turnSignalKeys lists for signal; nil when none is left.
func turnSignalData(signal, raw *string) map[string]any {
	if signal == nil || raw == nil {
		return nil
	}
	keys := turnSignalKeys[*signal]
	if len(keys) == 0 {
		return nil
	}
	var data map[string]any
	if err := json.Unmarshal([]byte(*raw), &data); err != nil {
		return nil
	}
	var out map[string]any
	for _, key := range keys {
		switch v := data[key].(type) {
		case string, float64, bool:
			if out == nil {
				out = map[string]any{}
			}
			out[key] = v
		}
	}
	return out
}

// turnNumber reads a number the payload holds, as text, rounded; nil when
// it is absent or not a number. The text is parsed here and not cast in
// the query, so one odd row cannot fail the whole read.
func turnNumber(text *string) *int64 {
	if text == nil {
		return nil
	}
	f, err := strconv.ParseFloat(*text, 64)
	if err != nil || math.IsNaN(f) || math.Abs(f) > math.MaxInt32 {
		return nil
	}
	n := int64(math.Round(f))
	return &n
}

// turnRowsWhere keeps the events of e that are rows of a turn: not the
// lifecycle and MCP attachment events, and not the sensor's own pre_call,
// whose call follows it with the same facts. Only the sensor sends
// estimated_via; a pre_call without it is a prompt a user submitted.
func turnRowsWhere(d storage.Dialect) string {
	return `e.event_type NOT IN ('session_start', 'session_end', 'mcp_server_attached', 'mcp_server_name_changed')
		AND NOT (e.event_type = 'pre_call' AND ` + d.JSONText("e.payload", "estimated_via") + ` IS NOT NULL)`
}

// turnBillingSQL is the billing mode of a call e, NULL for other events.
func turnBillingSQL() string {
	return "CASE WHEN " + costEventFilter + " THEN " + effectiveBillingSQL + " END"
}

// turnCostSQL is one event's cost: NULL unless it is a metered call with a
// price or a reported cost. costRowSQL alone gives an unmetered call 0,
// which a sum wants and a single row must not show.
func (s *Store) turnCostSQL() string {
	return "CASE WHEN " + costEventFilter + " AND " + effectiveBillingSQL + " = 'metered' THEN " +
		costRowSQL(s.d, CurrentPricingSettings()) + " END"
}

// turnUnpricedSQL is 1 for a call with neither a price nor a reported cost.
// Whether the price counts is for the reader: only a metered call is
// unpriced.
const turnUnpricedSQL = "CASE WHEN " + costEventFilter + " AND e.cost_reported IS NULL AND mp.model_id IS NULL THEN 1 ELSE 0 END"

// turnEventsSQL reads a run's newest events ($1, at most $2), newest first.
func (s *Store) turnEventsSQL() string {
	text := func(path ...string) string { return s.d.JSONText("e.payload", path...) }
	return `
		SELECT CAST(e.id AS TEXT), e.event_type, e.occurred_at, e.latency_ms, e.model, e.tool_name, e.has_content,
		       e.tokens_input, e.tokens_output, e.tokens_total, e.tokens_cache_read,
		       e.tokens_cache_creation, e.tokens_reasoning,
		       CASE WHEN ` + costEventFilter + ` THEN 1 ELSE 0 END,
		       ` + turnBillingSQL() + `,
		       CAST(` + s.turnCostSQL() + ` AS DOUBLE PRECISION),
		       ` + turnUnpricedSQL + `,
		       ` + text("turn_id") + `, ` + text("originating_event_id") + `,
		       ` + text("provider_metadata", "request_id") + `,
		       ` + text("duration_ms") + `, ` + text("server_name") + `,
		       ` + text("streaming", "ttft_ms") + `, ` + text("stop_reason") + `,
		       ` + text("error", "error_type") + `, ` + text("error", "error_class") + `,
		       ` + text("signal") + `, ` + text("signal_data") + `, ` + text("threshold_pct") + `,
		       ` + text("directive_action") + `, ` + text("directive_status") + `
		FROM events e ` + s.q.priceJoin() + `
		WHERE e.session_id = $1 AND ` + turnRowsWhere(s.d) + `
		ORDER BY e.occurred_at DESC, e.id DESC
		LIMIT $2`
}

// turnChildrenSQL reads the runs a run started ($1), the newest $2.
func (s *Store) turnChildrenSQL() string {
	return `
		SELECT CAST(session_id AS TEXT), agent_name, agent_role, state, started_at, ended_at
		FROM sessions
		WHERE parent_session_id = $1 AND session_id <> $1
		ORDER BY started_at DESC, session_id DESC
		LIMIT $2`
}

// turnStartsSQL reads the session_start events of the runs in the array $1.
// It is a statement of its own, with the ids as an argument, for the reason
// turnSpendSQL is: joined to the runs, Postgres reads every event once a
// few hundred are asked for; as an argument, only at some thousands, when
// that is the cheaper way. The CASE keeps the event type out of the index
// choice: SQLite without planner statistics would otherwise read every
// session_start of the database.
func (s *Store) turnStartsSQL() string {
	return `
		SELECT CAST(e.session_id AS TEXT), CAST(e.id AS TEXT), e.occurred_at,
		       ` + s.d.JSONText("e.payload", "turn_id") + `, ` + s.d.JSONText("e.payload", "originating_event_id") + `
		FROM events e
		WHERE ` + s.d.InUUIDArray("e.session_id", "$1") + `
		  AND CASE WHEN e.event_type = 'session_start' THEN 1 ELSE 0 END = 1`
}

// turnDescendantsSQL walks from the runs in the array $1 to every run below
// each, with the time of each run's last event. UNION, not UNION ALL, ends
// a loop in the parent links, and the run the turns are of ($2) is never
// one of its own descendants.
func (s *Store) turnDescendantsSQL() string {
	return `
		WITH RECURSIVE below(root, id, parent) AS (
			SELECT s.session_id, s.session_id, s.parent_session_id
			FROM sessions s WHERE ` + s.d.InUUIDArray("s.session_id", "$1") + `
			UNION
			SELECT b.root, s.session_id, s.parent_session_id
			FROM below b JOIN sessions s ON s.parent_session_id = b.id
			WHERE s.session_id <> $2
		)
		SELECT CAST(b.root AS TEXT), CAST(b.id AS TEXT), CAST(b.parent AS TEXT),
		       (SELECT MAX(e.occurred_at) FROM events e WHERE e.session_id = b.id)
		FROM below b`
}

// turnSpendSQL sums what the runs in the array $1 did, per run, turn id,
// model and billing mode. The ids are an argument on purpose: joined to the
// recursive walk that finds them, Postgres cannot tell how few there are
// and reads the whole events table. For some thousands of ids it still
// does, as the cheaper way.
func (s *Store) turnSpendSQL() string {
	sum := func(col string) string {
		return "CAST(COALESCE(SUM(CASE WHEN " + costEventFilter + " THEN " + col + " END), 0) AS BIGINT)"
	}
	return `
		SELECT CAST(e.session_id AS TEXT), ` + s.d.JSONText("e.payload", "turn_id") + `, e.model, ` + turnBillingSQL() + `,
		       MIN(e.occurred_at), MAX(e.occurred_at),
		       ` + sum("e.tokens_input") + `, ` + sum("e.tokens_output") + `, ` + sum("e.tokens_cache_read") + `,
		       ` + sum("e.tokens_cache_creation") + `, ` + sum("e.tokens_reasoning") + `, ` + sum("e.tokens_total") + `,
		       CAST(COALESCE(SUM(` + s.turnCostSQL() + `), 0) AS DOUBLE PRECISION),
		       SUM(` + turnUnpricedSQL + `)
		FROM events e ` + s.q.priceJoin() + `
		WHERE ` + s.d.InUUIDArray("e.session_id", "$1") + ` AND ` + turnRowsWhere(s.d) + `
		GROUP BY 1, 2, 3, 4`
}

// GetSessionTurns returns a page of a run's turns, newest first; nil when
// the run does not exist, and ErrTurnNotFound when Before or Turn names no
// turn of it.
func (s *Store) GetSessionTurns(ctx context.Context, params TurnsParams) (*SessionTurns, error) {
	runID := uuidArg(params.SessionID)
	limit := params.Limit
	if limit <= 0 {
		limit = turnsDefaultLimit
	}
	limit = min(limit, TurnsMaxLimit)

	tx, err := s.readTx(ctx)
	if err != nil {
		return nil, fmt.Errorf("turns of %s: %w", runID, err)
	}
	defer func() { _ = tx.Rollback() }()

	var one int
	err = tx.QueryRowContext(ctx, `SELECT 1 FROM sessions WHERE session_id = $1`, runID).Scan(&one)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("turns of %s: %w", runID, err)
	}
	events, err := s.turnEvents(ctx, tx, runID)
	if err != nil {
		return nil, fmt.Errorf("turns of %s: events: %w", runID, err)
	}
	cut := len(events) > turnsMaxEvents
	if cut {
		events = events[:turnsMaxEvents]
	}
	children, err := s.turnChildren(ctx, tx, runID)
	if err != nil {
		return nil, fmt.Errorf("turns of %s: sub-agents: %w", runID, err)
	}

	tree := arrangeTurns(runID, events, children, cut)
	page, err := tree.page(params.Before, params.Turn, limit)
	if err != nil {
		return nil, err
	}
	spend, err := s.turnSpend(ctx, tx, tree.activeChildren(page))
	if err != nil {
		return nil, fmt.Errorf("turns of %s: sub-agents' spend: %w", runID, err)
	}
	return tree.render(page, spend), nil
}

// turnEvents reads the run's newest events, one more than turnsMaxEvents
// when it has more.
func (s *Store) turnEvents(ctx context.Context, tx *sql.Tx, runID string) ([]*turnEvent, error) {
	rows, err := tx.QueryContext(ctx, s.turnEventsSQL(), runID, turnsMaxEvents+1)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	var events []*turnEvent
	for rows.Next() {
		var (
			e                                turnEvent
			isCall, unpriced                 int
			duration, ttft, signalData, pct  *string
			input, output, total, read       *int64
			creation, reasoning, eventMillis *int64
		)
		if err := rows.Scan(
			&e.id, &e.eventType, &e.occurredAt, &eventMillis, &e.model, &e.toolName, &e.hasContent,
			&input, &output, &total, &read, &creation, &reasoning,
			&isCall, &e.billing, &e.cost, &unpriced,
			&e.turnID, &e.originatingID, &e.requestID,
			&duration, &e.serverName, &ttft, &e.stopReason,
			&e.errorType, &e.errorClass,
			&e.signal, &signalData, &pct,
			&e.directiveAction, &e.directiveStatus,
		); err != nil {
			return nil, err
		}
		e.occurredAt = e.occurredAt.UTC()
		e.isCall = isCall == 1
		e.unpriced = unpriced == 1
		e.latencyMs = eventMillis
		if e.latencyMs == nil && isTurnTool(e.eventType) {
			// An MCP operation reports its time only here.
			e.latencyMs = turnNumber(duration)
		}
		if e.isCall {
			e.tokensInput, e.tokensOutput, e.tokensTotal = input, output, total
			e.tokensCacheRead, e.tokensCacheCreation, e.tokensReasoning = read, creation, reasoning
		}
		e.ttftMs, e.thresholdPct = turnNumber(ttft), turnNumber(pct)
		e.signalData = turnSignalData(e.signal, signalData)
		events = append(events, &e)
	}
	return events, rows.Err()
}

// turnChildren reads the run's sub-agent runs with their starts, and the
// runs below each.
func (s *Store) turnChildren(ctx context.Context, tx *sql.Tx, runID string) ([]*turnChild, error) {
	byID := map[string]*turnChild{}
	var children []*turnChild
	var ids []string
	err := queryEach(ctx, tx, s.turnChildrenSQL(), []any{runID, turnsMaxChildren}, func(rows *sql.Rows) error {
		var c turnChild
		var endedAt storage.Time
		if err := rows.Scan(&c.id, &c.agentName, &c.agentRole, &c.state, &c.startedAt, &endedAt); err != nil {
			return err
		}
		c.startedAt = c.startedAt.UTC()
		if endedAt.Valid {
			t := endedAt.Time.UTC()
			c.endedAt = &t
		}
		byID[c.id] = &c
		children = append(children, &c)
		ids = append(ids, c.id)
		return nil
	})
	if err != nil || len(ids) == 0 {
		return children, err
	}
	err = queryEach(ctx, tx, s.turnStartsSQL(), []any{s.d.ArrayArg(ids)}, func(rows *sql.Rows) error {
		var id string
		var start turnStart
		if err := rows.Scan(&id, &start.id, &start.at, &start.turnID, &start.originatingID); err != nil {
			return err
		}
		start.at = start.at.UTC()
		byID[id].starts = append(byID[id].starts, start)
		return nil
	})
	if err != nil {
		return nil, err
	}
	err = queryEach(ctx, tx, s.turnDescendantsSQL(), []any{s.d.ArrayArg(ids), runID}, func(rows *sql.Rows) error {
		var root, id string
		var parent *string
		var last storage.Time
		if err := rows.Scan(&root, &id, &parent, &last); err != nil {
			return err
		}
		c := byID[root]
		c.runs = append(c.runs, id)
		if id != root && parent != nil && *parent == root {
			c.childCount++
		}
		if last.Valid && last.Time.After(c.lastEvent) {
			c.lastEvent = last.Time.UTC()
		}
		return nil
	})
	return children, err
}

// turnSpend reads what each of children, and every run below it, spent.
func (s *Store) turnSpend(ctx context.Context, tx *sql.Tx, children []*turnChild) ([]turnSpendRow, error) {
	var ids []string
	owner := map[string]*turnChild{}
	for _, c := range children {
		for _, id := range c.runs {
			ids = append(ids, id)
			owner[id] = c
		}
	}
	if len(ids) == 0 {
		return nil, nil
	}
	var spend []turnSpendRow
	err := queryEach(ctx, tx, s.turnSpendSQL(), []any{s.d.ArrayArg(ids)}, func(rows *sql.Rows) error {
		var r turnSpendRow
		var first, last storage.Time
		var unpriced int64
		if err := rows.Scan(&r.sessionID, &r.turnID, &r.model, &r.billing, &first, &last,
			&r.totals.TokensInput, &r.totals.TokensOutput, &r.totals.TokensCacheRead,
			&r.totals.TokensCacheCreation, &r.totals.TokensReasoning, &r.totals.TokensTotal,
			&r.totals.CostUSD, &unpriced); err != nil {
			return err
		}
		r.child, r.unpriced = owner[r.sessionID], unpriced > 0
		r.first, r.last = first.Time.UTC(), last.Time.UTC()
		spend = append(spend, r)
		return nil
	})
	return spend, err
}

// queryEach runs a query and calls scan for each row.
func queryEach(ctx context.Context, tx *sql.Tx, query string, args []any, scan func(*sql.Rows) error) error {
	rows, err := tx.QueryContext(ctx, query, args...)
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		if err := scan(rows); err != nil {
			return err
		}
	}
	return rows.Err()
}
