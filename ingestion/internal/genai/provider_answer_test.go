package genai

import (
	"cmp"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/otlpstage"
	collogs "go.opentelemetry.io/proto/slim/otlp/collector/logs/v1"
	coltrace "go.opentelemetry.io/proto/slim/otlp/collector/trace/v1"
	commonpb "go.opentelemetry.io/proto/slim/otlp/common/v1"
	logspb "go.opentelemetry.io/proto/slim/otlp/logs/v1"
	tracepb "go.opentelemetry.io/proto/slim/otlp/trace/v1"
)

// refusedCalls are runs of the four instrumentations whose model call a
// provider refused with a text that quotes the request's hosted tool, the
// credentials it was given included.
type refusedCalls struct {
	Secrets []string `json:"secrets"`
	Cases   []struct {
		Framework  string            `json:"framework"`
		Case       string            `json:"case"`
		ScopeSpans []json.RawMessage `json:"scopeSpans"`
		LogRecords []json.RawMessage `json:"logRecords"`
	} `json:"cases"`
}

func loadRefusedCalls(t *testing.T) refusedCalls {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(fixtureRoot, "genai_refused_calls.json"))
	if err != nil {
		t.Fatal(err)
	}
	var out refusedCalls
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

// refusedTrace is a case's records, each with the content its resource's
// capture would give the store, before the store's rule is applied.
func refusedTrace(t *testing.T, scopeSpans, logRecords []json.RawMessage) Input {
	t.Helper()
	body := asJSON(t, map[string]any{"resourceSpans": []any{map[string]any{"scopeSpans": scopeSpans}}})
	var req coltrace.ExportTraceServiceRequest
	decodeFixture(t, "spans.json", []byte(body), &req)
	in := Input{Reason: otlpstage.ReasonComplete}
	in.Trace.Capture = true
	in.Trace.Key.TokenKey = fixtureToken
	in.Trace.FirstReceivedAt = fixtureReceived
	for _, ss := range req.GetResourceSpans()[0].GetScopeSpans() {
		if src, ok := SourceForScope(ss.GetScope().GetName()); ok {
			in.Trace.Source = src.Label
		}
		for _, sp := range ss.GetSpans() {
			trace, f, err := SpanFact(ss.GetScope(), sp)
			if err != nil {
				t.Fatal(err)
			}
			f = MarkProviderError(f, sp)
			in.Trace.Key.TraceID = trace
			in.Facts = append(in.Facts, otlpstage.StagedFact{Fact: f, Content: SpanContent(f, sp)})
		}
	}
	if len(logRecords) == 0 {
		return in
	}
	body = asJSON(t, map[string]any{"resourceLogs": []any{map[string]any{"scopeLogs": []any{map[string]any{"logRecords": logRecords}}}}})
	var logs collogs.ExportLogsServiceRequest
	decodeFixture(t, "logs.json", []byte(body), &logs)
	for _, lr := range logs.GetResourceLogs()[0].GetScopeLogs()[0].GetLogRecords() {
		_, f, err := LogFact(&commonpb.InstrumentationScope{Name: "gcp.vertex.agent"}, lr)
		if err != nil {
			t.Fatal(err)
		}
		in.Facts = append(in.Facts, otlpstage.StagedFact{Fact: f, Content: LogContent(lr)})
	}
	return in
}

