package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/flightdeckhq/flightdeck/internal/agenthook"
	"github.com/flightdeckhq/flightdeck/internal/connect/cursorpayload"
	"github.com/flightdeckhq/flightdeck/internal/connect/hookplayer"
)

const scenarios = "../../../../tests/fixtures/agents/cursor-docs-2026-12-26"

// TestMain runs the tests, or the recorder when a hook of theirs starts this
// test binary.
func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == agenthook.Subcommand {
		os.Exit(run(os.Args[1:], noted(os.Stdin), os.Stdout, os.Stderr))
	}
	os.Exit(m.Run())
}

// headsEnv names a folder, away from the ones a test looks through, that gets
// the first bytes of each hook's input in hex, for the message of a test that
// failed. No text of a payload is in so few.
const headsEnv = "RECORDER_TEST_HEADS"

const headSize = 16

func noted(in io.Reader) io.Reader {
	folder := os.Getenv(headsEnv)
	if folder == "" {
		return in
	}
	head := make([]byte, headSize)
	n, _ := io.ReadFull(in, head)
	if f, err := os.CreateTemp(folder, "head-*"); err == nil {
		_, _ = fmt.Fprintf(f, "% x\n", head[:n])
		_ = f.Close()
	}
	return io.MultiReader(bytes.NewReader(head[:n]), in)
}

// started is a folder the recorder made, with what it printed. Its path holds
// words of the input the tests send: a person's name and any other word can
// be in a path, and macOS keeps temporary folders under /private.
func started(t *testing.T) (folder, printed string) {
	t.Helper()
	folder = filepath.Join(t.TempDir(), "Ana's private recording")
	var out, errOut strings.Builder
	if status := run([]string{folder}, nil, &out, &errOut); status != 0 {
		t.Fatalf("exit %d: %s", status, errOut.String())
	}
	return folder, out.String()
}

func recorded(t *testing.T, folder string) []cursorpayload.Hook {
	t.Helper()
	hooks, err := cursorpayload.Read(filepath.Join(folder, "recording", cursorpayload.File))
	if err != nil {
		t.Fatal(err)
	}
	return hooks
}

// contents is what each file under a folder holds, by its path there.
func contents(t *testing.T, folder string) map[string]string {
	t.Helper()
	all := map[string]string{}
	err := filepath.WalkDir(folder, func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		b, err := os.ReadFile(path)
		if err == nil {
			path, err = filepath.Rel(folder, path)
		}
		all[filepath.ToSlash(path)] = string(b)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	return all
}

// planted are words of the input the tests send, and of the paths they use.
var planted = []string{"Ana", "private", "corp.example", "chat.jsonl"}

// onlyRecorded fails the test when the hooks since before left anything but
// the recording in the recorder's folder, or a planted word in the recording.
// The files the recorder set up name the folder, whose path can hold any
// word, so they are held to what they were and not to the words.
func onlyRecorded(t *testing.T, folder string, before map[string]string) {
	t.Helper()
	now := contents(t, folder)
	const recording = recordingDir + "/" + cursorpayload.File
	for _, word := range planted {
		if i := strings.Index(now[recording], word); i >= 0 {
			line := now[recording][strings.LastIndex(now[recording][:i], "\n")+1:]
			line, _, _ = strings.Cut(line, "\n")
			t.Errorf("%q is on the disk, in %s of %s: %s", word, recording, folder, line)
		}
	}
	delete(now, recording)
	if !maps.Equal(now, before) {
		t.Errorf("a hook changed what the recorder set up in %s:\n%q\nwas\n%q", folder, now, before)
	}
}

func decoded(t *testing.T, b []byte) map[string]any {
	t.Helper()
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		t.Fatal(err)
	}
	return m
}

// secret is put before every text of a payload that stands for what a
// person, a model or a tool said.
const secret = "Ana's private words: "

