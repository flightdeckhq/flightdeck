package agenthook

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"net"
	"net/http"
	"net/http/httptrace"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/ingestion/identity"
	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
)

const (
	// connectLimit and requestLimit bound one request, so that a server
	// that does not answer costs a gate one attempt and not its whole time.
	connectLimit = time.Second
	requestLimit = 1500 * time.Millisecond

	// pause is how long no hook tries again after a request got no answer:
	// a person's tool calls then wait once per half minute, not each time.
	pause = 30 * time.Second

	// maxOwed bounds the events kept per agent, and owedFor how long. The
	// server refuses an event older than 48 hours; the hour is for clocks
	// that differ and for an outage that ends just then.
	maxOwed = 200
	owedFor = 47 * time.Hour

	// maxBody is the largest event body sent, the plugin's and the sensor's
	// limit: ingestion and its bus take 1 MiB, and ingestion adds to it.
	maxBody = 768 << 10

	// maxResponse bounds what is read of an answer, which is a few hundred
	// bytes.
	maxResponse = 64 << 10

	// maxID bounds an agent's own session id.
	maxID = 128
)

const (
	eventsPath    = "/ingest/v1/events"
	heartbeatPath = "/ingest/v1/heartbeat"
)

// The event types the runner itself treats apart.
const (
	sessionStart    = "session_start"
	sessionEnd      = "session_end"
	directiveResult = "directive_result"
)

// turnID is the form the event contract gives a turn's id.
var turnID = regexp.MustCompile(`^[!-~]{1,128}$`)

// textFields are the event fields that hold what a person, a model or a
// tool wrote. One of them in Event.Fields is treated as if it were in
// Event.Text.
var textFields = []string{
	"content", "has_content", "tool_input", "tool_output", "tool_result", "arguments", "rendered", "incoming_message", "outgoing_message",
}

// toolInputs are the text fields that hold what a tool was called with.
var toolInputs = []string{"tool_input", "arguments"}

// errorText are the fields of an event's error with text of a provider, a
// tool or an MCP server.
var errorText = []string{"message", "error_message", "data"}

// Event is one event to report.
type Event struct {
	Type string
	// Session is the agent's own id of the session, SubAgent its id of a
	// sub-agent that has no session id of its own. Parent is the agent's
	// own id of the session that started this one, for a sub-agent that
	// has a session id of its own.
	Session, SubAgent, Parent string
	// Role is a sub-agent's role.
	Role string
	// Unique is what makes the event unique in its session. Its id is made
	// from it, so an event sent twice is stored once.
	Unique string
	// Turn is the id of the turn the event belongs to, "" for none.
	Turn string
	// At is when it happened, now when zero.
	At time.Time
	// Fields holds the event's other fields. The message, error_message and
	// data of an "error" count as text even when they are a fixed phrase:
	// without content, its error_type says what failed.
	Fields map[string]any
	// Text holds the fields with what a person, a model or a tool wrote:
	// "content", or an "error" with its message. They are laid over Fields
	// while content is on, and never written to disk.
	//
	// While tool inputs are off, "tool_input", "arguments" and the error
	// text of a tool event are left out too. The runner does not look
	// inside other fields: a handler that puts a tool's input into
	// "content" or "signal_data" does so only when
	// Run.File.CaptureToolInputs is true.
	Text map[string]any
}

// root reports whether the event is of a session that no other started.
func (e Event) root() bool { return e.SubAgent == "" && e.Parent == "" }

// key names the state of the session the event is of.
func (e Event) key() string {
	if e.SubAgent != "" {
		return sessionKey(e.Session + "/" + e.SubAgent)
	}
	return sessionKey(e.Session)
}

// ofTool reports whether the event is of a tool or an MCP server, whose
// error text can quote the input: a failed edit names the text it looked
// for.
func (e Event) ofTool() bool { return e.Type == "tool_call" || strings.HasPrefix(e.Type, "mcp_") }

