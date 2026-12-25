package hookcmd

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/agenthook"
)

// modeEnv makes this test binary behave as a flightdeck in one state: the
// strings under test run it as the agent would run the installed one.
const modeEnv = "HOOKCMD_TEST_MODE"

const (
	works   = "works"   // prints its arguments and its input
	refuses = "refuses" // prints a refusal
	old     = "old"     // a flightdeck without agent-hook: its usage, exit 2
	crashes = "crashes" // a panic: a trace on stderr, exit 2
	hangs   = "hangs"   // a handler that never returns, under the real runner
)

const (
	refusal = `{"hookSpecificOutput":{"permissionDecision":"deny"}}`
	// payload has what a shell could change: quotes, a percent sign and
	// characters outside ASCII, which PowerShell must pass on as UTF-8.
	payload = `{"hook_event_name":"PreToolUse","note":"it's 100% \"fine\", señor 日本 🙂"}`

	// hangLimit is the runner's limit for the handler that never returns.
	hangLimit = 400 * time.Millisecond

	// shellTimeout only turns a hang into a failure.
	shellTimeout = 60 * time.Second
)

func TestMain(m *testing.M) {
	switch os.Getenv(modeEnv) {
	case "":
		os.Exit(m.Run())
	case works:
		in, _ := io.ReadAll(os.Stdin)
		_ = json.NewEncoder(os.Stdout).Encode(report{os.Args[1:], string(in)})
	case refuses:
		fmt.Print(refusal)
	case old:
		fmt.Fprintln(os.Stderr, "flightdeck: unexpected argument agent-hook\nUsage: flightdeck [flags]")
		os.Exit(2)
	case crashes:
		panic("crash")
	case hangs:
		agent := agenthook.Agent{
			ID:     os.Args[2],
			Limit:  func(string) time.Duration { return hangLimit },
			Handle: func(context.Context, *agenthook.Run) []byte { select {} },
		}
		if agent.ID == "cursor" {
			agent.NoDecision = "{}"
		}
		agenthook.Main(os.Args[2:], agenthook.IO{
			Agents: []agenthook.Agent{agent}, Getenv: os.Getenv, Stdin: os.Stdin, Stdout: os.Stdout, Exit: os.Exit,
		})
	}
}

type report struct {
	Args  []string
	Stdin string
}

func on(t *testing.T, system string) {
	t.Helper()
	before := goos
	goos = system
	t.Cleanup(func() { goos = before })
}

func must(t *testing.T) func(string, error) string {
	return func(s string, err error) string {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
		return s
	}
}

// The strings themselves. An installed one stays in an agent's settings
// after an upgrade, and Codex asks for a new approval when one changes.
func TestTheStrings(t *testing.T) {
	same := func(got, want string) {
		t.Helper()
		if got != want {
			t.Errorf("got  %s\nwant %s", got, want)
		}
	}
	bin, file := "/home/ana o'neil/bin/flightdeck", "/home/ana/.flightdeck/agents/x.json"
	on(t, "linux")
	same(must(t)(Codex(bin, file)), `'/home/ana o'\''neil/bin/flightdeck' agent-hook codex --config '/home/ana/.flightdeck/agents/x.json' 2>/dev/null || exit 0`)
	same(must(t)(GeminiCLI(bin, file, "BeforeTool")), `'/home/ana o'\''neil/bin/flightdeck' agent-hook gemini-cli BeforeTool --config '/home/ana/.flightdeck/agents/x.json' 2>/dev/null || exit 0`)
	same(must(t)(Cursor(bin, file)), `{ '/home/ana o'\''neil/bin/flightdeck' agent-hook cursor --config '/home/ana/.flightdeck/agents/x.json' 2>/dev/null || echo '{}'; }`)

	bin, file = `C:\Users\O’Neil\flightdeck.exe`, `C:\Users\ana\flightdeck\agents\x.json`
	on(t, "windows")
	same(must(t)(Codex(bin[:9]+`ana\flightdeck.exe`, file)), `cmd /d /c "C:\Users\ana\flightdeck.exe agent-hook codex --config C:\Users\ana\flightdeck\agents\x.json 2>nul || exit /b 0"`)
	same(must(t)(GeminiCLI(bin, file, "BeforeTool")), `try { & 'C:\Users\O’’Neil\flightdeck.exe' agent-hook gemini-cli BeforeTool --config 'C:\Users\ana\flightdeck\agents\x.json' 2>$null } catch {}; exit 0`)
	same(must(t)(Cursor(bin, file)), `& 'C:\Users\O’’Neil\flightdeck.exe' agent-hook cursor --config 'C:\Users\ana\flightdeck\agents\x.json'; if (-not $?) { '{}' }; exit 0`)
}

