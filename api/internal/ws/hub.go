// Package ws provides a WebSocket hub that broadcasts the fleet
// notifications of the storage Bus to all connected dashboard clients.
package ws

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"time"

	"github.com/flightdeckhq/flightdeck/api/internal/store"
	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/gorilla/websocket"
)

// notifyReconnectDelay is how long ListenNotify waits before subscribing
// again after its subscription fails or closes (on Postgres, the LISTEN
// connection dropped) — fast enough to recover quickly, slow enough not
// to hammer a database that is restarting.
const notifyReconnectDelay = 3 * time.Second

// errShuttingDown is Register's reason for not letting a client in once
// the server has begun to shut down.
var errShuttingDown = errors.New("the server is shutting down")

// errSubscriptionClosed is the listener's reason for resubscribing when
// the bus closed its channel before the context ended.
var errSubscriptionClosed = errors.New("fleet subscription closed")

// writeTimeout is how long WritePump gives one message to be written. A
// write returns once the connection has taken the few kilobytes of a
// message, so it only waits for a client that has read nothing for as
// long as it takes to fill the connection's buffers. Ten seconds lets a
// slow link catch up; past them the client is let go, since its write
// would otherwise hold the pump and the handler for as long as it keeps
// the connection.
const writeTimeout = 10 * time.Second

// subscriptionLostFrame closes the streams that are open when the hub's
// subscription is lost: 1012 (service restart) is the close code that
// tells a client it may reconnect.
var subscriptionLostFrame = websocket.FormatCloseMessage(websocket.CloseServiceRestart,
	"live updates were interrupted; reconnect and load again")

// broadcastChannelBuffer is how many messages may wait for the hub's loop
// before the listener that brings them waits too. The loop only hands each
// one to the clients' queues, so a few wait at most; 256 is a burst as large
// as the one a subscription of the bus holds.
const broadcastChannelBuffer = 256

// clientQueueSize bounds each client's outbound queue. It holds a message
// per stored event or state change, hundreds a second while a run is busy.
// WritePump empties it into the connection, whose own buffers take far more
// (over a thousand messages on Linux), so it fills only once those are full
// too: for a client that has stopped reading, or whose link is slower than
// the stream. A burst, however long, does not make an open dashboard one: it
// reads each message as it arrives and renders for many at once. A client
// whose queue is full is dropped at the next message, and catches up by
// reconnecting. A message is a few kilobytes, so 64 keep a stalled client to
// a few hundred kilobytes of the hub's memory; more would only let it fall
// further behind before it is dropped.
const clientQueueSize = 64

// Fleet update message types broadcast to dashboard WebSocket clients.
// These appear in the “type“ field of fleetUpdate / directivesChanged
// payloads and are the wire contract with dashboard/src/store/fleet.ts.
const (
	msgTypeSessionStart     = "session_start"
	msgTypeSessionEnd       = "session_end"
	msgTypeSessionUpdate    = "session_update"
	msgTypeDirectivesChange = "directives_changed"
)

// Client is a single WebSocket connection's place in the Hub: the queue
// of messages WritePump sends on the connection.
type Client struct {
	send chan []byte
	// closeFrame is the close frame WritePump sends once send is closed;
	// nil sends none. The hub's loop sets it before it closes send.
	closeFrame []byte
}

// Hub manages WebSocket client connections and broadcasts messages.
type Hub struct {
	clients    map[*Client]struct{}
	register   chan *Client
	unregister chan *Client
	// broadcast carries the messages for every client in the order the
	// subscription brought them, then nil when that subscription is lost.
	broadcast chan []byte
	mu        sync.RWMutex
	store     store.Querier
	// subscribed is closed while the hub is subscribed to the fleet
	// channel, and open before the first subscription and between a lost
	// one and the next. Register waits for it. Guarded by mu.
	subscribed chan struct{}
	// ended is closed when Run returns.
	ended chan struct{}
	// shutdown is closed when the server begins to shut down, which ends
	// every wait in Register.
	shutdown     chan struct{}
	shutdownOnce sync.Once
}

// NewHub creates a Hub with access to the store for enriching NOTIFY payloads.
func NewHub(s store.Querier) *Hub {
	return &Hub{
		clients:    make(map[*Client]struct{}),
		register:   make(chan *Client),
		unregister: make(chan *Client),
		broadcast:  make(chan []byte, broadcastChannelBuffer),
		store:      s,
		subscribed: make(chan struct{}),
		ended:      make(chan struct{}),
		shutdown:   make(chan struct{}),
	}
}

