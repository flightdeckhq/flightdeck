package genai

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/otlpstage"
	commonpb "go.opentelemetry.io/proto/slim/otlp/common/v1"
	logspb "go.opentelemetry.io/proto/slim/otlp/logs/v1"
)

type credentialVectors struct {
	Secrets []string `json:"secrets"`
	Cases   []struct {
		ID     string          `json:"id"`
		Sent   json.RawMessage `json:"sent"`
		Stored json.RawMessage `json:"stored"`
	} `json:"cases"`
}

func loadCredentialVectors(t *testing.T) credentialVectors {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "tool_credentials_vectors.json"))
	if err != nil {
		t.Fatal(err)
	}
	var out credentialVectors
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatal(err)
	}
	if len(out.Cases) == 0 {
		t.Fatal("no cases")
	}
	return out
}

// holdsOne is the first of secrets that text holds.
func holdsOne(text string, secrets []string) string {
	for _, s := range secrets {
		if strings.Contains(text, s) {
			return s
		}
	}
	return ""
}

func canonicalJSON(t *testing.T, raw []byte) string {
	t.Helper()
	var v any
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatalf("%s: %v", raw, err)
	}
	return asJSON(t, v)
}

// asValue is JSON as the array and map values an exporter can send in
// place of a text.
func asValue(v any) *commonpb.AnyValue {
	switch x := v.(type) {
	case string:
		return str(x)
	case bool:
		return &commonpb.AnyValue{Value: &commonpb.AnyValue_BoolValue{BoolValue: x}}
	case float64:
		return &commonpb.AnyValue{Value: &commonpb.AnyValue_IntValue{IntValue: int64(x)}}
	case []any:
		list := &commonpb.ArrayValue{}
		for _, item := range x {
			list.Values = append(list.Values, asValue(item))
		}
		return &commonpb.AnyValue{Value: &commonpb.AnyValue_ArrayValue{ArrayValue: list}}
	case map[string]any:
		list := &commonpb.KeyValueList{}
		for k, item := range x {
			if item != nil {
				list.Values = append(list.Values, &commonpb.KeyValue{Key: k, Value: asValue(item)})
			}
		}
		return &commonpb.AnyValue{Value: &commonpb.AnyValue_KvlistValue{KvlistValue: list}}
	}
	return &commonpb.AnyValue{}
}

func withoutNulls(v any) any {
	switch x := v.(type) {
	case []any:
		out := []any{}
		for _, item := range x {
			out = append(out, withoutNulls(item))
		}
		return out
	case map[string]any:
		out := map[string]any{}
		for k, item := range x {
			if item != nil {
				out[k] = withoutNulls(item)
			}
		}
		return out
	}
	return v
}

// A model call's tool definitions are stored as the sensor stores a
// request's tools, however the exporter wrote them: as JSON in a text, as
// array and map values, or as a list of JSON texts; on a span and on
// Google ADK's log record.
func TestToolDefinitionsAreStoredWithoutCredentials(t *testing.T) {
	vectors := loadCredentialVectors(t)
	for _, c := range vectors.Cases {
		var tools, stored any
		if json.Unmarshal(c.Sent, &tools) != nil || json.Unmarshal(c.Stored, &stored) != nil {
			t.Fatalf("%s: no JSON", c.ID)
		}
		forms := map[string]*commonpb.AnyValue{"a text": str(string(c.Sent)), "values": asValue(tools)}
		if list, isList := tools.([]any); isList {
			var texts []any
			for _, tool := range list {
				texts = append(texts, asJSON(t, tool))
			}
			forms["a list of texts"] = asValue(texts)
		}
		for form, value := range forms {
			attrs := []*commonpb.KeyValue{{Key: contentTools, Value: value}}
			f, sp := contentSpan(t, "pydantic-ai", opChat, "", attrs)
			for record, content := range map[string]json.RawMessage{
				"span": SpanContent(f, sp), "log record": LogContent(&logspb.LogRecord{Attributes: attrs}),
			} {
				if s := holdsOne(string(content), vectors.Secrets); s != "" {
					t.Errorf("%s, %s of a %s: %s is staged", c.ID, form, record, s)
				}
				got := decodeContent(t, content)[contentTools]
				if form == "a list of texts" {
					for i, item := range got.([]any) {
						if err := json.Unmarshal([]byte(item.(string)), &got.([]any)[i]); err != nil {
							t.Fatal(err)
						}
					}
				}
				want := asJSON(t, stored)
				if form == "values" {
					want = asJSON(t, withoutNulls(stored)) // OTLP has none
				}
				if asJSON(t, got) != want {
					t.Errorf("%s, %s of a %s:\n got %s\nwant %s", c.ID, form, record, asJSON(t, got), want)
				}
			}
		}
	}
}

