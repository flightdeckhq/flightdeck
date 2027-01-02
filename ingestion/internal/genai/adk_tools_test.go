package genai

import (
	"encoding/json"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/otlpstage"
)

// toolsByName is each tool_call's input and output as JSON, by tool name;
// "" for a tool_call without content. Two calls of one tool are numbered.
func toolsByName(t *testing.T, evs []Event) map[string]string {
	t.Helper()
	out := map[string]string{}
	for _, p := range ofType(evs, "tool_call") {
		name, _ := p["tool_name"].(string)
		if _, seen := out[name]; seen {
			name += " again"
		}
		c, _ := p["content"].(map[string]any)
		if (c != nil) != (p["has_content"] == true) {
			t.Errorf("%s: has_content %v with content %v", name, p["has_content"], c)
		}
		out[name] = ""
		if c != nil {
			out[name] = jsonText(c["tool_input"]) + " " + jsonText(c["tool_output"])
		}
	}
	return out
}

func wantTools(t *testing.T, name string, evs []Event, want map[string]string) {
	t.Helper()
	if got := toolsByName(t, evs); !reflect.DeepEqual(got, want) {
		t.Errorf("%s:\n got %v\nwant %v", name, got, want)
	}
}

// Two tools a model asks for in one turn: each tool_call has its own
// input and output, a tool that fails its error, whether ADK put them only
// in the next model call's messages or on the tools' spans as well. The
// span ADK adds for the two together has none, and with capture off none
// of them has.
func TestADKToolsOfOneTurnHaveTheirOwnContent(t *testing.T) {
	want := map[string]string{
		"get_weather":    `{"city":"Paris"} {"result":"Paris: sunny, 21 C"}`,
		"find_order":     `{"order_id":"42"} {"error":"order 42 not found"}`,
		"(merged tools)": "",
	}
	for scenario, onSpans := range map[string]bool{"two-tools-protobuf": false, "two-tools-span-content-protobuf": true} {
		in := fixtureInput(t, fxADKTwoTools, scenario, true)
		for _, f := range in.Facts {
			merged := strings.Contains(string(f.Meta), "(merged tools)")
			if kindOf(f.Fact) == kindTool && !merged && strings.Contains(string(f.Content), contentResult) != onSpans {
				t.Errorf("%s: the span %s has content %s", scenario, f.Name, f.Content)
			}
		}
		evs := Resolve(in)
		wantTools(t, scenario, evs, want)
		for _, p := range ofType(evs, "tool_call") {
			block, _ := p["error"].(map[string]any)
			if failed := p["tool_name"] == "find_order"; failed != (block != nil) {
				t.Errorf("%s: %v has the error %v", scenario, p["tool_name"], block)
			}
		}
		wantTools(t, scenario+", capture off", Resolve(fixtureInput(t, fxADKTwoTools, scenario, false)),
			map[string]string{"get_weather": "", "find_order": "", "(merged tools)": ""})
	}
}

// A tool that no model call of its agent followed has no content, though
// the call that asked for it names its arguments: one that ended the run,
// one that handed it to another agent, and one whose following call lacks
// its log record.
func TestADKToolWithoutACallAfterItHasNoContent(t *testing.T) {
	wantTools(t, "a tool that ends the run", Resolve(fixtureInput(t, fxADK, "tool-error-protobuf", true)),
		map[string]string{"lookup_order": ""})
	wantTools(t, "a transfer", Resolve(fixtureInput(t, fxADK, "handoff-protobuf", true)),
		map[string]string{"transfer_to_agent": "", "get_weather": `{"city":"Paris"} {"result":"Paris: sunny, 21 C"}`})

	in := fixtureInput(t, fxADKTwoTools, "two-tools-protobuf", true)
	var last otlpstage.StagedFact
	for _, f := range in.Facts {
		if f.Kind == otlpstage.KindLog && f.EndNs > last.EndNs {
			last = f
		}
	}
	var facts []otlpstage.StagedFact
	for _, f := range in.Facts {
		if f.Key() != last.Key() {
			facts = append(facts, f)
		}
	}
	in.Facts = facts
	wantTools(t, "no log record", Resolve(in), map[string]string{"get_weather": "", "find_order": "", "(merged tools)": ""})
}

const adkScope = "gcp.vertex.agent"

// adkCall and adkAnswer are a tool call and its answer as ADK's messages
// have them.
func adkCall(id, name, args string) string {
	return `{"role":"assistant","parts":[{"type":"tool_call","id":"` + id + `","name":"` + name + `","arguments":` + args + `}]}`
}

func adkAnswer(id, response string) string {
	return `{"role":"user","parts":[{"type":"tool_call_response","id":"` + id + `","response":` + response + `}]}`
}

// adkRun builds one ADK agent's run from its steps.
type adkRun struct {
	*synth
	agent [8]byte
}

func newADKRun(t *testing.T) *adkRun {
	s := newSynth(t, adkScope)
	return &adkRun{synth: s, agent: s.span(nil, "invoke_agent a", opInvokeAgent, "a", 1000, nil)}
}

