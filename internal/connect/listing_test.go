package connect

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"
)

// Claude Code's block of the listing, word for word in every state it can
// be in: people and the documentation know these lines, and what other
// agents need of the listing must not move them.
func TestMain_TheListingOfClaudeCodeWordForWord(t *testing.T) {
	const (
		head    = "Coding agents flightdeck connect can connect:\n\n  Claude Code (claude-code)\n"
		found   = "    found          " + standInVersionLine + " at <claude>\n"
		foundV1 = "    found          2.1.283 (Claude Code) at <claude>\n"
		tail    = "\nflightdeck connect <agent> connects one, --remove disconnects it; flightdeck connect --help has the flags.\n"
	)
	for _, tc := range []struct {
		name string
		old  bool
		set  []string
		fail string // FAKE_CLAUDE_FAIL
		conn func() Connector
		want string
	}{
		{name: "not connected", want: head + found + "    not connected  connect it with: flightdeck connect claude-code\n" + tail},
		{name: "connected with a token", set: []string{"marketplace", "installed", "server=https://flightdeck.example.com", "token=" + testToken},
			want: head + found + "    connected      plugin 0.9.0, reporting to https://flightdeck.example.com, a token saved\n" + tail},
		{name: "connected where nothing answers", set: []string{"marketplace", "installed"},
			want: head + found + "    connected      plugin 0.9.0, reporting to the local server at http://localhost:4000, no token saved\n" +
				"    no answer      no Flightdeck answers at http://localhost:4000 yet: start it with `flightdeck`, and sessions are recorded from then on\n" + tail},
		{name: "turned off", set: []string{"marketplace", "installed", "disabled"},
			want: head + found + "    turned off     the plugin is installed but disabled; flightdeck connect claude-code turns it on\n" + tail},
		{name: "too old", old: true,
			want: head + foundV1 + "    too old        this version has no `claude plugin configure` and no --json on `claude plugin marketplace add`, which flightdeck connect needs: " +
				"update it with `claude update`, then run flightdeck connect claude-code again; or install the plugin from inside Claude Code: " +
				"/plugin marketplace add flightdeckhq/flightdeck, then /plugin install flightdeck@flightdeck-plugins\n" + tail},
		{name: "too old and connected from inside", old: true, set: []string{"marketplace", "installed"},
			want: head + foundV1 + "    connected      plugin 0.9.0; this version of Claude Code cannot show the server it reports to: update Claude Code to see or change it\n" + tail},
		{name: "too old and turned off", old: true, set: []string{"marketplace", "installed", "disabled"},
			want: head + foundV1 + "    turned off     the plugin is installed but turned off, and this version of Claude Code is too old for flightdeck connect: " +
				"turn the plugin on from inside Claude Code (/plugin), or update Claude Code and run flightdeck connect claude-code\n" + tail},
		{name: "its command does not answer", conn: func() Connector {
			return NewClaudeCode(exec.LookPath, answering(map[string]answer{"--version": {stderr: "boom\n", fail: true}}))
		}, want: head + "    found          <claude>, but it does not answer: `claude --version` failed: boom\n" + tail},
		{name: "a status that cannot be read", conn: func() Connector {
			return NewClaudeCode(exec.LookPath, answering(map[string]answer{"plugin list --json": {stderr: "boom\n", fail: true}}))
		}, want: head + found + "    status unknown `claude plugin list --json` failed: boom\n" + tail},
	} {
		t.Run(tc.name, func(t *testing.T) {
			stand := newFakeClaude
			if tc.old {
				stand = newOldFakeClaude
			}
			f := stand(t)
			f.set(t, tc.set...)
			var c Connector = newConnector()
			if tc.conn != nil {
				c = tc.conn()
			}
			r := runMainWith(t, c, nil, "", false)
			// Windows spells the extension as PATHEXT does, .EXE.
			got := regexp.MustCompile("(?i)"+regexp.QuoteMeta(f.exe)).ReplaceAllString(r.stdout, "<claude>")
			if r.code != ExitOK || r.stderr != "" || got != tc.want {
				t.Fatalf("exit %d, stderr %q, listing:\n%s\nwant:\n%s", r.code, r.stderr, got, tc.want)
			}
		})
	}
}

// testAgent is a connector whose answers a test sets. Its status reads
// files, as every connector's but Claude Code's.
type testAgent struct {
	id, name, preview string
	det               Detection
	detErr            error
	st                Status
	stErr             error
	connectErr        error
	remove            Plan
	onDetect          func()
}

