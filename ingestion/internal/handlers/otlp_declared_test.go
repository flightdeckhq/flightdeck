package handlers

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	collogs "go.opentelemetry.io/proto/slim/otlp/collector/logs/v1"
	colmetrics "go.opentelemetry.io/proto/slim/otlp/collector/metrics/v1"
	commonpb "go.opentelemetry.io/proto/slim/otlp/common/v1"
	metricspb "go.opentelemetry.io/proto/slim/otlp/metrics/v1"
	resourcepb "go.opentelemetry.io/proto/slim/otlp/resource/v1"
	"google.golang.org/protobuf/proto"
)

// keyValues is attributes as "key=value" strings, in order.
func keyValues(kvs []*commonpb.KeyValue) []string {
	out := []string{}
	for _, kv := range kvs {
		out = append(out, kv.GetKey()+"="+kv.GetValue().GetStringValue())
	}
	return out
}

func TestParseOTLPDeclared(t *testing.T) {
	const (
		notPair    = "an item is not key=value"
		notEncoded = "an item is not percent-encoded UTF-8"
	)
	flavorOf := func(bytes int) string {
		return "flightdeck.flavor=" + strings.Repeat("f", bytes-len("flightdeck.flavor="))
	}
	for name, tc := range map[string]struct {
		lines   []string
		attrs   []string
		problem string
	}{
		"no header":       {nil, nil, ""},
		"an empty header": {[]string{" "}, nil, ""},
		"every key": {
			[]string{"flightdeck.capture_prompts=true,flightdeck.flavor=gemini-cli,flightdeck.billing_mode=metered,flightdeck.user=ana,host.name=ana-laptop"},
			[]string{"flightdeck.capture_prompts=true", "flightdeck.flavor=gemini-cli", "flightdeck.billing_mode=metered", "flightdeck.user=ana", "host.name=ana-laptop"}, "",
		},
		"other keys are ignored": {
			[]string{"service.name=claude-code,flightdeck.agent_type=production,flightdeck.user=ana,service.name=x"},
			[]string{"flightdeck.user=ana"}, "",
		},
		"percent-encoding": {
			[]string{"flightdeck%2Euser=Ana%2C%20100%25%20%C3%BC+,host.name=a=b"},
			[]string{"flightdeck.user=Ana, 100% ü+", "host.name=a=b"}, "",
		},
		"spaces and empty items": {
			[]string{" flightdeck.user = ana , ,host.name=h,"},
			[]string{"flightdeck.user=ana", "host.name=h"}, "",
		},
		"an empty value":        {[]string{"host.name="}, []string{"host.name="}, ""},
		"two lines":             {[]string{"flightdeck.user=ana", "host.name=h"}, []string{"flightdeck.user=ana", "host.name=h"}, ""},
		"the longest":           {[]string{flavorOf(2048)}, []string{flavorOf(2048)}, ""},
		"too long":              {[]string{flavorOf(2049)}, nil, "it is over 2048 bytes"},
		"too long in two lines": {[]string{flavorOf(1024), "x=" + strings.Repeat("y", 1022)}, nil, "it is over 2048 bytes"},
		"no equals sign":        {[]string{"flightdeck.user=ana,secret"}, nil, notPair},
		"no key":                {[]string{"flightdeck.user=ana, =secret"}, nil, notPair},
		"a broken escape":       {[]string{"flightdeck.user=an%zz"}, nil, notEncoded},
		"a broken unread value": {[]string{"flightdeck.user=ana,other=%f"}, nil, notEncoded},
		"not UTF-8":             {[]string{"flightdeck.user=%ff"}, nil, notEncoded},
		"a key twice":           {[]string{"flightdeck.capture_prompts=true,flightdeck.capture_prompts=false"}, nil, "flightdeck.capture_prompts is given twice"},
		"a key in both lines":   {[]string{"flightdeck.user=ana", "flightdeck.user=secret"}, nil, "flightdeck.user is given twice"},
	} {
		d := parseOTLPDeclared(tc.lines)
		if got := keyValues(d.attrs); !slices.Equal(got, tc.attrs) || d.problem != tc.problem {
			t.Errorf("%s: %q, problem %q; want %q, %q", name, got, d.problem, tc.attrs, tc.problem)
		}
	}
}

// declarationScenarios are one recording of each kind of source: Claude
// Code's log records, and a GenAI framework's spans.
var declarationScenarios = []string{"claude-code-2.1.316/mcp-json", "pydantic-ai-2.64.0/tool-protobuf"}

