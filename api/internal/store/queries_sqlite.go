package store

import "strings"

type sqliteQueries struct{}

func (sqliteQueries) jsonArrayAgg(expr string) string {
	return "json_group_array(" + expr + ")"
}

func (sqliteQueries) forUpdate() string { return "" }

// newestRunsJoin: SQLite has no LATERAL; it runs the correlated IN list
// once per agent and looks its ids up by primary key. (Postgres would
// compare every run with every agent's list.)
func (sqliteQueries) newestRunsJoin(limit string) string {
	return `JOIN sessions r ON r.session_id IN (
		SELECT s.session_id FROM sessions s
		WHERE s.agent_id = a.agent_id
		ORDER BY s.started_at DESC, s.session_id ASC
		LIMIT ` + limit + `
	)`
}

// priceJoin: SQLite caches no correlated subquery, so the prices are
// worked out first (priceCTE) and joined.
func (sqliteQueries) priceJoin() string {
	return `LEFT JOIN priced mp ON mp.price_model = e.model AND mp.price_family = ` + platformFamilySQL
}

// priceCTE: priced holds one row per model and platform family that has
// a price, chosen in the order the Postgres LATERAL uses. event_models
// lists the models events holds by stepping from one to the next in
// events_model_idx, which takes as many index seeks as there are models.
//
// The casts give the two key columns the TEXT affinity of e.model: a
// column computed with MIN has none, and SQLite then leaves it out of
// the automatic index it builds on priced, so every event would read
// the prices of all models of its family.
func (sqliteQueries) priceCTE() string {
	return `event_models(model) AS (
		SELECT MIN(model) FROM events WHERE model IS NOT NULL
		UNION ALL
		SELECT (SELECT MIN(n.model) FROM events n WHERE n.model > m.model)
		FROM event_models m WHERE m.model IS NOT NULL
	),
	priced AS MATERIALIZED (
		SELECT CAST(m.model AS TEXT) AS price_model, CAST(f.family AS TEXT) AS price_family, p.*
		FROM event_models m
		CROSS JOIN (SELECT '` + strings.Join(platformFamilies, "' AS family UNION ALL SELECT '") + `') f
		JOIN model_pricing p ON p.rowid = (
			SELECT q.rowid FROM model_pricing q
			WHERE q.model_id IN (m.model, ` + undatedModelSQL("m.model") + `)
			  AND q.platform IN (f.family, 'direct')
			ORDER BY (q.model_id = m.model) DESC, (q.platform = 'direct') ASC
			LIMIT 1
		)
		WHERE m.model IS NOT NULL
	)`
}

func (sqliteQueries) noPriceRow() string { return "mp.price_model IS NULL" }

// sqliteFrameworkLabel is the label of one frameworks entry (json_each
// alias fw): the text before the first "/", or the whole entry.
const sqliteFrameworkLabel = `NULLIF(CASE WHEN instr(fw.value, '/') > 0
	THEN substr(fw.value, 1, instr(fw.value, '/') - 1) ELSE fw.value END, '')`

// frameworkLabels: json_each over the array is a table-valued function
// that may reference the preceding sessions row; the ON clause keeps
// the first entry of each label so a session counts once per label, and
// keeps the NULL row json_each yields for an empty array. The array's
// first entry (key 0) is the first of its label, so it is kept without
// reading the array again; most sessions have only that one.
func (sqliteQueries) frameworkLabels() string {
	arr := `(CASE WHEN json_type(s.context, '$.frameworks') = 'array'
		THEN json_extract(s.context, '$.frameworks') ELSE '[]' END)`
	return `LEFT JOIN json_each(` + arr + `) AS fw
		ON fw.key IS NULL OR fw.key = 0 OR NOT EXISTS (
			SELECT 1 FROM json_each(` + arr + `) AS f2
			WHERE f2.key < fw.key
			  AND ` + sqliteFrameworkLabelFor("f2") + ` IS ` + sqliteFrameworkLabel + `
		)`
}

// sqliteFrameworkLabelFor is sqliteFrameworkLabel over another alias.
func sqliteFrameworkLabelFor(alias string) string {
	return `NULLIF(CASE WHEN instr(` + alias + `.value, '/') > 0
	THEN substr(` + alias + `.value, 1, instr(` + alias + `.value, '/') - 1) ELSE ` + alias + `.value END, '')`
}

func (sqliteQueries) frameworkLabelExpr() string { return sqliteFrameworkLabel }