func (a *testAgent) ID() string     { return a.id }
func (a *testAgent) Name() string   { return a.name }
func (a *testAgent) Traits() Traits { return Traits{Enforce: true, Capture: true, Preview: a.preview} }
func (a *testAgent) Detect(context.Context) (Detection, error) {
	if a.onDetect != nil {
		a.onDetect()
	}
	return a.det, a.detErr
}
func (a *testAgent) Status(context.Context) (Status, error) { return a.st, a.stErr }
func (a *testAgent) PlanConnect(context.Context, Target) (Plan, error) {
	return Plan{}, a.connectErr
}
func (a *testAgent) PlanDisconnect(context.Context) (Plan, error) { return a.remove, nil }

// fiveAgents are connectors with the ids and names of the coding agents
// beside Claude Code, none of them on this machine.
func fiveAgents() (codex, opencode, gemini, copilot, cursor *testAgent) {
	absent := func(id, name, command string) *testAgent {
		return &testAgent{id: id, name: name, det: Detection{Missing: "no " + command + " command on PATH"}, st: Status{Gone: true}}
	}
	codex, opencode = absent("codex", "Codex CLI", "codex"), absent("opencode", "OpenCode", "opencode")
	gemini, copilot = absent("gemini-cli", "Gemini CLI", "gemini"), absent("copilot", "GitHub Copilot", "copilot")
	cursor = absent("cursor", "Cursor (Grok Build)", "cursor-agent")
	cursor.preview = "it has not been run against a live Cursor"
	return codex, opencode, gemini, copilot, cursor
}

// runRegistry runs the command with the connectors of reg, nothing
// answering at the default server.
func runRegistry(t *testing.T, reg Registry, args ...string) mainResult {
	t.Helper()
	var stdout, stderr strings.Builder
	code := Main(context.Background(), args, IO{
		Registry: reg,
		Getenv:   func(name string) string { return map[string]string{"FLIGHTDECK_DATA_DIR": t.TempDir()}[name] },
		Stdin:    strings.NewReader(""), Stdout: &stdout, Stderr: &stderr,
		Answers: func(_ context.Context, server string) bool { return server == "http://localhost:4100" },
	})
	return mainResult{code, stdout.String(), stderr.String()}
}

const (
	listingHead = "Coding agents flightdeck connect can connect:\n"
	listingTail = "\nflightdeck connect <agent> connects one, --remove disconnects it; flightdeck connect --help has the flags.\n"
)

