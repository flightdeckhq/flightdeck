package connect

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// The Node.js check of a connect. The stand-in claude answers for Claude
// Code; `node` is the test's own, so the one on the machine that runs the
// tests decides nothing.

// testNodePath is where the test's node is found. Nothing runs from it.
const testNodePath = "/test/bin/node"

const nodeWarningStart = "The plugin's hooks run on Node.js 22 or later, and this shell finds "

// fakeNode is the node a connector meets: absent, or what it answers.
type fakeNode struct {
	absent bool
	stdout string
	err    error
	// asked is each run's timeout and arguments.
	asked []string
}

// connector is the Claude Code connector with that node.
func (n *fakeNode) connector() *ClaudeCode {
	return NewClaudeCode(
		func(name string) (string, error) {
			switch {
			case name != nodeCommand:
				return exec.LookPath(name)
			case n.absent:
				return "", exec.ErrNotFound
			}
			return testNodePath, nil
		},
		func(ctx context.Context, timeout time.Duration, stdin []byte, path string, args ...string) ([]byte, []byte, error) {
			if path != testNodePath {
				return Exec(ctx, timeout, stdin, path, args...)
			}
			n.asked = append(n.asked, fmt.Sprintf("%s %s", timeout, strings.Join(args, " ")))
			return []byte(n.stdout), nil, n.err
		})
}

func TestClaudeCode_TheNodeCheck(t *testing.T) {
	for _, tc := range []struct {
		name string
		node fakeNode
		// finds is what the warning says the shell finds, "" for no warning.
		finds string
	}{
		{"missing", fakeNode{absent: true}, "none"},
		{"too old", fakeNode{stdout: "v18.19.0\n"}, "v18.19.0"},
		{"the last one too old", fakeNode{stdout: "v21.7.3\r\n"}, "v21.7.3"},
		{"the oldest supported", fakeNode{stdout: "v22.0.0\n"}, ""},
		{"newer", fakeNode{stdout: "v24.15.0\n"}, ""},
		{"a pre-release", fakeNode{stdout: "v25.0.0-nightly2025\n"}, ""},
		{"three digits", fakeNode{stdout: "v100.1.0\n"}, ""},
		// Nothing is known about these, so nothing is said.
		{"too slow to answer", fakeNode{err: fmt.Errorf("%w: 10s", ErrTimeout)}, ""},
		{"one that fails", fakeNode{err: errors.New("exit status 126")}, ""},
		{"one that prints no version", fakeNode{stdout: "no version is set for command node\n"}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFakeClaude(t)
			c := tc.node.connector()
			plan, err := c.PlanConnect(context.Background(), Target{})
			if err != nil || len(plan.Steps) != 2 || plan.Caution != "" {
				t.Fatalf("plan = %+v, %v; want the connect planned as ever", plan, err)
			}
			want := ""
			if tc.finds != "" {
				want = "\n" + nodeWarningStart + tc.finds + "; install it, or Claude Code will report every hook as failed."
			}
			for name, text := range map[string]string{"notice": plan.Notice, "done": plan.Done, "unchanged": plan.Unchanged} {
				if !strings.HasSuffix(text, want) || (want == "" && strings.Contains(text, "Node.js")) {
					t.Errorf("%s = %q; want it to end with %q", name, text, want)
				}
			}
			if !tc.node.absent && !slices.Equal(tc.node.asked, []string{"10s --version"}) {
				t.Errorf("node was run as %q; want --version once, under ten seconds", tc.node.asked)
			}
			// Never a refusal: the steps run and connect.
			if err := plan.Apply(context.Background(), func(string) {}); err != nil || !f.has("installed") {
				t.Fatalf("Apply: %v; want it connected", err)
			}
		})
	}
}

func TestMain_TheNodeWarning(t *testing.T) {
	f := newFakeClaude(t)
	c := (&fakeNode{absent: true}).connector()
	run := func(args ...string) mainResult {
		t.Helper()
		r := runMainWith(t, c, nil, "", false, args...)
		if r.code != ExitOK {
			t.Fatalf("%q: %+v; want exit status 0", args, r)
		}
		return r
	}
	says := func(r mainResult) int { return strings.Count(r.stdout, nodeWarningStart+"none; install it") }

	if r := run("claude-code", "--dry-run"); says(r) != 1 {
		t.Errorf("--dry-run: %q; want the warning once", r.stdout)
	}
	// Nobody sees the plan's notice here: the closing lines carry it.
	if r := run("claude-code", "--yes"); says(r) != 1 || !strings.Contains(r.stdout, "Claude Code is connected") || !f.has("installed") {
		t.Errorf("--yes: %q; want connected, with the warning once", r.stdout)
	}
	if r := run("claude-code"); says(r) != 1 || !strings.Contains(r.stdout, "already connected") {
		t.Errorf("connected already: %q; want the warning once", r.stdout)
	}
	// A node found on PATH and run for real.
	if r := runMain(t, nil, "", false, "claude-code"); r.code != ExitOK || strings.Contains(r.stdout, "Node.js") {
		t.Errorf("with the test's node: %+v; want nothing about Node.js", r)
	}
	// Only a connect needs Node.js.
	for _, args := range [][]string{{}, {"--detected"}, {"claude-code", "--remove", "--yes"}} {
		if r := run(args...); strings.Contains(r.stdout+r.stderr, "Node.js") {
			t.Errorf("%q: %+v; want nothing about Node.js", args, r)
		}
	}
}

// The oldest Node.js the check accepts is the one the plugin declares.
func TestMinNodeMajorIsThePlugins(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "plugin", "package.json"))
	if err != nil {
		t.Fatal(err)
	}
	var pkg struct {
		Engines struct {
			Node string `json:"node"`
		} `json:"engines"`
	}
	if err := json.Unmarshal(data, &pkg); err != nil {
		t.Fatal(err)
	}
	if want := fmt.Sprintf(">=%d", minNodeMajor); pkg.Engines.Node != want {
		t.Fatalf("plugin/package.json engines.node is %q; the connect check wants %q", pkg.Engines.Node, want)
	}
}
