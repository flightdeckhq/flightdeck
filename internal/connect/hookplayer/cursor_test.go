package hookplayer

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
	"github.com/flightdeckhq/flightdeck/internal/agenthook"
	"github.com/flightdeckhq/flightdeck/internal/agenthook/hookcmd"
	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

const scenarios = "../../../tests/fixtures/agents/cursor-docs-2026-12-26"

// folderEnv makes this test binary the program that the hooks run. It names
// a folder: what the program got goes there (got), and what it answers is in
// a file there, an exit status on the first line and the output after it. The
// file has the name of the hook, of the hook and its generation_id, or the one
// in the command (rig.program). Without a file it answers {}.
const folderEnv = "HOOKPLAYER_TEST"

func TestMain(m *testing.M) {
	if folder := os.Getenv(runnerEnv); folder != "" {
		throughTheRunner(folder)
		os.Exit(0)
	}
	folder := os.Getenv(folderEnv)
	if folder == "" || len(os.Args) < 2 || os.Args[1] != agenthook.Subcommand {
		os.Exit(m.Run())
	}
	os.Exit(hook(folder))
}

// got is one run of the program.
type got struct {
	Args       []string
	Input      []byte
	Start, End time.Time
	Env        map[string]string
}

func hook(folder string) int {
	g := got{Args: os.Args[1:], Start: time.Now(), Env: map[string]string{}}
	g.Input, _ = io.ReadAll(os.Stdin)
	for _, name := range []string{"CURSOR_PROJECT_DIR", "CURSOR_VERSION", "CURSOR_USER_EMAIL"} {
		g.Env[name] = os.Getenv(name)
	}
	var payload struct {
		Event string `json:"hook_event_name"`
		Turn  string `json:"generation_id"`
	}
	text, _ := agenthook.Text(g.Input)
	_ = json.Unmarshal(text, &payload)
	status, out := 0, "{}"
	names := []string{payload.Event, payload.Event + " " + payload.Turn}
	if len(os.Args) == 3 {
		names = os.Args[2:]
	}
	for _, name := range names {
		if b, err := os.ReadFile(filepath.Join(folder, name)); err == nil {
			first, rest, _ := strings.Cut(string(b), "\n")
			_, _ = fmt.Sscan(first, &status)
			out = rest
		}
	}
	// Two hooks that overlap see each other here: each is there before the
	// other ends.
	meet(folder, payload.Event)
	g.End = time.Now()
	b, _ := json.Marshal(g)
	if f, err := os.CreateTemp(folder, "got-*"); err == nil {
		_, _ = f.Write(b)
		_ = f.Close()
	}
	fmt.Print(out)
	return status
}

// meetEnv names two hooks that wait for each other, so that a test of
// overlapping hooks fails when they run one after the other.
const meetEnv = "HOOKPLAYER_TEST_MEET"

// meetLimit only turns a hook that is alone into a failure.
const meetLimit = 10 * time.Second

func meet(folder, event string) {
	first, second, ok := strings.Cut(os.Getenv(meetEnv), ",")
	if !ok || event != first && event != second {
		return
	}
	other := first
	if event == first {
		other = second
	}
	_ = os.WriteFile(filepath.Join(folder, "here-"+event), nil, 0o600)
	for until := time.Now().Add(meetLimit); time.Now().Before(until); time.Sleep(time.Millisecond) {
		if _, err := os.Stat(filepath.Join(folder, "here-"+other)); err == nil {
			return
		}
	}
	_ = os.WriteFile(filepath.Join(folder, "alone-"+event), nil, 0o600)
}

// rig is a hooks.json whose commands run this test binary.
type rig struct {
	Cursor
	t      *testing.T
	folder string
	line   string
}

func newRig(t *testing.T, tr Transport) *rig {
	t.Helper()
	folder := t.TempDir()
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	line, err := hookcmd.Cursor(self, filepath.Join(folder, "cursor.json"))
	if err != nil {
		t.Fatal(err)
	}
	home := filepath.Join(t.TempDir(), "it's a home")
	if err := os.Mkdir(home, 0o700); err != nil {
		t.Fatal(err)
	}
	r := &rig{t: t, folder: folder, line: line, Cursor: Cursor{HooksFile: filepath.Join(home, "hooks.json"), Transport: tr, Env: append(os.Environ(), folderEnv+"="+folder)}}
	return r
}

// hooksOf is the hooks of a hooks.json.
type hooksOf = map[string][]map[string]any

func (r *rig) install(hooks hooksOf) {
	r.t.Helper()
	b, _ := json.Marshal(map[string]any{"version": 1, "hooks": hooks})
	r.write(string(b))
}

// installOn puts the string a connector installs on each of these hooks.
func (r *rig) installOn(events ...string) {
	r.t.Helper()
	hooks := hooksOf{}
	for _, event := range events {
		hooks[event] = []map[string]any{{"command": r.line, "timeout": 30}}
	}
	r.install(hooks)
}

