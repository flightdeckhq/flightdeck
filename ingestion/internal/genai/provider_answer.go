package genai

import (
	"bytes"
	"encoding/json"
	"maps"
	"regexp"
	"slices"
	"strings"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/otlpstage"
	tracepb "go.opentelemetry.io/proto/slim/otlp/trace/v1"
)

// A provider can quote a request in the text of its refusal, the
// credentials the request gives hosted tools included. The frameworks put
// that text on the failed model call's span, which is never read for it,
// and on every tool and agent span the failure ended; from there it can
// become a tool's result, which every later call repeats. The receiver
// never gets the call's arguments, so it cannot know which part of the
// text is a credential: what it recognises as a provider's answer is
// replaced whole by redactedMessage. It does so in two steps. A tool's
// result that quotes one in an SDK's sentence is replaced as the record is
// read (withoutQuotedRefusals), whatever its span or its trace; the error
// of a failed span, and what repeats it in the same trace, by what the
// trace says (WithoutProviderAnswers). ARCHITECTURE.md (OTLP ingest >
// GenAI dialect > Capture) says what is recognised and what is not.

// providerModules are the modules of the SDKs whose providers run tools of
// their own and are given credentials for them, google.api_core being the
// one Google's older clients raise from. Every error of theirs counts: most
// hold the provider's answer, and a class added tomorrow does too. To add
// an SDK, add its module, with the dot.
var providerModules = []string{
	"anthropic.", "google.api_core.", "google.genai.", "groq.", "litellm.", "mistralai.", "openai.",
}

// providerErrorNames are the class names the provider SDKs give the
// errors that hold a provider's answer, for one that is named without its
// module (Google ADK's error.type) or that another SDK took over (litellm
// files one it does not know as an APIConnectionError), and Strands' own
// for the failure of a model call (EventLoopException can wrap any other
// error of its loop as well). Python's own TimeoutError and
// PermissionError, which a tool raises for reasons of its own, are not
// among them, nor is a class that only ends like one (FileNotFoundError).
var providerErrorNames = map[string]bool{
	"ContextWindowOverflowException": true, "EventLoopException": true, "ModelThrottledException": true,
	"_OpenAIResponsesStreamError": true,
	"APIConnectionError":          true, "APIError": true, "APIStatusError": true, "AuthenticationError": true, "BadRequestError": true,
	"ClientError": true, "ConflictError": true, "InternalServerError": true, "NotFoundError": true,
	"PermissionDeniedError": true, "RateLimitError": true, "ServerError": true,
	"ServiceUnavailableError": true, "UnprocessableEntityError": true,
}

// httpStatus is an HTTP error status given as an error's type (Google ADK
// does for an error of Google's API).
var httpStatus = regexp.MustCompile(`^[45]\d\d$`)

// providerSentence is how the SDKs write a provider's answer into an
// error: OpenAI's, Anthropic's and Groq's ("Error code: 400 - {...}"),
// Google's ("400 INVALID_ARGUMENT. {...}"), litellm's
// ("litellm.BadRequestError: OpenAIException - ..."), Mistral's ("API error
// occurred: Status 400. Body: ...") and Pydantic AI's ("status_code: 400,
// model_name: ..., body: ..."); and how Strands writes a tool's exception
// into its result ("Error: APIError - ..."), when the class is one of
// providerErrorNames. It is found inside an error of another class that
// repeats it, and inside a tool's result.
//
// Each asks for enough of the sentence that ordinary text is not taken for
// it: "450 USD. Shipping is free" lacks the brace of Google's details,
// "status_code: 404" the model, "litellm.Router: " an error's class. None
// asks for a word boundary alone before it: a text that is JSON itself
// writes a line end as a backslash and an "n", and there is no boundary
// between that and the sentence. Strands' allows for such an escape by
// name, since without a boundary it would take a tool's own "FetchError:
// NotFoundError - no such page".
var providerSentence = regexp.MustCompile(strings.Join([]string{
	`Error code: [45]\d\d\b`,
	`[45]\d\d [A-Z][A-Z_]+\. \{`,
	`litellm\.(?:[A-Z]\w*(?:Error|Exception)|Timeout): `,
	`API error occurred: Status [45]\d\d\b`,
	`status_code: [45]\d\d, model_name: `,
	`(?:\b|\\[nrt])Error: (?:` + strings.Join(slices.Sorted(maps.Keys(providerErrorNames)), "|") + `) - `,
}, "|"))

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

// isProviderClass reports whether an error's class is a provider SDK's, by
// its module or its name, or the HTTP status of an answer.
func isProviderClass(class string) bool {
	return providerErrorNames[class[strings.LastIndexByte(class, '.')+1:]] || httpStatus.MatchString(class) ||
		slices.ContainsFunc(providerModules, func(module string) bool { return strings.HasPrefix(class, module) })
}

// MarkProviderError notes in a failed tool or agent span's fact that the
// span says by itself that its error can be a provider's answer. It is
// read from the error's text, so the receiver calls it only for a span
// whose resource declares capture.
func MarkProviderError(f otlpstage.Fact, span *tracepb.Span) otlpstage.Fact {
	kind := kindOf(f)
	if f.Status != statusError || (kind != kindTool && kind != kindAgent) {
		return f
	}
	if source, _ := SourceForScope(f.ScopeName); holdsProviderError(source, span) {
		meta := decodeMeta(f.Meta)
		meta[attrProviderError] = true
		f.Meta = encodeMeta(meta)
	}
	return f
}

