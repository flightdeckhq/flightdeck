// Package store -- pricing_loader.go
//
// Builds the price list estimated cost uses (ARCHITECTURE.md, Cost
// estimation > Pricing table) from two layers:
//
//  1. The vendored litellm catalogue embedded in the binary
//     (pricing_catalogue.go).
//  2. One pricing.yaml of overrides: per-model rates that replace the
//     catalogue's field by field, deployment-name aliases, and the flat
//     multipliers and server-tool fees. The operator's own file when
//     there is one, else the default file embedded in the binary.
//
// The operator's file is the first of:
//
//  1. “FLIGHTDECK_PRICING_PATH“ env var, if set and non-empty
//  2. “/etc/flightdeck/pricing.yaml“
//  3. “./pricing.yaml“, relative to the process working directory
//
// LoadPricing merges the layers at startup; SyncPricingTable then
// writes the result into the model_pricing table. An operator's file
// that cannot be read or fails validation is logged and ignored, so the
// default overrides apply; the service never exits over prices -- cost
// estimation is a display feature, not a correctness feature.
package store

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"os"
	"strconv"
	"strings"
	"time"

	"gopkg.in/yaml.v3"

	"github.com/flightdeckhq/flightdeck/api/internal/modelid"
	"github.com/flightdeckhq/flightdeck/storage"
)

// defaultPricingYAML is the pricing.yaml in force when the operator has
// none. It is part of the binary, so every way of installing it carries
// the same prices.
//
//go:embed pricing.yaml
var defaultPricingYAML []byte

// builtInOverrides names defaultPricingYAML in logs and errors, where an
// operator's file has its path.
const builtInOverrides = "built-in"

// pricingFile is the pricing.yaml document. Version 2 holds overrides,
// aliases, multipliers and server-tool fees; a version 1 file's
// `models` list (the format before the catalogue existed) is read as
// direct-platform overrides, so an operator's existing file keeps
// working.
type pricingFile struct {
	Version     int                           `yaml:"version"`
	Updated     string                        `yaml:"updated"`
	Overrides   []pricingOverride             `yaml:"overrides"`
	Models      []pricingOverride             `yaml:"models"`
	Aliases     []pricingAlias                `yaml:"aliases"`
	Multipliers map[string]map[string]float64 `yaml:"multipliers"`
	ServerTools map[string]float64            `yaml:"server_tools"`

	lines yamlLines
}

// yamlLines holds the line of every key and list item of a YAML
// document, by its path: "overrides.2.output". Validation runs on the
// decoded values, which know nothing of lines, and an operator with a
// long file needs the line to find the entry.
type yamlLines map[string]int

// at returns "line N: " for the first of paths the document holds, and
// "" when it holds none.
func (l yamlLines) at(paths ...string) string {
	for _, p := range paths {
		if n, ok := l[p]; ok {
			return fmt.Sprintf("line %d: ", n)
		}
	}
	return ""
}

// add records n and what is below it. An alias (*name) is not followed:
// its line is where the operator wrote it.
func (l yamlLines) add(path string, n *yaml.Node) {
	child := func(key string) string {
		if path == "" {
			return key
		}
		return path + "." + key
	}
	switch n.Kind {
	case yaml.DocumentNode:
		for _, c := range n.Content {
			l.add(path, c)
		}
	case yaml.MappingNode:
		for i := 0; i+1 < len(n.Content); i += 2 {
			key := child(n.Content[i].Value)
			l[key] = n.Content[i].Line
			l.add(key, n.Content[i+1])
		}
	case yaml.SequenceNode:
		i := 0
		for _, c := range n.Content {
			// The library leaves an empty item ("-" alone) out of the
			// list it decodes, so the items after it move up.
			if c.ShortTag() == "!!null" {
				continue
			}
			key := child(strconv.Itoa(i))
			l[key] = c.Line
			l.add(key, c)
			i++
		}
	}
}

