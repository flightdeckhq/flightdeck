package agenthook

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
)

// childEnv makes this test binary run one hook as the flightdeck binary
// does, with a handler that behaves as the value says.
const childEnv = "AGENTHOOK_TEST_CHILD"

const (
	childHangs   = "hangs"
	childPanics  = "panics"
	childAnswers = "answers"
	childCounts  = "counts"  // adds one to a session's count, countTimes times
	childPosts   = "posts"   // a gate that posts one event
	childReports = "reports" // the same in a hook that can only report
	childGates   = "gates"
)

const countTimes = 40

// childLimit is the limit of a child's hooks, long enough for a slow
// runner to reach the handler.
const childLimit = 1500 * time.Millisecond

func TestMain(m *testing.M) {
	mode := os.Getenv(childEnv)
	if mode == "" {
		os.Exit(m.Run())
	}
	agent := Agent{ID: "codex", NoDecision: "{}", Limit: func(string) time.Duration { return childLimit }}
	agent.Handle = func(ctx context.Context, r *Run) []byte {
		switch mode {
		case childHangs:
			select {}
		case childPanics:
			panic("handler")
		case childCounts:
			for range countTimes {
				var n int
				if err := r.Update(ctx, "s", &n, func() { n++ }); err != nil {
					return []byte(err.Error())
				}
			}
		case childPosts, childReports:
			// The process id alone can be the name of an event the test itself
			// posted, "8" for example: Windows gives low ids out again.
			_, _ = r.Post(ctx, tool("s", fmt.Sprintf("child %d", os.Getpid())))
		case childGates:
			return childGate(ctx, r)
		}
		log.Print("a library's log line")
		return []byte(`{"decision":"none"}`)
	}
	agent.Words = childWords
	agent.Reports = func(string) bool { return mode == childReports }
	if mode == childCounts || mode == childGates || mode == childReports {
		agent.Limit = func(string) time.Duration { return time.Minute }
	}
	Main(os.Args[1:], IO{Agents: []Agent{agent}, Getenv: os.Getenv, Stdin: os.Stdin, Stdout: os.Stdout, Exit: os.Exit})
	os.Exit(0)
}

// hookTest is one agent's saved file in a folder of the test's own.
type hookTest struct {
	*testing.T
	place agentfiles.Place
	file  agentfiles.File
}

func newHookTest(t *testing.T, server string) *hookTest {
	t.Helper()
	place, err := agentfiles.Of(filepath.Join(t.TempDir(), "agents", "codex.json"))
	if err != nil {
		t.Fatal(err)
	}
	h := &hookTest{t, place, agentfiles.File{
		Server: server, Token: "ftd_saved", User: "ana", Hostname: "ana-laptop", Flavor: "codex",
		CapturePrompts: true, CaptureToolInputs: true, Enforcement: true,
	}}
	h.save()
	return h
}

func (h *hookTest) save() {
	h.Helper()
	if err := h.place.Save(h.file); err != nil {
		h.Fatal(err)
	}
}

// hook runs one hook in this process and returns its output.
func (h *hookTest) hook(handle func(ctx context.Context, r *Run) []byte) string {
	h.Helper()
	// A limit no slow runner reaches: the tests of the limits set their own.
	limit := func(string) time.Duration { return time.Minute }
	reports := func(string) bool { return true }
	return h.main(Agent{ID: "codex", Limit: limit, Reports: reports, Handle: handle}, `{}`, "codex", ConfigFlag, h.place.File)
}

// gate runs one hook that somebody waits for, which posts the events, and
// returns how long it took.
func (h *hookTest) gate(events ...Event) time.Duration {
	h.Helper()
	start := time.Now()
	h.main(Agent{
		ID:    "codex",
		Limit: func(string) time.Duration { return time.Minute },
		Handle: func(ctx context.Context, r *Run) []byte {
			for _, e := range events {
				if _, err := r.Post(ctx, e); err != nil {
					h.Error(err)
				}
			}
			return nil
		},
	}, `{}`, "codex", ConfigFlag, h.place.File)
	return time.Since(start)
}

func (h *hookTest) main(agent Agent, stdin string, args ...string) string {
	h.Helper()
	var out bytes.Buffer
	Main(args, IO{
		Agents: []Agent{agent}, Version: "v9.9.9", Getenv: os.Getenv, Stdin: strings.NewReader(stdin), Stdout: &out,
		Exit: func(int) { h.Error("the hook ran into its limit") },
	})
	return out.String()
}

