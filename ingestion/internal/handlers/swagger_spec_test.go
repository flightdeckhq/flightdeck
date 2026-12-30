package handlers

import (
	"encoding/json"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/flightdeckhq/flightdeck/ingestion/docs"
)

// specOperation is the part of an OpenAPI operation these tests read.
type specOperation struct {
	Parameters []struct {
		Name        string `json:"name"`
		In          string `json:"in"`
		Description string `json:"description"`
	} `json:"parameters"`
	RequestBody *struct {
		Content map[string]json.RawMessage `json:"content"`
	} `json:"requestBody"`
	Description string `json:"description"`
	Responses   map[string]struct {
		Description string                     `json:"description"`
		Headers     map[string]json.RawMessage `json:"headers"`
	} `json:"responses"`
}

// loadSpecOperations returns the generated spec's operations keyed by
// "METHOD path".
func loadSpecOperations(t *testing.T) map[string]specOperation {
	t.Helper()
	var spec struct {
		Paths map[string]map[string]specOperation `json:"paths"`
	}
	if err := json.Unmarshal(docs.SwaggerJSON, &spec); err != nil {
		t.Fatalf("decode swagger.json: %v", err)
	}
	ops := make(map[string]specOperation)
	for path, methods := range spec.Paths {
		for method, op := range methods {
			ops[strings.ToUpper(method)+" "+path] = op
		}
	}
	return ops
}

// otlpAcceptsMediaType reports whether the OTLP receiver takes a body
// sent with this Content-Type.
func otlpAcceptsMediaType(mediaType string) bool {
	r := httptest.NewRequest(http.MethodPost, "/v1/logs", nil)
	r.Header.Set("Content-Type", mediaType)
	_, ok := otlpRequestEncoding(r)
	return ok
}

// The request content types the spec lists for each body-taking route
// are exactly the ones its handler accepts, so a client generated from
// the spec never sends a body the handler refuses, and a media type the
// receiver starts accepting without the docs listing it fails here. A
// new route with a request body must be added here.
func TestSwaggerRequestContentTypesMatchHandlers(t *testing.T) {
	otlp := make([]string, 0, len(otlpAcceptedMediaTypes))
	for _, m := range otlpAcceptedMediaTypes {
		otlp = append(otlp, m.name)
	}
	// The events and heartbeat handlers decode the body as JSON.
	jsonOnly := []string{"application/json"}
	want := map[string][]string{
		"POST /v1/logs":      otlp,
		"POST /v1/traces":    otlp,
		"POST /v1/metrics":   otlp,
		"POST /v1/events":    jsonOnly,
		"POST /v1/heartbeat": jsonOnly,
	}

	for _, mediaType := range otlp {
		if !otlpAcceptsMediaType(mediaType) {
			t.Fatalf("OTLP receiver refuses %q, which otlpAcceptedMediaTypes lists", mediaType)
		}
	}
	for _, mediaType := range []string{"text/plain", "application/xml", "application/octet-stream"} {
		if otlpAcceptsMediaType(mediaType) {
			t.Fatalf("OTLP receiver accepts %q, which otlpAcceptedMediaTypes does not list", mediaType)
		}
	}

	ops := loadSpecOperations(t)
	for key, op := range ops {
		if op.RequestBody == nil {
			continue
		}
		wantTypes, ok := want[key]
		if !ok {
			t.Errorf("%s has a request body but no expected content types; add it to this test", key)
			continue
		}
		got := make([]string, 0, len(op.RequestBody.Content))
		for mediaType := range op.RequestBody.Content {
			got = append(got, mediaType)
		}
		slices.Sort(got)
		sortedWant := slices.Sorted(slices.Values(wantTypes))
		if !slices.Equal(got, sortedWant) {
			t.Errorf("%s request content types = %v, want %v", key, got, sortedWant)
		}
	}
	for key := range want {
		if op, ok := ops[key]; !ok || op.RequestBody == nil {
			t.Errorf("%s is missing from the spec or has no request body", key)
		}
	}
}