// entry is where a list entry stands in the document.
type entry struct {
	lines yamlLines
	path  string
}

// at returns "line N: " for a field of the entry, or for the entry when
// it does not set the field.
func (e entry) at(field string) string {
	return e.lines.at(e.path+"."+field, e.path)
}

// pricingOverride sets some or all of one model's rates (USD per
// million tokens) on one platform family. A model the catalogue does
// not list needs provider, input and output.
type pricingOverride struct {
	ModelID            string   `yaml:"model_id"`
	Platform           string   `yaml:"platform"`
	Provider           string   `yaml:"provider"`
	Input              *float64 `yaml:"input"`
	Output             *float64 `yaml:"output"`
	CacheRead          *float64 `yaml:"cache_read"`
	CacheWrite5m       *float64 `yaml:"cache_write_5m"`
	CacheWrite1h       *float64 `yaml:"cache_write_1h"`
	Reasoning          *float64 `yaml:"reasoning"`
	PriorityMultiplier *float64 `yaml:"priority_multiplier"`
	FastMultiplier     *float64 `yaml:"fast_multiplier"`
	// DeprecatedOn (YYYY-MM-DD) marks a model the provider retires on
	// that date; a policy cannot degrade to it once the date passes.
	DeprecatedOn string `yaml:"deprecated_on"`
	Notes        string `yaml:"notes,omitempty"`

	where entry
}

// pricingAlias maps a deployment or route name to a priced model.
type pricingAlias struct {
	Alias    string `yaml:"alias"`
	ModelID  string `yaml:"model_id"`
	Platform string `yaml:"platform"`

	where entry
}

// PricingSettings holds the flat multipliers and server-tool fees the
// cost query applies on top of the per-model rates.
type PricingSettings struct {
	// Multipliers maps a payload field (service_tier, speed,
	// inference_geo, inference_scope) to the multiplier of each value.
	// A value not listed multiplies by 1.
	Multipliers map[string]map[string]float64
	// ServerTools maps a server_tool_use counter to its USD fee per
	// request.
	ServerTools map[string]float64
}

// defaultPricingSettings are the multipliers and fees in force when
// pricing.yaml sets none: batch and flex at half price, Anthropic's
// US-only inference and regional cloud endpoints at their 10% premium,
// and web search at USD 10 per 1,000 requests.
func defaultPricingSettings() PricingSettings {
	return PricingSettings{
		Multipliers: map[string]map[string]float64{
			"service_tier":    {"batch": 0.5, "flex": 0.5},
			"inference_geo":   {"us": 1.1},
			"inference_scope": {"regional": 1.1},
		},
		ServerTools: map[string]float64{"web_search_requests": 0.01},
	}
}

// validProviders is the provider vocabulary of events.provider.
var validProviders = map[string]bool{
	"anthropic": true, "openai": true, "google": true, "xai": true,
	"mistral": true, "meta": true, "deepseek": true, "other": true,
}

var validPlatforms = map[string]bool{
	platformDirect: true, platformBedrock: true, platformVertex: true,
	platformAzure: true, platformFoundry: true,
}

// multiplierFields are the payload fields a multiplier may key on.
var multiplierFields = map[string]bool{
	"service_tier": true, "speed": true, "inference_geo": true, "inference_scope": true,
}

// Live pricing state, replaced as a whole by LoadPricing.
var (
	pricingRows     []PriceRow
	pricingSettings = defaultPricingSettings()
)

// PricingRows returns the merged price list LoadPricing built.
func PricingRows() []PriceRow { return pricingRows }

// CurrentPricingSettings returns the multipliers and fees in force.
func CurrentPricingSettings() PricingSettings { return pricingSettings }

// pricingPaths are the places an operator's pricing.yaml is looked for
// when FLIGHTDECK_PRICING_PATH names none.
var pricingPaths = []string{"/etc/flightdeck/pricing.yaml", "pricing.yaml"}

