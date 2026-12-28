// Package fakeclaude is a stand-in for Claude Code's `claude` CLI that the
// connect tests run on Windows, where scripts/fake-claude.sh (the POSIX
// stand-in the Unix tests and the install gate run) cannot. A test copies
// its own test binary into a directory on PATH as claude.exe; the binary's
// TestMain sees that name (Is) and runs Main instead of the tests. It
// answers the commands the Claude Code connector runs with the same
// output, state files, log and faults as the shell stand-in, whose header
// documents them. The two are held to the same assertions, the shell one
// by the Unix runs and this one by the Windows run, and on Unix
// internal/connect's TestFakeClaude_TheTwoStandInsAgree runs both through
// one command sequence and compares what they print, exit with, log and
// keep.
package fakeclaude

import (
	"bufio"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// Name is the executable name a test gives its copy of the test binary.
const Name = "claude"

// sleepArg is the first argument of the child the stand-in starts for
// FAKE_CLAUDE_HANG_CHILD: the same executable, which only sleeps.
const sleepArg = "__fake_claude_sleep__"

// defaultHang is how long a hung step sleeps unless FAKE_CLAUDE_HANG_SECS
// says otherwise, as the shell stand-in's default: far past any step's
// timeout, so only the kill ends it.
const defaultHang = 600 * time.Second

const plugin = "flightdeck@flightdeck-plugins"

// Is reports whether the running executable is a test binary's copy
// named claude, which runs Main and not the tests.
func Is() bool {
	exe, err := os.Executable()
	if err != nil {
		return false
	}
	base := strings.TrimSuffix(strings.ToLower(filepath.Base(exe)), ".exe")
	return base == Name
}

// Main runs the stand-in with args (the words after the program name),
// and returns its exit status.
func Main(args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	if len(args) == 2 && args[0] == sleepArg {
		secs, err := strconv.Atoi(args[1])
		if err != nil {
			// The stand-in itself starts this child with a number; anything
			// else is a mistake in the test, not a hang to simulate.
			_, _ = fmt.Fprintln(stderr, "fake claude: the sleeper takes a number of seconds:", err)
			return 2
		}
		time.Sleep(time.Duration(secs) * time.Second)
		return 0
	}
	state := os.Getenv("FAKE_CLAUDE_STATE")
	if state == "" {
		_, _ = fmt.Fprintln(stderr, "fake claude: FAKE_CLAUDE_STATE must name the stand-in state directory")
		return 2
	}
	if err := os.MkdirAll(state, 0o700); err != nil {
		_, _ = fmt.Fprintln(stderr, "fake claude:", err)
		return 2
	}
	s := &stand{state: state, out: stdout, errw: stderr}
	// "argv:" and a space before each argument, as the shell stand-in
	// writes it: a call with no arguments logs "argv:" alone.
	argv := "argv:"
	for _, arg := range args {
		argv += " " + arg
	}
	s.log(argv)

	steps := map[string]string{
		"--version":                                             "version",
		"plugin configure --help":                               "configure-help",
		"plugin marketplace add --help":                         "marketplace-add-help",
		"plugin list --json":                                    "list",
		"plugin marketplace list --json":                        "marketplace-list",
		"plugin marketplace add flightdeckhq/flightdeck --json": "marketplace-add",
		"plugin install " + plugin + " --scope user --json":     "install",
		"plugin enable " + plugin:                               "enable",
		"plugin configure " + plugin + " --json":                "configure-read",
		"plugin configure " + plugin + " --values-stdin --json": "configure",
		"plugin uninstall " + plugin + " --scope user --json":   "uninstall",
	}
	step, ok := steps[strings.Join(args, " ")]
	if !ok {
		_, _ = fmt.Fprintf(stderr, "fake claude: unexpected command: %s\n", strings.Join(args, " "))
		return 64
	}
	s.step = step

	hang := defaultHang
	if secs, err := strconv.Atoi(os.Getenv("FAKE_CLAUDE_HANG_SECS")); err == nil {
		hang = time.Duration(secs) * time.Second
	}
	if listed(os.Getenv("FAKE_CLAUDE_HANG"), step) {
		time.Sleep(hang)
		return 0
	}
	if listed(os.Getenv("FAKE_CLAUDE_HANG_CHILD"), step) {
		// A child that holds the output open, as a CLI's hung git clone
		// does: it inherits the stand-in's stdout and stderr.
		exe, err := os.Executable()
		if err != nil {
			_, _ = fmt.Fprintln(stderr, "fake claude:", err)
			return 2
		}
		child := exec.Command(exe, sleepArg, strconv.Itoa(int(hang/time.Second)))
		child.Stdout, child.Stderr = stdout, stderr
		if err := child.Start(); err != nil {
			_, _ = fmt.Fprintln(stderr, "fake claude:", err)
			return 2
		}
		s.write("child.pid", strconv.Itoa(child.Process.Pid)+"\n")
		_ = child.Wait()
	}
	if listed(os.Getenv("FAKE_CLAUDE_FAIL"), step) {
		return s.fail("simulated "+step+" failure", "simulated")
	}
	s.old = os.Getenv("FAKE_CLAUDE_OLD_CLI") != ""
	return s.run(stdin)
}

// stand is one run of the stand-in.
type stand struct {
	state, step string
	out, errw   io.Writer
	// old is FAKE_CLAUDE_OLD_CLI: the stand-in answers as Claude Code
	// 2.1.283, which has no `plugin configure` and no --json on `plugin
	// marketplace add`.
	old bool
}

// The help texts, as the shell stand-in prints them: Claude Code
// 2.1.283's for `plugin configure --help` (the help of `claude plugin`,
// since it has no configure command) and 2.1.358's, and `plugin
// marketplace add --help` around the --json line 2.1.283 lacks.
const (
	oldConfigureHelp = `Usage: claude plugin|plugins [options] [command]

Manage Claude Code plugins

Options:
  -h, --help                           Display help for command

Commands:
  disable [options] [plugin]           Disable an enabled plugin
  enable [options] <plugin>            Enable a disabled plugin
  install|i [options] <plugin>         Install a plugin from available
                                       marketplaces (use plugin@marketplace for
                                       specific marketplace)
  list [options]                       List installed plugins
  marketplace                          Manage Claude Code marketplaces
  uninstall|remove [options] <plugin>  Uninstall an installed plugin
  update [options] <plugin>            Update a plugin to the latest version
                                       (restart required to apply)
`
	configureHelp = `Usage: claude plugin configure [options] <plugin>

Show a plugin's options and which are unset, or save values from stdin with
--values-stdin

Options:
  -h, --help      Display help for command
  --json          Output as JSON
  --values-stdin  Read option values from stdin as a JSON object of single-line
                  strings; options left out keep their values
`
	marketplaceAddHelpHead = `Usage: claude plugin marketplace add [options] <source>

Add a marketplace from a URL, path, or GitHub repo

Options:
  --claudeai           Add the marketplace of this name that claude.ai hosts for
                       you, by its listed name or its local name (see: claude
                       plugin marketplace list)
  -h, --help           Display help for command
`
	marketplaceAddHelpJSON = `  --json               Print one machine-readable result line as the last line
                       on stdout (same exit codes)
`
	marketplaceAddHelpTail = `  --scope <scope>      Where to declare the marketplace: user (default),
                       project, or local
  --sparse <paths...>  Limit checkout to specific directories via git
                       sparse-checkout (for monorepos). Example: --sparse
                       .claude-plugin plugins
`
)

// refuse answers as Claude Code 2.1.283's argument parser refuses a
// command or an option it does not know: a line on stderr, nothing on
// stdout, exit status 1, before anything runs.
func (s *stand) refuse(what string) int {
	_, _ = fmt.Fprintf(s.errw, "error: unknown %s\n", what)
	return 1
}

func listed(list, step string) bool {
	return strings.Contains(","+list+",", ","+step+",")
}

func (s *stand) path(name string) string { return filepath.Join(s.state, name) }

func (s *stand) has(name string) bool {
	_, err := os.Stat(s.path(name))
	return err == nil
}

func (s *stand) read(name string) string {
	data, _ := os.ReadFile(s.path(name))
	return string(data)
}

func (s *stand) write(name, content string) {
	_ = os.WriteFile(s.path(name), []byte(content), 0o600)
}

func (s *stand) remove(names ...string) {
	for _, name := range names {
		_ = os.Remove(s.path(name))
	}
}

func (s *stand) log(line string) {
	f, err := os.OpenFile(s.path("calls.log"), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return
	}
	defer func() { _ = f.Close() }()
	_, _ = fmt.Fprintln(f, line)
}

func (s *stand) printf(format string, args ...any) { _, _ = fmt.Fprintf(s.out, format, args...) }

// fail answers as Claude Code reports the step's failure: exit status 1,
// the reason on stderr and, for the steps that print a result line, one
// with outcome "failed" and code as its failureCode.
func (s *stand) fail(message, code string) int {
	escaped := strings.ReplaceAll(message, `"`, `\"`)
	what := fmt.Sprintf("%s plugin %q", s.step, plugin)
	switch s.step {
	case "marketplace-add":
		what = "add marketplace"
		s.printf("{\"command\":%q,\"outcome\":\"failed\",\"message\":\"%s\",\"failureCode\":%q}\n", s.step, escaped, code)
	case "install", "uninstall":
		s.printf("{\"command\":%q,\"outcome\":\"failed\",\"plugin\":%q,\"scope\":\"user\",\"message\":\"%s\",\"failureCode\":%q}\n", s.step, plugin, escaped, code)
	case "enable":
	default:
		_, _ = fmt.Fprintln(s.errw, message)
		return 1
	}
	_, _ = fmt.Fprintf(s.errw, "✘ Failed to %s: %s\n", what, message)
	return 1
}

// notInstalled is how `plugin configure` answers for a plugin that is not
// installed: a line on stderr, nothing on stdout, exit status 1.
func (s *stand) notInstalled() int {
	_, _ = fmt.Fprintf(s.errw, "No installed plugin has the id %q. Use its full id (name@marketplace), as `claude plugin list` shows it.\n", plugin)
	return 1
}

// jsonList is a JSON array of words as Claude Code prints one in an
// object's member.
func jsonList(words ...string) string {
	if len(words) == 0 {
		return "[]"
	}
	return "[\n    \"" + strings.Join(words, "\",\n    \"") + "\"\n  ]"
}

// unconfigured is the list of options with no saved value.
func (s *stand) unconfigured() string {
	var words []string
	if s.read("server") == "" {
		words = append(words, "server")
	}
	if !s.has("token") {
		words = append(words, "token")
	}
	if !s.has("enforcement") {
		words = append(words, "enforcement")
	}
	return jsonList(words...)
}

// The JSON the stand-in prints, as recorded from Claude Code 2.1.358. The
// plugin list holds one of its built-in plugins, and the options' schema
// has no descriptions.
const (
	installedEntry = `  {
    "id": %q,
    "version": "0.9.0",
    "scope": "user",
    "enabled": %t,
    "installPath": %q,
    "installedAt": "2026-12-24T10:00:00.000Z",
    "lastUpdated": "2026-12-24T10:00:00.000Z",
    "projectEnabled": false,
    "hasUserConfig": true
  },
`
	builtinEntry = `  {
    "id": "cc-plugin-agents-md@builtin",
    "version": "unknown",
    "scope": "user",
    "enabled": true,
    "hasUserConfig": true,
    "displayName": "AGENTS.md",
    "summary": "AGENTS.md as project instructions",
    "category": "model-input",
    "defaultEnabled": true
  }
`
	marketplaceEntry = `[
  {
    "name": "flightdeck-plugins",
    %s,
    "installLocation": %q
  }
]
`
	// The server value goes into the JSON as it is: a test saves it
	// already escaped, as Claude Code prints it.
	optionsObject = `{
  "pluginId": %q,
  "displayName": "flightdeck",
  "schema": {
    "server": {
      "type": "string",
      "title": "Flightdeck server"
    },
    "token": {
      "type": "string",
      "title": "Flightdeck token",
      "sensitive": true
    },
    "enforcement": {
      "type": "boolean",
      "title": "Enforcement"
    }
  },
  "inputs": {
    "server": "%s",
    "token": "",
    "enforcement": "%s"
  },
  "choices": {
    "enforcement": [
      "true",
      "false"
    ]
  },
  "configured": %s,
  "unconfigured": %s
}
`
	savedObject = `{
  "pluginId": %q,
  "displayName": "flightdeck",
  "saved": %s,
  "unconfigured": %s
}
`
)

// jsonValue reads a string member from the one-line JSON object the
// connector sends, as the shell stand-in's sed does: the pattern's last
// match, as sed's greedy prefix finds it (and as a JSON parser keeps the
// last of a repeated member). ok reports whether the object has such a
// member, an empty value included.
func jsonValue(body, key string) (value string, ok bool) {
	pattern := regexp.MustCompile(`"` + regexp.QuoteMeta(key) + `" *: *"([^"]*)"`)
	all := pattern.FindAllStringSubmatch(body, -1)
	if len(all) == 0 {
		return "", false
	}
	return all[len(all)-1][1], true
}

func (s *stand) run(stdin io.Reader) int {
	switch s.step {
	case "version":
		version := os.Getenv("FAKE_CLAUDE_VERSION")
		switch {
		case version != "":
		case s.old:
			version = "2.1.283 (Claude Code)"
		default:
			version = "2.1.358 (Claude Code)"
		}
		s.printf("%s\n", version)
	case "configure-help":
		if s.old {
			s.printf("%s", oldConfigureHelp)
		} else {
			s.printf("%s", configureHelp)
		}
	case "marketplace-add-help":
		s.printf("%s", marketplaceAddHelpHead)
		if !s.old {
			s.printf("%s", marketplaceAddHelpJSON)
		}
		s.printf("%s", marketplaceAddHelpTail)
	case "list":
		s.printf("[\n")
		if s.has("installed") {
			s.printf(installedEntry, plugin, !s.has("disabled"), filepath.Join(s.state, "cache"))
		}
		s.printf("%s]\n", builtinEntry)
	case "marketplace-list":
		if !s.has("marketplace") {
			s.printf("[]\n")
			break
		}
		members := s.read("marketplace")
		if members == "" {
			members = "\"source\": \"github\",\n    \"repo\": \"flightdeckhq/flightdeck\""
		}
		s.printf(marketplaceEntry, members, filepath.Join(s.state, "marketplace"))
	case "marketplace-add":
		if s.old {
			return s.refuse("option '--json'")
		}
		s.write("marketplace", "")
		s.printf("%s\n", `{"command":"marketplace-add","outcome":"ok","marketplace":"flightdeck-plugins","message":"Cloning via SSH: git@github.com:flightdeckhq/flightdeck.git\nRefreshing marketplace cache (timeout: 120s)…\nCloning repository (timeout: 120s): git@github.com:flightdeckhq/flightdeck.git\nClone complete, validating marketplace…\nCleaning up old marketplace cache…\nSuccessfully added marketplace: flightdeck-plugins (declared in user settings)"}`)
	case "install":
		if !s.has("marketplace") {
			return s.fail(`Plugin "flightdeck" not found in marketplace "flightdeck-plugins". No marketplace by that name has been added. Check the name. `+
				"If it's right, ask whoever shared the plugin for the marketplace's source (a GitHub repository, git URL, or path), "+
				"run `claude plugin marketplace add <source>`, then run the install again.", "not_found")
		}
		s.write("installed", "")
		s.remove("disabled")
		s.printf("{\"command\":\"install\",\"outcome\":\"ok\",\"plugin\":%q,\"pluginId\":%q,\"scope\":\"user\",\"message\":\"Successfully installed plugin: %s (scope: user)\\n3 userConfig options not yet set — run /plugin configure %s in Claude Code, or pass --config KEY=VALUE.\",\"unsetOptionCount\":3}\n",
			plugin, plugin, plugin, plugin)
	case "enable":
		// Claude Code turns on a plugin that is not installed without a word.
		if s.has("installed") && !s.has("disabled") {
			return s.fail(`Plugin "`+plugin+`" is already enabled`, "already_enabled")
		}
		s.remove("disabled")
		s.printf("✔ Successfully enabled plugin: flightdeck (scope: user)\n")
	case "configure-read":
		if s.old {
			return s.refuse("command 'configure'")
		}
		if !s.has("installed") {
			return s.notInstalled()
		}
		server := s.read("server")
		var configured []string
		if server != "" {
			configured = append(configured, "server")
		}
		if s.has("token") {
			configured = append(configured, "token")
		}
		enforcement := "false"
		if s.has("enforcement") {
			enforcement = s.read("enforcement")
			configured = append(configured, "enforcement")
		}
		s.printf(optionsObject, plugin, server, enforcement, jsonList(configured...), s.unconfigured())
	case "configure":
		// Refused before stdin is read, as the parser refuses it.
		if s.old {
			return s.refuse("command 'configure'")
		}
		if !s.has("installed") {
			return s.notInstalled()
		}
		data, _ := io.ReadAll(bufio.NewReader(stdin))
		body := strings.TrimRight(string(data), "\r\n")
		s.log("stdin: " + body)
		var saved []string
		// The server option is saved when the object has a server member
		// (an empty value is saved empty): Claude Code parses the object
		// and saves the options it names, so the word "server" as another
		// member's value is not that option. The shell stand-in decides
		// it with the same pattern.
		if server, ok := jsonValue(body, "server"); ok {
			s.write("server", server)
			saved = append(saved, "server")
		}
		// Claude Code keeps a saved token when it is given an empty one.
		if token, _ := jsonValue(body, "token"); token != "" {
			s.write("token", token)
			saved = append(saved, "token")
		}
		if enforcement, _ := jsonValue(body, "enforcement"); enforcement != "" {
			s.write("enforcement", enforcement)
			saved = append(saved, "enforcement")
		}
		s.printf(savedObject, plugin, jsonList(saved...), s.unconfigured())
	case "uninstall":
		if !s.has("installed") {
			return s.fail(`Plugin "`+plugin+`" not found in installed plugins`, "not_installed")
		}
		s.remove("installed", "disabled", "server", "token", "enforcement")
		s.printf("{\"command\":\"uninstall\",\"outcome\":\"ok\",\"plugin\":%q,\"pluginId\":%q,\"scope\":\"user\",\"keptData\":false,\"message\":\"Successfully uninstalled plugin: flightdeck (scope: user)\"}\n",
			plugin, plugin)
	}
	return 0
}