func TestMain_TheListingOfSeveralAgents(t *testing.T) {
	yes, no := true, false
	codex, opencode, gemini, copilot, cursor := fiveAgents()
	codex.det = Detection{Found: true, Path: "/home/ana/.local/bin/codex", Version: "codex-cli 0.180.0"}
	codex.st = Status{Installed: true, Enabled: true, Integration: "telemetry and hooks", Server: "http://localhost:4100", Enforcement: &no, Capture: &yes,
		Note: `its hooks wait for your approval: start codex once and choose "Trust all and continue"`}
	gemini.det = Detection{Found: true, Path: "/home/ana/.npm-global/bin/gemini", Version: "0.74.1"}
	reg := Registry{codex, opencode, gemini, copilot, cursor}
	want := listingHead + `
  Codex CLI (codex)
    found          codex-cli 0.180.0 at /home/ana/.local/bin/codex
    connected      telemetry and hooks, reporting to http://localhost:4100, no token saved, stops off
    to do          its hooks wait for your approval: start codex once and choose "Trust all and continue"

  Gemini CLI (gemini-cli)
    found          0.74.1 at /home/ana/.npm-global/bin/gemini
    not connected  connect it with: flightdeck connect gemini-cli

  Not found here: OpenCode (opencode), GitHub Copilot (copilot), Cursor (Grok Build) (cursor, preview)
` + listingTail
	if r := runRegistry(t, reg); r.code != ExitOK || r.stderr != "" || r.stdout != want {
		t.Fatalf("exit %d, stderr %q, listing:\n%s\nwant:\n%s", r.code, r.stderr, r.stdout, want)
	}

	// The rest of what a block can say.
	codex.st.Note, codex.st.Enforcement, codex.st.Capture, codex.st.TokenSaved = "", &yes, &no, true
	codex.st.Update = "hooks of 0.11.0; this flightdeck brings 0.12.0"
	opencode.det = Detection{Found: true, Path: "/bin/opencode", Version: "1.18.0", Outdated: "it needs 1.18.29"}
	opencode.st = Status{Installed: true, Enabled: true, Integration: "plugin", Version: "0.11.0", Server: "http://localhost:4100"}
	gemini.st = Status{Installed: true, Integration: "telemetry", TurnOn: "its saved server is gone; run flightdeck connect gemini-cli"}
	copilot.det = Detection{Elsewhere: "on Windows, at /mnt/c/npm/copilot; run flightdeck connect copilot in Windows PowerShell"}
	cursor.det = Detection{Found: true, Path: "/bin/cursor-agent"}
	cursor.detErr = errors.New("`cursor-agent --version` did not finish in time")
	want = listingHead + `
  Codex CLI (codex)
    found          codex-cli 0.180.0 at /home/ana/.local/bin/codex
    connected      telemetry and hooks, reporting to http://localhost:4100, a token saved, stops on, content kept back
    update due     hooks of 0.11.0; this flightdeck brings 0.12.0; flightdeck connect codex installs it

  OpenCode (opencode)
    found          1.18.0 at /bin/opencode
    connected      plugin 0.11.0, reporting to http://localhost:4100, no token saved

  Gemini CLI (gemini-cli)
    found          0.74.1 at /home/ana/.npm-global/bin/gemini
    turned off     its saved server is gone; run flightdeck connect gemini-cli

  GitHub Copilot (copilot)
    elsewhere      on Windows, at /mnt/c/npm/copilot; run flightdeck connect copilot in Windows PowerShell

  Cursor (Grok Build) (cursor, preview)
    found          /bin/cursor-agent, but it does not answer: ` + "`cursor-agent --version`" + ` did not finish in time
` + listingTail
	if r := runRegistry(t, reg); r.code != ExitOK || r.stdout != want {
		t.Fatalf("exit %d, listing:\n%s\nwant:\n%s", r.code, r.stdout, want)
	}

	// Too old and not connected: what to do instead of connecting it.
	opencode.st = Status{}
	if r := runRegistry(t, Registry{opencode}); !strings.Contains(r.stdout, "\n    too old        it needs 1.18.29\n") {
		t.Fatalf("listing:\n%s", r.stdout)
	}
}

// An agent that is gone while Flightdeck's files remain keeps a block of
// its own; the installers have nothing to offer for it, and --remove
// takes the files out.
func TestMain_AnAgentThatIsGone(t *testing.T) {
	codex, opencode, gemini, copilot, cursor := fiveAgents()
	codex.st = Status{Gone: true, Installed: true, Enabled: true, Integration: "telemetry and hooks", Location: "/home/ana/.codex/config.toml"}
	gemini.st = Status{Gone: true, Installed: true, Integration: "telemetry", Location: "/home/ana/.gemini/settings.json"}
	copilot.stErr = errors.New("read /home/ana/.copilot/hooks/flightdeck.json: permission denied")
	removed := false
	codex.remove = Plan{Done: "Removed.", Steps: []Step{{Summary: "take them out", Run: func(context.Context) (string, error) {
		removed = true
		return "", nil
	}}}}
	reg := Registry{codex, opencode, gemini, copilot, cursor}
	want := listingHead + `
  Codex CLI (codex)
    not found      no codex command on PATH
    left behind    Flightdeck's telemetry and hooks are still in /home/ana/.codex/config.toml; take them out with: flightdeck connect codex --remove

  Gemini CLI (gemini-cli)
    not found      no gemini command on PATH
    left behind    Flightdeck's telemetry is still in /home/ana/.gemini/settings.json; take it out with: flightdeck connect gemini-cli --remove

  GitHub Copilot (copilot)
    not found      no copilot command on PATH
    status unknown read /home/ana/.copilot/hooks/flightdeck.json: permission denied

  Not found here: OpenCode (opencode), Cursor (Grok Build) (cursor, preview)
` + listingTail
	if r := runRegistry(t, reg); r.code != ExitOK || r.stdout != want {
		t.Fatalf("exit %d, listing:\n%s\nwant:\n%s", r.code, r.stdout, want)
	}
	if r := runRegistry(t, reg, "--detected"); r.code != ExitOK || r.stdout != "" {
		t.Fatalf("--detected: %+v; want no line for an agent that is gone", r)
	}
	if r := runRegistry(t, reg, "codex", "--remove", "--yes"); r.code != ExitOK || !removed {
		t.Fatalf("--remove: %+v", r)
	}

	// Another system's command on this machine does not hide what is left.
	gemini.det = Detection{Elsewhere: "on Windows, at /mnt/c/npm/gemini"}
	copilot.det = Detection{Elsewhere: "on Windows, at /mnt/c/npm/copilot"}
	want = listingHead + `
  Gemini CLI (gemini-cli)
    elsewhere      on Windows, at /mnt/c/npm/gemini
    left behind    Flightdeck's telemetry is still in /home/ana/.gemini/settings.json; take it out with: flightdeck connect gemini-cli --remove

  GitHub Copilot (copilot)
    elsewhere      on Windows, at /mnt/c/npm/copilot
    status unknown read /home/ana/.copilot/hooks/flightdeck.json: permission denied
` + listingTail
	if r := runRegistry(t, Registry{gemini, copilot}); r.code != ExitOK || r.stdout != want {
		t.Fatalf("exit %d, listing:\n%s\nwant:\n%s", r.code, r.stdout, want)
	}
}

