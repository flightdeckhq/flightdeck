package agenthook

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
)

// server is a stand-in for ingestion that keeps what it was sent. The
// tests of cmd/flightdeck post to the real one.
type server struct {
	*httptest.Server
	mu       sync.Mutex
	requests []request
	// answer, when set, answers instead of the envelope.
	answer http.HandlerFunc
}

type request struct {
	path, token string
	body        map[string]any
	raw         string
}

func newServer(t *testing.T) *server {
	s := &server{}
	s.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		data, _ := io.ReadAll(r.Body)
		q := request{path: r.URL.Path, token: r.Header.Get("Authorization"), raw: string(data)}
		_ = json.Unmarshal(data, &q.body)
		s.mu.Lock()
		s.requests = append(s.requests, q)
		answer := s.answer
		s.mu.Unlock()
		if answer != nil {
			answer(w, r)
			return
		}
		_, _ = io.WriteString(w, `{"status":"ok","directive":null}`)
	}))
	t.Cleanup(s.Close)
	return s
}

func (s *server) answers(h http.HandlerFunc) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.answer = h
}

// got returns the requests since the last call.
func (s *server) got() []request {
	s.mu.Lock()
	defer s.mu.Unlock()
	q := s.requests
	s.requests = nil
	return q
}

func (s *server) one(t *testing.T) request {
	t.Helper()
	q := s.got()
	if len(q) != 1 {
		t.Fatalf("%d requests, want 1", len(q))
	}
	return q[0]
}

func status(code int, body string) http.HandlerFunc {
	return func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(code)
		_, _ = io.WriteString(w, body)
	}
}

// hangUp ends the connection without an answer.
func hangUp(http.ResponseWriter, *http.Request) { panic(http.ErrAbortHandler) }

// post runs one hook that posts the events and returns whether the last
// was sent.
func (h *hookTest) post(events ...Event) (sent bool) {
	h.Helper()
	h.hook(func(ctx context.Context, r *Run) []byte {
		for _, e := range events {
			var err error
			if sent, err = r.Post(ctx, e); err != nil {
				h.Error(err)
			}
		}
		return nil
	})
	return sent
}

func tool(session, unique string) Event {
	return Event{Type: "tool_call", Session: session, Unique: unique}
}

// Who a hook reports as and where: the ids are those of
// contracts/identity_vectors.json and its Go package, and no variable
// changes any of it.
func TestAnEventNamesTheSavedAgent(t *testing.T) {
	s, decoy := newServer(t), newServer(t)
	h := newHookTest(t, s.URL+"/ingest/") // the start-up block's spelling
	for name, value := range map[string]string{
		"FLIGHTDECK_SERVER": decoy.URL, "FLIGHTDECK_API_URL": decoy.URL, "FLIGHTDECK_TOKEN": "tok_other",
		"FLIGHTDECK_AGENT_NAME": "other", "FLIGHTDECK_HOSTNAME": "other", "FLIGHTDECK_BILLING_MODE": "local",
		"FLIGHTDECK_CAPTURE_PROMPTS": "true", "FLIGHTDECK_CAPTURE_TOOL_INPUTS": "true", "FLIGHTDECK_ENFORCEMENT": "1",
		"FLIGHTDECK_DATA_DIR": t.TempDir(), "FLIGHTDECK_AGENT_TYPE": "production", "USER": "other", "USERNAME": "other",
	} {
		t.Setenv(name, value)
	}
	h.file.CapturePrompts, h.file.CaptureToolInputs, h.file.Enforcement = false, false, false
	h.save()
	const thread = "019b51c4-7d20-7a31-9c55-2f4e6a8b0c1d"
	at := time.Now().Add(-time.Minute).Truncate(time.Second)
	h.hook(func(ctx context.Context, r *Run) []byte {
		if r.File.CapturePrompts || r.File.CaptureToolInputs || r.File.Enforcement {
			t.Error("a variable turned something on")
		}
		sent, err := r.Post(ctx, Event{
			Type: sessionStart, Session: thread, Unique: "codex.sse_event/1798190405123456789/response.completed", At: at,
			Fields: map[string]any{"model": "gpt-5", "agent_name": "forged", "session_id": "forged"},
		})
		if !sent || err != nil {
			t.Errorf("sent = %v, %v", sent, err)
		}
		return nil
	})
	q := s.one(t)
	if q.path != "/ingest/v1/events" || q.token != "Bearer ftd_saved" {
		t.Errorf("%s with %q", q.path, q.token)
	}
	want := map[string]any{
		"id":         "3de2d2b1-9e6e-541e-a2db-a9ba1dd7fefc", // both from the vectors
		"session_id": "fd23726e-328c-512f-b91d-73282c33b057",
		"agent_name": "ana@ana-laptop", "agent_type": "coding", "client_type": "codex", "user": "ana",
		"hostname": "ana-laptop", "host": "ana-laptop", "flavor": "codex", "framework": "codex", "model": "gpt-5",
		"event_type": "session_start", "sensor_version": "v9.9.9", "timestamp": at.UTC().Format(time.RFC3339Nano),
		"capture_prompts": false, "has_content": false, "content": nil,
	}
	id, _ := q.body["agent_id"].(string)
	delete(q.body, "agent_id")
	if got := fmt.Sprint(q.body); got != fmt.Sprint(want) {
		t.Errorf("sent %s\nwant %s", got, fmt.Sprint(want))
	}

	// A child of either kind is another agent, below the session.
	h.post(Event{Type: sessionStart, Session: thread, SubAgent: "a1", Role: " explorer ", Unique: "c"},
		Event{Type: sessionStart, Session: "child", Parent: thread, Role: "explorer", Unique: "c"})
	children := s.got()
	if len(children) != 2 {
		t.Fatalf("%d requests", len(children))
	}
	for _, c := range children {
		if c.body["parent_session_id"] != "fd23726e-328c-512f-b91d-73282c33b057" || c.body["session_id"] == c.body["parent_session_id"] ||
			c.body["agent_role"] != "explorer" || c.body["agent_name"] != "ana@ana-laptop/explorer" || c.body["agent_id"] == id {
			t.Errorf("child: %s", c.raw)
		}
	}
	if children[0].body["session_id"] == children[1].body["session_id"] || children[0].body["agent_id"] != children[1].body["agent_id"] {
		t.Error("want two sessions of one agent")
	}
	if q := decoy.got(); len(q) != 0 {
		t.Errorf("a variable sent %d requests elsewhere", len(q))
	}
}

