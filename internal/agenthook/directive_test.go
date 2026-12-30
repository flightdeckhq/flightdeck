package agenthook

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
)

// contract is contracts/directive_events.json, which the plugin's tests
// assert for the JavaScript that builds the same events.
type contract struct {
	Agents map[string]struct {
		Base  map[string]any `json:"base"`
		Words Words          `json:"words"`
	} `json:"agents"`
	Cases []struct {
		Name      string           `json:"name"`
		Agent     string           `json:"agent"`
		Directive json.RawMessage  `json:"directive"`
		Events    []map[string]any `json:"events"`
	} `json:"cases"`
	Refusals []struct{ Agent, Reason, Text string } `json:"refusals"`
}

func readContract(t *testing.T) (c contract) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "contracts", "directive_events.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &c); err != nil {
		t.Fatal(err)
	}
	return c
}

// codexWords are the contract's words for the agent of these tests.
func codexWords(t *testing.T) func(Directive) Words {
	words := readContract(t).Agents["codex"].Words
	return func(Directive) Words { return words }
}

const (
	codexStopped = "Flightdeck: an operator stopped this session. Start a new session, or resume this one with codex resume, to continue."
	codexBudget  = "Flightdeck: this session reached its token budget. Start a new session, or resume this one with codex resume, to continue."
)

// control runs one hook of an agent that directives act on. gate says that
// somebody waits for it.
func (h *hookTest) control(gate bool, do func(ctx context.Context, r *Run)) {
	h.Helper()
	h.main(Agent{
		ID:      "codex",
		Limit:   func(string) time.Duration { return time.Minute },
		Reports: func(string) bool { return !gate },
		Words:   codexWords(h.T),
		Handle:  func(ctx context.Context, r *Run) []byte { do(ctx, r); return nil },
	}, `{}`, "codex", ConfigFlag, h.place.File)
}

// ask is what the gate of a session answers.
func (h *hookTest) ask(e Event, above ...Event) (refusal string) {
	h.Helper()
	h.control(true, func(ctx context.Context, r *Run) { refusal = r.Gate(ctx, e, above...) })
	return refusal
}

// report posts events of an agent that directives act on.
func (h *hookTest) report(events ...Event) {
	h.Helper()
	h.control(false, func(ctx context.Context, r *Run) {
		for _, e := range events {
			if _, err := r.Post(ctx, e); err != nil {
				h.Error(err)
			}
		}
	})
}

// quiet makes the last answer for the sessions older than askAfter, as six
// seconds do.
func (h *hookTest) quiet(sessions ...Event) {
	h.Helper()
	st := state{dir: h.place.State}
	for _, e := range sessions {
		var f session
		if found, err := st.read(sessionPath(e.key()), &f); !found || err != nil {
			h.Fatalf("no state of %+v (%v)", e, err)
		}
		f.Contact = time.Now().Add(-askAfter - time.Second)
		if err := st.write(sessionPath(e.key()), f); err != nil {
			h.Fatal(err)
		}
	}
}

// hands makes the server hand out each directive once, to the first request
// for the session it is under, by the agent's own id of it.
func (s *server) hands(t *testing.T, h *hookTest, directives map[string][]string) {
	t.Helper()
	left := map[string][]string{}
	for id, list := range directives {
		left[sessionIDOf(t, h, id)] = slices.Clone(list)
	}
	s.answers(func(w http.ResponseWriter, _ *http.Request) {
		s.mu.Lock()
		defer s.mu.Unlock()
		id := fmt.Sprint(s.requests[len(s.requests)-1].body["session_id"])
		next := "null"
		if len(left[id]) > 0 {
			next, left[id] = left[id][0], left[id][1:]
		}
		_, _ = fmt.Fprintf(w, `{"status":"ok","directive":%s}`, next)
	})
}

// types are the event types sent, a heartbeat by its name.
func types(q []request) string {
	var out []string
	for _, r := range q {
		if r.path == heartbeatPath {
			out = append(out, "heartbeat")
			continue
		}
		name := fmt.Sprint(r.body["event_type"])
		if reason := r.body["close_reason"]; reason != nil {
			name += "/" + fmt.Sprint(reason)
		}
		out = append(out, name)
	}
	return strings.Join(out, " ")
}