// declaredRun sends a scenario with attributes on every resource and
// lines of the header.
func declaredRun(t *testing.T, scenario string, onResource, header []string, opts ...RouterOption) (exported, []map[string]any) {
	t.Helper()
	dir := filepath.Join(genaiFixtureRoot, scenario)
	stager := &fakeStager{}
	out := exportDeclaring(t, scenarioRouter(t, stager, dir, opts...), stager, dir,
		resourceWith(onResource...).GetAttributes(), header, nil)
	var events []map[string]any
	for _, body := range append(slices.Clone(out.published), assembledEvents(t, out.batches)...) {
		var ev map[string]any
		if err := json.Unmarshal(body, &ev); err != nil {
			t.Fatal(err)
		}
		events = append(events, ev)
	}
	if len(events) == 0 {
		t.Fatalf("%s maps to nothing", scenario)
	}
	return out, events
}

func sameMapping(t *testing.T, a, b exported) bool {
	t.Helper()
	return digestOf(a.published) == digestOf(b.published) && bytes.Equal(mustMarshal(t, a.batches), mustMarshal(t, b.batches))
}

// Attributes in the header map a recording byte for byte as the same
// attributes on its resources do, and they reach the events: the flavor,
// the user, the host, the billing mode and capture.
func TestHeaderAttributesMapAsResourceAttributes(t *testing.T) {
	header := []string{"flightdeck.capture_prompts=true,flightdeck.flavor=my-app,flightdeck.billing_mode=local", "flightdeck.user=Ana%20B,host.name=ana-laptop"}
	onResource := []string{"flightdeck.capture_prompts", "true", "flightdeck.flavor", "my-app",
		"flightdeck.billing_mode", "local", "flightdeck.user", "Ana B", "host.name", "ana-laptop"}
	for _, scenario := range declarationScenarios {
		byHeader, events := declaredRun(t, scenario, nil, header)
		byResource, _ := declaredRun(t, scenario, onResource, nil)
		if !sameMapping(t, byHeader, byResource) {
			t.Errorf("%s maps differently from the same attributes on the resource", scenario)
		}
		content, calls := 0, 0
		for _, ev := range events {
			if ev["flavor"] != "my-app" || ev["user"] != "Ana B" || ev["hostname"] != "ana-laptop" {
				t.Errorf("%s: a %v of flavor %v, user %v, host %v", scenario, ev["event_type"], ev["flavor"], ev["user"], ev["hostname"])
			}
			if ev["has_content"] == true {
				content++
			}
			switch ev["event_type"] {
			case "session_start":
				if ev["capture_prompts"] != true {
					t.Errorf("%s: a session starts with capture_prompts=%v", scenario, ev["capture_prompts"])
				}
			case "post_call":
				calls++
				if ev["billing_mode"] != "local" {
					t.Errorf("%s: billing_mode %v", scenario, ev["billing_mode"])
				}
			}
		}
		if content == 0 || calls == 0 {
			t.Errorf("%s: %d events with content, %d calls", scenario, content, calls)
		}
	}
}

// A key in the header replaces the resource's, whichever the resource
// sends and however often; the keys the header leaves out stay.
func TestHeaderAttributesWinOverTheResource(t *testing.T) {
	onResource := []string{"flightdeck.flavor", "theirs", "flightdeck.billing_mode", "metered",
		"flightdeck.user", "bo", "host.name", "box", "host.name", "box-2"}
	for _, scenario := range declarationScenarios {
		for _, key := range []struct{ name, field, header, resource string }{
			{"flightdeck.flavor", "flavor", "mine", "theirs"},
			{"flightdeck.billing_mode", "billing_mode", "local", "metered"},
			{"flightdeck.user", "user", "ana", "bo"},
			{"host.name", "hostname", "ana-laptop", "box"},
		} {
			_, events := declaredRun(t, scenario, onResource, []string{key.name + "=" + key.header})
			for _, ev := range events {
				if ev["event_type"] != "post_call" {
					continue
				}
				for field, want := range map[string]string{"flavor": "theirs", "billing_mode": "metered", "user": "bo", "hostname": "box"} {
					if field == key.field {
						want = key.header
					}
					if ev[field] != want {
						t.Errorf("%s, %s in the header: %s is %v, want %s", scenario, key.name, field, ev[field], want)
					}
				}
			}
		}
	}
}