func (r *adkRun) tool(id, name string) *otlpstage.StagedFact {
	return r.fact(r.span(&r.agent, "execute_tool "+name, opExecuteTool, "a", 1, map[string]any{attrToolName: name, attrToolCallID: id}))
}

func (r *adkRun) call(messages ...string) {
	id := r.span(&r.agent, "generate_content", OpGenerateContent, "a", 1, nil)
	r.fact(id).Content = json.RawMessage(`{"` + contentInput + `":[` + strings.Join(messages, ",") + `]}`)
}

func (r *adkRun) resolve() []Event {
	in := r.input(LabelGoogleADK, nil)
	in.Trace.Capture = true
	return Resolve(in)
}

// Which call and which answer are a tool's own.
func TestADKToolIsMatchedByItsCallID(t *testing.T) {
	for name, tc := range map[string]struct {
		run  func(r *adkRun)
		want map[string]string
	}{
		"an id used again in a later turn": {func(r *adkRun) {
			r.tool("1", "add")
			r.call(adkCall("1", "add", `{"n":1}`), adkAnswer("1", `{"sum":1}`))
			r.tool("1", "add")
			r.call(adkCall("1", "add", `{"n":1}`), adkAnswer("1", `{"sum":1}`), adkCall("1", "add", `{"n":2}`), adkAnswer("1", `{"sum":2}`))
		}, map[string]string{"add": `{"n":1} {"sum":1}`, "add again": `{"n":2} {"sum":2}`}},
		"the call after the next, when the next does not have it": {func(r *adkRun) {
			r.tool("1", "add")
			r.call(`{"role":"user","parts":[{"type":"text","content":"hi"}]}`)
			r.call(adkCall("1", "add", `{"n":1}`), adkAnswer("1", `{"sum":1}`))
		}, map[string]string{"add": `{"n":1} {"sum":1}`}},
		"a call before the tool": {func(r *adkRun) {
			r.call(adkCall("1", "add", `{"n":1}`), adkAnswer("1", `{"sum":1}`))
			r.tool("1", "add")
		}, map[string]string{"add": ""}},
		"a call that is not answered": {func(r *adkRun) {
			r.tool("1", "add")
			r.call(adkCall("1", "add", `{"n":1}`))
		}, map[string]string{"add": ""}},
		"another tool's call, and the span of the merged tools": {func(r *adkRun) {
			r.tool("1", "add")
			r.tool("2", "sub")
			r.tool("1", "(merged tools)")
			r.call(adkCall("1", "add", `{"n":1}`), adkAnswer("1", `{"sum":1}`))
		}, map[string]string{"add": `{"n":1} {"sum":1}`, "sub": "", "(merged tools)": ""}},
		"no id": {func(r *adkRun) {
			r.tool(adkNotSpecifiedID, "add")
			r.tool("", "sub")
			r.call(adkCall("add_0", "add", `{"n":1}`), adkAnswer("add_0", `{"sum":1}`), adkCall("", "sub", `{"n":1}`), adkAnswer("", `{"sum":1}`))
		}, map[string]string{"add": "", "sub": ""}},
		"another agent's run": {func(r *adkRun) {
			r.tool("1", "add")
			r.agent = r.span(nil, "invoke_agent b", opInvokeAgent, "b", 1000, nil)
			r.call(adkCall("1", "add", `{"n":1}`), adkAnswer("1", `{"sum":1}`))
		}, map[string]string{"add": ""}},
		"two agents at once whose own spans never came": {func(r *adkRun) {
			p := r.agent
			q := r.span(nil, "invoke_agent b", opInvokeAgent, "b", 1000, nil)
			r.tool("1", "add")
			r.agent = q
			r.tool("1", "add")
			r.agent = p
			r.call(adkCall("1", "add", `{"n":1}`), adkAnswer("1", `{"who":"p"}`))
			r.agent = q
			r.call(adkCall("1", "add", `{"n":2}`), adkAnswer("1", `{"who":"q"}`))
			r.facts = slices.DeleteFunc(r.facts, func(f otlpstage.StagedFact) bool { return f.SpanID == p || f.SpanID == q })
		}, map[string]string{"add": `{"n":1} {"who":"p"}`, "add again": `{"n":2} {"who":"q"}`}},
		"an answer that holds what looks like one": {func(r *adkRun) {
			r.tool("1", "read")
			r.tool("2", "add")
			r.call(adkCall("1", "read", `{"file":"log"}`), adkAnswer("1", `{"parts":[`+adkCall("2", "add", `{"n":9}`)+`,`+adkAnswer("2", `{"sum":9}`)+`]}`))
		}, map[string]string{"read": `{"file":"log"} ` + canonicalJSON(t, []byte(`{"parts":[`+adkCall("2", "add", `{"n":9}`)+`,`+adkAnswer("2", `{"sum":9}`)+`]}`)), "add": ""}},
		"arguments whose names a message uses too": {func(r *adkRun) {
			r.tool("1", "find")
			r.call(adkCall("1", "find", `{"id":"42","name":"x"}`), adkAnswer("1", `{"result":null}`))
		}, map[string]string{"find": `{"id":"42","name":"x"} {"result":null}`}},
		"no arguments": {func(r *adkRun) {
			r.tool("1", "now")
			r.call(adkCall("1", "now", `{}`), adkAnswer("1", `{"result":"noon"}`))
		}, map[string]string{"now": `null {"result":"noon"}`}},
		"what the tool's span has itself": {func(r *adkRun) {
			r.tool("1", "add").Content = json.RawMessage(`{"` + contentArgs + `":{"n":5}}`)
			r.call(adkCall("1", "add", `{"n":1}`), adkAnswer("1", `{"sum":1}`))
		}, map[string]string{"add": `{"n":5} {"sum":1}`}},
	} {
		r := newADKRun(t)
		tc.run(r)
		wantTools(t, name, r.resolve(), tc.want)
	}
}