// BeginShutdown ends every wait in Register, now and from here on, so a
// client the hub has not let in yet does not hold up the HTTP server's
// drain. The clients it has stay until Run ends.
func (h *Hub) BeginShutdown() {
	h.shutdownOnce.Do(func() { close(h.shutdown) })
}

// closeAndRemove closes the client's send channel and removes it
// from the hub map. A shared helper so every close
// path follows the same map-presence-then-close pattern. Caller
// MUST hold “h.mu“ (write lock) -- the helper does not acquire
// the lock so it composes cleanly with multi-client iteration in
// the broadcast branch.
func (h *Hub) closeAndRemove(c *Client) {
	if _, ok := h.clients[c]; !ok {
		return
	}
	close(c.send)
	delete(h.clients, c)
}

// Run starts the hub event loop. Blocks until ctx is cancelled. It is
// called once in a hub's life.
//
// Run is a single goroutine; every map mutation and channel close
// happens on this goroutine, serialized by the select. The h.mu
// write lock additionally protects ClientCount readers from
// observing torn state. This invariant is what makes the
// "double-close channel" class of bug structurally impossible
// here.
func (h *Hub) Run(ctx context.Context) {
	defer close(h.ended)
	for {
		select {
		case <-ctx.Done():
			h.mu.Lock()
			for c := range h.clients {
				h.closeAndRemove(c)
			}
			h.mu.Unlock()
			return

		case client := <-h.register:
			h.mu.Lock()
			h.clients[client] = struct{}{}
			h.mu.Unlock()

		case client := <-h.unregister:
			h.mu.Lock()
			h.closeAndRemove(client)
			h.mu.Unlock()

		case msg := <-h.broadcast:
			h.mu.Lock()
			if msg == nil {
				slog.Info("closing the live streams: the fleet subscription was lost", "streams", len(h.clients))
			}
			for client := range h.clients {
				if msg == nil {
					client.closeFrame = subscriptionLostFrame
					h.closeAndRemove(client)
					continue
				}
				select {
				case client.send <- msg:
				default:
					// Client send buffer full -- close and remove
					h.closeAndRemove(client)
				}
			}
			h.mu.Unlock()
		}
	}
}

// Register adds a client to the hub once the hub is subscribed to the
// fleet channel: every notification the subscription delivers after it
// returns is broadcast to the client. The bus keeps nothing for a
// subscription that starts later, so a client let in before the hub
// listens would miss what is published in between and never learn of it.
// For the same reason a lost subscription closes the clients the hub has,
// and a client that comes back waits here for the next one. Returns an
// error, with no client registered, when ctx ends or the server begins to
// shut down first.
func (h *Hub) Register(ctx context.Context) (*Client, error) {
	for {
		subscribed := h.subscription()
		select {
		case <-subscribed:
		case <-h.shutdown:
			return nil, errShuttingDown
		case <-ctx.Done():
			return nil, ctx.Err()
		}
		client := &Client{send: make(chan []byte, clientQueueSize)}
		select {
		case h.register <- client:
		case <-h.shutdown:
			return nil, errShuttingDown
		case <-ctx.Done():
			return nil, ctx.Err()
		}
		// While the subscription is the one waited for, its loss is still
		// to come, and Run closes this client with the others. Once it is
		// lost, Run may have closed them before it took this client, which
		// would then stay open and miss the gap: it waits again instead.
		if h.subscription() == subscribed {
			return client, nil
		}
		h.Unregister(client)
	}
}

// subscription returns the channel that is closed while the hub is
// subscribed to the fleet channel. Each subscription has one of its own.
func (h *Hub) subscription() <-chan struct{} {
	h.mu.RLock()
	defer h.mu.RUnlock()
	return h.subscribed
}

// setSubscribed records whether the hub is subscribed to the fleet
// channel. The one listener calls it with true and false in turn.
func (h *Hub) setSubscribed(on bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if on {
		close(h.subscribed)
		return
	}
	h.subscribed = make(chan struct{})
}

// Unregister removes a client from the hub. A hub whose loop has ended
// has closed and removed every client, so there is nothing left to do.
func (h *Hub) Unregister(client *Client) {
	select {
	case h.unregister <- client:
	case <-h.ended:
	}
}