// path is a file in the agent's state folder.
func (h *hookTest) path(name ...string) string {
	return filepath.Join(append([]string{h.place.State}, name...)...)
}

func (h *hookTest) names(dir string) []string {
	h.Helper()
	entries, err := os.ReadDir(h.path(dir))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		h.Fatal(err)
	}
	var names []string
	for _, e := range entries {
		names = append(names, e.Name())
	}
	return names
}

// child runs a hook in a process of its own.
func (h *hookTest) child(mode string) *exec.Cmd {
	h.Helper()
	self, err := os.Executable()
	if err != nil {
		h.Fatal(err)
	}
	cmd := exec.Command(self, "codex", ConfigFlag, h.place.File)
	cmd.Env = append(os.Environ(), childEnv+"="+mode)
	cmd.Stdin = strings.NewReader(`{}`)
	return cmd
}

// A hook that cannot do its work prints the agent's "no decision", and
// nothing else, and its handler never runs.
func TestNothingUsableIsNoDecision(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	agents := filepath.Dir(h.place.File)
	write := func(name, content string) string {
		path := filepath.Join(agents, name)
		if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		return path
	}
	good := h.place.File
	for name, args := range map[string][]string{
		"no config":            {"codex"},
		"config without value": {"codex", ConfigFlag},
		"a relative config":    {"codex", ConfigFlag, "agents/codex.json"},
		"a file elsewhere":     {"codex", ConfigFlag, filepath.Join(t.TempDir(), "codex.json")},
		"a missing file":       {"codex", ConfigFlag, filepath.Join(agents, "gone.json")},
		"a newer file":         {"codex", ConfigFlag, write("newer.json", `{"version":2,"server":"http://127.0.0.1:9"}`)},
		"no JSON":              {"codex", ConfigFlag, write("bad.json", `{`)},
		"no server":            {"codex", ConfigFlag, write("empty.json", `{"version":1}`)},
		"an unknown flag":      {"codex", "--verbose", ConfigFlag, good},
		"a word too many":      {"codex", "Stop", "now", ConfigFlag, good},
	} {
		t.Run(name, func(t *testing.T) {
			agent := Agent{ID: "codex", NoDecision: "{}", Handle: func(context.Context, *Run) []byte {
				t.Error("the handler ran")
				return []byte("x")
			}}
			if got := h.main(agent, `{}`, args...); got != "{}" {
				t.Errorf("printed %q", got)
			}
		})
	}
	other := Agent{ID: "cursor", NoDecision: "{}"}
	for _, args := range [][]string{{"codex", ConfigFlag, good}, {}, {"--help"}} {
		if got := h.main(other, `{}`, args...); got != "" {
			t.Errorf("%q, an agent this binary does not know: printed %q", args, got)
		}
	}
	if got := h.hook(func(context.Context, *Run) []byte { panic("handler") }); got != "" {
		t.Errorf("a panic: printed %q", got)
	}
	agent := Agent{ID: "codex", NoDecision: "{}", Handle: func(context.Context, *Run) []byte { return nil }}
	if got := h.main(agent, `{}`, "codex", ConfigFlag, good); got != "{}" {
		t.Errorf("no decision of the handler: printed %q", got)
	}
}

func TestTheEventAndItsLimit(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	for _, tc := range []struct {
		args  []string
		event string
		limit time.Duration
	}{
		{[]string{"codex", ConfigFlag, h.place.File}, "PreToolUse", GateLimit},
		{[]string{"codex", "Stop", ConfigFlag, h.place.File}, "Stop", ReportLimit},
	} {
		start := time.Now()
		got := h.main(Agent{
			ID: "codex",
			Limit: func(event string) time.Duration {
				if event == "Stop" {
					return ReportLimit
				}
				return 0
			},
			Handle: func(ctx context.Context, r *Run) []byte {
				if r.Event != tc.event || !strings.Contains(string(r.Input), "PreToolUse") {
					t.Errorf("event %q, input %s; want %s", r.Event, r.Input, tc.event)
				}
				end, ok := ctx.Deadline()
				if left := end.Sub(start); !ok || left < tc.limit-endMargin || left > tc.limit-endMargin+time.Second {
					t.Errorf("%s: the context ends after %s, want %s before %s", tc.event, left, endMargin, tc.limit)
				}
				return []byte("ok")
			},
		}, `{"hook_event_name":"PreToolUse"}`, tc.args...)
		if got != "ok" {
			t.Errorf("printed %q", got)
		}
	}
	if GateLimit != 2500*time.Millisecond || ReportLimit != 5*time.Second || requestLimit != 1500*time.Millisecond || connectLimit != time.Second {
		t.Error("a limit is not the one ARCHITECTURE.md states")
	}
}

