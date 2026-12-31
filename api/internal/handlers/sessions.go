package handlers

import (
	"encoding/json"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/request"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
)

// sessionEventsMaxLimit caps the events_limit query param on
// GET /v1/sessions/{id}. The drawer's page-size pill tops out at 100;
// 1000 leaves meaningful headroom for automation or future UI without
// exposing the unbounded-fetch footgun that motivated drawer pagination
// in the first place.
const sessionEventsMaxLimit = 1000

// SessionResponse is the response body for GET /v1/sessions/{id}.
//
// Attachments is the full history of re-attachments recorded for this
// session (one row per session_start arrival whose session_id matched
// an existing row). It excludes the initial session_start that
// created the row. Empty when the session has only ever run once;
// carries one entry per re-execution for orchestrator-driven agents
// that reuse a stable session_id.
type SessionResponse struct {
	Session     *store.Session `json:"session"`
	Events      []store.Event  `json:"events"`
	Attachments []time.Time    `json:"attachments"`
}

// SessionsHandler handles GET /v1/sessions/{id}.
//
// @Summary      Get session detail
// @Description  Returns session metadata (including effective policy thresholds and `capture_prompts`, the stored capture posture: true, false, or null before a session_start declared it) and events in chronological order. When `events_limit` is provided, the N newest events are returned (still sorted ASC); the drawer uses this to cap the initial fetch on long-running stable sessions.
// @Tags         sessions
// @Produce      json
// @Param        id            path      string  true   "Session UUID"
// @Param        events_limit  query     int     false  "Return at most N newest events (1-1000). Omit for the full history."
// @Success      200  {object}  SessionResponse
// @Failure      400  {object}  ErrorResponse  "id is not a UUID, or events_limit is out of range"
// @Failure      401  {object}  ErrorResponse
// @Failure      404  {object}  ErrorResponse  "Session not found"
// @Failure      500  {object}  ErrorResponse
// @Router       /v1/sessions/{id} [get]
func SessionsHandler(s store.Querier) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		id := strings.TrimPrefix(r.URL.Path, "/v1/sessions/")
		if id == "" {
			writeError(w, http.StatusBadRequest, "session id is required")
			return
		}
		if !uuidRE.MatchString(id) {
			writeError(w, http.StatusBadRequest, "session id must be a UUID")
			return
		}

		// events_limit: optional, 1..sessionEventsMaxLimit. Absent =>
		// full history (limit=0 through to the store). Values outside
		// the range return 400 rather than silently clamping -- silent
		// clamping hides client bugs (e.g. a dashboard regression
		// passing 0 would look like "no events" rather than an error).
		eventsLimit := 0
		if raw := r.URL.Query().Get("events_limit"); raw != "" {
			parsed, err := strconv.Atoi(raw)
			if err != nil || parsed < 1 {
				writeError(w, http.StatusBadRequest, "events_limit must be a positive integer")
				return
			}
			if parsed > sessionEventsMaxLimit {
				writeError(w, http.StatusBadRequest, "events_limit exceeds maximum of 1000")
				return
			}
			eventsLimit = parsed
		}

		session, err := s.GetSession(r.Context(), id)
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("get session error", "id", id, "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}
		if session == nil {
			writeError(w, http.StatusNotFound, "session not found")
			return
		}

		events, err := s.GetSessionEvents(r.Context(), id, eventsLimit)
		if err != nil {
			if request.Cancelled(r, err) {
				return
			}
			slog.Error("get session events error", "id", id, "err", err)
			writeError(w, http.StatusInternalServerError, "internal server error")
			return
		}
		// The worker commits the sessions row before the event row,
		// so a freshly started session can have no events yet. The
		// list is still an empty array, never null: clients iterate
		// it without a guard.
		if events == nil {
			events = []store.Event{}
		}

		// Attachments failure is non-fatal: the session + events are
		// load-bearing for the drawer; the attachment list only marks
		// each re-attachment's session_start (the drawer's ATTACH
		// badge, the swimlane's amber circle). Log and continue with an
		// empty slice so a transient DB hiccup doesn't black out the
		// whole drawer.
		attachments, attErr := s.GetSessionAttachments(r.Context(), id)
		if attErr != nil {
			if request.Cancelled(r, attErr) {
				return
			}
			slog.Warn("get session attachments error", "id", id, "err", attErr)
			attachments = nil
		}
		if attachments == nil {
			attachments = []time.Time{}
		}

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(SessionResponse{
			Session:     session,
			Events:      events,
			Attachments: attachments,
		})
	}
}