// Each OTLP route documents every Content-Encoding the receiver
// accepts, so an encoding added to otlpAcceptedContentEncodings without
// the docs naming it fails here.
func TestSwaggerOTLPContentEncodingDocumented(t *testing.T) {
	accepted := make([]string, 0, len(otlpAcceptedContentEncodings))
	for _, e := range otlpAcceptedContentEncodings {
		accepted = append(accepted, e.name)
		r := httptest.NewRequest(http.MethodPost, "/v1/logs", nil)
		r.Header.Set("Content-Encoding", e.name)
		if gzipped, ok := otlpContentEncoding(r); !ok || gzipped != e.gzipped {
			t.Fatalf("Content-Encoding %q: gzipped=%v ok=%v, want gzipped=%v ok=true", e.name, gzipped, ok, e.gzipped)
		}
	}
	r := httptest.NewRequest(http.MethodPost, "/v1/logs", nil)
	r.Header.Set("Content-Encoding", "br")
	if _, ok := otlpContentEncoding(r); ok {
		t.Fatal("OTLP receiver accepts Content-Encoding br, which otlpAcceptedContentEncodings does not list")
	}

	ops := loadSpecOperations(t)
	for _, key := range []string{"POST /v1/logs", "POST /v1/traces", "POST /v1/metrics"} {
		op, ok := ops[key]
		if !ok {
			t.Fatalf("%s is missing from the spec", key)
		}
		var desc string
		found := false
		for _, p := range op.Parameters {
			if p.In == "header" && p.Name == "Content-Encoding" {
				desc, found = p.Description, true
			}
		}
		if !found {
			t.Fatalf("%s documents no Content-Encoding header", key)
		}
		for _, enc := range accepted {
			if !strings.Contains(desc, enc) {
				t.Errorf("%s Content-Encoding description %q does not name %q", key, desc, enc)
			}
		}
	}
}

// Each OTLP route documents the attributes header with every key it reads
// and its limit.
func TestSwaggerOTLPAttributesHeaderDocumented(t *testing.T) {
	if maxOTLPAttributesHeaderBytes != 2<<10 {
		t.Error("the docs give the header's limit as 2 KiB")
	}
	ops := loadSpecOperations(t)
	for _, key := range []string{"POST /v1/logs", "POST /v1/traces", "POST /v1/metrics"} {
		var desc string
		for _, p := range ops[key].Parameters {
			if p.In == "header" && p.Name == otlpAttributesHeader {
				desc = p.Description
			}
		}
		for _, want := range append([]string{"2 KiB"}, otlpDeclarableAttributes...) {
			if !strings.Contains(desc, want) {
				t.Errorf("%s: the description of %s, %q, does not name %q", key, otlpAttributesHeader, desc, want)
			}
		}
	}
}

// Each OTLP route documents its size limits, and the 503 of a large body
// that finds no place.
func TestSwaggerOTLPBodyLimitsDocumented(t *testing.T) {
	if maxOTLPCompressedBytes != 4<<20 || otlpUngatedBodyBytes != 4<<20 ||
		maxOTLPDecompressedBytes != 16<<20 || maxOTLPPlainBytes != 16<<20 || otlpLargeBodyPlaces != 2 {
		t.Error("the docs give 16 MiB uncompressed, 4 MiB gzip inflating to 16 MiB, and two places over 4 MiB")
	}
	ops := loadSpecOperations(t)
	for _, key := range []string{"POST /v1/logs", "POST /v1/traces", "POST /v1/metrics"} {
		op := ops[key]
		for where, tc := range map[string]struct{ text, want string }{
			"description": {op.Description, "An uncompressed body may be 16 MiB; a gzip body may be 4 MiB as sent and inflate to 16 MiB."},
			"places":      {op.Description, "Bodies over 4 MiB are read two at a time"},
			"413":         {op.Responses["413"].Description, "gzip body over 4 MiB as sent or 16 MiB decompressed, uncompressed body over 16 MiB"},
			"503":         {op.Responses["503"].Description, "place for a large body"},
		} {
			if !strings.Contains(tc.text, tc.want) {
				t.Errorf("%s: %s %q does not say %q", key, where, tc.text, tc.want)
			}
		}
		if _, ok := op.Responses["503"].Headers["Retry-After"]; !ok {
			t.Errorf("%s: the 503 documents no Retry-After", key)
		}
	}
}