// resolvePricingPath returns the path of the operator's pricing.yaml: the
// first candidate that exists on disk, or "" if none does. The env-var
// override skips the existence check (a set-but-missing path should
// surface as a load error, not silently fall through to the next
// candidate).
func resolvePricingPath() string {
	if p := os.Getenv("FLIGHTDECK_PRICING_PATH"); p != "" {
		return p
	}
	for _, candidate := range pricingPaths {
		if _, err := os.Stat(candidate); err == nil {
			return candidate
		}
	}
	return ""
}

// LoadPricing builds the price list from the embedded catalogue and the
// operator's pricing.yaml, or the default one, and makes it live. Call
// once at service startup, before SyncPricingTable and any analytics
// query.
func LoadPricing() {
	rows, err := catalogueRows()
	if err != nil {
		// The catalogue is embedded at build time and covered by
		// tests; failing to parse it means a broken build.
		slog.Error("pricing catalogue is unreadable; estimated cost will be zero", "err", err)
		rows = nil
	}

	if path := resolvePricingPath(); path != "" {
		merged, settings, err := operatorPricing(rows, path)
		if err == nil {
			setPricing(merged, settings, path)
			return
		}
		slog.Warn("pricing.yaml ignored; pricing with the built-in overrides", "path", path, "err", err)
	}
	merged, settings, err := defaultPricing(rows)
	if err != nil {
		// Embedded and covered by tests, as the catalogue is.
		slog.Error("the built-in price overrides are unusable; pricing from the catalogue only", "err", err)
		merged, settings = rows, defaultPricingSettings()
	}
	setPricing(merged, settings, builtInOverrides)
}

// setPricing makes a merged price list live.
func setPricing(rows []PriceRow, settings PricingSettings, overrides string) {
	pricingRows, pricingSettings = rows, settings
	slog.Info("pricing loaded", "rows", len(rows), "overrides", overrides)
}

// operatorPricing lays the pricing.yaml at path over the catalogue rows.
func operatorPricing(rows []PriceRow, path string) ([]PriceRow, PricingSettings, error) {
	file, err := readPricingFile(path)
	if err != nil {
		return nil, PricingSettings{}, err
	}
	merged, settings, err := applyPricingFile(rows, file)
	if err != nil {
		return nil, PricingSettings{}, fmt.Errorf("%s: %w", path, err)
	}
	return merged, settings, nil
}

// defaultPricing lays the embedded pricing.yaml over the catalogue rows.
func defaultPricing(rows []PriceRow) ([]PriceRow, PricingSettings, error) {
	file, err := parsePricingFile(builtInOverrides, defaultPricingYAML)
	if err != nil {
		return nil, PricingSettings{}, err
	}
	return applyPricingFile(rows, file)
}

// readPricingFile reads and parses the pricing.yaml at path.
func readPricingFile(path string) (pricingFile, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return pricingFile{}, fmt.Errorf("read %s: %w", path, err)
	}
	return parsePricingFile(path, data)
}

// parsePricingFile parses a pricing.yaml; name is what errors call it.
// An unknown key (a misspelt rate) is an error rather than silently
// ignored, and the file must declare version 1 or 2.
func parsePricingFile(name string, data []byte) (pricingFile, error) {
	var file pricingFile
	dec := yaml.NewDecoder(bytes.NewReader(data))
	dec.KnownFields(true)
	if err := dec.Decode(&file); err != nil && !errors.Is(err, io.EOF) {
		return file, fmt.Errorf("parse %s: %w", name, withSyntaxLine(data, err))
	}
	var doc yaml.Node
	if err := yaml.Unmarshal(data, &doc); err != nil {
		return file, fmt.Errorf("parse %s: %w", name, withSyntaxLine(data, err))
	}
	file.lines = yamlLines{}
	file.lines.add("", &doc)
	for i := range file.Models {
		file.Models[i].where = entry{file.lines, "models." + strconv.Itoa(i)}
	}
	for i := range file.Overrides {
		file.Overrides[i].where = entry{file.lines, "overrides." + strconv.Itoa(i)}
	}
	for i := range file.Aliases {
		file.Aliases[i].where = entry{file.lines, "aliases." + strconv.Itoa(i)}
	}
	if file.Version != 1 && file.Version != 2 {
		return file, fmt.Errorf("%s: %sversion must be 1 or 2 (got %d)", name, file.lines.at("version"), file.Version)
	}
	return file, nil
}