func TestAPathNoStringCanHoldIsRefused(t *testing.T) {
	good := map[string]string{"linux": "/x", "windows": `C:\x`}
	for system, bad := range map[string][]string{
		"linux":   {"flightdeck", "", "/a\nb", "~/flightdeck"},
		"windows": {"flightdeck", `C:flightdeck`, `\x`, "C:\\a\r\nb"},
	} {
		on(t, system)
		for _, path := range bad {
			for _, p := range [][2]string{{path, good[system]}, {good[system], path}} {
				_, codex := Codex(p[0], p[1])
				_, gemini := GeminiCLI(p[0], p[1], "BeforeTool")
				_, _, gate := CopilotGate(p[0], p[1], "preToolUse")
				_, _, observe := CopilotObserve(p[0], p[1], "sessionStart")
				_, cursor := Cursor(p[0], p[1])
				for name, err := range map[string]error{"codex": codex, "gemini": gemini, "gate": gate, "observe": observe, "cursor": cursor} {
					if err == nil {
						t.Errorf("%s on %s took %q", name, system, p)
					}
				}
			}
		}
		if _, err := GeminiCLI(good[system], good[system], "Before;Tool"); err == nil {
			t.Errorf("an event that is no word was taken on %s", system)
		}
	}
}

// Codex on Windows: a folder that needs quotes goes in its short form, the
// names after it stay, and a volume without short names has no command.
func TestCodexOnWindowsUsesShortNames(t *testing.T) {
	on(t, "windows")
	before := shortName
	t.Cleanup(func() { shortName = before })
	shortName = func(path string) (string, error) {
		switch path {
		case `C:\Users\Ana Maria`:
			return `C:\Users\ANAMAR~1`, nil
		case `C:\Users\ANAMAR~1\R&D`:
			return `C:\Users\ANAMAR~1\R_D~1`, nil
		}
		return path, nil // as Windows does where the volume keeps none
	}
	got := must(t)(Codex(`C:\Users\Ana Maria\R&D\flightdeck.exe`, `C:\Users\Ana Maria\agents\codex-0d03e7c91cff.json`))
	want := `cmd /d /c "C:\Users\ANAMAR~1\R_D~1\flightdeck.exe agent-hook codex --config C:\Users\ANAMAR~1\agents\codex-0d03e7c91cff.json 2>nul || exit /b 0"`
	if got != want {
		t.Errorf("got  %s\nwant %s", got, want)
	}
	for _, path := range []string{`C:\100%\f.exe`, `C:\a b\f.exe`, `C:\$x\f.exe`, "C:\\`\\f.exe", `C:\a^b\f.exe`, `C:\(x)\f.exe`, `C:\“\f.exe`, `C:\a,b\f.exe`} {
		if s, err := Codex(path, `C:\x.json`); !errors.Is(err, ErrNoShortName) {
			t.Errorf("%s: %q, %v", path, s, err)
		}
	}
}

// installed is one string an agent runs, with the shells it uses.
type installed struct {
	name       string
	line       string
	shells     []shell
	args       []string // what the binary must get
	noDecision string
	// stderrSeen is true where the string leaves stderr alone.
	stderrSeen bool
}

// shell runs a string as an agent on this system does.
type shell struct {
	name string
	cmd  func(ctx context.Context, line string) *exec.Cmd
}

