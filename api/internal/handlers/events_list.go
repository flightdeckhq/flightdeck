package handlers

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/request"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

const (
	eventsDefaultLimit = 500
	eventsMaxLimit     = 2000
	// eventsMaxOffset caps deep pagination. Postgres must scan and
	// discard every row before the offset on each request, so an
	// unbounded offset (e.g. 2^31) turns every request into a
	// full-table scan — a cheap authenticated DoS. 100_000 is far
	// past any realistic page depth for the /events table.
	eventsMaxOffset = 100_000
	// eventsMaxFilterValues caps how many values a single repeatable
	// filter (event_type, model, …) may carry, so a caller cannot
	// post thousands of repeated params into one ANY($N::text[])
	// array. The URL-length limit is otherwise the only bound.
	eventsMaxFilterValues = 100
	// eventsMaxQueryLen caps the free-text `q` search length. `q`
	// ILIKEs across event_type / model / session_id plus a
	// sessions subquery, and is re-run per dimension under
	// facets=true, so an unbounded pattern is a cheap
	// authenticated load amplifier. 256 chars is far past any
	// realistic search term.
	eventsMaxQueryLen = 256
)

// parseRangeEnd parses the "to" query value of GET /v1/events and
// GET /v1/sessions. The stores read a zero To as "no upper bound", so
// a "to" that parses to the zero time (0001-01-01T00:00:00Z) is refused
// rather than silently widening the range it was meant to close.
// Returns the parsed time, or the 400 message when the value is
// refused.
func parseRangeEnd(raw string) (time.Time, string) {
	parsed, err := time.Parse(time.RFC3339, raw)
	if err != nil {
		return time.Time{}, "to must be ISO 8601 format"
	}
	if parsed.IsZero() {
		return time.Time{}, "to must be later than 0001-01-01T00:00:00Z"
	}
	return parsed, ""
}

