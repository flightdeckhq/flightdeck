package store

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
)

func writeTempYaml(t *testing.T, name, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatalf("write fixture: %v", err)
	}
	return path
}

func sampleRows(t *testing.T) []PriceRow {
	t.Helper()
	rows, err := parseCatalogue([]byte(sampleCatalogue))
	if err != nil {
		t.Fatalf("parseCatalogue: %v", err)
	}
	return rows
}

func applyYaml(t *testing.T, body string) ([]PriceRow, PricingSettings, error) {
	t.Helper()
	file, err := readPricingFile(writeTempYaml(t, "pricing.yaml", body))
	if err != nil {
		t.Fatalf("readPricingFile: %v", err)
	}
	return applyPricingFile(sampleRows(t), file)
}

func TestApplyPricingFile_OverrideReplacesFieldByField(t *testing.T) {
	rows, _, err := applyYaml(t, `
version: 2
overrides:
  - model_id: claude-sonnet-4-5
    input: 2.40
`)
	if err != nil {
		t.Fatalf("apply: %v", err)
	}
	r := rowsByKey(t, rows)[rowKey{"claude-sonnet-4-5", platformDirect}]
	if !approx(r.Input, 2.4) || !approx(r.Output, 15) || !approx(r.CacheWrite1h, 6) {
		t.Errorf("only input should change: %+v", r)
	}
	if r.Source != sourceOverride {
		t.Errorf("source = %q, want override", r.Source)
	}
}

func TestApplyPricingFile_AddsAModelTheCatalogueLacks(t *testing.T) {
	rows, _, err := applyYaml(t, `
version: 2
overrides:
  - model_id: claude-3-opus-20240229
    provider: anthropic
    input: 15
    output: 75
`)
	if err != nil {
		t.Fatalf("apply: %v", err)
	}
	r, ok := rowsByKey(t, rows)[rowKey{"claude-3-opus-20240229", platformDirect}]
	if !ok || !approx(r.Input, 15) || !approx(r.CacheRead, 15) || r.Provider != "anthropic" {
		t.Errorf("new row wrong: %+v", r)
	}
}

func TestApplyPricingFile_OverrideSetsDeprecatedOn(t *testing.T) {
	rows, _, err := applyYaml(t, `
version: 2
overrides:
  - model_id: claude-3-opus-20240229
    provider: anthropic
    input: 15
    output: 75
    deprecated_on: 2026-01-05
`)
	if err != nil {
		t.Fatalf("apply: %v", err)
	}
	r := rowsByKey(t, rows)[rowKey{"claude-3-opus-20240229", platformDirect}]
	if r.DeprecatedOn == nil || *r.DeprecatedOn != "2026-01-05" {
		t.Errorf("deprecated_on = %v, want 2026-01-05", r.DeprecatedOn)
	}

	_, _, err = applyYaml(t, `
version: 2
overrides:
  - model_id: claude-sonnet-4-5
    deprecated_on: next spring
`)
	if err == nil || !strings.Contains(err.Error(), "deprecated_on") {
		t.Errorf("an unparseable deprecated_on should fail the file, got %v", err)
	}
}

func TestApplyPricingFile_ReadsAVersion1ModelsList(t *testing.T) {
	rows, _, err := applyYaml(t, `
version: 1
models:
  - model_id: claude-sonnet-4-5
    provider: anthropic
    input: 2.00
    output: 10.00
`)
	if err != nil {
		t.Fatalf("apply: %v", err)
	}
	r := rowsByKey(t, rows)[rowKey{"claude-sonnet-4-5", platformDirect}]
	if !approx(r.Input, 2) || !approx(r.Output, 10) {
		t.Errorf("version 1 entry not applied: %+v", r)
	}
}

func TestApplyPricingFile_AliasCopiesItsTarget(t *testing.T) {
	rows, _, err := applyYaml(t, `
version: 2
aliases:
  - alias: Prod-GPT4o
    model_id: gpt-4o
    platform: azure
`)
	if err != nil {
		t.Fatalf("apply: %v", err)
	}
	r, ok := rowsByKey(t, rows)[rowKey{"prod-gpt4o", platformAzure}]
	if !ok || !approx(r.Input, 2.5) || r.Source != sourceAlias {
		t.Errorf("alias row wrong: %+v", r)
	}
}