// program is an entry that runs the program bare, without the string that
// hides a failure, with an answer of its own.
func (r *rig) program(name string, status int, out string) map[string]any {
	r.t.Helper()
	r.answer(name, status, out)
	self, err := os.Executable()
	if err != nil {
		r.t.Fatal(err)
	}
	line := "'" + self + "' " + agenthook.Subcommand + " " + name
	if runtime.GOOS == "windows" {
		line = "& " + line
	}
	return map[string]any{"command": line}
}

func (r *rig) write(text string) {
	r.t.Helper()
	if err := os.WriteFile(r.HooksFile, []byte(text), 0o600); err != nil {
		r.t.Fatal(err)
	}
}

func (r *rig) answer(event string, status int, out string) {
	r.t.Helper()
	if err := os.WriteFile(filepath.Join(r.folder, event), fmt.Appendf(nil, "%d\n%s", status, out), 0o600); err != nil {
		r.t.Fatal(err)
	}
}

func (r *rig) play(steps []Step) []Outcome {
	r.t.Helper()
	out, err := r.Play(r.t.Context(), steps)
	if err != nil {
		r.t.Fatal(err)
	}
	return out
}

// received is what the program got, in the order it started.
func (r *rig) received() []got {
	r.t.Helper()
	files, _ := filepath.Glob(filepath.Join(r.folder, "got-*"))
	var all []got
	for _, f := range files {
		var g got
		b, err := os.ReadFile(f)
		if err == nil {
			err = json.Unmarshal(b, &g)
		}
		if err != nil {
			r.t.Fatal(err)
		}
		all = append(all, g)
	}
	slices.SortFunc(all, func(a, b got) int { return a.Start.Compare(b.Start) })
	return all
}

func load(t *testing.T, scenario string) []Step {
	t.Helper()
	steps, err := CursorSteps(filepath.Join(scenarios, scenario))
	if err != nil || len(steps) == 0 {
		t.Fatalf("%s: %d steps, %v", scenario, len(steps), err)
	}
	return steps
}

// headSize is how much of what a hook got a message shows.
const headSize = 16

func head(input []byte) []byte { return input[:min(headSize, len(input))] }

// explained adds to the messages of a test that failed what its transport
// depends on.
func explained(t *testing.T, tr Transport) {
	t.Helper()
	t.Cleanup(func() {
		if t.Failed() {
			t.Log(tr.About())
		}
	})
}

func transports(t *testing.T) []Transport {
	t.Helper()
	all, err := CursorTransports()
	if err != nil {
		t.Fatal(err)
	}
	return all
}

// shown is a line for each outcome, to compare a whole run at once.
func shown(outcomes []Outcome) []string {
	var lines []string
	for _, o := range outcomes {
		line := o.Event
		for _, m := range []struct {
			set  bool
			mark string
		}{{o.Added, " added"}, {o.Skipped, " skipped"}, {o.Refused, " refused"}, {o.Asked, " asked"}} {
			if m.set {
				line += m.mark
			}
		}
		lines = append(lines, line)
	}
	return lines
}

func same(t *testing.T, got, want []string) {
	t.Helper()
	if !slices.Equal(got, want) {
		t.Errorf("got\n  %s\nwant\n  %s", strings.Join(got, "\n  "), strings.Join(want, "\n  "))
	}
}

// ascii is a text without what a transport that loses accents breaks.
func ascii(b []byte) string {
	var out strings.Builder
	for _, r := range string(b) {
		if r < 0x80 && r != '?' {
			out.WriteRune(r)
		}
	}
	return out.String()
}

// The string a connector installs gets every payload whole, in every way
// Cursor passes one, with the byte-order marks of that way before it, and its
// answer comes back.
func TestEveryTransportDeliversThePayload(t *testing.T) {
	steps := load(t, "turns")
	for _, tr := range transports(t) {
		t.Run(tr.Name, func(t *testing.T) {
			t.Parallel()
			explained(t, tr)
			r := newRig(t, tr)
			r.installOn("sessionStart", "beforeSubmitPrompt", "afterAgentThought", "preToolUse", "postToolUse", "afterAgentResponse", "stop")
			r.answer("beforeSubmitPrompt", 0, `{"continue":true,"user_message":"heard"}`)
			outcomes := r.play(steps)
			var want, arrived []string
			clean := func(b []byte) string {
				b = bytes.TrimRight(b, "\r\n")
				if tr.LosesAccents {
					return ascii(b)
				}
				return string(b)
			}
			for i, o := range outcomes {
				if len(o.Runs) != 1 || o.Runs[0].Status != 0 || o.Refused || o.Skipped {
					t.Errorf("%s: %+v", o.Event, o.Runs)
				}
				if o.Event == "beforeSubmitPrompt" && o.Message != "heard" {
					t.Errorf("the answer to the prompt is %q", o.Message)
				}
				want = append(want, clean(steps[i].Payload))
			}
			for _, g := range r.received() {
				text, marks := g.Input, 0
				for bytes.HasPrefix(text, []byte("\ufeff")) {
					text = text[len("\ufeff"):]
					marks++
				}
				if marks != tr.Marks {
					t.Errorf("%d byte-order marks stand before a payload, want %d; it begins with % x", marks, tr.Marks, head(g.Input))
				}
				arrived = append(arrived, clean(text))
				if g.Env["CURSOR_VERSION"] != "3.35.0" || g.Env["CURSOR_PROJECT_DIR"] != "/home/user/project" || g.Env["CURSOR_USER_EMAIL"] != "user@example.com" {
					t.Errorf("Cursor's variables are %v", g.Env)
				}
			}
			slices.Sort(want)
			slices.Sort(arrived)
			same(t, arrived, want)
		})
	}
}

