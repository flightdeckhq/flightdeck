package store

import "github.com/flightdeckhq/flightdeck/storage"

// queries holds the SQL fragments that differ between the two backends
// beyond what storage.Dialect renders. Each backend has one
// implementation (this file and queries_sqlite.go); the Store picks it
// by storage.DB.Backend. Shared SQL stays in the store files and
// composes these fragments.
type queries interface {
	// jsonArrayAgg aggregates the text expression expr of a subquery's
	// rows into a JSON array of strings, '[]' for no rows. Scanned
	// through jsonStrings.
	jsonArrayAgg(expr string) string
	// forUpdate is the row-lock clause of a SELECT that a transaction
	// will update: FOR UPDATE on Postgres; nothing on SQLite, where
	// the writer's IMMEDIATE transaction already holds the lock.
	forUpdate() string
	// newestRunsJoin joins the agents row aliased a to its newest runs by
	// started_at, at most the number bound at limit ($n), as r. It reads
	// them from the index on sessions(agent_id, started_at DESC), so an
	// agent's older runs cost nothing.
	newestRunsJoin(limit string) string
	// priceJoin joins each LLM event aliased e to its model_pricing row
	// as mp, or to no row: the exact id's before the undated id's, then
	// the platform family's before the direct one. A query that uses it
	// starts with priceCTE (withCTEs), and counts the cost of LLM events
	// only (costEventFilter): another event may find a row too.
	priceJoin() string
	// priceCTE is the common table expression priceJoin reads, or "".
	priceCTE() string
	// noPriceRow is a boolean expression over priceJoin's result: the
	// event found no price.
	noPriceRow() string
	// frameworkLabels is the FROM fragment that yields, for the
	// sessions row aliased s, one row per distinct framework label of
	// s.context.frameworks (the part before the "/"), with the label in
	// frameworkLabelExpr; a session with no frameworks yields one row
	// with a NULL label.
	frameworkLabels() string
	// frameworkLabelExpr is the label column frameworkLabels defines.
	frameworkLabelExpr() string
}

func queriesFor(b storage.Backend) queries {
	if b == storage.SQLite {
		return sqliteQueries{}
	}
	return postgresQueries{}
}

type postgresQueries struct{}

func (postgresQueries) jsonArrayAgg(expr string) string {
	return "COALESCE(json_agg(" + expr + "), '[]'::json)::text"
}

func (postgresQueries) forUpdate() string { return " FOR UPDATE" }

func (postgresQueries) newestRunsJoin(limit string) string {
	return `JOIN LATERAL (
		SELECT s.* FROM sessions s
		WHERE s.agent_id = a.agent_id
		ORDER BY s.started_at DESC, s.session_id ASC
		LIMIT ` + limit + `
	) r ON true`
}

// priceJoin: Postgres caches the LATERAL (a Memoize node) by the columns
// of e it reads, so it must read e.model and e.platform and no other:
// the window has a few dozen pairs of those and as many token counts as
// calls. The event filter therefore sits on the join.
func (postgresQueries) priceJoin() string {
	return `LEFT JOIN LATERAL (
		SELECT p.* FROM model_pricing p
		WHERE p.model_id IN (e.model, ` + undatedModelSQL("e.model") + `)
		  AND p.platform IN (` + platformFamilySQL + `, 'direct')
		ORDER BY (p.model_id = e.model) DESC, (p.platform = 'direct') ASC
		LIMIT 1
	) mp ON ` + costEventFilter
}

func (postgresQueries) priceCTE() string { return "" }

func (postgresQueries) noPriceRow() string { return "mp.model_id IS NULL" }

// frameworkLabels unnests the array in a LATERAL subquery that
// de-duplicates labels per session, so a session tagged with two
// versions of one framework counts once under it.
func (postgresQueries) frameworkLabels() string {
	return `LEFT JOIN LATERAL (
		SELECT DISTINCT NULLIF(split_part(entry, '/', 1), '') AS fw
		FROM jsonb_array_elements_text(
			CASE WHEN jsonb_typeof(s.context->'frameworks') = 'array'
			     THEN s.context->'frameworks' ELSE '[]'::jsonb END
		) AS entry
	) AS framework_labels ON TRUE`
}

func (postgresQueries) frameworkLabelExpr() string { return "framework_labels.fw" }