// withSyntaxLine corrects the line in an error of the YAML library. The
// library has the right line for a value of the wrong type. For a mistake
// in the syntax it can name a line too far up (where the value before a
// tab starts, or the start of the block around the mistake, counted from
// zero) or none, and the first line with which the file no longer parses
// is right. Inside a bracket that spans several lines it is the other way
// round: that line is where the bracket opens, and the library is at the
// mistake or nearer to it. So the later of the two is named. Inside such a
// bracket it can still be above the mistake, for example when a comma is
// missing; the library does not say where that is.
func withSyntaxLine(data []byte, err error) error {
	var wrongType *yaml.TypeError
	if errors.As(err, &wrongType) {
		return err
	}
	line := unparsableFrom(data)
	if line == 0 {
		return err
	}
	msg := strings.TrimPrefix(err.Error(), "yaml: ")
	var named int
	if n, _ := fmt.Sscanf(msg, "line %d:", &named); n == 1 {
		_, msg, _ = strings.Cut(msg, ": ")
	}
	return fmt.Errorf("yaml: line %d: %s", max(line, named), msg)
}

// unparsableFrom returns the first line of data from which on the text up
// to a line never parses, or 0 when the whole text does. It drops lines
// from the end rather than adding them from the top, because the text
// also stops parsing for a while inside a bracket that is closed on a
// later line.
func unparsableFrom(data []byte) int {
	// The library stops reading soon after the mistake. Without what it
	// did not read the error is the same, and a long file does not cost
	// one attempt for each line below the mistake.
	r := bytes.NewReader(data)
	if yaml.NewDecoder(r).Decode(&yaml.Node{}) != nil {
		data = data[:len(data)-r.Len()]
	}
	line := 0
	for len(data) > 0 && yaml.Unmarshal(data, &yaml.Node{}) != nil {
		data = data[:bytes.LastIndexByte(data[:len(data)-1], '\n')+1]
		line = bytes.Count(data, []byte("\n")) + 1
	}
	return line
}

// validRate reports whether v is a usable rate or multiplier input: a
// finite number at or above zero.
func validRate(v float64) bool {
	return v >= 0 && !math.IsNaN(v) && !math.IsInf(v, 0)
}