// runnerEnv makes this test binary the hook runner of the flightdeck binary,
// with a handler that writes what it gets into the folder named here.
const runnerEnv = "HOOKPLAYER_TEST_RUNNER"

// handled is what the handler of a hook got, and how the input began.
type handled struct {
	Event       string
	Input, Head []byte
}

func throughTheRunner(folder string) {
	input, _ := io.ReadAll(os.Stdin)
	agent := agenthook.Agent{ID: "cursor", NoDecision: "{}", Limit: func(string) time.Duration { return time.Minute }}
	agent.Handle = func(_ context.Context, r *agenthook.Run) []byte {
		b, _ := json.Marshal(handled{r.Event, r.Input, head(input)})
		_ = os.WriteFile(filepath.Join(folder, "handled"), b, 0o600)
		return []byte(`{"continue":true,"user_message":"heard"}`)
	}
	agenthook.Main(os.Args[2:], agenthook.IO{Agents: []agenthook.Agent{agent}, Getenv: os.Getenv, Stdin: bytes.NewReader(input), Stdout: os.Stdout, Exit: os.Exit})
}

// marking is one way with byte-order marks before the payload, and the bytes
// that arrive before its first character.
type marking struct {
	Transport
	before []byte
}

// The runner behind the string a connector installs reads a payload with any
// marks that the shells here can put before it, and its handler gets the
// payload in UTF-8 without one.
func TestTheRunnerReadsAPayloadBehindMarks(t *testing.T) {
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	const payload = `{"hook_event_name":"beforeSubmitPrompt","prompt":"Say café 日本 🙂"}`
	for _, tr := range markings(t) {
		t.Run(tr.Name, func(t *testing.T) {
			t.Parallel()
			explained(t, tr.Transport)
			folder := t.TempDir()
			place, err := agentfiles.Of(filepath.Join(folder, datadir.AgentsDir, "cursor.json"))
			if err == nil {
				err = place.Save(agentfiles.File{Server: "http://127.0.0.1:9"}) // where nothing listens, and nothing is sent
			}
			if err != nil {
				t.Fatal(err)
			}
			line, err := hookcmd.Cursor(self, place.File)
			if err != nil {
				t.Fatal(err)
			}
			r := newRig(t, tr.Transport)
			r.Env = append(os.Environ(), runnerEnv+"="+folder)
			r.install(hooksOf{"beforeSubmitPrompt": {{"command": line, "timeout": 60}}})
			o := r.play([]Step{{Event: "beforeSubmitPrompt", Payload: json.RawMessage(payload)}})[0]
			var got handled
			b, err := os.ReadFile(filepath.Join(folder, "handled"))
			if err == nil {
				err = json.Unmarshal(b, &got)
			}
			if err != nil {
				t.Fatalf("%v; %+v", err, o.Runs)
			}
			if o.Message != "heard" || got.Event != "beforeSubmitPrompt" || strings.TrimRight(string(got.Input), "\r\n") != payload {
				t.Errorf("the handler got the event %q and %q, and the person reads %q", got.Event, got.Input, o.Message)
			}
			if !bytes.HasPrefix(got.Head, tr.before) || bytes.HasPrefix(got.Head[len(tr.before):], []byte("\ufeff")) {
				t.Errorf("the input begins with % x, want % x before the payload", got.Head, tr.before)
			}
		})
	}
}

// A binary that is gone, or an older one that exits with 2, refuses nothing
// through the installed string. The same command without that string refuses
// everything, which is what the string is for.
func TestABrokenBinaryRefusesNothing(t *testing.T) {
	steps := load(t, "mcp")
	for _, tr := range transports(t) {
		t.Run(tr.Name, func(t *testing.T) {
			t.Parallel()
			gone, err := hookcmd.Cursor(filepath.Join(t.TempDir(), "flightdeck"), filepath.Join(t.TempDir(), "cursor.json"))
			if err != nil {
				t.Fatal(err)
			}
			r := newRig(t, tr)
			r.answer("beforeSubmitPrompt", 2, "")
			r.answer("beforeMCPExecution", 2, "")
			for _, c := range []struct {
				name    string
				entry   map[string]any
				refused bool
			}{{"gone", map[string]any{"command": gone}, false}, {"exits with 2", map[string]any{"command": r.line}, false}, {"exits with 2, bare", r.program("bare", 2, ""), true}} {
				entry := []map[string]any{c.entry}
				r.install(hooksOf{"beforeMCPExecution": entry, "beforeSubmitPrompt": entry})
				refused := slices.ContainsFunc(r.play(steps), func(o Outcome) bool { return o.Refused || o.Skipped })
				if refused != c.refused {
					t.Errorf("%s: refused is %t", c.name, refused)
				}
			}
		})
	}
}

