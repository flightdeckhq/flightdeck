package hookcmd

import (
	"context"
	"os"
	"os/exec"
	"syscall"
	"testing"

	"golang.org/x/sys/windows"
)

// errClosedPipe is what writing the input to a command that ended gives.
var errClosedPipe error = windows.ERROR_NO_DATA

func powerShells(t *testing.T) []shell {
	t.Helper()
	var shells []shell
	for _, name := range []string{"powershell", "pwsh"} {
		path, err := exec.LookPath(name)
		if err != nil {
			if os.Getenv("CI") != "" {
				t.Fatal(err)
			}
			continue
		}
		shells = append(shells, shell{name, func(ctx context.Context, line string) *exec.Cmd {
			return exec.CommandContext(ctx, path, "-NoProfile", "-NonInteractive", "-Command", line)
		}})
	}
	return shells
}

func scriptShells(t *testing.T) []shell { return powerShells(t) }

// codexShells are the two Codex picks from, with the string wrapped as its
// source wraps it: bare after /C for cmd.exe, and for PowerShell followed
// by lines that pass the exit status on.
func codexShells(t *testing.T) []shell {
	shells := []shell{{"cmd", func(ctx context.Context, line string) *exec.Cmd {
		cmd := exec.CommandContext(ctx, os.Getenv("ComSpec"))
		cmd.SysProcAttr = &syscall.SysProcAttr{CmdLine: `cmd.exe /C "` + line + `"`}
		return cmd
	}}}
	for _, sh := range powerShells(t) {
		shells = append(shells, shell{sh.name, func(ctx context.Context, line string) *exec.Cmd {
			return sh.cmd(ctx, line+"\nif ($?) { exit 0 }\nif ($LASTEXITCODE) { exit $LASTEXITCODE }\nexit 1")
		}})
	}
	return shells
}