// Without a saved token the development token is sent.
func TestNoTokenIsTheDevelopmentToken(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	h.file.Token = ""
	h.save()
	h.post(tool("s", "1"))
	if q := s.one(t); q.token != "Bearer "+agentfiles.DevToken {
		t.Errorf("token %q", q.token)
	}
}

func TestAnEventNoServerTakesIsAnError(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	long := strings.Repeat("x", maxID+1)
	h.hook(func(ctx context.Context, r *Run) []byte {
		for _, e := range []Event{
			tool("", "1"), tool(long, "1"), {Type: "tool_call", Session: "s", SubAgent: long, Unique: "1"},
			{Type: "tool_call", Session: "s", Parent: long, Unique: "1"}, tool("s", ""), {Session: "s", Unique: "1"},
			{Type: "tool_call", Session: "s", Unique: "1", Fields: map[string]any{"bad": func() {}}},
		} {
			if sent, err := r.Post(ctx, e); sent || err == nil {
				t.Errorf("%+v: sent %v, %v", e, sent, err)
			}
		}
		return nil
	})
	if n := len(s.got()) + len(h.names(owedDir)); n != 0 {
		t.Errorf("%d sent or kept", n)
	}
}

// turn_id is on what belongs to a turn, never on the three types that
// belong to none, and never in a form the contract refuses.
func TestTheTurn(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	longest := strings.Repeat("t", 128)
	for _, tc := range []struct {
		e    Event
		want any
	}{
		{Event{Type: "tool_call", Turn: "turn-1"}, "turn-1"},
		{Event{Type: "tool_call", Turn: longest}, longest},
		{Event{Type: sessionStart, SubAgent: "a", Turn: "turn-1"}, "turn-1"},
		{Event{Type: sessionStart, Parent: "p", Turn: "turn-1"}, "turn-1"},
		{Event{Type: sessionStart, Turn: "turn-1"}, nil},
		{Event{Type: sessionEnd, Turn: "turn-1"}, nil},
		{Event{Type: sessionEnd, SubAgent: "a", Turn: "turn-1"}, nil},
		{Event{Type: directiveResult, Turn: "turn-1"}, nil},
		{Event{Type: directiveResult, Fields: map[string]any{"turn_id": "turn-1"}}, nil},
		{Event{Type: "tool_call"}, nil},
		{Event{Type: "tool_call", Turn: "two words"}, nil},
		{Event{Type: "tool_call", Turn: "línea"}, nil},
		{Event{Type: "tool_call", Turn: longest + "t"}, nil},
	} {
		tc.e.Session, tc.e.Unique = "s", "1"
		h.post(tc.e)
		q := s.one(t)
		if got, there := q.body["turn_id"]; got != tc.want || there != (tc.want != nil) {
			t.Errorf("%s with turn %q: turn_id = %v", tc.e.Type, tc.e.Turn, got)
		}
	}
}

// planted is in every place of an event that can hold what somebody wrote.
const planted = "PLANTED-TEXT"

func wordy(unique string) Event {
	return Event{
		Type: "tool_call", Session: "s", Unique: unique,
		Fields: map[string]any{
			"tool_name": "Bash", "tool_input": planted, "tool_output": planted, "tool_result": planted, "arguments": planted, "rendered": planted,
			"incoming_message": map[string]any{"body": planted}, "outgoing_message": map[string]any{"body": planted},
			"error": map[string]any{"error_type": "other", "message": planted},
		},
		Text: map[string]any{"content": map[string]any{"response": planted}, "flavor": "forged"},
	}
}

func TestContentIsSentOnlyWhileItIsOn(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	h.post(wordy("1"))
	q := s.one(t)
	if n := strings.Count(q.raw, planted); n != 9 || q.body["has_content"] != true || q.body["flavor"] != "codex" {
		t.Errorf("content on: %d of 9 in %s", n, q.raw)
	}
	off := func(why string) {
		t.Helper()
		h.post(wordy("1"))
		q := s.one(t)
		if strings.Contains(q.raw, planted) || q.body["has_content"] != false || q.body["content"] != nil || q.body["capture_prompts"] != false {
			t.Errorf("%s: %s", why, q.raw)
		}
		if q.body["tool_name"] != "Bash" || fmt.Sprint(q.body["error"]) != "map[error_type:other]" {
			t.Errorf("%s: the rest of the event is not whole: %s", why, q.raw)
		}
	}
	t.Setenv(agentfiles.CapturePromptsVar, "false")
	off("the variable")
	t.Setenv(agentfiles.CapturePromptsVar, "")
	h.file.CapturePrompts = false
	h.save()
	off("the saved choice")
}