// The 415 messages name exactly the accepted sets.
func TestOTLPRefusalMessagesNameAcceptedSets(t *testing.T) {
	if want := "content type must be application/x-protobuf or application/json"; otlpMediaTypeRefusal != want {
		t.Errorf("media type refusal = %q, want %q", otlpMediaTypeRefusal, want)
	}
	if want := "content encoding must be gzip, identity or none"; otlpContentEncodingRefusal != want {
		t.Errorf("content encoding refusal = %q, want %q", otlpContentEncodingRefusal, want)
	}
}

// "Try it out" in the Swagger UI sends its request to the spec's server.
// A path names the origin that served the UI, whatever that is, and
// /ingest is where every deployment publishes the service. The token's
// scheme is in the spec too, or every call would be refused 401.
func TestSwaggerServerIsThePublicPath(t *testing.T) {
	var spec struct {
		Servers []struct {
			URL string `json:"url"`
		} `json:"servers"`
		Security   []map[string][]string `json:"security"`
		Components struct {
			SecuritySchemes map[string]struct {
				Type   string `json:"type"`
				Scheme string `json:"scheme"`
			} `json:"securitySchemes"`
		} `json:"components"`
	}
	if err := json.Unmarshal(docs.SwaggerJSON, &spec); err != nil {
		t.Fatalf("decode swagger.json: %v", err)
	}
	if len(spec.Servers) != 1 || spec.Servers[0].URL != "/ingest" {
		t.Errorf("servers = %+v, want /ingest alone", spec.Servers)
	}
	if len(spec.Security) != 1 {
		t.Fatalf("security = %v, want one requirement", spec.Security)
	}
	for name := range spec.Security[0] {
		if s := spec.Components.SecuritySchemes[name]; s.Type != "http" || s.Scheme != "bearer" {
			t.Errorf("securitySchemes[%q] = %+v, want an HTTP bearer token", name, s)
		}
	}
}

// A heartbeat's answer and the spec name the same keys: the status and the
// directive, whose key is there, null, when none is pending.
func TestSwaggerHeartbeatResponseMatchesTheHandler(t *testing.T) {
	var spec struct {
		Components struct {
			Schemas map[string]struct {
				Properties map[string]struct {
					Ref string `json:"$ref"`
				} `json:"properties"`
			} `json:"schemas"`
		} `json:"components"`
		Paths map[string]map[string]struct {
			Responses map[string]struct {
				Content map[string]struct {
					Schema struct {
						Ref string `json:"$ref"`
					} `json:"schema"`
				} `json:"content"`
			} `json:"responses"`
		} `json:"paths"`
	}
	if err := json.Unmarshal(docs.SwaggerJSON, &spec); err != nil {
		t.Fatalf("decode swagger.json: %v", err)
	}
	const schemas = "#/components/schemas/"
	ref := spec.Paths["/v1/heartbeat"]["post"].Responses["200"].Content["application/json"].Schema.Ref
	documented := spec.Components.Schemas[strings.TrimPrefix(ref, schemas)].Properties

	code, body := postTo(HeartbeatHandler(acceptingToken{}, &countingPublisher{}, noDirectives{}), eventWith(t, "latency_ms", "5"))
	var answer map[string]json.RawMessage
	if err := json.Unmarshal([]byte(body), &answer); err != nil || code != http.StatusOK {
		t.Fatalf("status %d, %s, %v", code, body, err)
	}
	if got, want := slices.Sorted(maps.Keys(answer)), slices.Sorted(maps.Keys(documented)); !slices.Equal(got, want) {
		t.Errorf("the handler answers the keys %v, the spec names %v", got, want)
	}
	if string(answer["directive"]) != "null" {
		t.Errorf("directive = %s with none pending, want null", answer["directive"])
	}
	directive := spec.Components.Schemas[strings.TrimPrefix(documented["directive"].Ref, schemas)].Properties
	if _, ok := directive["session_id"]; !ok {
		t.Errorf("the spec's directive has no session_id: %v", directive)
	}
}
