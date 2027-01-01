package handlers

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
)

// statusClientClosedRequest is the status of a request the client
// cancelled: nginx's code for it, since HTTP defines none. Nobody is left
// to read it. It is what the latency histogram counts, as a 4xx.
const statusClientClosedRequest = 499

// cancelledByClient reports whether the client cancelled r before the token
// lookup that returned err had finished. Nothing has failed then: it is
// logged here at debug level, and the request ends with
// statusClientClosedRequest. The request is asked and not err, since a
// database driver may report the interrupted query in its own words.
func cancelledByClient(w http.ResponseWriter, r *http.Request, err error) bool {
	if !errors.Is(r.Context().Err(), context.Canceled) {
		return false
	}
	slog.Debug("request cancelled by the client", "path", r.URL.Path, "err", err)
	w.WriteHeader(statusClientClosedRequest)
	return true
}