func TestApplyPricingFile_RejectsInvalidEntries(t *testing.T) {
	cases := map[string]struct {
		line int
		body string
	}{
		"new model without rates": {3, `
overrides:
  - model_id: brand-new
    provider: other
    input: 1`},
		"negative rate": {4, `
overrides:
  - model_id: claude-sonnet-4-5
    output: -1`},
		"unknown platform": {4, `
overrides:
  - model_id: claude-sonnet-4-5
    platform: moon
    input: 1`},
		"unknown provider": {4, `
overrides:
  - model_id: claude-sonnet-4-5
    provider: litellm
    input: 1`},
		"negative rate in a version 1 list": {4, `
models:
  - model_id: claude-sonnet-4-5
    output: -1`},
		"negative rate after empty items": {9, `
overrides:
  -
  - model_id: gpt-5.1
    output: 1
  - ~
  - model_id: claude-sonnet-4-5
    input: 1
    output: -1`},
		"alias to an unpriced model after an empty item": {5, `
aliases:
  -
  - alias: my-route
    model_id: not-a-model`},
		"duplicate override": {5, `
overrides:
  - model_id: claude-sonnet-4-5
    input: 1
  - model_id: claude-sonnet-4-5
    input: 2`},
		"alias shadowing a catalogue id": {3, `
aliases:
  - alias: gpt-5.1
    model_id: gpt-4o`},
		"alias to an unpriced model": {4, `
aliases:
  - alias: my-route
    model_id: not-a-model`},
		"unknown multiplier field": {3, `
multipliers:
  weather:
    sunny: 2`},
		"non-positive multiplier": {4, `
multipliers:
  service_tier:
    batch: 0`},
		"negative server-tool fee": {3, `
server_tools:
  web_search_requests: -0.01`},
		"NaN rate": {4, `
overrides:
  - model_id: claude-sonnet-4-5
    input: .nan`},
		"alias reusing an override-added id": {8, `
overrides:
  - model_id: house-model
    provider: other
    input: 1
    output: 2
aliases:
  - alias: house-model
    model_id: gpt-4o
    platform: azure`},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			_, _, err := applyYaml(t, "version: 2\n"+strings.TrimPrefix(tc.body, "\n"))
			if want := fmt.Sprintf("line %d: ", tc.line); err == nil || !strings.HasPrefix(err.Error(), want) {
				t.Errorf("error = %v, want one that starts with %q", err, want)
			}
		})
	}
}

func TestApplyPricingFile_BaseOverrideDropsTheTier(t *testing.T) {
	rows, _, err := applyYaml(t, `
version: 2
overrides:
  - model_id: claude-sonnet-4-5
    input: 2.40
  - model_id: gpt-5.1
    fast_multiplier: 3
`)
	if err != nil {
		t.Fatalf("apply: %v", err)
	}
	got := rowsByKey(t, rows)
	if s := got[rowKey{"claude-sonnet-4-5", platformDirect}]; s.TierThreshold != nil || s.TierInput != nil {
		t.Errorf("a base-rate override must drop the catalogue tier: %+v", s)
	}
	if g := got[rowKey{"gpt-5.1", platformDirect}]; g.FastMultiplier == nil || *g.FastMultiplier != 3 {
		t.Errorf("multiplier-only override not applied: %+v", g)
	}
}

func TestReadPricingFile_RejectsUnknownKeysAndVersions(t *testing.T) {
	for name, body := range map[string]string{
		"misspelt rate":   "version: 2\noverrides:\n  - model_id: gpt-4o\n    cache_wrte_5m: 1\n",
		"unknown version": "version: 3\n",
		"no version":      "overrides: []\n",
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := readPricingFile(writeTempYaml(t, "p.yaml", body)); err == nil {
				t.Error("expected an error")
			}
		})
	}
}

