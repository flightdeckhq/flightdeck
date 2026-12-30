package connect

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/connect/fakeagent"
)

// The conversation with `codex app-server`, against the stand-in codex and,
// for the order and the form of the lines, against a script.

// planted is a token in Codex's settings, which no error may show.
const planted = "tok_planted_secret"

const codexConfig = `model = "gpt-5.5"

[otel.exporter.otlp-http]
endpoint = "http://127.0.0.1:9/ingest/v1/logs"
protocol = "binary"

[otel.exporter.otlp-http.headers]
Authorization = "Bearer ` + planted + `"

[mcp_servers.files]
command = "true"

[[hooks.PreToolUse]]
matcher = "mcp__.*"
[[hooks.PreToolUse.hooks]]
type = "command"
command = "true"
timeout = 5
`

// newFakeCodex returns the stand-in codex and its home, whose config.toml
// is codexConfig.
func newFakeCodex(t *testing.T, faults string) (path, home string) {
	t.Helper()
	home = t.TempDir()
	t.Setenv("CODEX_HOME", home)
	t.Setenv(fakeagent.Faults, faults)
	t.Setenv(fakeagent.Child, filepath.Join(home, "child.pid"))
	if err := os.WriteFile(filepath.Join(home, "config.toml"), []byte(codexConfig), 0o600); err != nil {
		t.Fatal(err)
	}
	return standIn(t, "codex"), home
}

// within is sessionIn with another limit.
func within(limit time.Duration) SessionFunc {
	return func(ctx context.Context, call Call, path string, args []string, talk func(io.Writer, io.Reader) error) error {
		call.Timeout = limit
		return sessionIn(nil)(ctx, call, path, args, talk)
	}
}

// codexReading is what a plan asks for, in the form of the answers it reads.
type codexReading struct {
	Config struct {
		Model string `json:"model"`
	} `json:"config"`
	Layers []struct {
		Name struct {
			Type string `json:"type"`
			File string `json:"file"`
		} `json:"name"`
		Version string `json:"version"`
	} `json:"layers"`
	raw json.RawMessage
}

func (r *codexReading) UnmarshalJSON(data []byte) error {
	type plain codexReading
	r.raw = slices.Clone(data)
	return json.Unmarshal(data, (*plain)(r))
}

type codexHookList struct {
	Data []struct {
		Hooks []struct {
			Key         string `json:"key"`
			EventName   string `json:"eventName"`
			Command     string `json:"command"`
			CurrentHash string `json:"currentHash"`
			TrustStatus string `json:"trustStatus"`
		} `json:"hooks"`
	} `json:"data"`
}

// readCodex asks the three questions a plan needs together.
func readCodex(path string) (home string, config codexReading, hooks codexHookList, err error) {
	err = talkToCodex(context.Background(), sessionIn(nil), path, "v0.12.0", nil, func(s *appServer, h string) error {
		home = h
		return s.ask(
			question{"configRequirements/read", nil, &struct{}{}},
			question{"config/read", map[string]any{"includeLayers": true}, &config},
			question{"hooks/list", map[string]any{}, &hooks},
		)
	})
	return home, config, hooks, err
}

func checkReading(t *testing.T, path, home string) {
	t.Helper()
	gotHome, config, hooks, err := readCodex(path)
	if err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(gotHome, "config.toml")
	if !sameFile(t, gotHome, home) || config.Config.Model != "gpt-5.5" || len(config.Layers) == 0 ||
		config.Layers[0].Name.Type != "user" || config.Layers[0].Name.File != file || !strings.HasPrefix(config.Layers[0].Version, "sha256:") {
		t.Errorf("home %q, config %+v", gotHome, config)
	}
	if len(hooks.Data) != 1 || len(hooks.Data[0].Hooks) != 1 {
		t.Fatalf("hooks %+v", hooks)
	}
	h := hooks.Data[0].Hooks[0]
	if h.Key != file+":pre_tool_use:0:0" || h.EventName != "preToolUse" || h.Command != "true" || h.TrustStatus != "untrusted" || !strings.HasPrefix(h.CurrentHash, "sha256:") {
		t.Errorf("hook %+v", h)
	}
}