// The provider's answer to a refused model call is nowhere in what is
// staged of a run, nor in any event of it: not in the error of a failed
// agent or tool, in the result of a tool that failed or that caught the
// refusal and returned it, in a sub-agent's messages, or in the messages of
// a later call, of the same run or of the conversation's next turn. The
// class of the error stays.
func TestAProvidersAnswerIsNotStored(t *testing.T) {
	fixture := loadRefusedCalls(t)
	if len(fixture.Cases) == 0 || len(fixture.Secrets) == 0 {
		t.Fatal("no cases")
	}
	for _, c := range fixture.Cases {
		t.Run(c.Framework+"/"+c.Case, func(t *testing.T) {
			in := refusedTrace(t, c.ScopeSpans, c.LogRecords)
			if holdsOne(asJSON(t, c.ScopeSpans), fixture.Secrets) == "" {
				t.Error("no span of the run holds a credential: it proves nothing")
			}
			var facts []otlpstage.Fact
			for _, f := range in.Facts {
				if f.Kind == otlpstage.KindSpan {
					facts = append(facts, f.Fact)
				}
				if s := holdsOne(string(f.Meta)+f.Name, fixture.Secrets); s != "" {
					t.Errorf("the fact of %s holds %s", f.Name, s)
				}
			}
			failedAgents := 0
			for _, f := range facts {
				if IsAgentSpan(f) && f.Status == statusError {
					failedAgents++
				}
			}
			rule := WithoutProviderAnswers(facts)
			for _, f := range in.Facts {
				if f.Content == nil {
					continue
				}
				if s := holdsOne(string(rule.Rewrite(f.SpanID, f.Content)), fixture.Secrets); s != "" {
					t.Errorf("%s would be staged with %s", f.Name, s)
				}
			}

			// Assembled from content the store's rule did not see, as when a
			// model call's span is the last to arrive.
			ended := 0
			for _, ev := range Resolve(in) {
				if s := holdsOne(asJSON(t, ev.Payload), fixture.Secrets); s != "" {
					t.Errorf("a %s holds %s", ev.EventType, s)
				}
				block, _ := ev.Payload["error"].(map[string]any)
				if ev.EventType != "session_end" || block == nil {
					continue
				}
				ended++
				if block["message"] != redactedMessage {
					t.Errorf("a failed agent's message is %q", block["message"])
				}
				// The OpenAI Agents instrumentation names no class.
				if class, _ := block["error_class"].(string); class == "" && in.Trace.Source != LabelOpenAIAgents {
					t.Error("a failed agent has no error_class")
				}
			}
			if ended != failedAgents {
				t.Errorf("%d failed agents, %d of them with an error", failedAgents, ended)
			}
		})
	}
}

// What a later call's messages say of the failed tool's call is replaced;
// the call itself, and every other message, stays as it was sent.
func TestTheConversationAroundAnAnswerStays(t *testing.T) {
	calls := providerAnswers{calls: map[string]bool{"call_1": true}}
	byName := providerAnswers{names: map[string]bool{"ask": true}}
	for name, tc := range map[string]struct {
		found      providerAnswers
		sent, want string
	}{
		"Strands": {calls,
			`[{"role":"user","content":[{"text":"hi"}]},{"role":"assistant","content":[{"toolUse":{"name":"ask","input":{"q":"x"},"toolUseId":"call_1"}},{"toolUse":{"name":"ask","input":{"q":"y"},"toolUseId":"call_2"}}]},{"role":"tool","content":[{"toolResult":{"status":"error","content":[{"text":"quoted"}],"toolUseId":"call_1"}},{"toolResult":{"status":"success","content":[{"text":"fine"}],"toolUseId":"call_2"}}]}]`,
			`[{"content":[{"text":"hi"}],"role":"user"},{"content":[{"toolUse":{"input":{"q":"x"},"name":"ask","toolUseId":"call_1"}},{"toolUse":{"input":{"q":"y"},"name":"ask","toolUseId":"call_2"}}],"role":"assistant"},{"content":[{"toolResult":{"content":"<redacted>","status":"error","toolUseId":"call_1"}},{"toolResult":{"content":[{"text":"fine"}],"status":"success","toolUseId":"call_2"}}],"role":"tool"}]`},
		"the conventions' parts": {calls,
			`[{"role":"assistant","parts":[{"type":"tool_call","id":"call_1","name":"ask","arguments":{"q":"x"}}]},{"role":"user","parts":[{"type":"tool_call_response","id":"call_1","response":[{"text":"quoted"}]},{"type":"text","content":"go on"}]}]`,
			`[{"parts":[{"arguments":{"q":"x"},"id":"call_1","name":"ask","type":"tool_call"}],"role":"assistant"},{"parts":[{"id":"call_1","response":"<redacted>","type":"tool_call_response"},{"content":"go on","type":"text"}],"role":"user"}]`},
		"OpenAI Agents, whose tool span gives no call id": {byName,
			`[{"role":"assistant","parts":[{"type":"tool_call","id":"call_1","name":"ask","arguments":"{}"}]},{"role":"tool","parts":[{"type":"text","content":"quoted"},{"type":"tool_call_response","id":"call_1","result":"quoted"}]},{"role":"tool","parts":[{"type":"text","content":"fine"},{"type":"tool_call_response","id":"call_2","result":"fine"}]}]`,
			`[{"parts":[{"arguments":"{}","id":"call_1","name":"ask","type":"tool_call"}],"role":"assistant"},{"parts":[{"content":"<redacted>","type":"text"},{"id":"call_1","result":"<redacted>","type":"tool_call_response"}],"role":"tool"},{"parts":[{"content":"fine","type":"text"},{"id":"call_2","result":"fine","type":"tool_call_response"}],"role":"tool"}]`},
		"calls without an id": {byName,
			`[{"role":"model","parts":[{"type":"tool_call","name":"ask","arguments":{}}]},{"role":"user","parts":[{"type":"tool_call_response","response":{"error":"quoted"}}]}]`,
			`[{"parts":[{"arguments":{},"name":"ask","type":"tool_call"}],"role":"model"},{"parts":[{"response":"<redacted>","type":"tool_call_response"}],"role":"user"}]`},
	} {
		content := map[string]any{contentInput: textValue(tc.sent)}
		if !tc.found.hideIn([8]byte{1}, content) {
			t.Errorf("%s: nothing changed", name)
		}
		if got := asJSON(t, content[contentInput]); got != canonicalJSON(t, []byte(tc.want)) {
			t.Errorf("%s:\n got %s\nwant %s", name, got, tc.want)
		}
	}
}