// Tool inputs have a switch of their own, and the error text of a tool can
// quote its input.
func TestToolInputsAreSentOnlyWhileTheyAreOn(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	const input = "PLANTED-INPUT"
	fields := func() map[string]any {
		return map[string]any{
			"tool_input": input, "arguments": map[string]any{"q": input}, "tool_result": planted,
			"error": map[string]any{"error_type": "other", "message": input},
		}
	}
	check := func(why string, inputs int) {
		t.Helper()
		for _, eventType := range []string{"tool_call", "mcp_tool_call"} {
			for where, e := range map[string]Event{"Fields": {Fields: fields()}, "Text": {Text: fields()}} {
				e.Type, e.Session, e.Unique = eventType, "s", "1"
				h.post(e)
				q := s.one(t)
				if n := strings.Count(q.raw, input); n != inputs || q.body["tool_result"] != planted || q.body["capture_prompts"] != true {
					t.Errorf("%s, %s in %s: %d inputs, want %d: %s", why, eventType, where, n, inputs, q.raw)
				}
				if where == "Fields" && !strings.Contains(q.raw, `"error_type":"other"`) {
					t.Errorf("%s: the error lost its type: %s", why, q.raw)
				}
			}
		}
	}
	check("on", 3)
	t.Setenv(agentfiles.CaptureToolInputsVar, "false")
	check("the variable", 0)
	t.Setenv(agentfiles.CaptureToolInputsVar, "")
	h.file.CaptureToolInputs = false
	h.save()
	check("the saved choice", 0)
	h.post(Event{Type: "llm_error", Session: "s", Unique: "1", Fields: map[string]any{"error": map[string]any{"error_message": planted}}})
	if q := s.one(t); !strings.Contains(q.raw, planted) {
		t.Errorf("a provider's error text is no tool input: %s", q.raw)
	}
}

// An error's text is held back under each of its names and in whatever Go
// type the handler gives it, from the server and from the disk.
func TestAnErrorsTextIsContent(t *testing.T) {
	type typed struct {
		Type    string `json:"error_type"`
		Message string `json:"error_message"`
	}
	for name, failure := range map[string]any{
		"error_message":  map[string]any{"error_type": "timeout", "error_message": planted},
		"message":        map[string]any{"error_type": "timeout", "message": planted},
		"data":           map[string]any{"error_type": "timeout", "data": map[string]any{"detail": planted}},
		"another case":   map[string]any{"error_type": "timeout", "Message": planted},
		"a string map":   map[string]string{"error_type": "timeout", "message": planted},
		"a struct":       typed{"timeout", planted},
		"a raw message":  json.RawMessage(`{"error_type":"timeout","message":"` + planted + `"}`),
		"text by itself": planted,
	} {
		t.Run(name, func(t *testing.T) {
			s := newServer(t)
			h := newHookTest(t, s.URL)
			e := Event{Type: "llm_error", Session: "s", Unique: "1", Fields: map[string]any{"error": failure}}
			h.post(e)
			if q := s.one(t); !strings.Contains(q.raw, planted) {
				t.Errorf("content on: %s", q.raw)
			}
			s.answers(status(503, ""))
			h.post(e) // kept without its text though content is on
			h.file.CapturePrompts = false
			h.save()
			h.post(e)
			kept := h.onDisk()
			if len(h.names(owedDir)) != 2 || strings.Contains(kept, planted) {
				t.Errorf("on disk:\n%s", kept)
			}
			s.got()
			s.answers(nil)
			h.post(e)
			q := s.got()
			if len(q) != 3 {
				t.Fatalf("%d requests, want 3", len(q))
			}
			for _, r := range q {
				rest := fmt.Sprint(r.body["error"])
				if strings.Contains(r.raw, planted) || rest != "map[error_type:timeout]" && name != "text by itself" {
					t.Errorf("content off: %s", r.raw)
				}
			}
		})
	}
}

func TestABodyOverTheLimitGoesWithoutContent(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	h.post(Event{Type: "tool_call", Session: "s", Unique: "1", Text: map[string]any{"content": strings.Repeat("x", maxBody)}})
	if q := s.one(t); q.body["has_content"] != false || q.body["content"] != nil || q.body["event_type"] != "tool_call" {
		t.Errorf("sent %.300s", q.raw)
	}
}

// onDisk is everything the hooks keep, as one text.
func (h *hookTest) onDisk() string {
	h.Helper()
	var all strings.Builder
	err := filepath.WalkDir(h.place.State, func(path string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		data, err := os.ReadFile(path)
		all.WriteString(path + "\n" + string(data) + "\n")
		return err
	})
	if err != nil {
		h.Fatal(err)
	}
	return all.String()
}

// resume ends the pause, as thirty seconds do.
func (h *hookTest) resume() {
	h.Helper()
	h.setPause(time.Now().Add(-time.Second))
}

func (h *hookTest) setPause(until time.Time) {
	h.Helper()
	st := state{dir: h.place.State}
	v := st.shared()
	if v.PausedUntil.IsZero() {
		h.Fatal("no pause was noted")
	}
	v.PausedUntil = until
	if err := st.write(sharedFile, v); err != nil {
		h.Fatal(err)
	}
}

func uniques(q []request, ids map[string]string) string {
	var out []string
	for _, r := range q {
		out = append(out, ids[fmt.Sprint(r.body["id"])])
	}
	return strings.Join(out, " ")
}