// Who decides whether content is kept: false from either side wins over
// true from the other, a header that is ignored turns capture off, and a
// server that keeps no OTLP content wins over both.
func TestCaptureIsDecidedByTheNarrowestSide(t *testing.T) {
	const key = otlpAttrCapturePrompts
	for _, tc := range []struct {
		name     string
		resource []string
		header   []string
		capture  bool
	}{
		{"nobody", nil, nil, false},
		{"the header alone", nil, []string{key + "=true"}, true},
		{"the resource alone", []string{key, "true"}, nil, true},
		{"the resource, beside a header without the key", []string{key, "true"}, []string{"host.name=h"}, true},
		{"both", []string{key, "true"}, []string{key + "=true"}, true},
		{"false in the header", []string{key, "true"}, []string{key + "=false"}, false},
		{"false on the resource", []string{key, "false"}, []string{key + "=true"}, false},
		{"false first of two on the resource", []string{key, "false", key, "true"}, []string{key + "=true"}, false},
		{"no boolean in the header", []string{key, "true"}, []string{key + "=1"}, false},
		{"nothing in the header's value", []string{key, "true"}, []string{key + "="}, false},
		{"no boolean on the resource", []string{key, "0"}, []string{key + "=true"}, false},
		{"both in the header", []string{key, "true"}, []string{key + "=true", key + "=false"}, false},
		{"a header that does not parse", []string{key, "true"}, []string{key + "=true,oops"}, false},
		{"a header that is too long", []string{key, "true"}, []string{key + "=true,x=" + strings.Repeat("y", 2048)}, false},
	} {
		for _, scenario := range declarationScenarios {
			for _, off := range []bool{false, true} {
				var opts []RouterOption
				if off {
					opts = append(opts, WithContentOff())
				}
				want := tc.capture && !off
				out, events := declaredRun(t, scenario, tc.resource, tc.header, opts...)
				content := 0
				for _, ev := range events {
					if ev["event_type"] == "session_start" && ev["capture_prompts"] != want {
						t.Errorf("%s, %s, content off %v: capture_prompts=%v, want %v", tc.name, scenario, off, ev["capture_prompts"], want)
					}
					if ev["has_content"] == true {
						content++
					}
				}
				for _, b := range out.batches {
					for _, rec := range b.Records {
						if rec.Capture != want || rec.Content != nil && !want {
							t.Errorf("%s, %s, content off %v: staged with capture %v", tc.name, scenario, off, rec.Capture)
						}
					}
				}
				if (content > 0) != want {
					t.Errorf("%s, %s, content off %v: %d events carry content", tc.name, scenario, off, content)
				}
				for _, r := range out.responses {
					if withheld := strings.Contains(r.message, "content not stored"); withheld != (off && tc.capture) {
						t.Errorf("%s, %s, content off %v: answered %q", tc.name, scenario, off, r.message)
					}
				}
			}
		}
	}
}

// An ignored header changes nothing but capture, and the exporter and the
// log are told why without a word of the header.
func TestIgnoredHeaderIsNamedAndNotQuoted(t *testing.T) {
	const why = "X-Flightdeck-Attributes ignored, so this request is read without capture: an item is not key=value"
	for _, scenario := range declarationScenarios {
		plain, _ := declaredRun(t, scenario, nil, nil)
		out, _ := declaredRun(t, scenario, []string{otlpAttrCapturePrompts, "true"}, []string{"flightdeck.user=private-user,private-item"})
		if !sameMapping(t, out, plain) {
			t.Errorf("%s: an ignored header maps differently from none", scenario)
		}
		for i, r := range out.responses {
			if want := joinOTLPMessages(plain.responses[i].message, why); r.message != want || r.rejected != plain.responses[i].rejected {
				t.Errorf("%s: answered %d %q, want %d %q", scenario, r.rejected, r.message, plain.responses[i].rejected, want)
			}
		}
		if !strings.Contains(out.log, `attributes_ignored="an item is not key=value"`) || strings.Contains(plain.log, "attributes_ignored") {
			t.Errorf("%s: the log says\n%s", scenario, out.log)
		}
		used, _ := declaredRun(t, scenario, nil, []string{"flightdeck.user=private-user"})
		for _, text := range []string{out.log, used.log, fmt.Sprint(out.responses), fmt.Sprint(used.responses)} {
			if strings.Contains(text, "private") {
				t.Errorf("%s: the header is quoted in\n%s", scenario, text)
			}
		}
	}
}

// The metrics route reads the header too: nothing it carries is mapped,
// and an ignored one is named.
func TestMetricsRouteNamesAnIgnoredHeader(t *testing.T) {
	body, err := proto.Marshal(&colmetrics.ExportMetricsServiceRequest{ResourceMetrics: []*metricspb.ResourceMetrics{{}}})
	if err != nil {
		t.Fatal(err)
	}
	h := OTLPMetricsHandler(tokenValidator{}, &recordingPublisher{}, &fakeAttacher{}, newTestRouter(&fakeStager{}), nil)
	for header, message := range map[string]string{
		"flightdeck.user=ana": "",
		"flightdeck.user":     "X-Flightdeck-Attributes ignored, so this request is read without capture: an item is not key=value",
	} {
		w := postOTLPDeclaring(h, otlpMediaProtobuf, []string{header}, body)
		resp := &colmetrics.ExportMetricsServiceResponse{}
		if err := proto.Unmarshal(w.Body.Bytes(), resp); err != nil || w.Code != http.StatusOK {
			t.Fatalf("%d %v", w.Code, err)
		}
		if got := resp.GetPartialSuccess().GetErrorMessage(); got != message {
			t.Errorf("%q answered %q, want %q", header, got, message)
		}
	}
}

