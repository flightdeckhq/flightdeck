//go:build !windows

package hookplayer

import (
	"bytes"
	"context"
	"encoding/base64"
	"os/exec"
	"runtime"
)

// CursorTransports is every way Cursor's programs are known to pass a
// payload here, in each shell this machine has: on stdin, through a pipe, and
// as a here-document appended to the command. The last one gives the payload
// to the last part of the command only.
func CursorTransports() ([]Transport, error) {
	var all []Transport
	for _, name := range []string{"sh", "bash", "zsh"} {
		shell, err := exec.LookPath(name)
		if err != nil {
			if name == "sh" {
				return nil, err
			}
			continue
		}
		script := func(ctx context.Context, text string) *exec.Cmd { return exec.CommandContext(ctx, shell, "-c", text) }
		about := func(ctx context.Context) *exec.Cmd {
			return script(ctx, `echo "$0, bash ${BASH_VERSION:-no}, zsh ${ZSH_VERSION:-no}"`)
		}
		all = append(all,
			Transport{Name: name + ", stdin", about: about, command: func(ctx context.Context, line string, payload []byte, _ string) (*exec.Cmd, error) {
				cmd := script(ctx, line)
				cmd.Stdin = bytes.NewReader(payload)
				return cmd, nil
			}},
			Transport{Name: name + ", pipe", about: about, command: func(ctx context.Context, line string, payload []byte, _ string) (*exec.Cmd, error) {
				return script(ctx, "printf %s '"+base64.StdEncoding.EncodeToString(payload)+"' | base64 -d | "+line), nil
			}},
			Transport{Name: name + ", here-document", about: about, command: func(ctx context.Context, line string, payload []byte, _ string) (*exec.Cmd, error) {
				return script(ctx, line+" <<'END_OF_PAYLOAD'\n"+string(payload)+"\nEND_OF_PAYLOAD\n"), nil
			}},
		)
	}
	return all, nil
}

func gitBash() (string, error) { return exec.LookPath("bash") }

func ownConsole() string { return runtime.GOOS + "/" + runtime.GOARCH }
