package store

type sqliteQueries struct{}

func (sqliteQueries) jsonArrayAgg(expr string) string {
	return "json_group_array(" + expr + ")"
}

func (sqliteQueries) forUpdate() string { return "" }

// priceJoin: SQLite has no LATERAL, so the row is chosen by a
// correlated subquery on its rowid, evaluated per event like the
// Postgres LATERAL; the same preference order picks the row.
func (sqliteQueries) priceJoin() string {
	return `LEFT JOIN model_pricing mp ON mp.rowid = (
		SELECT p.rowid FROM model_pricing p
		WHERE ` + costEventFilter + `
		  AND p.model_id IN (e.model, ` + undatedModelSQL + `)
		  AND p.platform IN (` + platformFamilySQL + `, 'direct')
		ORDER BY (p.model_id = e.model) DESC, (p.platform = 'direct') ASC
		LIMIT 1
	)`
}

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
