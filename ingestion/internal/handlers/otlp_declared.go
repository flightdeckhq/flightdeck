package handlers

import (
	"fmt"
	"net/url"
	"slices"
	"strings"
	"unicode/utf8"

	commonpb "go.opentelemetry.io/proto/slim/otlp/common/v1"
	resourcepb "go.opentelemetry.io/proto/slim/otlp/resource/v1"
)

// otlpAttributesHeader carries resource attributes for an exporter whose
// user can configure its headers and not its resource. ARCHITECTURE.md
// (OTLP ingest > Declared attributes) is the contract.
const otlpAttributesHeader = "X-Flightdeck-Attributes"

// maxOTLPAttributesHeaderBytes bounds the header, every line of it
// together. Five short values take a few hundred bytes, percent-encoded
// ones up to three times that; 2 KiB leaves room and keeps what is copied
// into the request's events small.
const maxOTLPAttributesHeaderBytes = 2 << 10

// otlpDeclarableAttributes are the keys the header is read for.
var otlpDeclarableAttributes = []string{
	otlpAttrCapturePrompts, otlpAttrFlavor, otlpAttrBillingMode, otlpAttrUser, otlpAttrHostName,
}

// otlpDeclared is what a request's header declares. The zero value, a
// request without the header, declares nothing.
type otlpDeclared struct {
	attrs []*commonpb.KeyValue
	// problem is why the header was ignored, "" when it was not. It never
	// quotes the header, whose values are not Flightdeck's to repeat. The
	// ignored header may have turned capture off, so capture is then off.
	problem string
}

// parseOTLPDeclared reads the header's lines, which HTTP defines as one
// comma-separated list.
func parseOTLPDeclared(lines []string) otlpDeclared {
	header := strings.Join(lines, ",")
	if len(header) > maxOTLPAttributesHeaderBytes {
		return otlpDeclared{problem: fmt.Sprintf("it is over %d bytes", maxOTLPAttributesHeaderBytes)}
	}
	var d otlpDeclared
	for item := range strings.SplitSeq(header, ",") {
		if strings.TrimSpace(item) == "" {
			continue
		}
		rawKey, rawValue, found := strings.Cut(item, "=")
		if !found || strings.TrimSpace(rawKey) == "" {
			return otlpDeclared{problem: "an item is not key=value"}
		}
		key, keyErr := url.PathUnescape(strings.TrimSpace(rawKey))
		value, valueErr := url.PathUnescape(strings.TrimSpace(rawValue))
		if keyErr != nil || valueErr != nil || !utf8.ValidString(key) || !utf8.ValidString(value) {
			return otlpDeclared{problem: "an item is not percent-encoded UTF-8"}
		}
		if !slices.Contains(otlpDeclarableAttributes, key) {
			continue
		}
		if d.declares(key) {
			return otlpDeclared{problem: key + " is given twice"}
		}
		d.attrs = append(d.attrs, &commonpb.KeyValue{
			Key: key, Value: &commonpb.AnyValue{Value: &commonpb.AnyValue_StringValue{StringValue: value}},
		})
	}
	return d
}

func (d otlpDeclared) declares(key string) bool {
	return slices.ContainsFunc(d.attrs, func(kv *commonpb.KeyValue) bool { return kv.GetKey() == key })
}

// changesResources reports whether fold does anything.
func (d otlpDeclared) changesResources() bool { return len(d.attrs) > 0 || d.problem != "" }

// fold returns res as if the exporter had put the declared attributes on
// it: each replaces every copy of the key the resource has. Capture can
// only be narrowed: a resource that names it and does not declare it keeps
// its own value, and one whose header was ignored loses its declaration.
func (d otlpDeclared) fold(res *resourcepb.Resource) *resourcepb.Resource {
	if res == nil {
		res = &resourcepb.Resource{}
	}
	own := newOTLPAttrs(res.GetAttributes())
	_, namesCapture := own[otlpAttrCapturePrompts]
	staysOff := namesCapture && !own.declaresCapture()
	replaced := func(key string) bool {
		if key == otlpAttrCapturePrompts {
			return d.problem != "" || d.declares(key) && !staysOff
		}
		return d.declares(key)
	}
	res.Attributes = slices.DeleteFunc(res.GetAttributes(), func(kv *commonpb.KeyValue) bool {
		return replaced(kv.GetKey())
	})
	for _, kv := range d.attrs {
		if replaced(kv.GetKey()) {
			res.Attributes = append(res.Attributes, kv)
		}
	}
	return res
}

// warning is the partial_success message of a request whose header was
// ignored, "" otherwise.
func (d otlpDeclared) warning() string {
	if d.problem == "" {
		return ""
	}
	return otlpAttributesHeader + " ignored, so this request is read without capture: " + d.problem
}