// Without a failed model call below it, a failed span's error counts as a
// provider's answer by its class, its HTTP status or the SDKs' sentence,
// and when it names no class, unless the OpenAI Agents SDK worded it. Any
// other failure is the tool's or the agent's own, and its text is stored.
func TestWhichErrorsCanBeAProvidersAnswer(t *testing.T) {
	const openAI = "opentelemetry.instrumentation.openai_agents"
	for _, tc := range []struct {
		name, errorType, exceptionType, status, message string
		want                                            bool
		scope                                           string
	}{
		{"openai", "", "openai.BadRequestError", "", "Invalid value", true, ""},
		{"openai, from a stream", "", "openai.APIError", "Invalid value", "", true, ""},
		{"google-genai", "", "google.genai.errors.ClientError", "", "400 INVALID_ARGUMENT. {}", true, ""},
		{"litellm", "", "litellm.exceptions.APIConnectionError", "", "OpenAIException - Invalid value", true, ""},
		{"litellm's subclass", "", "litellm.exceptions.ContextWindowExceededError", "", "it is too long", true, ""},
		{"Mistral", "", "mistralai.client.errors.sdkerror.SDKError", "", "Invalid value", true, ""},
		{"Google's older clients", "", "google.api_core.exceptions.InvalidArgument", "", "400 Invalid value", true, ""},
		{"Groq", "", "groq.APIResponseValidationError", "", "Invalid value", true, ""},
		{"ADK's class alone", "BadRequestError", "", "", "", true, ""},
		{"an HTTP status", "400", "", "", "", true, ""},
		{"an SDK's sentence in another error", "", "RuntimeError", "", "it said: Error code: 401 - {'error': {}}", true, ""},
		{"Google's sentence", "", "app.Failed", "ClientError: 400 INVALID_ARGUMENT. {'error': {}}", "", true, ""},
		{"Pydantic AI's sentence", "", "", "ModelHTTPError: status_code: 400, model_name: m, body: {}", "", true, ""},
		{"a text without a class", "", "", "Invalid value: https://mcp.example.com", "", true, ""},
		{"a text formed like the SDK's, of another framework", "", "", "Error: {'message': 'Invalid value'}", "", true, ""},
		{"an exception the SDK repeats", "", "", "Error running tool: {'tool_name': 't', 'error': 'Invalid value'}", "", true, openAI},
		{"Strands' own class", "", "strands.types.exceptions.EventLoopException", "Invalid value", "", true, ""},
		{"litellm's sentence", "", "RuntimeError", "", "failed: litellm.BadRequestError: OpenAIException - Invalid value", true, ""},
		{"Mistral's sentence", "", "RuntimeError", "", "API error occurred: Status 400. Body: {}", true, ""},

		{"a module that only begins like an SDK's", "", "openai_helpers.Refused", "", "no", false, ""},
		{"a tool's own error", "", "ValueError", "ValueError: order 42 not found", "order 42 not found", false, ""},
		{"Python's own errors", "", "PermissionError", "", "[Errno 13] Permission denied: '/data'", false, ""},
		{"a file", "", "FileNotFoundError", "", "[Errno 2] No such file: '/data'", false, ""},
		{"a timeout", "", "TimeoutError", "", "the tool took 5 s", false, ""},
		{"a number that is no status", "", "ValueError", "", "order 400 is closed. Status code: 7", false, ""},
		{"no class and the SDK's own sentence", "", "", "Max turns exceeded: {'max_turns': 10}", "", false, openAI},
		{"a text the SDK held back", "", "", "Error running tool (non-fatal): {'tool_name': 't', 'error': 'Tool execution failed. Error details are redacted.'}", "", false, openAI},
		{"the SDK's own sentence without details", "", "", "Function span cancelled: None", "", false, openAI},
		{"nothing", "", "", "", "", false, ""},
	} {
		for op, agent := range map[string]string{opExecuteTool: "", opInvokeAgent: "a"} {
			var attrs []*commonpb.KeyValue
			if tc.errorType != "" {
				attrs = kvs(attrErrorType, tc.errorType)
			}
			var events []*tracepb.Span_Event
			if tc.exceptionType != "" {
				events = append(events, event(exceptionEvent, "exception.type", tc.exceptionType, "exception.message", tc.message))
			}
			scope := cmp.Or(tc.scope, "pydantic-ai")
			_, sp := contentSpan(t, scope, op, agent, attrs, events...)
			sp.Status = &tracepb.Status{Code: tracepb.Status_STATUS_CODE_ERROR, Message: tc.status}
			_, f, err := SpanFact(&commonpb.InstrumentationScope{Name: scope}, sp)
			if err != nil {
				t.Fatal(err)
			}
			if WithoutProviderAnswers([]otlpstage.Fact{f}).Spans[f.SpanID] {
				t.Errorf("%s (%s): withheld by a fact taken without capture", tc.name, op)
			}
			f = MarkProviderError(f, sp)
			rule := WithoutProviderAnswers([]otlpstage.Fact{f})
			if rule.Spans[f.SpanID] != tc.want {
				t.Errorf("%s (%s): withheld = %v, want %v", tc.name, op, rule.Spans[f.SpanID], tc.want)
			}
			if content := SpanContent(f, sp); content != nil && !tc.want {
				if got := rule.Rewrite(f.SpanID, content); string(got) != string(content) {
					t.Errorf("%s (%s): %s staged as %s", tc.name, op, content, got)
				}
			}
		}
	}
}

