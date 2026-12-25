package handlers

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/ingestion/identity"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/genai"
	collogs "go.opentelemetry.io/proto/slim/otlp/collector/logs/v1"
	coltrace "go.opentelemetry.io/proto/slim/otlp/collector/trace/v1"
	commonpb "go.opentelemetry.io/proto/slim/otlp/common/v1"
	tracepb "go.opentelemetry.io/proto/slim/otlp/trace/v1"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
)

// ceilingCases are the recordings each source the router maps is tested
// on, by the source's name. A source added to the router needs its case
// here: its scenarios, and any content attribute it sends that
// recordedContentKeys does not name yet.
var ceilingCases = map[string][]string{
	sourceClaudeCode:        ccVersions,
	genai.LabelPydanticAI:   {"pydantic-ai-2.64.0"},
	genai.LabelStrands:      {"strands-agents-1.63.0"},
	genai.LabelOpenAIAgents: {"openai-agents-0.24.0"},
	genai.LabelGoogleADK:    {"google-adk-2.13.0"},
}

// recordedContentKeys are the attributes of log records, spans and span
// events that hold content in the recordings, whether or not the
// receiver reads them.
var recordedContentKeys = map[string]bool{
	// Claude Code's log records and spans.
	"prompt": true, "prompt_text": true, "user_prompt": true, "response": true,
	"tool_input": true, "tool_parameters": true, "full_command": true, "error": true,
	"file_path": true,
	// The GenAI conventions, and what the frameworks add to them.
	"gen_ai.input.messages": true, "gen_ai.output.messages": true,
	"gen_ai.system_instructions": true, "gen_ai.tool.definitions": true,
	"gen_ai.tool.call.arguments": true, "gen_ai.tool.call.result": true,
	"gen_ai.tool.description": true, "gen_ai.tool.json_schema": true,
	"gen_ai.agent.description": true, "final_result": true,
	"pydantic_ai.all_messages": true, "model_request_parameters": true,
	// Strands' older message events, and exceptions.
	"content": true, "message": true, "tool.result": true,
	"exception.message": true, "exception.stacktrace": true,
}

// identifierKeys are the keys inside a content document that hold
// identifiers or shapes, not text: a tool's name in its definition is the
// same string as its metadata.
var identifierKeys = map[string]bool{
	"type": true, "id": true, "name": true, "role": true, "status": true, "finish_reason": true,
	"toolUseId": true, "mcp_server_name": true, "mcp_tool_name": true,
}

// minContentLen is the shortest content string worth looking for: a
// shorter one ("ls", "Paris") also occurs in names and ids.
const minContentLen = 6

// contentStrings collects content: whole strings, and the values inside
// the JSON documents strings hold.
type contentStrings map[string]bool

func (c contentStrings) add(v any, key string) {
	switch x := v.(type) {
	case string:
		if identifierKeys[key] || genai.IsRedacted(x) {
			return
		}
		var doc any
		if json.Unmarshal([]byte(x), &doc) == nil {
			if _, isStr := doc.(string); !isStr {
				c.add(doc, key)
				return
			}
		}
		if len(x) >= minContentLen {
			c[x] = true
		}
	case map[string]any:
		for k, item := range x {
			c.add(item, k)
		}
	case []any:
		for _, item := range x {
			c.add(item, key)
		}
	}
}

func anyValue(v *commonpb.AnyValue) any {
	switch x := v.GetValue().(type) {
	case *commonpb.AnyValue_StringValue:
		return x.StringValue
	case *commonpb.AnyValue_ArrayValue:
		var out []any
		for _, item := range x.ArrayValue.GetValues() {
			out = append(out, anyValue(item))
		}
		return out
	case *commonpb.AnyValue_KvlistValue:
		out := map[string]any{}
		for _, kv := range x.KvlistValue.GetValues() {
			out[kv.GetKey()] = anyValue(kv.GetValue())
		}
		return out
	}
	return nil
}

func (c contentStrings) addAttrs(kvs []*commonpb.KeyValue) {
	for _, kv := range kvs {
		if recordedContentKeys[kv.GetKey()] {
			c.add(anyValue(kv.GetValue()), "")
		}
	}
}

