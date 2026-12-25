// Package modelid turns the many spellings of an LLM model id into one
// canonical id, and derives the model's vendor from it.
//
// This is the API's twin of workers/internal/modelid, which canonicalises
// the ids events are stored with; the API applies the same rules to the
// keys of the pricing catalogue and the aliases in pricing.yaml, so a
// price row and the events it prices meet on one id. The two packages
// are tested against one vectors file
// (workers/internal/modelid/testdata/vectors.json) so they cannot drift;
// change both together.
package modelid

import (
	"regexp"
	"strings"
)

// Inference scopes a Bedrock inference-profile prefix implies.
const (
	ScopeGlobal   = "global"
	ScopeRegional = "regional"
)

// Canonical is a canonicalised model id and, when the raw id was a
// Bedrock inference profile, the endpoint scope its region prefix named.
type Canonical struct {
	Model          string
	InferenceScope string
}

// claudeContextTag matches the context-window tag Claude Code appends to a
// model id when the user picks a larger window ("claude-opus-5-5[1m]").
// It selects a request option of the same model, not another model.
var claudeContextTag = regexp.MustCompile(`(?:\s*\[\d+[km]\])+$`)

// bedrockProfile matches a Bedrock inference profile: a region prefix
// in front of a vendor-qualified Bedrock model id.
var bedrockProfile = regexp.MustCompile(
	`^(us|eu|apac|global|us-gov|jp|au|ca)\.` +
		`((?:anthropic|meta|amazon|mistral|cohere|ai21|deepseek|openai|qwen|writer)\..+)$`,
)

// bedrockClaude matches a Claude model id in Bedrock's form, with the
// "anthropic." vendor prefix and the Bedrock version suffix
// ("anthropic.claude-sonnet-4-5-20250929-v1:0"). Other vendors' Bedrock
// ids are left whole: their "-v2:0"-style suffix is often part of the
// model's name ("amazon.titan-embed-text-v2:0"), and the catalogue keys
// them in Bedrock's form.
var bedrockClaude = regexp.MustCompile(`^anthropic\.(claude.+?)(?:-v\d+(?::\d+)?)?$`)

// openRouterVariants are the routing suffixes OpenRouter appends after a
// colon; they select a route, not a different model. A colon suffix
// that is not one of these (an Ollama tag such as "llama3.1:8b") names a
// different model and is kept.
var openRouterVariants = map[string]bool{
	"free": true, "beta": true, "nitro": true, "floor": true,
	"online": true, "extended": true, "thinking": true,
}

// claudeDottedVersion matches a dot between two digits, the form
// gateways use for Claude versions ("claude-sonnet-4.5") where the API
// uses a hyphen ("claude-sonnet-4-5").
var claudeDottedVersion = regexp.MustCompile(`(\d)\.(\d)`)

// fineTunedPrefix starts an OpenAI fine-tuned model id:
// "ft:<base model>:<org>:<suffix>:<job id>".
const fineTunedPrefix = "ft:"

// huggingFaceHosts prefix a model pulled from the Hugging Face Hub by a
// local server ("hf.co/<org>/<model>:<quant>"). The organisation is part
// of such a model's identity, so these ids are kept whole: stripping the
// host would leave "<org>/<model>", which the path rule below would cut
// to "<model>" on the next pass.
var huggingFaceHosts = []string{"hf.co/", "huggingface.co/"}