// applyPricingFile lays pricing.yaml over the catalogue rows: overrides
// replace a row's rates field by field (or add a row the catalogue does
// not have), aliases become rows carrying their target's rates, and the
// multipliers and fees replace the defaults they name. Any invalid entry
// fails the whole file, naming its line and the entry.
func applyPricingFile(catalogue []PriceRow, file pricingFile) ([]PriceRow, PricingSettings, error) {
	settings := defaultPricingSettings()
	byKey := make(map[rowKey]PriceRow, len(catalogue))
	for _, r := range catalogue {
		byKey[rowKey{r.ModelID, r.Platform}] = r
	}

	overrides := append(append([]pricingOverride{}, file.Models...), file.Overrides...)
	seen := map[rowKey]bool{}
	for i, o := range overrides {
		key, err := overrideKey(o, i)
		if err != nil {
			return nil, settings, err
		}
		if seen[key] {
			return nil, settings, fmt.Errorf("%soverride %d: duplicate model_id %q on platform %q", o.where.at("model_id"), i, o.ModelID, key.platform)
		}
		seen[key] = true
		row, exists := byKey[key]
		if !exists {
			if o.Input == nil || o.Output == nil {
				return nil, settings, fmt.Errorf("%soverride %d (%s): a model the catalogue does not list needs input and output", o.where.at("model_id"), i, o.ModelID)
			}
			row = PriceRow{ModelID: key.model, Platform: key.platform, Provider: modelid.Provider(key.model)}
			row.CacheRead, row.CacheWrite5m, row.CacheWrite1h = *o.Input, *o.Input, *o.Input
		}
		if err := applyOverride(&row, o, i); err != nil {
			return nil, settings, err
		}
		row.Source = sourceOverride
		byKey[key] = row
	}

	// An alias must not reuse any priced model id, catalogue or
	// override, on any platform: one id would then mean two models.
	pricedIDs := make(map[string]bool, len(byKey))
	for k := range byKey {
		pricedIDs[k.model] = true
	}
	for i, a := range file.Aliases {
		alias := modelid.Canonicalize(a.Alias).Model
		target := modelid.Canonicalize(a.ModelID).Model
		platform := a.Platform
		if platform == "" {
			platform = platformDirect
		}
		switch {
		case alias == "" || target == "":
			return nil, settings, fmt.Errorf("%salias %d: alias and model_id are required", a.where.at("alias"), i)
		case !validPlatforms[platform]:
			return nil, settings, fmt.Errorf("%salias %d (%s): unknown platform %q", a.where.at("platform"), i, a.Alias, platform)
		case pricedIDs[alias]:
			return nil, settings, fmt.Errorf("%salias %d: %q is a priced model id; an alias must not shadow one", a.where.at("alias"), i, a.Alias)
		}
		row, ok := byKey[rowKey{target, platform}]
		if !ok {
			row, ok = byKey[rowKey{target, platformDirect}]
		}
		if !ok {
			return nil, settings, fmt.Errorf("%salias %d (%s): target model %q has no price", a.where.at("model_id"), i, a.Alias, a.ModelID)
		}
		row.ModelID, row.Platform, row.Source = alias, platform, sourceAlias
		if _, dup := byKey[rowKey{alias, platform}]; dup {
			return nil, settings, fmt.Errorf("%salias %d: %q is defined twice on platform %q", a.where.at("alias"), i, a.Alias, platform)
		}
		byKey[rowKey{alias, platform}] = row
	}

	for field, values := range file.Multipliers {
		if !multiplierFields[field] {
			return nil, settings, fmt.Errorf("%smultipliers: unknown field %q", file.lines.at("multipliers."+field), field)
		}
		if settings.Multipliers[field] == nil {
			settings.Multipliers[field] = map[string]float64{}
		}
		// Merged value by value: a file that sets batch keeps the
		// default flex; setting a value to 1 removes its effect.
		for value, m := range values {
			if !validRate(m) || m == 0 {
				return nil, settings, fmt.Errorf("%smultipliers.%s.%s must be > 0 (got %v)", file.lines.at("multipliers."+field+"."+value, "multipliers."+field), field, value, m)
			}
			settings.Multipliers[field][value] = m
		}
	}
	for tool, fee := range file.ServerTools {
		if !validRate(fee) {
			return nil, settings, fmt.Errorf("%sserver_tools.%s must be >= 0 (got %v)", file.lines.at("server_tools."+tool), tool, fee)
		}
		settings.ServerTools[tool] = fee
	}

	rows := make([]PriceRow, 0, len(byKey))
	for _, r := range byKey {
		rows = append(rows, r)
	}
	sortRows(rows)
	return rows, settings, nil
}

