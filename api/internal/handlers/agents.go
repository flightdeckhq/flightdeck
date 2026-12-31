package handlers

import (
	"encoding/json"
	"log/slog"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/request"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

const (
	agentsDefaultLimit = 25
	agentsMaxLimit     = 100

	// maxSummaryAgents bounds the agents one GET /v1/agents/summaries
	// answers for. A hundred ids are 3.7 KB of URL, inside the 8 KB
	// request line proxies commonly allow, and as many agents as one page
	// of the listing holds.
	maxSummaryAgents = 100
)

// multiValue reads a multi-value query parameter, given as key=a,b, as
// key=a&key=b or both. Empty values are dropped.
func multiValue(q url.Values, key string) []string {
	var out []string
	for _, raw := range q[key] {
		for _, v := range strings.Split(raw, ",") {
			v = strings.TrimSpace(v)
			if v != "" {
				out = append(out, v)
			}
		}
	}
	return out
}

// validAgentTypes is the locked agent_type vocabulary for the
// “agent_type“ filter. Matches the CHECK constraint on the agents
// table (“000015_agent_identity_model.up.sql“). Unknown values
// return 400 rather than quietly matching nothing, because the
// alternative — silent "no results" — hides client bugs and blocks
// operators from distinguishing "no data" from "I typed the wrong
// value".
var validAgentTypes = map[string]bool{
	"coding":     true,
	"production": true,
}

// registryClientTypes is the client type registry (contracts/client_types.json,
// pinned by a parity test), in its order. It is the vocabulary of the
// agents.client_type and sessions.client_type CHECK constraints and of
// the client_type filters on /v1/agents and /v1/sessions.
var registryClientTypes = []string{
	"claude_code",
	"flightdeck_sensor",
	"claude_agent_sdk",
	"codex",
	"copilot",
	"opencode",
	"gemini_cli",
	"cursor",
	"otlp",
}

// validClientTypes is registryClientTypes as a set, for lookups.
var validClientTypes = func() map[string]bool {
	m := make(map[string]bool, len(registryClientTypes))
	for _, c := range registryClientTypes {
		m[c] = true
	}
	return m
}()

// validAgentStates is the rollup-state vocabulary. Mirrors the
// sessions.state values the state reconciler computes via LATERAL.
var validAgentStates = map[string]bool{
	"active": true,
	"idle":   true,
	"stale":  true,
	"closed": true,
	"lost":   true,
}

// validAgentSorts lists the handler-level allowed sort columns. The
// store carries the authoritative mapping in
// “store.AllowedAgentSortColumns“; this set exists here so the
// handler can emit a helpful 400 with the allowed names instead of
// delegating the error shape to the store.
var validAgentSorts = map[string]bool{
	"last_seen_at":   true,
	"first_seen_at":  true,
	"agent_name":     true,
	"total_sessions": true,
	"total_tokens":   true,
	"state":          true,
	"user":           true,
	"hostname":       true,
}

// AgentsListHandler handles GET /v1/agents.
//
// @Summary      List agents with filters, search, sort, and pagination
// @Description  Returns agents matching the supplied filters. Multi-value filters (state, agent_type, client_type, hostname, user, os, orchestration) accept comma-separated values and repeated query params; values within a dimension are OR, values across dimensions are AND. `search` is a case-insensitive substring match against `agent_name` and `hostname`. `updated_since` filters on `last_seen_at >= ts`. State is computed via LATERAL subquery against the most-recent session. Each row also carries sub-agent rollup fields (`agent_role` — null for root agents, the framework-supplied role string when this agent represents a sub-agent identity; `topology` — one of `lone` / `parent` / `child`, computed from whether this agent's sessions carry a parent_session_id and whether they are referenced as a parent by other agents). Pagination defaults to 25/page, max 100.
// @Tags         agents
// @Produce      json
// @Param        agent_type      query     string  false  "Filter by agent_type (repeatable/comma: coding, production)"
// @Param        client_type     query     string  false  "Filter by client_type (repeatable/comma; one of: claude_code, flightdeck_sensor, claude_agent_sdk, codex, copilot, opencode, gemini_cli, cursor, otlp)"
// @Param        state           query     string  false  "Filter by rollup state (repeatable/comma: active, idle, stale, closed, lost)"
// @Param        hostname        query     string  false  "Filter by hostname (repeatable/comma, exact match)"
// @Param        user            query     string  false  "Filter by user_name (repeatable/comma, exact match)"
// @Param        os              query     string  false  "Filter by sessions.context.os (EXISTS subquery; matches if ANY session had the OS)"
// @Param        orchestration   query     string  false  "Filter by sessions.context.orchestration (EXISTS subquery)"
// @Param        search          query     string  false  "Case-insensitive substring search on agent_name + hostname"
// @Param        updated_since   query     string  false  "Filter to agents whose last_seen_at >= this ISO-8601 timestamp"
// @Param        sort            query     string  false  "Sort column (default: last_seen_at). One of: last_seen_at, first_seen_at, agent_name, total_sessions, total_tokens, state, user, hostname"
// @Param        order           query     string  false  "asc or desc (default: desc)"
// @Param        limit           query     int     false  "Max results (default 25, max 100)"
// @Param        offset          query     int     false  "Offset for pagination (default 0)"
// @Success      200  {object}  store.AgentListResponse
// @Failure      400  {object}  ErrorResponse  "Invalid filter value, sort column, order direction, or limit over 100"
// @Failure      401  {object}  ErrorResponse  "Missing or invalid bearer token"
// @Failure      500  {object}  ErrorResponse  "Database error"
// @Router       /v1/agents [get]
func AgentsListHandler(s store.Querier) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()

		agentTypes := multiValue(q, "agent_type")
		for _, v := range agentTypes {
			if !validAgentTypes[v] {
				writeError(w, http.StatusBadRequest,
					"invalid agent_type: "+v+". Allowed: coding, production")
				return
			}
		}

		clientTypes := multiValue(q, "client_type")
		for _, v := range clientTypes {
			if !validClientTypes[v] {
				writeError(w, http.StatusBadRequest,
					"invalid client_type: "+v+". Allowed: "+strings.Join(registryClientTypes, ", "))
				return
			}
		}

		states := multiValue(q, "state")
		for _, v := range states {
			if !validAgentStates[v] {
				writeError(w, http.StatusBadRequest,
					"invalid state: "+v+". Allowed: active, idle, stale, closed, lost")
				return
			}
		}

		hostnames := multiValue(q, "hostname")
		users := multiValue(q, "user")
		oses := multiValue(q, "os")
		orchestrations := multiValue(q, "orchestration")
		search := strings.TrimSpace(q.Get("search"))

		var updatedSince *time.Time
		if raw := q.Get("updated_since"); raw != "" {
			parsed, err := time.Parse(time.RFC3339, raw)
			if err != nil {
				writeError(w, http.StatusBadRequest,
					"updated_since must be ISO 8601 format")
				return
			}
			updatedSince = &parsed
		}

		sort := q.Get("sort")
		if sort == "" {
			sort = "last_seen_at"
		}
		if !validAgentSorts[sort] {
			writeError(w, http.StatusBadRequest,
				"invalid sort: "+sort+
					". Allowed: last_seen_at, first_seen_at, agent_name, "+
					"total_sessions, total_tokens, state, user, hostname")
			return
		}

		order := q.Get("order")
		if order == "" {
			order = "desc"
		}
		if order != "asc" && order != "desc" {
			writeError(w, http.StatusBadRequest, "order must be asc or desc")
			return
		}

		limit := agentsDefaultLimit
		if limitStr := q.Get("limit"); limitStr != "" {
			parsed, err := strconv.Atoi(limitStr)
			if err != nil || parsed < 1 {
				writeError(w, http.StatusBadRequest,
					"limit must be a positive integer")
				return
			}
			if parsed > agentsMaxLimit {
				writeError(w, http.StatusBadRequest,
					"limit exceeds maximum of 100")
				return
			}
			limit = parsed
		}

		offset := 0
		if offsetStr := q.Get("offset"); offsetStr != "" {
			parsed, err := strconv.Atoi(offsetStr)
			if err != nil || parsed < 0 {
				writeError(w, http.StatusBadRequest,
					"offset must be a non-negative integer")
				return
			}
			offset = parsed
		}

		result, err := s.ListAgents(r.Context(), store.AgentListParams{
			AgentType:     agentTypes,
			ClientType:    clientTypes,
			State:         states,
			Hostname:      hostnames,
			UserName:      users,
			OS:            oses,
			Orchestration: orchestrations,
			Search:        search,
			UpdatedSince:  updatedSince,
			Sort:          sort,
			Order:         order,
			Limit:         limit,
			Offset:        offset,
		})
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("list agents error", "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(result)
	}
}

