package writer

import (
	"encoding/json"
	"os"
	"slices"
	"testing"
)

// signalVocabulary is tests/fixtures/session_signals.json: every signal
// the product sends. The plugins, the OTLP dialects and the sensor test
// their signals against the same file.
type signalVocabulary struct {
	ToolInputMetadata []string `json:"tool_input_metadata"`
	ToolInputKeys     []string `json:"tool_input_keys"`
	Signals           map[string]struct {
		ToolInput bool                `json:"tool_input"`
		Sources   map[string][]string `json:"sources"`
	} `json:"signals"`
}

func loadSignalVocabulary(t *testing.T) signalVocabulary {
	t.Helper()
	raw, err := os.ReadFile("../../../tests/fixtures/session_signals.json")
	if err != nil {
		t.Fatal(err)
	}
	var v signalVocabulary
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatal(err)
	}
	if len(v.Signals) == 0 {
		t.Fatal("session_signals.json lists no signals")
	}
	return v
}

func sortedUnique(values []string) []string {
	out := slices.Clone(values)
	slices.Sort(out)
	return slices.Compact(out)
}

// The capture gate covers exactly the signals that carry a tool's input
// and keeps exactly their metadata keys.
func TestToolInputSignalsMatchTheSharedVocabulary(t *testing.T) {
	v := loadSignalVocabulary(t)
	var gated, metadata []string
	for signal, entry := range v.Signals {
		if len(entry.Sources) == 0 {
			t.Errorf("%s names no source", signal)
		}
		if !entry.ToolInput {
			continue
		}
		gated = append(gated, signal)
		for _, keys := range entry.Sources {
			metadata = append(metadata, keys...)
		}
	}
	if got, want := sortedUnique(ToolInputSignals), sortedUnique(gated); !slices.Equal(got, want) {
		t.Errorf("ToolInputSignals = %v, the shared list marks %v", got, want)
	}
	if got, want := sortedUnique(ToolInputSignalMetadata), sortedUnique(v.ToolInputMetadata); !slices.Equal(got, want) {
		t.Errorf("ToolInputSignalMetadata = %v, the shared list has %v", got, want)
	}
	if got, want := sortedUnique(metadata), sortedUnique(v.ToolInputMetadata); !slices.Equal(got, want) {
		t.Errorf("the tool input signals' sources send the metadata keys %v, tool_input_metadata has %v", got, want)
	}
	for _, key := range v.ToolInputKeys {
		if slices.Contains(ToolInputSignalMetadata, key) {
			t.Errorf("%s holds tool input and is kept as metadata", key)
		}
	}
}

// Every listed signal with every key its sources send: the metadata is
// no content, and tool input is content on the signals that carry it.
func TestRemoveInlineContent_EverySharedSignal(t *testing.T) {
	v := loadSignalVocabulary(t)
	for signal, entry := range v.Signals {
		data := map[string]string{}
		for _, keys := range entry.Sources {
			for _, key := range keys {
				data[key] = "about the call"
			}
		}
		metadata := signalPayload(t, signal, data)
		if out, held, err := RemoveInlineContent("session_signal", metadata); err != nil || held || string(out) != string(metadata) {
			t.Errorf("%s with metadata only: held %v, left %s, err %v", signal, held, out, err)
		}
		if !entry.ToolInput {
			continue
		}
		for _, key := range v.ToolInputKeys {
			data[key] = "the call's input"
		}
		out, held, err := RemoveInlineContent("session_signal", signalPayload(t, signal, data))
		if err != nil || !held || string(out) != string(metadata) {
			t.Errorf("%s with tool input: held %v, left %s, want %s, err %v", signal, held, out, metadata, err)
		}
	}
}

func signalPayload(t *testing.T, signal string, data map[string]string) []byte {
	t.Helper()
	raw, err := json.Marshal(map[string]any{"signal": signal, "signal_data": data})
	if err != nil {
		t.Fatal(err)
	}
	return raw
}