func TestApplyPricingFile_MultipliersAndFees(t *testing.T) {
	_, settings, err := applyYaml(t, `
version: 2
multipliers:
  service_tier:
    batch: 0.4
server_tools:
  web_fetch_requests: 0.002
`)
	if err != nil {
		t.Fatalf("apply: %v", err)
	}
	if got := settings.Multipliers["service_tier"]; got["batch"] != 0.4 || got["flex"] != 0.5 {
		t.Errorf("service_tier multipliers = %v, want batch 0.4 merged over the default flex 0.5", got)
	}
	if settings.Multipliers["inference_geo"]["us"] != 1.1 {
		t.Error("a field the file does not list keeps its default")
	}
	if settings.ServerTools["web_fetch_requests"] != 0.002 || settings.ServerTools["web_search_requests"] != 0.01 {
		t.Errorf("server tools = %v", settings.ServerTools)
	}
}

// The YAML library names the wrong line, or none, for part of the
// mistakes a file can have; the error names the line to look at.
func TestParsePricingFile_NamesTheLineOfASyntaxError(t *testing.T) {
	for name, tc := range map[string]struct {
		line int
		body string
	}{
		"key indented too little":  {5, "version: 2\noverrides:\n  - model_id: x\n    input: 1\n   output: 2\n    provider: other\n"},
		"item indented too little": {5, "version: 2\noverrides:\n  - model_id: x\n    input: 1\n - model_id: y\n    input: 1\n"},
		"no newline at the end":    {5, "version: 2\noverrides:\n  - model_id: x\n    input: 1\n - model_id: y"},
		"Windows line ends":        {5, "version: 2\r\noverrides:\r\n  - model_id: x\r\n    input: 1\r\n - model_id: y\r\n    input: 1\r\n"},
		"after a bracket pair":     {6, "version: 2\noverrides: [\n  {model_id: x, input: 1}\n]\naliases:\n }\n"},
		"open bracket":             {4, "version: 2\noverrides:\n  - model_id: x\naliases: [\nserver_tools:\n  web_search_requests: 1\n"},
		"open quote":               {4, "version: 2\noverrides:\n  - model_id: x\n    notes: \"a\n    input: 1\naliases: []\n"},
		"no colon":                 {4, "version: 2\noverrides:\n  - model_id: x\n    input 1\n    output: 2\n"},
		"tab":                      {3, "version: 2\noverrides:\n\t- model_id: x\n"},
		"tab after a value":        {5, "version: 2\noverrides:\n  - model_id: x\n    input: 1\n\toutput: 2\n"},
		"tab after spaces":         {5, "version: 2\noverrides:\n  - model_id: x\n    input: 1\n  \toutput: 2\n"},
		"tab before an item":       {5, "version: 2\noverrides:\n  - model_id: x\n    input: 1\n\t- model_id: y\n"},
		"tab before a multiplier":  {5, "version: 2\nmultipliers:\n  service_tier:\n    batch: 0.5\n\tflex: 0.5\n"},
		"inside a bracket":         {5, "version: 2\naliases: [\n  {alias: a, model_id: x},\n\n  {alias: b, model_id: @y}\n]\n"},
		"in a long file":           {404, "version: 2\noverrides:\n" + strings.Repeat("  - model_id: x\n    input: 1\n", 200) + "  - model_id: x\n   input: 1\n" + strings.Repeat("  - model_id: x\n    input: 1\n", 200)},
		"undefined anchor":         {4, "version: 2\noverrides:\n  - model_id: x\n    input: *rate\n"},
		"first line":               {1, "}{\n"},
		"text for a number":        {4, "version: 2\noverrides:\n  - model_id: x\n    input: two\n"},
	} {
		t.Run(name, func(t *testing.T) {
			_, err := parsePricingFile("pricing.yaml", []byte(tc.body))
			if err == nil {
				t.Fatal("expected an error")
			}
			if n := strings.Count(err.Error(), "line "); n != 1 || !strings.Contains(err.Error(), fmt.Sprintf("line %d: ", tc.line)) {
				t.Errorf("error = %v, want it to name line %d and no other", err, tc.line)
			}
		})
	}
}

