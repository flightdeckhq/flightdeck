// MCP Protection Policy resolve endpoint — sensor / plugin preflight.
// Read-only scope: any valid
// bearer token can hit this endpoint (it's the hot path the sensor
// calls at init() and the plugin calls at SessionStart). GET-only;
// idempotent, safe, cacheable.
//
// The caller sends the address as it has it, with ${VAR} references
// unexpanded; the handler computes the form entries are compared in.
// Returns the decision
// (flavor entry, else global entry, else the global-mode default)
// plus the decision_path so callers can render an
// actionable failure message ("policy X blocked tool Y on flavor Z").

package handlers

import (
	"log/slog"
	"net/http"
	"strings"

	"github.com/flightdeckhq/flightdeck/api/internal/request"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
	"github.com/flightdeckhq/flightdeck/api/mcpidentity"
)

// ResolveMCPPolicyHandler handles GET /v1/mcp-policies/resolve.
//
// @Summary      Resolve MCP policy decision
// @Description  Sensor / plugin preflight. Returns the decision (allow / warn / block) for a server in a flavor -- a flavor entry wins, then a global entry, then the global-mode default -- plus the decision_path that produced it (flavor_entry / global_entry / mode_default). Entries match on the server's address alone (the server name is display metadata); when a scope holds several entries for one address the most restrictive wins. The address is read by the identity algorithm the sensor and the plugin use; ${VAR} references are never expanded, and an entry with a reference matches a query with the same one, whether or not either gives the reference a default (${BASE}/mcp also matches the entry ${BASE:-https://h.example}/mcp). In a command <redacted> stands for a credential among the arguments, in the query as in the entries; an entry that was stored with its credential by version 0.12.2 or earlier is found for a command with any other in its place, where a client finds it for that credential only. A command that cannot be read (more than 8,192 bytes, quotes nested too deep, or in a line for a shell a credential with a character that can start another command) has <redacted> for all its arguments and gets the mode default; no entry can be for it. server_url in the answer is the address as events show it. A URL that cannot be read for certain matches no entry: it gets the strictest of the mode default and what the policies' URL entries decide, allow entries counting for nothing.
// @Tags         mcp-policy
// @Produce      json
// @Param        flavor       query  string  false  "Agent flavor; omit to resolve against global only"
// @Param        server_url   query  string  true   "MCP server URL or stdio command, ${VAR} references unexpanded"
// @Param        server_name  query  string  false  "Server display name; recorded in the fingerprint, not used to match entries"
// @Success      200  {object}  store.MCPPolicyResolveResult
// @Failure      400  {object}  ErrorResponse
// @Failure      401  {object}  ErrorResponse
// @Failure      500  {object}  ErrorResponse
// @Router       /v1/mcp-policies/resolve [get]
func ResolveMCPPolicyHandler(s store.Querier) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		flavor := strings.TrimSpace(r.URL.Query().Get("flavor"))
		serverURL := r.URL.Query().Get("server_url")
		serverName := strings.TrimSpace(r.URL.Query().Get("server_name"))

		if strings.TrimSpace(serverURL) == "" {
			writeError(w, http.StatusBadRequest, "server_url is required")
			return
		}

		shown := mcpidentity.ShownForm(serverURL, mcpidentity.KindEntry, serverName)
		fingerprint := mcpidentity.FingerprintShort(shown, serverName)

		result, err := s.ResolveMCPPolicy(r.Context(), flavor, shown, fingerprint)
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("resolve mcp policy",
				"err", err, "flavor", flavor, "fingerprint", fingerprint)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}
		writeJSON(w, result)
	}
}