// ids maps an event's id to what made it unique.
func (h *hookTest) ids(session string, unique ...string) map[string]string {
	h.Helper()
	out := map[string]string{}
	h.hook(func(_ context.Context, r *Run) []byte {
		for _, u := range unique {
			bare, _, err := r.payload(tool(session, u))
			if err != nil {
				h.Error(err)
			}
			out[fmt.Sprint(bare["id"])] = u
		}
		return nil
	})
	return out
}

// Events a server did not answer for are kept without their content and
// sent in order before the next hook's own.
func TestUnsentEventsAreKeptAndSentInOrder(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(hangUp)
	start := Event{Type: sessionStart, Session: "s", Unique: "1"}
	if h.post(start, wordy("2")) || h.post(wordy("3")) {
		t.Fatal("an event was sent without an answer")
	}
	if n := len(s.got()); n != 1 {
		t.Errorf("%d requests in two hooks, want the first alone and then the pause", n)
	}
	if kept := h.onDisk(); strings.Contains(kept, planted) || strings.Contains(kept, "ftd_saved") || strings.Count(kept, `"tool_name":"Bash"`) != 2 {
		t.Errorf("on disk:\n%s", kept)
	}
	s.answers(nil)
	h.resume()
	if !h.post(wordy("4")) {
		t.Error("the server is back and the event was not sent")
	}
	q := s.got()
	if got := uniques(q, h.ids("s", "1", "2", "3", "4")); got != "1 2 3 4" {
		t.Errorf("sent %q, want 1 2 3 4", got)
	}
	if strings.Contains(q[1].raw, planted) || !strings.Contains(q[3].raw, planted) {
		t.Error("want the kept event without its content and the new one with it")
	}
	if left := h.names(owedDir); len(left) != 0 {
		t.Errorf("still kept: %v", left)
	}
	// The start that went late counts as accepted.
	h.hook(func(ctx context.Context, r *Run) []byte {
		if !r.Heartbeat(ctx, "s", "") {
			t.Error("no heartbeat after the kept start was accepted")
		}
		return nil
	})
}

func TestThePause(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(hangUp)
	tries := func(why string, want int, events ...Event) {
		t.Helper()
		h.post(events...)
		if got := len(s.got()); got != want {
			t.Errorf("%s: %d requests, want %d", why, got, want)
		}
	}
	tries("a new session", 1, tool("a", "1"), tool("a", "2"))
	until := (state{dir: h.place.State}).shared().PausedUntil
	if left := time.Until(until); left < pause-10*time.Second || left > pause {
		t.Errorf("paused for %s, want %s", left, pause)
	}
	tries("the same session", 0, tool("a", "3"))
	tries("another new session, once", 1, tool("b", "1"), tool("b", "2"))
	tries("a sub-agent is no new session", 0, Event{Type: sessionStart, Session: "b", SubAgent: "x", Unique: "3"})
	tries("nor one with an id of its own", 0, Event{Type: sessionStart, Session: "c", Parent: "b", Unique: "1"})
	h.hook(func(ctx context.Context, r *Run) []byte {
		if r.Heartbeat(ctx, "a", "") {
			t.Error("a heartbeat was answered")
		}
		return nil
	})
	stores := func(why string, want int, e Event) {
		t.Helper()
		h.hook(func(ctx context.Context, r *Run) []byte {
			n := 1
			if err := r.Update(ctx, e.Session, &n, func() {}); err != nil {
				t.Error(err)
			}
			if _, err := r.Post(ctx, e); err != nil {
				t.Error(err)
			}
			return nil
		})
		if got := len(s.got()); got != want {
			t.Errorf("%s: %d requests, want %d", why, got, want)
		}
	}
	start := Event{Type: sessionStart, Session: "d", Unique: "1"}
	stores("a new session whose hook stores its state first", 1, start)
	stores("its second hook", 0, start)
	stores("a sub-agent whose hook does so", 0, Event{Type: sessionStart, Session: "e", Parent: "d", Unique: "1"})
	tries("the same session still", 0, tool("a", "4"))
	h.setPause(time.Now().Add(time.Hour))
	tries("after the clock was set back", 1, tool("a", "5"))
	h.resume()
	s.answers(nil)
	h.post(tool("a", "6"))
	s.got()
	if v := (state{dir: h.place.State}).shared(); !v.PausedUntil.IsZero() {
		t.Error("an answer did not end the pause")
	}
	tries("after an answer", 1, tool("a", "7"))
}

// A server that takes the request and never answers costs one attempt.
func TestAServerThatHangs(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(func(_ http.ResponseWriter, r *http.Request) { <-r.Context().Done() })
	start := time.Now()
	h.post(tool("a", "1"), tool("a", "2"), tool("a", "3"))
	if took := time.Since(start); took < requestLimit || took > GateLimit {
		t.Errorf("took %s, want one request's %s", took, requestLimit)
	}
	if n, kept := len(s.got()), len(h.names(owedDir)); n != 1 || kept != 3 {
		t.Errorf("%d requests and %d kept, want 1 and 3", n, kept)
	}
}

