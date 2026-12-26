package hookplayer

import (
	"context"
	"encoding/base64"
	"encoding/binary"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"unicode/utf16"
)

// CursorTransports is every way Cursor's programs are known to pass a
// payload here, in Windows PowerShell and, where it is installed, in
// PowerShell 7: from a file, with and without a byte-order mark, and as a
// here-string.
func CursorTransports() ([]Transport, error) {
	var all []Transport
	for _, name := range []string{"powershell", "pwsh"} {
		shell, err := exec.LookPath(name)
		if err != nil {
			if name == "powershell" {
				return nil, err
			}
			continue
		}
		fromFile := func(encoding string) func(context.Context, string, []byte, string) (*exec.Cmd, error) {
			return func(ctx context.Context, line string, payload []byte, scratch string) (*exec.Cmd, error) {
				file, err := payloadFile(scratch, payload)
				if err != nil {
					return nil, err
				}
				return script(ctx, shell, inPowerShell(encoding, file, line)), nil
			}
		}
		all = append(all,
			Transport{Name: name + ", file", command: fromFile(withoutMark)},
			Transport{Name: name + ", file with a byte-order mark", command: fromFile(withMark)},
			// Without an encoding named, Windows PowerShell passes text on in
			// ASCII.
			Transport{Name: name + ", here-string", LosesAccents: name == "powershell",
				command: func(ctx context.Context, line string, payload []byte, _ string) (*exec.Cmd, error) {
					return script(ctx, shell, "@'\n"+string(payload)+"\n'@ | "+line+passStatus), nil
				}},
		)
	}
	return all, nil
}

// script runs a text in PowerShell. It is passed in base64, which no quoting
// can change.
func script(ctx context.Context, shell, text string) *exec.Cmd {
	var b []byte
	// Else the report of its progress is on stderr.
	for _, unit := range utf16.Encode([]rune("$ProgressPreference = 'SilentlyContinue'; " + text)) {
		b = binary.LittleEndian.AppendUint16(b, unit)
	}
	return exec.CommandContext(ctx, shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", base64.StdEncoding.EncodeToString(b))
}

// gitBash is the bash beside git: the one on PATH can be WSL's.
func gitBash() (string, error) {
	git, err := exec.LookPath("git")
	if err != nil {
		return "", err
	}
	// git is in cmd, bin or mingw64\bin of the folder that has bin\bash.exe.
	for dir := filepath.Dir(git); dir != filepath.Dir(dir); dir = filepath.Dir(dir) {
		bash := filepath.Join(dir, "bin", "bash.exe")
		if _, err := os.Stat(bash); err == nil {
			return bash, nil
		}
	}
	return "", fmt.Errorf("no bash beside %s", git)
}