// stored is what the server keeps of the requests: each event once, by its
// id. A gate has little time for kept events, so a later hook can send one
// again that the server has.
func stored(q []request) []request {
	seen := map[any]bool{}
	return slices.DeleteFunc(slices.Clone(q), func(r request) bool {
		id, again := r.body["id"], seen[r.body["id"]]
		seen[id] = true
		return id != nil && again
	})
}

func begin(session string) Event {
	return Event{Type: sessionStart, Session: session, Unique: "start"}
}

func finish(session string) Event {
	return Event{Type: sessionEnd, Session: session, Unique: "end", Fields: map[string]any{"close_reason": "normal_exit"}}
}

const (
	stopOne   = `{"id":"d1","action":"shutdown","reason":"manual stop"}`
	stopTwo   = `{"id":"d2","action":"shutdown","reason":"token_budget_exceeded"}`
	warnOne   = `{"id":"w1","action":"warn","reason":"token_budget_warning"}`
	degradeTo = `{"id":"g1","action":"degrade","reason":"token_budget_degrade","degrade_to":"gpt-5.5-mini"}`
)

// Every case of the contract, as a hook puts it on the wire: the directive
// arrives in an answer, and what follows are the contract's events, field by
// field, with nothing beside them but what the runner writes on every event.
func TestADirectivesEventsAreTheContracts(t *testing.T) {
	c := readContract(t)
	if len(c.Cases) == 0 {
		t.Fatal("no cases")
	}
	for _, tc := range c.Cases {
		for _, capture := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s: %s, capture %v", tc.Agent, tc.Name, capture), func(t *testing.T) {
				s := newServer(t)
				h := newHookTest(t, s.URL)
				h.file.CapturePrompts, h.file.CaptureToolInputs = capture, capture
				h.save()
				s.hands(t, h, map[string][]string{"s": {string(tc.Directive)}})
				agent := c.Agents[tc.Agent]
				h.main(Agent{
					ID: "codex", Limit: func(string) time.Duration { return time.Minute },
					Words: func(d Directive) Words {
						if d.ID == "" {
							t.Errorf("words asked for %+v", d)
						}
						return agent.Words
					},
					Handle: func(ctx context.Context, r *Run) []byte {
						e := Event{Type: "tool_call", Session: "s", Unique: "1", Turn: "turn-1", Fields: map[string]any{"model": agent.Base["model"]}}
						if _, err := r.Post(ctx, e); err != nil {
							t.Error(err)
						}
						r.EndStopped(ctx, e)
						return nil
					},
				}, `{}`, "codex", ConfigFlag, h.place.File)
				got := s.got()
				runners := got[0].body // the tool call: only the runner's fields and the model
				delete(runners, "model")
				if got = got[1:]; len(got) != len(tc.Events) {
					t.Fatalf("sent %q, want %d events", types(got), len(tc.Events))
				}
				for i, want := range tc.Events {
					sent := got[i].body
					for name, value := range want {
						if _, base := agent.Base[name]; name == "timestamp" || base && name != "model" {
							continue
						}
						there, ok := sent[name]
						// A tool's input is held back, also when there is none.
						if name == "tool_input" && !capture {
							ok = !ok
						}
						if !ok || !reflect.DeepEqual(there, value) {
							t.Errorf("%s: %s = %v (%v), want %v", want["event_type"], name, there, ok, value)
						}
					}
					for name := range sent {
						_, wanted := want[name]
						if _, own := runners[name]; !wanted && !own {
							t.Errorf("%s: %s is not in the contract", want["event_type"], name)
						}
					}
				}
			})
		}
	}
}

func TestARefusalsSentence(t *testing.T) {
	c := readContract(t)
	for _, tc := range c.Refusals {
		got := c.Agents[tc.Agent].Words.refusal(Directive{Action: "shutdown", Reason: tc.Reason})
		if got != tc.Text || !strings.HasPrefix(got, "Flightdeck: ") {
			t.Errorf("%s, %s: %q, want %q", tc.Agent, tc.Reason, got, tc.Text)
		}
	}
}