// scenarioContent is every content string a recorded scenario's log
// records and spans carry, after edit. A string that is exactly the name
// of an agent, a tool or an MCP server of the scenario is left out: Google
// ADK lists the agents a transfer can name in its tool definition, Claude
// Code's Agent and ToolSearch tools take such a name as their input, and
// the same names are metadata of their spans and records.
func scenarioContent(t *testing.T, dir string, edit func(*collogs.ExportLogsServiceRequest)) contentStrings {
	t.Helper()
	c := contentStrings{}
	names := map[string]bool{}
	for _, r := range recordedRequests(t, dir) {
		switch r.path {
		case "/v1/logs":
			req := &collogs.ExportLogsServiceRequest{}
			decodeRecorded(t, r, req)
			edit(req)
			for _, rec := range recordsOf([]*collogs.ExportLogsServiceRequest{req}) {
				a := newOTLPAttrs(rec.GetAttributes())
				server, _, _ := mcpToolNames(a)
				names[a.text("agent.name")], names[server] = true, true
				c.addAttrs(rec.GetAttributes())
			}
		case "/v1/traces":
			req := &coltrace.ExportTraceServiceRequest{}
			decodeRecorded(t, r, req)
			for _, rs := range req.GetResourceSpans() {
				for _, ss := range rs.GetScopeSpans() {
					for _, sp := range ss.GetSpans() {
						a := newOTLPAttrs(sp.GetAttributes())
						names[a.text("gen_ai.agent.name")], names[a.text("gen_ai.tool.name")] = true, true
						c.addAttrs(sp.GetAttributes())
						c.add(sp.GetStatus().GetMessage(), "")
						for _, ev := range sp.GetEvents() {
							c.addAttrs(ev.GetAttributes())
						}
					}
				}
			}
		}
	}
	for name := range names {
		delete(c, name)
	}
	return c
}

// failClaudeCodeTool gives a request's first Claude Code tool result an
// error text, which no recording of 2.1.316 holds.
func failClaudeCodeTool(req *collogs.ExportLogsServiceRequest) {
	for _, rec := range recordsOf([]*collogs.ExportLogsServiceRequest{req}) {
		if newOTLPAttrs(rec.GetAttributes()).text("event.name") == ccToolResult {
			setAttr(rec, "success", strVal("false"))
			setAttr(rec, "error", strVal("stderr: secret-token in the tool's error"))
			return
		}
	}
}

// texts is every string of a JSON document, the documents its strings
// hold included, one per line.
func texts(t *testing.T, doc []byte) string {
	t.Helper()
	var v any
	if err := json.Unmarshal(doc, &v); err != nil {
		t.Fatal(err)
	}
	var out strings.Builder
	var walk func(any)
	walk = func(v any) {
		switch x := v.(type) {
		case string:
			out.WriteString(x + "\n")
			var inner any
			if json.Unmarshal([]byte(x), &inner) == nil {
				if _, isStr := inner.(string); !isStr {
					walk(inner)
				}
			}
		case map[string]any:
			for _, item := range x {
				walk(item)
			}
		case []any:
			for _, item := range x {
				walk(item)
			}
		}
	}
	walk(v)
	return out.String()
}

// found counts the content strings each of the places holds.
func (c contentStrings) found(places map[string]string) map[string][]string {
	out := map[string][]string{}
	for place, text := range places {
		for s := range c {
			if strings.Contains(text, s) {
				out[place] = append(out[place], s)
			}
		}
	}
	return out
}

// ceilingRun sends a scenario whose resources declare capture and returns
// what it left, and the texts of every place content could be in.
func ceilingRun(t *testing.T, dir string, declarations []*commonpb.AnyValue, opts ...RouterOption) (exported, [][]byte, map[string]string) {
	t.Helper()
	stager := &fakeStager{}
	router := scenarioRouter(t, stager, dir, opts...)
	out := exportScenario(t, router, stager, dir, declarations, failClaudeCodeTool)
	events := append(slices.Clone(out.published), assembledEvents(t, out.batches)...)
	places := map[string]string{"log": out.log}
	for _, ev := range events {
		places["event"] += texts(t, ev)
	}
	for _, b := range out.batches {
		places["staged"] += texts(t, mustMarshal(t, b))
	}
	for _, r := range out.responses {
		places["response"] += string(r.body) + "\n" + r.message
	}
	return out, events, places
}