// agentSummaryDefaultBucket maps each supported period to its
// natural bucket. 1h and 24h chart per-hour; 7d and 30d chart
// per-day. The caller can override with the “bucket“ query
// param (hour/day/week) — that override is whitelisted in
// validAgentSummaryBuckets.
var agentSummaryDefaultBucket = map[string]string{
	"1h":  "hour",
	"24h": "hour",
	"7d":  "day",
	"30d": "day",
}

var validAgentSummaryPeriods = map[string]bool{
	"1h": true, "24h": true, "7d": true, "30d": true,
}

var validAgentSummaryBuckets = map[string]bool{
	"hour": true, "day": true, "week": true,
}

// summaryWindow reads the period and bucket parameters of the summary
// endpoints and fills in their defaults. problem is the message of a 400,
// or "".
func summaryWindow(q url.Values) (period, bucket, problem string) {
	period = q.Get("period")
	if period == "" {
		period = "7d"
	}
	if !validAgentSummaryPeriods[period] {
		return "", "", "invalid period: must be one of 1h, 24h, 7d, 30d"
	}
	bucket = q.Get("bucket")
	if bucket == "" {
		bucket = agentSummaryDefaultBucket[period]
	}
	if !validAgentSummaryBuckets[bucket] {
		return "", "", "invalid bucket: must be one of hour, day, week"
	}
	return period, bucket, ""
}

