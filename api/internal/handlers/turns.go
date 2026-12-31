package handlers

import (
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"

	"github.com/flightdeckhq/flightdeck/api/internal/request"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

// turnIDRE is the form ingestion accepts for an event's turn_id: 1 to 128
// printable ASCII characters without spaces. No stored turn has another.
var turnIDRE = regexp.MustCompile(`^[!-~]{1,128}$`)

// validTurnKey says whether key has one of the forms a turn's key takes:
// turn:<turn_id>, prompt:<event id> or none.
func validTurnKey(key string) bool {
	if id, ok := strings.CutPrefix(key, "turn:"); ok {
		return turnIDRE.MatchString(id)
	}
	if id, ok := strings.CutPrefix(key, "prompt:"); ok {
		return uuidRE.MatchString(id)
	}
	return key == "none"
}

// turnsParams reads a request's query. The message says what is wrong with
// it, and is empty when nothing is.
func turnsParams(r *http.Request) (params store.TurnsParams, message string) {
	// URL.Query drops a pair that does not decode. A key holding a bare %
	// or ; would then answer with the newest page as if it had been asked.
	q, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		return params, "the query string is not valid: URL-encode the turn's key"
	}
	if raw := q.Get("limit"); raw != "" {
		params.Limit, err = strconv.Atoi(raw)
		if err != nil || params.Limit < 1 || params.Limit > store.TurnsMaxLimit {
			return params, "limit must be an integer from 1 to " + strconv.Itoa(store.TurnsMaxLimit)
		}
	}
	if q.Has("before") && q.Has("turn") {
		return params, "before and turn cannot be used together"
	}
	params.Before, params.Turn = q.Get("before"), q.Get("turn")
	for _, name := range []string{"before", "turn"} {
		if q.Has(name) && !validTurnKey(q.Get(name)) {
			return params, name + " must be a turn's key: turn:<turn id>, prompt:<event id> or none"
		}
	}
	return params, ""
}

// SessionTurnsHandler handles GET /v1/sessions/{id}/turns.
//
// @Summary      Get a run arranged into turns
// @Description  Returns a run's turns, newest first. A turn is everything one user prompt, or one top-level run of an agent framework, caused: its prompt, model calls, tools, sub-agent runs, policy events, errors and signals, as `nodes` linked by `parent_id`, with latency, typed tokens and cost. `source` says how the turn was found: `reported` (its events carry a `turn_id`), `inferred` (it began at a stored prompt) or `none` (events without a turn). A sub-agent has one row in each turn it worked in, with what it and every run below it spent there; those rows add up to the turn's `sub_agent_totals`, which `totals` leaves out. `cost_usd` of a row is null when the call is not metered or has no price. The newest 20,000 events of the run are read: when it has more, `events_cut_before` is the time of the oldest one read. A turn returns at most its newest 2,000 rows and counts the rest in `nodes_omitted`; a page that would hold more ends before `limit`. No captured text is returned: read it from `GET /v1/events/{id}/content` where `has_content` is true.
// @Tags         sessions
// @Produce      json
// @Param        id      path      string  true   "Session UUID"
// @Param        limit   query     int     false  "How many turns: 1 to 50, default 20"  minimum(1)  maximum(50)  default(20)
// @Param        before  query     string  false  "Key of the oldest turn already held, URL-encoded: returns the turns before it"
// @Param        turn    query     string  false  "Key of one turn, URL-encoded: returns only that turn. Not together with before"
// @Success      200  {object}  store.SessionTurns
// @Failure      400  {object}  ErrorResponse  "id is not a UUID, limit is out of range, a key is malformed or names no turn of the run, or before and turn are both given"
// @Failure      401  {object}  ErrorResponse  "Missing or invalid bearer token"
// @Failure      404  {object}  ErrorResponse  "Session not found"
// @Failure      500  {object}  ErrorResponse  "Database error"
// @Router       /v1/sessions/{id}/turns [get]
func SessionTurnsHandler(s store.Querier) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		if !uuidRE.MatchString(id) {
			writeError(w, http.StatusBadRequest, "session id must be a UUID")
			return
		}
		params, message := turnsParams(r)
		if message != "" {
			writeError(w, http.StatusBadRequest, message)
			return
		}
		params.SessionID = id

		turns, err := s.GetSessionTurns(r.Context(), params)
		if errors.Is(err, store.ErrTurnNotFound) {
			writeError(w, http.StatusBadRequest, "the run has no turn with this key")
			return
		}
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("get session turns error", "id", id, "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}
		if turns == nil {
			writeError(w, http.StatusNotFound, "session not found")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(turns)
	}
}