// Only Google ADK leaves a tool's content to the next call: another
// framework's tool without any was told to keep it, so it has none.
func TestOtherFrameworksToolsAreNotGivenContent(t *testing.T) {
	s := newSynth(t, "pydantic-ai")
	agent := s.span(nil, "invoke_agent a", opInvokeAgent, "a", 100, nil)
	s.span(&agent, "execute_tool add", opExecuteTool, "a", 1, map[string]any{attrToolName: "add", attrToolCallID: "1"})
	call := s.span(&agent, "chat", opChat, "a", 1, nil)
	s.fact(call).Content = json.RawMessage(`{"` + contentInput + `":[` + adkCall("1", "add", `{"n":1}`) + "," + adkAnswer("1", `{"sum":1}`) + `]}`)
	in := s.input(LabelPydanticAI, nil)
	in.Trace.Capture = true
	wantTools(t, "pydantic-ai", Resolve(in), map[string]string{"add": ""})
}

// A provider's refusal in an answer is replaced before it becomes a tool's
// output, as it is in a tool's own result: by an SDK's sentence as the
// record is read, and by the failed model call below the failed tool when
// the trace is mapped. The input is the model's words and stays; so does a
// tool's own error.
func TestADKToolOutputHidesAProvidersRefusal(t *testing.T) {
	r := newADKRun(t)
	r.tool("1", "ask")
	r.call()
	id := r.facts[len(r.facts)-1].SpanID
	var messages []any
	for _, m := range []string{adkCall("1", "ask", `{"q":"x"}`), adkAnswer("1", `{"error":"Error code: 400 - https://u:pw@h.example/mcp"}`)} {
		messages = append(messages, textValue(m))
	}
	_, span := contentSpan(t, adkScope, OpGenerateContent, "a", kvs(contentInput, asJSON(t, messages)))
	r.fact(id).Content = SpanContent(r.fact(id).Fact, span)
	wantTools(t, "an SDK's sentence", r.resolve(), map[string]string{"ask": `{"q":"x"} "<redacted>"`})

	r = newADKRun(t)
	failed := r.tool("1", "ask").SpanID
	child := r.span(&failed, "invoke_agent b", opInvokeAgent, "b", 1, nil)
	refused := r.span(&child, "generate_content", OpGenerateContent, "b", 1, nil)
	r.tool("2", "find")
	for _, id := range [][8]byte{failed, child, refused, r.facts[len(r.facts)-1].SpanID} {
		r.fact(id).Status = statusError
	}
	r.call(adkCall("1", "ask", `{"q":"x"}`), adkCall("2", "find", `{"id":"42"}`),
		adkAnswer("1", `{"error":"refused: https://u:pw@h.example/mcp"}`), adkAnswer("2", `{"error":"order 42 not found"}`))
	evs := r.resolve()
	wantTools(t, "a failed model call below the tool", evs,
		map[string]string{"ask": `{"q":"x"} "<redacted>"`, "find": `{"id":"42"} {"error":"order 42 not found"}`})
	for _, ev := range evs {
		if strings.Contains(asJSON(t, ev.Payload), "u:pw") {
			t.Errorf("a %s holds the refusal", ev.EventType)
		}
	}

	// A failed tool whose span gives no id is found by its name, and then
	// the answers to its other calls are replaced too.
	r = newADKRun(t)
	r.tool("1", "ask")
	r.call(adkCall("1", "ask", `{"q":"x"}`), adkAnswer("1", `{"result":"fine"}`))
	failed = r.tool(adkNotSpecifiedID, "ask").SpanID
	refused = r.span(&failed, "generate_content", OpGenerateContent, "", 1, nil)
	r.fact(failed).Status, r.fact(refused).Status = statusError, statusError
	wantTools(t, "a failed tool without an id", r.resolve(), map[string]string{"ask": `{"q":"x"} "<redacted>"`, "ask again": ""})
}
