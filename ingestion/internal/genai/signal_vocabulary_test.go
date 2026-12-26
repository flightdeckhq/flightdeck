package genai

import (
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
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

// The recordings of every framework send exactly the signals and the
// signal_data keys the shared list has for this dialect, capture on or
// off.
func TestSignalsMatchTheSharedVocabulary(t *testing.T) {
	sent := map[string]map[string]bool{}
	for _, fw := range []string{fxPydantic, fxStrands, fxOpenAI, fxADK} {
		ents, err := os.ReadDir(filepath.Join(fixtureRoot, fw))
		if err != nil {
			t.Fatal(err)
		}
		for _, e := range ents {
			for _, ft := range loadScenario(t, fw, e.Name()) {
				for _, capture := range []bool{true, false} {
					for _, p := range ofType(Resolve(inputOf(ft, capture)), "session_signal") {
						signal := p["signal"].(string)
						if sent[signal] == nil {
							sent[signal] = map[string]bool{}
						}
						for key := range p["signal_data"].(map[string]any) {
							sent[signal][key] = true
						}
					}
				}
			}
		}
	}
	got := map[string][]string{}
	for signal, keys := range sent {
		got[signal] = slices.Sorted(maps.Keys(keys))
	}
	if want := sharedSignals(t, "otlp_genai"); !reflect.DeepEqual(got, want) {
		t.Errorf("the dialect sends %v, the shared list has %v", got, want)
	}
}
