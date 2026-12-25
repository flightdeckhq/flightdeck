// Package hookcmd builds the command strings that `flightdeck connect`
// writes into a coding agent's settings for its hooks. Each agent reads
// some exit status of a hook as a refusal, so every string here turns any
// failure of the binary (missing, older, crashed, not executable) into "no
// decision": exit status 0 and nothing on stdout, or {} for Cursor.
// ARCHITECTURE.md (Coding agents > The hook command) has the table.
package hookcmd

import (
	"errors"
	"fmt"
	"runtime"
	"strings"
	"unicode"

	"github.com/flightdeckhq/flightdeck/internal/agenthook"
)

// ErrNoShortName is the error for a path that needs quotes in cmd.exe and
// for which Windows keeps no short 8.3 name.
var ErrNoShortName = errors.New("windows keeps no short name for it")

// Replaced by tests.
var (
	goos      = runtime.GOOS
	shortName = windowsShortName
)

// Codex is the command of every Codex hook. Codex picks the shell by
// itself, so on Windows the string must work in cmd.exe and in PowerShell:
// ErrNoShortName when no such string exists for these paths.
func Codex(binary, config string) (string, error) {
	h := hook{binary, config, "codex", ""}
	if goos == "windows" {
		return h.anyWindowsShell()
	}
	return h.posix()
}

// GeminiCLI is the command of Gemini CLI's hook for event.
func GeminiCLI(binary, config, event string) (string, error) {
	h := hook{binary, config, "gemini-cli", event}
	if goos == "windows" {
		return h.powerShell()
	}
	return h.posix()
}

// CopilotGate is the command of a GitHub Copilot hook that can refuse, as
// the two members of its settings: Copilot reads one of them by system.
func CopilotGate(binary, config, event string) (bash, powerShell string, err error) {
	h := hook{binary, config, "copilot", event}
	if bash, err = h.posix(); err != nil {
		return "", "", err
	}
	powerShell, err = h.powerShell()
	return bash, powerShell, err
}

// CopilotObserve is a GitHub Copilot hook that only reports, as a program
// and its arguments: it runs without a shell, and its failure is only a
// warning there.
func CopilotObserve(binary, config, event string) (program string, args []string, err error) {
	h := hook{binary, config, "copilot", event}
	if err := h.check(); err != nil {
		return "", nil, err
	}
	return binary, append(h.words(), config), nil
}

// Cursor is the command of every Cursor hook. Cursor wants one JSON object
// whatever happens. The braces keep the hook's input with the binary when
// Cursor appends a here-document to the string.
func Cursor(binary, config string) (string, error) {
	h := hook{binary, config, "cursor", ""}
	if err := h.check(); err != nil {
		return "", err
	}
	if goos == "windows" {
		return "& " + h.line(quotePowerShell) + "; if (-not $?) { '{}' }; exit 0", nil
	}
	return "{ " + h.line(quotePOSIX) + " 2>/dev/null || echo '{}'; }", nil
}

type hook struct{ binary, config, agent, event string }

// check refuses what no string can carry safely.
func (h hook) check() error {
	for _, path := range []string{h.binary, h.config} {
		if !absolute(path) {
			return fmt.Errorf("a hook's command needs an absolute path, not %q", path)
		}
		if strings.ContainsFunc(path, unicode.IsControl) {
			return fmt.Errorf("the path %q has a control character, which a hook's command cannot hold", path)
		}
	}
	if strings.ContainsFunc(h.event, func(r rune) bool { return !unicode.IsLetter(r) }) {
		return fmt.Errorf("%q is not a hook's event", h.event)
	}
	return nil
}

func absolute(path string) bool {
	if goos == "windows" {
		return strings.HasPrefix(path, `\\`) || len(path) > 2 && path[1] == ':' && (path[2] == '\\' || path[2] == '/')
	}
	return strings.HasPrefix(path, "/")
}

// words is what stands between the binary and the config's path.
func (h hook) words() []string {
	words := []string{agenthook.Subcommand, h.agent}
	if h.event != "" {
		words = append(words, h.event)
	}
	return append(words, agenthook.ConfigFlag)
}

func (h hook) line(quote func(string) string) string {
	return quote(h.binary) + " " + strings.Join(h.words(), " ") + " " + quote(h.config)
}

func (h hook) posix() (string, error) {
	if err := h.check(); err != nil {
		return "", err
	}
	return h.line(quotePOSIX) + " 2>/dev/null || exit 0", nil
}

func (h hook) powerShell() (string, error) {
	if err := h.check(); err != nil {
		return "", err
	}
	return "try { & " + h.line(quotePowerShell) + " 2>$null } catch {}; exit 0", nil
}

// anyWindowsShell is a string that both cmd.exe and PowerShell run: a
// cmd.exe command between double quotes. Neither shell can then be given
// quotes around a path, so the paths are ones that need none.
func (h hook) anyWindowsShell() (string, error) {
	if err := h.check(); err != nil {
		return "", err
	}
	var err error
	if h.binary, err = unquoted(h.binary); err != nil {
		return "", err
	}
	if h.config, err = unquoted(h.config); err != nil {
		return "", err
	}
	plain := func(s string) string { return s }
	return `cmd /d /c "` + h.line(plain) + ` 2>nul || exit /b 0"`, nil
}

// unquoted is path without a character that cmd.exe or PowerShell treats
// as special: each folder that has one is replaced by its short name. The
// names after the last such folder stay, since the saved file is known by
// its own name and a short one would lose its .json.
func unquoted(path string) (string, error) {
	for {
		bad := strings.IndexFunc(path, special)
		if bad < 0 {
			return path, nil
		}
		end := len(path)
		if i := strings.IndexAny(path[bad:], `\/`); i >= 0 {
			end = bad + i
		}
		short, err := shortName(path[:end])
		if err != nil || strings.ContainsFunc(short, special) {
			return "", fmt.Errorf("%s needs quotes in a command, and %w", path[:end], ErrNoShortName)
		}
		path = short + path[end:]
	}
}

// special reports a character of a Windows path that is not safe bare in
// cmd.exe and between double quotes in PowerShell. It allows what is known
// to be safe in both.
func special(r rune) bool {
	return !unicode.IsLetter(r) && !unicode.IsDigit(r) && !strings.ContainsRune(`\/:._-~`, r)
}

func quotePOSIX(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}

// quotePowerShell doubles every character PowerShell takes for a single
// quote, the typographic ones included.
func quotePowerShell(s string) string {
	var b strings.Builder
	b.WriteByte('\'')
	for _, r := range s {
		if strings.ContainsRune("'\u2018\u2019\u201a\u201b", r) {
			b.WriteRune(r)
		}
		b.WriteRune(r)
	}
	b.WriteByte('\'')
	return b.String()
}