// AgentSummaryHandler handles GET /v1/agents/{agent_id}/summary.
//
// @Summary      Get per-agent activity summary
// @Description  Returns totals (tokens, errors, sessions, cost_usd, latency_p50_ms, latency_p95_ms) and a per-bucket time series for one agent over the requested period. Powers the per-agent landing page. `period` is one of `1h`, `24h`, `7d`, `30d` (default `7d`). `bucket` is one of `hour`, `day`, `week`; when omitted it is derived from period (1h/24h → hour, 7d/30d → day). Tokens sum `tokens_total` over `post_call` and `embeddings` events and over the `llm_error` events of streams that failed after the provider billed tokens, the events the session totals and cost count. Errors count `llm_error` events and failed `tool_call` events (a payload error object) — policy events are enforcement decisions, not failures, and MCP failures have their own mcp_error_types indicator. Sessions is `COUNT(DISTINCT session_id)` across events in the window. Latency percentiles use `event_type = 'post_call'` rows only, matching the analytics endpoint convention.
// @Tags         agents
// @Produce      json
// @Param        agent_id  path      string  true   "Agent UUID"
// @Param        period    query     string  false  "Time window: 1h, 24h, 7d (default), 30d"
// @Param        bucket    query     string  false  "Series bucket granularity: hour, day, week. Defaults derived from period."
// @Success      200  {object}  store.AgentSummaryResponse
// @Failure      400  {object}  ErrorResponse  "Invalid UUID, period, or bucket"
// @Failure      401  {object}  ErrorResponse  "Missing or invalid bearer token"
// @Failure      404  {object}  ErrorResponse  "Agent not found"
// @Failure      500  {object}  ErrorResponse  "Database error"
// @Router       /v1/agents/{agent_id}/summary [get]
func AgentSummaryHandler(s store.Querier) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		// Path layout: /v1/agents/{agent_id}/summary. Strip the
		// stable prefix + suffix; whatever is left between them
		// is the candidate UUID. Reject malformed shapes (extra
		// segments, missing /summary suffix) at the boundary.
		path := strings.TrimPrefix(r.URL.Path, "/v1/agents/")
		path = strings.TrimSuffix(path, "/summary")
		path = strings.Trim(path, "/")
		if path == "" || strings.Contains(path, "/") {
			writeError(w, http.StatusBadRequest, "agent_id is required")
			return
		}
		if !uuidRE.MatchString(path) {
			writeError(w, http.StatusBadRequest, "agent_id must be a UUID")
			return
		}

		period, bucket, problem := summaryWindow(r.URL.Query())
		if problem != "" {
			writeError(w, http.StatusBadRequest, problem)
			return
		}

		// 404 path: confirm the agent exists before running the
		// (more expensive) summary aggregate. Reusing GetAgentByID
		// keeps the 404 contract identical to /v1/agents/{id}.
		agent, err := s.GetAgentByID(r.Context(), path)
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("agent summary lookup error", "id", path, "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}
		if agent == nil {
			writeError(w, http.StatusNotFound, "agent not found")
			return
		}

		resp, err := s.AgentSummary(r.Context(), store.AgentSummaryParams{
			AgentID: path,
			Period:  period,
			Bucket:  bucket,
		})
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("agent summary query error", "id", path, "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
	}
}