// Without the braces of the installed string a here-document goes to the
// echo behind the binary. Everything looks fine and nothing is reported.
func TestWithoutBracesAHereDocumentMissesTheBinary(t *testing.T) {
	for _, tr := range transports(t) {
		if !strings.Contains(tr.Name, "here-document") {
			continue
		}
		r := newRig(t, tr)
		bare := strings.TrimSuffix(strings.TrimPrefix(r.line, "{ "), "; }")
		if bare == r.line {
			t.Fatalf("the string has no braces: %s", r.line)
		}
		r.install(hooksOf{"beforeSubmitPrompt": {{"command": bare}}})
		o := r.play(load(t, "turns")[1:2])[0]
		if got := r.received(); o.Refused || len(got) != 1 || len(got[0].Input) != 0 {
			t.Errorf("%s: %+v, %+v", tr.Name, o, got)
		}
	}
}

// first is a transport for the tests of the rules, which are the same for
// all of them.
func first(t *testing.T) Transport { return transports(t)[0] }

// Cursor started from Git Bash refuses the prompt whatever the command is,
// so no string of ours can help, and connect has to warn. The day this fails,
// the warning can go.
func TestGitBashRefusesEveryPrompt(t *testing.T) {
	tr, err := GitBash()
	if err != nil {
		if os.Getenv("CI") != "" {
			t.Fatal(err)
		}
		t.Skip(err)
	}
	r := newRig(t, tr)
	for _, line := range []string{r.line, "exit 0", "echo {}", "true"} {
		r.install(hooksOf{"beforeSubmitPrompt": {{"command": line}}})
		o := r.play(load(t, "turns")[1:2])[0]
		if !o.Refused || len(o.Runs) != 1 || o.Runs[0].Status != 2 || !strings.Contains(o.Runs[0].Stderr, "syntax error") {
			t.Errorf("%s: %+v", line, o)
		}
	}
	if n := len(r.received()); n != 0 {
		t.Errorf("the command ran %d times", n)
	}
}

func TestWhatAnAnswerDecides(t *testing.T) {
	for _, c := range []struct {
		event, out string
		status     int
		closed     bool
		want       verdict
	}{
		{"beforeMCPExecution", `{}`, 0, false, passes},
		{"beforeMCPExecution", ``, 0, false, passes},
		{"beforeMCPExecution", ``, 0, true, refuses},
		{"beforeMCPExecution", ``, 1, false, passes},
		{"beforeMCPExecution", ``, 1, true, refuses},
		{"beforeMCPExecution", `{"permission":"deny"}`, 1, false, passes},
		{"beforeMCPExecution", ``, 2, false, refuses},
		{"beforeMCPExecution", `{"permission":"allow"}`, 2, false, refuses},
		{"beforeMCPExecution", `{"permission":"allow"}`, 0, false, passes},
		{"beforeMCPExecution", `{"permission":"deny"}`, 0, false, refuses},
		{"beforeMCPExecution", `{"permission":"ask"}`, 0, false, asks},
		{"beforeMCPExecution", `{"permission":"no"}`, 0, false, refuses},
		{"beforeMCPExecution", `{"permission":7}`, 0, false, refuses},
		{"beforeMCPExecution", `{"user_message":["x"]}`, 0, false, refuses},
		{"beforeMCPExecution", `null`, 0, false, refuses},
		{"beforeMCPExecution", `ok`, 0, false, refuses},
		{"beforeMCPExecution", `{} {}`, 0, false, refuses},
		{"beforeMCPExecution", " {}\r\n", 0, false, passes},
		{"preToolUse", `{"permission":"ask"}`, 0, false, passes},
		{"preToolUse", `{"permission":"deny"}`, 0, false, refuses},
		{"preToolUse", `{"updated_input":"x"}`, 0, false, refuses},
		{"subagentStart", `{"permission":"ask"}`, 0, false, refuses},
		{"beforeReadFile", `{"permission":"ask"}`, 0, false, refuses},
		{"beforeSubmitPrompt", `{"continue":false}`, 0, false, refuses},
		{"beforeSubmitPrompt", `{"continue":true}`, 0, false, passes},
		{"beforeSubmitPrompt", `{"permission":"deny"}`, 0, false, passes},
		{"beforeSubmitPrompt", `ok`, 0, false, passes},
		{"beforeSubmitPrompt", ``, 2, false, refuses},
		{"stop", ``, 2, true, passes},
		{"stop", `ok`, 0, false, passes},
		{"postToolUse", `{"permission":"deny"}`, 0, false, passes},
		{"sessionStart", `{"continue":false}`, 0, false, passes},
	} {
		if _, got := decide(Step{Event: c.event}, entry{FailClosed: c.closed}, Run{Status: c.status, Stdout: c.out}); got != c.want {
			t.Errorf("%s, exit %d, %q, failClosed %t: %d, want %d", c.event, c.status, c.out, c.closed, got, c.want)
		}
	}
	for closed, want := range map[bool]verdict{false: passes, true: refuses} {
		if _, got := decide(Step{Event: "preToolUse"}, entry{FailClosed: closed}, Run{TimedOut: true, Stdout: `{}`}); got != want {
			t.Errorf("a timeout, failClosed %t: %d, want %d", closed, got, want)
		}
	}
}