// oneOfEach is a hook of each kind the scenarios have.
func oneOfEach(t *testing.T) []hookplayer.Step {
	t.Helper()
	folders, _ := filepath.Glob(filepath.Join(scenarios, "*"))
	var steps []hookplayer.Step
	seen := map[string]bool{}
	for _, folder := range folders {
		all, err := hookplayer.CursorSteps(folder)
		if err != nil {
			t.Fatal(err)
		}
		for _, s := range all {
			if !seen[s.Event] {
				seen[s.Event], s.Overlaps = true, false
				steps = append(steps, s)
			}
		}
	}
	if len(steps) != len(cursorpayload.Events()) {
		t.Fatalf("the scenarios have %d kinds of hooks of %d", len(steps), len(cursorpayload.Events()))
	}
	return steps
}

// The recorder as Cursor runs it: the hooks.json it wrote, played in every
// way a payload is passed. It records every hook, refuses none, and none of
// the texts reaches the disk, whatever words the paths and the person's name
// have in common with them.
func TestARecordingIsReducedBeforeItIsWritten(t *testing.T) {
	transports, err := hookplayer.CursorTransports()
	if err != nil {
		t.Fatal(err)
	}
	for _, tr := range transports {
		t.Run(tr.Name, func(t *testing.T) {
			t.Parallel()
			folder, _ := started(t)
			before := contents(t, folder)
			workspace := filepath.Join(folder, "workspace")
			if real, err := filepath.EvalSymlinks(workspace); err == nil {
				workspace = real
			}
			var sent []map[string]any
			steps := oneOfEach(t)
			for i := range steps {
				p := decoded(t, steps[i].Payload)
				p["workspace_roots"], p["user_email"] = []any{workspace}, "ana@corp.example"
				p["transcript_path"] = "/home/Ana/.cursor/chat.jsonl"
				if p["cwd"] != nil {
					p["cwd"] = filepath.Join(workspace, "Ana's private notes")
				}
				for _, name := range []string{"text", "agent_message", "error_message", "task", "description", "summary"} {
					if s, ok := p[name].(string); ok {
						p[name] = secret + s
					}
				}
				for _, name := range []string{"tool_input", "tool_output", "result_json"} {
					if p[name] != nil {
						p[name] = map[string]any{"content": secret, "count": 3}
					}
				}
				p["new_in_this_version"] = secret
				steps[i].Payload, _ = json.Marshal(p)
				sent = append(sent, p)
			}
			// The recorder's temporary and home folder is one of its own here,
			// where anything it leaves is found.
			temp, heads := filepath.Join(t.TempDir(), "Ana's private folder"), t.TempDir()
			if err := os.Mkdir(temp, 0o700); err != nil {
				t.Fatal(err)
			}
			env := append(os.Environ(), "TMPDIR="+temp, "TMP="+temp, "TEMP="+temp, "HOME="+temp, "USER=Ana", headsEnv+"="+heads)
			t.Cleanup(func() {
				if t.Failed() {
					t.Logf("%s\nthe folder is %s\neach hook's input began with\n%s", tr.About(), folder, strings.Join(slices.Sorted(maps.Values(contents(t, heads))), ""))
				}
			})
			outcomes, err := (hookplayer.Cursor{HooksFile: filepath.Join(workspace, ".cursor", "hooks.json"), Transport: tr, Env: env}).Play(t.Context(), steps)
			if err != nil {
				t.Fatal(err)
			}
			for _, o := range outcomes {
				if len(o.Runs) != 1 || o.Refused || o.Skipped || o.Message != "" || strings.TrimSpace(o.Runs[0].Stdout) != "{}" {
					t.Errorf("%s: %+v", o.Event, o)
				}
			}
			onlyRecorded(t, folder, before)
			for file, text := range contents(t, temp) {
				if strings.Contains(text, secret) || strings.Contains(text, "corp.example") {
					t.Errorf("a hook left its input in %s", file)
				}
			}
			hooks := recorded(t, folder)
			var got, want []string
			key := func(p map[string]any) string {
				prompt, _ := p["prompt"].(string)
				return fmt.Sprint(p["hook_event_name"], p["conversation_id"], p["generation_id"], p["status"], p["tool_use_id"], p["input_tokens"], prompt)
			}
			for _, p := range sent {
				want = append(want, key(p))
			}
			for _, h := range hooks {
				if h.Problem != "" {
					t.Errorf("a hook has no payload: %s", h.Problem)
					continue
				}
				p := decoded(t, h.Payload)
				got = append(got, key(p))
				if !reflect.DeepEqual(p["workspace_roots"], []any{root(workspace)}) || p["user_email"] != "user@example.com" ||
					p["new_in_this_version"] != "[not listed: 20 characters]" || h.T == 0 || h.Mark != (tr.Marks > 0) {
					t.Errorf("recorded: %+v", p)
				}
			}
			slices.Sort(got)
			slices.Sort(want)
			if !slices.Equal(got, want) {
				t.Errorf("recorded %d hooks of %d:\n%s", len(got), len(want), strings.Join(got, "\n"))
			}
		})
	}
}