// The whole sequence: a quiet session is asked about, its stop is reported
// at once, the calls that follow are still sent, then the end, once, and
// nothing after it until the session is started again.
func TestTheSequenceOfAStop(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	e := Event{Session: "s"}
	h.report(begin("s"))
	s.hands(t, h, map[string][]string{"s": {stopTwo, stopOne}})
	s.got()
	if got := h.ask(e); got != "" || len(s.got()) != 0 {
		t.Errorf("a session the server just answered for: %q", got)
	}
	h.quiet(e)
	if got := h.ask(e); got != codexBudget {
		t.Errorf("refused with %q", got)
	}
	if got := types(s.got()); got != "heartbeat directive_result policy_block" {
		t.Errorf("sent %q", got)
	}
	// The second stop comes with the answer to a call, and changes nothing.
	h.quiet(e)
	h.report(Event{Type: "post_call", Session: "s", Unique: "last"})
	if got := h.ask(e); got != codexBudget {
		t.Errorf("then refused with %q", got)
	}
	if got := types(s.got()); got != "post_call" {
		t.Errorf("before the end sent %q", got)
	}
	h.control(false, func(ctx context.Context, r *Run) {
		if r.EndStopped(ctx, Event{Session: "other"}) || !r.EndStopped(ctx, e) || !r.EndStopped(ctx, e) {
			t.Error("want an end for the stopped session alone")
		}
	})
	h.report(finish("s"), tool("s", "refused"), begin("s"), Event{Type: "tool_call", Session: "s", SubAgent: "a", Unique: "1"})
	if got := h.ask(e); got != codexBudget {
		t.Errorf("after the end refused with %q", got)
	}
	if got := types(s.got()); got != "session_end/directive_shutdown" {
		t.Errorf("the end and what follows: %q", got)
	}

	h.control(false, func(ctx context.Context, r *Run) {
		if !r.Started("s", "") {
			t.Error("not started before the stop was lifted")
		}
		if err := r.LiftStop(ctx, "s"); err != nil {
			t.Error(err)
		}
		if r.Started("s", "") {
			t.Error("the session was ended and counts as started")
		}
	})
	h.report(Event{Type: sessionStart, Session: "s", Unique: "resume"}, finish("s"))
	if got := h.ask(e); got != "" {
		t.Errorf("after the restart refused with %q", got)
	}
	if got := types(s.got()); got != "session_start session_end/normal_exit" {
		t.Errorf("after the restart sent %q", got)
	}
}

// A session's own end, posted by a handler that knows of no stop, is the
// stop's.
func TestAnyEndOfAStoppedSessionIsTheStops(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.hands(t, h, map[string][]string{"s": {stopOne}})
	h.report(begin("s"), finish("s"), finish("s"))
	if got := types(s.got()); got != "session_start directive_result session_end/directive_shutdown" {
		t.Errorf("sent %q", got)
	}
}

// Hooks that learn of a stop at once, each from a directive of its own,
// keep one and report it once.
func TestHooksThatRunTogetherReportOneStop(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	h.report(begin("s"))
	h.quiet(Event{Session: "s"})
	s.got()
	n := 0
	s.answers(func(w http.ResponseWriter, _ *http.Request) {
		s.mu.Lock()
		defer s.mu.Unlock()
		n++
		_, _ = fmt.Fprintf(w, `{"status":"ok","directive":{"id":"d%d","action":"shutdown","reason":"token_budget_exceeded"}}`, n)
	})
	var cmds []*exec.Cmd
	var outs []*strings.Builder
	for range 6 {
		cmd, out := h.child(childGates), &strings.Builder{}
		cmd.Stdout = out
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		cmds, outs = append(cmds, cmd), append(outs, out)
	}
	for i, cmd := range cmds {
		if err := cmd.Wait(); err != nil {
			t.Error(err)
		}
		if outs[i].String() != codexBudget {
			t.Errorf("a hook answered %q", outs[i])
		}
	}
	count := map[string]int{}
	for _, name := range strings.Fields(types(s.got())) {
		count[name]++
	}
	if count[directiveResult] != 1 || count["policy_block"] != 1 || count["session_end/directive_shutdown"] != 1 {
		t.Errorf("sent %v", count)
	}
	if got := h.names(stopsDir); len(got) != 2 {
		t.Errorf("stored %q, want one stop and its end", got)
	}
}