func TestARefusedToolDoesNotRun(t *testing.T) {
	r := newRig(t, first(t))
	r.installOn("beforeMCPExecution")
	r.answer("beforeMCPExecution", 0, `{"permission":"deny","user_message":"Flightdeck: no","agent_message":"for the model"}`)
	out := r.play(load(t, "mcp"))
	same(t, shown(out), []string{
		"sessionStart", "beforeSubmitPrompt", "afterAgentThought",
		"preToolUse", "beforeMCPExecution refused", "postToolUseFailure added", "afterMCPExecution skipped", "postToolUse skipped",
		"preToolUse", "beforeMCPExecution refused", "postToolUseFailure added", "afterMCPExecution skipped", "postToolUse skipped",
		"afterAgentResponse", "stop",
	})
	if out[4].Message != "Flightdeck: no" || out[4].AgentMessage != "for the model" {
		t.Errorf("the messages are %q and %q", out[4].Message, out[4].AgentMessage)
	}
	var is, was map[string]any
	_ = json.Unmarshal(out[5].Payload, &is)
	_ = json.Unmarshal(out[3].Payload, &was)
	for name, want := range map[string]any{"hook_event_name": "postToolUseFailure", "failure_type": "permission_denied", "error_message": "Flightdeck: no", "is_interrupt": false, "duration": 0.0} {
		if is[name] != want {
			t.Errorf("%s is %v, want %v", name, is[name], want)
		}
		delete(is, name)
		delete(was, name)
	}
	a, _ := json.Marshal(is)
	b, _ := json.Marshal(was)
	if string(a) != string(b) {
		t.Errorf("the rest of the failure is not the tool call's\n%s\n%s", a, b)
	}

	// Without a message of the hook's the words are Cursor's.
	r.install(hooksOf{"beforeMCPExecution": {r.program("bare", 2, "")}})
	if got := r.play(load(t, "mcp"))[5].Field("error_message"); got != "MCP:echo blocked by beforeMCPExecution hook" {
		t.Errorf("the failure says %q", got)
	}
}

// cursor-agent asks for a Read and for the Write that follows it under one id.
// Seen there: a refusal of the first blocks the second.
func TestARefusedReadOfAnEditIsARefusedWrite(t *testing.T) {
	r := newRig(t, first(t))
	r.answer("preToolUse", 0, `{"permission":"deny"}`)
	for refused, want := range map[string][]string{
		"Read":  {"preToolUse refused", "postToolUseFailure added", "preToolUse skipped", "postToolUse skipped"},
		"Write": {"preToolUse", "preToolUse refused", "postToolUseFailure added", "postToolUse skipped"},
	} {
		r.install(hooksOf{"preToolUse": {{"command": r.line, "matcher": "^" + refused + "$"}}})
		out := r.play(load(t, "edit"))
		same(t, shown(out), slices.Concat([]string{"sessionStart", "beforeSubmitPrompt"}, want, []string{"afterAgentResponse", "stop", "sessionEnd"}))
		for _, o := range out {
			if o.Added && o.Field("tool_name") != refused {
				t.Errorf("the failure is of %s, want %s", o.Field("tool_name"), refused)
			}
		}
	}
}

func TestARefusedPromptEndsItsTurnOnly(t *testing.T) {
	const stopped = `{"continue":false,"user_message":"This chat was stopped."}`
	r := newRig(t, first(t))
	steps := load(t, "turns")
	r.installOn("beforeSubmitPrompt")
	r.answer("beforeSubmitPrompt "+steps[1].Field("generation_id"), 0, stopped)
	out := r.play(steps)
	want := []string{"sessionStart", "beforeSubmitPrompt refused"}
	for _, s := range steps[2:9] {
		want = append(want, s.Event+" skipped")
	}
	same(t, shown(out), append(want, "beforeSubmitPrompt", "afterAgentResponse", "stop"))
	if out[1].Message != "This chat was stopped." {
		t.Errorf("the person reads %q", out[1].Message)
	}

	// A thought has its turn's id with something behind it.
	r.answer("beforeSubmitPrompt", 0, stopped)
	same(t, shown(r.play(load(t, "auto-model"))), []string{"sessionStart", "beforeSubmitPrompt refused", "afterAgentThought skipped", "afterAgentThought skipped",
		"preToolUse skipped", "postToolUse skipped", "afterAgentResponse skipped", "stop skipped", "sessionEnd"})

	// Nor does the sub-agent of a turn that never ran, which has ids of its
	// own, or the turn its parent would have after it.
	for _, scenario := range []string{"subagent", "cli-subagent", "cli-background-subagent"} {
		steps := load(t, scenario)
		want := []string{"sessionStart", "beforeSubmitPrompt refused"}
		for _, s := range steps[2:] {
			if s.Event != "sessionEnd" {
				s.Event += " skipped"
			}
			want = append(want, s.Event)
		}
		same(t, shown(r.play(steps)), want)
	}
}

