package connect

import (
	"context"
	"errors"
	"io/fs"
	"os"
	"os/user"
	"reflect"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

// fileAgent is a connector that keeps its choices in a saved file, as
// every agent's but Claude Code's does.
type fileAgent struct {
	testAgent
	ownTelemetry bool
}

func (a *fileAgent) Traits() Traits { return Traits{Enforce: true, Capture: true, Billing: true} }

func (a *fileAgent) place() (agentfiles.Place, error) { return agentfiles.At(a.id, "", "") }

func (a *fileAgent) PlanConnect(ctx context.Context, target Target) (Plan, error) {
	p, err := a.place()
	if err != nil {
		return Plan{}, err
	}
	var prev *agentfiles.File
	st := Status{}
	switch saved, err := p.Load(); {
	case err == nil:
		prev, st = &saved, Status{Installed: true, Enabled: true, Server: saved.Server, TokenSaved: saved.Token != ""}
	case !errors.Is(err, fs.ErrNotExist):
		return Plan{}, err
	}
	if target.Server == "" && target.Choose != nil {
		target = target.Choose(ctx, st)
	}
	f, notice, warnings, err := planSaved(savedAgent{id: a.id, name: a.name, ownTelemetry: a.ownTelemetry}, prev, target)
	if err != nil {
		return Plan{}, err
	}
	plan := Plan{Notice: joinLines(notice...), Warnings: warnings, Unchanged: "Already connected; nothing changed.", Done: "Connected."}
	if prev == nil || !reflect.DeepEqual(*prev, f) {
		plan.Steps = []Step{{Summary: "save the server " + f.Server, Run: func(context.Context) (string, error) { return "Saved.", p.Save(f) }}}
	}
	return plan, nil
}

// savedRun is a machine with one fileAgent on it.
type savedRun struct {
	t     *testing.T
	agent *fileAgent
	// stdin, when not "", is what a person at a terminal answers.
	stdin string
}

func newSavedRun(t *testing.T, ownTelemetry bool) *savedRun {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("LOCALAPPDATA", home)
	oldUser, oldHost := currentUser, hostname
	t.Cleanup(func() { currentUser, hostname = oldUser, oldHost })
	currentUser = func() (*user.User, error) { return &user.User{Username: "ana"}, nil }
	hostname = func() (string, error) { return "ana-laptop", nil }
	codex, _, _, _, _ := fiveAgents()
	return &savedRun{t: t, agent: &fileAgent{testAgent: *codex, ownTelemetry: ownTelemetry}}
}

// connect runs `flightdeck connect codex args...` with --dry-run and then
// for real, and returns what the two printed, joined, and what was saved. A
// test of what one run prints uses run.
func (r *savedRun) connect(env map[string]string, args ...string) (string, agentfiles.File) {
	r.t.Helper()
	plan := r.run(env, append(args, "--dry-run")...)
	got := r.run(env, args...)
	if plan.code != ExitOK || got.code != ExitOK {
		r.t.Fatalf("%q: %+v, %+v", args, plan, got)
	}
	return plan.stdout + plan.stderr + got.stdout + got.stderr, r.saved()
}

func (r *savedRun) run(env map[string]string, args ...string) mainResult {
	r.t.Helper()
	var stdout, stderr strings.Builder
	code := Main(context.Background(), append([]string{r.agent.id}, args...), IO{
		Registry: Registry{r.agent},
		Version:  "v0.12.0",
		Getenv: func(name string) string {
			if v, ok := env[name]; ok || name != "FLIGHTDECK_DATA_DIR" {
				return v
			}
			return r.t.TempDir()
		},
		Stdin: strings.NewReader(r.stdin), Interactive: r.stdin != "", Stdout: &stdout, Stderr: &stderr,
		Answers: func(context.Context, string) bool { return true },
	})
	return mainResult{code, stdout.String(), stderr.String()}
}

func (r *savedRun) saved() agentfiles.File {
	r.t.Helper()
	p, err := r.agent.place()
	if err != nil {
		r.t.Fatal(err)
	}
	f, err := p.Load()
	if err != nil {
		r.t.Fatal(err)
	}
	return f
}

// localFile is what a first connect with nothing asked saves.
func localFile() agentfiles.File {
	return agentfiles.File{Version: agentfiles.Version, Server: DefaultServer, User: "ana", Hostname: "ana-laptop", Flavor: "codex",
		CapturePrompts: true, CaptureToolInputs: true, WrittenBy: "v0.12.0"}
}

func (r *savedRun) want(got, want agentfiles.File) {
	r.t.Helper()
	if !reflect.DeepEqual(got, want) {
		r.t.Fatalf("saved %+v\nwant  %+v", got, want)
	}
}

func TestSaved_AFirstConnect(t *testing.T) {
	r := newSavedRun(t, false)
	_, f := r.connect(nil)
	r.want(f, localFile())
}

// A choice that is not given keeps what was saved, one after the other and
// with a server too.
func TestSaved_AChoiceNotGivenIsKept(t *testing.T) {
	r := newSavedRun(t, false)
	want := localFile()
	for _, step := range []struct {
		args   []string
		change func(*agentfiles.File)
	}{
		{[]string{"--enforce"}, func(f *agentfiles.File) { f.Enforcement = true }},
		{[]string{"--no-capture"}, func(f *agentfiles.File) { f.CapturePrompts, f.CaptureToolInputs = false, false }},
		{[]string{"--billing-mode", "metered"}, func(f *agentfiles.File) { f.BillingMode = "metered" }},
		{nil, func(*agentfiles.File) {}},
		{[]string{"--port", "4100"}, func(f *agentfiles.File) { f.Server = "http://localhost:4100" }},
		{[]string{"--capture"}, func(f *agentfiles.File) { f.CapturePrompts, f.CaptureToolInputs = true, true }},
		{[]string{"--billing-mode=auto"}, func(f *agentfiles.File) { f.BillingMode = "" }},
		{[]string{"--no-enforce"}, func(f *agentfiles.File) { f.Enforcement = false }},
	} {
		step.change(&want)
		_, f := r.connect(nil, step.args...)
		r.want(f, want)
	}
}

func TestSaved_TheServerAndItsToken(t *testing.T) {
	r := newSavedRun(t, false)
	want := localFile()
	const remote = "https://fd.example.com"
	if got := r.run(nil, "--server", remote); got.code != ExitUsage || !strings.Contains(got.stderr, "needs an access token") {
		t.Fatalf("a server elsewhere without a token: %+v", got)
	}
	out, f := r.connect(map[string]string{"FLIGHTDECK_TOKEN": testToken, "FLIGHTDECK_API_URL": "https://api.example.com"}, "--server", remote)
	want.Server, want.Token, want.API = remote, testToken, "https://api.example.com"
	r.want(f, want)
	if strings.Contains(out, testToken) || strings.Contains(out, "ftd_") {
		t.Fatalf("the token is in the output:\n%s", out)
	}
	if !strings.Contains(out, "MCP policies are read from https://api.example.com (FLIGHTDECK_API_URL).") {
		t.Fatalf("the plan does not say where policies are read from:\n%s", out)
	}
	// The same server in its other spelling keeps its token and API.
	_, f = r.connect(nil, "--server", remote+"/ingest")
	r.want(f, want)
	// Another server's token is never sent to this machine, nor its API asked.
	_, f = r.connect(nil, "--port", "4100")
	want.Server, want.Token, want.API = "http://localhost:4100", "", ""
	r.want(f, want)
	// The development token is what an empty one means.
	_, f = r.connect(map[string]string{"FLIGHTDECK_TOKEN": DevToken}, "--port", "4100")
	r.want(f, want)
}

func TestSaved_TheAPIAddressGoesWithTheServer(t *testing.T) {
	r := newSavedRun(t, false)
	out, f := r.connect(map[string]string{"FLIGHTDECK_API_URL": "https://api.example.com"})
	r.want(f, localFile())
	if strings.Contains(out, "api.example.com") {
		t.Fatalf("without --server the variable is ignored, and the output names it:\n%s", out)
	}
	// Nor does it go with the server connect found by itself.
	dir := t.TempDir()
	if err := datadir.WriteInstance(dir, datadir.Instance{Listen: "127.0.0.1:4100", PID: os.Getpid()}); err != nil {
		t.Fatal(err)
	}
	found := newSavedRun(t, false)
	_, f = found.connect(map[string]string{"FLIGHTDECK_DATA_DIR": dir, "FLIGHTDECK_API_URL": "https://api.example.com"})
	want := localFile()
	want.Server = "http://localhost:4100"
	found.want(f, want)

	r = newSavedRun(t, false)
	r.connect(nil)
	for _, bad := range []string{"api.example.com", "https://ana:secret@api.example.com", testToken} {
		got := r.run(map[string]string{"FLIGHTDECK_API_URL": bad}, "--port", "4100")
		if got.code != ExitUsage || !strings.Contains(got.stderr, "FLIGHTDECK_API_URL") || strings.Contains(got.stderr, "secret") || strings.Contains(got.stderr, testToken) {
			t.Errorf("FLIGHTDECK_API_URL=%s: %+v", bad, got)
		}
	}
	r.want(r.saved(), localFile())
	// An API elsewhere refuses the development token, so it needs one of its own.
	for _, token := range []string{"", DevToken} {
		got := r.run(map[string]string{"FLIGHTDECK_API_URL": "https://api.example.com", "FLIGHTDECK_TOKEN": token}, "--port", "4100")
		if got.code != ExitUsage || !strings.Contains(got.stderr, "https://api.example.com is not on this machine, so it needs an access token") ||
			!strings.Contains(got.stderr, "or unset FLIGHTDECK_API_URL") {
			t.Errorf("an API elsewhere with the token %q: %+v", token, got)
		}
	}
	r.want(r.saved(), localFile())
	_, f = r.connect(map[string]string{"FLIGHTDECK_API_URL": "http://localhost:4200/api"}, "--port", "4100")
	want.API = "http://localhost:4200/api"
	r.want(f, want)

	// Nor may the development token replace the access token beside an API
	// saved before, whose address this connect does not name.
	r = newSavedRun(t, false)
	_, before := r.connect(map[string]string{"FLIGHTDECK_API_URL": "https://api.example.com", "FLIGHTDECK_TOKEN": testToken}, "--port", "4100")
	got := r.run(map[string]string{"FLIGHTDECK_TOKEN": DevToken}, "--port", "4100")
	if got.code != ExitUsage || !strings.Contains(got.stderr, "https://api.example.com is not on this machine, so it needs an access token") ||
		!strings.Contains(got.stderr, "or set FLIGHTDECK_API_URL to http://localhost:4100/api") {
		t.Errorf("the development token beside a saved API elsewhere: %+v", got)
	}
	r.want(r.saved(), before)
	_, f = r.connect(map[string]string{"FLIGHTDECK_API_URL": "http://localhost:4100/api", "FLIGHTDECK_TOKEN": DevToken}, "--port", "4100")
	before.API, before.Token = "http://localhost:4100/api", ""
	r.want(f, before)
}

// The two warnings are on stderr of every run, each looked at alone: the
// first connect, one with nothing to change, --dry-run, --yes, no terminal
// and a person at one.
func TestSaved_TheWarningsReachEveryRun(t *testing.T) {
	remoteAPI := map[string]string{"FLIGHTDECK_API_URL": "http://10.0.0.5:4000/api", "FLIGHTDECK_TOKEN": testToken}
	for _, tc := range []struct {
		name    string
		env     map[string]string
		args    []string
		warning string
	}{
		{"prompts", map[string]string{"FLIGHTDECK_CAPTURE_PROMPTS": "false"}, []string{"--capture"},
			"warning: FLIGHTDECK_CAPTURE_PROMPTS=false has no effect on Codex CLI, whose content is recorded: use --no-capture\n"},
		{"tool inputs", map[string]string{"FLIGHTDECK_CAPTURE_TOOL_INPUTS": "false"}, []string{"--capture"},
			"warning: FLIGHTDECK_CAPTURE_TOOL_INPUTS=false has no effect on Codex CLI, whose content is recorded: use --no-capture\n"},
		{"the API's address", remoteAPI, []string{"--port", "4100"},
			"warning: http://10.0.0.5:4000/api (FLIGHTDECK_API_URL) is plain http:// and not this machine: the token travels to it unencrypted; use https:// across a network\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, connected := range []bool{false, true} {
				for _, how := range []struct {
					flag, stdin string
				}{{"", ""}, {"--yes", ""}, {"--dry-run", ""}, {"", "y\n"}} {
					r := newSavedRun(t, true)
					if connected {
						if got := r.run(tc.env, tc.args...); got.code != ExitOK {
							t.Fatalf("first connect: %+v", got)
						}
					}
					r.stdin = how.stdin
					args := tc.args
					if how.flag != "" {
						args = append([]string{how.flag}, args...)
					}
					got := r.run(tc.env, args...)
					if got.code != ExitOK || got.stderr != tc.warning || strings.Contains(got.stdout, "nothing changed") != connected {
						t.Errorf("connected %v, %+v: %+v\nwant on stderr %q", connected, how, got, tc.warning)
					}
				}
			}
		})
	}
}