// A hook that sees a stop another one is still storing waits for what that
// one writes before it ends the session, or the stop is never acknowledged.
func TestTheEndWaitsForTheHookThatStoresTheStop(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	h.report(begin("s"))
	s.got()
	h.control(false, func(ctx context.Context, r *Run) {
		lock, err := r.state.lock(ctx, stateLock)
		if err != nil {
			t.Fatal(err)
		}
		defer lock.Release()
		if !r.stop(sessionKey("s"), Directive{ID: "d1", Action: "shutdown"}) {
			t.Error("not the first stop")
		}
		brief, cancel := context.WithTimeout(ctx, 20*lockPoll)
		defer cancel()
		r.EndStopped(brief, Event{Session: "s"})
		if got := types(s.got()); got != "" {
			t.Errorf("while the stop was being stored sent %q", got)
		}
	})
}

// A stop needs no server once it is stored, and outlives the sweep that
// takes the session's other state.
func TestAStopOutlivesAnOutageAndTheSweep(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	e := Event{Session: "s"}
	s.hands(t, h, map[string][]string{"s": {stopOne}})
	h.report(begin("s"))
	s.got()
	s.answers(hangUp)
	if got := h.ask(e); got != codexStopped || len(s.got()) != 0 {
		t.Errorf("in an outage refused with %q", got)
	}
	h.control(true, func(ctx context.Context, r *Run) { r.EndStopped(ctx, e) })
	if n := len(h.names(owedDir)); n != 1 {
		t.Errorf("%d events kept, want the end", n)
	}
	h.resume()
	s.answers(nil)
	s.got()
	old := time.Now().Add(-keepFiles - day)
	key := sessionKey("s")
	for _, path := range []string{sessionPath(key), stopPath(key), stopPath(key) + endedSuffix} {
		if err := os.Chtimes(h.path(path), old, old); err != nil {
			t.Fatal(err)
		}
	}
	st := state{dir: h.place.State}
	v := st.shared()
	v.Swept = old
	if err := st.write(sharedFile, v); err != nil {
		t.Fatal(err)
	}
	h.report(tool("other", "1")) // sends the kept end, then sweeps
	if got := types(s.got()); got != "session_end/directive_shutdown tool_call" {
		t.Errorf("after the outage sent %q", got)
	}
	if st.exists(sessionPath(key)) {
		t.Error("the session's state was not swept")
	}
	if got := h.ask(e); got != codexStopped {
		t.Errorf("after the sweep refused with %q", got)
	}
	h.report(tool("s", "late"))
	h.control(false, func(ctx context.Context, r *Run) { r.EndStopped(ctx, e) })
	if got := types(s.got()); got != "" {
		t.Errorf("after the sweep sent %q", got)
	}
}

// With stops off nothing is asked or taken, and what is stored goes, so that
// turning them on again does not bring it back.
func TestStopsOff(t *testing.T) {
	for name, off := range map[string]func(*testing.T, *hookTest){
		"the saved choice": func(_ *testing.T, h *hookTest) { h.file.Enforcement = false; h.save() },
		"the variable":     func(t *testing.T, _ *hookTest) { t.Setenv(agentfiles.EnforcementVar, "0") },
	} {
		for _, activity := range []string{"a gate", "an event"} {
			t.Run(name+", "+activity, func(t *testing.T) {
				s := newServer(t)
				h := newHookTest(t, s.URL)
				e := Event{Session: "s"}
				s.hands(t, h, map[string][]string{"s": {stopOne}})
				h.report(begin("s"), finish("s"))
				h.quiet(e)
				s.got()
				off(t, h)
				if activity == "a gate" {
					if got := h.ask(e); got != "" || len(s.got()) != 0 {
						t.Errorf("refused with %q, or asked", got)
					}
				} else {
					h.report(tool("s", "1"))
					if got := types(s.got()); got != "tool_call" {
						t.Errorf("sent %q", got)
					}
				}
				if got := h.names(stopsDir); len(got) != 0 {
					t.Errorf("still stored: %q", got)
				}
				// What the server hands out now is ignored.
				s.hands(t, h, map[string][]string{"s": {warnOne, stopTwo}})
				h.report(begin("s"), tool("s", "2"))
				if got := types(s.got()); got != "session_start tool_call" {
					t.Errorf("with stops off sent %q", got)
				}
				h.file.Enforcement = true
				h.save()
				t.Setenv(agentfiles.EnforcementVar, "")
				if got := h.ask(e); got != "" {
					t.Errorf("turned on again, refused with %q", got)
				}
				if got := types(s.got()); got != "" || len(h.names(stopsDir)) != 0 {
					t.Errorf("turned on again, sent %q; stored %q", got, h.names(stopsDir))
				}
			})
		}
	}
}