// noOperatorFile leaves LoadPricing without a pricing.yaml of the
// operator's, whatever the host has in /etc, and restores the live
// prices when the test ends.
func noOperatorFile(t *testing.T) {
	t.Helper()
	prevRows, prevSettings, prevPaths := pricingRows, pricingSettings, pricingPaths
	t.Cleanup(func() { pricingRows, pricingSettings, pricingPaths = prevRows, prevSettings, prevPaths })
	t.Setenv("FLIGHTDECK_PRICING_PATH", "")
	pricingPaths = []string{filepath.Join(t.TempDir(), "pricing.yaml")}
}

// captureLog collects what the test logs.
func captureLog(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	prev := slog.Default()
	t.Cleanup(func() { slog.SetDefault(prev) })
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	return &buf
}

func TestDefaultPricingYamlIsValid(t *testing.T) {
	rows, err := catalogueRows()
	if err != nil {
		t.Fatalf("catalogue: %v", err)
	}
	if _, _, err := defaultPricing(rows); err != nil {
		t.Fatalf("the default pricing.yaml does not apply: %v", err)
	}
}

// The default pricing.yaml only adds what the catalogue lacks: a model,
// or the fast-mode price of a listed one. An override of a price the
// catalogue has come to list would hide its current value.
func TestDefaultPricingYaml_NoOverrideIsStale(t *testing.T) {
	file, err := parsePricingFile(builtInOverrides, defaultPricingYAML)
	if err != nil {
		t.Fatalf("parse the default pricing.yaml: %v", err)
	}
	rows, err := catalogueRows()
	if err != nil {
		t.Fatalf("catalogue: %v", err)
	}
	merged, _, err := applyPricingFile(rows, file)
	if err != nil {
		t.Fatalf("apply: %v", err)
	}
	listed, live := rowsByKey(t, rows), rowsByKey(t, merged)
	for i, o := range file.Overrides {
		key, err := overrideKey(o, i)
		if err != nil {
			t.Fatal(err)
		}
		if row, ok := listed[key]; ok {
			fastOnly := pricingOverride{ModelID: o.ModelID, Platform: o.Platform, FastMultiplier: o.FastMultiplier, Notes: o.Notes, where: o.where}
			if row.FastMultiplier != nil || o.FastMultiplier == nil || !reflect.DeepEqual(o, fastOnly) {
				t.Errorf("%v is in the catalogue (%v in / %v out, fast %v); delete its override", key, row.Input, row.Output, row.FastMultiplier)
			}
			continue
		}
		if row := live[key]; row.Source != sourceOverride || !approx(row.Input, *o.Input) || !approx(row.Output, *o.Output) {
			t.Errorf("override %v does not apply: %+v", key, row)
		}
	}
}

// With no file of the operator's, the binary's own overrides price the
// models the catalogue lacks.
func TestLoadPricing_WithNoFileAppliesTheDefaultOverrides(t *testing.T) {
	noOperatorFile(t)
	log := captureLog(t)

	LoadPricing()

	got := rowsByKey(t, pricingRows)
	for model, input := range map[string]float64{
		"claude-opus-4-1-20250805":   15,
		"claude-opus-4-20250514":     15,
		"claude-3-opus-20240229":     15,
		"claude-sonnet-4-20250514":   3,
		"claude-3-5-sonnet-20241022": 3,
		"claude-3-5-haiku-20241022":  0.8,
	} {
		if r, ok := got[rowKey{model, platformDirect}]; !ok || !approx(r.Input, input) || r.DeprecatedOn == nil {
			t.Errorf("%s = %+v, want input %v and a retirement date", model, r, input)
		}
	}
	opus := got[rowKey{"claude-opus-5-6", platformDirect}]
	if opus.FastMultiplier == nil || *opus.FastMultiplier != 2 || !approx(opus.Input, 4) || !approx(opus.Output, 20) {
		t.Errorf("claude-opus-5-6 = %+v, want 4 in / 20 out and fast mode at twice that", opus)
	}
	if !strings.Contains(log.String(), "overrides=built-in") || strings.Contains(log.String(), "level=WARN") {
		t.Errorf("log = %s", log)
	}
}