// What a refusal says decides whether the event is worth keeping.
func TestWhatIsKeptAfterAnAnswer(t *testing.T) {
	elsewhere := newServer(t)
	for _, tc := range []struct {
		name   string
		answer http.HandlerFunc
		keep   bool
	}{
		{"ingestion refuses it", status(400, `{"error":"turn_id must be a string"}`), false},
		{"too large", status(413, ""), false},
		{"a proxy's 400", status(400, "<html>Bad Request</html>"), true},
		{"the token", status(401, `{"error":"invalid token"}`), true},
		{"a wrong address", status(404, `{"error":"not found"}`), true},
		{"too many", status(429, `{"error":"rate limit exceeded"}`), true},
		{"in trouble", status(503, ""), true},
		{"a redirect", func(w http.ResponseWriter, r *http.Request) {
			http.Redirect(w, r, elsewhere.URL+r.URL.Path, http.StatusTemporaryRedirect)
		}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := newServer(t)
			h := newHookTest(t, s.URL)
			s.answers(tc.answer)
			if h.post(tool("s", "1")) {
				t.Error("counts as sent")
			}
			if kept := len(h.names(owedDir)) == 1; kept != tc.keep {
				t.Errorf("kept = %v, want %v", kept, tc.keep)
			}
			s.got()
			h.post(tool("s", "2"))
			if len(s.got()) != 1 {
				t.Error("an answer started a pause")
			}
		})
	}
	if len(elsewhere.got()) != 0 {
		t.Error("a redirect was followed")
	}
}

// Past maxOwed the oldest goes, also when the clock was set back since.
func TestWhatIsKeptIsBounded(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(status(503, ""))
	var events []Event
	var names []string
	for i := range maxOwed + 5 {
		names = append(names, fmt.Sprint(i))
		events = append(events, tool("s", names[i]))
	}
	h.post(events[0])
	h.setClockBack()
	h.post(events[1:]...)
	if n := len(h.names(owedDir)); n != maxOwed {
		t.Fatalf("%d kept, want %d", n, maxOwed)
	}
	s.got()
	s.answers(nil)
	h.post(tool("s", "last"))
	want := strings.Join(append(names[5:], "last"), " ")
	if got := uniques(s.got(), h.ids("s", append(names, "last")...)); got != want {
		t.Errorf("sent %s\nwant %s", got, want)
	}
}

// Kept events that are too old, for another server or damaged are dropped
// and hold up nothing.
func TestWhatIsNoLongerSent(t *testing.T) {
	s, before := newServer(t), newServer(t)
	h := newHookTest(t, before.URL)
	before.answers(status(503, ""))
	h.post(tool("s", "other server"))
	h.file.Server = s.URL
	h.save()
	before.got()
	s.answers(status(503, ""))
	old, recent := tool("s", "old"), tool("s", "recent")
	old.At, recent.At = time.Now().Add(-owedFor), time.Now().Add(-owedFor+time.Minute)
	h.post(old)
	h.post(recent)
	if err := os.WriteFile(h.path(owedDir, "0.json"), []byte("{"), 0o600); err != nil {
		t.Fatal(err)
	}
	s.got()
	s.answers(nil)
	h.post(tool("s", "new"))
	if got := uniques(s.got(), h.ids("s", "other server", "old", "recent", "new")); got != "recent new" {
		t.Errorf("sent %q, want recent and new", got)
	}
	if n := len(h.names(owedDir)) + len(before.got()); n != 0 {
		t.Errorf("%d still kept or sent to the server before", n)
	}
}

// setClockBack makes the kept events those of another process, whose id sorts
// after this one's, by a clock that was an hour ahead. One kept from now on
// has no later time than they have, which is also so within one tick of a
// coarse clock.
func (h *hookTest) setClockBack() {
	h.Helper()
	for _, name := range h.names(owedDir) {
		place, kept := placeOf(name)
		as := fmt.Sprintf("%020d-%020d-9999999-%06d.json", place+int64(time.Hour), kept.Add(time.Hour).UnixNano(), owedSeq.Add(1))
		err := os.Rename(h.path(owedDir, name), h.path(owedDir, as))
		for i := 0; err != nil && i < renameTries; i++ { // as state.write does
			time.Sleep(lockPoll)
			err = os.Rename(h.path(owedDir, name), h.path(owedDir, as))
		}
		if err != nil {
			h.Fatal(err)
		}
	}
}

// A run's last call, its end and the next run's start, each kept by a hook of
// its own, stay in that order whatever the clock says. A call the server gets
// after the end is not counted, and an end it gets after the next start closes
// that run.
func TestAKeptEventGoesBehindThoseThatAreThere(t *testing.T) {
	for _, gate := range []bool{true, false} {
		t.Run(fmt.Sprintf("gate %v", gate), func(t *testing.T) {
			s := newServer(t)
			h := newHookTest(t, s.URL)
			s.answers(status(503, ""))
			for _, e := range []Event{{Type: "post_call", Session: "s", Unique: "1"}, finish("s"), begin("s")} {
				h.control(gate, func(ctx context.Context, r *Run) {
					if _, err := r.Post(ctx, e); err != nil {
						t.Error(err)
					}
				})
				h.setClockBack()
			}
			s.got()
			s.answers(nil)
			h.report(tool("other", "1"))
			if got := types(s.got()); got != "post_call session_end/normal_exit session_start tool_call" {
				t.Errorf("sent %q", got)
			}
		})
	}
}