// On a server that keeps no OTLP content, a source that declares capture
// has none of the content it sent in any event, staged record, answer or
// log line, for every source the router maps, on every recording of it:
// it maps byte for byte as if it had declared nothing. Its sessions start
// with capture off, and the exporter and the log are told how many
// records asked. On a server that honours the declaration the same
// recordings do leave content, so the search finds what it looks for.
func TestContentOffKeepsNoContentOfAnySource(t *testing.T) {
	sources := newTestRouter(&fakeStager{}).Sources()
	for name := range ceilingCases {
		if !slices.Contains(sources, name) {
			t.Errorf("the case %q names no source of the router", name)
		}
	}
	declared := []*commonpb.AnyValue{strVal("true")}
	for _, source := range sources {
		recordings, ok := ceilingCases[source]
		if !ok {
			t.Errorf("the router maps %q, which has no case in ceilingCases", source)
			continue
		}
		t.Run(source, func(t *testing.T) {
			var dirs []string
			for _, recording := range recordings {
				ents, err := os.ReadDir(filepath.Join(genaiFixtureRoot, recording))
				if err != nil {
					t.Fatal(err)
				}
				for _, e := range ents {
					dirs = append(dirs, filepath.Join(genaiFixtureRoot, recording, e.Name()))
				}
			}
			searched, control, starts := 0, map[string]int{}, 0
			for _, dir := range dirs {
				name := filepath.Base(filepath.Dir(dir)) + "/" + filepath.Base(dir)
				content := scenarioContent(t, dir, failClaudeCodeTool)
				searched += len(content)

				out, events, places := ceilingRun(t, dir, declared, WithContentOff())
				for place, leaked := range content.found(places) {
					t.Errorf("%s: %d content strings in %s, one is %q", name, len(leaked), place, leaked[0])
				}
				for _, body := range events {
					var ev map[string]any
					if err := json.Unmarshal(body, &ev); err != nil {
						t.Fatal(err)
					}
					if ev["has_content"] != false || ev["content"] != nil || ev["incoming_message"] != nil || ev["outgoing_message"] != nil {
						t.Errorf("%s: a %v carries content", name, ev["event_type"])
					}
					if ev["event_type"] == "session_start" {
						starts++
						if ev["capture_prompts"] != false {
							t.Errorf("%s: a session starts with capture_prompts=%v", name, ev["capture_prompts"])
						}
					}
				}
				for _, b := range out.batches {
					if bytes.Contains(b.Resource, []byte(otlpAttrCapturePrompts)) {
						t.Errorf("%s: the stored identity resource names the declaration: %s", name, b.Resource)
					}
					for _, rec := range b.Records {
						if rec.Capture || rec.Content != nil {
							t.Errorf("%s: a record is staged with capture %v, content %s", name, rec.Capture, rec.Content)
						}
					}
				}

				undeclared, _, _ := ceilingRun(t, dir, nil)
				if digestOf(out.published) != digestOf(undeclared.published) ||
					!bytes.Equal(mustMarshal(t, out.batches), mustMarshal(t, undeclared.batches)) {
					t.Errorf("%s maps differently from an export that declares nothing", name)
				}
				for i, r := range out.responses {
					record := "log records"
					if r.path == "/v1/traces" {
						record = "spans"
					}
					if r.records == 1 {
						record = strings.TrimSuffix(record, "s")
					}
					want := joinOTLPMessages(undeclared.responses[i].message,
						fmt.Sprintf("content not stored: content capture is off on this server (%d %s asked for it)", r.records, record))
					if r.message != want || r.rejected != undeclared.responses[i].rejected {
						t.Errorf("%s: answered %d %q, want %d %q", name, r.rejected, r.message, undeclared.responses[i].rejected, want)
					}
					if !strings.Contains(out.log, fmt.Sprintf("content_withheld=%d\n", r.records)) {
						t.Errorf("%s: no export line counts %d records in content_withheld:\n%s", name, r.records, out.log)
					}
				}

				_, _, open := ceilingRun(t, dir, declared)
				for place, kept := range content.found(open) {
					control[place] += len(kept)
				}
			}
			if starts == 0 {
				t.Error("no session_start was checked")
			}
			if control["event"] == 0 || (source != sourceClaudeCode && control["staged"] == 0) {
				t.Errorf("a server that honours the declaration keeps %v of %d content strings: the search is not looking", control, searched)
			}
			if control["log"] != 0 || control["response"] != 0 {
				t.Errorf("content in a log line or an answer with capture on: %v", control)
			}
		})
	}
}

