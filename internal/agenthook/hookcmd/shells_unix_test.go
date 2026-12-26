//go:build !windows

package hookcmd

import (
	"context"
	"os/exec"
	"strings"
	"syscall"
	"testing"
)

// errClosedPipe is what writing the input to a command that ended gives.
var errClosedPipe = syscall.EPIPE

func dashC(path string) func(context.Context, string) *exec.Cmd {
	return func(ctx context.Context, line string) *exec.Cmd { return exec.CommandContext(ctx, path, "-c", line) }
}

// found is each shell of names this machine has; sh and bash are needed.
func found(t *testing.T, names ...string) []shell {
	t.Helper()
	var shells []shell
	for _, name := range names {
		path, err := exec.LookPath(name)
		if err != nil {
			if name == "sh" || name == "bash" {
				t.Fatal(err)
			}
			continue
		}
		shells = append(shells, shell{name, dashC(path)})
	}
	return shells
}

// codexShells are the login shells Codex may run a hook in.
func codexShells(t *testing.T) []shell { return found(t, "sh", "bash", "zsh", "dash") }

// scriptShells are the ones the other agents run a hook in.
func scriptShells(t *testing.T) []shell { return found(t, "sh", "bash", "zsh") }

// Cursor passes the input as a here-document it appends to the string: the
// braces keep it with the binary.
func TestCursorsHereDocumentReachesTheBinary(t *testing.T) {
	bin, mode := binary(t, works)
	line := must(t)(Cursor(bin, "/x/agents/cursor.json"))
	for _, sh := range scriptShells(t) {
		cmd := sh.cmd(context.Background(), line+" <<'INPUT'\n"+payload+"\nINPUT\n")
		if got := run(t, cmd, mode, ""); !strings.Contains(got.stdout, "PreToolUse") {
			t.Errorf("%s: %+v", sh.name, got)
		}
	}
}
