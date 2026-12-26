package handlers

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/genai"
	"github.com/flightdeckhq/flightdeck/ingestion/internal/otlpstage"
	collogs "go.opentelemetry.io/proto/slim/otlp/collector/logs/v1"
	coltrace "go.opentelemetry.io/proto/slim/otlp/collector/trace/v1"
	commonpb "go.opentelemetry.io/proto/slim/otlp/common/v1"
	"google.golang.org/protobuf/proto"
)

// exported is everything one recorded scenario leaves behind when it is
// sent to the receiver: the events published, the records staged, the
// answers given and the lines logged.
type exported struct {
	published [][]byte
	batches   []otlpstage.TraceBatch
	responses []exportAnswer
	log       string
}

// exportAnswer is the partial_success of one answer; body is the answer
// as sent.
type exportAnswer struct {
	path     string
	records  int64 // the log records or spans the request carried
	rejected int64
	message  string
	body     []byte
}

// scenarioRouter is a router whose Claude Code dialect runs a minute
// after the scenario's last log record was recorded, so its timestamps
// sit inside the validation window.
func scenarioRouter(t *testing.T, stager GenAIStager, dir string, opts ...RouterOption) *OTLPRouter {
	t.Helper()
	now := ccFixtureNow
	var last uint64
	for _, r := range recordedRequests(t, dir) {
		if r.path != "/v1/logs" {
			continue
		}
		req := &collogs.ExportLogsServiceRequest{}
		decodeRecorded(t, r, req)
		for _, rec := range recordsOf([]*collogs.ExportLogsServiceRequest{req}) {
			last = max(last, rec.GetTimeUnixNano())
		}
	}
	if last != 0 {
		now = time.Unix(0, int64(last)).UTC().Add(time.Minute)
	}
	return NewOTLPRouter(newClaudeCodeDialect(newFakeStore(), func() time.Time { return now }), stager, opts...)
}

// exportScenario posts a recorded scenario's log and trace requests to
// the receiver's own handlers over router, in recorded order, each
// resource given the declarations (values of flightdeck.capture_prompts,
// in order; none leaves the resource as recorded). edit, when not nil,
// changes a decoded log request before it is sent.
func exportScenario(
	t *testing.T, router *OTLPRouter, stager *fakeStager, dir string,
	declarations []*commonpb.AnyValue, edit func(*collogs.ExportLogsServiceRequest),
) exported {
	t.Helper()
	var attrs []*commonpb.KeyValue
	for _, v := range declarations {
		attrs = append(attrs, &commonpb.KeyValue{Key: otlpAttrCapturePrompts, Value: v})
	}
	return exportDeclaring(t, router, stager, dir, attrs, nil, edit)
}

