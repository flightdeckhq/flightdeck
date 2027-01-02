package handlers

import (
	"encoding/json"
	"log/slog"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"

	"github.com/flightdeckhq/flightdeck/api/internal/request"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

// closedAgentFilters are the filters of GET /v1/agents/families whose
// values come from a closed vocabulary. A value outside it is a 400, as
// on GET /v1/agents.
var closedAgentFilters = []struct {
	key     string
	allowed []string
}{
	{"state", []string{"active", "idle", "stale", "closed", "lost"}},
	{"agent_type", []string{"coding", "production"}},
	{"client_type", registryClientTypes},
}

// AgentFamiliesHandler handles GET /v1/agents/families.
//
// @Summary      List the fleet's agents in families
// @Description  The listing of the dashboard's Agents page. Every agent that matches the filters is listed once, in families: an agent, then the matching sub-agents under it at any depth. A sub-agent whose parent does not match heads a family of its own. `sort` and `order` order the families by their first agent and the sub-agents within each. A page holds whole families, at most `limit` agents (a larger family is a page of its own), so pages differ in length: `offset` names a page by the place of any agent on it, the answer's `offset` is the place of the page's first agent, and the next page is at that plus the number of `agents`. An `offset` past the end gives the last page. Each row is as on `GET /v1/fleet`, with `recent_sessions`, and carries `root_agent_id`, the agent that heads its family, unless it heads it itself. `relatives` holds the members of the page's families that the filters left out. `total` counts the agents that match and `fleet_total` all agents. `facets` counts all agents, whatever the filters, per value of each filter but `agent_id` and `q`: the 50 highest counts, highest first, then by value, and the values the request filters by; `more` is how many further values there are.
// @Description  Filters are repeatable: one value of a filter is enough, and all filters apply together. The runtime-context filters (`os`, `arch`, `git_branch`, `git_repo`, `orchestration`, `python_version`, `process_name`) match the context of the agent's latest run, and `framework` any of its five newest runs, as the row shows them.
// @Tags         agents
// @Produce      json
// @Param        q               query     string    false  "Free text: agents whose name, type, client, framework, host, user, runtime context or model (of the five newest runs) contains it, in any letter case"
// @Param        agent_id        query     []string  false  "Only these agents (UUID, at most 100)"  collectionFormat(multi)
// @Param        state           query     []string  false  "Rolled-up state: active, idle, stale, closed, lost"  collectionFormat(multi)
// @Param        agent_type      query     []string  false  "Agent type: coding, production"  collectionFormat(multi)
// @Param        client_type     query     []string  false  "Client type: claude_code, flightdeck_sensor, claude_agent_sdk, codex, copilot, opencode, gemini_cli, cursor, otlp"  collectionFormat(multi)
// @Param        framework       query     []string  false  "Framework of one of the five newest runs"  collectionFormat(multi)
// @Param        hostname        query     []string  false  "Host name"  collectionFormat(multi)
// @Param        user            query     []string  false  "User name"  collectionFormat(multi)
// @Param        os              query     []string  false  "Operating system of the latest run"  collectionFormat(multi)
// @Param        arch            query     []string  false  "Architecture of the latest run"  collectionFormat(multi)
// @Param        git_branch      query     []string  false  "Git branch of the latest run"  collectionFormat(multi)
// @Param        git_repo        query     []string  false  "Git repository of the latest run"  collectionFormat(multi)
// @Param        orchestration   query     []string  false  "Orchestration platform of the latest run"  collectionFormat(multi)
// @Param        python_version  query     []string  false  "Python version of the latest run"  collectionFormat(multi)
// @Param        process_name    query     []string  false  "Process name of the latest run"  collectionFormat(multi)
// @Param        sort            query     string    false  "Sort column (default last_seen_at): agent_name, state, topology, tokens_7d, latency_p95_7d, errors_7d, sessions_7d, cost_usd_7d, last_seen_at. The _7d columns are the totals of GET /v1/agents/summaries with period=7d"
// @Param        order           query     string    false  "asc or desc (default desc)"
// @Param        limit           query     int       false  "Agents per page (default 25, max 100)"
// @Param        offset          query     int       false  "The place of an agent on the page asked for, from 0 (default 0)"
// @Success      200  {object}  store.AgentFamiliesResponse
// @Failure      400  {object}  ErrorResponse  "Invalid filter value, agent_id, sort column, order, limit or offset"
// @Failure      401  {object}  ErrorResponse  "Missing or invalid bearer token"
// @Failure      500  {object}  ErrorResponse  "Database error"
// @Router       /v1/agents/families [get]
func AgentFamiliesHandler(s store.Querier) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		params, problem := agentFamiliesParams(r.URL.Query())
		if problem != "" {
			writeError(w, http.StatusBadRequest, problem)
			return
		}
		result, err := s.ListAgentFamilies(r.Context(), params)
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("list agent families error", "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(result)
	}
}

// agentFamiliesParams reads the query of GET /v1/agents/families. problem
// is the message of a 400, or "". A filter's values are taken whole: a
// branch or a process name may hold a comma.
func agentFamiliesParams(q url.Values) (params store.AgentFamiliesParams, problem string) {
	params = store.AgentFamiliesParams{
		AgentIDs: q["agent_id"],
		Filters:  map[string][]string{},
		Query:    strings.TrimSpace(q.Get("q")),
		Sort:     q.Get("sort"),
		Order:    q.Get("order"),
		Limit:    agentsDefaultLimit,
	}
	if len(params.AgentIDs) > agentsMaxLimit {
		return params, "too many agent_id values: at most " + strconv.Itoa(agentsMaxLimit)
	}
	for _, id := range params.AgentIDs {
		if !uuidRE.MatchString(id) {
			return params, "agent_id must be a UUID"
		}
	}
	for _, key := range store.AgentFacetKeys {
		for _, v := range q[key] {
			if v != "" {
				params.Filters[key] = append(params.Filters[key], v)
			}
		}
	}
	for _, f := range closedAgentFilters {
		for _, v := range params.Filters[f.key] {
			if !slices.Contains(f.allowed, v) {
				return params, "invalid " + f.key + ": " + v + ". Allowed: " + strings.Join(f.allowed, ", ")
			}
		}
	}
	if params.Sort == "" {
		params.Sort = "last_seen_at"
	}
	if !slices.Contains(store.AgentFamilySorts, params.Sort) {
		return params, "invalid sort: " + params.Sort + ". Allowed: " + strings.Join(store.AgentFamilySorts, ", ")
	}
	if params.Order == "" {
		params.Order = "desc"
	}
	if params.Order != "asc" && params.Order != "desc" {
		return params, "order must be asc or desc"
	}
	if raw := q.Get("limit"); raw != "" {
		limit, err := strconv.Atoi(raw)
		if err != nil || limit < 1 {
			return params, "limit must be a positive integer"
		}
		if limit > agentsMaxLimit {
			return params, "limit exceeds maximum of " + strconv.Itoa(agentsMaxLimit)
		}
		params.Limit = limit
	}
	if raw := q.Get("offset"); raw != "" {
		offset, err := strconv.Atoi(raw)
		if err != nil || offset < 0 {
			return params, "offset must be a non-negative integer"
		}
		params.Offset = offset
	}
	return params, ""
}
