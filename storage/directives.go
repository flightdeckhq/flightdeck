package storage

import "time"

// DirectiveLifetime is how long an undelivered directive waits for its
// session. After it the directive has expired: it is neither delivered nor
// counted as pending. Ingestion delivers directives, the query API says
// whether a stop is pending and the workers write a stop only while none
// is, all from the same rows, so the three must agree and the value is
// theirs in common.
//
// Seven days are longer than the pauses of a run somebody means to go on
// with (a night, a weekend, a few days off), so a stop issued before one
// still holds after it. A session that comes back later than that has been
// resumed, and what an operator decided about it then must not stop it now.
const DirectiveLifetime = 7 * 24 * time.Hour
