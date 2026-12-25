package store

import (
	"testing"
)

// sampleCatalogue is a small catalogue in the shape pricing_refresh.py
// writes, covering each mapping rule.
const sampleCatalogue = `{
 "source": "test",
 "refreshed": "2026-10-25",
 "models": {
  "claude-sonnet-4-5": {
   "litellm_provider": "anthropic", "mode": "chat",
   "input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05,
   "cache_read_input_token_cost": 3e-07,
   "cache_creation_input_token_cost": 3.75e-06,
   "cache_creation_input_token_cost_above_1hr": 6e-06,
   "input_cost_per_token_above_200k_tokens": 6e-06,
   "output_cost_per_token_above_200k_tokens": 2.25e-05,
   "cache_creation_input_token_cost_above_1hr_above_200k_tokens": 1.2e-05,
   "provider_specific_entry": {"fast": 2}
  },
  "us.anthropic.claude-sonnet-4-5-20250929-v1:0": {
   "litellm_provider": "bedrock_converse", "mode": "chat",
   "input_cost_per_token": 3.3e-06, "output_cost_per_token": 1.65e-05
  },
  "anthropic.claude-sonnet-4-5-20250929-v1:0": {
   "litellm_provider": "bedrock", "mode": "chat",
   "input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05
  },
  "vertex_ai/claude-sonnet-4-5@20250929": {
   "litellm_provider": "vertex_ai-anthropic_models", "mode": "chat",
   "input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05,
   "deprecation_date": "2026-09-29"
  },
  "azure/eu/gpt-4o": {
   "litellm_provider": "azure", "mode": "chat",
   "input_cost_per_token": 2.75e-06, "output_cost_per_token": 1.1e-05
  },
  "azure/global/gpt-4o": {
   "litellm_provider": "azure", "mode": "chat",
   "input_cost_per_token": 2.6e-06, "output_cost_per_token": 1e-05
  },
  "azure/gpt-4o": {
   "litellm_provider": "azure", "mode": "chat",
   "input_cost_per_token": 2.5e-06, "output_cost_per_token": 1e-05
  },
  "bedrock/eu-west-1/anthropic.claude-haiku-4-5-20251001-v1:0": {
   "litellm_provider": "bedrock", "mode": "chat",
   "input_cost_per_token": 1.1e-06, "output_cost_per_token": 5.5e-06
  },
  "global.anthropic.claude-haiku-4-5-20251001-v1:0": {
   "litellm_provider": "bedrock_converse", "mode": "chat",
   "input_cost_per_token": 1e-06, "output_cost_per_token": 5e-06
  },
  "gpt-5.1": {
   "litellm_provider": "openai", "mode": "chat",
   "input_cost_per_token": 1.25e-06, "output_cost_per_token": 1e-05,
   "input_cost_per_token_priority": 2.5e-06,
   "output_cost_per_reasoning_token": 1e-05
  },
  "xai/grok-4": {
   "litellm_provider": "xai", "mode": "chat",
   "input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05
  },
  "text-embedding-3-small": {
   "litellm_provider": "openai", "mode": "embedding",
   "input_cost_per_token": 2e-08
  },
  "some-other-host/model": {
   "litellm_provider": "together_ai", "mode": "chat",
   "input_cost_per_token": 1e-06, "output_cost_per_token": 1e-06
  },
  "no-input-rate": {"litellm_provider": "openai", "mode": "chat"}
 }
}`

func rowsByKey(t *testing.T, rows []PriceRow) map[rowKey]PriceRow {
	t.Helper()
	out := make(map[rowKey]PriceRow, len(rows))
	for _, r := range rows {
		k := rowKey{r.ModelID, r.Platform}
		if _, dup := out[k]; dup {
			t.Fatalf("duplicate row %v", k)
		}
		out[k] = r
	}
	return out
}

func approx(a, b float64) bool {
	d := a - b
	return d < 1e-9 && d > -1e-9
}

