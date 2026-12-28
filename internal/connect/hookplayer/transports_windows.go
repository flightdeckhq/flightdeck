package hookplayer

import (
	"context"
	"encoding/base64"
	"encoding/binary"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"unicode/utf16"

	"golang.org/x/sys/windows"
)

// The code pages a console is given. With the second one Windows PowerShell
// puts a byte-order mark before whatever it pipes into a program, on top of
// the one of $OutputEncoding. A console has it on a Windows that is set to
// use UTF-8 everywhere, and after chcp 65001.
const (
	oemConsole  = "[System.Text.Encoding]::GetEncoding(437)"
	utf8Console = "[System.Text.Encoding]::UTF8"
)

// CursorTransports is every way Cursor's programs are known to pass a
// payload here, in Windows PowerShell and, where it is installed, in
// PowerShell 7: from a file, with and without a byte-order mark, and as a
// here-string. In Windows PowerShell also from a file with two marks.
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
		all = append(all,
			fromFile(name+", file", shell, oemConsole, withoutMark, 0),
			fromFile(name+", file with a byte-order mark", shell, oemConsole, withMark, 1),
		)
		// Without an encoding named, Windows PowerShell passes text on in
		// ASCII.
		here := asHereString(name+", here-string", shell, oemConsole, "", 0)
		here.LosesAccents = name == "powershell"
		all = append(all, here)
		if name == "powershell" {
			all = append(all, fromFile(name+", file with two byte-order marks", shell, utf8Console, withMark, 2))
		}
	}
	return all, nil
}

func fromFile(name, shell, console, encoding string, marks int) Transport {
	return Transport{Name: name, Marks: marks, about: about(shell, console, encoding),
		command: func(ctx context.Context, line string, payload []byte, scratch string) (*exec.Cmd, error) {
			file, err := payloadFile(scratch, payload)
			if err != nil {
				return nil, err
			}
			return script(ctx, shell, console, inPowerShell(encoding, file, line)), nil
		}}
}

func asHereString(name, shell, console, encoding string, marks int) Transport {
	return Transport{Name: name, Marks: marks, about: about(shell, console, encoding),
		command: func(ctx context.Context, line string, payload []byte, _ string) (*exec.Cmd, error) {
			return script(ctx, shell, console, output(encoding)+"@'\n"+string(payload)+"\n'@ | "+line+passStatus), nil
		}}
}

func about(shell, console, encoding string) func(context.Context) *exec.Cmd {
	return func(ctx context.Context) *exec.Cmd {
		return script(ctx, shell, console, output(encoding)+
			`"PowerShell $($PSVersionTable.PSVersion) $($PSVersionTable.PSEdition), `+
			"`$OutputEncoding"+` $($OutputEncoding.WebName) with a mark of $($OutputEncoding.GetPreamble().Length) bytes, `+
			`its console's code pages $([Console]::InputEncoding.CodePage) in and $([Console]::OutputEncoding.CodePage) out"`)
	}
}

// ownConsole says which code pages the console of this program has, which no
// transport depends on.
func ownConsole() string {
	in, errIn := windows.GetConsoleCP()
	out, errOut := windows.GetConsoleOutputCP()
	if errIn != nil || errOut != nil {
		return "the tests have no console"
	}
	return fmt.Sprintf("the tests' own console has %d in and %d out", in, out)
}

// output is the part of a text for PowerShell that sets the encoding it
// writes to a program in, "" for the one it has.
func output(encoding string) string {
	if encoding == "" {
		return ""
	}
	return "$OutputEncoding = " + encoding + "; "
}

// script runs a text in PowerShell. It is passed in base64, which no quoting
// can change. The process has a console of its own, without a window: a code
// page belongs to the console, so in a shared one a transport would change it
// for the others, and for the terminal the tests are started from.
func script(ctx context.Context, shell, console, text string) *exec.Cmd {
	var b []byte
	// Else the report of its progress is on stderr.
	text = "$ProgressPreference = 'SilentlyContinue'; [Console]::InputEncoding = " + console + "; " + text
	for _, unit := range utf16.Encode([]rune(text)) {
		b = binary.LittleEndian.AppendUint16(b, unit)
	}
	cmd := exec.CommandContext(ctx, shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", base64.StdEncoding.EncodeToString(b))
	cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: windows.CREATE_NO_WINDOW}
	return cmd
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
