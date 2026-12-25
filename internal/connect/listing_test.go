package connect

import (
	"os/exec"
	"regexp"
	"testing"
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