func sameFile(t *testing.T, a, b string) bool {
	t.Helper()
	x, err := os.Stat(a)
	if err != nil {
		t.Fatal(err)
	}
	y, err := os.Stat(b)
	if err != nil {
		t.Fatal(err)
	}
	return os.SameFile(x, y)
}

func TestAppServer_AnswersInAndOutOfOrder(t *testing.T) {
	for _, faults := range []string{"", "unordered"} {
		path, home := newFakeCodex(t, faults)
		checkReading(t, path, home)
	}
}

// A real Codex, which FLIGHTDECK_CODEX_BINARY names, in a home of the
// test's own. Run it inside tests/agents/sandbox.py: the rest of the
// environment is the caller's.
func TestAppServer_ARealCodex(t *testing.T) {
	real := os.Getenv("FLIGHTDECK_CODEX_BINARY")
	if real == "" {
		t.Skip("FLIGHTDECK_CODEX_BINARY names no codex")
	}
	_, home := newFakeCodex(t, "")
	checkReading(t, real, home)
	file := filepath.Join(home, "config.toml")
	if data, err := os.ReadFile(file); err != nil || string(data) != codexConfig {
		t.Errorf("reading changed the file (%v):\n%s", err, data)
	}
	err := askCodex(real, question{"no/such", nil, nil})
	if !errors.Is(err, ErrOutdated) || errorText(err) != "its app-server has no no/such" {
		t.Errorf("a method it does not have: %v", err)
	}
	// Refused writes, which change nothing either.
	for value, reason := range map[string]string{planted: "configValidationError", "": "configVersionConflict"} {
		params := writeEdit(value)
		if value == "" {
			params["expectedVersion"] = "sha256:stale"
		}
		var refused *refusal
		if err := askCodex(real, question{"config/batchWrite", params, nil}); !errors.As(err, &refused) || refused.reason != reason || strings.Contains(err.Error(), planted) {
			t.Errorf("%v; want %s", err, reason)
		}
	}
	// "unknown variant" about a value of the file is not a method it lacks.
	bad := strings.Replace(codexConfig, `"binary"`, `"`+planted+`"`, 1)
	if err := os.WriteFile(file, []byte(bad), 0o600); err != nil {
		t.Fatal(err)
	}
	var refused *refusal
	if err := askCodex(real, question{"config/read", map[string]any{}, nil}); !errors.As(err, &refused) || errors.Is(err, ErrOutdated) || strings.Contains(err.Error(), planted) {
		t.Errorf("a wrong value in the file: %v", err)
	}
}

func askCodex(path string, q ...question) error {
	return talkToCodex(context.Background(), sessionIn(nil), path, "v0.12.0", nil, func(s *appServer, _ string) error { return s.ask(q...) })
}

func writeEdit(value string) map[string]any {
	return map[string]any{"edits": []any{map[string]any{"keyPath": "otel.log_user_prompt", "value": value, "mergeStrategy": "replace"}}}
}