// The process: exit status 0, one answer or "no decision", nothing on
// stderr, in time.
func TestTheProcess(t *testing.T) {
	for mode, want := range map[string]string{childHangs: "{}", childPanics: "{}", childAnswers: `{"decision":"none"}`} {
		t.Run(mode, func(t *testing.T) {
			t.Parallel()
			cmd := newHookTest(t, "http://127.0.0.1:9").child(mode)
			var out, errOut strings.Builder
			cmd.Stdout, cmd.Stderr = &out, &errOut
			start := time.Now()
			if err := cmd.Run(); err != nil {
				t.Error(err)
			}
			if out.String() != want || errOut.Len() > 0 {
				t.Errorf("stdout %q, stderr %q; want %q", &out, &errOut, want)
			}
			if took := time.Since(start); mode == childHangs && took < childLimit {
				t.Errorf("the hung handler ended after %s, before its limit", took)
			}
		})
	}
	t.Run("its input never ends", func(t *testing.T) {
		t.Parallel()
		cmd := newHookTest(t, "http://127.0.0.1:9").child(childAnswers)
		cmd.Stdin = nil
		stdin, err := cmd.StdinPipe()
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = stdin.Close() }()
		if out, err := cmd.CombinedOutput(); err != nil || string(out) != "{}" {
			t.Errorf("%q, %v", out, err)
		}
	})
	t.Run("nobody reads its output", func(t *testing.T) {
		t.Parallel()
		cmd := newHookTest(t, "http://127.0.0.1:9").child(childAnswers)
		r, w, err := os.Pipe()
		if err != nil {
			t.Fatal(err)
		}
		cmd.Stdout = w
		_ = r.Close()
		if err := cmd.Run(); err != nil {
			t.Error(err)
		}
		_ = w.Close()
	})
}

// slowWriter blocks until it is released, as a pipe nobody reads does.
type slowWriter struct{ release chan struct{} }

func (w slowWriter) Write(p []byte) (int, error) { <-w.release; return len(p), nil }

// The limit ends the process also while an answer cannot be written.
func TestTheLimitDoesNotWaitForAReader(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	w := slowWriter{make(chan struct{})}
	status := make(chan int, 1)
	done := make(chan struct{})
	go func() {
		defer close(done)
		Main([]string{"codex", ConfigFlag, h.place.File}, IO{
			Agents: []Agent{{
				ID: "codex", Limit: func(string) time.Duration { return endMargin },
				Handle: func(context.Context, *Run) []byte { return []byte("answer") },
			}},
			Getenv: os.Getenv, Stdin: strings.NewReader(`{}`), Stdout: w,
			Exit: func(s int) { status <- s; close(w.release) },
		})
	}()
	if got := <-status; got != 0 {
		t.Errorf("exit status %d", got)
	}
	<-done
}

