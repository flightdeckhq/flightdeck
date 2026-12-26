package handlers

import (
	"fmt"
	"reflect"
	"sort"
	"strings"
	"unicode"
)

// Field names are case-sensitive. The worker decodes an event into typed
// structs, its EventPayload and, under incoming_message and
// outgoing_message, its SubagentMessage (workers/internal/consumer), and
// Go's JSON decoder matches an object key to a struct field ignoring
// case. Ingestion checks each field under its exact name, so without
// checkFieldNameCase a key such as "TOKENS_INPUT" or "Streaming" would
// pass every check here and still reach the worker as tokens_input or
// streaming. The names below are the event schema those checks read; a
// parity test pins the top level and the sub-agent messages to the
// worker's struct tags, and the streaming block and the llm_error error
// object to the sensor, which builds them.

// eventFieldNames are the top-level fields of an event, and
// subagentMessageFieldNames those of an incoming_message or an
// outgoing_message.
var (
	eventFieldNames           = jsonFieldNames(reflect.TypeFor[wireEvent]())
	subagentMessageFieldNames = jsonFieldNames(reflect.TypeFor[wireSubagentMessage]())
)

// streamingFieldNames are the fields of a streaming block; its
// inter_chunk_ms object holds streamTimingKeys.
var streamingFieldNames = []string{"ttft_ms", "chunk_count", "inter_chunk_ms", "final_outcome", "abort_reason"}

// llmErrorFieldNames are the fields of an llm_error's error object: the
// classification every emitter sends, then a failed stream's fields.
var llmErrorFieldNames = append([]string{
	"error_type", "provider", "http_status", "provider_error_code",
	"error_message", "request_id", "retry_after", "is_retryable",
	"abort_reason",
}, streamPartialCountKeys...)

// fieldNames is one object level of the event schema: its field names,
// the same names in folded form, and the levels nested under its fields.
type fieldNames struct {
	exact  map[string]bool
	byFold map[string]string
	nested map[string]*fieldNames
}

func newFieldNames(names []string, nested map[string]*fieldNames) *fieldNames {
	f := &fieldNames{
		exact:  make(map[string]bool, len(names)),
		byFold: make(map[string]string, len(names)),
		nested: nested,
	}
	for _, name := range names {
		f.exact[name] = true
		f.byFold[foldName(name)] = name
	}
	return f
}

var (
	subagentMessageFields = newFieldNames(subagentMessageFieldNames, nil)
	// eventFields is the top level with the objects nested under it whose
	// fields the worker decodes into a struct or ingestion checks.
	eventFields = newFieldNames(eventFieldNames, map[string]*fieldNames{
		"streaming": newFieldNames(streamingFieldNames, map[string]*fieldNames{
			"inter_chunk_ms": newFieldNames(streamTimingKeys, nil),
		}),
		"incoming_message": subagentMessageFields,
		"outgoing_message": subagentMessageFields,
	})
	// llmErrorFields is an llm_error's error object, which ingestion
	// checks on that event type only; an MCP event's and a tool
	// failure's error carry fields of their own.
	llmErrorFields = newFieldNames(llmErrorFieldNames, nil)
)

// checkFieldNameCase refuses a key that is not a field name but matches
// one under the case folding Go's JSON decoder applies, at the top level,
// in the objects nested under it that eventFields lists and, on an
// llm_error, in its error object. Any other key is left as it is. It
// returns an error message naming the key and the field, or "" when
// every key is exact; when several keys are variants, the message names
// the first in sorted order.
func checkFieldNameCase(payload map[string]any, eventType string) string {
	variants := eventFields.variants(payload, "", nil)
	if eventType == "llm_error" {
		if errObj, ok := payload["error"].(map[string]any); ok {
			variants = llmErrorFields.variants(errObj, "error.", variants)
		}
	}
	if len(variants) == 0 {
		return ""
	}
	sort.Strings(variants)
	return variants[0]
}

// variants appends a message for each key of obj that folds to one of
// f's field names without being it, and descends into the nested levels
// of the fields obj holds as objects.
func (f *fieldNames) variants(obj map[string]any, prefix string, out []string) []string {
	for key, value := range obj {
		if f.exact[key] {
			if sub := f.nested[key]; sub != nil {
				if inner, isObj := value.(map[string]any); isObj {
					out = sub.variants(inner, prefix+key+".", out)
				}
			}
			continue
		}
		if name, ok := f.byFold[foldName(key)]; ok {
			out = append(out, fmt.Sprintf(
				"%q is not a field name; field names are case-sensitive, and the field is %q",
				prefix+key, prefix+name,
			))
		}
	}
	return out
}

// foldName is name in the form Go's JSON decoder compares when it
// matches a key to a struct field: each rune becomes the smallest rune of
// its Unicode simple-fold orbit, so two names fold alike exactly when
// strings.EqualFold reports them equal. That covers more than ASCII case:
// the Kelvin sign folds with k and the long s with s.
func foldName(name string) string {
	var b strings.Builder
	b.Grow(len(name))
	for _, r := range name {
		b.WriteRune(foldRune(r))
	}
	return b.String()
}

func foldRune(r rune) rune {
	for {
		next := unicode.SimpleFold(r)
		if next <= r {
			return next
		}
		r = next
	}
}