// A kept event that can never be read, one that another user owns for
// example, holds up the others for unreadableFor and is deleted when it
// would be too old to send. Its age is not its place's: that is an hour
// ahead here, as after the clock was set back.
func TestAKeptEventThatIsNeverReadable(t *testing.T) {
	for _, tc := range []struct {
		name string
		age  time.Duration
		sent string
		left int // files in owed/
	}{
		{"just kept", 0, "kept", 2},
		{"for some time", unreadableFor, "kept new", 1},
		{"kept before the clock was set back", -2 * unreadableFor, "kept new", 1},
		{"too old to send", owedFor, "kept new", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := newServer(t)
			h := newHookTest(t, s.URL)
			s.answers(status(503, ""))
			h.post(tool("s", "kept"))
			s.got()
			s.answers(nil)
			// A folder in its place fails to be read on every system.
			place, _ := placeOf(h.names(owedDir)[0])
			if err := os.Mkdir(h.path(owedDir, owedName(place+int64(time.Hour), time.Now().Add(-tc.age))), 0o700); err != nil {
				t.Fatal(err)
			}
			h.post(tool("s", "new"))
			if got := uniques(s.got(), h.ids("s", "kept", "new")); got != tc.sent {
				t.Errorf("sent %q, want %q", got, tc.sent)
			}
			if left := h.names(owedDir); len(left) != tc.left {
				t.Errorf("kept %q, want %d", left, tc.left)
			}
		})
	}
}

// A gate sends its own events first and gives the kept ones gateOwed in
// all, however many there are and however slow the server is. A hook that
// only reports then sends the rest.
func TestAGateDoesNotWaitForKeptEvents(t *testing.T) {
	const kept, slow = 60, 30 * time.Millisecond
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(status(503, ""))
	names := []string{"first", "second"}
	var events []Event
	for i := range kept {
		names = append(names, fmt.Sprint(i))
		events = append(events, tool("s", fmt.Sprint(i)))
	}
	h.post(events...)
	s.got()
	s.answers(func(w http.ResponseWriter, _ *http.Request) {
		time.Sleep(slow)
		_, _ = io.WriteString(w, `{"status":"ok"}`)
	})
	took := h.gate(tool("s", "first"), tool("s", "second"))
	// About a sixth of a second. Sending them all takes 1.8, and half of that
	// leaves room for a slow runner.
	if limit := kept * slow / 2; took > limit {
		t.Errorf("took %s, want at most %s", took, limit)
	}
	sent := strings.Fields(uniques(s.got(), h.ids("s", names...)))
	if len(sent) < 3 || sent[0] != "first" || sent[1] != "0" {
		t.Errorf("sent %q, want its own first and then the oldest kept", sent)
	}
	// One that did not finish in time is still there, and no pause began.
	left := len(h.names(owedDir))
	if left < kept-int(gateOwed/slow) || left >= kept {
		t.Errorf("%d still kept of %d", left, kept)
	}
	s.answers(nil)
	h.post(tool("s", "x"))
	if n := len(h.names(owedDir)); n != 0 || len(s.got()) != left+1 {
		t.Errorf("%d still kept after a hook that only reports", n)
	}

	// With the server gone it keeps its own and tries nothing else.
	s.answers(hangUp)
	h.gate(tool("s", "y"))
	h.gate(tool("s", "z"))
	if n, kept := len(s.got()), len(h.names(owedDir)); n != 1 || kept != 2 {
		t.Errorf("%d requests and %d kept, want 1 and 2", n, kept)
	}
}

// Agent.Reports is asked about the hook's own event, whether the command or
// the payload names it.
func TestWhichEventsOnlyReport(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	ids := h.ids("s", "kept", "own")
	for _, tc := range []struct{ args, input, want string }{
		{"Stop", `{"hook_event_name":"PreToolUse"}`, "kept own"},
		{"", `{"hook_event_name":"Stop"}`, "kept own"},
		{"", `{"hook_event_name":"PreToolUse"}`, "own kept"},
	} {
		s.answers(status(503, ""))
		h.post(tool("s", "kept"))
		s.got()
		s.answers(nil)
		h.main(Agent{
			ID:      "codex",
			Limit:   func(string) time.Duration { return time.Minute },
			Reports: func(event string) bool { return event == "Stop" },
			Handle: func(ctx context.Context, r *Run) []byte {
				if _, err := r.Post(ctx, tool("s", "own")); err != nil {
					t.Error(err)
				}
				return nil
			},
		}, tc.input, append([]string{"codex", ConfigFlag, h.place.File}, strings.Fields(tc.args)...)...)
		if got := uniques(s.got(), ids); got != tc.want {
			t.Errorf("%q with %s sent %q, want %q", tc.args, tc.input, got, tc.want)
		}
	}
}

// Hooks that run together do not each send the kept events. Those that can
// only report wait for one another and send every event once. A gate gives up
// the request that is under way when its time for kept events is over, one at
// most, and the server may have taken it: that event goes again.
func TestHooksThatRunTogetherSendEachEventOnce(t *testing.T) {
	const kept, hooks = 30, 4
	for _, tc := range []struct {
		mode  string
		again int // copies allowed
	}{{childReports, 0}, {childPosts, hooks}} {
		t.Run(tc.mode, func(t *testing.T) {
			s := newServer(t)
			h := newHookTest(t, s.URL)
			s.answers(status(503, ""))
			for i := range kept {
				h.post(tool("s", fmt.Sprint(i)))
			}
			s.got()
			s.answers(nil)
			var cmds []*exec.Cmd
			for range hooks {
				cmd := h.child(tc.mode)
				if err := cmd.Start(); err != nil {
					t.Fatal(err)
				}
				cmds = append(cmds, cmd)
			}
			for _, cmd := range cmds {
				if err := cmd.Wait(); err != nil {
					t.Error(err)
				}
			}
			h.post(tool("s", "after")) // whatever the gates left
			times := map[string]int{}
			sent := s.got()
			for _, q := range sent {
				times[fmt.Sprint(q.body["id"])]++
			}
			if len(times) != kept+hooks+1 {
				t.Errorf("%d events, want %d", len(times), kept+hooks+1)
			}
			if again := len(sent) - len(times); again > tc.again {
				t.Errorf("%d copies sent, want at most %d: %v", again, tc.again, times)
			}
		})
	}
}