// EventsListHandler handles GET /v1/events.
//
// @Summary      List events with filters
// @Description  Returns events matching time range, flavor, event type, session, agent, model, framework, and event-payload facet filters with pagination. Multi-value filters OR within a dimension and AND across dimensions. Rows are ordered by occurred_at, then id, both in the requested direction, so offset pages never skip or repeat rows that share a timestamp. Supports an optional `before` keyset cursor (with `before_id` for rows that share the cursor's timestamp) and `order` direction for newest-first drawer pagination. When `facets=true` the response is an EventFacets object of per-dimension chip counts computed over the same filter set instead of the paginated event list.
// @Tags         events
// @Produce      json
// @Param        from                     query  string  true   "Start time (ISO 8601)"
// @Param        to                       query  string  false  "End time (ISO 8601; omitted, the range has no upper bound)"
// @Param        flavor                   query  string  false  "Filter by flavor"
// @Param        event_type               query  []string false "Filter by event type (repeatable; OR within)"
// @Param        session_id               query  string  false  "Filter by session (UUID)"
// @Param        agent_id                 query  string  false  "Filter to every event across all of one agent's runs (UUID; resolved via a sessions subquery)"
// @Param        model                    query  []string false "Filter by model (repeatable)"
// @Param        framework                query  []string false "Filter by framework — bare name or versioned context entry (repeatable; resolved via a sessions subquery)"
// @Param        error_type               query  []string false "Filter by payload error type (repeatable)"
// @Param        close_reason             query  []string false "Filter by session_end close reason (repeatable)"
// @Param        estimated_via            query  []string false "Filter by token-estimation method (repeatable)"
// @Param        matched_entry_id         query  []string false "Filter by MCP-policy matched entry id (repeatable)"
// @Param        originating_call_context query  []string false "Filter by originating call context (repeatable)"
// @Param        mcp_server               query  []string false "Filter by MCP server name from an MCP event's payload (repeatable). A Claude Code plugin server's plugin:<plugin>:<server> key also matches the plugin_<plugin>_<server> key older plugin releases stored, which the mcp_server facet reads as the colon key."
// @Param        terminal                 query  bool    false  "Filter to events whose payload terminal flag matches"
// @Param        os                       query  []string false "Filter by sessions.context->>'os' (repeatable; resolved via a sessions subquery)"
// @Param        arch                     query  []string false "Filter by sessions.context->>'arch' (repeatable)"
// @Param        host                     query  []string false "Filter by sessions.context->>'hostname' (repeatable)"
// @Param        user                     query  []string false "Filter by sessions.context->>'user' (repeatable)"
// @Param        git_branch               query  []string false "Filter by sessions.context->>'git_branch' (repeatable)"
// @Param        git_repo                 query  []string false "Filter by sessions.context->>'git_repo' (repeatable)"
// @Param        orchestration            query  []string false "Filter by sessions.context->>'orchestration' (repeatable)"
// @Param        python_version           query  []string false "Filter by sessions.context->>'python_version' (repeatable)"
// @Param        process_name             query  []string false "Filter by sessions.context->>'process_name' (repeatable)"
// @Param        q                        query  string  false  "Free-text ILIKE search across event_type, model, session_id, and the session's agent_name and framework"
// @Param        facets                   query  bool    false  "When true, return per-dimension facet counts instead of the event list"
// @Param        before                   query  string  false  "Keyset cursor (ISO 8601). Alone, only rows with occurred_at < before are returned. Pair with order=desc for newest-first drawer pagination."
// @Param        before_id                query  string  false  "Id (UUID) of the row at the before cursor. With before, returns the rows strictly before that row in (occurred_at, id) order: occurred_at < before, or occurred_at = before and id < before_id. Requires before."
// @Param        order                    query  string  false  "Sort order: asc (default) or desc"
// @Param        limit                    query  int     false  "Max results (default 500, max 2000)"
// @Param        offset                   query  int     false  "Offset for pagination (default 0, max 100000)"
// @Success      200  {object}  store.EventsResponse
// @Failure      400  {object}  ErrorResponse  "from is missing, or a parameter is malformed, for example a session_id, an agent_id or a before_id that is not a UUID"
// @Failure      401  {object}  ErrorResponse
// @Failure      500  {object}  ErrorResponse
// @Router       /v1/events [get]
func EventsListHandler(s store.Querier) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()

		// Parse required "from" param
		fromStr := q.Get("from")
		if fromStr == "" {
			writeError(w, http.StatusBadRequest, "from parameter is required")
			return
		}
		from, err := time.Parse(time.RFC3339, fromStr)
		if err != nil {
			writeError(w, http.StatusBadRequest, "from must be ISO 8601 format")
			return
		}

		// Parse the optional "to" param. Omitted, the range has no
		// upper bound (the zero time) instead of ending at this
		// process's clock: occurred_at is the emitting client's
		// timestamp, and a client clock that runs ahead of this one
		// would hide events that have already arrived.
		var to time.Time
		hasTo := false
		if toStr := q.Get("to"); toStr != "" {
			parsed, msg := parseRangeEnd(toStr)
			if msg != "" {
				writeError(w, http.StatusBadRequest, msg)
				return
			}
			to, hasTo = parsed, true
		}

		if hasTo && from.After(to) {
			writeError(w, http.StatusBadRequest, "from must be before to")
			return
		}

		// Parse limit
		limit := eventsDefaultLimit
		if limitStr := q.Get("limit"); limitStr != "" {
			parsed, err := strconv.Atoi(limitStr)
			if err != nil || parsed < 1 {
				writeError(w, http.StatusBadRequest, "limit must be a positive integer")
				return
			}
			if parsed > eventsMaxLimit {
				writeError(w, http.StatusBadRequest, fmt.Sprintf(
					"limit exceeds maximum of %d", eventsMaxLimit))
				return
			}
			limit = parsed
		}

		// Parse offset
		offset := 0
		if offsetStr := q.Get("offset"); offsetStr != "" {
			parsed, err := strconv.Atoi(offsetStr)
			if err != nil || parsed < 0 {
				writeError(w, http.StatusBadRequest, "offset must be a non-negative integer")
				return
			}
			if parsed > eventsMaxOffset {
				writeError(w, http.StatusBadRequest, fmt.Sprintf(
					"offset exceeds maximum of %d", eventsMaxOffset))
				return
			}
			offset = parsed
		}

		// Parse optional ``before`` keyset cursor. Same RFC3339 shape
		// as from/to so the handler stays internally consistent.
		var before time.Time
		if beforeStr := q.Get("before"); beforeStr != "" {
			parsed, err := time.Parse(time.RFC3339, beforeStr)
			if err != nil {
				writeError(w, http.StatusBadRequest, "before must be ISO 8601 format")
				return
			}
			before = parsed
		}

		// Parse optional ``before_id``: the id of the row at the
		// ``before`` cursor. Rows sort by occurred_at, then id, so with
		// it the keyset resumes strictly after that row instead of
		// dropping every other row that shares its timestamp. It means
		// nothing without ``before``.
		beforeID := strings.TrimSpace(q.Get("before_id"))
		if beforeID != "" {
			if before.IsZero() {
				writeError(w, http.StatusBadRequest, "before_id requires before")
				return
			}
			if !uuidRE.MatchString(beforeID) {
				writeError(w, http.StatusBadRequest, "before_id must be a UUID")
				return
			}
		}

		// Parse optional ``order`` direction. Default ASC preserves the
		// pre-pagination shape for existing callers.
		order := q.Get("order")
		if order != "" && order != "asc" && order != "desc" {
			writeError(w, http.StatusBadRequest, "order must be asc or desc")
			return
		}

		// Parse optional ``agent_id`` filter. Validated against the
		// shared UUID shape so a malformed value returns a clean 400
		// rather than a Postgres cast error wrapped in a 500.
		agentID := strings.TrimSpace(q.Get("agent_id"))
		if agentID != "" && !uuidRE.MatchString(agentID) {
			writeError(w, http.StatusBadRequest, "agent_id must be a UUID")
			return
		}

		// The same for ``session_id``.
		sessionID := strings.TrimSpace(q.Get("session_id"))
		if sessionID != "" && !uuidRE.MatchString(sessionID) {
			writeError(w, http.StatusBadRequest, "session_id must be a UUID")
			return
		}

		// Parse optional ``terminal`` boolean facet filter.
		var terminal *bool
		if t := q.Get("terminal"); t != "" {
			switch t {
			case "true":
				v := true
				terminal = &v
			case "false":
				v := false
				terminal = &v
			default:
				writeError(w, http.StatusBadRequest, "terminal must be true or false")
				return
			}
		}

		// Cap repeatable-filter cardinality (see eventsMaxFilterValues).
		for name, vals := range map[string][]string{
			"event_type":               q["event_type"],
			"model":                    q["model"],
			"framework":                q["framework"],
			"error_type":               q["error_type"],
			"close_reason":             q["close_reason"],
			"estimated_via":            q["estimated_via"],
			"matched_entry_id":         q["matched_entry_id"],
			"originating_call_context": q["originating_call_context"],
			"mcp_server":               q["mcp_server"],
			// Runtime-context facets sourced from sessions.context.
			"os":             q["os"],
			"arch":           q["arch"],
			"host":           q["host"],
			"user":           q["user"],
			"git_branch":     q["git_branch"],
			"git_repo":       q["git_repo"],
			"orchestration":  q["orchestration"],
			"python_version": q["python_version"],
			"process_name":   q["process_name"],
		} {
			if len(vals) > eventsMaxFilterValues {
				writeError(w, http.StatusBadRequest, fmt.Sprintf(
					"%s accepts at most %d values", name, eventsMaxFilterValues))
				return
			}
		}

		// Parse optional ``q`` free-text search. Trimmed so a
		// whitespace-only value is treated as absent (matching the
		// dashboard's client-side trim), and length-capped — see
		// eventsMaxQueryLen.
		searchQuery := strings.TrimSpace(q.Get("q"))
		if len(searchQuery) > eventsMaxQueryLen {
			writeError(w, http.StatusBadRequest, fmt.Sprintf(
				"q exceeds maximum length of %d", eventsMaxQueryLen))
			return
		}

		params := store.EventsParams{
			From:                    from,
			To:                      to,
			Flavor:                  q.Get("flavor"),
			EventTypes:              q["event_type"],
			SessionID:               sessionID,
			AgentID:                 agentID,
			Models:                  q["model"],
			ErrorTypes:              q["error_type"],
			CloseReasons:            q["close_reason"],
			EstimatedVia:            q["estimated_via"],
			MatchedEntryIDs:         q["matched_entry_id"],
			OriginatingCallContexts: q["originating_call_context"],
			MCPServers:              q["mcp_server"],
			Terminal:                terminal,
			Frameworks:              q["framework"],
			OSValues:                q["os"],
			Archs:                   q["arch"],
			Hostnames:               q["host"],
			Users:                   q["user"],
			GitBranches:             q["git_branch"],
			GitRepos:                q["git_repo"],
			Orchestrations:          q["orchestration"],
			PythonVersions:          q["python_version"],
			ProcessNames:            q["process_name"],
			Query:                   searchQuery,
			Before:                  before,
			BeforeID:                beforeID,
			Order:                   order,
			Limit:                   limit,
			Offset:                  offset,
		}

		// Facets mode — return per-dimension chip counts over the same
		// filter set instead of the paginated event list.
		if q.Get("facets") == "true" {
			facets, err := s.GetEventFacets(r.Context(), params)
			if err != nil {
				if request.Cancelled(r, err) {
					return
				}
				slog.Error("event facets error", "err", err)
				writeError(w, http.StatusInternalServerError, "internal server error")
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(facets)
			return
		}

		result, err := s.GetEvents(r.Context(), params)
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("list events error", "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(result)
	}
}
