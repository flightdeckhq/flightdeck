// Command recorder records what Cursor hands to its hooks, for a person who
// has Cursor. tests/agents/README.md has the steps.
//
//	cursor-recorder <new folder>
//
// It makes a workspace to open in Cursor, whose hooks run this program, and
// prints what to ask there. Each hook then adds one line to
// recording/hooks.jsonl in that folder. The payload is reduced in memory
// first (package cursorpayload), so its texts never reach the disk, and
// Cursor is always answered "no decision".
package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/agenthook"
	"github.com/flightdeckhq/flightdeck/internal/agenthook/hookcmd"
	"github.com/flightdeckhq/flightdeck/internal/connect/cursorpayload"
)

// maxInput bounds a payload held in memory: a tool's input and output are a
// few megabytes in the worst case.
const maxInput = 32 << 20

// hookTimeout is what each entry gives the recorder, in seconds: Cursor waits
// for some of the hooks, and one that adds a line takes milliseconds.
const hookTimeout = 10

// settings is recorder.json, which the hooks' command names. It stands beside
// the recording and not in it: a path can name the person.
type settings struct {
	Workspace string `json:"workspace"`
}

// recordingDir is the folder of a recording, beside the settings.
const recordingDir = "recording"

func main() { os.Exit(run(os.Args[1:], os.Stdin, os.Stdout, os.Stderr)) }

func run(args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	if len(args) > 0 && args[0] == agenthook.Subcommand {
		// Whatever goes wrong, Cursor gets its answer. stderr shows only in
		// Cursor's log of hooks, if at all.
		if err := record(args[1:], stdin, time.Now()); err != nil {
			_, _ = fmt.Fprintln(stderr, "cursor-recorder:", err)
		}
		_, _ = fmt.Fprintln(stdout, "{}")
		return 0
	}
	if len(args) != 1 || strings.HasPrefix(args[0], "-") {
		_, _ = fmt.Fprintln(stderr, "usage: cursor-recorder <new folder>")
		return 2
	}
	self, err := os.Executable()
	if err == nil {
		err = start(runtime.GOOS, self, args[0], stdout)
	}
	if err != nil {
		_, _ = fmt.Fprintln(stderr, "cursor-recorder:", err)
		return 1
	}
	return 0
}

// start makes the folder and says what to do in it. self is this program,
// which the hooks run.
func start(system, self, folder string, out io.Writer) error {
	// PowerShell does not run a file without the extension. It hands it to
	// Windows, which asks the person what to open it with, and the hook
	// counts as one that worked.
	if system == "windows" && !strings.EqualFold(filepath.Ext(self), ".exe") {
		return fmt.Errorf("no hook can run %s: its name has to end in .exe", self)
	}
	folder, err := filepath.Abs(folder)
	if err != nil {
		return err
	}
	if left, err := os.ReadDir(folder); err == nil && len(left) > 0 {
		return fmt.Errorf("%s is not empty: name a new folder", folder)
	}
	workspace, recording := filepath.Join(folder, "workspace"), filepath.Join(folder, recordingDir)
	for _, dir := range []string{filepath.Join(workspace, ".cursor"), recording} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			return err
		}
	}
	// Cursor names the workspace by its real path.
	if real, err := filepath.EvalSymlinks(workspace); err == nil {
		workspace = real
	}
	config := filepath.Join(folder, "recorder.json")
	if err := write(config, settings{workspace}); err != nil {
		return err
	}
	line, err := hookcmd.Cursor(self, config)
	if err != nil {
		return err
	}
	if strings.Contains(line, "//") {
		return errors.New("cursor takes // in a command for a comment: use paths without it")
	}
	hooks := map[string][]map[string]any{}
	for _, event := range cursorpayload.Events() {
		entry := map[string]any{"command": line, "timeout": hookTimeout}
		if event == "stop" || event == "subagentStop" {
			entry["loop_limit"] = nil // or another hook's follow-ups end the recording
		}
		hooks[event] = []map[string]any{entry}
	}
	if err := write(filepath.Join(workspace, ".cursor", "hooks.json"), map[string]any{"version": 1, "hooks": hooks}); err != nil {
		return err
	}
	_, _ = fmt.Fprintf(out, "1. Open this folder in Cursor and trust it:\n     %s\n2. Send these prompts, one at a time, each after the answer to the one before:\n", workspace)
	for _, p := range cursorpayload.Prompts {
		_, _ = fmt.Fprintf(out, "     %s\n", p.Text)
		if p.Then != "" {
			_, _ = fmt.Fprintf(out, "       (%s)\n", p.Then)
		}
	}
	_, _ = fmt.Fprintf(out, "3. Close Cursor's window.\n4. Read the recording before you give it to anybody:\n     %s\n", filepath.Join(recording, cursorpayload.File))
	return nil
}

func write(file string, v any) error {
	var b bytes.Buffer
	e := json.NewEncoder(&b)
	e.SetEscapeHTML(false)
	e.SetIndent("", "  ")
	if err := e.Encode(v); err != nil {
		return err
	}
	return os.WriteFile(file, b.Bytes(), 0o600)
}

// record adds the line for one hook. args are cursor --config <file>, as the
// string of package hookcmd has them.
func record(args []string, stdin io.Reader, now time.Time) error {
	input, err := io.ReadAll(io.LimitReader(stdin, maxInput+1))
	if err != nil {
		return err
	}
	if len(args) != 3 || args[1] != agenthook.ConfigFlag {
		return errors.New("a hook's command names the recorder's settings")
	}
	var s settings
	b, err := os.ReadFile(args[2])
	if err == nil {
		err = json.Unmarshal(b, &s)
	}
	if err != nil {
		return err
	}
	h := cursorpayload.Hook{T: now.UnixMilli()}
	payload, marked := bytes.CutPrefix(input, []byte("\ufeff"))
	h.Mark = marked
	switch {
	case len(bytes.TrimSpace(payload)) == 0:
		h.Problem = cursorpayload.NoInput
	case len(input) > maxInput:
		h.Problem = cursorpayload.TooLarge
	default:
		if h.Payload, err = (cursorpayload.Reducer{Workspace: s.Workspace}).Payload(payload); err != nil {
			h.Problem = cursorpayload.NoObject(len(payload))
		}
	}
	var line bytes.Buffer
	e := json.NewEncoder(&line)
	e.SetEscapeHTML(false)
	if err := e.Encode(h); err != nil {
		return err
	}
	f, err := os.OpenFile(filepath.Join(filepath.Dir(args[2]), recordingDir, cursorpayload.File), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	// One write: hooks that run at once each add a whole line.
	_, err = f.Write(line.Bytes())
	return errors.Join(err, f.Close())
}