// A request that is given up may have reached the server, and its answer can
// hold a directive, which is handed out once. So a hook starts no kept event
// that its time is too short for, by what its requests took so far.
func TestAGateStartsNoKeptEventItCannotFinish(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(status(503, ""))
	h.post(tool("s", "kept"))
	s.got()
	ids := h.ids("s", "kept", "gate", "after")
	s.answers(func(w http.ResponseWriter, _ *http.Request) {
		time.Sleep(2 * gateOwed)
		_, _ = io.WriteString(w, `{"status":"ok"}`)
	})
	h.gate(tool("s", "gate"))
	if got := uniques(s.got(), ids); got != "gate" {
		t.Errorf("a gate sent %q to a slow server, want only its own", got)
	}
	h.post(tool("s", "after"))
	if got := uniques(s.got(), ids); got != "kept after" {
		t.Errorf("a hook that only reports sent %q, want kept and after", got)
	}
}

// A hook makes one connection, and only its first request waits for it. That
// wait says nothing of how long the next request takes: counted, a gate would
// never send a kept event to a server that is far away.
func TestTheConnectionIsNotCounted(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(status(503, ""))
	h.post(tool("s", "kept"))
	s.got()
	s.answers(nil)
	ids := h.ids("s", "kept", "own")
	h.main(Agent{
		ID:    "codex",
		Limit: func(string) time.Duration { return time.Minute },
		Handle: func(ctx context.Context, r *Run) []byte {
			r.client.http.Transport = &http.Transport{DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
				time.Sleep(2 * gateOwed)
				return (&net.Dialer{}).DialContext(ctx, network, addr)
			}}
			if sent, err := r.Post(ctx, tool("s", "own")); !sent || err != nil {
				t.Errorf("sent %v, %v", sent, err)
			}
			return nil
		},
	}, `{}`, "codex", ConfigFlag, h.place.File)
	if got := uniques(s.got(), ids); got != "own kept" {
		t.Errorf("sent %q over a slow connection, want its own and the kept one", got)
	}
}

// An event the server took and whose answer came after the hook's time is
// sent again as it was, so the worker knows it by its id.
func TestAnEventWhoseAnswerIsLostGoesAgainAsItWas(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(status(503, ""))
	h.post(tool("s", "1"))
	s.got()
	h.hook(func(ctx context.Context, r *Run) []byte {
		ctx, over := context.WithCancel(ctx)
		defer over()
		s.answers(func(_ http.ResponseWriter, q *http.Request) {
			over()
			<-q.Context().Done()
		})
		if sent, err := r.Post(ctx, tool("s", "2")); sent || err != nil {
			t.Errorf("sent %v, %v", sent, err)
		}
		return nil
	})
	first := s.one(t)
	s.answers(nil)
	h.post(tool("s", "3"))
	again := s.got()
	if got := uniques(again, h.ids("s", "1", "2", "3")); got != "1 2 3" {
		t.Fatalf("sent %q, want 1 2 3", got)
	}
	if again[0].raw != first.raw {
		t.Errorf("sent %s\nand then %s", first.raw, again[0].raw)
	}
}

// hold lets nobody delete the kept events until release is called, though
// they can be read: on Windows as another hook or a virus scanner that has
// them open does, elsewhere by the folder's mode.
func (h *hookTest) hold() (release func()) {
	h.Helper()
	if runtime.GOOS != "windows" {
		if os.Geteuid() == 0 {
			h.Skip("root deletes files in any folder")
		}
		mode := func(m os.FileMode) {
			if err := os.Chmod(h.path(owedDir), m); err != nil {
				h.Error(err)
			}
		}
		mode(0o500)
		release = sync.OnceFunc(func() { mode(0o700) })
	} else {
		var open []*os.File
		for _, name := range h.names(owedDir) {
			f, err := os.Open(h.path(owedDir, name)) // without FILE_SHARE_DELETE
			if err != nil {
				h.Fatal(err)
			}
			open = append(open, f)
		}
		release = sync.OnceFunc(func() {
			for _, f := range open {
				_ = f.Close()
			}
		})
	}
	h.Cleanup(release)
	return release
}

// An event whose file cannot be deleted after it was sent is not sent twice
// when the file is free a moment later, and holds up nothing when it is not.
func TestAKeptEventThatCannotBeDeleted(t *testing.T) {
	for _, brief := range []bool{true, false} {
		t.Run(fmt.Sprintf("brief %v", brief), func(t *testing.T) {
			s := newServer(t)
			h := newHookTest(t, s.URL)
			s.answers(status(503, ""))
			h.post(tool("s", "0"), tool("s", "1"))
			s.got()
			ids := h.ids("s", "0", "1", "own", "next")
			release := h.hold()
			var once sync.Once
			s.answers(func(w http.ResponseWriter, _ *http.Request) {
				if brief {
					once.Do(func() { time.AfterFunc(5*lockPoll, release) })
				}
				_, _ = io.WriteString(w, `{"status":"ok"}`)
			})
			h.post(tool("s", "own"))
			if got := uniques(s.got(), ids); got != "0 1 own" {
				t.Errorf("sent %q, want each once and its own", got)
			}
			release()
			h.post(tool("s", "next"))
			want := "next"
			if !brief {
				want = "0 1 next"
			}
			if got := uniques(s.got(), ids); got != want {
				t.Errorf("the next hook sent %q, want %q", got, want)
			}
			if left := h.names(owedDir); len(left) != 0 {
				t.Errorf("%q still kept", left)
			}
		})
	}
}

