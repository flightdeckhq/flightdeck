package handlers

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"
)

// sharedSignals reads what tests/fixtures/session_signals.json lists for
// the source: each signal's signal_data keys. The worker's capture gate
// is tested against the same file.
func sharedSignals(t *testing.T, source string) map[string][]string {
	t.Helper()
	raw, err := os.ReadFile("../../../tests/fixtures/session_signals.json")
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Signals map[string]struct {
			Sources map[string][]string `json:"sources"`
		} `json:"signals"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	out := map[string][]string{}
	for signal, entry := range doc.Signals {
		if keys, ok := entry.Sources[source]; ok {
			slices.Sort(keys)
			out[signal] = keys
		}
	}
	if len(out) == 0 {
		t.Fatalf("session_signals.json lists no signal of %s", source)
	}
	return out
}

// checkSharedSignal fails when a session_signal the Claude Code dialect
// mapped, or one of its signal_data keys, is not in the shared list.
// mapAll calls it, so it covers every signal a test maps through mapAll,
// and none that a test maps by calling MapLogs itself.
func checkSharedSignal(t *testing.T, p map[string]any) {
	t.Helper()
	signal, _ := p["signal"].(string)
	keys, ok := sharedSignals(t, "otlp_claude_code")[signal]
	if !ok {
		t.Errorf("signal %q is not in session_signals.json for otlp_claude_code", signal)
	}
	data, _ := p["signal_data"].(map[string]any)
	for key := range data {
		if !slices.Contains(keys, key) {
			t.Errorf("signal_data.%s of %q is not in session_signals.json for otlp_claude_code", key, signal)
		}
	}
}

// The dialect sends every signal and key the shared list has for it: a
// refused built-in tool and a refused MCP tool, whose telemetry carries
// the call's input, hold what the call was about and never the input.
func TestClaudeCodeSignalsMatchTheSharedVocabulary(t *testing.T) {
	sent := map[string][]string{}
	for _, scenario := range []string{"bash-json-prompts", "mcp-json"} {
		reqs := ccLogRequests(t, scenario)
		for _, r := range recordsOf(reqs) {
			if newOTLPAttrs(r.GetAttributes()).text("event.name") == "tool_decision" {
				setAttr(r, "decision", strVal("reject"))
				setAttr(r, "tool_input", strVal(`{"command":"tool-input-mark"}`))
				setAttr(r, "tool_parameters", strVal(`{"bash_command":"tool-input-mark","mcp_server_name":"files","mcp_tool_name":"read"}`))
			}
		}
		d, _ := newTestDialect(newFakeStore())
		events, _, _ := mapAll(t, d, reqs)
		for _, ev := range ofType(events, "session_signal") {
			if strings.Contains(string(ev.Raw), "tool-input-mark") {
				t.Errorf("%s: the signal holds the call's input: %s", scenario, ev.Raw)
			}
			signal := ev.P["signal"].(string)
			for key := range ev.P["signal_data"].(map[string]any) {
				if !slices.Contains(sent[signal], key) {
					sent[signal] = append(sent[signal], key)
				}
			}
			slices.Sort(sent[signal])
		}
	}
	if want := sharedSignals(t, "otlp_claude_code"); !reflect.DeepEqual(sent, want) {
		t.Errorf("the dialect sends %v, the shared list has %v", sent, want)
	}
}