func TestParseCatalogue_MapsEachRule(t *testing.T) {
	rows, err := parseCatalogue([]byte(sampleCatalogue))
	if err != nil {
		t.Fatalf("parseCatalogue: %v", err)
	}
	got := rowsByKey(t, rows)

	sonnet, ok := got[rowKey{"claude-sonnet-4-5", platformDirect}]
	if !ok {
		t.Fatal("direct claude-sonnet-4-5 row missing")
	}
	if !approx(sonnet.Input, 3) || !approx(sonnet.Output, 15) || !approx(sonnet.CacheRead, 0.3) ||
		!approx(sonnet.CacheWrite5m, 3.75) || !approx(sonnet.CacheWrite1h, 6) {
		t.Errorf("sonnet base rates wrong: %+v", sonnet)
	}
	if sonnet.Provider != "anthropic" || sonnet.Source != sourceCatalogue {
		t.Errorf("sonnet provider/source wrong: %+v", sonnet)
	}
	if sonnet.TierThreshold == nil || *sonnet.TierThreshold != 200_000 ||
		!approx(*sonnet.TierInput, 6) || !approx(*sonnet.TierOutput, 22.5) ||
		!approx(*sonnet.TierCacheWrite1h, 12) || !approx(*sonnet.TierCacheRead, 0.3) {
		t.Errorf("sonnet tier wrong: %+v", sonnet)
	}
	if sonnet.FastMultiplier == nil || *sonnet.FastMultiplier != 2 {
		t.Errorf("sonnet fast multiplier wrong: %v", sonnet.FastMultiplier)
	}

	// The regional inference profile canonicalises to the same row as the
	// base Bedrock id; the base id's price wins.
	bedrock, ok := got[rowKey{"claude-sonnet-4-5-20250929", platformBedrock}]
	if !ok || !approx(bedrock.Input, 3) {
		t.Errorf("bedrock row should come from the base id: %+v", bedrock)
	}
	vertex, ok := got[rowKey{"claude-sonnet-4-5", platformVertex}]
	if !ok || vertex.DeprecatedOn == nil || *vertex.DeprecatedOn != "2026-09-29" {
		t.Errorf("vertex row wrong: %+v", vertex)
	}
	// The key naming no region carries the standard price; a data-zone
	// or global key does not replace it.
	if azure, ok := got[rowKey{"gpt-4o", platformAzure}]; !ok || !approx(azure.Input, 2.5) {
		t.Errorf("azure gpt-4o should take the standard key's price: %+v", azure)
	}
	// With no standard key, the global profile beats a region-pinned key.
	if haiku, ok := got[rowKey{"claude-haiku-4-5-20251001", platformBedrock}]; !ok || !approx(haiku.Input, 1) {
		t.Errorf("bedrock haiku should take the global profile's price: %+v", haiku)
	}
	gpt, ok := got[rowKey{"gpt-5.1", platformDirect}]
	if !ok || gpt.PriorityMultiplier == nil || !approx(*gpt.PriorityMultiplier, 2) ||
		gpt.Reasoning == nil || !approx(*gpt.Reasoning, 10) {
		t.Errorf("gpt-5.1 priority / reasoning wrong: %+v", gpt)
	}
	if grok, ok := got[rowKey{"grok-4", platformDirect}]; !ok || grok.Provider != "xai" {
		t.Errorf("xai prefix not stripped or provider wrong: %+v", grok)
	}
	if emb, ok := got[rowKey{"text-embedding-3-small", platformDirect}]; !ok || emb.Output != 0 {
		t.Errorf("embedding row wrong: %+v", emb)
	}
	if _, ok := got[rowKey{"model", platformDirect}]; ok {
		t.Error("a provider outside the cost model must be dropped")
	}
	if _, ok := got[rowKey{"no-input-rate", platformDirect}]; ok {
		t.Error("an entry without an input rate must be dropped")
	}
}

func TestEmbeddedCatalogue_CoversCurrentModels(t *testing.T) {
	rows, err := catalogueRows()
	if err != nil {
		t.Fatalf("embedded catalogue: %v", err)
	}
	if len(rows) < 500 {
		t.Fatalf("embedded catalogue has only %d rows", len(rows))
	}
	got := rowsByKey(t, rows)
	for _, k := range []rowKey{
		{"claude-opus-4-6", platformDirect},
		{"claude-sonnet-4-5", platformDirect},
		{"claude-haiku-4-5", platformDirect},
		{"gpt-4o-mini", platformDirect},
		{"text-embedding-3-small", platformDirect},
		{"gpt-4o", platformAzure},
		// The Gemini models google-genai calls today: the Gemini API's
		// (direct) and Vertex AI's rows, the -latest aliases the API
		// serves, and its embeddings model.
		{"gemini-3.1-flash-lite", platformDirect},
		{"gemini-3.1-flash-lite", platformVertex},
		{"gemini-3.5-flash-lite", platformDirect},
		{"gemini-3.5-flash", platformDirect},
		{"gemini-3.6-flash", platformDirect},
		{"gemini-flash-lite-latest", platformDirect},
		{"gemini-flash-latest", platformDirect},
		{"gemini-embedding-001", platformDirect},
	} {
		if _, ok := got[k]; !ok {
			t.Errorf("embedded catalogue lacks %v", k)
		}
	}
}

// The models a refresh is checked for: their direct rows carry the
// providers' list prices (USD per million tokens). A price here changes
// only when the provider changes it.
var pinnedModels = map[string]struct{ input, output float64 }{
	"claude-opus-5-6":   {4, 20},
	"claude-sonnet-5-6": {2, 10},
	"claude-fable-5-2":  {8, 40},
	"gpt-6.2-sol":       {2, 10},
	"gpt-6.3-astra":     {8, 40},
}