// An operator's file replaces the default one as a whole; the two are
// not merged.
func TestLoadPricing_AnOperatorsFileReplacesTheDefaultOne(t *testing.T) {
	noOperatorFile(t)
	pricingPaths = []string{
		filepath.Join(t.TempDir(), "absent.yaml"),
		writeTempYaml(t, "pricing.yaml", "version: 2\noverrides:\n  - model_id: claude-sonnet-4-5\n    input: 2.40\n"),
	}

	LoadPricing()

	got := rowsByKey(t, pricingRows)
	if r := got[rowKey{"claude-sonnet-4-5", platformDirect}]; !approx(r.Input, 2.4) {
		t.Errorf("the operator's override is not applied: %+v", r)
	}
	if r, ok := got[rowKey{"claude-opus-4-1-20250805", platformDirect}]; ok {
		t.Errorf("an override of the default file still applies: %+v", r)
	}
}

// A file that cannot be used is ignored as a whole: the start says why,
// and prices are those of an install with no file.
func TestLoadPricing_ABadFileLeavesTheDefaultOverrides(t *testing.T) {
	for name, tc := range map[string]struct{ body, want string }{
		"not YAML":      {"version: 2\noverrides:\n\t- model_id: x\n", "line 3"},
		"wrong indent":  {"version: 2\noverrides:\n  - model_id: claude-sonnet-4-5\n    input: 1\n   output: 2\n", "line 5"},
		"tab":           {"version: 2\noverrides:\n  - model_id: claude-sonnet-4-5\n    input: 1\n\toutput: 2\n", "line 5"},
		"misspelt key":  {"version: 2\noverrides:\n  - model_id: gpt-4o\n    inptu: 1\n", "line 4"},
		"invalid entry": {"version: 2\noverrides:\n  - model_id: claude-sonnet-4-5\n    input: 1\n    output: -1\n", "line 5"},
	} {
		t.Run(name, func(t *testing.T) {
			noOperatorFile(t)
			path := writeTempYaml(t, "bad.yaml", tc.body)
			t.Setenv("FLIGHTDECK_PRICING_PATH", path)
			log := captureLog(t)

			LoadPricing()

			out := log.String()
			if !strings.Contains(out, "level=WARN") || !strings.Contains(out, "bad.yaml") || !strings.Contains(out, tc.want+":") {
				t.Errorf("the log should name the file and %s:\n%s", tc.want, out)
			}
			got := rowsByKey(t, pricingRows)
			if r := got[rowKey{"claude-sonnet-4-5", platformDirect}]; !approx(r.Input, 3) {
				t.Errorf("part of a bad file was applied: %+v", r)
			}
			if _, ok := got[rowKey{"claude-opus-4-1-20250805", platformDirect}]; !ok {
				t.Error("the default overrides should apply")
			}
		})
	}
}

func TestLoadPricing_AMissingNamedFileIsReported(t *testing.T) {
	noOperatorFile(t)
	t.Setenv("FLIGHTDECK_PRICING_PATH", filepath.Join(t.TempDir(), "gone.yaml"))
	log := captureLog(t)

	LoadPricing()

	if out := log.String(); !strings.Contains(out, "level=WARN") || !strings.Contains(out, "gone.yaml") {
		t.Errorf("a file the operator named and that is not there should be reported:\n%s", out)
	}
	if _, ok := rowsByKey(t, pricingRows)[rowKey{"claude-opus-4-1-20250805", platformDirect}]; !ok {
		t.Error("the default overrides should apply")
	}
}

func TestLoadPricing_AppliesTheEnvFile(t *testing.T) {
	t.Setenv("FLIGHTDECK_PRICING_PATH", writeTempYaml(t, "ok.yaml", `
version: 2
overrides:
  - model_id: override-sentinel
    provider: other
    input: 7.77
    output: 11.11
`))
	prevRows := pricingRows
	t.Cleanup(func() { pricingRows = prevRows })

	LoadPricing()

	p, ok := rowsByKey(t, pricingRows)[rowKey{"override-sentinel", platformDirect}]
	if !ok || p.Input != 7.77 || p.Output != 11.11 {
		t.Errorf("override not applied: %+v", p)
	}
}