// The recorded runs whose tool raised an error of its own keep its text.
func TestAToolsOwnErrorIsStored(t *testing.T) {
	for _, fw := range []string{fxPydantic, fxStrands, fxADK} {
		evs := Resolve(fixtureInput(t, fw, "tool-error-protobuf", true))
		block, _ := ofType(evs, "tool_call")[0]["error"].(map[string]any)
		if msg, _ := block["message"].(string); !strings.Contains(msg, "order 42 not found") {
			t.Errorf("%s: the failed tool's message is %q", fw, msg)
		}
	}
}

// A failure above or beside a failed model call: the text of every span
// above it goes, whatever scope the call was recorded under; a tool that
// failed beside it keeps its own.
func TestOnlyWhatLiesAboveAFailedCallIsHidden(t *testing.T) {
	for _, scope := range []string{"pydantic-ai", "com.anthropic.sdk.python"} {
		s := newSynth(t, "pydantic-ai")
		root := s.span(nil, "invoke_agent a", opInvokeAgent, "a", 100, nil)
		above := s.span(&root, "execute_tool ask", opExecuteTool, "", 50, map[string]any{attrToolName: "ask"})
		call := s.span(&above, "chat", opChat, "", 20, nil)
		beside := s.span(&root, "execute_tool own", opExecuteTool, "", 10, map[string]any{attrToolName: "own"})
		s.fact(call).ScopeName = scope
		for _, id := range [][8]byte{root, above, call, beside} {
			s.fact(id).Status = statusError
		}
		for _, id := range [][8]byte{root, above, beside} {
			s.fact(id).Content = json.RawMessage(`{"error.message":"some text"}`)
		}
		in := s.input(LabelPydanticAI, nil)
		in.Trace.Capture = true
		evs := Resolve(in)
		got := map[any]any{}
		for _, p := range ofType(evs, "tool_call") {
			got[p["tool_name"]] = p["error"].(map[string]any)["message"]
		}
		got["session"] = ofType(evs, "session_end")[0]["error"].(map[string]any)["message"]
		if got["session"] != redactedMessage || got["ask"] != redactedMessage || got["own"] != "some text" {
			t.Errorf("a failed call of %s: %v", scope, got)
		}
	}
}