// ClientCount returns the number of connected clients (test helper).
func (h *Hub) ClientCount() int {
	h.mu.RLock()
	defer h.mu.RUnlock()
	return len(h.clients)
}

// Broadcast sends a message to all connected clients. A nil message closes
// them all, with subscriptionLostFrame. A hub whose loop has ended has no
// clients to send it to.
func (h *Hub) Broadcast(msg []byte) {
	select {
	case h.broadcast <- msg:
	case <-h.ended:
	}
}

// WritePump sends messages from the client's send channel to the WebSocket,
// each within writeTimeout, and the client's close frame, when it has one,
// once the hub has closed the channel. It closes the connection when it
// returns, which ends the handler's read. Runs in its own goroutine per
// client.
func WritePump(client *Client, conn *websocket.Conn) {
	defer func() {
		_ = conn.Close()
	}()

	for msg := range client.send {
		_ = conn.SetWriteDeadline(time.Now().Add(writeTimeout))
		if err := conn.WriteMessage(websocket.TextMessage, msg); err != nil {
			slog.Debug("write pump error", "err", err)
			return
		}
	}
	if client.closeFrame != nil {
		if err := conn.WriteControl(websocket.CloseMessage, client.closeFrame, time.Now().Add(writeTimeout)); err != nil {
			slog.Debug("write pump close error", "err", err)
		}
	}
}

// notifyPayload is the raw payload of a fleet notification. EventID
// gives the hub a deterministic pointer to the triggering event:
// without it, listenOnce would call GetSessionEvents and pick the
// tail, which races with concurrent inserts whenever paired events
// (post_call + tool_call within ~200 ms, common after the plugin's
// PostToolUse flush) commit close together. See
// workers/internal/writer/notify.go for the writer side of the
// contract.
//
// An empty EventID is a state-only change: the worker changed the
// session row without writing an event (the reconciler marked it stale
// or lost, or a child's event revived it). The hub then broadcasts the
// session it re-reads as a session_update with no last_event.
type notifyPayload struct {
	SessionID string `json:"session_id"`
	EventType string `json:"event_type"`
	EventID   string `json:"event_id"`
}

// fleetUpdate is the enriched payload broadcast to WebSocket clients.
//
// AgentState is the session's agent's rolled-up state as the agent
// endpoints compute it (active when any of its runs is active, else its
// newest run's state), read at broadcast time. A page holds only some
// of an agent's runs, so the dashboard takes the agent's badge from
// here rather than from the runs it has. Omitted when the session has
// no agent or the read fails.
type fleetUpdate struct {
	Type       string         `json:"type"`
	Session    *store.Session `json:"session"`
	LastEvent  *store.Event   `json:"last_event,omitempty"`
	AgentState string         `json:"agent_state,omitempty"`
}

// listenOnce subscribes to the fleet channel and broadcasts every
// notification until the subscription closes or ctx is cancelled. A
// subscription that closes on its own was lost: what is published until
// the next one reaches no client, so every client is closed.
func (h *Hub) listenOnce(ctx context.Context, bus storage.Bus) error {
	ch, err := bus.Subscribe(ctx, store.NotifyChannel)
	if err != nil {
		return fmt.Errorf("subscribe: %w", err)
	}
	h.setSubscribed(true)
	slog.Info("listening for fleet notifications", "channel", store.NotifyChannel)
	for payload := range ch {
		if msg := h.fleetMessage(ctx, payload); msg != nil {
			h.Broadcast(msg)
		}
	}
	// Before the clients are closed, so that Register holds a client that
	// comes back at once, and sees the loss of any client Run takes after
	// it closed the others.
	h.setSubscribed(false)
	if ctx.Err() != nil {
		return ctx.Err()
	}
	h.Broadcast(nil)
	return errSubscriptionClosed
}