// A write is seen by the next question of the same conversation, and one
// made for a version that is gone changes nothing.
func TestAppServer_Writes(t *testing.T) {
	path, home := newFakeCodex(t, "")
	version := func() string {
		_, config, _, err := readCodex(path)
		if err != nil {
			t.Fatal(err)
		}
		return config.Layers[0].Version
	}
	before := version()
	_, _, hooks, err := readCodex(path)
	if err != nil {
		t.Fatal(err)
	}
	hook := hooks.Data[0].Hooks[0]
	var answer struct{ Status, Version string }
	var after codexHookList
	err = talkToCodex(context.Background(), sessionIn(nil), path, "v0.12.0", nil, func(s *appServer, _ string) error {
		if err := s.ask(question{"config/batchWrite", map[string]any{"expectedVersion": before, "edits": []any{
			map[string]any{"keyPath": "hooks.state", "value": map[string]any{hook.Key: map[string]any{"trusted_hash": hook.CurrentHash}}, "mergeStrategy": "upsert"},
			map[string]any{"keyPath": `mcp_servers."files"`, "value": nil, "mergeStrategy": "replace"},
			map[string]any{"keyPath": "otel.tool_result.max_bytes", "value": 0, "mergeStrategy": "replace"},
		}}, &answer}); err != nil {
			return err
		}
		return s.ask(question{"hooks/list", map[string]any{}, &after})
	})
	if err != nil || answer.Status != "ok" || answer.Version == before || answer.Version != version() {
		t.Fatalf("%+v, %v", answer, err)
	}
	if got := after.Data[0].Hooks[0]; got.TrustStatus != "trusted" || got.CurrentHash != hook.CurrentHash {
		t.Errorf("the hook approved: %+v", got)
	}
	data, err := os.ReadFile(filepath.Join(home, "config.toml"))
	if err != nil || strings.Contains(string(data), "files") || !strings.Contains(string(data), "max_bytes = 0\n") || !strings.Contains(string(data), planted) {
		t.Errorf("%v:\n%s", err, data)
	}
	params := writeEdit("x")
	params["expectedVersion"] = before
	var refused *refusal
	if err := askCodex(path, question{"config/batchWrite", params, nil}); !errors.As(err, &refused) || refused.reason != "configVersionConflict" {
		t.Errorf("a write for the version before: %v", err)
	}
	t.Setenv(fakeagent.Faults, "managed")
	if err := askCodex(path, question{"config/batchWrite", writeEdit("x"), &answer}); err != nil || answer.Status != "okOverridden" {
		t.Errorf("a managed key: %+v, %v", answer, err)
	}
}

// Every way a conversation fails has an error that says what to do and
// holds nothing Codex said.
func TestAppServer_Failures(t *testing.T) {
	const showsWhy = "so it is not shown here: start codex to see what is wrong with them"
	for _, tc := range []struct {
		faults   string
		outdated bool
		want     string
	}{
		{"old", true, "its app-server has no config/batchWrite"},
		{"dies", false, "`codex app-server` ended before it answered config/batchWrite; start codex to see whether it runs"},
		{"failing", false, "`codex app-server` ended before it answered initialize; start codex to see whether it runs"},
		{"nonsense", false, "`codex app-server` ended before it answered initialize; start codex to see whether it runs"},
		{"other", false, "`codex app-server` ended before it answered initialize; start codex to see whether it runs"},
		{"conflict", false, "`codex app-server` refused config/batchWrite (configVersionConflict); the reason it gives can quote your settings, " + showsWhy},
		{"refused", false, "`codex app-server` refused config/batchWrite (configValidationError); the reason it gives can quote your settings, " + showsWhy},
	} {
		t.Run(tc.faults, func(t *testing.T) {
			path, _ := newFakeCodex(t, tc.faults)
			err := askCodex(path, question{"config/batchWrite", writeEdit(planted), nil})
			if err == nil || errors.Is(err, ErrOutdated) != tc.outdated {
				t.Fatalf("%v", err)
			}
			got := errorText(err)
			// Its end may be seen by the write already.
			if tc.want != got && !strings.HasPrefix(got, "`codex app-server` ended before it was asked ") {
				t.Errorf("got  %q\nwant %q", got, tc.want)
			}
			if strings.Contains(got, planted) {
				t.Errorf("a token in the error: %q", got)
			}
		})
	}
	if err := askCodex(filepath.Join(t.TempDir(), "codex"), question{"config/read", nil, nil}); err == nil {
		t.Error("no program there: no error")
	}
}