// Tools a message lists are looked into too, and nothing else of it is.
func TestToolsListedInMessagesAreStoredWithoutCredentials(t *testing.T) {
	vectors := loadCredentialVectors(t)
	sent := string(vectors.Cases[0].Sent)
	stored := canonicalJSON(t, vectors.Cases[0].Stored)
	question := `{"parts":[{"content":"what is in \"headers\"?","headers":{"X":"stays"},"type":"text","url":"https://example.com/?q=1"}],"role":"user"}`
	messages := `[` + question + `,{"type":"additional_tools","tools":` + sent + `},{"role":"user","parts":[{"type":"system_input","added_tools":` + sent + `,"removed_tools":["look up"]}]}]`
	f, sp := contentSpan(t, "pydantic-ai", opChat, "", kvs(contentInput, messages))
	want := `[` + question + `,{"tools":` + stored + `,"type":"additional_tools"},{"parts":[{"added_tools":` + stored + `,"removed_tools":["look up"],"type":"system_input"}],"role":"user"}]`
	if got := asJSON(t, decodeContent(t, SpanContent(f, sp))[contentInput]); got != want {
		t.Errorf("messages:\n got %s\nwant %s", got, want)
	}
}

// Definitions that cannot be read, such as JSON an exporter's length limit
// cut, are not stored; the names of tools, and definitions without a
// credential, are stored byte for byte as before.
func TestToolDefinitionsThatCannotBeRead(t *testing.T) {
	cut := `[{"type":"mcp","server_url":"https://user:pw@mcp.example.com/mcp?api_key=k","authoriz`
	for name, tc := range map[string]struct {
		value *commonpb.AnyValue
		want  string
	}{
		"cut":           {str(cut), `"<redacted>"`},
		"one of a list": {asValue([]any{`{"name":"f"}`, cut}), `["{\"name\":\"f\"}","<redacted>"]`},
		"another form":  {str(`[McpTool(url='https://user:pw@mcp.example.com')]`), `"<redacted>"`},
		"names":         {asValue([]any{"get_weather", "docs.search"}), `["get_weather","docs.search"]`},
		"written loose": {asValue([]any{`{ "type": "function", "name": "f" }`}), `["{ \"type\": \"function\", \"name\": \"f\" }"]`},
	} {
		f, sp := contentSpan(t, "pydantic-ai", opChat, "", []*commonpb.KeyValue{{Key: contentTools, Value: tc.value}})
		if got := asJSON(t, decodeContent(t, SpanContent(f, sp))[contentTools]); got != canonicalJSON(t, []byte(tc.want)) {
			t.Errorf("%s: %s, want %s", name, got, tc.want)
		}
	}
}

// The credentials reach no event either.
func TestNoEventHoldsAToolsCredentials(t *testing.T) {
	vectors := loadCredentialVectors(t)
	for _, c := range vectors.Cases {
		f, sp := contentSpan(t, "pydantic-ai", opChat, "", kvs(contentTools, string(c.Sent), contentInput, `[{"role":"user","content":"hi"}]`))
		in := Input{Facts: []otlpstage.StagedFact{{Fact: f, Content: SpanContent(f, sp)}}}
		in.Trace.Capture = true
		evs := Resolve(in)
		calls := ofType(evs, "post_call")
		if len(calls) != 1 || asJSON(t, calls[0]["content"].(map[string]any)["tools"]) != canonicalJSON(t, c.Stored) {
			t.Errorf("%s: %s", c.ID, asJSON(t, calls))
		}
		for _, ev := range evs {
			if s := holdsOne(asJSON(t, ev.Payload), vectors.Secrets); s != "" {
				t.Errorf("%s: a %s holds %s", c.ID, ev.EventType, s)
			}
		}
	}
}