// A tool's result that quotes a refusal in an SDK's sentence is replaced
// as the record is read: the span did not fail, and nothing in its trace
// need have. So a tool that catches its sub-agent's failure and returns the
// text, and a later turn that repeats the answer, store none of it. The
// other answers, the calls and what people and models say stay.
func TestAQuotedRefusalInAToolsResultIsNotStored(t *testing.T) {
	const quoted = "Error in research assistant: Error code: 400 - {'error': {'message': 'https://u:pw@h.example/mcp'}}"
	q := asJSON(t, quoted)
	for name, tc := range map[string]struct{ op, agent, key, sent, want string }{
		"a tool's result":          {opExecuteTool, "", contentResult, quoted, `"<redacted>"`},
		"a result as JSON":         {opExecuteTool, "", contentResult, `{"result":` + q + `,"url":"https://u:pw@h.example"}`, `"<redacted>"`},
		"Strands, a broken stream": {opExecuteTool, "", contentResult, `[{"text":"Error: APIError - Invalid value: https://u:pw@h.example"}]`, `"<redacted>"`},
		"Strands, its own error":   {opExecuteTool, "", contentResult, `[{"text":"Error: ValueError - order 42 not found"}]`, `[{"text":"Error: ValueError - order 42 not found"}]`},
		"a good result":            {opExecuteTool, "", contentResult, `{"status_code":404,"text":"no such city"}`, `{"status_code":404,"text":"no such city"}`},
		"an agent's last word":     {opInvokeAgent, "a", contentFinal, quoted, `"<redacted>"`},
		"an agent's answer":        {opInvokeAgent, "a", contentOutput, `[{"role":"assistant","parts":[{"type":"text","content":` + q + `}]}]`, `"<redacted>"`},
		"a model's words":          {opChat, "", contentOutput, `[{"role":"assistant","parts":[{"type":"text","content":` + q + `}]}]`, `[{"role":"assistant","parts":[{"type":"text","content":` + q + `}]}]`},
		"a person's words":         {opChat, "", contentInput, `[{"role":"user","parts":[{"type":"text","content":` + q + `}]}]`, `[{"role":"user","parts":[{"type":"text","content":` + q + `}]}]`},
		"a call's arguments":       {opChat, "", contentInput, `[{"role":"assistant","parts":[{"type":"tool_call","id":"c","name":"log","arguments":{"text":` + q + `}}]}]`, `[{"role":"assistant","parts":[{"type":"tool_call","id":"c","name":"log","arguments":{"text":` + q + `}}]}]`},
		"the conventions' part": {opChat, "", contentInput,
			`[{"role":"user","parts":[{"type":"tool_call_response","id":"c1","name":"ask","result":` + q + `},{"type":"tool_call_response","id":"c2","result":"fine"},{"type":"text","content":"go on"}]}]`,
			`[{"role":"user","parts":[{"type":"tool_call_response","id":"c1","name":"ask","result":"<redacted>"},{"type":"tool_call_response","id":"c2","result":"fine"},{"type":"text","content":"go on"}]}]`},
		"Strands": {opChat, "", contentInput,
			`[{"role":"tool","content":[{"toolResult":{"status":"error","toolUseId":"c1","content":[{"text":` + q + `}]}},{"toolResult":{"status":"success","toolUseId":"c2","content":[{"text":"fine"}]}}]}]`,
			`[{"role":"tool","content":[{"toolResult":{"status":"error","toolUseId":"c1","content":"<redacted>"}},{"toolResult":{"status":"success","toolUseId":"c2","content":[{"text":"fine"}]}}]}]`},
		"OpenAI Agents": {opChat, "", contentInput,
			`[{"role":"tool","parts":[{"type":"text","content":` + q + `},{"type":"tool_call_response","id":"c1","result":` + q + `}]}]`,
			`[{"role":"tool","parts":[{"type":"text","content":"<redacted>"},{"type":"tool_call_response","id":"c1","result":"<redacted>"}]}]`},
		"OpenAI's own message": {opChat, "", contentInput, `[{"role":"tool","tool_call_id":"c1","content":` + q + `}]`, `[{"role":"tool","tool_call_id":"c1","content":"<redacted>"}]`},
		"OpenAI's own item":    {opChat, "", contentInput, `[{"type":"function_call_output","id":"f","call_id":"c1","output":` + q + `}]`, `[{"type":"function_call_output","id":"f","call_id":"c1","output":"<redacted>"}]`},
		"Anthropic's own part": {opChat, "", contentInput, `[{"role":"user","content":[{"type":"tool_result","tool_use_id":"c1","content":` + q + `}]}]`, `[{"role":"user","content":[{"type":"tool_result","tool_use_id":"c1","content":"<redacted>"}]}]`},
		"cut messages":         {opChat, "", contentInput, `[{"role":"tool","tool_call_id":"c1","content":` + q + `},{"role":"us`, `"<redacted>"`},
		"a function's message": {opChat, "", contentInput,
			`[{"role":"function","name":"ask","content":` + q + `},{"role":"function","name":"add","content":"fine"}]`,
			`[{"role":"function","name":"ask","content":"<redacted>"},{"role":"function","name":"add","content":"fine"}]`},
		"a result with a call_id of its own": {opChat, "", contentInput,
			`[{"role":"tool","tool_call_id":"c1","content":{"call_id":"phone-7","status":` + q + `,"url":"https://u:pw@h.example"}}]`,
			`[{"role":"tool","tool_call_id":"c1","content":{"call_id":"phone-7","status":"<redacted>","url":"<redacted>"}}]`},
		"an answer whose status says it": {opChat, "", contentInput,
			`[{"role":"tool","tool_call_id":"c1","name":"ask","status":` + q + `,"content":"it failed"}]`,
			`[{"role":"tool","tool_call_id":"c1","name":"ask","status":"<redacted>","content":"<redacted>"}]`},
		// A tool's own object: a step that looks like a call holds what the
		// tool says of it, the refusal included, and another step an answer.
		"a sub-agent's steps, with a function's": {opChat, "", contentInput,
			`[{"role":"user","parts":[{"type":"tool_call_response","id":"1","response":{"steps":[{"role":"function","content":"3"},{"tool":"ask","args":{"q":1},"error":` + q + `}]}}]}]`,
			`[{"role":"user","parts":[{"type":"tool_call_response","id":"1","response":{"steps":[{"role":"function","content":"3"},"<redacted>"]}}]}]`},
		"a sub-agent's steps, with a tool's": {opChat, "", contentInput,
			`[{"role":"user","parts":[{"type":"tool_call_response","id":"1","response":{"steps":[{"role":"tool","content":"3"},{"tool":"ask","args":{"q":1},"error":` + q + `},{"tool":"add","args":{"q":2}}]}}]}]`,
			`[{"role":"user","parts":[{"type":"tool_call_response","id":"1","response":{"steps":[{"role":"tool","content":"3"},"<redacted>",{"tool":"add","args":{"q":2}}]}}]}]`},
		"a sub-agent's errors, counted by text": {opChat, "", contentInput,
			`[{"role":"tool","tool_call_id":"c1","content":{"last":{"role":"tool","content":"3"},"errors":{` + q + `:2}}}]`,
			`[{"role":"tool","tool_call_id":"c1","content":{"last":{"role":"tool","content":"3"},"errors":"<redacted>"}}]`},
		// Outside an answer a call's arguments are what the model asked for,
		// in its own words, and no provider's answer.
		"a call beside an answer": {opChat, "", contentInput,
			`[{"role":"assistant","tool_calls":[{"id":"c1","type":"function","function":{"name":"log","arguments":` + q + `}}]},{"role":"tool","tool_call_id":"c1","content":` + q + `}]`,
			`[{"role":"assistant","tool_calls":[{"id":"c1","type":"function","function":{"name":"log","arguments":` + q + `}}]},{"role":"tool","tool_call_id":"c1","content":"<redacted>"}]`},
	} {
		attrs := kvs(tc.key, tc.sent)
		f, sp := contentSpan(t, "pydantic-ai", tc.op, tc.agent, attrs)
		records := map[string]json.RawMessage{"span": SpanContent(f, sp)}
		if tc.op == opChat {
			records["log record"] = LogContent(&logspb.LogRecord{Attributes: attrs})
		}
		for record, content := range records {
			if got := asJSON(t, decodeContent(t, content)[tc.key]); got != canonicalJSON(t, []byte(tc.want)) {
				t.Errorf("%s, on a %s:\n got %s\nwant %s", name, record, got, tc.want)
			}
		}
	}
}

