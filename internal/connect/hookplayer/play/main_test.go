package main

import (
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

const scenario = "../../../../tests/fixtures/agents/cursor-docs-2026-12-26/mcp"

func TestPlay(t *testing.T) {
	hooks := filepath.Join(t.TempDir(), "hooks.json")
	says, refuses := "echo '{}'", "exit 2"
	if runtime.GOOS == "windows" {
		says, refuses = "cmd /c 'echo {}'", "cmd /c exit 2"
	}
	text := fmt.Sprintf(`{"version": 1, "hooks": {"beforeSubmitPrompt": [{"command": %q}], "beforeMCPExecution": [{"command": %q}], "stop": [{"command": %q}]}}`, says, refuses, says)
	if err := os.WriteFile(hooks, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	var out strings.Builder
	if err := run(t.Context(), []string{"--hooks", hooks, scenario}, &out); err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{scenario, "4.000s  beforeSubmitPrompt   exit 0 in ", ": {}", "beforeMCPExecution   exit 2 in ", "REFUSED: ", "after the refusal; no hook", "not reached"} {
		if !strings.Contains(out.String(), want) {
			t.Errorf("no %q in\n%s", want, &out)
		}
	}
}

func TestPlayNeedsAHooksFileAndAScenario(t *testing.T) {
	// A hooks.json where Cursor would look for one is not taken.
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("USERPROFILE", home)
	if err := os.MkdirAll(filepath.Join(home, ".cursor"), 0o700); err != nil {
		t.Fatal(err)
	}
	hooks := filepath.Join(home, ".cursor", "hooks.json")
	if err := os.WriteFile(hooks, []byte(`{"version":1,"hooks":{}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{scenario}, {"--hooks", hooks}, {"--hooks", hooks, "--transport", "post", scenario}, {"--hooks", hooks, "gone"}, {"--hooks", "gone", scenario}, {"--what"}} {
		var out strings.Builder
		if err := run(t.Context(), args, &out); err == nil {
			t.Errorf("%q: %s", args, &out)
		}
	}
}