func TestPricingContentHash_IsStable(t *testing.T) {
	a, b := sampleRows(t), sampleRows(t)
	if pricingContentHash(a) != pricingContentHash(b) {
		t.Error("the same rows must hash the same")
	}
	b[0].Input++
	if pricingContentHash(a) == pricingContentHash(b) {
		t.Error("a changed rate must change the hash")
	}
}

// ---- Database ------------------------------------------------------------

func TestSyncPricingTable_WritesOnceThenSkips(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		db := s.db
		ctx := context.Background()
		noOperatorFile(t)
		t.Cleanup(func() {
			// Leave the table holding the real price list again, as the
			// API loads it.
			LoadPricing()
			if err := SyncPricingTable(ctx, db); err != nil {
				t.Errorf("restore model_pricing: %v", err)
			}
		})

		pricingRows = sampleRows(t)
		if err := SyncPricingTable(ctx, db); err != nil {
			t.Fatalf("sync: %v", err)
		}
		var count int
		var input, tierInput, fast float64
		if err := db.QueryRowContext(ctx, `SELECT count(*) FROM model_pricing`).Scan(&count); err != nil {
			t.Fatalf("count: %v", err)
		}
		if count != len(pricingRows) {
			t.Errorf("model_pricing has %d rows, want %d", count, len(pricingRows))
		}
		if err := db.QueryRowContext(ctx, `
			SELECT CAST(input AS DOUBLE PRECISION), CAST(tier_input AS DOUBLE PRECISION),
			       CAST(fast_multiplier AS DOUBLE PRECISION) FROM model_pricing
			WHERE model_id = 'claude-sonnet-4-5' AND platform = 'direct'`).Scan(&input, &tierInput, &fast); err != nil {
			t.Fatalf("read row: %v", err)
		}
		if !approx(input, 3) || !approx(tierInput, 6) || fast != 2 {
			t.Errorf("row values wrong: input %v tier %v fast %v", input, tierInput, fast)
		}
		// deprecated_on is stored as a calendar date on both engines.
		var deprecated string
		if err := db.QueryRowContext(ctx, `
			SELECT CAST(deprecated_on AS TEXT) FROM model_pricing
			WHERE deprecated_on IS NOT NULL ORDER BY model_id LIMIT 1`).Scan(&deprecated); err == nil {
			if len(deprecated) != len(time.DateOnly) {
				t.Errorf("deprecated_on stored as %q, want YYYY-MM-DD", deprecated)
			}
		}

		var loadedAt1, loadedAt2 storage.Time
		if err := db.QueryRowContext(ctx, `SELECT loaded_at FROM model_pricing_meta`).Scan(&loadedAt1); err != nil {
			t.Fatalf("meta: %v", err)
		}
		if err := SyncPricingTable(ctx, db); err != nil {
			t.Fatalf("second sync: %v", err)
		}
		if err := db.QueryRowContext(ctx, `SELECT loaded_at FROM model_pricing_meta`).Scan(&loadedAt2); err != nil {
			t.Fatalf("meta: %v", err)
		}
		if !loadedAt1.Time.Equal(loadedAt2.Time) {
			t.Error("an unchanged price list must not rewrite the table")
		}
	})
}