// Folding stays inside the decode estimate: a request of as many empty
// resources as the estimate admits, each given all five attributes.
func TestFoldStaysWithinTheDecodeEstimate(t *testing.T) {
	if raceEnabled {
		t.Skip("the race detector changes what allocations cost")
	}
	shape := decodeShapes[slices.IndexFunc(decodeShapes, func(s decodeShape) bool { return s.name == "pb empty resources" })]
	body := shape.body(largestUnderCap(t, shape))
	declared := parseOTLPDeclared([]string{"flightdeck.capture_prompts=true,flightdeck.flavor=f,flightdeck.billing_mode=local,flightdeck.user=u,host.name=h"})
	req := &collogs.ExportLogsServiceRequest{}
	got := allocated(func() {
		if status, msg := decodeOTLPRequest(shape.enc, body, req); status != 0 {
			t.Fatal(status, msg)
		}
		otlpLogsSignal.foldResources(req, declared.fold)
	})
	if got > maxOTLPDecodeHeapBytes {
		t.Errorf("decoding and folding allocated %d bytes, the estimate admits %d", got, maxOTLPDecodeHeapBytes)
	}
	for _, rl := range req.GetResourceLogs() {
		if len(rl.GetResource().GetAttributes()) != len(otlpDeclarableAttributes) {
			t.Fatalf("a resource holds %v", keyValues(rl.GetResource().GetAttributes()))
		}
	}
}

// A key with an empty value in the header takes the resource's away, and
// the dialect's default applies as if neither side had named it. A blank
// user names nobody either.
func TestHeaderWithAnEmptyValueLeavesTheDefault(t *testing.T) {
	for _, scenario := range declarationScenarios {
		// The events alone: a staged GenAI resource keeps the empty value.
		eventsOf := func(onResource, header []string) []byte {
			_, events := declaredRun(t, scenario, onResource, header)
			return mustMarshal(t, events)
		}
		unnamed := eventsOf(nil, nil)
		for _, tc := range []struct{ key, header string }{
			{otlpAttrFlavor, "flightdeck.flavor="},
			{otlpAttrBillingMode, "flightdeck.billing_mode="},
			{otlpAttrUser, "flightdeck.user="},
			{otlpAttrUser, "flightdeck.user=%20"},
		} {
			if !bytes.Equal(eventsOf([]string{tc.key, "local"}, []string{tc.header}), unnamed) {
				t.Errorf("%s: %q over the resource's own maps differently from no %s", scenario, tc.header, tc.key)
			}
			if bytes.Equal(eventsOf([]string{tc.key, "local"}, nil), unnamed) {
				t.Errorf("%s: %s on the resource changes nothing, so this test shows nothing", scenario, tc.key)
			}
		}
	}
}

// Both dialects trim the declared user and cut it to the length an
// identity part may have.
func TestDeclaredUserIsTrimmedAndBounded(t *testing.T) {
	for _, scenario := range declarationScenarios {
		_, events := declaredRun(t, scenario, nil, []string{"flightdeck.user=%20" + strings.Repeat("u", maxOTLPNameBytes+1) + "%20"})
		for _, ev := range events {
			if ev["user"] != strings.Repeat("u", maxOTLPNameBytes) {
				t.Fatalf("%s: user %q", scenario, ev["user"])
			}
		}
	}
}

// Every resource of a request gets the attributes, one without a resource
// of its own included, on each signal.
func TestFoldReachesEveryResourceOfEachSignal(t *testing.T) {
	declared := parseOTLPDeclared([]string{"flightdeck.user=ana"})
	for _, sig := range []otlpSignal{otlpLogsSignal, otlpTracesSignal, otlpMetricsSignal} {
		req := sig.newRequest()
		// Field 1 of each request is its resources, and field 1 of one its
		// resource: two entries, the first without.
		body := append(pbField(1, nil), pbField(1, pbField(1, nil))...)
		if err := proto.Unmarshal(body, req); err != nil {
			t.Fatal(err)
		}
		sig.foldResources(req, declared.fold)
		var got []string
		sig.foldResources(req, func(res *resourcepb.Resource) *resourcepb.Resource {
			got = append(got, keyValues(res.GetAttributes())...)
			return res
		})
		if want := []string{"flightdeck.user=ana", "flightdeck.user=ana"}; !slices.Equal(got, want) {
			t.Errorf("%s: %q, want %q", sig.name, got, want)
		}
	}
}
