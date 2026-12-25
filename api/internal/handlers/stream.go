package handlers

import (
	"log/slog"
	"net/http"
	"strings"

	"github.com/flightdeckhq/flightdeck/api/internal/auth"
	"github.com/flightdeckhq/flightdeck/api/internal/ws"
	"github.com/gorilla/websocket"
)

var upgrader = websocket.Upgrader{
	CheckOrigin: func(_ *http.Request) bool { return true },
}

// StreamHandler handles WS /v1/stream.
//
// The WebSocket upgrade handshake cannot carry an Authorization
// header from the browser (the standard WebSocket API does not
// expose a way to set request headers), so this handler additionally
// accepts the bearer token as a ?token= query parameter. When a
// validator is provided, both sources are checked -- Authorization
// header first, then query string -- and the connection is rejected
// with 401 before upgrade if neither resolves to a valid token.
// Passing validator=nil skips auth entirely and is only used by
// NewForTesting.
//
// @Summary      Real-time fleet stream
// @Description  WebSocket connection for real-time fleet state updates. Upgrades HTTP to WebSocket. Accepts bearer token via the Authorization header OR `?token=` query parameter (browsers cannot set headers on the WS upgrade).
// @Tags         stream
// @Param        token  query  string  false  "Bearer token, alternative to Authorization header"
// @Produce      json,plain
// @Success      101  {string}  string  "Switching Protocols: the connection is a WebSocket"
// @Failure      400  {string}  string  "Not a WebSocket handshake: no Connection: Upgrade header, a Sec-WebSocket-Version other than 13, or no valid Sec-WebSocket-Key (text)"
// @Failure      401  {object}  ErrorResponse  "No token, or not a valid one"
// @Failure      426  {string}  string  "Connection: Upgrade without Upgrade: websocket (text)"
// @Failure      500  {object}  ErrorResponse
// @Router       /v1/stream [get]
func StreamHandler(hub *ws.Hub, validator *auth.Validator) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if validator != nil {
			raw := extractStreamToken(r)
			if raw == "" {
				http.Error(w, `{"error":"missing bearer token"}`, http.StatusUnauthorized)
				return
			}
			result, err := validator.Validate(r.Context(), raw)
			if err != nil {
				slog.Error("stream auth error", "err", err)
				http.Error(w, `{"error":"auth lookup error"}`, http.StatusInternalServerError)
				return
			}
			if !result.Valid {
				reason := result.Reason
				if reason == "" {
					reason = "invalid token"
				}
				http.Error(w, `{"error":"`+reason+`"}`, http.StatusUnauthorized)
				return
			}
		}

		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			slog.Error("websocket upgrade error", "err", err)
			return
		}

		client := hub.Register(conn)
		go ws.WritePump(client)

		// Read pump: wait for close or error
		for {
			if _, _, err := conn.ReadMessage(); err != nil {
				hub.Unregister(client)
				break
			}
		}
	}
}

// extractStreamToken reads the bearer token from either the standard
// Authorization header or the ?token= query parameter. Returns the
// empty string when neither source provides a non-empty token.
//
// Known residual risk: a token in the URL may be
// captured by reverse-proxy access logs, browser history, and CDN
// caches. The standard browser WebSocket API cannot set custom
// headers on the upgrade request, so we accept ?token= as a
// fallback. The mitigation roadmap is a per-connection ticket
// exchange (POST /v1/stream/ticket returns a single-use 60s-TTL
// nonce; WS upgrade accepts ?ticket=<uuid>) which moves the long-
// lived bearer off the URL surface entirely. Tracked on the
// roadmap because (1) the dashboard side must switch in lockstep,
// and (2) any caller that scripts the stream from outside the
// browser would need to pre-fetch a ticket.
func extractStreamToken(r *http.Request) string {
	if h := r.Header.Get("Authorization"); strings.HasPrefix(h, "Bearer ") {
		return strings.TrimPrefix(h, "Bearer ")
	}
	if t := r.URL.Query().Get("token"); t != "" {
		// Don't log the token itself; do log that this code path
		// took the URL fallback so operators can audit how often
		// it's used vs. header-based auth.
		slog.Debug("stream: token sourced from query parameter (residual risk: token on the URL surface)",
			"client_ip", r.RemoteAddr,
		)
		return t
	}
	return ""
}