// However the declaration is sent, a server that keeps no OTLP content
// removes it whole: a second copy of the key does not turn capture on. The
// records counted are those of resources whose declaration would have
// counted, read as the dialects read it: the first value of the key, a
// boolean or the word in any case.
func TestContentOffRemovesEveryFormOfTheDeclaration(t *testing.T) {
	boolean := func(b bool) *commonpb.AnyValue {
		return &commonpb.AnyValue{Value: &commonpb.AnyValue_BoolValue{BoolValue: b}}
	}
	for name, tc := range map[string]struct {
		values []*commonpb.AnyValue
		counts bool
	}{
		"string":        {[]*commonpb.AnyValue{strVal("true")}, true},
		"boolean":       {[]*commonpb.AnyValue{boolean(true)}, true},
		"upper case":    {[]*commonpb.AnyValue{strVal("TRUE")}, true},
		"spaces":        {[]*commonpb.AnyValue{strVal(" True ")}, true},
		"twice":         {[]*commonpb.AnyValue{strVal("true"), boolean(true)}, true},
		"true, false":   {[]*commonpb.AnyValue{strVal("true"), strVal("false")}, true},
		"false, true":   {[]*commonpb.AnyValue{strVal("false"), strVal("true")}, false},
		"empty, true":   {[]*commonpb.AnyValue{nil, strVal("true")}, false},
		"false":         {[]*commonpb.AnyValue{boolean(false)}, false},
		"not a boolean": {[]*commonpb.AnyValue{strVal("1")}, false},
	} {
		for _, scenario := range []string{"claude-code-2.1.316/mcp-json", "pydantic-ai-2.64.0/tool-protobuf"} {
			dir := filepath.Join(genaiFixtureRoot, scenario)
			out, _, _ := ceilingRun(t, dir, tc.values, WithContentOff())
			undeclared, _, _ := ceilingRun(t, dir, nil)
			if digestOf(out.published) != digestOf(undeclared.published) ||
				!bytes.Equal(mustMarshal(t, out.batches), mustMarshal(t, undeclared.batches)) {
				t.Errorf("%s, %s: maps differently from an export that declares nothing", scenario, name)
			}
			for _, r := range out.responses {
				if strings.Contains(r.message, "content not stored") != tc.counts {
					t.Errorf("%s, %s: answered %q, want a warning %v", scenario, name, r.message, tc.counts)
				}
			}
		}
	}
}

// Only the resources that declared capture are counted, one record in the
// singular, and a source the router does not map is counted with the
// rest: its exporter asked too.
func TestContentWithheldCountsTheDeclaringResources(t *testing.T) {
	span := func(id byte) *tracepb.Span { return genaiSpan(traceID(1), spanIDb(id), "chat", "") }
	resource := func(scope string, declares bool, spans ...*tracepb.Span) *tracepb.ResourceSpans {
		rs := &tracepb.ResourceSpans{ScopeSpans: []*tracepb.ScopeSpans{{
			Scope: &commonpb.InstrumentationScope{Name: scope}, Spans: spans,
		}}}
		if declares {
			rs.Resource = resourceWith(otlpAttrCapturePrompts, "true")
		}
		return rs
	}
	d, _ := newTestDialect(newFakeStore())
	router := NewOTLPRouter(d, &fakeStager{}, WithContentOff())
	for _, tc := range []struct {
		resources []*tracepb.ResourceSpans
		withheld  int64
		message   string
	}{
		{[]*tracepb.ResourceSpans{resource("pydantic-ai", false, span(1), span(2))}, 0, ""},
		{[]*tracepb.ResourceSpans{resource("pydantic-ai", true, span(1)), resource("pydantic-ai", false, span(2))}, 1,
			"content not stored: content capture is off on this server (1 span asked for it)"},
		{[]*tracepb.ResourceSpans{resource("pydantic-ai", true, span(1), span(2)), resource("acme", true, span(3))}, 3,
			`1 span not used: scope "acme" is not mapped (1); content not stored: content capture is off on this server (3 spans asked for it)`},
		{[]*tracepb.ResourceSpans{resource("pydantic-ai", true)}, 0, ""},
	} {
		m := router.MapTraces(routerCtx(), &coltrace.ExportTraceServiceRequest{ResourceSpans: tc.resources})
		if m.ContentWithheld != tc.withheld || m.Message != tc.message {
			t.Errorf("withheld %d %q, want %d %q", m.ContentWithheld, m.Message, tc.withheld, tc.message)
		}
	}
}