// A stop that is lifted before it was reported is not reported later.
func TestALiftedStopOwesNothing(t *testing.T) {
	for name, lift := range map[string]func(*testing.T, *hookTest){
		"started again": func(t *testing.T, h *hookTest) {
			h.control(true, func(ctx context.Context, r *Run) {
				if err := r.LiftStop(ctx, "b"); err != nil {
					t.Error(err)
				}
			})
		},
		"stops off and on": func(_ *testing.T, h *hookTest) {
			h.file.Enforcement = false
			h.save()
			h.ask(Event{Session: "b"})
			h.file.Enforcement = true
			h.save()
		},
	} {
		t.Run(name, func(t *testing.T) {
			s := newServer(t)
			h := newHookTest(t, s.URL)
			s.answers(status(503, ""))
			h.report(tool("b", "1"), tool("b", "2"))
			s.hands(t, h, map[string][]string{"b": {warnOne, stopOne}})
			h.report(tool("a", "1")) // learns of both for b, and reports neither
			s.got()
			lift(t, h)
			if got := h.ask(Event{Session: "b"}); got != "" {
				t.Errorf("refused with %q", got)
			}
			if got := types(s.got()); got != "policy_warn" {
				t.Errorf("sent %q", got)
			}
		})
	}
}

// With stops off a sub-agent's event is sent although the stop of the
// session above it is still stored.
func TestStopsOffForASubAgent(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.hands(t, h, map[string][]string{"s": {stopOne}})
	h.report(begin("s"), finish("s"))
	s.got()
	h.file.Enforcement = false
	h.save()
	h.report(Event{Type: "tool_call", Session: "s", SubAgent: "a", Unique: "1"})
	if got := types(s.got()); got != "tool_call" {
		t.Errorf("sent %q", got)
	}
}

// The answer to a session's own end can bring its stop. That end is then
// the only one, and the session is not opened again before the stop is
// lifted.
func TestAStopThatComesWithTheEnd(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	e := Event{Session: "s"}
	h.report(begin("s"))
	s.hands(t, h, map[string][]string{"s": {stopOne}})
	s.got()
	h.report(finish("s"), begin("s"), finish("s"))
	h.control(false, func(ctx context.Context, r *Run) {
		if !r.EndStopped(ctx, e) {
			t.Error("not stopped")
		}
	})
	if got := types(s.got()); got != "session_end/normal_exit directive_result" {
		t.Errorf("sent %q", got)
	}
	if got := h.ask(e); got != codexStopped {
		t.Errorf("refused with %q", got)
	}
	h.control(true, func(ctx context.Context, r *Run) {
		if err := r.LiftStop(ctx, "s"); err != nil || r.Started("s", "") {
			t.Errorf("after the restart: %v, or the session counts as started", err)
		}
	})
}