// Codex hung with a child, one that never answers and one that stays when
// it should end, each ended in time.
func TestAppServer_EndsInTime(t *testing.T) {
	// A stand-in built with the race detector takes a second to start on a
	// slow runner, and must have written its child's pid by then.
	const limit = 5 * time.Second
	read := func(s *appServer, _ string) error { return s.ask(question{"config/read", map[string]any{}, nil}) }
	for _, faults := range []string{"hung", "silent", "lingers"} {
		t.Run(faults, func(t *testing.T) {
			path, home := newFakeCodex(t, faults)
			session, longest := within(limit), limit
			if faults == "lingers" {
				// Its answers are there, so it is no failure.
				session, longest = sessionIn(nil), appServerCloseWait
			}
			start := time.Now()
			err := talkToCodex(context.Background(), session, path, "v0.12.0", nil, read)
			took := time.Since(start)
			if (faults == "lingers") != (err == nil) || err != nil && !errors.Is(err, ErrTimeout) {
				t.Errorf("%v", err)
			}
			// Killed as a group: nothing holds the output until
			// processWaitDelay is over.
			if took > longest+processWaitDelay/2 {
				t.Errorf("took %s, want about %s", took, longest)
			}
			if faults != "silent" {
				childEnds(t, filepath.Join(home, "child.pid"))
			}
		})
	}
	t.Run("orphans", func(t *testing.T) {
		if runtime.GOOS == "windows" {
			t.Skip("Windows does not know the children of a process that ended")
		}
		path, home := newFakeCodex(t, "orphans")
		if err := talkToCodex(context.Background(), sessionIn(nil), path, "v0.12.0", nil, read); err == nil || errors.Is(err, ErrTimeout) {
			t.Errorf("%v; want that it ended", err)
		}
		childEnds(t, filepath.Join(home, "child.pid"))
	})
	t.Run("Ctrl+C", func(t *testing.T) {
		path, home := newFakeCodex(t, "hung")
		ctx, cancel := context.WithCancel(context.Background())
		pid := filepath.Join(home, "child.pid")
		go func() {
			defer cancel()
			for deadline := time.Now().Add(20 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
				if _, err := os.Stat(pid); err == nil {
					return
				}
			}
		}()
		if err := talkToCodex(ctx, sessionIn(nil), path, "v0.12.0", nil, read); !errors.Is(err, context.Canceled) {
			t.Errorf("%v", err)
		}
		childEnds(t, pid)
	})
}

// childEnds waits for the end of the process whose pid the file holds.
func childEnds(t *testing.T, file string) {
	t.Helper()
	data, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	pid, err := strconv.Atoi(string(data))
	if err != nil {
		t.Fatal(err)
	}
	for deadline := time.Now().Add(5 * time.Second); processAlive(pid); time.Sleep(20 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("the child %d still runs", pid)
		}
	}
}

// script answers a conversation with fixed lines, one entry per question
// asked together, and returns what it was asked.
func script(t *testing.T, replies string, questions ...question) (asked []string, err error) {
	t.Helper()
	toCodex, in := io.Pipe()
	read := make(chan []string)
	go func() {
		var lines []string
		for s := bufio.NewScanner(toCodex); s.Scan(); {
			lines = append(lines, s.Text())
		}
		read <- lines
	}()
	err = newAppServer(in, strings.NewReader(replies)).ask(questions...)
	_ = in.Close()
	return <-read, err
}

func TestAppServer_WhichLineIsAnAnswer(t *testing.T) {
	var one, two struct{ V int }
	asked, err := script(t, strings.Join([]string{
		`{"method":"configWarning","params":{"summary":"x"}}`,
		`{"id":1,"method":"item/approve","params":{}}`, // a request of Codex's own
		`{"id":7,"result":{"V":7}}`,
		`{"id":"1","result":{"V":8}}`,
		`no JSON`, ``, `[]`, `null`, `{}`,
		`{"id":2,"result":{"V":2}}`,
		`{"id":2,"result":{"V":9}}`, // answered already
		`{"id":1,"result":{"V":1}}`, // no line end after the last
	}, "\n"), question{"a/read", map[string]int{"x": 1}, &one}, question{"b/read", nil, &two})
	if err != nil || one.V != 1 || two.V != 2 {
		t.Errorf("%v, %v, %v", one, two, err)
	}
	if want := []string{`{"id":1,"method":"a/read","params":{"x":1}}`, `{"id":2,"method":"b/read"}`}; !slices.Equal(asked, want) {
		t.Errorf("asked %q", asked)
	}
}