func TestEmbeddedCatalogue_PinsCurrentModelPrices(t *testing.T) {
	rows, err := catalogueRows()
	if err != nil {
		t.Fatalf("embedded catalogue: %v", err)
	}
	got := rowsByKey(t, rows)
	for model, want := range pinnedModels {
		row, ok := got[rowKey{model, platformDirect}]
		if !ok {
			t.Errorf("embedded catalogue lacks %s", model)
			continue
		}
		if !approx(row.Input, want.input) || !approx(row.Output, want.output) {
			t.Errorf("%s = %v in / %v out, want %v / %v", model, row.Input, row.Output, want.input, want.output)
		}
	}
}

// A model litellm stopped listing keeps its rates, with a deprecation
// date, so calls stored on it stay priced.
func TestEmbeddedCatalogue_KeepsRetiredModels(t *testing.T) {
	rows, err := catalogueRows()
	if err != nil {
		t.Fatalf("embedded catalogue: %v", err)
	}
	got := rowsByKey(t, rows)
	for k, want := range map[rowKey]struct{ input, output float64 }{
		{"gpt-4", platformAzure}:                {30, 60},
		{"claude-3-opus", platformVertex}:       {15, 75},
		{"mistral-large-2407", platformFoundry}: {2, 6},
	} {
		row, ok := got[k]
		if !ok || !approx(row.Input, want.input) || !approx(row.Output, want.output) || row.DeprecatedOn == nil {
			t.Errorf("%v = %+v (found %v), want %v with a deprecation date", k, row, ok, want)
		}
	}
}

// Fast mode was withdrawn for claude-opus-4-8, not repriced: the calls
// stored from before were billed at twice the standard rate.
func TestEmbeddedCatalogue_KeepsAWithdrawnFastMultiplier(t *testing.T) {
	rows, err := catalogueRows()
	if err != nil {
		t.Fatalf("embedded catalogue: %v", err)
	}
	row, ok := rowsByKey(t, rows)[rowKey{"claude-opus-4-8", platformDirect}]
	if !ok || row.FastMultiplier == nil || !approx(*row.FastMultiplier, 2) {
		t.Errorf("claude-opus-4-8 = %+v (found %v), want a fast multiplier of 2", row, ok)
	}
}

func TestParseCatalogue_ACurrentKeyBeatsARetiredOne(t *testing.T) {
	rows, err := parseCatalogue([]byte(`{"models": {
	 "azure/gpt-x": {"litellm_provider": "azure", "mode": "chat", "retired": true,
	  "deprecation_date": "2026-01-01", "input_cost_per_token": 1e-06, "output_cost_per_token": 1e-06},
	 "azure/eu/gpt-x": {"litellm_provider": "azure", "mode": "chat",
	  "input_cost_per_token": 5e-06, "output_cost_per_token": 5e-06},
	 "azure/gpt-y": {"litellm_provider": "azure", "mode": "chat", "retired": true,
	  "deprecation_date": "2026-01-01", "input_cost_per_token": 2e-06, "output_cost_per_token": 2e-06},
	 "azure/eu/gpt-y": {"litellm_provider": "azure", "mode": "chat", "retired": true,
	  "deprecation_date": "2026-01-01", "input_cost_per_token": 3e-06, "output_cost_per_token": 3e-06}
	}}`))
	if err != nil {
		t.Fatalf("parseCatalogue: %v", err)
	}
	got := rowsByKey(t, rows)
	if row := got[rowKey{"gpt-x", platformAzure}]; !approx(row.Input, 5) || row.DeprecatedOn != nil {
		t.Errorf("gpt-x should take the current regional key: %+v", row)
	}
	if row := got[rowKey{"gpt-y", platformAzure}]; !approx(row.Input, 2) || row.DeprecatedOn == nil {
		t.Errorf("gpt-y should take the retired standard key: %+v", row)
	}
}

func TestKeyRank(t *testing.T) {
	cases := map[string]int{
		"gpt-4o":       rankStandard,
		"azure/gpt-4o": rankStandard,
		"anthropic.claude-sonnet-4-5-20250929-v1:0":  rankStandard,
		"azure/global/gpt-4o":                        rankGlobal,
		"global.anthropic.claude-opus-4-6-v1":        rankGlobal,
		"azure/eu/gpt-4o":                            rankRegional,
		"azure/us-gov/gpt-4o":                        rankRegional,
		"bedrock/us-east-1/anthropic.claude-3-haiku": rankRegional,
		"us.anthropic.claude-sonnet-4-5-v1:0":        rankRegional,
	}
	for key, want := range cases {
		if got := keyRank(key); got != want {
			t.Errorf("keyRank(%q) = %d, want %d", key, got, want)
		}
	}
}