// fleetMessage turns one flightdeck_fleet notification into the
// WebSocket message to broadcast, or nil when there is nothing to send
// (a payload that does not parse, or a session or event that cannot be
// read). It re-reads the session rather than trusting anything in the
// payload, so a broadcast always carries the row as it is now, never
// older than the change that sent the notification.
func (h *Hub) fleetMessage(ctx context.Context, payload string) []byte {
	// Special-case the directive-registered sentinel emitted by
	// store.RegisterDirectives. It is a literal non-JSON string with
	// no session_id, so JSON-parsing it would spam the warn log on
	// every directive registration. Re-broadcast as the typed
	// directives_changed message so future client code can react to
	// directive registration in real time.
	if payload == store.NotifyDirectiveRegistered {
		msg, _ := json.Marshal(map[string]string{"type": msgTypeDirectivesChange})
		return msg
	}

	// Parse the thin NOTIFY payload to get session_id
	var np notifyPayload
	if jsonErr := json.Unmarshal([]byte(payload), &np); jsonErr != nil {
		slog.Warn("invalid NOTIFY payload", "payload", payload, "err", jsonErr)
		return nil
	}

	if np.SessionID == "" {
		slog.Warn("NOTIFY payload missing session_id", "payload", payload)
		return nil
	}

	// Fetch the full session from the store
	session, fetchErr := h.store.GetSession(ctx, np.SessionID)
	if fetchErr != nil {
		slog.Warn("failed to fetch session for WS broadcast", "session_id", np.SessionID, "err", fetchErr)
		return nil
	}
	if session == nil {
		slog.Debug("session not found for WS broadcast", "session_id", np.SessionID)
		return nil
	}

	// Fetch exactly the event that triggered this NOTIFY. A
	// direct GetEvent(event_id) is O(1) (indexed PK lookup)
	// rather than O(N) over the session's event history, and
	// eliminates the NOTIFY->SELECT race where
	// GetSessionEvents + tail would return a later event when
	// paired writes committed in quick succession. A state-only
	// change carries no event id and broadcasts the session alone.
	var lastEvent *store.Event
	if np.EventID != "" {
		event, evtErr := h.store.GetEvent(ctx, np.EventID)
		if evtErr != nil {
			slog.Warn("failed to fetch event for WS broadcast",
				"event_id", np.EventID,
				"session_id", np.SessionID,
				"err", evtErr,
			)
			return nil
		}
		if event == nil {
			// Possible when the NOTIFY arrives at the hub
			// before the insert transaction has committed
			// (uncommon but valid). Skip the broadcast; the
			// client has no update to apply, and the event
			// will be picked up by the next bulk fetch or
			// drawer open.
			slog.Warn("event not found for WS broadcast",
				"event_id", np.EventID,
				"session_id", np.SessionID,
			)
			return nil
		}
		lastEvent = event
	}

	// The agent's rolled-up state, read after the session so it is at
	// least as new as the change being broadcast. A failed read only
	// drops the field: the session update is still worth sending, and
	// the dashboard keeps the agent's badge as it was.
	var agentState string
	if session.AgentID != nil && *session.AgentID != "" {
		state, stateErr := h.store.GetAgentState(ctx, *session.AgentID)
		if stateErr != nil {
			slog.Warn("failed to read agent state for WS broadcast",
				"agent_id", *session.AgentID,
				"session_id", np.SessionID,
				"err", stateErr,
			)
		} else {
			agentState = state
		}
	}

	// Determine update type from event_type
	var updateType string
	switch np.EventType {
	case msgTypeSessionStart:
		updateType = msgTypeSessionStart
	case msgTypeSessionEnd:
		updateType = msgTypeSessionEnd
	default:
		updateType = msgTypeSessionUpdate
	}

	// Build the enriched payload. fleetUpdate is composed of typed
	// *store.Session and *store.Event fields whose JSON tags use only
	// Go-marshalable primitives, so json.Marshal cannot fail in
	// practice. Log at debug rather than error and send nothing -- a
	// real failure here would indicate corrupted db state surfacing
	// through the typed structs and would already have been logged
	// upstream.
	msg, marshalErr := json.Marshal(fleetUpdate{
		Type:       updateType,
		Session:    session,
		LastEvent:  lastEvent,
		AgentState: agentState,
	})
	if marshalErr != nil {
		slog.Debug("marshal fleet update (unexpected; typed structs)", "err", marshalErr)
		return nil
	}
	return msg
}

// ListenNotify subscribes to the fleet channel of bus with automatic
// resubscription on failure. Blocks until ctx is cancelled.
func (h *Hub) ListenNotify(ctx context.Context, bus storage.Bus) {
	for {
		if ctx.Err() != nil {
			return
		}
		if err := h.listenOnce(ctx, bus); err != nil {
			if ctx.Err() != nil {
				return
			}
			slog.Error("fleet notification listener error, resubscribing", "delay", notifyReconnectDelay, "err", err)
			select {
			case <-ctx.Done():
				return
			case <-time.After(notifyReconnectDelay):
			}
		}
	}
}