// withoutQuotedRefusals replaces, in a record's content, each tool's
// result that quotes a provider's refusal in an SDK's sentence: the result
// of a tool span, the answers to tool calls in messages, and what an agent
// says at its end, which becomes a sub-agent's answer to its parent. The
// tool can have failed or have caught the refusal and returned it, and a
// later turn of the conversation, a trace of its own, repeats the answer:
// so neither the span's status nor its trace is asked. A good result that
// holds such a sentence is replaced too. It changes the values it is
// given, which were read from the record for this content.
func withoutQuotedRefusals(kind spanKind, content map[string]any) {
	whole := []string{contentResult}
	if kind == kindAgent {
		whole = append(whole, contentFinal, contentOutput)
	}
	for _, key := range whole {
		if holdsSentence(content[key]) {
			content[key] = redactedMessage
		}
	}
	for _, key := range []string{contentInput, contentOutput} {
		messages, ok := content[key]
		if !ok {
			continue
		}
		// Messages that are still a text are no readable JSON, as when an
		// exporter's length limit cut them: where an answer begins and ends in
		// it is not known.
		_, unread := messages.(string)
		content[key], _, _ = hideRefusals(messages, unread, isToolAnswer)
	}
}

// hideRefusals is a value of messages with the tool answers in it that
// quote a refusal replaced: every field of the innermost object that is an
// answer. inAnswer is whether the value belongs to an answer around it: a
// text beside the answers of such a message repeats one (OpenAI Agents),
// and goes alone, so that the others stay. So does an object in an answer
// that looks like a call or has a sentence for a key: its fields are the
// tool's own, a refusal it met among them. A call outside an answer stays:
// its arguments are the model's words.
//
// It also reports what the object around the value has to know: whether an
// answer is in it, and whether an answer's text in it held a sentence. So
// it looks at each object once, however deep they nest. isAnswer is
// isToolAnswer, which a test counts the calls of.
func hideRefusals(value any, inAnswer bool, isAnswer func(map[string]any) bool) (hidden any, answers, quotes bool) {
	switch x := value.(type) {
	case string:
		if inAnswer && providerSentence.MatchString(x) {
			return redactedMessage, false, true
		}
	case []any:
		for i := range x {
			item, a, q := hideRefusals(x[i], inAnswer, isAnswer)
			x[i], answers, quotes = item, answers || a, quotes || q
		}
	case map[string]any:
		if isCall(x) {
			if inAnswer && holdsSentence(x) {
				return redactedMessage, false, true
			}
			return x, false, false
		}
		answer := isAnswer(x)
		inAnswer = inAnswer || answer
		for key, v := range x {
			if inAnswer && providerSentence.MatchString(key) {
				return redactedMessage, false, true
			}
			field, a, q := hideRefusals(v, inAnswer, isAnswer)
			x[key], answers, quotes = field, answers || a, quotes || q
		}
		if answer && quotes && !answers {
			hideFieldsOfAnswer(x)
		}
		answers = answers || answer
	}
	return value, answers, quotes
}

// holdsSentence reports whether a text anywhere in a value holds an SDK's
// sentence.
func holdsSentence(value any) bool {
	switch x := value.(type) {
	case string:
		return providerSentence.MatchString(x)
	case []any:
		return slices.ContainsFunc(x, holdsSentence)
	case map[string]any:
		for key, v := range x {
			if providerSentence.MatchString(key) || holdsSentence(v) {
				return true
			}
		}
	}
	return false
}

// toolAnswerTypes are the types of a message, or a part of one, that holds
// a tool's answer: the conventions', OpenAI's and Anthropic's.
var toolAnswerTypes = map[string]bool{
	toolAnswerPart: true, "function_call_output": true, "custom_tool_call_output": true, "tool_result": true,
}

// isToolAnswer reports whether an object of a message is a tool's answer:
// by its type, by the id of the call it answers, or by its role ("function"
// is what OpenAI's "tool" was called before).
func isToolAnswer(m map[string]any) bool {
	if kind, _ := m["type"].(string); toolAnswerTypes[kind] || m["role"] == "tool" || m["role"] == "function" {
		return true
	}
	for _, key := range answeredCallKeys {
		if _, ok := m[key]; ok {
			return !isCall(m)
		}
	}
	return false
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

// answeredCallKeys are the names an answer gives the id of its call by in
// the providers' own messages, and callIDKeys those and the conventions'.
var (
	answeredCallKeys = []string{"toolUseId", "tool_use_id", "tool_call_id", "call_id"}
	callIDKeys       = append([]string{"id"}, answeredCallKeys...)
)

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
	hide := func(m map[string]any) { changed = hideFieldsOfAnswer(m) || changed }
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

// hideFieldsOfAnswer replaces what a tool's answer says and keeps what it
// is: its type, role, name, status and call. It reports whether there was
// anything to replace.
func hideFieldsOfAnswer(m map[string]any) bool {
	changed := false
	for key, v := range m {
		if skeletonKeys[key] || key == "status" || v == nil || v == redactedMessage || slices.Contains(callIDKeys, key) {
			continue
		}
		m[key] = redactedMessage
		changed = true
	}
	return changed
}

// The conventions' types of a message part that asks for a tool and of one
// that holds its answer.
const (
	toolCallPart   = "tool_call"
	toolAnswerPart = "tool_call_response"
)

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