// install returns every string for a binary at bin and its saved file.
func install(t *testing.T, bin, config string) []installed {
	t.Helper()
	codexBin, codexConfig := bin, config
	if runtime.GOOS == "windows" {
		// The short name of binary's folder keeps characters that need
		// quotes; one with a space alone has a short name that does not.
		codexBin, codexConfig = copyInto(t, bin, "with a space")
		if _, err := Codex(codexBin, codexConfig); errors.Is(err, ErrNoShortName) {
			t.Logf("Codex's string is run without a space in its path: %v", err)
			codexBin, codexConfig = copyInto(t, bin, "plain")
		}
	}
	bash, powerShell, err := CopilotGate(bin, config, "preToolUse")
	if err != nil {
		t.Fatal(err)
	}
	gate := bash
	if runtime.GOOS == "windows" {
		gate = powerShell
	}
	return []installed{
		{name: "codex", line: must(t)(Codex(codexBin, codexConfig)), shells: codexShells(t), args: []string{"agent-hook", "codex", "--config", codexConfig}},
		{name: "gemini-cli", line: must(t)(GeminiCLI(bin, config, "BeforeTool")), shells: scriptShells(t),
			args: []string{"agent-hook", "gemini-cli", "BeforeTool", "--config", config}},
		{name: "copilot", line: gate, shells: scriptShells(t), args: []string{"agent-hook", "copilot", "preToolUse", "--config", config}},
		{name: "cursor", line: must(t)(Cursor(bin, config)), shells: scriptShells(t), args: []string{"agent-hook", "cursor", "--config", config},
			noDecision: "{}", stderrSeen: runtime.GOOS == "windows"},
	}
}

