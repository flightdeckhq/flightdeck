package genai

import (
	"bytes"
	"encoding/json"
	"regexp"
	"slices"
	"strings"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/otlpstage"
	tracepb "go.opentelemetry.io/proto/slim/otlp/trace/v1"
)

// A provider can quote a request in the text of its refusal, the
// credentials the request gives hosted tools included. The frameworks put
// that text on the failed model call's span, which is never read for it,
// and on every tool and agent span the failure ended. The receiver never
// gets the call's arguments, so it cannot know which part of the text is a
// credential: an error text that can be a provider's answer is not stored,
// and redactedMessage stands in its place. ARCHITECTURE.md (OTLP ingest >
// GenAI dialect > Capture) says where the line runs.

// providerErrorNames are the class names the provider SDKs give the
// errors that hold a provider's answer (litellm files one it does not know
// as an APIConnectionError). Python's own TimeoutError and
// PermissionError, which a tool raises for reasons of its own, are not
// among them, nor is a class that only ends like one (FileNotFoundError).
var providerErrorNames = map[string]bool{
	"APIConnectionError": true, "APIError": true, "APIStatusError": true, "AuthenticationError": true, "BadRequestError": true,
	"ClientError": true, "ConflictError": true, "InternalServerError": true, "NotFoundError": true,
	"PermissionDeniedError": true, "RateLimitError": true, "ServerError": true,
	"ServiceUnavailableError": true, "UnprocessableEntityError": true,
}

// httpStatus is an HTTP error status given as an error's type (Google ADK
// does for an error of Google's API).
var httpStatus = regexp.MustCompile(`^[45]\d\d$`)

// providerSentence is how the SDKs write a provider's answer into an
// error: OpenAI's and Anthropic's ("Error code: 400 - {...}"), Google's
// ("400 INVALID_ARGUMENT. {...}") and Pydantic AI's ("status_code: 400,
// model_name: ..., body: ..."). It is found inside an error of another
// class that repeats it.
var providerSentence = regexp.MustCompile(`Error code: [45]\d\d\b|\b[45]\d\d [A-Z][A-Z_]+\. |status_code: [45]\d\d\b`)

// sdkSentence is an error the OpenAI Agents SDK words itself, as its
// instrumentation writes it ("Max turns exceeded: {'max_turns': 10}"). It
// writes the text of an exception under 'error' instead ("Error running
// tool: {'tool_name': ..., 'error': ...}"), or sdkHeldBack when it keeps
// that text to itself.
var (
	sdkSentence = regexp.MustCompile(`(?s)^[^{}]+: (\{.*\}|None)$`)
	quotedError = regexp.MustCompile(`['"]error['"]: `)
)

const sdkHeldBack = "Error details are redacted."

// holdsProviderError reports whether the error of a failed span of a
// framework can be a provider's answer by what the span itself says: its
// error's class or HTTP status, an SDK's sentence in its text, or a text
// without a class to tell whose it is. A tool that calls a provider with
// code of its own fails like this, with no model span below it.
func holdsProviderError(source Source, span *tracepb.Span) bool {
	texts := []string{span.GetStatus().GetMessage()}
	classes := []string{stringAttr(span.GetAttributes(), attrErrorType)}
	for _, ev := range span.GetEvents() {
		if ev.GetName() == exceptionEvent {
			texts = append(texts, stringAttr(ev.GetAttributes(), "exception.message"))
			classes = append(classes, stringAttr(ev.GetAttributes(), attrExceptionType))
		}
	}
	if slices.ContainsFunc(classes, isProviderClass) || slices.ContainsFunc(texts, providerSentence.MatchString) {
		return true
	}
	if slices.ContainsFunc(classes, func(class string) bool { return class != "" }) {
		return false
	}
	return slices.ContainsFunc(texts, func(text string) bool {
		own := source.Label == LabelOpenAIAgents &&
			(strings.Contains(text, sdkHeldBack) || (sdkSentence.MatchString(text) && !quotedError.MatchString(text)))
		return text != "" && !own
	})
}