// The variables that belong to other clients change nothing.
func TestSaved_IgnoredVariables(t *testing.T) {
	r := newSavedRun(t, false)
	env := map[string]string{
		"FLIGHTDECK_SERVER": "https://company.example.com", "FLIGHTDECK_TOKEN": testToken, "FLIGHTDECK_AGENT_NAME": "someone",
		"FLIGHTDECK_BILLING_MODE": "local", "FLIGHTDECK_ENFORCEMENT": "1", "FLIGHTDECK_CAPTURE_PROMPTS": "true", "FLIGHTDECK_CAPTURE_TOOL_INPUTS": "true",
	}
	_, f := r.connect(env)
	r.want(f, localFile())
	r.connect(nil, "--no-capture", "--enforce")
	env["FLIGHTDECK_ENFORCEMENT"] = "0"
	_, f = r.connect(env)
	want := localFile()
	want.CapturePrompts, want.CaptureToolInputs, want.Enforcement = false, false, true
	r.want(f, want)
}

func TestSaved_ContentTurnedOffInTheShell(t *testing.T) {
	prompts, tools := map[string]string{"FLIGHTDECK_CAPTURE_PROMPTS": "false"}, map[string]string{"FLIGHTDECK_CAPTURE_TOOL_INPUTS": "0"}
	const noEffect = "has no effect on Codex CLI"

	t.Run("prompts, at a first connect", func(t *testing.T) {
		r := newSavedRun(t, true)
		out, f := r.connect(prompts)
		if f.CapturePrompts || f.CaptureToolInputs || !strings.Contains(out, "Content is kept back, because FLIGHTDECK_CAPTURE_PROMPTS") || strings.Contains(out, noEffect) {
			t.Fatalf("saved %+v, said:\n%s", f, out)
		}
	})
	t.Run("tool inputs, at a first connect", func(t *testing.T) {
		r := newSavedRun(t, true)
		out, f := r.connect(tools)
		if !f.CapturePrompts || f.CaptureToolInputs || !strings.Contains(out, "Tool inputs are kept back, because FLIGHTDECK_CAPTURE_TOOL_INPUTS") || strings.Contains(out, noEffect) {
			t.Fatalf("saved %+v, said:\n%s", f, out)
		}
	})
	t.Run("--capture wins at a first connect", func(t *testing.T) {
		r := newSavedRun(t, false)
		out, f := r.connect(prompts, "--capture")
		if !f.CapturePrompts || !f.CaptureToolInputs || strings.Contains(out, "kept back") || strings.Contains(out, noEffect) {
			t.Fatalf("saved %+v, said:\n%s", f, out)
		}
	})
	t.Run("an agent that is connected keeps its choice", func(t *testing.T) {
		for _, ownTelemetry := range []bool{false, true} {
			r := newSavedRun(t, ownTelemetry)
			r.connect(nil)
			for name, env := range map[string]map[string]string{"FLIGHTDECK_CAPTURE_PROMPTS": prompts, "FLIGHTDECK_CAPTURE_TOOL_INPUTS": tools} {
				out, f := r.connect(env)
				// A hook follows the variable for its run; the agent's own
				// telemetry cannot, and the person must hear it.
				if !f.CapturePrompts || !f.CaptureToolInputs || strings.Contains(out, name+"=false "+noEffect) != ownTelemetry {
					t.Fatalf("own telemetry %v, %s: saved %+v, said:\n%s", ownTelemetry, name, f, out)
				}
			}
			if out, _ := r.connect(prompts, "--no-capture"); strings.Contains(out, noEffect) {
				t.Fatalf("content is off, and the line is there:\n%s", out)
			}
		}
	})
}