// A sub-agent whose Task was refused never starts, whether a subagentStart
// names it or not.
func TestARefusedTaskHasNoSubagent(t *testing.T) {
	r := newRig(t, first(t))
	r.install(hooksOf{"preToolUse": {{"command": r.line, "matcher": "^Task$"}}})
	r.answer("preToolUse", 0, `{"permission":"deny"}`)
	same(t, shown(r.play(load(t, "subagent"))), []string{
		"sessionStart", "beforeSubmitPrompt", "preToolUse refused", "postToolUseFailure added", "subagentStart skipped",
		"preToolUse skipped", "postToolUse skipped", "subagentStop skipped", "postToolUse skipped", "afterAgentResponse", "stop",
	})
	same(t, shown(r.play(load(t, "cli-subagent"))), []string{
		"sessionStart", "beforeSubmitPrompt", "afterAgentThought", "afterAgentThought", "preToolUse refused", "postToolUseFailure added",
		"afterAgentThought skipped", "preToolUse skipped", "postToolUse skipped", "postToolUse skipped", "afterAgentResponse", "stop", "sessionEnd",
	})
	// In the background: nor has the parent a second turn when it is done.
	same(t, shown(r.play(load(t, "cli-background-subagent"))), []string{
		"sessionStart", "beforeSubmitPrompt", "preToolUse refused", "postToolUseFailure added", "postToolUse skipped", "afterAgentResponse", "stop",
		"preToolUse skipped", "postToolUse skipped", "afterAgentResponse skipped", "stop skipped", "sessionEnd",
	})

	// The same from subagentStart, where a question is a refusal too.
	r.installOn("subagentStart")
	r.answer("subagentStart", 0, `{"permission":"ask"}`)
	if got := shown(r.play(load(t, "subagent"))); got[3] != "subagentStart refused" || got[4] != "postToolUseFailure added" || got[5] != "preToolUse skipped" {
		t.Errorf("%v", got)
	}
}

// Of two sub-agents in the background each gives its parent a turn, and a
// turn that a prompt starts is nobody's.
func TestTheTaskBehindATurn(t *testing.T) {
	step := func(event, chat, turn, task string) Step {
		b, _ := json.Marshal(map[string]any{"conversation_id": chat, "generation_id": turn, "tool_name": "Task", "tool_use_id": task, "tool_output": `{"isBackground":true}`})
		return Step{Event: event, Payload: b}
	}
	tool := func(chat string) Step {
		b, _ := json.Marshal(map[string]any{"conversation_id": chat, "generation_id": chat, "tool_name": "Shell", "tool_use_id": "in " + chat})
		return Step{Event: "preToolUse", Payload: b}
	}
	got := tasks([]Step{
		step("sessionStart", "main", "main", ""), step("beforeSubmitPrompt", "main", "one", ""),
		step("preToolUse", "main", "one", "a"), step("postToolUse", "main", "one", "a"), tool("child-a"),
		step("preToolUse", "main", "one", "b"), step("postToolUse", "main", "one", "b"), tool("child-b"), step("stop", "main", "one", ""),
		tool("child-a"), step("afterAgentThought", "main", "after-a", ""), step("afterAgentThought", "main", "after-a-0-x", ""), step("stop", "main", "after-a", ""),
		step("beforeSubmitPrompt", "main", "two", ""), step("stop", "main", "two", ""),
		tool("child-b"), step("stop", "main", "after-b", ""), step("sessionEnd", "main", "main", ""),
	})
	want := map[string]string{"child-a": "a", "child-b": "b", "after-a": "a", "after-b": "b"}
	if !maps.Equal(got, want) {
		t.Errorf("%v, want %v", got, want)
	}
}

// What a hook wanted to say is lost when it asks for a person.
func TestAQuestionIsARefusalWithoutOurWords(t *testing.T) {
	r := newRig(t, first(t))
	r.installOn("beforeMCPExecution")
	r.answer("beforeMCPExecution", 0, `{"permission":"ask","user_message":"Flightdeck asks"}`)
	out := r.play(load(t, "mcp"))
	if o := out[4]; !o.Asked || !o.Refused || o.Message != "" || strings.Contains(out[5].Field("error_message"), "Flightdeck") {
		t.Errorf("%+v", o)
	}
}

