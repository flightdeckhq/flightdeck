// Package store -- pricing.go
//
// The SQL that turns events into estimated cost (ARCHITECTURE.md, Cost
// estimation). Every LLM event (post_call, embeddings, and an llm_error
// that carries a failed stream's billed tokens) is priced from its
// model_pricing row, found once per model and platform by
// queries.priceJoin, with the formula in costRowSQL; only metered calls
// are counted, and a cost the gateway or client reported is used in
// place of the estimate. The expressions are built from constants and
// from the operator's pricing.yaml settings (numbers and quoted
// literals), never from request input, so there is no injection surface.
package store

import (
	"context"
	"database/sql"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

// failedStreamFilter matches an llm_error whose stream failed after the
// provider had delivered, and billed, tokens: the worker stores them in
// the event's token columns (ARCHITECTURE.md, llm_error). Every other
// llm_error carries none.
const failedStreamFilter = "(e.event_type = 'llm_error' AND e.tokens_total > 0)"

// billedEventFilter restricts a query on events aliased e to the events
// that carry provider-billed tokens: every post_call and embeddings call,
// and the llm_error of every stream that failed after it was billed for
// tokens. A failed stream sends no post_call, so no token is counted
// twice. Every server-side total of tokens and cost reads the same set.
const billedEventFilter = "(e.event_type IN ('post_call', 'embeddings') OR " + failedStreamFilter + ")"

// costEventFilter restricts a query to the events estimated cost prices.
const costEventFilter = billedEventFilter

// subscriptionClientTypes are the client types whose billing_mode
// default in the client type registry (contracts/client_types.json) is
// subscription. A parity test pins this list to the registry.
var subscriptionClientTypes = []string{"claude_code", "codex", "copilot", "cursor"}

// effectiveBillingSQL is the billing mode of an event aliased e: its
// own column, or, for an event that carries none, its session's client
// type's registry default: subscription for subscriptionClientTypes and
// metered otherwise. The session lookup runs only for such events
// (COALESCE stops at the first non-NULL argument).
var effectiveBillingSQL = `COALESCE(e.billing_mode, CASE WHEN (
	SELECT s_b.client_type FROM sessions s_b WHERE s_b.session_id = e.session_id
) IN ('` + strings.Join(subscriptionClientTypes, "', '") + `') THEN 'subscription' ELSE 'metered' END)`

// platformFamilySQL maps events.platform to the family model_pricing
// rows are keyed by; every label that is not a cloud platform's prices
// from the provider's own (direct) rates.
const platformFamilySQL = `CASE
	WHEN e.platform IN ('bedrock', 'bedrock-mantle') THEN 'bedrock'
	WHEN e.platform IN ('vertex', 'azure', 'foundry') THEN e.platform
	ELSE 'direct' END`

// platformFamilies are the values platformFamilySQL yields.
var platformFamilies = []string{"direct", "bedrock", "vertex", "azure", "foundry"}

// undatedModelSQL strips a trailing snapshot date (-20250929 or
// -2025-11-13) from the model id in col, the fallback when the dated id
// has no price of its own. regexp_replace spells the same on both
// engines.
func undatedModelSQL(col string) string {
	return `regexp_replace(` + col + `, '-([0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})$', '')`
}

// withCTEs puts the common table expressions that are not empty in front
// of query. RECURSIVE is needed by queries.priceCTE and allowed for the
// rest.
func withCTEs(query string, ctes ...string) string {
	var used []string
	for _, cte := range ctes {
		if cte != "" {
			used = append(used, cte)
		}
	}
	if len(used) == 0 {
		return query
	}
	return "WITH RECURSIVE " + strings.Join(used, ",\n") + "\n" + query
}

// sqlString quotes s as a SQL string literal.
func sqlString(s string) string {
	return "'" + strings.ReplaceAll(s, "'", "''") + "'"
}

// sortedKeys returns m's keys in order, so the generated SQL is stable.
func sortedKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

// perModelMultipliers are the multiplier values priced per model from a
// model_pricing column rather than from the flat settings.
var perModelMultipliers = map[string]map[string]string{
	"service_tier": {"priority": "mp.priority_multiplier"},
	"speed":        {"fast": "mp.fast_multiplier"},
}

// multiplierSQL is the CASE over one payload field that yields its
// multiplier: the per-model column where there is one (the settings'
// value standing in when the column is NULL), the settings' value
// otherwise, and 1 for anything not listed.
func multiplierSQL(d storage.Dialect, field string, values map[string]float64) string {
	var b strings.Builder
	fmt.Fprintf(&b, "CASE %s", d.JSONText("e.payload", field))
	perModel := perModelMultipliers[field]
	for _, value := range sortedKeys(values) {
		if col, ok := perModel[value]; ok {
			fmt.Fprintf(&b, " WHEN %s THEN COALESCE(%s, %.6f)", sqlString(value), col, values[value])
			continue
		}
		fmt.Fprintf(&b, " WHEN %s THEN %.6f", sqlString(value), values[value])
	}
	for _, value := range sortedKeys(perModel) {
		if _, listed := values[value]; !listed {
			fmt.Fprintf(&b, " WHEN %s THEN COALESCE(%s, 1)", sqlString(value), perModel[value])
		}
	}
	b.WriteString(" ELSE 1 END")
	return b.String()
}

// costRowSQL is the USD cost of one event aliased e priced by mp (see
// queries.priceJoin), following the formula in ARCHITECTURE.md: the
// reported cost when there is one, else the token terms at the row's
// rates (the context tier's above its threshold) times the multipliers,
// plus the server-tool fees. Calls that are not metered cost 0; an
// unpriced call is NULL, which SUM skips.
func costRowSQL(d storage.Dialect, settings PricingSettings) string {
	// The payload counters are read as numbers: ingestion rejects a
	// non-integer tokens_cache_creation_1h or server_tool_use counter,
	// and the worker decodes both into integer types before writing the
	// payload, so a stored value is always numeric.
	const (
		in    = "COALESCE(e.tokens_input, 0)"
		out   = "COALESCE(e.tokens_output, 0)"
		read  = "COALESCE(e.tokens_cache_read, 0)"
		write = "COALESCE(e.tokens_cache_creation, 0)"
	)
	write1 := d.Least("COALESCE("+d.JSONNumber("e.payload", "tokens_cache_creation_1h")+", 0)", write)
	reason := d.Least("COALESCE(e.tokens_reasoning, 0)", out)
	tiered := func(base, tier string) string {
		return fmt.Sprintf(
			"(CASE WHEN mp.tier_threshold_tokens IS NOT NULL AND %s > mp.tier_threshold_tokens"+
				" THEN COALESCE(mp.%s, mp.%s) ELSE mp.%s END)", in, tier, base, base)
	}
	tokens := fmt.Sprintf(
		"(%s * %s"+
			" + %s * %s"+
			" + %s * %s"+
			" + %s * %s"+
			" + %s * %s"+
			" + %s * COALESCE(mp.reasoning, %s)) / 1000000.0",
		d.Greatest(in+" - "+read+" - "+write, "0"), tiered("input", "tier_input"),
		read, tiered("cache_read", "tier_cache_read"),
		d.Greatest(write+" - "+write1, "0"), tiered("cache_write_5m", "tier_cache_write_5m"),
		write1, tiered("cache_write_1h", "tier_cache_write_1h"),
		d.Greatest(out+" - "+reason, "0"), tiered("output", "tier_output"),
		reason, tiered("output", "tier_output"),
	)

	// Every field with settings or a per-model column contributes a
	// factor; a field with neither multiplies by 1 and is left out.
	fields := map[string]map[string]float64{}
	for field, values := range settings.Multipliers {
		fields[field] = values
	}
	for field := range perModelMultipliers {
		if _, ok := fields[field]; !ok {
			fields[field] = map[string]float64{}
		}
	}
	var factor strings.Builder
	for _, field := range sortedKeys(fields) {
		fmt.Fprintf(&factor, " * %s", multiplierSQL(d, field, fields[field]))
	}
	var fees strings.Builder
	for _, tool := range sortedKeys(settings.ServerTools) {
		fmt.Fprintf(&fees, " + COALESCE(%s, 0) * %.6f",
			d.JSONNumber("e.payload", "server_tool_use", tool), settings.ServerTools[tool])
	}

	return fmt.Sprintf(
		"(CASE WHEN %s = 'metered' THEN COALESCE(e.cost_reported, %s%s%s) ELSE 0 END)",
		effectiveBillingSQL, tokens, factor.String(), fees.String(),
	)
}

// costAggregateSQL is the estimated-cost aggregate over events aliased
// e joined to their prices with queries.priceJoin (and priceCTE). It
// sums the events costEventFilter selects only, so it is correct in a
// query over every event type (the per-agent summary) as well as in one
// already limited to them.
func (s *Store) costAggregateSQL() string {
	return "COALESCE(SUM(CASE WHEN " + costEventFilter + " THEN " +
		costRowSQL(s.d, CurrentPricingSettings()) + " END), 0)"
}

// maxUnpricedModels bounds the models_unpriced list: a surface names a
// handful of models, and a window with more than this many unpriced ids
// has a pricing gap the first ones already reveal.
const maxUnpricedModels = 50

// unpricedSQL is a boolean expression over an event aliased e joined to
// its price: a metered call that names a model and has neither a price
// nor a reported cost.
func (s *Store) unpricedSQL() string {
	return "(e.model IS NOT NULL AND e.cost_reported IS NULL AND " + s.q.noPriceRow() +
		" AND " + effectiveBillingSQL + " = 'metered')"
}

// costSeriesSQL is the series query of estimated_cost. dim, sub ("" for
// one dimension) and bucket are the projections, from and where the
// joins (the price join included) and conditions over events aliased e.
//
// Each event's cost is worked out before the rows are grouped: SQLite
// groups by sorting, and would carry every column the formula reads, the
// payload included, through the sort.
//
// The rows are (kind, dimension, sub_dimension, bucket, value). Kind 0
// is the series. With coverage, kind 1 says what the same rows' cost
// leaves out: a model (NULL for none), a billing mode in sub_dimension,
// no bucket, and 1 for an unpriced call. That holds for the whole window
// only when where has no chart filter; costCoverage asks for it alone.
func (s *Store) costSeriesSQL(dim, sub, bucket, from, where string, coverage bool) string {
	subColumn, subKey, subValue := "", "", "''"
	if sub != "" {
		subColumn, subKey, subValue = sub+" AS sub_dimension, ", "sub_dimension, ", "sub_dimension"
	}
	covColumns, covRows := "", ""
	if coverage {
		covColumns = `,
			e.model AS cov_model, ` + effectiveBillingSQL + ` AS cov_mode, ` + s.unpricedSQL() + ` AS cov_unpriced`
		covRows = `
			UNION ALL
			SELECT 1, cov_model, cov_mode, NULL, CASE WHEN cov_unpriced THEN 1 ELSE 0 END
			FROM (SELECT DISTINCT cov_model, cov_mode, cov_unpriced FROM cost_rows) c`
	}
	return withCTEs(`
		SELECT kind, dimension, sub_dimension, bucket, value FROM (
			SELECT 0 AS kind, dimension, `+subValue+` AS sub_dimension, bucket, COALESCE(SUM(cost), 0) AS value
			FROM cost_rows GROUP BY dimension, `+subKey+`bucket`+covRows+`
		) answer
		ORDER BY kind, dimension, bucket, sub_dimension`,
		s.q.priceCTE(),
		`cost_rows AS MATERIALIZED (
		SELECT `+dim+` AS dimension, `+subColumn+bucket+` AS bucket,
			`+costRowSQL(s.d, CurrentPricingSettings())+` AS cost`+covColumns+`
		FROM `+from+`
		WHERE `+where+`
	)`)
}

// costSeries runs costSeriesSQL and folds the series rows like
// foldSeries. The coverage is empty unless the query was built with it.
func (s *Store) costSeries(
	ctx context.Context, query string, args []any, hasSecondary bool, layout string,
) ([]AnalyticsSeries, float64, CostCoverage, error) {
	rows, err := s.reader().QueryContext(ctx, query, args...)
	if err != nil {
		return nil, 0, CostCoverage{}, err
	}
	defer func() { _ = rows.Close() }()
	fold := newSeriesFold(hasSecondary, layout)
	var coverage coverageFold
	for rows.Next() {
		var kind int
		var dim sql.NullString
		var sub string
		var bucket storage.Time
		var value float64
		if err := rows.Scan(&kind, &dim, &sub, &bucket, &value); err != nil {
			return nil, 0, CostCoverage{}, err
		}
		if kind == 1 {
			coverage.add(dim, sub, value != 0)
			continue
		}
		fold.add(seriesRow{dim: dim.String, subDim: sub, bucket: bucket.Time.UTC(), value: value})
	}
	if err := rows.Err(); err != nil {
		return nil, 0, CostCoverage{}, err
	}
	series, total := fold.result()
	return series, total, coverage.result(), nil
}

// ProviderCaseSQL maps a model id to its vendor. It mirrors the
// worker's Go rule (workers/internal/modelid.Provider), and a DB test
// runs both over the shared test vectors so they cannot drift. Used for
// rows whose events.provider is empty and for the session-level model.
// providerCase substitutes {id} with the model column, an OpenAI-style
// "ft:" fine-tune prefix stripped as the Go rule does. regexp_like is
// Postgres 15's spelling and the function the storage driver gives
// SQLite, so the expression is the same on both engines.
const ProviderCaseSQL = `CASE
	WHEN regexp_like({id}, '^(claude|anthropic\.)') THEN 'anthropic'
	WHEN regexp_like({id}, '^(gpt-|chatgpt-|o[1-9](-|$)|codex-|text-embedding-|dall-e-|gpt-image-|whisper-|tts-|omni-moderation|openai\.)') THEN 'openai'
	WHEN regexp_like({id}, '^(gemini|gemma)') THEN 'google'
	WHEN regexp_like({id}, '^grok') THEN 'xai'
	WHEN regexp_like({id}, '^(mistral|mixtral|codestral|ministral|pixtral|magistral|devstral|open-mistral|open-mixtral)') THEN 'mistral'
	WHEN regexp_like({id}, '^(llama|meta\.)') THEN 'meta'
	WHEN regexp_like({id}, '^deepseek') THEN 'deepseek'
	ELSE 'other'
END`

// CostCoverage says what a cost total leaves out: the models of metered
// calls with no price and no reported cost, and the billing modes the
// calls used.
type CostCoverage struct {
	ModelsUnpriced []string
	BillingModes   []string
}

// coverageFold collects a CostCoverage from the distinct (model, billing
// mode, unpriced) rows of a window, in the database's order of models.
type coverageFold struct {
	unpriced []string
	modes    map[string]bool
}

func (f *coverageFold) add(model sql.NullString, mode string, unpriced bool) {
	if f.modes == nil {
		f.modes = map[string]bool{}
	}
	f.modes[mode] = true
	// One model can be unpriced on one platform and priced on another,
	// but its unpriced rows are one distinct row: an unpriced call is
	// metered, so the mode does not split them.
	if unpriced && model.Valid && len(f.unpriced) < maxUnpricedModels {
		f.unpriced = append(f.unpriced, model.String)
	}
}

func (f *coverageFold) result() CostCoverage {
	out := CostCoverage{ModelsUnpriced: f.unpriced}
	if len(f.modes) > 0 {
		out.BillingModes = sortedKeys(f.modes)
	}
	return out
}

// costCoverage reads what the cost of a window's LLM calls leaves out,
// for each value of the text expression scope (a constant asks for the
// window as a whole), narrowed by the fixed extraJoin / extraWhere
// fragments (whose placeholders, if any, start at $3) with extraArgs. A
// scope without LLM calls has no entry. A cost chart without a filter
// needs no such read (costSeriesSQL).
func (s *Store) costCoverage(
	ctx context.Context, start, end time.Time, scope, extraJoin, extraWhere string, extraArgs ...any,
) (map[string]CostCoverage, error) {
	query := withCTEs(`
		SELECT DISTINCT `+scope+` AS scope, e.model, `+effectiveBillingSQL+` AS mode,
			CASE WHEN `+s.unpricedSQL()+` THEN 1 ELSE 0 END AS unpriced
		FROM events e `+extraJoin+`
		`+s.q.priceJoin()+`
		WHERE `+costEventFilter+`
		  AND e.occurred_at >= $1 AND e.occurred_at < $2 `+extraWhere+`
		ORDER BY scope, e.model`, s.q.priceCTE())
	rows, err := s.reader().QueryContext(ctx, query, append([]any{start, end}, extraArgs...)...)
	if err != nil {
		return nil, fmt.Errorf("cost coverage: %w", err)
	}
	defer func() { _ = rows.Close() }()
	folds := map[string]*coverageFold{}
	for rows.Next() {
		var key, mode string
		var model sql.NullString
		var unpriced int
		if err := rows.Scan(&key, &model, &mode, &unpriced); err != nil {
			return nil, fmt.Errorf("cost coverage: %w", err)
		}
		if folds[key] == nil {
			folds[key] = &coverageFold{}
		}
		folds[key].add(model, mode, unpriced == 1)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("cost coverage: %w", err)
	}
	out := make(map[string]CostCoverage, len(folds))
	for key, fold := range folds {
		out[key] = fold.result()
	}
	return out, nil
}

// PricedModel is a model a token policy may degrade to.
type PricedModel struct {
	ModelID  string `json:"model_id"`
	Provider string `json:"provider"`
}

// degradeTargetWhere selects the models a policy may degrade to: priced
// on the provider's own API (degrade_to is passed to the SDK as the
// model id), generating output (embedding models price none), not an
// operator alias, not a fine-tune price key (`ft:<base>` prices every
// fine-tune of a base model; a callable fine-tune id carries an org and
// suffix after it), and not past their deprecation date. deprecated_on
// is stored as a YYYY-MM-DD date on both engines, so the text
// comparison SQLite makes against CURRENT_DATE is the date comparison
// Postgres makes.
const degradeTargetWhere = `platform = 'direct' AND source <> 'alias' AND output > 0
	AND model_id NOT LIKE 'ft:%'
	AND (deprecated_on IS NULL OR deprecated_on > CURRENT_DATE)`

// DegradeTargets lists the models a policy may degrade to, by provider
// then model id.
func (s *Store) DegradeTargets(ctx context.Context) ([]PricedModel, error) {
	rows, err := s.reader().QueryContext(ctx, `
		SELECT model_id, provider FROM model_pricing
		WHERE `+degradeTargetWhere+`
		ORDER BY provider, model_id`)
	if err != nil {
		return nil, fmt.Errorf("degrade targets: %w", err)
	}
	defer func() { _ = rows.Close() }()
	var models []PricedModel
	for rows.Next() {
		var m PricedModel
		if err := rows.Scan(&m.ModelID, &m.Provider); err != nil {
			return nil, fmt.Errorf("degrade targets: %w", err)
		}
		models = append(models, m)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("degrade targets: %w", err)
	}
	return models, nil
}

// IsDegradeTarget reports whether modelID is one of DegradeTargets.
func (s *Store) IsDegradeTarget(ctx context.Context, modelID string) (bool, error) {
	var ok bool
	err := s.reader().QueryRowContext(ctx, `
		SELECT EXISTS (SELECT 1 FROM model_pricing WHERE model_id = $1 AND `+degradeTargetWhere+`)`,
		modelID).Scan(&ok)
	if err != nil {
		return false, fmt.Errorf("degrade target check: %w", err)
	}
	return ok, nil
}