// The warning goes out as OTLP defines one: partial_success with a
// message and no rejected records, in the request's encoding, and joined
// with the reasons when records were rejected too, the staging store's
// included.
func TestContentWithheldWarningInTheResponse(t *testing.T) {
	const warning = "content not stored: content capture is off on this server"
	var req coltrace.ExportTraceServiceRequest
	decodeRecorded(t, recordedRequest{file: "001-traces.json", body: genaiTraceBody(t), enc: otlpEncodingJSON}, &req)
	for _, rs := range req.GetResourceSpans() {
		rs.Resource.Attributes = withCapture(rs.Resource.Attributes)
	}
	asJSON := []byte(protojsonWithHexIDs(t, genaiTraceBody(t)))
	asProtobuf, err := proto.Marshal(&req)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		media    string
		body     []byte
		overCap  int
		rejected int64
	}{
		{otlpMediaJSON, asJSON, 0, 0},
		{otlpMediaProtobuf, asProtobuf, 0, 0},
		{otlpMediaJSON, asJSON, 2, 2},
		{otlpMediaProtobuf, asProtobuf, 2, 2},
	} {
		d, _ := newTestDialect(newFakeStore())
		router := NewOTLPRouter(d, &fakeStager{overCap: tc.overCap}, WithContentOff())
		h := OTLPTracesHandler(tokenValidator{}, &recordingPublisher{}, &fakeAttacher{}, router, nil)
		w := postOTLP(h, tc.media, false, append([]byte(nil), tc.body...))
		resp := &coltrace.ExportTraceServiceResponse{}
		if tc.media == otlpMediaJSON {
			err = protojson.Unmarshal(w.Body.Bytes(), resp)
		} else {
			err = proto.Unmarshal(w.Body.Bytes(), resp)
		}
		if err != nil || w.Code != 200 {
			t.Fatalf("%s: %d %v %s", tc.media, w.Code, err, w.Body)
		}
		ps := resp.GetPartialSuccess()
		if ps.GetRejectedSpans() != tc.rejected || !strings.HasPrefix(ps.GetErrorMessage(), warning) {
			t.Errorf("%s: partial_success %v", tc.media, ps)
		}
		if joined := strings.HasSuffix(ps.GetErrorMessage(), "asked for it); 2 spans not used: trace exceeds 10000 spans (2)"); joined != (tc.overCap > 0) {
			t.Errorf("%s: message %q", tc.media, ps.GetErrorMessage())
		}
	}
}

// protojsonWithHexIDs is an OTLP JSON trace export with capture declared
// on each resource, its hex ids as the exporter sent them.
func protojsonWithHexIDs(t *testing.T, body []byte) string {
	t.Helper()
	var doc map[string]any
	if err := json.Unmarshal(body, &doc); err != nil {
		t.Fatal(err)
	}
	for _, rs := range doc["resourceSpans"].([]any) {
		res := rs.(map[string]any)["resource"].(map[string]any)
		res["attributes"] = append(res["attributes"].([]any), map[string]any{
			"key": otlpAttrCapturePrompts, "value": map[string]any{"stringValue": "true"},
		})
	}
	return string(mustMarshal(t, doc))
}

// A server that honours the declaration removes nothing and warns of
// nothing.
func TestContentDeclaredIsTheDefault(t *testing.T) {
	router := newTestRouter(&fakeStager{})
	res := resourceWith(otlpAttrCapturePrompts, "true")
	m := router.MapTraces(routerCtx(), &coltrace.ExportTraceServiceRequest{ResourceSpans: []*tracepb.ResourceSpans{{
		Resource: res,
		ScopeSpans: []*tracepb.ScopeSpans{{
			Scope: &commonpb.InstrumentationScope{Name: "pydantic-ai"},
			Spans: []*tracepb.Span{genaiSpan(traceID(1), spanIDb(1), "chat", "")},
		}},
	}}})
	if m.ContentWithheld != 0 || m.Message != "" || !newOTLPAttrs(res.GetAttributes()).declaresCapture() {
		t.Errorf("withheld %d %q, resource %v", m.ContentWithheld, m.Message, res.GetAttributes())
	}
}