// exportDeclaring is exportScenario with any attributes added to each
// resource, and header as the request's X-Flightdeck-Attributes lines.
func exportDeclaring(
	t *testing.T, router *OTLPRouter, stager *fakeStager, dir string,
	added []*commonpb.KeyValue, header []string, edit func(*collogs.ExportLogsServiceRequest),
) exported {
	t.Helper()
	var log bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&log, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(prev)

	declare := func(attrs []*commonpb.KeyValue) []*commonpb.KeyValue {
		return append(attrs, added...)
	}
	pub := &recordingPublisher{}
	logs := OTLPLogsHandler(tokenValidator{}, pub, &fakeAttacher{}, router, nil)
	traces := OTLPTracesHandler(tokenValidator{}, pub, &fakeAttacher{}, router, nil)
	var out exported
	send := func(path string, h http.Handler, req, resp proto.Message, records int64, partial func() (int64, string)) {
		body, err := proto.Marshal(req)
		if err != nil {
			t.Fatal(err)
		}
		w := postOTLPDeclaring(h, otlpMediaProtobuf, header, body)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: %d %s", dir, w.Code, w.Body)
		}
		if err := proto.Unmarshal(w.Body.Bytes(), resp); err != nil {
			t.Fatal(err)
		}
		rejected, message := partial()
		out.responses = append(out.responses, exportAnswer{path, records, rejected, message, w.Body.Bytes()})
	}
	for _, r := range recordedRequests(t, dir) {
		switch r.path {
		case "/v1/logs":
			req, resp := &collogs.ExportLogsServiceRequest{}, &collogs.ExportLogsServiceResponse{}
			decodeRecorded(t, r, req)
			if edit != nil {
				edit(req)
			}
			var n int64
			for _, rl := range req.GetResourceLogs() {
				if rl.Resource == nil {
					rl.Resource = resourceWith()
				}
				rl.Resource.Attributes = declare(rl.Resource.Attributes)
				for _, sl := range rl.GetScopeLogs() {
					n += int64(len(sl.GetLogRecords()))
				}
			}
			send(r.path, logs, req, resp, n, func() (int64, string) {
				return resp.GetPartialSuccess().GetRejectedLogRecords(), resp.GetPartialSuccess().GetErrorMessage()
			})
		case "/v1/traces":
			req, resp := &coltrace.ExportTraceServiceRequest{}, &coltrace.ExportTraceServiceResponse{}
			decodeRecorded(t, r, req)
			var n int64
			for _, rs := range req.GetResourceSpans() {
				if rs.Resource == nil {
					rs.Resource = resourceWith()
				}
				rs.Resource.Attributes = declare(rs.Resource.Attributes)
				for _, ss := range rs.GetScopeSpans() {
					n += int64(len(ss.GetSpans()))
				}
			}
			send(r.path, traces, req, resp, n, func() (int64, string) {
				return resp.GetPartialSuccess().GetRejectedSpans(), resp.GetPartialSuccess().GetErrorMessage()
			})
		}
	}
	out.published = pub.bodies
	for _, call := range stager.calls {
		out.batches = append(out.batches, call...)
	}
	out.log = log.String()
	return out
}

// assembledEvents is the events the assembler would publish for the
// staged batches: each trace held as the staging store holds it (its row
// from its first batch, its posture the AND of its records, content only
// while the posture is on), mapped once as a complete trace a minute
// after its last record.
func assembledEvents(t *testing.T, batches []otlpstage.TraceBatch) [][]byte {
	t.Helper()
	traces := map[otlpstage.TraceKey]*genaiTrace{}
	var order []*genaiTrace
	for _, b := range batches {
		gt := traces[b.Key]
		if gt == nil {
			gt = &genaiTrace{
				row: otlpstage.Trace{
					Key: b.Key, TokenName: b.TokenName, Source: b.Source, SourceVersion: b.SourceVersion,
					Resource: b.Resource, Capture: true,
					FirstReceivedAt: time.Date(2026, 11, 4, 12, 0, 0, 0, time.UTC),
				},
				seen: map[otlpstage.FactKey]bool{},
			}
			traces[b.Key] = gt
			order = append(order, gt)
		}
		for _, rec := range b.Records {
			gt.row.Capture = gt.row.Capture && rec.Capture
			if !gt.seen[rec.Key()] {
				gt.seen[rec.Key()] = true
				gt.facts = append(gt.facts, otlpstage.StagedFact{Fact: rec.Fact, Content: rec.Content})
			}
		}
	}
	var out [][]byte
	for _, gt := range order {
		var last int64
		for i := range gt.facts {
			last = max(last, gt.facts[i].EndNs)
			if !gt.row.Capture {
				gt.facts[i].Content = nil
			}
		}
		now := time.Unix(0, last).Add(time.Minute)
		for _, ev := range genai.Resolve(genai.Input{
			Trace: gt.row, Facts: gt.facts, Reason: otlpstage.ReasonComplete, ValidFrom: now.Add(-maxClockSkewPast),
		}) {
			body, msg := finishOTLPEvent(ev.Payload, now)
			if msg != "" {
				t.Fatalf("%s is invalid: %s", ev.EventType, msg)
			}
			out = append(out, body)
		}
	}
	return out
}

// mappingDigest is the SHA-256 of what one scenario maps to.
type mappingDigest struct {
	// Published covers the events the receiver publishes for the request.
	Published string `json:"published,omitempty"`
	// Staged covers the records written to the staging table, and
	// Assembled the events mapped from them.
	Staged    string `json:"staged,omitempty"`
	Assembled string `json:"assembled,omitempty"`
}

