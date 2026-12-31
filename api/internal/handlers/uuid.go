package handlers

import "regexp"

// uuidRE matches the standard 36-char RFC-4122 hyphenated form the
// agents.agent_id and sessions.session_id columns are populated with.
// Handlers validate every id the database stores as a UUID (path, query
// and body) against this before the store layer, so a malformed value
// returns a clean 400 on both databases. Unchecked, Postgres fails the
// query and the answer is a 500, and SQLite finds no row.
//
// Shared across handlers so a fix or rule tightening lands in one
// place (drift between duplicated regexes was the failure mode the
// extraction guards against).
var uuidRE = regexp.MustCompile(
	`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`,
)