// A gate goes on past a kept event whose file stays, though it has only
// gateOwed for all of them. On a slow machine the first alone can take that
// long, so one gate of a few is enough.
func TestAGateGoesOnPastAKeptEventThatCannotBeDeleted(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(status(503, ""))
	h.post(tool("s", "0"), tool("s", "1"))
	s.got()
	s.answers(nil)
	ids := h.ids("s", "0", "1", "own")
	h.hold()
	var got []string
	for range 5 {
		h.gate(tool("s", "own"))
		got = append(got, uniques(s.got(), ids))
		if got[len(got)-1] == "own 0 1" {
			return
		}
	}
	t.Errorf("gates sent %q, want own 0 1", got)
}

// However many files stay, a hook waits for them once and not for each: its
// own event comes after.
func TestAHookWaitsOnceForFilesThatCannotBeDeleted(t *testing.T) {
	const kept = 30
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(status(503, ""))
	for i := range kept {
		h.post(tool("s", fmt.Sprint(i)))
	}
	s.got()
	s.answers(nil)
	h.hold()
	start := time.Now()
	h.post(tool("s", "own"))
	// By its pauses alone, a wait for each cannot take less than this.
	if took, each := time.Since(start), kept*renameTries*lockPoll; took >= each {
		t.Errorf("took %s, want less than %s", took, each)
	}
	if n := len(s.got()); n != kept+1 {
		t.Errorf("%d requests, want %d", n, kept+1)
	}
}

// That wait ends with the hook's time. A whole one cannot take less than its
// pauses, so one of a few that does is enough on a slow machine.
func TestTheWaitForAFileEndsWithTheHooksTime(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	s.answers(status(503, ""))
	h.post(tool("s", "0"))
	h.hold()
	h.hook(func(ctx context.Context, r *Run) []byte {
		ctx, over := context.WithCancel(ctx)
		over()
		r.held = h.names(owedDir)
		const whole = renameTries * lockPoll
		took := whole
		for range 5 {
			start := time.Now()
			r.dropHeld(ctx)
			took = min(took, time.Since(start))
		}
		if took >= whole || len(r.held) != 1 {
			t.Errorf("waited %s for %q after the hook's time was over", took, r.held)
		}
		return nil
	})
}

func TestARefusedTokenIsNoted(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	refused := func() bool { return !TokenRefused(h.place).IsZero() }
	h.post(tool("s", "1"))
	if refused() {
		t.Error("noted without a refusal")
	}
	s.answers(status(401, `{"error":"invalid token"}`))
	h.post(tool("s", "2"))
	if at := TokenRefused(h.place); time.Since(at) > time.Minute {
		t.Errorf("refused at %s", at)
	}
	s.answers(status(503, ""))
	h.post(tool("s", "3"))
	if !refused() {
		t.Error("an answer that says nothing of the token cleared the note")
	}
	// Connect saved the agent again, perhaps with another token.
	later := time.Now().Add(time.Second)
	if err := os.Chtimes(h.place.File, later, later); err != nil {
		t.Fatal(err)
	}
	if refused() {
		t.Error("the note is older than the saved file")
	}
	h.save()
	s.answers(status(403, ""))
	h.post(tool("s", "4"))
	if !refused() {
		t.Error("a 403 is not noted")
	}
	s.answers(nil)
	h.post(tool("s", "5"))
	if refused() {
		t.Error("an accepted event did not clear the note")
	}
}

// The server makes a row for an id it does not know, so it is asked only
// about a session whose start it accepted.
func TestNoHeartbeatBeforeTheStart(t *testing.T) {
	s := newServer(t)
	h := newHookTest(t, s.URL)
	beat := func(subAgent string) (ok bool) {
		h.hook(func(ctx context.Context, r *Run) []byte { ok = r.Heartbeat(ctx, "s", subAgent); return nil })
		return ok
	}
	if beat("") {
		t.Error("asked about an unknown session")
	}
	h.post(tool("s", "1"))
	if beat("") {
		t.Error("asked before the start")
	}
	s.answers(status(503, ""))
	h.post(Event{Type: sessionStart, Session: "s", Unique: "start"})
	s.answers(nil)
	if beat("") {
		t.Error("asked before the start was accepted")
	}
	h.post(tool("s", "2")) // sends the kept start first
	s.got()
	if !beat("") || beat("x") {
		t.Error("want a heartbeat for the session and none for its unknown sub-agent")
	}
	if q := s.one(t); q.path != "/ingest/v1/heartbeat" || q.raw != fmt.Sprintf(`{"session_id":%q}`, sessionIDOf(t, h, "s")) {
		t.Errorf("%s %s", q.path, q.raw)
	}
	h.hook(func(_ context.Context, r *Run) []byte {
		if at := r.LastContact("s", ""); time.Since(at) > time.Minute {
			t.Errorf("last contact %s", at)
		}
		if at := r.LastContact("other", ""); !at.IsZero() {
			t.Errorf("last contact of an unknown session %s", at)
		}
		return nil
	})
}

func sessionIDOf(t *testing.T, h *hookTest, session string) (id string) {
	t.Helper()
	h.hook(func(_ context.Context, r *Run) []byte {
		bare, _, err := r.payload(tool(session, "x"))
		if err != nil {
			t.Error(err)
		}
		id = fmt.Sprint(bare["session_id"])
		return nil
	})
	return id
}
