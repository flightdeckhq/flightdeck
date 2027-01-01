// Package request answers questions about an HTTP request that the query
// API's handlers and its token check share.
package request

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"time"
)

// timeLimitMargin is how close to its deadline a request has run out of
// time, whoever ended it. The dashboard gives up after 30 seconds, as long
// as the REST timeout, but its clock starts first: before the browser has
// found a free connection and the request has reached this server. Five
// seconds covers that start. A client that cancels a request this late for
// another reason costs an error line about a request of 25 seconds, which
// is worth one.
const timeLimitMargin = 5 * time.Second

// Cancelled reports whether the client cancelled r before the work that
// returned err had finished, as the dashboard does with a search or a list
// whose text or filter has changed. Such a request has not failed: it is
// logged here at debug level and needs no answer, because nobody is left
// to read one. The request is asked and not err, since a database driver
// may report the interrupted query in its own words. A request that ran
// out of time has failed, also when the client gave up on it just before
// the REST timeout did.
//
// Every caller asks before it logs an error or answers 500.
func Cancelled(r *http.Request, err error) bool {
	if !EndedByClient(r.Context()) {
		return false
	}
	slog.Debug("request cancelled by the client", "path", r.URL.Path, "err", err)
	return true
}

// EndedByClient reports whether the client cancelled the request ctx
// belongs to, and not in its last timeLimitMargin, which counts as out of
// time.
func EndedByClient(ctx context.Context) bool {
	if !errors.Is(ctx.Err(), context.Canceled) {
		return false
	}
	end, limited := ctx.Deadline()
	return !limited || time.Until(end) >= timeLimitMargin
}