// Canonicalize returns the canonical form of a raw model id. An id the
// rules do not recognise is returned lower-cased and trimmed.
func Canonicalize(raw string) Canonical {
	id := strings.ToLower(strings.TrimSpace(raw))
	if id == "" {
		return Canonical{}
	}
	// The tag goes first, so that the rules below see the end of the id
	// they expect (Bedrock's version suffix). Claude ids only: what a
	// bracket means in another vendor's id is unknown.
	id = dropContextTag(id)
	// An OpenAI fine-tune is priced, and named, by its base model; the
	// organisation and job id stay in the verbatim model_requested.
	if rest, ok := strings.CutPrefix(id, fineTunedPrefix); ok {
		base, _, _ := strings.Cut(rest, ":")
		if base != "" {
			return Canonical{Model: fineTunedPrefix + Canonicalize(base).Model}
		}
	}
	for _, host := range huggingFaceHosts {
		if strings.HasPrefix(id, host) && len(id) > len(host) {
			return Canonical{Model: id}
		}
	}
	// Gateway and platform prefixes ("openrouter/anthropic/...",
	// "bedrock/...", "vertex_ai/...", "meta-llama/..."): the model is
	// the last path segment.
	if i := strings.LastIndex(id, "/"); i >= 0 && i < len(id)-1 {
		id = id[i+1:]
	}

	var scope string
	if m := bedrockProfile.FindStringSubmatch(id); m != nil {
		scope = ScopeRegional
		if m[1] == "global" {
			scope = ScopeGlobal
		}
		id = m[2]
	}
	if m := bedrockClaude.FindStringSubmatch(id); m != nil {
		id = m[1]
	}

	// Vertex AI names a version after "@" ("claude-sonnet-4-5@20250929").
	if i := strings.IndexByte(id, '@'); i > 0 {
		id = id[:i]
	}
	if i := strings.LastIndexByte(id, ':'); i > 0 && openRouterVariants[id[i+1:]] {
		id = id[:i]
	}
	// Again, for a tag that stood in front of a suffix the rules above
	// took off ("claude-opus-5-5[1m]:beta").
	id = dropContextTag(id)
	if strings.HasPrefix(id, "claude") {
		id = claudeDottedVersion.ReplaceAllString(id, "$1-$2")
	}
	return Canonical{Model: id, InferenceScope: scope}
}

// dropContextTag removes a context-window tag from the end of an id that
// contains "claude".
func dropContextTag(id string) string {
	if !strings.Contains(id, "claude") {
		return id
	}
	return claudeContextTag.ReplaceAllString(id, "")
}

// openAIModel matches OpenAI's model families: GPT, the o-series
// reasoning models ("o1", "o3-mini", "o4-mini"), ChatGPT, Codex and the
// embedding, image and speech models.
var openAIModel = regexp.MustCompile(
	`^(gpt-|chatgpt-|o[1-9](-|$)|codex-|text-embedding-|dall-e-|gpt-image-|whisper-|tts-|omni-moderation)`,
)

// Provider derives the model's vendor from a canonical model id:
// anthropic, openai, google, xai, mistral, meta, deepseek or other.
func Provider(canonical string) string {
	if base, ok := strings.CutPrefix(canonical, fineTunedPrefix); ok {
		return Provider(base)
	}
	// A Bedrock id that keeps its vendor prefix ("meta.llama3-...")
	// names the vendor directly.
	if vendor, _, ok := strings.Cut(canonical, "."); ok {
		if p, known := bedrockVendors[vendor]; known {
			return p
		}
	}
	switch {
	case strings.HasPrefix(canonical, "claude"):
		return "anthropic"
	case openAIModel.MatchString(canonical):
		return "openai"
	case strings.HasPrefix(canonical, "gemini") || strings.HasPrefix(canonical, "gemma"):
		return "google"
	case strings.HasPrefix(canonical, "grok"):
		return "xai"
	case hasAnyPrefix(canonical, "mistral", "mixtral", "codestral", "ministral",
		"pixtral", "magistral", "devstral", "open-mistral", "open-mixtral"):
		return "mistral"
	case strings.HasPrefix(canonical, "llama"):
		return "meta"
	case strings.HasPrefix(canonical, "deepseek"):
		return "deepseek"
	default:
		return "other"
	}
}

// bedrockVendors maps the vendor prefix of a Bedrock model id to the
// provider; vendors outside the provider vocabulary map to "other".
var bedrockVendors = map[string]string{
	"anthropic": "anthropic",
	"meta":      "meta",
	"mistral":   "mistral",
	"deepseek":  "deepseek",
	"openai":    "openai",
	"amazon":    "other",
	"cohere":    "other",
	"ai21":      "other",
	"qwen":      "other",
	"writer":    "other",
}

func hasAnyPrefix(s string, prefixes ...string) bool {
	for _, p := range prefixes {
		if strings.HasPrefix(s, p) {
			return true
		}
	}
	return false
}