// withoutText is an event's error without its text, nil when it is no
// object and so may be nothing but text.
func withoutText(failure any) (map[string]json.RawMessage, error) {
	data, err := json.Marshal(failure)
	if err != nil {
		return nil, err
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal(data, &fields) != nil {
		return nil, nil
	}
	maps.DeleteFunc(fields, func(name string, _ json.RawMessage) bool {
		return slices.ContainsFunc(errorText, func(s string) bool { return strings.EqualFold(s, name) })
	})
	return fields, nil
}

// payload is the event as ingestion takes it, without and with what Text
// holds. The runner's own fields win over the handler's.
func (r *Run) payload(e Event) (bare, full map[string]any, err error) {
	if e.Session == "" || len(e.Session) > maxID || len(e.SubAgent) > maxID || len(e.Parent) > maxID {
		return nil, nil, fmt.Errorf("a session id of 1 to %d bytes is needed", maxID)
	}
	if e.Type == "" || e.Unique == "" {
		return nil, nil, errors.New("an event needs a type and what makes it unique")
	}
	sessionID := func(name string) string { return identity.UUID5(identity.NamespaceFlightdeck, name) }

	bare = maps.Clone(e.Fields)
	if bare == nil {
		bare = map[string]any{}
	}
	text := map[string]any{}
	for _, name := range textFields {
		if v, ok := bare[name]; ok {
			text[name] = v
			delete(bare, name)
		}
	}
	// A directive_result's error is a sentence of the runner's own.
	if failure, ok := bare["error"]; ok && e.Type != directiveResult {
		text["error"] = failure
		delete(bare, "error")
		rest, err := withoutText(failure)
		if err != nil {
			return nil, nil, err
		}
		if rest != nil {
			bare["error"] = rest
		}
	}
	maps.Copy(text, e.Text)

	f, id := r.File, r.agent.ID
	if !f.CaptureToolInputs {
		for _, name := range toolInputs {
			delete(text, name)
		}
		if e.ofTool() {
			delete(text, "error")
		}
	}
	clientType := strings.ReplaceAll(id, "-", "_")
	name := f.User + "@" + f.Hostname
	own := map[string]any{
		"id":              sessionID(identity.EventName(id, e.Session, e.Unique)),
		"event_type":      e.Type,
		"session_id":      sessionID(identity.SessionName(id, e.Session)),
		"agent_id":        identity.AgentID("coding", f.User, f.Hostname, clientType, name, e.Role),
		"agent_name":      name,
		"agent_type":      "coding",
		"client_type":     clientType,
		"user":            f.User,
		"hostname":        f.Hostname,
		"host":            f.Hostname,
		"flavor":          f.Flavor,
		"framework":       id,
		"capture_prompts": f.CapturePrompts,
		"timestamp":       e.At.UTC().Format(time.RFC3339Nano),
		"has_content":     false,
		"content":         nil,
	}
	if e.SubAgent != "" {
		own["session_id"] = sessionID(identity.SubAgentName(id, e.Session, e.SubAgent))
		own["parent_session_id"] = sessionID(identity.SessionName(id, e.Session))
	} else if e.Parent != "" {
		own["parent_session_id"] = sessionID(identity.SessionName(id, e.Parent))
	}
	if role := identity.TrimRole(e.Role); role != "" {
		own["agent_role"] = role
		own["agent_name"] = name + "/" + role
	}
	if e.Type == sessionStart {
		own["sensor_version"] = r.version
	}
	maps.Copy(bare, own)
	delete(bare, "turn_id")
	turnless := e.Type == sessionEnd || e.Type == directiveResult || e.Type == sessionStart && e.root()
	if !turnless && turnID.MatchString(e.Turn) {
		bare["turn_id"] = e.Turn
	}

	full = bare
	if f.CapturePrompts && len(text) > 0 {
		full = maps.Clone(bare)
		for k, v := range text {
			if _, ours := own[k]; !ours || k == "content" {
				full[k] = v
			}
		}
		full["has_content"] = full["content"] != nil
	}
	return bare, full, nil
}

// Post reports one event. sent is true when the server took it. An event
// that could not be sent is kept, without its Text, for a later hook. The
// error is an event no server would take.
//
// In a hook that can only report (Agent.Reports) the events kept from before
// go first and can take all the time ctx has. A gate sends its own event
// first, and kept ones after it for at most gateOwed in all; only a
// session_end, and the start of a session whose last end is kept, stay
// behind them.
//
// A session_end of a session that a directive stopped is the stop's
// (EndStopped), and after it nothing is sent: sent is then false. What a
// directive in an answer owes is sent before Post returns.
func (r *Run) Post(ctx context.Context, e Event) (sent bool, err error) {
	if _, stopped := r.stopOf(ctx, e); stopped && e.Type == sessionEnd {
		_, sent, err = r.endStopped(ctx, e)
		return sent, err
	}
	if r.over(e) {
		return false, nil
	}
	if sent, err = r.post(ctx, e); err != nil {
		return sent, err
	}
	r.settle(ctx, e)
	if e.Type == sessionEnd {
		// The stop came with the answer: this end is the stopped session's.
		if _, stopped := r.stopOf(ctx, e); stopped {
			r.end(e.key())
		}
	}
	return sent, nil
}

// post is Post of one event, whatever its session's state.
func (r *Run) post(ctx context.Context, e Event) (sent bool, err error) {
	if e.At.IsZero() {
		e.At = time.Now()
	}
	bare, full, err := r.payload(e)
	if err != nil {
		return false, err
	}
	stored, err := json.Marshal(bare)
	if err != nil {
		return false, err
	}
	body, err := json.Marshal(full)
	if err != nil || len(body) > maxBody {
		body = stored
	}
	key := e.key()
	if e.root() {
		r.meet(key)
		if r.met[key] {
			r.fresh = true
			delete(r.met, key)
			// The file is what the session's next hook finds.
			var f session
			_ = r.state.update(ctx, sessionPath(key), &f, func() bool { return true })
		}
	}
	kept := owed{Server: r.base, Session: key, Type: e.Type, At: e.At, Event: stored}
	if !r.reports && (e.Type == sessionEnd && len(r.pending()) > 0 || e.Type == sessionStart && r.endKept(key)) {
		// The server does not count a call it gets after the end, and an end
		// it gets after the next run's start closes that run.
		err := r.keep(kept)
		r.sendOwedBriefly(ctx)
		return err == nil && len(r.pending()) == 0, err
	}
	ready := r.sendOwed
	if !r.reports {
		ready = r.maySend
	}
	if !ready(ctx) {
		return false, r.keep(kept)
	}
	switch r.send(ctx, key, eventsPath, body) {
	case failed:
		return false, r.keep(kept)
	case accepted:
		r.answered(ctx, key, e.Type)
		sent = true
	}
	if !r.reports {
		r.sendOwedBriefly(ctx)
	}
	return sent, nil
}

// Heartbeat asks for a session's directive and reports whether the server
// answered. Gate does it when it is due. It does not ask before the server
// accepted the session's start: the server makes a row for an unknown id.
func (r *Run) Heartbeat(ctx context.Context, id, subAgent string) bool {
	e := Event{Session: id, SubAgent: subAgent}
	name := identity.SessionName(r.agent.ID, id)
	if subAgent != "" {
		name = identity.SubAgentName(r.agent.ID, id, subAgent)
	}
	if !r.Started(id, subAgent) || !r.maySend(ctx) {
		return false
	}
	body, err := json.Marshal(map[string]string{"session_id": identity.UUID5(identity.NamespaceFlightdeck, name)})
	if err != nil || r.send(ctx, e.key(), heartbeatPath, body) != accepted {
		return false
	}
	r.answered(ctx, e.key(), "")
	return true
}

// Started reports whether the server accepted a session's start. After the
// end of a stopped session that may go on again, it is false.
func (r *Run) Started(id, subAgent string) bool {
	var f session
	_, _ = r.state.read(sessionPath(Event{Session: id, SubAgent: subAgent}.key()), &f)
	return f.Started
}

// LastContact is when the server last answered for a session, zero when it
// never did.
func (r *Run) LastContact(id, subAgent string) time.Time {
	var f session
	_, _ = r.state.read(sessionPath(Event{Session: id, SubAgent: subAgent}.key()), &f)
	return f.Contact
}

// meet notes a session that has no file yet: this is its first hook. Every
// call that can create the file comes here before it does.
func (r *Run) meet(key string) {
	if _, err := os.Stat(filepath.Join(r.state.dir, sessionPath(key))); errors.Is(err, fs.ErrNotExist) {
		if r.met == nil {
			r.met = map[string]bool{}
		}
		r.met[key] = true
	}
}

func (r *Run) answered(ctx context.Context, key, eventType string) {
	var f session
	_ = r.state.update(ctx, sessionPath(key), &f, func() bool {
		f.Started = f.Started || eventType == sessionStart
		f.Contact = time.Now()
		return true
	})
}

// maySend reports whether a request may be made now.
func (r *Run) maySend(ctx context.Context) bool {
	if ctx.Err() != nil || r.down {
		return false
	}
	// More than a pause ahead is a clock that was set back since.
	left := time.Until(r.state.shared().PausedUntil)
	return r.fresh || left <= 0 || left > pause
}

// outcome is what became of a request.
type outcome int

const (
	// failed is a request a later attempt can get past: no answer, a token
	// the server refuses, a wrong address, a server in trouble.
	failed outcome = iota
	accepted
	// refused is an event the server will never take.
	refused
)

type client struct{ http *http.Client }

func newClient() client {
	return client{&http.Client{
		Transport: &http.Transport{
			Proxy:       http.ProxyFromEnvironment,
			DialContext: (&net.Dialer{Timeout: connectLimit}).DialContext,
		},
		// A redirect would carry the event to another address.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

// send makes one request for the session with that key, stores the directive
// its answer carries and notes what the answer says of the server and the
// token.
func (r *Run) send(ctx context.Context, key, path string, body []byte) outcome {
	attempt, cancel := context.WithTimeout(ctx, requestLimit)
	defer cancel()
	// Timed once it has a connection, which the run's later requests share.
	start := time.Now()
	attempt = httptrace.WithClientTrace(attempt, &httptrace.ClientTrace{GotConn: func(httptrace.GotConnInfo) { start = time.Now() }})
	req, err := http.NewRequestWithContext(attempt, http.MethodPost, r.base+path, bytes.NewReader(body))
	if err != nil {
		return failed
	}
	token := r.File.Token
	if token == "" {
		token = agentfiles.DevToken
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := r.client.http.Do(req)
	if err != nil {
		// Not when it was this hook's time that ran out.
		if ctx.Err() == nil {
			r.down = true
			r.note(ctx, func(s *shared) { s.PausedUntil = time.Now().Add(pause) })
		}
		return failed
	}
	defer func() { _ = resp.Body.Close() }()
	answer, _ := io.ReadAll(io.LimitReader(resp.Body, maxResponse))
	r.longest = max(r.longest, time.Since(start))

	seen := r.state.shared()
	tokenRefused := resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden
	ok := resp.StatusCode >= 200 && resp.StatusCode < 300
	if tokenRefused || !seen.PausedUntil.IsZero() || ok && !seen.TokenRefused.IsZero() {
		r.note(ctx, func(s *shared) {
			s.PausedUntil = time.Time{}
			if tokenRefused {
				s.TokenRefused = time.Now()
			} else if ok {
				s.TokenRefused = time.Time{}
			}
		})
	}
	if ok {
		var envelope struct {
			Directive json.RawMessage `json:"directive"`
		}
		if json.Unmarshal(answer, &envelope) == nil && len(envelope.Directive) > 0 && string(envelope.Directive) != "null" {
			r.receive(ctx, key, envelope.Directive)
		}
		return accepted
	}
	// A 400 is ingestion's own only with its JSON error; one from a proxy
	// or a wrong address says nothing of the event.
	var own struct {
		Error string `json:"error"`
	}
	if resp.StatusCode == http.StatusRequestEntityTooLarge ||
		resp.StatusCode == http.StatusBadRequest && json.Unmarshal(answer, &own) == nil && own.Error != "" {
		return refused
	}
	return failed
}

func (r *Run) note(ctx context.Context, change func(*shared)) {
	var v shared
	_ = r.state.update(ctx, sharedFile, &v, func() bool { change(&v); return true })
}