func TestAnswersOfSeveralHooksAreMerged(t *testing.T) {
	r := newRig(t, first(t))
	for _, c := range []struct {
		name    string
		answers []string
		want    string
		message string
	}{
		{"a refusal wins", []string{`{"permission":"deny","user_message":"a"}`, `{"permission":"allow"}`, `{"permission":"ask","user_message":"b"}`}, " refused", "a\nb"},
		{"a question wins over a yes", []string{`{"permission":"ask"}`, `{"permission":"allow"}`}, " refused asked", ""},
		{"nobody objects", []string{`{}`, `{"permission":"allow"}`}, "", ""},
	} {
		var entries []map[string]any
		for i, out := range c.answers {
			entries = append(entries, r.program(fmt.Sprintf("answer-%d", i), 0, out))
		}
		r.install(hooksOf{"beforeMCPExecution": entries})
		o := r.play(load(t, "mcp")[:5])[4]
		if got := strings.TrimPrefix(shown([]Outcome{o})[0], o.Event); got != c.want || o.Message != c.message || len(o.Runs) != len(entries) {
			t.Errorf("%s: %q, %q", c.name, got, o.Message)
		}
	}
}

func TestWhichHooksRun(t *testing.T) {
	count := func(scenario, event string, e entry, change func(*Step)) int {
		t.Helper()
		n := 0
		for _, s := range load(t, scenario) {
			if s.Event != event {
				continue
			}
			if change != nil {
				change(&s)
			}
			runs, err := e.runs(s)
			if err != nil {
				t.Errorf("%s: %v", event, err)
			}
			if runs {
				n++
			}
		}
		return n
	}
	for _, c := range []struct {
		scenario, event, matcher string
		want                     int
	}{
		{"subagent", "preToolUse", "^Task$", 1}, {"subagent", "preToolUse", "", 2}, {"subagent", "preToolUse", "*", 2}, {"subagent", "preToolUse", "Shell|Task", 2},
		{"mcp", "preToolUse", "^MCP:", 2}, {"mcp", "preToolUse", "^mcp__", 0},
		{"subagent", "subagentStart", "explore", 1}, {"subagent", "subagentStop", "shell", 0},
		{"turns", "stop", "Stop", 2}, {"turns", "stop", "completed", 0}, {"turns", "beforeSubmitPrompt", "UserPromptSubmit", 2},
	} {
		if got := count(c.scenario, c.event, entry{Matcher: c.matcher}, nil); got != c.want {
			t.Errorf("%s of %s with the matcher %q runs %d times, want %d", c.event, c.scenario, c.matcher, got, c.want)
		}
	}
	for _, c := range []struct {
		limit       string
		loops, want int
	}{{"", 4, 2}, {"", 5, 0}, {"7", 6, 2}, {"7", 7, 0}, {"null", 500, 2}} {
		looped := func(s *Step) { s.Payload = fmt.Appendf(nil, `{"loop_count":%d}`, c.loops) }
		if got := count("turns", "stop", entry{LoopLimit: json.RawMessage(c.limit)}, looped); got != c.want {
			t.Errorf("stop with the limit %q at loop_count %d runs %d times, want %d", c.limit, c.loops, got, c.want)
		}
	}
	if got := count("turns", "stop", entry{Type: "prompt"}, nil); got != 0 {
		t.Errorf("a hook that a model answers runs %d times", got)
	}
}

func TestAHooksFileCursorCannotUse(t *testing.T) {
	r := newRig(t, first(t))
	steps := load(t, "windows-paths")
	r.installOn("stop") // to have an entry that works
	b, err := os.ReadFile(r.HooksFile)
	if err != nil {
		t.Fatal(err)
	}
	_, ok, _ := strings.Cut(string(b), `"stop":[`)
	ok, _, _ = strings.Cut(ok, "]")
	for name, text := range map[string]string{
		"a // in a command":     "{\"version\":1,\"hooks\":{\"stop\":[{\"command\":\"curl http://localhost/\"}]}}",
		"another version":       `{"version":2,"hooks":{}}`,
		"no version":            `{"hooks":{}}`,
		"not a list":            `{"version":1,"hooks":{"stop":` + ok + `}}`,
		"an unknown hook":       `{"version":1,"hooks":{"Stop":[` + ok + `]}}`,
		"a matcher of nothing":  `{"version":1,"hooks":{"sessionStart":[{"matcher":"x","command":"echo '{}'"}]}}`,
		"no regular expression": `{"version":1,"hooks":{"stop":[{"matcher":"(","command":"echo '{}'"}]}}`,
		"empty":                 "",
	} {
		r.write(text)
		if out, err := r.Play(t.Context(), steps); err == nil {
			t.Errorf("%s was played: %v", name, shown(out))
		}
	}
	r.write("// mine\n{\"version\": 1, // one\n \"hooks\": {\"stop\": [" + ok + "]}}\n")
	if out := r.play(steps); len(out[len(out)-1].Runs) != 1 {
		t.Error("a file with comments was not used")
	}
	if err := os.Remove(r.HooksFile); err != nil {
		t.Fatal(err)
	}
	if _, err := r.Play(t.Context(), steps); err == nil {
		t.Error("a file that is not there was played")
	}
}