// A gate that starts a session again does not overtake the kept end of the
// run before, which would close the new one. Its time can end while the
// server has a request, and a file can stay: a later hook then sends that
// event again, and the order still holds for what the server stores.
func TestAGatesStartStaysBehindTheKeptEnd(t *testing.T) {
	for _, tc := range []struct {
		name string
		lost int32 // the request of the gate that gets no answer in time
		held bool  // the kept events' files cannot be deleted
	}{
		{name: "in time"},
		{name: "the end's answer is lost", lost: 1},
		{name: "the start's answer is lost", lost: 2},
		{name: "the files stay", held: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := newServer(t)
			h := newHookTest(t, s.URL)
			s.hands(t, h, map[string][]string{"s": {stopOne}})
			h.report(begin("s"))
			s.answers(status(503, ""))
			h.control(true, func(ctx context.Context, r *Run) { r.EndStopped(ctx, Event{Session: "s"}) })
			s.got()
			s.answers(nil)
			h.control(true, func(ctx context.Context, r *Run) {
				// Another session's start waits for nobody.
				if sent, err := r.Post(ctx, begin("other")); !sent || err != nil {
					t.Errorf("sent = %v, %v", sent, err)
				}
			})
			if got := s.got(); len(got) == 0 || got[0].body["session_id"] != sessionIDOf(t, h, "other") {
				t.Errorf("sent %q, want the other session's start first", types(got))
			}
			h.report(tool("other", "1")) // and the end, if it did not fit into the gate's time

			s.answers(status(503, ""))
			h.control(true, func(ctx context.Context, r *Run) {
				_ = r.LiftStop(ctx, "s")
				_, _ = r.Post(ctx, finish("s"))
			})
			s.got()
			if tc.held {
				h.hold()() // skips the test here where no file can be held
			}
			var requests atomic.Int32
			s.answers(func(w http.ResponseWriter, q *http.Request) {
				n := requests.Add(1)
				if tc.held && n == 1 {
					h.hold() // until the test is over
				}
				if n == tc.lost {
					<-q.Context().Done()
				}
				_, _ = io.WriteString(w, `{"status":"ok"}`)
			})
			h.control(true, func(ctx context.Context, r *Run) {
				if _, err := r.Post(ctx, Event{Type: sessionStart, Session: "s", Unique: "resume"}); err != nil {
					t.Error(err)
				}
			})
			s.answers(nil)
			h.report(tool("s", "1")) // and whatever the gate left
			if q := s.got(); types(stored(q)) != "session_end/normal_exit session_start tool_call" {
				t.Errorf("sent %q", types(q))
			}
			h.control(true, func(_ context.Context, r *Run) {
				if !r.Started("s", "") {
					t.Error("the restarted session does not count as started")
				}
			})
		})
	}
}

// An agent without words is one no directive acts on.
func TestAnAgentWithoutStops(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.hands(t, h, map[string][]string{"s": {stopOne}})
	h.post(begin("s"), tool("s", "1"))
	if got := types(s.got()); got != "session_start tool_call" || len(h.names(stopsDir)) != 0 {
		t.Errorf("sent %q, stored %q", got, h.names(stopsDir))
	}
}

// The gate asks only about a session whose start the server accepted.
func TestTheGateAsksOnlyAfterTheStart(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	h.ask(Event{Session: "s"})
	if got := types(s.got()); got != "" {
		t.Errorf("before the start sent %q", got)
	}
	s.answers(status(503, ""))
	h.report(begin("s"))
	s.answers(nil)
	s.got()
	h.ask(Event{Session: "s"})
	if got := types(s.got()); got != "" {
		t.Errorf("before the start was accepted sent %q", got)
	}
	h.report(tool("s", "1")) // sends the kept start first
	h.quiet(Event{Session: "s"})
	s.got()
	h.ask(Event{Session: "s"})
	if got := types(s.got()); got != "heartbeat" {
		t.Errorf("after it sent %q", got)
	}
}

