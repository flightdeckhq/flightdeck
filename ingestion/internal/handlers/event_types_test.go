package handlers

import (
	"context"
	"encoding/json"
	"fmt"
	"go/ast"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/auth"
)

// goTypeOf builds the Go type that expr, an expression of the worker's
// package, names. A type it does not know is an error, so a field added to
// the worker with a new kind of type fails the test until it is added here.
func goTypeOf(specs map[string]ast.Expr, expr ast.Expr) (reflect.Type, error) {
	switch e := expr.(type) {
	case *ast.StarExpr:
		elem, err := goTypeOf(specs, e.X)
		if err != nil {
			return nil, err
		}
		return reflect.PointerTo(elem), nil
	case *ast.ArrayType:
		elem, err := goTypeOf(specs, e.Elt)
		if err != nil {
			return nil, err
		}
		if e.Len != nil {
			return nil, fmt.Errorf("a fixed-size array")
		}
		return reflect.SliceOf(elem), nil
	case *ast.MapType:
		key, err := goTypeOf(specs, e.Key)
		if err != nil {
			return nil, err
		}
		elem, err := goTypeOf(specs, e.Value)
		if err != nil {
			return nil, err
		}
		return reflect.MapOf(key, elem), nil
	case *ast.InterfaceType:
		if len(e.Methods.List) != 0 {
			return nil, fmt.Errorf("an interface with methods")
		}
		return reflect.TypeFor[any](), nil
	case *ast.SelectorExpr:
		if exprString(e) == "json.RawMessage" {
			return reflect.TypeFor[json.RawMessage](), nil
		}
		return nil, fmt.Errorf("unknown type %s", exprString(e))
	case *ast.StructType:
		var fields []reflect.StructField
		for _, f := range e.Fields.List {
			if len(f.Names) != 1 || f.Tag == nil {
				return nil, fmt.Errorf("a field without one name and a tag")
			}
			t, err := goTypeOf(specs, f.Type)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", f.Names[0].Name, err)
			}
			tag, err := strconv.Unquote(f.Tag.Value)
			if err != nil {
				return nil, err
			}
			fields = append(fields, reflect.StructField{Name: f.Names[0].Name, Type: t, Tag: reflect.StructTag(tag)})
		}
		return reflect.StructOf(fields), nil
	case *ast.Ident:
		if spec, declared := specs[e.Name]; declared {
			return goTypeOf(specs, spec)
		}
		for _, t := range []reflect.Type{
			reflect.TypeFor[string](), reflect.TypeFor[bool](), reflect.TypeFor[int](),
			reflect.TypeFor[int64](), reflect.TypeFor[uint64](), reflect.TypeFor[float64](),
		} {
			if t.Name() == e.Name {
				return t, nil
			}
		}
		if e.Name == "any" {
			return reflect.TypeFor[any](), nil
		}
		return nil, fmt.Errorf("unknown type %s", e.Name)
	}
	return nil, fmt.Errorf("unsupported type expression %T", expr)
}

// workerEventType is the worker's EventPayload, built from its source.
func workerEventType(t *testing.T) reflect.Type {
	t.Helper()
	specs := map[string]ast.Expr{}
	for _, file := range workerFiles(t) {
		ast.Inspect(file, func(n ast.Node) bool {
			if spec, ok := n.(*ast.TypeSpec); ok {
				specs[spec.Name.Name] = spec.Type
			}
			// goTypeOf copies fields, not methods, so a type that decodes
			// itself would be modelled wrongly.
			if fn, ok := n.(*ast.FuncDecl); ok && fn.Recv != nil &&
				(fn.Name.Name == "UnmarshalJSON" || fn.Name.Name == "UnmarshalText") {
				t.Fatalf("a type of the worker has its own %s, which this test cannot model", fn.Name.Name)
			}
			return true
		})
	}
	typ, err := goTypeOf(specs, specs["EventPayload"])
	if err != nil {
		t.Fatalf("the worker's EventPayload: %v", err)
	}
	return typ
}

