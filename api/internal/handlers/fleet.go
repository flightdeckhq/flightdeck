package handlers

import (
	"encoding/json"
	"log/slog"
	"net/http"
	"strconv"

	"github.com/flightdeckhq/flightdeck/api/internal/request"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

// FleetResponse is the agent-level response body for GET /v1/fleet.
// Rows are agents rather than flavor groups, so each one maps to a
// single agent identity; context_facets carries, for each of the nine
// runtime-context keys, the 50 most common values over the sessions of
// every state, for the dashboard CONTEXT sidebar.
type FleetResponse struct {
	Agents        []store.AgentSummary                 `json:"agents"`
	Total         int                                  `json:"total"`
	Page          int                                  `json:"page"`
	PerPage       int                                  `json:"per_page"`
	ContextFacets map[string][]store.ContextFacetValue `json:"context_facets"`
}

// FleetHandler handles GET /v1/fleet.
//
// @Summary      Get fleet state (agent-level)
// @Description  Returns agents with aggregated state rollup and pagination. Each row also carries sub-agent rollup fields (`agent_role` — null for root agents, the framework-supplied role string when this agent represents a sub-agent identity; `topology` — one of `lone` / `parent` / `child`). `context_facets` counts the sessions, in every state, per value of nine runtime-context keys (`os`, `arch`, `hostname`, `user`, `git_branch`, `git_repo`, `orchestration`, `python_version`, `process_name`): the 50 highest counts of each key, highest first, then by value. A key no session has is absent. Each agent's `recent_sessions` holds its five newest runs, in every state, with `attachments`: the times the run was re-attached, oldest first, always an array, the newest 100, and `end_reason`: the reason the run's newest `session_end` event gives, absent when the run has no end or that end names none.
// @Tags         fleet
// @Produce      json
// @Param        page        query  int     false  "Page number (1-based, default 1)"
// @Param        per_page    query  int     false  "Rows per page (default 50, max 200)"
// @Param        agent_type  query  string  false  "Filter by agent type: 'coding', 'production', or empty for all"
// @Success      200  {object}  FleetResponse
// @Failure      401  {object}  ErrorResponse
// @Failure      500  {object}  ErrorResponse
// @Router       /v1/fleet [get]
func FleetHandler(s store.Querier) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		page := parseIntParam(r, "page", 1)
		perPage := parseIntParam(r, "per_page", 50)
		agentType := r.URL.Query().Get("agent_type")

		if page < 1 {
			page = 1
		}
		if perPage < 1 {
			perPage = 1
		}
		if perPage > 200 {
			perPage = 200
		}
		offset := (page - 1) * perPage

		agents, totalCount, err := s.GetAgentFleet(r.Context(), perPage, offset, agentType)
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("get fleet error", "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}

		// Context facets are best-effort. A failure here must NOT
		// fail the fleet request -- log the error and return an
		// empty map so the dashboard can render without the CONTEXT
		// sidebar instead of breaking the whole page.
		facets, facetsErr := s.GetContextFacets(r.Context())
		if facetsErr != nil {
			if request.Cancelled(r, facetsErr) {
				return
			}
			slog.Warn("get context facets error", "err", facetsErr)
			facets = map[string][]store.ContextFacetValue{}
		}
		if facets == nil {
			facets = map[string][]store.ContextFacetValue{}
		}

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(FleetResponse{
			Agents:        agents,
			Total:         totalCount,
			Page:          page,
			PerPage:       perPage,
			ContextFacets: facets,
		})
	}
}

func parseIntParam(r *http.Request, name string, defaultVal int) int {
	raw := r.URL.Query().Get(name)
	if raw == "" {
		return defaultVal
	}
	val, err := strconv.Atoi(raw)
	if err != nil {
		return defaultVal
	}
	return val
}