// A sub-agent obeys the stop of the session above it, and its own stop holds
// it alone. What each owes names its own agent.
func TestSubAgents(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	root := Event{Session: "s"}
	child := Event{Session: "s", SubAgent: "a", Role: "explorer"}
	sibling := Event{Session: "own-id", Parent: "s", Role: "worker"}
	start := func(e Event) Event { e.Type, e.Unique = sessionStart, "start"; return e }
	end := func(e Event) Event { e.Type, e.Unique = sessionEnd, "end"; return e }
	h.report(begin("s"), start(child), start(sibling))
	h.quiet(root, child, sibling)
	s.got()

	var childID, siblingID string
	h.control(false, func(_ context.Context, r *Run) {
		for e, id := range map[*Event]*string{&child: &childID, &sibling: &siblingID} {
			bare, _, err := r.payload(start(*e))
			if err != nil {
				t.Error(err)
			}
			*id = fmt.Sprint(bare["session_id"])
		}
	})
	for _, tc := range []struct {
		stopped string // the session the server hands a stop for
		asked   string // whose gate learns of it
		role    any
		root    string // what the root's gate then says
	}{
		{childID, "child", "explorer", ""},
		{sessionIDOf(t, h, "s"), "sibling", nil, codexStopped},
	} {
		handed := false
		s.answers(func(w http.ResponseWriter, _ *http.Request) {
			s.mu.Lock()
			defer s.mu.Unlock()
			directive := "null"
			if !handed && s.requests[len(s.requests)-1].body["session_id"] == tc.stopped {
				handed, directive = true, stopOne
			}
			_, _ = fmt.Fprintf(w, `{"directive":%s}`, directive)
		})
		of := child
		if tc.asked == "sibling" {
			of = sibling
			h.quiet(root, sibling)
		}
		if got := h.ask(of, root); got != codexStopped {
			t.Errorf("the %s was refused with %q", tc.asked, got)
		}
		results := 0
		for _, q := range s.got() {
			if q.body["event_type"] != directiveResult {
				continue
			}
			results++
			if q.body["session_id"] != tc.stopped || q.body["agent_role"] != tc.role {
				t.Errorf("acknowledged for %v with role %v", q.body["session_id"], q.body["agent_role"])
			}
		}
		if results != 1 {
			t.Errorf("%d acknowledgements, want 1", results)
		}
		if got := h.ask(root); got != tc.root {
			t.Errorf("then the root was refused with %q, want %q", got, tc.root)
		}
	}

	// The root ended first: a sub-agent's own end may still follow.
	h.control(false, func(ctx context.Context, r *Run) { r.EndStopped(ctx, root) })
	s.got()
	h.report(Event{Type: "tool_call", Session: "own-id", Parent: "s", Unique: "1"}, end(sibling), end(child))
	q := s.got()
	if got := types(q); got != "session_end session_end/directive_shutdown" {
		t.Fatalf("after the root's end sent %q", got)
	}
	if q[0].body["session_id"] != siblingID || q[1].body["session_id"] != childID {
		t.Errorf("ended %v and %v", q[0].body["session_id"], q[1].body["session_id"])
	}
}

// The answer to a kept event can bring another session's stop. That
// session's own hook reports it, because this one does not know its agent.
func TestAStopOfAnotherSession(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(status(503, ""))
	h.report(tool("b", "1"))
	s.got()
	s.hands(t, h, map[string][]string{"b": {stopOne}})
	h.report(tool("a", "1"))
	if got := types(s.got()); got != "tool_call tool_call" {
		t.Errorf("the hook of another session sent %q", got)
	}
	if got := h.ask(Event{Session: "a"}); got != "" {
		t.Errorf("the other session is refused with %q", got)
	}
	if got := h.ask(Event{Session: "b"}); got != codexStopped {
		t.Errorf("the stopped one is refused with %q", got)
	}
	if q := s.one(t); q.body["event_type"] != directiveResult || q.body["session_id"] != sessionIDOf(t, h, "b") {
		t.Errorf("reported %s", q.raw)
	}
}

// In a gate a stop's end does not overtake a kept call, which would then not
// be counted.
func TestAGatesEndStaysBehindKeptEvents(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.hands(t, h, map[string][]string{"s": {stopOne}})
	h.report(begin("s"))
	s.answers(status(503, ""))
	h.report(Event{Type: "post_call", Session: "s", Unique: "1"})
	s.got()
	s.answers(nil)
	h.control(true, func(ctx context.Context, r *Run) { r.EndStopped(ctx, Event{Session: "s"}) })
	h.report(tool("other", "1")) // and whatever the gate left
	if q := s.got(); types(stored(q)) != "post_call session_end/directive_shutdown tool_call" {
		t.Errorf("sent %q", types(q))
	}
}