// Tool, agent and server names are kept with capture off, so an event
// carries at most 256 bytes of one, cut between characters.
func TestClaudeCodeNamesAreBounded(t *testing.T) {
	long := strings.Repeat("ü", 200) // 400 bytes
	cut := strings.Repeat("ü", 128)
	mapped := func(record, tool, parameters string) map[string]any {
		reqs := ccLogRequests(t, "mcp-json")
		rec := recordNamed(t, reqs, ccToolResult)
		setAttr(rec, "event.name", strVal(record))
		setAttr(rec, "decision", strVal("reject"))
		setAttr(rec, "tool_name", strVal(tool))
		setAttr(rec, "tool_parameters", strVal(parameters))
		d, _ := newTestDialect(newFakeStore())
		m := d.MapLogs(context.Background(), exportOf(t, rec))
		if len(m.Events) != 2 {
			t.Fatalf("%s: %d events, %q", record, len(m.Events), m.Message)
		}
		var p map[string]any
		if err := json.Unmarshal(m.Events[1].Payload, &p); err != nil {
			t.Fatal(err)
		}
		return p
	}
	mcp := string(mustMarshal(t, map[string]string{"mcp_server_name": long, "mcp_tool_name": long}))
	if p := mapped(ccToolResult, long, ""); p["tool_name"] != cut {
		t.Errorf("tool_name %v", p["tool_name"])
	}
	if p := mapped(ccToolResult, "mcp_tool", mcp); p["tool_name"] != cut || p["server_name"] != cut {
		t.Errorf("MCP names %v %v", p["tool_name"], p["server_name"])
	}
	if data := mapped(ccToolDecision, long, "")["signal_data"].(map[string]any); data["tool_name"] != cut {
		t.Errorf("denied tool %v", data)
	}
	if data := mapped(ccToolDecision, "mcp_tool", mcp)["signal_data"].(map[string]any); data["tool_name"] != cut || data["mcp_server"] != cut {
		t.Errorf("denied MCP tool %v", data)
	}

	// A sub-agent's name, from either attribute that gives it: its events
	// are kept, under one role. A cut that ends on a space is trimmed, as
	// the agent id's derivation trims it.
	spaced := strings.Repeat("a", 255) + " b"
	for _, tc := range []struct{ key, prefix, name, role string }{
		{"agent.name", "", long, cut},
		{"agent.name", "", spaced, strings.Repeat("a", 255)},
		{"query_source", "agent:builtin:", long, cut},
		{"query_source", "agent:builtin:", spaced, strings.Repeat("a", 255)},
	} {
		plain, _ := newTestDialect(newFakeStore())
		want, wantRejected, _ := mapAll(t, plain, ccLogRequests(t, "subagent-json"))
		reqs := ccLogRequests(t, "subagent-json")
		for _, r := range recordsOf(reqs) {
			a := newOTLPAttrs(r.GetAttributes())
			if a.text("agent_id") == "" || a.text("agent.name") == "" {
				continue
			}
			setAttr(r, "agent.name", strVal(""))
			setAttr(r, tc.key, strVal(tc.prefix+tc.name))
		}
		d, _ := newTestDialect(newFakeStore())
		events, rejected, messages := mapAll(t, d, reqs)
		if !slices.Equal(eventTypes(events), eventTypes(want)) || rejected != wantRejected {
			t.Errorf("%s: events %v, %d rejected %q; want %v, %d",
				tc.key, eventTypes(events), rejected, messages, eventTypes(want), wantRejected)
		}
		base := ccFixtureUser + "@unknown"
		wantID := identity.AgentID("coding", ccFixtureUser, "unknown", "claude_code", base, tc.role)
		children := 0
		for _, e := range events {
			if e.P["parent_session_id"] == nil {
				continue
			}
			children++
			if e.P["agent_role"] != tc.role || e.P["agent_name"] != base+"/"+tc.role || e.P["agent_id"] != wantID {
				t.Errorf("%s: child %s role %v, name %v, id %v", tc.key, e.Type, e.P["agent_role"], e.P["agent_name"], e.P["agent_id"])
			}
			if cached, _ := d.cache.get(e.P["session_id"].(string)); cached.role != tc.role {
				t.Errorf("%s: cached role %q", tc.key, cached.role)
			}
			if meta, ok := e.P["provider_metadata"].(map[string]any); ok {
				if qs, _ := meta["query_source"].(string); len(qs) > maxOTLPNameBytes {
					t.Errorf("%s: query_source of %d bytes", tc.key, len(qs))
				}
			}
		}
		if children == 0 {
			t.Errorf("%s: no sub-agent events", tc.key)
		}
	}
}
