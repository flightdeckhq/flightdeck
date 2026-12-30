package agenthook

import (
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

// Stops and token budgets. ARCHITECTURE.md (Coding agents > Stops) states
// the sequence; contracts/directive_events.json holds the exact events,
// which plugin/hooks/scripts/core/directives.mjs builds too.

const (
	// askAfter is how long after the server's last answer for a session a
	// gate asks for its directive. In a busy session every event brings an
	// answer; in a quiet one a stop reaches the next tool call or prompt
	// that is at least this much later. The plugin's gate has the same.
	askAfter = 5 * time.Second

	// maxDirectiveText bounds the texts of a directive, which reach the
	// user's screen and the state folder: longer is no reason, no model id
	// and no directive's id. The plugin's limit.
	maxDirectiveText = 128

	// markTries bounds the attempts to read a stop that has no content yet,
	// lockPoll apart: the hook that created the file writes it at once.
	markTries = 5
)

const (
	// budgetExceeded is the reason of a token budget's stop; any other stop
	// is an operator's.
	budgetExceeded = "token_budget_exceeded"

	// refusalPrefix opens every refusal. It tells the user who refused, and
	// a refusal that comes back in the agent's own telemetry is known by it.
	refusalPrefix = "Flightdeck: "

	// endedSuffix names the file beside a stop that says its end was sent.
	endedSuffix = ".ended"
)

// Words is what an agent's integration says about itself in the events a
// directive owes. The clauses follow a semicolon.
type Words struct {
	// Name is the agent, "Codex CLI", and Integration what reports it.
	Name        string `json:"name"`
	Integration string `json:"integration"`
	// StopEffect is what a stop does to the session's further work, a
	// clause; WarnOutcome what became of a budget's warning, a clause.
	StopEffect  string `json:"stop_effect"`
	WarnOutcome string `json:"warn_outcome"`
	// Degrade is what became of a degrade: Outcome, a clause; Result, the
	// acknowledgement's message; Advisory, true when the model stays.
	Degrade struct {
		Outcome  string `json:"outcome"`
		Result   string `json:"result"`
		Advisory bool   `json:"advisory"`
	} `json:"degrade"`
	// AfterStop is the sentence after a refusal: how to go on.
	AfterStop string `json:"after_stop"`
}

// Directive is one the server handed out.
type Directive struct {
	ID     string `json:"id"`
	Action string `json:"action"`
	Reason string `json:"reason"`
	// DegradeTo is the model a "degrade" names, "" for none.
	DegradeTo string `json:"degrade_to,omitempty"`
}

// parseDirective reads a directive of an answer. ok is false for one that
// asks nothing of a hook.
func parseDirective(raw json.RawMessage) (d Directive, ok bool) {
	if json.Unmarshal(raw, &d) != nil {
		return Directive{}, false
	}
	d.ID, d.Reason, d.DegradeTo = directiveText(d.ID), directiveText(d.Reason), directiveText(d.DegradeTo)
	switch d.Action {
	case "shutdown", "shutdown_flavor", "warn", "degrade", "custom":
		return d, true
	}
	return Directive{}, false
}

// directiveText is s on one line and within maxDirectiveText.
func directiveText(s string) string {
	s = strings.TrimSpace(strings.Join(strings.FieldsFunc(s, unicode.IsControl), " "))
	if len(s) <= maxDirectiveText {
		return s
	}
	end := maxDirectiveText
	for !utf8.RuneStart(s[end]) {
		end--
	}
	return s[:end]
}

func (d Directive) stops() bool { return d.Action == "shutdown" || d.Action == "shutdown_flavor" }

// refusal is the sentence a stopped session's tools and prompts are refused
// with.
func (w Words) refusal(d Directive) string {
	cause := "an operator stopped this session"
	if d.Reason == budgetExceeded {
		cause = "this session reached its token budget"
	}
	return refusalPrefix + cause + ". " + w.AfterStop
}

// events are the events a directive owes, in the order they are sent. of
// names the session, the turn and, in Fields, the model. A stop's
// session_end is the last.
func (w Words) events(d Directive, of Event) []Event {
	event := func(eventType string, fields map[string]any) Event {
		e := of
		e.Type, e.Unique, e.At, e.Text = eventType, "directive/"+d.ID+"/"+eventType, time.Time{}, nil
		e.Fields = map[string]any{"tool_name": nil, "tool_input": nil, "is_subagent_call": false, "latency_ms": nil}
		if model, ok := of.Fields["model"]; ok {
			e.Fields["model"] = model
		}
		maps.Copy(e.Fields, fields)
		return e
	}
	result := func(status string, fields map[string]any) Event {
		e := event(directiveResult, fields)
		e.Fields["directive_name"], e.Fields["directive_action"], e.Fields["directive_status"] = d.Action, d.Action, status
		return e
	}
	policy := func(eventType, decision, reason string) Event {
		return event(eventType, map[string]any{
			"source":          "server",
			"policy_decision": map[string]any{"policy_id": "server", "scope": "server", "decision": decision, "reason": reason},
		})
	}
	switch d.Action {
	case "shutdown", "shutdown_flavor":
		reason := d.Reason
		if reason == "" {
			reason = "directive received"
		}
		out := []Event{result("acknowledged", map[string]any{
			"result": map[string]any{"message": w.Name + " session stopped", "reason": reason},
		})}
		if d.Reason == budgetExceeded {
			block := policy("policy_block", "block", "Token budget exceeded (server policy); "+w.StopEffect)
			block.Fields["reason"] = d.Reason
			out = append(out, block)
		}
		return append(out, event(sessionEnd, map[string]any{"close_reason": "directive_shutdown"}))
	case "warn":
		warn := policy("policy_warn", "warn", "Token usage crossed the warn threshold (server policy); "+w.WarnOutcome)
		warn.Fields["reason"] = d.Reason
		return []Event{warn}
	case "degrade":
		var to any
		if d.DegradeTo != "" {
			to = d.DegradeTo
		}
		degrade := policy("policy_degrade", "degrade", "Token usage crossed the degrade threshold (server policy); "+w.Degrade.Outcome)
		degrade.Fields["from_model"], degrade.Fields["to_model"] = of.Fields["model"], to
		done := map[string]any{"message": w.Degrade.Result, "to_model": to}
		if w.Degrade.Advisory {
			done["advisory"] = true
		}
		return []Event{degrade, result("acknowledged", map[string]any{"result": done})}
	case "custom":
		return []Event{result("error", map[string]any{"error": "custom directives are not supported by the " + w.Integration})}
	}
	return nil
}

// Gate returns the sentence to refuse with when the session of e, or one of
// those above it, was stopped, and "" when the agent may go on or stops are
// off. It asks the server for a stop when that has not answered for one of
// them for askAfter. Each event names a session as for Post, with its role,
// and its model in Fields when that is known; the session's own comes first.
func (r *Run) Gate(ctx context.Context, e Event, above ...Event) (refusal string) {
	sessions := append([]Event{e}, above...)
	if _, stopped := r.stopOf(ctx, sessions...); !stopped && r.controls() {
		for _, s := range sessions {
			// A contact ahead of now is a clock that was set back since.
			if time.Since(r.LastContact(s.Session, s.SubAgent)).Abs() > askAfter {
				r.Heartbeat(ctx, s.Session, s.SubAgent)
			}
		}
	}
	for _, s := range sessions {
		r.settle(ctx, s)
	}
	if d, stopped := r.stopOf(ctx, sessions...); stopped {
		return r.words(d).refusal(d)
	}
	return ""
}

// EndStopped sends the end of the session of e when a directive stopped it,
// once however often it is called, and reports whether one did: no other
// end is then due. The handler calls it after the last call it can still
// report. From then on Post sends nothing for the session until LiftStop.
func (r *Run) EndStopped(ctx context.Context, e Event) (stopped bool) {
	stopped, _, _ = r.endStopped(ctx, e)
	return stopped
}

func (r *Run) endStopped(ctx context.Context, e Event) (stopped, sent bool, err error) {
	d, stopped := r.stopOf(ctx, e)
	if !stopped {
		return false, false, nil
	}
	r.settle(ctx, e)
	if !r.end(e.key()) {
		return true, false, nil
	}
	for _, end := range r.words(d).events(d, e) {
		if end.Type == sessionEnd {
			sent, err = r.post(ctx, end)
		}
	}
	return true, sent, err
}

// TakeNotices returns the budget directives ("warn", "degrade") of the
// session of e that no hook has told the user of, and forgets them.
func (r *Run) TakeNotices(ctx context.Context, e Event) (notices []Directive) {
	if !r.controls() {
		return nil
	}
	return r.take(ctx, e.key(), func(f *session) *[]Directive { return &f.Notices })
}

// LiftStop lets a stopped session go on. A handler calls it when the user
// started the session again, before it posts that start. A session whose
// end was sent counts as not started from then on, and a stop that was not
// reported yet no longer is.
func (r *Run) LiftStop(ctx context.Context, id string) error { return r.lift(ctx, sessionKey(id)) }

func (r *Run) lift(ctx context.Context, key string) error {
	var failed error
	if r.state.exists(stopPath(key)) {
		ended := r.ended(key)
		var f session
		failed = r.state.update(ctx, sessionPath(key), &f, func() bool {
			owes := len(f.Owes)
			f.Owes = slices.DeleteFunc(f.Owes, Directive.stops)
			started := f.Started
			f.Started = started && !ended
			return len(f.Owes) != owes || f.Started != started
		})
	}
	// The stop goes last: one left without its end's file ends again.
	path := filepath.Join(r.state.dir, stopPath(key))
	return errors.Join(failed, gone(os.Remove(path+endedSuffix)), gone(os.Remove(path)))
}

// controls reports whether directives act on this agent now.
func (r *Run) controls() bool { return r.File.Enforcement && r.agent.Words != nil }

func (r *Run) words(d Directive) Words {
	if r.agent.Words == nil {
		return Words{}
	}
	return r.agent.Words(d)
}

// stopOf returns the first stop among the sessions. With stops off it
// deletes what is stored of them, so that turning stops on again does not
// bring one back.
func (r *Run) stopOf(ctx context.Context, sessions ...Event) (d Directive, stopped bool) {
	for _, s := range sessions {
		key := s.key()
		if !r.state.exists(stopPath(key)) {
			continue
		}
		if !r.controls() {
			_ = r.lift(ctx, key)
			continue
		}
		return r.state.stop(key), true
	}
	return Directive{}, false
}

// end notes that a stopped session's end is sent and reports whether the
// caller is to send it. After an error it is: the event's id makes a second
// end the same one.
func (r *Run) end(key string) bool {
	first, err := r.state.create(stopPath(key)+endedSuffix, nil)
	return first || err != nil
}

// ended reports whether a stopped session's end was sent.
func (r *Run) ended(key string) bool {
	return r.state.exists(stopPath(key)) && r.state.exists(stopPath(key)+endedSuffix)
}

// over reports whether nothing may be sent of e any more: its session was
// stopped and ended, or the one above it and e is not its own end. With
// stops off that is never so.
func (r *Run) over(e Event) bool {
	if !r.controls() {
		return false
	}
	if r.ended(e.key()) {
		return true
	}
	above := e.Parent
	if e.SubAgent != "" {
		above = e.Session
	}
	return above != "" && e.Type != sessionEnd && r.ended(sessionKey(above))
}

// receive takes a directive an answer for the session with that key
// carried. The server hands each out once, so it is stored before anything
// is made of it. With stops off it is ignored.
func (r *Run) receive(ctx context.Context, key string, raw json.RawMessage) {
	d, ok := parseDirective(raw)
	if !ok || !r.controls() {
		return
	}
	var f session
	err := r.state.update(ctx, sessionPath(key), &f, func() bool {
		// Under the lock, so that a hook that sees the stop and ends the
		// session waits for what it owes (take).
		if d.stops() && !r.stop(key, d) {
			return false
		}
		f.Owes = append(f.Owes, d)
		if d.Action == "warn" || d.Action == "degrade" {
			f.Notices = append(f.Notices, d)
		}
		return true
	})
	if err != nil && d.stops() {
		r.stop(key, d) // held, if not reported
	}
}

// stop stores a stop and reports whether it is the session's first.
func (r *Run) stop(key string, d Directive) (first bool) {
	data, _ := json.Marshal(d) // strings only
	if first, err := r.state.create(stopPath(key), data); err != nil || !first {
		return false
	}
	// Left behind when the stop it belonged to was swept.
	_ = os.Remove(filepath.Join(r.state.dir, stopPath(key)+endedSuffix))
	return true
}

// settle sends the events that directives of the session of e owe, but for
// a stop's end. It goes on until none is owed, because an answer can bring
// the next directive.
func (r *Run) settle(ctx context.Context, e Event) {
	for r.controls() && !r.ended(e.key()) {
		owes := r.take(ctx, e.key(), func(f *session) *[]Directive { return &f.Owes })
		if len(owes) == 0 {
			return
		}
		for _, d := range owes {
			for _, event := range r.words(d).events(d, e) {
				if event.Type != sessionEnd {
					_, _ = r.post(ctx, event)
				}
			}
		}
	}
}

// take empties one list of a session's file and returns what it held, to
// one hook only.
func (r *Run) take(ctx context.Context, key string, list func(*session) *[]Directive) (taken []Directive) {
	var f session
	// Nearly always there is none, which needs no lock but for a stop that
	// another hook is storing.
	if _, _ = r.state.read(sessionPath(key), &f); len(*list(&f)) == 0 && !r.state.exists(stopPath(key)) {
		return nil
	}
	f = session{}
	err := r.state.update(ctx, sessionPath(key), &f, func() bool {
		l := list(&f)
		taken, *l = *l, nil
		return len(taken) > 0
	})
	if err != nil {
		return nil
	}
	return taken
}

func stopPath(key string) string { return filepath.Join(stopsDir, key) }

func (s state) exists(name string) bool {
	_, err := os.Stat(filepath.Join(s.dir, name))
	return err == nil
}

// create makes a file that is never rewritten. first is true for the one
// hook that made it.
func (s state) create(name string, data []byte) (first bool, err error) {
	path := filepath.Join(s.dir, name)
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return false, err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if errors.Is(err, fs.ErrExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	_, err = f.Write(data)
	return true, errors.Join(err, f.Close())
}

// stop reads a stored stop. One whose content never came, after a crash or
// on a full disk, is a stop all the same.
func (s state) stop(key string) Directive {
	d := Directive{Action: "shutdown"}
	for range markTries {
		if found, _ := s.read(stopPath(key), &d); found {
			break
		}
		time.Sleep(lockPoll)
	}
	return d
}