// isProviderClass reports whether an error's class, qualified or not, is
// one a provider SDK gives an answer, or the answer's HTTP status.
func isProviderClass(class string) bool {
	return providerErrorNames[class[strings.LastIndexByte(class, '.')+1:]] || httpStatus.MatchString(class)
}

// providerAnswers is where the text of a provider's answer can stand in a
// trace's content.
type providerAnswers struct {
	// spans are the failed tool and agent spans whose error can be one.
	spans map[[8]byte]bool
	// calls are the ids of the tool calls among them: the answer to such
	// a call, in the messages of a later model call, is the same text.
	// names are the tools of those whose span gives no id.
	calls, names map[string]bool
}

// findProviderAnswers looks through a trace's spans: a failed tool or
// agent span's error can be a provider's answer when a failed model call,
// of any scope, lies anywhere below it, or when the span says so itself.
// It passes each span once, however deep the trace is, since the staging
// store runs it inside its write.
func findProviderAnswers(spans []*otlpstage.Fact) providerAnswers {
	byID := make(map[[8]byte]*otlpstage.Fact, len(spans))
	for _, f := range spans {
		byID[f.SpanID] = f
	}
	above := map[[8]byte]bool{} // the spans with a failed call below them
	for _, f := range spans {
		if f.Status != statusError || (f.Op != opChat && f.Op != OpGenerateContent) {
			continue
		}
		for a := byID[f.ParentSpanID]; a != nil && !above[a.SpanID]; a = byID[a.ParentSpanID] {
			above[a.SpanID] = true
		}
	}
	found := providerAnswers{spans: map[[8]byte]bool{}, calls: map[string]bool{}, names: map[string]bool{}}
	for _, f := range spans {
		if f.Status != statusError {
			continue
		}
		kind := kindOf(*f)
		if kind != kindTool && kind != kindAgent {
			continue
		}
		meta := decodeMeta(f.Meta)
		if !above[f.SpanID] && meta[attrProviderError] != true {
			continue
		}
		found.spans[f.SpanID] = true
		if kind != kindTool {
			continue
		}
		if id := metaText(meta, attrToolCallID); id != "" && id != adkNotSpecifiedID {
			found.calls[id] = true
		} else if name := metaText(meta, attrToolName); name != "" {
			found.names[name] = true
		}
	}
	return found
}

// hideIn replaces a provider's answer in the content of one span: the
// error text and the result of a failed tool or agent span, and the
// answers to a failed tool's call in the messages of any. It reports
// whether it changed anything.
func (p providerAnswers) hideIn(span [8]byte, content map[string]any) bool {
	changed := false
	if p.spans[span] {
		for _, key := range []string{contentError, contentResult} {
			if v, ok := content[key]; ok && v != redactedMessage {
				content[key] = redactedMessage
				changed = true
			}
		}
	}
	if len(p.calls) == 0 && len(p.names) == 0 {
		return changed
	}
	for _, key := range []string{contentInput, contentOutput} {
		if messages, ok := content[key]; ok {
			changed = p.withNamedCalls(messages).hideAnswers(messages) || changed
		}
	}
	return changed
}

// callIDKeys are the names a message gives the id of a tool call by, in
// the conventions' parts and in the providers' own.
var callIDKeys = []string{"id", "toolUseId", "tool_call_id", "call_id"}

// callInputKeys are the names of a call's arguments, which tell the call
// from its answer.
var callInputKeys = []string{"arguments", "input", "args", "function"}

func callID(m map[string]any) string {
	for _, key := range callIDKeys {
		if id, _ := m[key].(string); id != "" {
			return id
		}
	}
	return ""
}

func isCall(m map[string]any) bool {
	for _, key := range callInputKeys {
		if _, ok := m[key]; ok {
			return true
		}
	}
	return false
}