func TestSaved_WhoTheAgentIs(t *testing.T) {
	r := newSavedRun(t, false)
	currentUser = func() (*user.User, error) { return &user.User{Username: `CORP\ana`}, nil }
	_, f := r.connect(map[string]string{"FLIGHTDECK_HOSTNAME": " build-7 "})
	want := localFile()
	want.Hostname = "build-7"
	r.want(f, want)

	// Found once: a machine renamed, and a shell without the variable, do
	// not turn one agent into two.
	hostname = func() (string, error) { return "renamed", nil }
	currentUser = func() (*user.User, error) { return &user.User{Username: "root"}, nil }
	_, f = r.connect(nil)
	r.want(f, want)
	_, f = r.connect(map[string]string{"FLIGHTDECK_HOSTNAME": "build-8"})
	want.Hostname = "build-8"
	r.want(f, want)
}

// A name the system could not give is no name to keep.
func TestSaved_AnUnknownNameIsLookedUpAgain(t *testing.T) {
	r := newSavedRun(t, false)
	knownUser, knownHost := currentUser, hostname
	currentUser = func() (*user.User, error) { return nil, errors.New("no such user") }
	hostname = func() (string, error) { return "", errors.New("no name") }
	_, f := r.connect(nil)
	want := localFile()
	want.User, want.Hostname = "unknown", "unknown"
	r.want(f, want)
	currentUser, hostname = knownUser, knownHost
	_, f = r.connect(nil)
	r.want(f, localFile())
}