func digestOf(parts [][]byte) string {
	if len(parts) == 0 {
		return ""
	}
	h := sha256.New()
	for _, p := range parts {
		h.Write(p)
		h.Write([]byte{'\n'})
	}
	return hex.EncodeToString(h.Sum(nil))
}

// mappingDigestsFile holds the digests; updateMappingDigestsEnv set to 1
// rewrites it from the code as it is.
//
// The "(capture)" entries of claude-code-2.1.358 cover placeholders such as
// "[model text: 364 characters]". That recording holds neither a real
// model's words nor Claude Code's own to the model
// (tests/otlp/content_rule.py), and with capture on the mapping sends a text
// on as it came. The "(no capture)" entries cover no content.
const (
	mappingDigestsFile      = "testdata/otlp_mapping_digests.json"
	updateMappingDigestsEnv = "FLIGHTDECK_UPDATE_OTLP_DIGESTS"
)

// Every recording maps, with and without a declaration of capture, to
// byte for byte the events and staged records the digest file names. A
// refactor of the receiver leaves the file alone; a change to what a
// source means rewrites that source's entries on purpose
// (FLIGHTDECK_UPDATE_OTLP_DIGESTS=1) and says why.
func TestOTLPMappingDigests(t *testing.T) {
	dirs := append(genaiScenarioDirs(t), ccScenarioDirs(t)...)
	got := map[string]mappingDigest{}
	for _, dir := range dirs {
		for posture, declarations := range map[string][]*commonpb.AnyValue{
			"capture": {strVal("true")}, "no capture": nil,
		} {
			stager := &fakeStager{}
			out := exportScenario(t, scenarioRouter(t, stager, dir), stager, dir, declarations, nil)
			var staged [][]byte
			for _, b := range out.batches {
				staged = append(staged, mustMarshal(t, b))
			}
			d := mappingDigest{digestOf(out.published), digestOf(staged), digestOf(assembledEvents(t, out.batches))}
			name := filepath.Base(filepath.Dir(dir)) + "/" + filepath.Base(dir) + " (" + posture + ")"
			if d == (mappingDigest{}) {
				t.Errorf("%s maps to nothing", name)
			}
			got[name] = d
		}
	}

	if os.Getenv(updateMappingDigestsEnv) == "1" {
		raw, err := json.MarshalIndent(got, "", "  ")
		if err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(filepath.Dir(mappingDigestsFile), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(mappingDigestsFile, append(raw, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
		t.Skipf("wrote %d digests to %s", len(got), mappingDigestsFile)
	}
	raw, err := os.ReadFile(mappingDigestsFile)
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]mappingDigest{}
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatal(err)
	}
	names := make([]string, 0, len(got))
	for name := range got {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		if w, ok := want[name]; !ok {
			t.Errorf("%s has no digest in %s", name, mappingDigestsFile)
		} else if got[name] != w {
			t.Errorf("%s maps differently:\n got %+v\nwant %+v", name, got[name], w)
		}
		delete(want, name)
	}
	for name := range want {
		t.Errorf("%s names %s, which is not recorded", mappingDigestsFile, name)
	}
}

// The digest test's assembly keeps content only for a trace whose every
// record declares capture, as the staging store does.
func TestAssembledEventsFollowTheTracePosture(t *testing.T) {
	stager := &fakeStager{}
	dir := filepath.Join(genaiFixtureRoot, "pydantic-ai-2.64.0", "tool-protobuf")
	out := exportScenario(t, scenarioRouter(t, stager, dir), stager, dir, []*commonpb.AnyValue{strVal("true")}, nil)
	withContent := func(events [][]byte) (n int) {
		for _, ev := range events {
			if bytes.Contains(ev, []byte(`"has_content":true`)) {
				n++
			}
		}
		return n
	}
	if withContent(assembledEvents(t, out.batches)) == 0 {
		t.Fatal("a trace that declares capture assembles without content")
	}
	out.batches[0].Records[0].Capture = false
	if n := withContent(assembledEvents(t, out.batches)); n != 0 {
		t.Errorf("%d events carry content though one record does not declare capture", n)
	}
}