// withNamedCalls is p with the ids of the calls messages make of the tools
// it knows only by name.
func (p providerAnswers) withNamedCalls(messages any) providerAnswers {
	if len(p.names) == 0 {
		return p
	}
	calls := map[string]bool{}
	for id := range p.calls {
		calls[id] = true
	}
	eachObject(messages, func(m map[string]any) {
		if name, _ := m["name"].(string); p.names[name] && isCall(m) {
			calls[callID(m)] = true // "" for a call without an id
		}
	})
	p.calls = calls
	return p
}

// hideAnswers replaces the answers to p's calls in messages. A message
// that is one tool's answer repeats it in a text part beside it (OpenAI
// Agents), so that goes too.
func (p providerAnswers) hideAnswers(messages any) bool {
	changed := false
	hide := func(m map[string]any) {
		for key, v := range m {
			if skeletonKeys[key] || key == "status" || v == nil || v == redactedMessage || slices.Contains(callIDKeys, key) {
				continue
			}
			m[key] = redactedMessage
			changed = true
		}
	}
	isAnswer := func(m map[string]any) bool {
		id := callID(m)
		return p.calls[id] && !isCall(m) && (id != "" || m["type"] == toolAnswerPart)
	}
	eachObject(messages, func(m map[string]any) {
		if isAnswer(m) {
			hide(m)
			return
		}
		parts, _ := m["parts"].([]any)
		if m["role"] != "tool" {
			return
		}
		for _, part := range parts {
			if answer, _ := part.(map[string]any); answer != nil && isAnswer(answer) {
				for _, other := range parts {
					if text, _ := other.(map[string]any); text != nil && text["type"] == "text" {
						hide(text)
					}
				}
			}
		}
	})
	return changed
}

// toolAnswerPart is the conventions' type of a message part that holds a
// tool's answer.
const toolAnswerPart = "tool_call_response"

// eachObject calls visit for every object in a JSON value, an outer one
// before those it still holds after the visit.
func eachObject(value any, visit func(map[string]any)) {
	switch x := value.(type) {
	case []any:
		for _, item := range x {
			eachObject(item, visit)
		}
	case map[string]any:
		visit(x)
		for _, item := range x {
			eachObject(item, visit)
		}
	}
}

// WithoutProviderAnswers is the staging store's content rule: given the
// facts of a trace, what is staged of one record's content (see
// otlpstage.ContentRule). It is applied again to the whole trace when it
// is assembled, since a model call's span can arrive last.
func WithoutProviderAnswers(facts []otlpstage.Fact) otlpstage.ReviewContent {
	spans := make([]*otlpstage.Fact, len(facts))
	for i := range facts {
		spans[i] = &facts[i]
	}
	found := findProviderAnswers(spans)
	return otlpstage.ReviewContent{
		Spans: found.spans,
		Rewrite: func(span [8]byte, content json.RawMessage) json.RawMessage {
			if !found.spans[span] && len(found.calls) == 0 && len(found.names) == 0 {
				return content
			}
			var m map[string]any
			dec := json.NewDecoder(bytes.NewReader(content))
			dec.UseNumber()
			if dec.Decode(&m) != nil {
				return nil
			}
			if !found.hideIn(span, m) {
				return content
			}
			return encodeContent(m)
		},
	}
}

// hideProviderAnswers applies the rule the records were staged under to
// the whole trace: a failed call's span can have arrived after the spans
// above it.
func (r *resolver) hideProviderAnswers() {
	spans := make([]*otlpstage.Fact, 0, len(r.in.Facts))
	for i := range r.in.Facts {
		if f := &r.in.Facts[i].Fact; f.Kind == otlpstage.KindSpan {
			spans = append(spans, f)
		}
	}
	answers := findProviderAnswers(spans)
	for span, content := range r.content {
		answers.hideIn(span, content)
	}
}