// AgentSummariesHandler handles GET /v1/agents/summaries.
//
// @Summary      Get the activity summaries of several agents
// @Description  Returns the summary of `GET /v1/agents/{agent_id}/summary` for 1 to 100 agents at once, in the order asked for, so a page of agents asks once. `agent_id` accepts comma-separated values and repeated query params; an id given twice counts once. An agent with no activity in the window has zero totals and an empty series; an id that names no agent is left out. `period` and `bucket` are as on the single route.
// @Tags         agents
// @Produce      json
// @Param        agent_id  query     string  true   "Agent UUIDs (repeatable/comma), 1 to 100"
// @Param        period    query     string  false  "Time window: 1h, 24h, 7d (default), 30d"
// @Param        bucket    query     string  false  "Series bucket granularity: hour, day, week. Defaults derived from period."
// @Success      200  {object}  store.AgentSummariesResponse
// @Failure      400  {object}  ErrorResponse  "No agent_id, a malformed one or more than 100, or an invalid period or bucket"
// @Failure      401  {object}  ErrorResponse  "Missing or invalid bearer token"
// @Failure      500  {object}  ErrorResponse  "Database error"
// @Router       /v1/agents/summaries [get]
func AgentSummariesHandler(s store.Querier) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		var ids []string
		seen := map[string]bool{}
		for _, id := range multiValue(q, "agent_id") {
			if !uuidRE.MatchString(id) {
				writeError(w, http.StatusBadRequest, "agent_id must be a UUID")
				return
			}
			if key := strings.ToLower(id); !seen[key] {
				seen[key] = true
				ids = append(ids, id)
			}
		}
		if len(ids) == 0 {
			writeError(w, http.StatusBadRequest, "agent_id is required")
			return
		}
		if len(ids) > maxSummaryAgents {
			writeError(w, http.StatusBadRequest,
				"too many agent_id values: at most "+strconv.Itoa(maxSummaryAgents))
			return
		}
		period, bucket, problem := summaryWindow(q)
		if problem != "" {
			writeError(w, http.StatusBadRequest, problem)
			return
		}

		resp, err := s.AgentSummaries(r.Context(), ids, period, bucket)
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("agent summaries query error", "agents", len(ids), "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
	}
}