// root is the stand-in a recording has for its workspace here.
func root(workspace string) string {
	if strings.HasPrefix(workspace, "/") {
		return "/home/user/project"
	}
	return "c:/project"
}

func TestWhatTheRecorderSetsUp(t *testing.T) {
	folder, printed := started(t)
	for _, p := range cursorpayload.Prompts {
		if !strings.Contains(printed, p.Text) {
			t.Errorf("it does not ask for %q", p.Text)
		}
	}
	var file struct {
		Version int
		Hooks   map[string][]map[string]any
	}
	b, err := os.ReadFile(filepath.Join(folder, "workspace", ".cursor", "hooks.json"))
	if err == nil {
		err = json.Unmarshal(b, &file)
	}
	if err != nil || file.Version != 1 || len(file.Hooks) != len(cursorpayload.Events()) {
		t.Fatalf("hooks.json: %v, version %d, %d hooks", err, file.Version, len(file.Hooks))
	}
	for event, entries := range file.Hooks {
		limit, set := entries[0]["loop_limit"]
		if loops := event == "stop" || event == "subagentStop"; len(entries) != 1 || set != loops || limit != nil || entries[0]["failClosed"] != nil {
			t.Errorf("%s: %v", event, entries)
		}
	}
	// What a person hands over names neither them nor their machine.
	if left, err := os.ReadDir(filepath.Join(folder, "recording")); err != nil || len(left) != 0 {
		t.Errorf("recording/ holds %v, %v", left, err)
	}
	// It never writes into a folder that holds something.
	var out, errOut strings.Builder
	if status := run([]string{folder}, nil, &out, &errOut); status != 1 || !strings.Contains(errOut.String(), "is not empty") {
		t.Errorf("a second start: exit %d, %q", status, errOut.String())
	}
	for _, args := range [][]string{nil, {"--help"}, {"a", "b"}} {
		if status := run(args, nil, &out, &errOut); status != 2 {
			t.Errorf("%q: exit %d", args, status)
		}
	}
}

// On Windows a hook cannot run a program whose name has no .exe, and nothing
// would say so: the recording would only stay empty.
func TestTheRecorderNeedsANameItsHooksCanRun(t *testing.T) {
	for _, c := range []struct {
		system, name string
		ok           bool
	}{{"windows", "cursor-recorder", false}, {"windows", "cursor-recorder.exe", true}, {"windows", "RECORDER.EXE", true}, {"windows", "recorder.v1", false}, {"linux", "cursor-recorder", true}} {
		folder := filepath.Join(t.TempDir(), "recording")
		var out strings.Builder
		err := start(c.system, filepath.Join(t.TempDir(), c.name), folder, &out)
		if (err == nil) != c.ok || err != nil && !strings.Contains(err.Error(), ".exe") {
			t.Errorf("%s on %s: %v", c.name, c.system, err)
		}
		if _, err := os.Stat(folder); (err == nil) != c.ok || (out.Len() > 0) != c.ok {
			t.Errorf("%s on %s: the folder is %v, and it printed %q", c.name, c.system, err, out.String())
		}
	}
}