// overrideKey validates an override's identity and returns its row key.
func overrideKey(o pricingOverride, i int) (rowKey, error) {
	model := modelid.Canonicalize(o.ModelID).Model
	if model == "" {
		return rowKey{}, fmt.Errorf("%soverride %d: model_id is required", o.where.at("model_id"), i)
	}
	platform := o.Platform
	if platform == "" {
		platform = platformDirect
	}
	if !validPlatforms[platform] {
		return rowKey{}, fmt.Errorf("%soverride %d (%s): unknown platform %q", o.where.at("platform"), i, o.ModelID, platform)
	}
	if o.Provider != "" && !validProviders[o.Provider] {
		return rowKey{}, fmt.Errorf("%soverride %d (%s): unknown provider %q", o.where.at("provider"), i, o.ModelID, o.Provider)
	}
	return rowKey{model, platform}, nil
}

// applyOverride copies the rates an override sets onto a row.
func applyOverride(row *PriceRow, o pricingOverride, i int) error {
	set := func(name string, src *float64, dst *float64) error {
		if src == nil {
			return nil
		}
		if !validRate(*src) {
			return fmt.Errorf("%soverride %d (%s): %s must be >= 0 (got %v)", o.where.at(name), i, o.ModelID, name, *src)
		}
		*dst = *src
		return nil
	}
	// The long-context tier's rates belong to the catalogue's base
	// rates; an override of any base rate (a negotiated price) drops
	// the tier, so calls above the threshold are priced at the
	// override's rates rather than a mix of the two.
	if o.Input != nil || o.Output != nil || o.CacheRead != nil || o.CacheWrite5m != nil || o.CacheWrite1h != nil {
		row.TierThreshold, row.TierInput, row.TierOutput = nil, nil, nil
		row.TierCacheRead, row.TierCacheWrite5m, row.TierCacheWrite1h = nil, nil, nil
	}
	for _, f := range []struct {
		name string
		src  *float64
		dst  *float64
	}{
		{"input", o.Input, &row.Input},
		{"output", o.Output, &row.Output},
		{"cache_read", o.CacheRead, &row.CacheRead},
		{"cache_write_5m", o.CacheWrite5m, &row.CacheWrite5m},
		{"cache_write_1h", o.CacheWrite1h, &row.CacheWrite1h},
	} {
		if err := set(f.name, f.src, f.dst); err != nil {
			return err
		}
	}
	for _, f := range []struct {
		name string
		src  *float64
		dst  **float64
	}{
		{"reasoning", o.Reasoning, &row.Reasoning},
		{"priority_multiplier", o.PriorityMultiplier, &row.PriorityMultiplier},
		{"fast_multiplier", o.FastMultiplier, &row.FastMultiplier},
	} {
		if f.src == nil {
			continue
		}
		if !validRate(*f.src) {
			return fmt.Errorf("%soverride %d (%s): %s must be >= 0 (got %v)", o.where.at(f.name), i, o.ModelID, f.name, *f.src)
		}
		*f.dst = ptr(*f.src)
	}
	if o.Provider != "" {
		row.Provider = o.Provider
	}
	if o.DeprecatedOn != "" {
		if _, err := time.Parse(time.DateOnly, o.DeprecatedOn); err != nil {
			return fmt.Errorf("%soverride %d (%s): deprecated_on must be YYYY-MM-DD (got %q)", o.where.at("deprecated_on"), i, o.ModelID, o.DeprecatedOn)
		}
		row.DeprecatedOn = ptr(o.DeprecatedOn)
	}
	return nil
}

// pricingSchemaTag names the model_pricing column set the rows are
// written in. It is part of the content hash, so a release that adds a
// column rewrites the table even when no price changed; bump it with
// every migration that changes model_pricing.
const pricingSchemaTag = "model_pricing/000031"

// pricingContentHash is a digest of the rows and the table schema,
// stored beside the table so a start whose prices are unchanged skips
// the rewrite.
func pricingContentHash(rows []PriceRow) string {
	encoded, _ := json.Marshal(rows)
	sum := sha256.Sum256(append([]byte(pricingSchemaTag+"\n"), encoded...))
	return hex.EncodeToString(sum[:])
}