// savedFile writes a saved file into dir's agents folder. Nothing answers
// at its server.
func savedFile(t *testing.T, dir string) string {
	t.Helper()
	path := filepath.Join(dir, "agents", "codex.json")
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(`{"version":1,"server":"http://127.0.0.1:9"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// copyInto copies bin, when it is there, into a new folder of that name
// and returns its path and that of a saved file beside it.
func copyInto(t *testing.T, bin, folder string) (path, config string) {
	t.Helper()
	dir := filepath.Join(t.TempDir(), folder)
	config = savedFile(t, dir)
	path = filepath.Join(dir, filepath.Base(bin))
	data, err := os.ReadFile(bin)
	if err == nil {
		err = os.WriteFile(path, data, 0o700)
	}
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		t.Fatal(err)
	}
	return path, config
}

func exeName() string {
	if runtime.GOOS == "windows" {
		return "flightdeck.exe"
	}
	return "flightdeck"
}

// binary puts a flightdeck in the given state into a folder whose name
// needs quoting in every shell, and returns its path and the mode.
func binary(t *testing.T, state string) (path, mode string) {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "it's $HOME & 100%")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	path = filepath.Join(dir, exeName())
	switch state {
	case "missing":
		return path, works
	case "not executable":
		if err := os.WriteFile(path, []byte("not a program\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		return path, works
	}
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	if os.Link(self, path) != nil { // another volume
		data, err := os.ReadFile(self)
		if err == nil {
			err = os.WriteFile(path, data, 0o700)
		}
		if err != nil {
			t.Fatal(err)
		}
	}
	return path, state
}

type result struct {
	status         int
	stdout, stderr string
}

func run(t *testing.T, cmd *exec.Cmd, mode, stdin string) result {
	t.Helper()
	var out, errOut strings.Builder
	cmd.Env = append(os.Environ(), modeEnv+"="+mode)
	cmd.Dir = t.TempDir() // a string must not depend on the directory
	cmd.Stdin, cmd.Stdout, cmd.Stderr = strings.NewReader(stdin), &out, &errOut
	if err := cmd.Run(); err != nil && !errors.As(err, new(*exec.ExitError)) && !errors.Is(err, errClosedPipe) {
		t.Fatalf("%v", err)
	}
	return result{cmd.ProcessState.ExitCode(), strings.TrimSpace(out.String()), strings.TrimSpace(errOut.String())}
}

// Every string in every shell its agent uses, with the binary in every
// state: a decision passes, and any failure is "no decision" with exit
// status 0.
func TestEveryStringInEveryShell(t *testing.T) {
	for _, state := range []string{works, refuses, old, crashes, hangs, "missing", "not executable"} {
		t.Run(state, func(t *testing.T) {
			bin, mode := binary(t, state)
			for _, in := range install(t, bin, savedFile(t, t.TempDir())) {
				for _, sh := range in.shells {
					t.Run(in.name+" in "+sh.name, func(t *testing.T) {
						t.Parallel()
						ctx, cancel := context.WithTimeout(context.Background(), shellTimeout)
						defer cancel()
						start := time.Now()
						got := run(t, sh.cmd(ctx, in.line), mode, payload)
						if took := time.Since(start); state == hangs && took < hangLimit {
							t.Errorf("ended after %s: the handler did not hang", took)
						}
						if got.status != 0 {
							t.Errorf("exit status %d, stderr %q", got.status, got.stderr)
						}
						if got.stderr != "" && !in.stderrSeen {
							t.Errorf("stderr: %q", got.stderr)
						}
						switch state {
						case works:
							var r report
							if err := json.Unmarshal([]byte(got.stdout), &r); err != nil {
								t.Fatalf("stdout %q: %v", got.stdout, err)
							}
							// PowerShell ends the input it passes on with a line break.
							if !sameCommand(r.Args, in.args) || strings.TrimRight(r.Stdin, "\r\n") != payload {
								t.Errorf("the binary got %q and the input %q, want %q", r.Args, r.Stdin, in.args)
							}
						case refuses:
							if got.stdout != refusal {
								t.Errorf("stdout = %q, want the refusal", got.stdout)
							}
						default:
							if got.stdout != in.noDecision {
								t.Errorf("stdout = %q, want %q", got.stdout, in.noDecision)
							}
						}
					})
				}
			}
		})
	}
}

// sameCommand compares two command lines whose last word is the saved
// file, which may be there in its short form.
func sameCommand(got, want []string) bool {
	last := len(want) - 1
	if len(got) != len(want) || !slices.Equal(got[:last], want[:last]) {
		return false
	}
	a, err1 := os.Stat(got[last])
	b, err2 := os.Stat(want[last])
	return err1 == nil && err2 == nil && os.SameFile(a, b)
}

// Copilot runs a hook that only reports as a program with arguments.
func TestCopilotObserveRunsWithoutAShell(t *testing.T) {
	bin, mode := binary(t, works)
	program, args, err := CopilotObserve(bin, filepath.Join(t.TempDir(), "copilot.json"), "sessionStart")
	if err != nil {
		t.Fatal(err)
	}
	var r report
	got := run(t, exec.Command(program, args...), mode, payload)
	if err := json.Unmarshal([]byte(got.stdout), &r); err != nil || !slices.Equal(r.Args, args) || r.Stdin != payload ||
		!slices.Equal(args[:4], []string{"agent-hook", "copilot", "sessionStart", "--config"}) {
		t.Errorf("%v: %+v, want %q", err, r, args)
	}
}

// startUpBinaryEnv names a built flightdeck whose start-up time to measure.
const startUpBinaryEnv = "FLIGHTDECK_HOOK_BINARY"

// startUpRuns is enough for a 95th percentile that three slow starts do not
// decide, and with two PowerShells still under two minutes.
const startUpRuns = 60

// TestStartUpTime measures what a hook with nothing to do costs, in each
// shell and without one, and prints one line for each. It fails only when
// a hook fails: the numbers are for a person to judge.
func TestStartUpTime(t *testing.T) {
	bin := os.Getenv(startUpBinaryEnv)
	if bin == "" {
		t.Skipf("%s names no binary to measure", startUpBinaryEnv)
	}
	bin, err := filepath.Abs(bin)
	if err != nil {
		t.Fatal(err)
	}
	config := savedFile(t, t.TempDir())
	line := must(t)(Codex(bin, config))
	kinds := []shell{{"no shell", func(ctx context.Context, _ string) *exec.Cmd {
		return exec.CommandContext(ctx, bin, agenthook.Subcommand, "codex", agenthook.ConfigFlag, config)
	}}}
	for _, sh := range codexShells(t) {
		kinds = append(kinds, shell{sh.name + " with no hook", func(ctx context.Context, _ string) *exec.Cmd { return sh.cmd(ctx, "exit 0") }}, sh)
	}
	for _, k := range kinds {
		var took []time.Duration
		for range startUpRuns {
			ctx, cancel := context.WithTimeout(context.Background(), shellTimeout)
			cmd := k.cmd(ctx, line)
			start := time.Now()
			got := run(t, cmd, "", payload)
			took = append(took, time.Since(start))
			cancel()
			if got != (result{}) {
				t.Fatalf("%s: %+v", k.name, got)
			}
		}
		slices.Sort(took)
		ms := func(d time.Duration) float64 { return float64(d.Microseconds()) / 1000 }
		t.Logf("agent-hook start-up on %s, %s: p50 %.1f ms, p95 %.1f ms, max %.1f ms (%d runs)",
			runtime.GOOS, k.name, ms(took[len(took)/2]), ms(took[(len(took)*95+99)/100-1]), ms(took[len(took)-1]), len(took))
	}
}