// Whatever a hook gets, Cursor gets {} with exit 0, and the recording says
// what was wrong without a word of the input.
func TestAHookThatCannotBeRecorded(t *testing.T) {
	folder, _ := started(t)
	before := contents(t, folder)
	config := filepath.Join(folder, "recorder.json")
	hook := func(input string, args ...string) (string, string) {
		t.Helper()
		var out, errOut strings.Builder
		if status := run(append([]string{agenthook.Subcommand}, args...), strings.NewReader(input), &out, &errOut); status != 0 {
			t.Errorf("%q: exit %d", input, status)
		}
		return out.String(), errOut.String()
	}
	installed := []string{"cursor", agenthook.ConfigFlag, config}
	const stop = `{"hook_event_name":"stop","status":"completed"}`
	inUTF16 := func(ascii string) string { return "\xff\xfe" + strings.Join(strings.Split(ascii, ""), "\x00") + "\x00" }
	for _, c := range []struct {
		input, problem string
		marked         bool
	}{
		{"", "the hook got no input", false},
		{" \r\n", "the hook got no input", false},
		{"\ufeff\ufeff\r\n", "the hook got no input", true},
		{secret + "{", "the input is no JSON object; it has 22 bytes", false},
		{"\ufeff" + secret + "{", "the input is no JSON object; it has 22 bytes", true},
		{inUTF16(secret + "{"), "the input is no JSON object; it has 22 bytes", true},
		{`["` + secret + `"]`, "the input is no JSON object; it has 25 bytes", false},
		{stop, "", false},
		{"\ufeff" + stop, "", true},
		{"\ufeff\ufeff" + stop, "", true},
		{inUTF16(stop), "", true},
		{"\ufeff" + inUTF16(stop), "", true},
	} {
		if out, errOut := hook(c.input, installed...); out != "{}\n" || errOut != "" {
			t.Errorf("%q: %q, %q", c.input, out, errOut)
		}
		hooks := recorded(t, folder)
		if last := hooks[len(hooks)-1]; last.Problem != c.problem || (last.Payload == nil) == (c.problem == "") || last.Mark != c.marked {
			t.Errorf("%q: %+v", c.input, last)
		}
	}
	for _, args := range [][]string{nil, {"cursor"}, {"cursor", agenthook.ConfigFlag, filepath.Join(folder, "gone.json")}} {
		if out, errOut := hook(`{"text":"`+secret+`"}`, args...); out != "{}\n" || errOut == "" || strings.Contains(errOut, secret) {
			t.Errorf("%q: %q, %q", args, out, errOut)
		}
	}
	onlyRecorded(t, folder, before)
}

func TestHooksThatRunAtOnceEachAddALine(t *testing.T) {
	folder, _ := started(t)
	const hooks = 40
	var all sync.WaitGroup
	for i := range hooks {
		all.Go(func() {
			input := fmt.Sprintf(`{"hook_event_name":"stop","loop_count":%d,"model":"m","final":%q}`, i, strings.Repeat("x", 9000))
			var out, errOut strings.Builder
			run([]string{agenthook.Subcommand, "cursor", agenthook.ConfigFlag, filepath.Join(folder, "recorder.json")}, strings.NewReader(input), &out, &errOut)
		})
	}
	all.Wait()
	seen := map[any]bool{}
	for _, h := range recorded(t, folder) {
		seen[decoded(t, h.Payload)["loop_count"]] = true
	}
	if len(seen) != hooks {
		t.Errorf("%d of %d hooks are recorded", len(seen), hooks)
	}
}