func TestMain_DetectedMarksAPreview(t *testing.T) {
	codex, opencode, _, _, cursor := fiveAgents()
	codex.det, cursor.det = Detection{Found: true}, Detection{Found: true}
	codex.st = Status{Installed: true, Enabled: true}
	want := "codex\tconnected\tCodex CLI\ncursor\tnot-connected\tCursor (Grok Build)\tpreview\n"
	if r := runRegistry(t, Registry{codex, opencode, cursor}, "--detected"); r.code != ExitOK || r.stdout != want {
		t.Fatalf("exit %d, %q; want %q", r.code, r.stdout, want)
	}
}

// allStartedTimeout bounds the wait for every agent to be asked at once:
// it is met only when the agents are asked one after the other.
const allStartedTimeout = 10 * time.Second

// Each agent answers only once all of them were asked, which can happen
// only when they are asked side by side; the order printed stays the
// registry's.
func TestMain_AgentsAreAskedSideBySide(t *testing.T) {
	for _, args := range [][]string{nil, {"--detected"}} {
		codex, opencode, gemini, copilot, cursor := fiveAgents()
		agents := []*testAgent{codex, opencode, gemini, copilot, cursor}
		var started sync.WaitGroup
		started.Add(len(agents))
		all := make(chan struct{})
		go func() {
			started.Wait()
			close(all)
		}()
		var reg Registry
		for _, a := range agents {
			a.det = Detection{Found: true, Path: "/bin/" + a.id, Version: "1"}
			a.onDetect = func() {
				started.Done()
				select {
				case <-all:
				case <-time.After(allStartedTimeout):
					t.Errorf("%s was asked before the others had started", a.id)
				}
			}
			reg = append(reg, a)
		}
		r := runRegistry(t, reg, args...)
		at := -1
		for _, a := range agents {
			i := strings.Index(r.stdout, a.name)
			if i <= at {
				t.Fatalf("%q: %s is out of order in:\n%s", args, a.id, r.stdout)
			}
			at = i
		}
	}
}

// A connector's id and name follow the client type registry, which the
// dashboard's labels, the ids and the MCP policy scopes use.
func TestConnectorsAreNamedAsTheClientTypeRegistryNamesThem(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "contracts", "client_types.json"))
	if err != nil {
		t.Fatal(err)
	}
	var registry struct {
		ClientTypes []struct {
			ID        string `json:"id"`
			Label     string `json:"label"`
			AgentType string `json:"agent_type"`
		} `json:"client_types"`
	}
	if err := json.Unmarshal(data, &registry); err != nil {
		t.Fatal(err)
	}
	codex, opencode, gemini, copilot, cursor := fiveAgents()
	for _, c := range append(Default(), codex, opencode, gemini, copilot, cursor) {
		found := false
		for _, ct := range registry.ClientTypes {
			if ct.ID != strings.ReplaceAll(c.ID(), "-", "_") {
				continue
			}
			found = true
			if ct.AgentType != "coding" || !strings.HasPrefix(c.Name(), ct.Label) {
				t.Errorf("%s is named %q; client type %s is %q with agent_type %q", c.ID(), c.Name(), ct.ID, ct.Label, ct.AgentType)
			}
		}
		if !found {
			t.Errorf("%s is no client type of contracts/client_types.json", c.ID())
		}
	}
}