func TestAppServer_WhichErrorItIs(t *testing.T) {
	for name, tc := range map[string]struct{ replies, want string }{
		"the first question's": {`{"id":2,"error":{"code":-32603,"message":"m"}}` + "\n" + `{"id":1,"error":{"code":-32600,"message":"m"}}`, "refused a/read (error -32600)"},
		"JSON-RPC's own code":  {`{"id":1,"error":{"code":-32601,"message":"m"}}` + "\n" + `{"id":2,"result":{}}`, "has no a/read"},
		"another name unknown": {`{"id":1,"error":{"code":-32600,"message":"Invalid request: unknown variant ` + "`" + planted + "`" + `"}}` + "\n" + `{"id":2,"result":{}}`, "refused a/read (error -32600)"},
		"data of another type": {`{"id":1,"error":{"code":-32600,"message":"m","data":"text"}}` + "\n" + `{"id":2,"result":{}}`, "refused a/read (error -32600)"},
		"a reason of no word":  {`{"id":1,"error":{"code":-32600,"message":"m","data":{"config_write_error_code":"` + planted + `"}}}` + "\n" + `{"id":2,"result":{}}`, "refused a/read (error -32600)"},
		"another form":         {`{"id":1,"result":{"V":"` + planted + `"}}` + "\n" + `{"id":2,"result":{}}`, "answered a/read in a form"},
		"no result":            {`{"id":1}` + "\n" + `{"id":2,"result":{}}`, "answered a/read in a form"},
		"an end too early":     {`{"id":1,"result":{}}` + "\n", "ended before it answered b/read"},
		"too much":             {`{"id":1,"result":{}}` + "\n" + strings.Repeat("x", maxOutputBytes), fmt.Sprintf("more than %d bytes before it answered b/read", maxOutputBytes)},
	} {
		t.Run(name, func(t *testing.T) {
			var v struct{ V int }
			_, err := script(t, tc.replies, question{"a/read", nil, &v}, question{"b/read", nil, nil})
			if err == nil || !strings.Contains(err.Error(), tc.want) || strings.Contains(err.Error(), planted) {
				t.Errorf("%v; want %q", err, tc.want)
			}
			if errors.Is(err, ErrOutdated) != (name == "JSON-RPC's own code") {
				t.Errorf("outdated or not: %v", err)
			}
		})
	}
}

// The variables of a call reach Codex, and the server's own environment does
// not when another is given.
func TestAppServer_ItsEnvironment(t *testing.T) {
	path, _ := newFakeCodex(t, "silent")
	other := t.TempDir()
	env := []string{"SYSTEMROOT=" + os.Getenv("SYSTEMROOT"), "CODEX_HOME=" + t.TempDir()}
	home := ""
	err := talkToCodex(context.Background(), sessionIn(env), path, "v0.12.0", []string{"CODEX_HOME=" + other}, func(_ *appServer, h string) error {
		home = h
		return nil
	})
	if err != nil || home != other {
		t.Errorf("home %q, %v; want %q", home, err, other)
	}
}

// The other commands of the stand-in: what the connector of Codex and its
// hooks ask, and how each answers when it is not the Codex they need.
func TestFakeCodex_ItsOtherCommands(t *testing.T) {
	run := func(faults string, args ...string) (stdout, stderr string, err error) {
		t.Helper()
		path, _ := newFakeCodex(t, faults)
		out, errOut, err := Exec(context.Background(), Call{Timeout: 20 * time.Second}, path, args...)
		return string(out), string(errOut), err
	}
	for _, tc := range []struct {
		faults, args string
		stdout       string
		fails        bool
	}{
		{"", "--version", "codex-cli 0.180.0\n", false},
		{"", "app-server --help", "Usage: codex app-server [OPTIONS] [COMMAND]", false},
		// The help of codex itself, as a Codex without the command prints.
		{"old", "app-server --help", "Usage: codex [OPTIONS] [PROMPT]", false},
		{"", "mcp list --json", `"command": "true"`, false},
		{"", "mcp get files --json", `"type": "stdio"`, false},
		{"", "mcp get nope --json", "", true},
		{"failing@version", "--version", "", true},
		{"failing@version", "app-server --help", "Usage: codex app-server", false},
		{"other", "--version", "", true},
		{"nonsense", "mcp list --json", "%% 42 {", false},
		{"", "exec hello", "", true},
	} {
		out, errOut, err := run(tc.faults, strings.Fields(tc.args)...)
		if (err != nil) != tc.fails || !strings.Contains(out, tc.stdout) || tc.fails && (out != "" || errOut == "") {
			t.Errorf("%s with %q: %q, %q, %v", tc.args, tc.faults, out, errOut, err)
		}
	}
}