// The rebuild holds SQLite's only writer while the server takes events,
// so a hook that starts right after the server waits for it. Many rows to
// an INSERT look cheaper and are not: SQLite's time for a statement grows
// with the square of its parameters, and 500 rows an INSERT made the
// rebuild about twenty times slower than one row an INSERT. The two are
// timed on the same machine in the same run, the fastest of a few each,
// so a loaded host slows both.
func TestSyncPricingTable_HoldsTheSQLiteWriterBriefly(t *testing.T) {
	const (
		// attempts smooths out a pause of the host in one of them.
		attempts = 3
		// slowest is how many times the row-by-row write the rebuild may
		// take. It measured 1.5 to 2.4; 500 rows an INSERT measured about
		// twenty.
		slowest = 8
		// tick is the coarsest clock the test runs on, Windows' 15.6 ms: a
		// write that fits into one tick measures 0 there.
		tick = 16 * time.Millisecond
	)
	ctx := context.Background()
	noOperatorFile(t)
	LoadPricing()

	url := storage.SQLiteURL(filepath.Join(t.TempDir(), "prices.db"))
	if err := storage.Migrate(ctx, url); err != nil {
		t.Fatal(err)
	}
	db, err := storage.Open(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })

	placeholders := make([]string, len(pricingColumns))
	for i := range placeholders {
		placeholders[i] = "$" + strconv.Itoa(i+1)
	}
	insertOne := "INSERT INTO model_pricing (" + strings.Join(pricingColumns, ", ") +
		") VALUES (" + strings.Join(placeholders, ", ") + ")"
	rowByRow := func() error {
		tx, err := db.BeginTx(ctx, nil)
		if err != nil {
			return err
		}
		defer func() { _ = tx.Rollback() }()
		if _, err := tx.ExecContext(ctx, `DELETE FROM model_pricing`); err != nil {
			return err
		}
		for _, r := range pricingRows {
			if _, err := tx.ExecContext(ctx, insertOne, pricingValues(r)...); err != nil {
				return err
			}
		}
		return tx.Commit()
	}
	fastest := func(write func() error) time.Duration {
		best := time.Duration(math.MaxInt64)
		for range attempts {
			// Without its recorded hash the table is written again.
			if _, err := db.ExecContext(ctx, `DELETE FROM model_pricing_meta`); err != nil {
				t.Fatal(err)
			}
			start := time.Now()
			if err := write(); err != nil {
				t.Fatal(err)
			}
			best = min(best, time.Since(start))
		}
		return best
	}
	reference := max(fastest(rowByRow), tick)
	rebuild := fastest(func() error { return SyncPricingTable(ctx, db) })
	if rebuild > slowest*reference {
		t.Errorf("the rebuild of %d rows took %v, over %d times the %v of one row an INSERT: every event POST on SQLite waits that long",
			len(pricingRows), rebuild, slowest, reference)
	}
	t.Logf("%d rows: rebuild %v, one row an INSERT %v", len(pricingRows), rebuild, reference)
}

// The price list the API ships, written to the database: a policy may
// degrade to the current models and not to a retired one.
func TestSyncPricingTable_ShippedListServesDegradeTargets(t *testing.T) {
	eachStore(t, func(t *testing.T, s *Store) {
		ctx := context.Background()
		noOperatorFile(t)
		LoadPricing()
		if err := SyncPricingTable(ctx, s.db); err != nil {
			t.Fatalf("sync: %v", err)
		}
		targets := map[string]bool{"claude-opus-4-1-20250805": false}
		for model := range pinnedModels {
			targets[model] = true
		}
		for model, want := range targets {
			if got, err := s.IsDegradeTarget(ctx, model); err != nil || got != want {
				t.Errorf("IsDegradeTarget(%s) = %v, %v; want %v", model, got, err, want)
			}
		}
		var input float64
		if err := s.db.QueryRowContext(ctx, `
			SELECT CAST(input AS DOUBLE PRECISION) FROM model_pricing
			WHERE model_id = 'gpt-4' AND platform = 'azure' AND deprecated_on <= CURRENT_DATE`).Scan(&input); err != nil || !approx(input, 30) {
			t.Errorf("retired azure gpt-4 input = %v, %v; want 30", input, err)
		}
	})
}

func TestRetryUntilDone_RetriesUntilTheSyncSucceeds(t *testing.T) {
	calls := 0
	ok := retryUntilDone(context.Background(), func(context.Context) error {
		calls++
		if calls < 3 {
			return errors.New(`relation "model_pricing_meta" does not exist`)
		}
		return nil
	}, time.Millisecond, 4*time.Millisecond)
	if !ok || calls != 3 {
		t.Fatalf("retryUntilDone = %v after %d calls; want true after 3", ok, calls)
	}
}

func TestRetryUntilDone_StopsWhenTheContextEnds(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	calls := 0
	ok := retryUntilDone(ctx, func(context.Context) error {
		calls++
		if calls == 2 {
			cancel()
		}
		return errors.New("database unreachable")
	}, time.Millisecond, 4*time.Millisecond)
	if ok || calls != 2 {
		t.Fatalf("retryUntilDone = %v after %d calls; want false after 2", ok, calls)
	}
}