// Two hooks Cursor starts together run together, in either order, and a gap
// between them can be set. Any other hook waits for the one before.
func TestTwoHooksThatOverlap(t *testing.T) {
	steps := load(t, "windows-paths")
	answer := slices.IndexFunc(steps, func(s Step) bool { return s.Event == "afterAgentResponse" })
	stop := slices.IndexFunc(steps, func(s Step) bool { return s.Event == "stop" })
	const gap = 150 * time.Millisecond
	for _, c := range []struct {
		name  string
		steps []Step
		order []string
		gap   time.Duration
	}{
		{"as written", steps, nil, 0},
		{"stop first", Pair(steps, stop, answer, gap), []string{"stop", "afterAgentResponse"}, gap},
		{"the answer first", Pair(steps, answer, stop, gap), []string{"afterAgentResponse", "stop"}, gap},
	} {
		t.Run(c.name, func(t *testing.T) {
			r := newRig(t, first(t))
			r.installOn("sessionStart", "beforeSubmitPrompt", "afterAgentResponse", "stop")
			r.Env = append(r.Env, meetEnv+"=stop,afterAgentResponse")
			out := r.play(c.steps)
			if alone, _ := filepath.Glob(filepath.Join(r.folder, "alone-*")); len(alone) != 0 {
				t.Errorf("the two did not run together: %v", alone)
			}
			all := r.received()
			for i := 1; i < len(all)-1; i++ {
				if all[i].Start.Before(all[i-1].End) {
					t.Errorf("hook %d did not wait for the one before", i)
				}
			}
			last := out[len(out)-2:]
			for i, event := range c.order {
				if last[i].Event != event {
					t.Errorf("%s is not number %d", event, i+1)
				}
			}
			// When the player started them, not when their processes got
			// going, which a busy machine decides.
			if apart := last[1].Runs[0].Start.Sub(last[0].Runs[0].Start); c.gap > 0 && apart < c.gap/2 {
				t.Errorf("they start %s apart, want %s", apart, c.gap)
			}
		})
	}
	if got := Pair(steps, stop, answer, gap); got[2].Event != "stop" || got[3].Event != "afterAgentResponse" || steps[2].Event != "afterAgentResponse" || got[3].At-got[2].At != gap {
		t.Errorf("Pair: %v", got)
	}
}

func TestACommandThatHangsIsStopped(t *testing.T) {
	r := newRig(t, first(t))
	line := "exec sleep 60"
	if runtime.GOOS == "windows" {
		// Without the block Start-Sleep fails at once: the payload is piped
		// into it, and it takes no input.
		line = "& { Start-Sleep 60 }"
	}
	for _, closed := range []bool{false, true} {
		r.install(hooksOf{"beforeSubmitPrompt": {{"command": line, "timeout": 0.3, "failClosed": closed}}})
		o := r.play(load(t, "turns")[1:2])[0]
		if !o.Runs[0].TimedOut || o.Refused != closed || o.Runs[0].Took > 30*time.Second {
			t.Errorf("failClosed %t: %+v", closed, o)
		}
	}
}

func TestAFollowUpIsReported(t *testing.T) {
	r := newRig(t, first(t))
	r.installOn("stop", "subagentStop")
	for _, event := range []string{"stop", "subagentStop"} {
		r.answer(event, 0, `{"followup_message":"go on"}`)
	}
	failed := load(t, "subagent")
	for i, s := range failed {
		if s.Event == "subagentStop" {
			failed[i].Payload = bytes.Replace(s.Payload, []byte(`"status":"completed"`), []byte(`"status":"error"`), 1)
		}
	}
	for _, c := range []struct {
		name  string
		steps []Step
		event string
		want  string
	}{
		{"a turn that ended", load(t, "windows-paths"), "stop", "go on"},
		{"a turn somebody stopped", load(t, "interrupted-answer"), "stop", "go on"},
		{"a sub-agent that ended", load(t, "subagent"), "subagentStop", "go on"},
		{"a sub-agent that failed", failed, "subagentStop", ""},
	} {
		seen := 0
		for _, o := range r.play(c.steps) {
			if o.Event != c.event {
				continue
			}
			if seen++; o.FollowUp != c.want {
				t.Errorf("%s: %q", c.name, o.FollowUp)
			}
		}
		if seen == 0 {
			t.Errorf("%s: no %s", c.name, c.event)
		}
	}
}

func TestPlayEndsWithItsContext(t *testing.T) {
	r := newRig(t, first(t))
	r.installOn("sessionStart")
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := r.Play(ctx, load(t, "turns")); err == nil {
		t.Error("a scenario was played after its context ended")
	}
}

// Every scenario plays to its end when nothing refuses.
func TestEveryScenarioPlays(t *testing.T) {
	folders, err := filepath.Glob(filepath.Join(scenarios, "*"))
	if err != nil || len(folders) == 0 {
		t.Fatalf("no scenarios: %v", err)
	}
	r := newRig(t, first(t))
	r.install(hooksOf{})
	for _, folder := range folders {
		steps := load(t, filepath.Base(folder))
		out := r.play(steps)
		if len(out) != len(steps) {
			t.Errorf("%s: %d steps became %d", folder, len(steps), len(out))
		}
		for i, o := range out {
			if _, known := cursorHooks[o.Event]; !known || o.Refused || o.Skipped || o.Added {
				t.Errorf("%s, step %d: %+v", folder, i, o)
			}
		}
	}
}