// jsonProbes are values of every JSON type, with the spellings and the
// contents a typed Go value tells apart.
var jsonProbes = []string{
	`null`, `"x"`, `"5"`, `true`,
	`5`, `-5`, `5.0`, `5.5`, `5e0`, `99999999999999999999`,
	`{}`, `{"k":null}`, `{"k":"x"}`, `{"k":5}`, `{"k":5.0}`, `{"k":true}`, `{"k":{}}`, `{"k":[1]}`,
	`[]`, `[null]`, `["x"]`, `[5]`, `[true]`, `[{}]`, `[[]]`,
}

type typedField struct {
	path string
	typ  reflect.Type
}

// typedFields lists the fields of the struct t, and those of the structs
// its fields hold, by dotted JSON path.
func typedFields(t reflect.Type, prefix string) []typedField {
	var out []typedField
	for i := range t.NumField() {
		name := jsonFieldName(t.Field(i))
		if name == "-" {
			continue
		}
		typ := t.Field(i).Type
		out = append(out, typedField{prefix + name, typ})
		if typ.Kind() == reflect.Pointer {
			typ = typ.Elem()
		}
		if typ.Kind() == reflect.Struct {
			out = append(out, typedFields(typ, prefix+name+".")...)
		}
	}
	return out
}

type acceptingToken struct{}

func (acceptingToken) Validate(context.Context, string) (auth.ValidationResult, error) {
	return auth.ValidationResult{Valid: true}, nil
}

type countingPublisher struct {
	published int
	last      []byte
}

func (p *countingPublisher) Publish(_ string, body []byte) (uint64, error) {
	p.published++
	p.last = body
	return 1, nil
}

type noDirectives struct{}

func (noDirectives) LookupPending(context.Context, []string) (*DirectiveResponse, error) {
	return nil, nil
}

func (noDirectives) LookupPendingForRun(context.Context, string) (*DirectiveResponse, error) {
	return nil, nil
}

// eventWith is a valid post_call whose field at path (one or two names)
// holds the JSON literal value.
func eventWith(t *testing.T, path, value string) []byte {
	t.Helper()
	event := map[string]any{
		"session_id":  "22222222-2222-4222-8222-222222222222",
		"agent_id":    "11111111-1111-4111-8111-111111111111",
		"agent_type":  "production",
		"client_type": "flightdeck_sensor",
		"event_type":  "post_call",
	}
	outer, inner, nested := strings.Cut(path, ".")
	event[outer] = json.RawMessage(value)
	if nested {
		event[outer] = map[string]any{inner: json.RawMessage(value)}
	}
	body, err := json.Marshal(event)
	if err != nil {
		t.Fatal(err)
	}
	return body
}

func postTo(handler http.HandlerFunc, body []byte) (int, string) {
	r := httptest.NewRequest(http.MethodPost, "/", strings.NewReader(string(body)))
	r.Header.Set("Authorization", "Bearer t")
	w := httptest.NewRecorder()
	handler(w, r)
	return w.Code, w.Body.String()
}