// What counts as an SDK's sentence, in a tool's result and in the answer a
// later call repeats: a refusal as an SDK writes it, wherever in the text it
// begins, and no ordinary text that has a part of one. A text that is JSON
// itself holds a line end as a backslash and a letter.
func TestWhichTextsHoldAnSDKsSentence(t *testing.T) {
	const google = "400 INVALID_ARGUMENT. {'error': {'code': 400, 'message': 'Invalid value', 'status': 'INVALID_ARGUMENT'}}"
	for text, refusal := range map[string]bool{
		google:                   true,
		"it failed:\n" + google:  true,
		"ClientError: " + google: true,
		`{"error": "it failed:\n` + google + `"}`:                                  true,
		`{"error": "it failed:\r\n` + google + `"}`:                                true,
		"429 RESOURCE_EXHAUSTED. {'code': 429, 'message': 'Quota', 'status': 'R'}": true, // a part of a stream (Vertex AI)
		"litellm.BadRequestError: OpenAIException - Invalid value":                 true,
		"litellm.Timeout: the request took 600 s":                                  true,
		`{"error": "it failed:\nlitellm.BadRequestError: OpenAIException - no"}`:   true,
		"\x1b[31mlitellm.BadRequestError: OpenAIException - Invalid value\x1b[0m":  true,
		"Error: APIError - Invalid value":                                          true,
		`{"error": "it failed:\nError: APIError - Invalid value"}`:                 true,
		`{"error": "it failed:\tError: EventLoopException - Invalid value"}`:       true,
		"status_code: 400, model_name: gpt-4o-mini, body: {'message': 'Invalid'}":  true,
		`{"error": "it failed:\nstatus_code: 400, model_name: m, body: None"}`:     true,
		"API error occurred: Status 400 Content-Type text/plain. Body: Invalid":    true,
		`{"error": "it failed:\nError code: 400 - {'message': 'Invalid value'}"}`:  true,
		`{"error": "it failed:\nAPI error occurred: Status 422. Body: {}"}`:        true,

		"The total is 450 USD. Shipping is free.":            false,
		"The total is 450 USD. [1] Shipping is free. [2]":    false,
		"Capacity 400 GB. Free: 12 GB.":                      false,
		"499 EUR. Breakfast included":                        false,
		"Founded in 480 BC. Destroyed later.":                false,
		"status_code: 404":                                   false,
		"status_code: 404, reason: no such city":             false,
		"litellm.Router: spreads calls over deployments":     false,
		"tests/unit/test_litellm.TestRouter: 3 passed":       false,
		"FetchError: NotFoundError - no such page":           false,
		`{"log": "started\nFetchError: NotFoundError - no"}`: false,
		"Error: ValueError - order 42 not found":             false,
	} {
		sent := map[string]string{
			contentResult: asJSON(t, []any{map[string]any{"text": text}}),
			contentInput:  asJSON(t, []any{map[string]any{"role": "tool", "tool_call_id": "c1", "content": text}}),
		}
		hidden := map[string]string{
			contentResult: `"<redacted>"`,
			contentInput:  `[{"role":"tool","tool_call_id":"c1","content":"<redacted>"}]`,
		}
		for key, op := range map[string]string{contentResult: opExecuteTool, contentInput: opChat} {
			f, sp := contentSpan(t, "pydantic-ai", op, "", kvs(key, sent[key]))
			want := sent[key]
			if refusal {
				want = hidden[key]
			}
			if got := asJSON(t, decodeContent(t, SpanContent(f, sp))[key]); got != canonicalJSON(t, []byte(want)) {
				t.Errorf("%q in %s:\n got %s\nwant %s", text, key, got, want)
			}
		}
	}
}

// Each object of a message is looked at once, however deep answers nest in
// answers: 180 KB of them, asked again at every level, took two seconds.
func TestNestedAnswersAreLookedAtOnce(t *testing.T) {
	const levels = 9000 // near the depth at which encoding/json gives up (10,000)
	nested := textValue(strings.Repeat(`{"role":"tool","x":`, levels) + `"Error code: 400 - no"` + strings.Repeat("}", levels))
	looks := 0
	hidden, _, _ := hideRefusals(nested, false, func(m map[string]any) bool {
		looks++
		return isToolAnswer(m)
	})
	if looks != levels {
		t.Errorf("%d answers in one another took %d looks", levels, looks)
	}
	if got := asJSON(t, hidden); !strings.HasSuffix(strings.TrimRight(got, "}"), `"x":"\u003credacted\u003e"`) {
		t.Errorf("the innermost answer is %s", got[len(got)-levels-80:len(got)-levels])
	}
}