func TestReadShell_ASystemThatCannotSay(t *testing.T) {
	newSavedRun(t, false)
	currentUser = func() (*user.User, error) { return nil, errors.New("no such user") }
	hostname = func() (string, error) { return "", nil }
	for _, tc := range []struct {
		env  map[string]string
		want string
	}{{map[string]string{"USER": "ana", "USERNAME": "x"}, "ana"}, {map[string]string{"USERNAME": `CORP\ana`}, "ana"}, {nil, "unknown"}} {
		if sh := readShell(func(n string) string { return tc.env[n] }, ""); sh.User != tc.want || sh.Machine != "unknown" {
			t.Errorf("%v: %+v, want user %s", tc.env, sh, tc.want)
		}
	}
}

func TestSaved_AFileOfANewerFlightdeckStopsTheConnect(t *testing.T) {
	r := newSavedRun(t, false)
	r.connect(nil)
	p, err := r.agent.place()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p.File, []byte(`{"version":2,"written_by":"v9.0.0"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if got := r.run(nil, "--enforce"); got.code != ExitFailed || !strings.Contains(got.stderr, "v9.0.0") {
		t.Fatalf("%+v", got)
	}
}

func TestMain_ChoiceFlagsThatAreRefused(t *testing.T) {
	r := newSavedRun(t, false)
	for _, tc := range []struct {
		args []string
		says string
	}{
		{[]string{"--enforce", "--no-enforce"}, "--enforce and --no-enforce were both given"},
		{[]string{"--capture", "--no-capture"}, "--capture and --no-capture were both given"},
		{[]string{"--billing-mode", "free"}, "--billing-mode takes one of metered, subscription, local, auto"},
		{[]string{"--billing-mode", ""}, "--billing-mode takes one of"},
		{[]string{"--remove", "--yes", "--no-capture"}, "--remove takes no --enforce, --capture or --billing-mode"},
		{[]string{"--remove", "--yes", "--billing-mode", "auto"}, "--remove takes no"},
	} {
		if got := r.run(nil, tc.args...); got.code != ExitUsage || got.stdout != "" || !strings.Contains(got.stderr, tc.says) {
			t.Errorf("%q: %+v; want exit 2 and %q", tc.args, got, tc.says)
		}
	}
}

// ---- Claude Code, whose plugin has the one option ----------------------

func TestMain_ClaudeCodeSavesStops(t *testing.T) {
	f := newFakeClaude(t)
	save := func(value string) string { return `stdin: {"enforcement":"` + value + `"}` }

	// Off is what a new plugin has, so there is nothing to save.
	if r := runMain(t, nil, "", false, "claude-code", "--no-enforce"); r.code != ExitOK || !f.has("installed") || f.has("enforcement") {
		t.Fatalf("--no-enforce on a new connection: %+v", r)
	}
	r := runMain(t, nil, "", false, "claude-code", "--enforce", "--dry-run")
	if r.code != ExitOK || !strings.Contains(r.stdout, "  - turn on stops and token budgets in the plugin's options") || f.has("enforcement") {
		t.Fatalf("--enforce --dry-run: %+v", r)
	}
	f.resetLog(t)
	if r = runMain(t, nil, "", false, "claude-code", "--enforce"); r.code != ExitOK || f.read(t, "enforcement") != "true" ||
		!strings.Contains(r.stdout, "Turned on stops and token budgets.") || !strings.Contains(f.read(t, "calls.log"), save("true")) {
		t.Fatalf("--enforce: %+v\n%s", r, f.read(t, "calls.log"))
	}
	f.resetLog(t)
	for _, args := range [][]string{{"claude-code", "--enforce"}, {"claude-code"}} {
		if r = runMain(t, nil, "", false, args...); r.code != ExitOK || !strings.Contains(r.stdout, "nothing changed") || len(f.changes(t)) != 0 {
			t.Fatalf("%q with stops on: %+v ran %q", args, r, f.changes(t))
		}
	}
	// The listing says what it said before there was the flag.
	if r = runMain(t, nil, "", false); strings.Contains(r.stdout, "stops") {
		t.Fatalf("the listing changed:\n%s", r.stdout)
	}
	if r = runMain(t, nil, "", false, "claude-code", "--no-enforce"); r.code != ExitOK || f.read(t, "enforcement") != "false" || !strings.Contains(r.stdout, "Turned off stops") {
		t.Fatalf("--no-enforce: %+v", r)
	}
}

func TestMain_ClaudeCodeSavesStopsWithAServerOnANewConnection(t *testing.T) {
	f := newFakeClaude(t)
	r := runMain(t, map[string]string{"FLIGHTDECK_TOKEN": testToken}, "", false, "claude-code", "--server", "https://fd.example.com", "--enforce")
	if r.code != ExitOK || f.read(t, "enforcement") != "true" || f.read(t, "server") != "https://fd.example.com" || f.read(t, "token") != testToken ||
		strings.Contains(r.stdout+r.stderr, testToken) {
		t.Fatalf("%+v", r)
	}
}

func TestMain_ClaudeCodeHasNoOptionForTheRest(t *testing.T) {
	for _, tc := range []struct {
		args []string
		says string
	}{
		{[]string{"--no-capture"}, "cannot keep content back for Claude Code: set FLIGHTDECK_CAPTURE_PROMPTS=false where Claude Code starts; nothing changed"},
		{[]string{"--capture=false", "--yes"}, "set FLIGHTDECK_CAPTURE_PROMPTS=false"},
		{[]string{"--billing-mode", "metered"}, "cannot save a billing mode for Claude Code: set FLIGHTDECK_BILLING_MODE where Claude Code starts"},
		{[]string{"--billing-mode", "auto", "--enforce"}, "FLIGHTDECK_BILLING_MODE"},
	} {
		f := newFakeClaude(t)
		r := runMain(t, nil, "", false, append([]string{"claude-code"}, tc.args...)...)
		if r.code != ExitUsage || r.stdout != "" || !strings.Contains(r.stderr, tc.says) || len(f.calls(t)) != 0 {
			t.Errorf("%q: %+v, ran %q; want exit 2, %q and no command run", tc.args, r, f.calls(t), tc.says)
		}
	}
	// What the plugin does anyway is accepted, and changes nothing.
	f := newFakeClaude(t)
	f.set(t, "marketplace", "installed")
	if r := runMain(t, nil, "", false, "claude-code", "--capture"); r.code != ExitOK || !strings.Contains(r.stdout, "nothing changed") || len(f.changes(t)) != 0 {
		t.Fatalf("--capture: %+v", r)
	}
}

func TestMain_StopsAndAClaudeCodeOrPluginTooOldForThem(t *testing.T) {
	f := newOldFakeClaude(t)
	f.set(t, "marketplace", "installed")
	for _, flag := range []string{"--enforce", "--no-enforce"} {
		r := runMain(t, nil, "", false, "claude-code", flag)
		if r.code != ExitOutdated || len(f.changes(t)) != 0 || !strings.Contains(r.stderr, "is connected from inside it, but too old to change the plugin's options") {
			t.Errorf("%s: %+v", flag, r)
		}
	}

	old := map[string]answer{
		"plugin list --json":                       {stdout: `[{"id":"` + pluginID + `","version":"0.8.0","scope":"user","enabled":true}]`},
		"plugin configure " + pluginID + " --json": {stdout: `{"schema":{"server":{},"token":{}},"inputs":{"server":"","token":""},"configured":[]}`},
	}
	for step, a := range currentHelps {
		old[step] = a
	}
	newFakeClaude(t)
	c := NewClaudeCode(newConnector().lookPath, answering(old))
	r := runMainWith(t, c, nil, "", false, "claude-code", "--enforce")
	if r.code != ExitFailed || !strings.Contains(r.stderr, "plugin 0.8.0 has no option for stops and token budgets, so nothing changed: update it with `claude plugin update "+pluginID+" --scope user`") {
		t.Errorf("--enforce with an old plugin: %+v", r)
	}
	// Stops are off there, which is what was asked.
	if r = runMainWith(t, c, nil, "", false, "claude-code", "--no-enforce"); r.code != ExitOK || !strings.Contains(r.stdout, "nothing changed") {
		t.Errorf("--no-enforce with an old plugin: %+v", r)
	}
}