// For every field of the worker's event and every probe: the type check
// refuses the value exactly when the worker's own type cannot decode it,
// names the field, and both endpoints answer 400 and publish nothing. The
// worker's types come from its source, so a field added there is probed
// here without a change, and fails until ingestion has it.
func TestFieldTypes_RefuseWhatTheWorkerCannotDecode(t *testing.T) {
	worker := workerEventType(t)
	fields := typedFields(worker, "")
	for _, f := range fields {
		refused := 0
		for _, probe := range jsonProbes {
			body := eventWith(t, f.path, probe)
			decodes := json.Unmarshal(body, reflect.New(worker).Interface()) == nil
			msg := checkFieldTypes(body)
			if decodes {
				if msg != "" {
					t.Errorf("%s = %s: refused with %q, and the worker decodes it", f.path, probe, msg)
				}
				continue
			}
			refused++
			if !strings.HasPrefix(msg, f.path+" must be ") {
				t.Errorf("%s = %s: the worker cannot decode it; ingestion says %q", f.path, probe, msg)
			}
			pub := &countingPublisher{}
			for endpoint, handler := range map[string]http.HandlerFunc{
				"/v1/events":    EventsHandler(acceptingToken{}, pub, noDirectives{}, nil, nil),
				"/v1/heartbeat": HeartbeatHandler(acceptingToken{}, pub, noDirectives{}),
			} {
				if endpoint == "/v1/heartbeat" && !survivesReencoding(t, worker, body) {
					continue
				}
				code, resp := postTo(handler, body)
				if code != http.StatusBadRequest || !strings.Contains(resp, f.path) {
					t.Errorf("%s: %s = %s: %d %s, want a 400 naming the field", endpoint, f.path, probe, code, resp)
				}
			}
			if pub.published != 0 {
				t.Errorf("%s = %s: published", f.path, probe)
			}
		}
		if takesAnyJSON := f.typ == reflect.TypeFor[json.RawMessage](); (refused == 0) != takesAnyJSON {
			t.Errorf("%s (%s): %d probes refused", f.path, f.typ, refused)
		}
	}
	if len(fields) < len(eventFieldNames) {
		t.Fatalf("probed %d fields of the worker's event, want at least %d", len(fields), len(eventFieldNames))
	}
}

// survivesReencoding reports whether body is still one the worker cannot
// decode once a heartbeat is encoded again, which writes 5.0 as 5, sets
// event_type, and so mends the value.
func survivesReencoding(t *testing.T, worker reflect.Type, body []byte) bool {
	t.Helper()
	var decoded map[string]any
	if err := json.Unmarshal(body, &decoded); err != nil {
		t.Fatal(err)
	}
	decoded["event_type"] = "heartbeat"
	again, err := json.Marshal(decoded)
	if err != nil {
		t.Fatal(err)
	}
	return json.Unmarshal(again, reflect.New(worker).Interface()) != nil
}

// A heartbeat is checked as it is published, encoded again: a whole number
// with a fraction or an exponent passes and reaches the worker as an
// integer. The events endpoint publishes what was sent, so it refuses it.
func TestFieldTypes_HeartbeatWritesAWholeNumberAsAnInteger(t *testing.T) {
	for _, value := range []string{"5.0", "5e0"} {
		body := eventWith(t, "latency_ms", value)
		pub := &countingPublisher{}
		if code, resp := postTo(EventsHandler(acceptingToken{}, pub, noDirectives{}, nil, nil), body); code != http.StatusBadRequest {
			t.Errorf("/v1/events: latency_ms %s: %d %s, want 400", value, code, resp)
		}
		if code, resp := postTo(HeartbeatHandler(acceptingToken{}, pub, noDirectives{}), body); code != http.StatusOK {
			t.Errorf("/v1/heartbeat: latency_ms %s: %d %s, want 200", value, code, resp)
		}
		if pub.published != 1 || !strings.Contains(string(pub.last), `"latency_ms":5,`) {
			t.Errorf("latency_ms %s: published %d, last %s", value, pub.published, pub.last)
		}
	}
}