// A budget's warning and degrade are told once, by the first hook that can.
func TestNotices(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.hands(t, h, map[string][]string{"s": {warnOne, degradeTo}})
	h.report(begin("s"), Event{Type: "post_call", Session: "s", Unique: "1", Fields: map[string]any{"model": "gpt-5.5"}})
	if got := types(s.got()); got != "session_start policy_warn policy_degrade directive_result post_call" {
		t.Errorf("sent %q", got)
	}
	if got := h.ask(Event{Session: "s"}); got != "" {
		t.Errorf("refused with %q", got)
	}
	for _, want := range []int{2, 0} {
		h.control(true, func(ctx context.Context, r *Run) {
			got := r.TakeNotices(ctx, Event{Session: "s"})
			if len(got) != want || want == 2 && (got[0].Action != "warn" || got[1].Action != "degrade" || got[1].DegradeTo != "gpt-5.5-mini") {
				t.Errorf("notices %+v, want %d", got, want)
			}
		})
	}
}

// A stop whose session's state cannot be written holds the agent all the
// same: here because another hook has the lock for all of this one's time.
func TestAStopHoldsWithoutTheSessionsState(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	h.control(true, func(ctx context.Context, r *Run) {
		lock, err := r.state.lock(ctx, stateLock)
		if err != nil {
			t.Fatal(err)
		}
		defer lock.Release()
		brief, cancel := context.WithTimeout(ctx, 5*lockPoll)
		defer cancel()
		r.receive(brief, sessionKey("s"), json.RawMessage(stopOne))
	})
	if got := h.ask(Event{Session: "s"}); got != codexStopped {
		t.Errorf("refused with %q", got)
	}
}

// The sweep can take a stop a year old and leave the file of its end, which
// says nothing of the session's next stop.
func TestAnOldEndIsNotTheNextStops(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	if _, err := (state{dir: h.place.State}).create(stopPath(sessionKey("s"))+endedSuffix, nil); err != nil {
		t.Fatal(err)
	}
	s.hands(t, h, map[string][]string{"s": {stopOne}})
	h.report(begin("s"), finish("s"))
	if got := types(s.got()); got != "session_start directive_result session_end/directive_shutdown" {
		t.Errorf("sent %q", got)
	}
}

// A hook that died between making a stop's file and writing it leaves a stop.
func TestAStopWithoutItsContent(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	if _, err := (state{dir: h.place.State}).create(stopPath(sessionKey("s")), nil); err != nil {
		t.Fatal(err)
	}
	if got := h.ask(Event{Session: "s"}); got != codexStopped {
		t.Errorf("refused with %q", got)
	}
}

func TestWhatADirectiveMaySay(t *testing.T) {
	long := strings.Repeat("a", maxDirectiveText-1) + "é"
	for raw, want := range map[string]Directive{
		`{"id":" i\u0000d ","action":"shutdown","reason":"one\n\u001b[2Jtwo"}`: {ID: "i d", Action: "shutdown", Reason: "one [2Jtwo"},
		`{"id":"1","action":"warn","reason":"` + long + `"}`:                   {ID: "1", Action: "warn", Reason: long[:maxDirectiveText-1]},
		`{"id":"1","action":"degrade","degrade_to":null}`:                      {ID: "1", Action: "degrade"},
	} {
		if got, ok := parseDirective(json.RawMessage(raw)); !ok || got != want {
			t.Errorf("%s: %+v, %v", raw, got, ok)
		}
	}
	for _, raw := range []string{`{"id":"1","action":"policy_update"}`, `{"id":"1"}`, `"shutdown"`, `{"action":7}`} {
		if got, ok := parseDirective(json.RawMessage(raw)); ok {
			t.Errorf("%s asks for %+v", raw, got)
		}
	}
}

// childGate is the hook of childGates: the gate's answer, and the end of a
// stopped session.
func childGate(ctx context.Context, r *Run) []byte {
	e := Event{Session: "s"}
	refusal := r.Gate(ctx, e)
	r.EndStopped(ctx, e)
	return []byte(refusal)
}

// childWords is codexWords in a child, which has no test.
func childWords(Directive) Words {
	f, err := os.Open(filepath.Join("..", "..", "contracts", "directive_events.json"))
	if err != nil {
		return Words{}
	}
	defer func() { _ = f.Close() }()
	data, _ := io.ReadAll(f)
	var c contract
	_ = json.Unmarshal(data, &c)
	return c.Agents["codex"].Words
}