// pricingSyncLockKey is the transaction-scoped advisory lock the table
// rebuild takes on Postgres, so API replicas starting together write it
// one at a time and every one after the first finds the hash already
// current. SQLite has one writer, whose IMMEDIATE transaction is the
// lock.
const pricingSyncLockKey = 0x70726963 // "pric"

// pricingSyncTimeout bounds the startup rebuild; the table holds a few
// thousand rows, so this is generous, and a start that exceeds it logs
// and carries on with the table as it was.
const pricingSyncTimeout = 30 * time.Second

// The workers apply the database migrations when they start, and the
// API does not wait for them, so on a fresh database the API's first
// sync can run before model_pricing exists. RetryPricingSync then
// retries with a backoff that doubles from pricingSyncRetryInitial up
// to pricingSyncRetryMax: migrations take seconds, so the first few
// quick retries usually land, and the cap keeps a database that stays
// unreachable from being polled more than twice a minute.
const (
	pricingSyncRetryInitial = time.Second
	pricingSyncRetryMax     = 30 * time.Second
)

// RetryPricingSync retries SyncPricingTable until it succeeds or ctx
// ends. Run it in a goroutine after a failed first sync: until it
// succeeds, model_pricing is empty or stale, so estimated cost leaves
// calls unpriced and a token policy's degrade_to is rejected.
func RetryPricingSync(ctx context.Context, db *storage.DB) {
	retryUntilDone(ctx, func(ctx context.Context) error {
		return SyncPricingTable(ctx, db)
	}, pricingSyncRetryInitial, pricingSyncRetryMax)
}

// retryUntilDone calls sync after each wait, starting at initial and
// doubling up to maxWait, until a call succeeds or ctx ends. It returns
// whether a call succeeded.
func retryUntilDone(ctx context.Context, sync func(context.Context) error, initial, maxWait time.Duration) bool {
	wait := initial
	for attempt := 1; ; attempt++ {
		select {
		case <-ctx.Done():
			return false
		case <-time.After(wait):
		}
		err := sync(ctx)
		if err == nil {
			slog.Info("pricing table sync succeeded on retry", "attempt", attempt)
			return true
		}
		// A sync cut short by shutdown is not a failure worth logging.
		if ctx.Err() != nil {
			return false
		}
		wait = min(wait*2, maxWait)
		slog.Warn("pricing table sync retry failed", "attempt", attempt, "next_in", wait, "err", err)
	}
}

// pricingInsertBatch is how many model_pricing rows one INSERT carries.
// The rebuild holds SQLite's only writer while the server already takes
// events, so a slow one makes an event POST wait, and the Claude Code
// plugin gives up on a POST after two seconds. SQLite looks every $N
// parameter up in a list of the statement's parameters, so a statement's
// time grows with the square of their number: the shipped list of about
// 900 rows took 435 ms at 500 rows an INSERT (2.8 s under the race
// detector), 47 ms at 25 (0.26 s) and 36 ms at 10, the fastest
// (measured). 25 is close to that and keeps the rebuild at about 36
// round trips on Postgres, where a batch's size does not matter.
// Positional "?" parameters have no such cost, and the OTLP staging
// store's large inserts use them on SQLite (sqliteValuesList in
// ingestion/internal/otlpstage/queries_sqlite.go). Small batches are used
// here because this one statement, with its $N, serves both databases.
const pricingInsertBatch = 25

// pricingColumns are the model_pricing columns SyncPricingTable writes,
// in the order pricingValues renders them.
var pricingColumns = []string{
	"model_id", "platform", "provider", "input", "output", "cache_read",
	"cache_write_5m", "cache_write_1h", "reasoning", "tier_threshold_tokens",
	"tier_input", "tier_output", "tier_cache_read", "tier_cache_write_5m",
	"tier_cache_write_1h", "priority_multiplier", "fast_multiplier", "source",
	"deprecated_on",
}