// A null in an optional field is accepted, except in the fields listed
// here, which ARCHITECTURE.md names: their event types check them whenever
// the key is there.
func TestEventsHandler_NullInAnOptionalField(t *testing.T) {
	refusing := map[string][]string{
		"session_start":     nil,
		"session_end":       {"close_reason"},
		"session_signal":    nil,
		"tool_call":         nil,
		"mcp_tool_call":     nil,
		"mcp_resource_read": nil,
		"directive_result":  nil,
		"pre_call":          {"estimated_via", "policy_decision_pre"},
		"post_call":         {"estimated_via", "policy_decision_post", "provider_metadata"},
		"embeddings":        {"estimated_via", "output_dimensions", "policy_decision_post", "provider_metadata"},
		"llm_error":         {"retry_attempt", "terminal"},
	}
	required := []string{"session_id", "event_type", "agent_id", "agent_type", "client_type", "sensor_version", "signal"}
	for eventType, want := range refusing {
		event := map[string]any{
			"session_id":     "22222222-2222-4222-8222-222222222222",
			"agent_id":       "11111111-1111-4111-8111-111111111111",
			"agent_type":     "production",
			"client_type":    "flightdeck_sensor",
			"event_type":     eventType,
			"sensor_version": "1",
			"signal":         "turn_ended",
		}
		var got []string
		for _, field := range eventFieldNames {
			if slices.Contains(required, field) {
				continue
			}
			event[field] = nil
			body, err := json.Marshal(event)
			if err != nil {
				t.Fatal(err)
			}
			delete(event, field)
			pub := &countingPublisher{}
			code, resp := postTo(EventsHandler(acceptingToken{}, pub, noDirectives{}, nil, nil), body)
			switch {
			case code == http.StatusBadRequest && strings.Contains(resp, field) && pub.published == 0:
				got = append(got, field)
			case code != http.StatusOK || pub.published != 1:
				t.Errorf("%s: %s null: %d %s, published %d", eventType, field, code, resp, pub.published)
			}
		}
		slices.Sort(got)
		if !slices.Equal(got, want) {
			t.Errorf("%s refuses null in %v, want %v", eventType, got, want)
		}
	}
}

// The messages a client reads, and what a field name's spelling or its
// repetition changes.
func TestCheckFieldTypes_Messages(t *testing.T) {
	for body, want := range map[string]string{
		`{"originating_event_id":5}`:                              "originating_event_id must be a string",
		`{"latency_ms":5.0}`:                                      "latency_ms must be a 64-bit integer without a fraction or an exponent",
		`{"has_content":"yes"}`:                                   "has_content must be a boolean",
		`{"cost_reported":"1"}`:                                   "cost_reported must be a number",
		`{"context":["a"]}`:                                       "context must be an object",
		`{"item_names":[1]}`:                                      "item_names must be a list, each entry a string",
		`{"interceptor_versions":{"openai":2}}`:                   "interceptor_versions must be an object, each value a string",
		`{"incoming_message":"hi"}`:                               "incoming_message must be an object",
		`{"incoming_message":{"captured_at":5}}`:                  "incoming_message.captured_at must be a string",
		`{"model":5,"model":"m"}`:                                 "model must be a string",
		`{"Model":5}`:                                             "model must be a string",
		`{"unknown_field":5}`:                                     "",
		`{"model":null,"tokens_input":null,"context":null}`:       "",
		`{"context":{"mcp_servers":["docs",{"name":"fs"},5]}}`:    "",
		`{"error":"text","content":[1],"protocol_version":20251}`: "",
	} {
		if got := checkFieldTypes([]byte(body)); got != want {
			t.Errorf("%s: %q, want %q", body, got, want)
		}
	}
}

// An event the OTLP receiver builds meets the same check.
func TestFinishOTLPEvent_ChecksFieldTypes(t *testing.T) {
	event := map[string]any{
		"session_id":  "22222222-2222-4222-8222-222222222222",
		"agent_id":    "11111111-1111-4111-8111-111111111111",
		"agent_type":  "production",
		"client_type": "otlp",
		"event_type":  "post_call",
		"latency_ms":  12,
	}
	if _, msg := finishOTLPEvent(event, time.Now()); msg != "" {
		t.Fatalf("a valid event: %q", msg)
	}
	event["latency_ms"] = 12.5
	if _, msg := finishOTLPEvent(event, time.Now()); !strings.HasPrefix(msg, "latency_ms must be ") {
		t.Errorf("latency_ms 12.5: %q, want it refused by name", msg)
	}
}