// Two hooks of one session at once: no change is lost.
func TestHooksThatRunTogetherShareOneFile(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	const hooks = 4
	var cmds []*exec.Cmd
	for range hooks {
		cmd := h.child(childCounts)
		cmd.Stdout = io.Discard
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
	h.hook(func(_ context.Context, r *Run) []byte {
		var n int
		if !r.Load("s", &n) || n != hooks*countTimes {
			t.Errorf("count = %d, want %d", n, hooks*countTimes)
		}
		return nil
	})
}

// A file that cannot be read for a moment is neither replaced by an empty
// one nor deleted.
func TestAFileThatCannotBeReadIsLeftAlone(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	h.hook(func(ctx context.Context, r *Run) []byte {
		n := 1
		if err := r.Update(ctx, "s", &n, func() {}); err != nil {
			t.Error(err)
		}
		return nil
	})
	path := h.path(sessionPath(sessionKey("s")))
	// A folder in its place fails to be read on every system.
	if err := os.Rename(path, path+".away"); err != nil {
		t.Fatal(err)
	}
	kept := owedName(1, time.Now())
	owedFile := h.path(owedDir, kept)
	for _, dir := range []string{path, owedFile} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	h.hook(func(ctx context.Context, r *Run) []byte {
		n := 7
		if err := r.Update(ctx, "s", &n, func() { t.Error("changed what could not be read") }); err == nil {
			t.Error("want an error")
		}
		if r.sendOne(ctx, kept) {
			t.Error("a kept event that could not be read counts as done")
		}
		return nil
	})
	if _, err := os.Stat(owedFile); err != nil {
		t.Error(err)
	}
}

func TestStateIsPrivate(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	h.hook(func(ctx context.Context, r *Run) []byte {
		n := 1
		if err := r.Update(ctx, "s", &n, func() {}); err != nil {
			t.Error(err)
		}
		if _, err := r.Post(ctx, Event{Type: "tool_call", Session: "s", Unique: "1"}); err != nil {
			t.Error(err)
		}
		if _, err := r.state.create(stopPath(sessionKey("s")), nil); err != nil {
			t.Error(err)
		}
		return nil
	})
	seen := 0
	err := filepath.WalkDir(h.place.State, func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		seen++
		info, err := d.Info()
		want := os.FileMode(0o600)
		if d.IsDir() {
			want = 0o700
		}
		if err == nil && runtime.GOOS != "windows" && info.Mode().Perm() != want {
			t.Errorf("%s has mode %04o, want %04o", path, info.Mode().Perm(), want)
		}
		return err
	})
	if err != nil || seen < 8 {
		t.Errorf("%d files and folders, %v", seen, err)
	}
}

// A stop is created once, stays until it is lifted, and Forget leaves it.
func TestAStop(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	stopped := func(id string) bool { return state{dir: h.place.State}.exists(stopPath(sessionKey(id))) }
	h.hook(func(ctx context.Context, r *Run) []byte {
		n := 1
		if err := r.Update(ctx, "s", &n, func() {}); err != nil {
			t.Error(err)
		}
		for i := range 2 {
			if first, err := r.state.create(stopPath(sessionKey("s")), nil); err != nil || first != (i == 0) {
				t.Errorf("stop %d: first = %v, %v", i, first, err)
			}
		}
		if err := errors.Join(r.Forget("s"), r.Forget("s")); err != nil {
			t.Error(err)
		}
		if r.Load("s", &n) || !stopped("s") || stopped("other") {
			t.Error("want the state gone and the stop kept")
		}
		if err := errors.Join(r.LiftStop(ctx, "s"), r.LiftStop(ctx, "s")); err != nil || stopped("s") {
			t.Errorf("the stop stayed: %v", err)
		}
		return nil
	})
}

func TestOldFilesAreDeletedOnceADay(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	nothing := func(context.Context, *Run) []byte { return nil }
	aged := map[string]time.Duration{
		h.path(sessionsDir, "old.json"):    keepFiles + day,
		h.path(sessionsDir, "crashed.tmp"): keepFiles + day,
		h.path(sessionsDir, "new.json"):    keepFiles - day,
		h.path(owedDir, "old.json"):        keepFiles + day,
		h.path(stopsDir, "old"):            keepStops + day,
		h.path(stopsDir, "kept"):           keepFiles + day,
		h.path("policy", "old.json"):       keepFiles + day, // an agent's own
		h.path(owedLock):                   keepFiles + day,
	}
	create := func() {
		for path, age := range aged {
			if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, []byte("{}"), 0o600); err != nil {
				t.Fatal(err)
			}
			when := time.Now().Add(-age)
			if err := os.Chtimes(path, when, when); err != nil {
				t.Fatal(err)
			}
		}
	}
	left := func() string {
		var names []string
		for _, dir := range []string{sessionsDir, owedDir, stopsDir, "policy"} {
			names = append(names, h.names(dir)...)
		}
		return strings.Join(names, " ")
	}
	create()
	h.hook(nothing)
	if got := left(); got != "new.json kept" {
		t.Errorf("left: %s", got)
	}
	if _, err := os.Stat(h.path(owedLock)); err != nil {
		t.Errorf("a lock was deleted: %v", err)
	}
	create()
	h.hook(nothing)
	if got := len(strings.Fields(left())); got != 7 {
		t.Errorf("a second time the same day: %s", left())
	}
	data, _ := json.Marshal(shared{Swept: time.Now().Add(-day - time.Minute)})
	if err := os.WriteFile(h.path(sharedFile), data, 0o600); err != nil {
		t.Fatal(err)
	}
	h.hook(nothing)
	if got := left(); got != "new.json kept" {
		t.Errorf("a day later: %s", got)
	}
}