// pricingValues renders one row's bind values in pricingColumns order.
// deprecated_on is bound as its YYYY-MM-DD text: a date on Postgres,
// and on SQLite the shape CURRENT_DATE compares against.
func pricingValues(r PriceRow) []any {
	var deprecated any
	if r.DeprecatedOn != nil {
		if _, err := time.Parse(time.DateOnly, *r.DeprecatedOn); err == nil {
			deprecated = *r.DeprecatedOn
		}
	}
	return []any{
		r.ModelID, r.Platform, r.Provider, r.Input, r.Output, r.CacheRead,
		r.CacheWrite5m, r.CacheWrite1h, r.Reasoning, r.TierThreshold,
		r.TierInput, r.TierOutput, r.TierCacheRead, r.TierCacheWrite5m,
		r.TierCacheWrite1h, r.PriorityMultiplier, r.FastMultiplier, r.Source,
		deprecated,
	}
}

// SyncPricingTable writes the live price list into model_pricing in one
// transaction, skipping the write when model_pricing_meta already holds
// the same content hash. Errors are returned for the caller to log; the
// table keeps its previous content.
func SyncPricingTable(ctx context.Context, db *storage.DB) error {
	ctx, cancel := context.WithTimeout(ctx, pricingSyncTimeout)
	defer cancel()
	rows := pricingRows
	hash := pricingContentHash(rows)

	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return fmt.Errorf("begin pricing sync: %w", err)
	}
	// A no-op once Commit has succeeded.
	defer func() { _ = tx.Rollback() }()

	if db.Backend == storage.Postgres {
		if _, err := tx.ExecContext(ctx, `SELECT pg_advisory_xact_lock($1)`, pricingSyncLockKey); err != nil {
			return fmt.Errorf("lock pricing sync: %w", err)
		}
	}
	var current string
	err = tx.QueryRowContext(ctx, `SELECT content_hash FROM model_pricing_meta`).Scan(&current)
	if err == nil && current == hash {
		return nil
	}
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return fmt.Errorf("read pricing hash: %w", err)
	}

	if _, err := tx.ExecContext(ctx, `DELETE FROM model_pricing`); err != nil {
		return fmt.Errorf("clear model_pricing: %w", err)
	}
	for start := 0; start < len(rows); start += pricingInsertBatch {
		end := min(start+pricingInsertBatch, len(rows))
		batch := rows[start:end]
		var sb strings.Builder
		sb.WriteString("INSERT INTO model_pricing (")
		sb.WriteString(strings.Join(pricingColumns, ", "))
		sb.WriteString(") VALUES ")
		args := make([]any, 0, len(batch)*len(pricingColumns))
		for i, r := range batch {
			if i > 0 {
				sb.WriteString(", ")
			}
			sb.WriteString("(")
			for j := range pricingColumns {
				if j > 0 {
					sb.WriteString(", ")
				}
				fmt.Fprintf(&sb, "$%d", len(args)+j+1)
			}
			sb.WriteString(")")
			args = append(args, pricingValues(r)...)
		}
		if _, err := tx.ExecContext(ctx, sb.String(), args...); err != nil {
			return fmt.Errorf("write model_pricing: %w", err)
		}
	}
	if _, err := tx.ExecContext(ctx, `
		INSERT INTO model_pricing_meta (id, content_hash, loaded_at) VALUES (TRUE, $1, `+db.Dialect.Now()+`)
		ON CONFLICT (id) DO UPDATE SET content_hash = EXCLUDED.content_hash, loaded_at = EXCLUDED.loaded_at
	`, hash); err != nil {
		return fmt.Errorf("write pricing hash: %w", err)
	}
	if err := tx.Commit(); err != nil {
		return fmt.Errorf("commit pricing sync: %w", err)
	}
	slog.Info("model_pricing rebuilt", "rows", len(rows))
	return nil
}
