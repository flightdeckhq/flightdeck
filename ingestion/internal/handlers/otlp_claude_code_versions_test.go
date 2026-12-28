package handlers

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	collogs "go.opentelemetry.io/proto/slim/otlp/collector/logs/v1"
	colmetrics "go.opentelemetry.io/proto/slim/otlp/collector/metrics/v1"
	coltrace "go.opentelemetry.io/proto/slim/otlp/collector/trace/v1"
	commonpb "go.opentelemetry.io/proto/slim/otlp/common/v1"
	logspb "go.opentelemetry.io/proto/slim/otlp/logs/v1"
	metricspb "go.opentelemetry.io/proto/slim/otlp/metrics/v1"
	tracepb "go.opentelemetry.io/proto/slim/otlp/trace/v1"
	"google.golang.org/protobuf/proto"
)

// The recorded versions of Claude Code. Clients of the older one are
// still in the field, so both have to map.
const (
	ccVersionOld = "claude-code-2.1.316"
	ccVersionNew = "claude-code-2.1.358"
)

var ccVersions = []string{ccVersionOld, ccVersionNew}

// The Claude Code scenarios that are not recorded: their manifests name
// their edits, and they have no metrics.
const (
	startupChecksScenario   = "startup-checks-json"
	backgroundCallsScenario = "background-calls-json"
)

// ccScenarioDirs is every scenario of the recorded Claude Code versions.
func ccScenarioDirs(t *testing.T) []string {
	t.Helper()
	var out []string
	for _, version := range ccVersions {
		ents, err := os.ReadDir(filepath.Join(genaiFixtureRoot, version))
		if err != nil {
			t.Fatal(err)
		}
		for _, e := range ents {
			out = append(out, filepath.Join(genaiFixtureRoot, version, e.Name()))
		}
	}
	return out
}

// newRequests is the log exports of a scenario of the newer version.
func newRequests(t *testing.T, scenario string) []*collogs.ExportLogsServiceRequest {
	t.Helper()
	return ccLogRequestsIn(t, filepath.Join(genaiFixtureRoot, ccVersionNew, scenario))
}

// recordedDialect is a dialect whose clock is a minute past the requests'
// last record, so they sit inside the validation window.
func recordedDialect(store ClaudeCodeSessionStore, reqs []*collogs.ExportLogsServiceRequest) *ClaudeCodeDialect {
	var last uint64
	for _, rec := range recordsOf(reqs) {
		last = max(last, rec.GetTimeUnixNano())
	}
	now := time.Unix(0, int64(last)).UTC().Add(time.Minute)
	return newClaudeCodeDialect(store, func() time.Time { return now })
}

func mapRecorded(t *testing.T, reqs []*collogs.ExportLogsServiceRequest) ([]mappedEvent, int64, []string) {
	t.Helper()
	return mapAll(t, recordedDialect(newFakeStore(), reqs), reqs)
}

func dropAttr(r *logspb.LogRecord, key string) {
	r.Attributes = slices.DeleteFunc(r.Attributes, func(kv *commonpb.KeyValue) bool { return kv.GetKey() == key })
}

// The ids of what Claude Code 2.1.316 sent are fixed: a client that
// retries an export over an upgrade of Flightdeck must not store it twice,
// nor continue its session under another id.
func TestClaudeCodeIDsArePinned(t *testing.T) {
	const bash, root, child = "a020b288-f453-5188-b74e-5552cb3fa2b1",
		"0abbcf79-d405-503d-b681-90030849b1b2", "7c3cb87c-8d90-5d65-bbf1-45273870d706"
	for scenario, want := range map[string][][3]string{
		"bash-json-prompts": {
			{"session_start", "80596b03-8fb9-5514-9634-2865cb80cb4f", bash},
			{"pre_call", "a1ca6375-9644-5569-b04b-8fbf4b41ea09", bash},
			{"session_signal", "52030e85-1cf6-554a-89ee-c3f872cfebc9", bash},
			{"post_call", "f90cb34f-1123-50a8-993d-946181c73eb1", bash},
			{"post_call", "aad5fcfb-5e2f-5e48-b666-9b4eb9ec36fa", bash},
			{"tool_call", "90b20100-ece8-5b0c-b21c-19d969435af3", bash},
			{"post_call", "b9b34ccf-9e6a-5bd5-98c3-82f089fd31c9", bash},
		},
		"subagent-json": {
			{"session_start", "84dd9051-29ed-59f3-b7ad-478841716593", root},
			{"pre_call", "34d8c91b-51ea-50d9-b3ac-ce3537ecdf59", root},
			{"tool_call", "36f9474d-ce2b-5350-bc5e-16a854e81ee0", root},
			{"post_call", "817a2e82-0d94-5ebe-a5fd-d988d930be11", root},
			{"session_start", "ef1dfc75-386c-59a4-9a91-2c10b4feaf5a", child},
			{"post_call", "4d8f9bfe-fbfb-52f7-b7dd-db5235986c92", child},
			{"tool_call", "18064c94-e854-5d9a-87ac-7615af4531be", child},
			{"post_call", "9f4e1391-c1e1-56cf-a624-911502b3400b", child},
			{"session_end", "98391ae1-eee4-56e7-8889-674a58b69443", child},
			{"post_call", "17544eca-b8fa-59ee-8b6a-49e58dbe4ee5", root},
			{"pre_call", "0b6560e0-4407-5708-816f-5086e415ab13", root},
			{"post_call", "2505c326-123a-59dc-b646-f924e6bccafd", root},
		},
	} {
		events, _, _ := mapRecorded(t, ccLogRequests(t, scenario))
		var got [][3]string
		for _, e := range events {
			got = append(got, [3]string{e.Type, e.P["id"].(string), e.Session})
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s maps to\n%v\nwant\n%v", scenario, got, want)
		}
	}
}

// mappedShape is what two recordings of one scenario must agree on: not
// the counts, times and wording, which differ between any two runs.
func mappedShape(events []mappedEvent) map[string]bool {
	shape := map[string]bool{}
	names := map[string]string{}
	for _, e := range events {
		if e.P["parent_session_id"] == nil {
			names[e.Session] = "root"
		} else if names[e.Session] == "" {
			names[e.Session] = fmt.Sprintf("child of %s, role %v", names[e.P["parent_session_id"].(string)], e.P["agent_role"])
		}
	}
	ends := map[string]string{}
	for _, e := range events {
		session := names[e.Session]
		shape["session: "+session] = true
		switch e.Type {
		case "session_start":
			ends[session] = "stays open"
		case "session_end":
			ends[session] = fmt.Sprintf("ends %v", e.P["close_reason"])
		}
		for key := range e.P {
			shape["key: "+e.Type+"."+key] = true
		}
		if name := e.P["tool_name"]; name != nil {
			shape[fmt.Sprintf("tool: %s %v", e.Type, name)] = true
		}
		if provider := e.P["provider"]; provider != nil {
			shape[fmt.Sprintf("provider: %s %v", e.Type, provider)] = true
		}
		if block, ok := e.P["error"].(map[string]any); ok {
			shape[fmt.Sprintf("error: %s %v", e.Type, block["error_type"])] = true
		}
		if block, ok := e.P["streaming"].(map[string]any); ok {
			shape[fmt.Sprintf("outcome: %v", block["final_outcome"])] = true
		}
	}
	for session, end := range ends {
		shape["end: "+session+" "+end] = true
	}
	return shape
}

// ccShapeDifferences are the ways the newer version's recordings map
// differently, "+" what only the newer has and "-" what only the older
// has, each with why it is not a regression.
var ccShapeDifferences = map[string]string{
	"bash-json-prompts +key: post_call.effort":    ccEffortSent,
	"mcp-json +key: post_call.effort":             ccEffortSent,
	"subagent-json +key: post_call.effort":        ccEffortSent,
	"subagent-resume-json +key: post_call.effort": ccEffortSent,
	"subagent-wake-json +key: post_call.effort":   ccEffortSent,

	"bash-json-prompts +key: tool_call.error":          ccToolFailed,
	"bash-json-prompts +error: tool_call other":        ccToolFailed,
	"bash-protobuf-gzip +key: tool_call.error":         ccToolFailed,
	"bash-protobuf-gzip +error: tool_call other":       ccToolFailed,
	"subagent-resume-json +tool: tool_call ToolSearch": "the model looked SendMessage up with a tool of its own first",
}

const (
	ccEffortSent = "recorded on a model with effort levels; the older recordings are all on one without"
	ccToolFailed = "one of the commands failed; in the older recording it was refused before it ran"
)

// Every scenario recorded on both versions maps alike: the same event
// types with the same fields, the same tree of sessions ending the same
// way, the same tools, provider and error types, but for the differences
// ccShapeDifferences explains.
func TestRecordingsMapAlike(t *testing.T) {
	compared, used := 0, map[string]bool{}
	for _, dir := range ccScenarioDirs(t) {
		if filepath.Base(filepath.Dir(dir)) != ccVersionOld {
			continue
		}
		scenario := filepath.Base(dir)
		shapes := map[string]map[string]bool{}
		for _, version := range ccVersions {
			reqs := ccLogRequestsIn(t, filepath.Join(genaiFixtureRoot, version, scenario))
			setResourceAttr(reqs, otlpAttrCapturePrompts, "true")
			events, _, _ := mapRecorded(t, reqs)
			shapes[version] = mappedShape(events)
		}
		compared++
		for sign, pair := range map[string][2]map[string]bool{
			"+": {shapes[ccVersionNew], shapes[ccVersionOld]}, "-": {shapes[ccVersionOld], shapes[ccVersionNew]},
		} {
			for item := range pair[0] {
				if pair[1][item] {
					continue
				}
				name := scenario + " " + sign + item
				if ccShapeDifferences[name] == "" {
					t.Errorf("%s: not in ccShapeDifferences", name)
				}
				used[name] = true
			}
		}
	}
	if compared == 0 {
		t.Fatal("no scenario is recorded on both versions")
	}
	for name := range ccShapeDifferences {
		if !used[name] {
			t.Errorf("ccShapeDifferences explains %q, which does not differ", name)
		}
	}
}

// recordedUsage sums a scenario's own token and cost metrics, by token
// type, and tells whether it has any.
func recordedUsage(t *testing.T, dir string) (tokens map[string]float64, cost float64, found bool) {
	t.Helper()
	tokens = map[string]float64{}
	for _, r := range recordedRequests(t, dir) {
		if r.path != "/v1/metrics" {
			continue
		}
		req := &colmetrics.ExportMetricsServiceRequest{}
		decodeRecorded(t, r, req)
		for _, rm := range req.GetResourceMetrics() {
			for _, sm := range rm.GetScopeMetrics() {
				for _, m := range sm.GetMetrics() {
					name := m.GetName()
					if name != "claude_code.token.usage" && name != "claude_code.cost.usage" {
						continue
					}
					if m.GetSum().GetAggregationTemporality() != metricspb.AggregationTemporality_AGGREGATION_TEMPORALITY_DELTA {
						t.Fatalf("%s: %s is not a delta sum", dir, name)
					}
					found = true
					for _, p := range m.GetSum().GetDataPoints() {
						v := p.GetAsDouble() + float64(p.GetAsInt())
						if name == "claude_code.cost.usage" {
							cost += v
						} else {
							tokens[newOTLPAttrs(p.GetAttributes()).text("type")] += v
						}
					}
				}
			}
		}
	}
	return tokens, cost, found
}

// The tokens and cost of the model calls a scenario maps to are the ones
// Claude Code's own metrics count, which the dialect does not read.
func TestClaudeCodeCallsEqualItsMetrics(t *testing.T) {
	checked := 0
	for _, dir := range ccScenarioDirs(t) {
		events, _, _ := mapRecorded(t, ccLogRequestsIn(t, dir))
		calls := ofType(events, "post_call")
		tokens, cost, found := recordedUsage(t, dir)
		if !found {
			if scenario := filepath.Base(dir); len(calls) != 0 && scenario != startupChecksScenario && scenario != backgroundCallsScenario {
				t.Errorf("%s has model calls and no usage metrics", dir)
			}
			continue
		}
		checked++
		got, gotCost := map[string]float64{}, 0.0
		for _, e := range calls {
			read, written := num(t, e.P, "tokens_cache_read"), num(t, e.P, "tokens_cache_creation")
			got["input"] += num(t, e.P, "tokens_input") - read - written
			got["output"] += num(t, e.P, "tokens_output")
			got["cacheRead"] += read
			got["cacheCreation"] += written
			gotCost += num(t, e.P, "cost_reported")
		}
		for kind := range got {
			if got[kind] != tokens[kind] {
				t.Errorf("%s: %v %s tokens mapped, its metrics count %v", dir, got[kind], kind, tokens[kind])
			}
		}
		if len(calls) == 0 || math.Abs(gotCost-cost) > 1e-9 {
			t.Errorf("%s: %d calls cost %v, its metrics count %v", dir, len(calls), gotCost, cost)
		}
	}
	if checked < 2 {
		t.Fatalf("only %d scenarios have usage metrics", checked)
	}
}

// oneRecord is an export with a single record, under the resource and
// scope of req.
func oneRecord(req *collogs.ExportLogsServiceRequest, rec *logspb.LogRecord) *collogs.ExportLogsServiceRequest {
	rl := req.GetResourceLogs()[0]
	return &collogs.ExportLogsServiceRequest{ResourceLogs: []*logspb.ResourceLogs{{
		Resource:  rl.GetResource(),
		ScopeLogs: []*logspb.ScopeLogs{{Scope: rl.GetScopeLogs()[0].GetScope(), LogRecords: []*logspb.LogRecord{rec}}},
	}}}
}

// A start-up check, answered or failed, maps to nothing: it is counted as
// rejected without a session being read, so it opens none. The
// conversation after it starts its session at its own first record.
func TestClaudeCodeStartupChecksAreNotCalls(t *testing.T) {
	reqs := newRequests(t, startupChecksScenario)
	seen := map[string]bool{}
	for _, rec := range recordsOf(reqs[:1]) {
		a := newOTLPAttrs(rec.GetAttributes())
		name, source := a.text("event.name"), a.text("query_source")
		seen[name+" "+source] = true
		store := newFakeStore()
		m := recordedDialect(store, reqs).MapLogs(context.Background(), oneRecord(reqs[0], rec))
		want := fmt.Sprintf(`1 log record not used: "claude_code.%s" of a start-up check (%q) is not mapped (1)`, name, source)
		if len(m.Events) != 0 || m.Rejected != 1 || m.Message != want {
			t.Errorf("%s %s: %d events, %d rejected %q", name, source, len(m.Events), m.Rejected, m.Message)
		}
		if store.lookups() != 0 {
			t.Errorf("%s %s: a session was read", name, source)
		}
	}
	for _, name := range []string{ccAPIRequest, ccAPIError} {
		for _, source := range []string{"model_validation", "quota_check", "verify_api_key"} {
			if !seen[name+" "+source] {
				t.Errorf("no %s of %s in the scenario", name, source)
			}
		}
	}

	events, _, _ := mapRecorded(t, reqs)
	if want := []string{"session_start", "pre_call", "post_call"}; !slices.Equal(eventTypes(events), want) {
		t.Fatalf("the scenario maps to %v, want %v", eventTypes(events), want)
	}
	start, _ := time.Parse(time.RFC3339Nano, events[0].P["timestamp"].(string))
	prompt, _ := time.Parse(time.RFC3339Nano, events[1].P["timestamp"].(string))
	if !start.Equal(prompt.Add(-otlpSessionStartLead)) {
		t.Errorf("the session starts at %v, its prompt is of %v", start, prompt)
	}
}

// request_status says how a reply ended. Whatever it says the call stays
// a post_call with its tokens and cost.
func TestClaudeCodeReplyCutShort(t *testing.T) {
	outcomes := func(events []mappedEvent) (out []string) {
		for _, e := range ofType(events, "post_call") {
			s := e.P["streaming"].(map[string]any)
			outcome := fmt.Sprint(s["final_outcome"])
			if reason, ok := s["abort_reason"]; ok {
				outcome += " " + fmt.Sprint(reason)
			}
			out = append(out, outcome)
			if num(t, e.P, "tokens_output") <= 0 || num(t, e.P, "cost_reported") <= 0 {
				t.Errorf("a call that ended %q has no tokens or no cost", outcome)
			}
		}
		return out
	}
	for scenario, want := range map[string][]string{
		"stream-broken-json":    {"aborted error_mid_stream", "completed"},
		"stream-cancelled-json": {"aborted client_aborted"},
		"call-overloaded-json":  {"completed"},
	} {
		events, _, _ := mapRecorded(t, newRequests(t, scenario))
		if got := outcomes(events); !slices.Equal(got, want) {
			t.Errorf("%s: calls ended %q, want %q", scenario, got, want)
		}
		if n := len(ofType(events, "llm_error")); n != 0 {
			t.Errorf("%s: %d llm_errors for a request Claude Code did not give up on", scenario, n)
		}
	}
	for status, want := range map[string]string{"": "completed", "truncated": "other"} {
		reqs := newRequests(t, "stream-cancelled-json")
		setAttr(recordNamed(t, reqs, ccAPIRequest), "request_status", strVal(status))
		events, _, _ := mapRecorded(t, reqs)
		if got := outcomes(events); !slices.Equal(got, []string{want}) {
			t.Errorf("request_status %q: ended %q, want %q", status, got, want)
		}
	}
}

// An api_error is terminal when the request it gave up on belongs to the
// conversation of its own session, and says which request it was.
func TestClaudeCodeTerminalError(t *testing.T) {
	const child = "aaf19f8280b5eed79"
	for _, c := range []struct {
		source, agentID string
		terminal        bool
	}{
		{"sdk", "", true},
		{"repl_main_thread", "", true},
		{"repl_main_thread:x", "", true},
		{"agent:builtin:x", child, true},
		{"agent:builtin:x", "", false},
		{"sdk", child, false},
		{"compact", "", false},
		{"compact", child, false},
		{"sdk_other", "", false},
		{"", "", false},
	} {
		reqs := newRequests(t, "call-gives-up-json")
		rec := recordNamed(t, reqs, ccAPIError)
		setAttr(rec, "query_source", strVal(c.source))
		if c.agentID != "" {
			setAttr(rec, "agent_id", strVal(c.agentID))
		}
		events, _, _ := mapRecorded(t, reqs)
		errs := ofType(events, "llm_error")
		if len(errs) != 1 {
			t.Fatalf("%+v: %v", c, eventTypes(events))
		}
		p := errs[0].P
		if got, set := p["terminal"]; set != c.terminal || (set && got != true) {
			t.Errorf("%+v: terminal %v (set %v)", c, got, set)
		}
		var want any
		if c.source != "" {
			want = map[string]any{"query_source": c.source}
		}
		if !reflect.DeepEqual(p["provider_metadata"], want) {
			t.Errorf("%+v: provider_metadata %v", c, p["provider_metadata"])
		}
		if num(t, p, "retry_attempt") != 2 || p["error"].(map[string]any)["error_type"] != "overloaded" {
			t.Errorf("%+v: %v", c, p)
		}
	}
}

// speed is in the event's vocabulary, effort as Claude Code names it; both
// are left out when absent, and cut rather than refused when too long.
func TestClaudeCodeSpeedAndEffort(t *testing.T) {
	long := strings.Repeat("x", maxOTLPNameBytes+1)
	cut := long[:maxOTLPNameBytes]
	for _, c := range []struct {
		speed, effort         string
		wantSpeed, wantEffort any
	}{
		{"normal", "high", "standard", "high"},
		{"fast", "xhigh", "fast", "xhigh"},
		{"turbo", "", "turbo", nil},
		{"", "low", nil, "low"},
		{long, long, cut, cut},
	} {
		reqs := newRequests(t, "stream-cancelled-json")
		rec := recordNamed(t, reqs, ccAPIRequest)
		for key, value := range map[string]string{"speed": c.speed, "effort": c.effort} {
			dropAttr(rec, key)
			if value != "" {
				setAttr(rec, key, strVal(value))
			}
		}
		events, _, _ := mapRecorded(t, reqs)
		p := ofType(events, "post_call")[0].P
		if p["speed"] != c.wantSpeed || p["effort"] != c.wantEffort {
			t.Errorf("speed %.10q, effort %.10q: mapped to %v, %v", c.speed, c.effort, p["speed"], p["effort"])
		}
	}

	// As recorded: a model with effort levels at --effort high, and one
	// without.
	for scenario, want := range map[string]any{"effort-json": "high", "bash-protobuf-gzip": nil} {
		events, _, _ := mapRecorded(t, newRequests(t, scenario))
		for _, e := range ofType(events, "post_call") {
			if e.P["effort"] != want || e.P["speed"] != "standard" {
				t.Errorf("%s: effort %v, speed %v", scenario, e.P["effort"], e.P["speed"])
			}
		}
	}
}

// The model served is the record's own when that names a Claude model, so
// a dated id stays; canonical_model stands in for a name that does not.
func TestClaudeCodeServedModel(t *testing.T) {
	for _, c := range []struct{ model, canonical, want string }{
		{"claude-haiku-4-5-20251001", "claude-haiku-4-5", "claude-haiku-4-5-20251001"},
		{"us.anthropic.Claude-opus-5-6-v1:0", "claude-opus-5-6", "us.anthropic.Claude-opus-5-6-v1:0"},
		{"prod-deployment", "claude-opus-5-6", "claude-opus-5-6"},
		{"arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/abc", "claude-sonnet-4-6", "claude-sonnet-4-6"},
		{"prod-deployment", "", "prod-deployment"},
		{"prod-deployment", strings.Repeat("m", maxOTLPNameBytes+1), strings.Repeat("m", maxOTLPNameBytes)},
	} {
		reqs := newRequests(t, "stream-cancelled-json")
		rec := recordNamed(t, reqs, ccAPIRequest)
		setAttr(rec, "model", strVal(c.model))
		dropAttr(rec, "canonical_model")
		if c.canonical != "" {
			setAttr(rec, "canonical_model", strVal(c.canonical))
		}
		events, _, _ := mapRecorded(t, reqs)
		calls := ofType(events, "post_call")
		if len(calls) != 1 {
			t.Fatalf("%s: %v", c.model, eventTypes(events))
		}
		p := calls[0].P
		if p["model"] != c.model || p["model_requested"] != c.model || p["model_served"] != c.want {
			t.Errorf("%s (canonical %.30s): model %v, requested %v, served %v",
				c.model, c.canonical, p["model"], p["model_requested"], p["model_served"])
		}
	}

	// The recorded model without effort levels has both forms.
	events, _, _ := mapRecorded(t, newRequests(t, "bash-protobuf-gzip"))
	for _, e := range ofType(events, "post_call") {
		if e.P["model_served"] != "claude-haiku-4-5-20251001" {
			t.Errorf("served %v, want the dated id", e.P["model_served"])
		}
	}
}

// setServiceName gives every resource of the requests a service.name.
func setServiceName(reqs []*collogs.ExportLogsServiceRequest, name string) {
	for _, req := range reqs {
		for _, rl := range req.GetResourceLogs() {
			for _, kv := range rl.GetResource().GetAttributes() {
				if kv.GetKey() == "service.name" {
					kv.Value = strVal(name)
				}
			}
		}
	}
}

// Claude Code is recognised by its scope whatever its service.name says. A
// name its user chose is the flavor unless flightdeck.flavor is set, and
// the version is the scope's, not the Desktop app's.
func TestClaudeCodeRecognisedByScope(t *testing.T) {
	long := strings.Repeat("n", maxOTLPNameBytes+1)
	for _, c := range []struct{ service, flavor, want string }{
		{"claude-code", "", "claude-code"},
		{"claude-code-desktop", "", "claude-code"},
		{"unknown_service:node", "", "claude-code"},
		{" ", "", "claude-code"},
		{"my-agent", "", "my-agent"},
		{"my-agent", "team-a", "team-a"},
		{long, "", long[:maxOTLPNameBytes]},
	} {
		reqs := newRequests(t, "effort-json")
		setServiceName(reqs, c.service)
		if c.flavor != "" {
			setResourceAttr(reqs, otlpAttrFlavor, c.flavor)
		}
		for _, req := range reqs {
			for _, kv := range req.ResourceLogs[0].Resource.Attributes {
				if kv.Key == "service.version" {
					kv.Value = strVal("1.9.0") // the Desktop app's
				}
			}
		}
		router := NewOTLPRouter(recordedDialect(newFakeStore(), reqs), &fakeStager{})
		calls := 0
		for _, req := range reqs {
			m := router.MapLogs(routerCtx(), req)
			if m.Published != nil {
				m.Published()
			}
			for _, ev := range m.Events {
				var p map[string]any
				if err := json.Unmarshal(ev.Payload, &p); err != nil {
					t.Fatal(err)
				}
				if p["flavor"] != c.want {
					t.Errorf("service %.20q, flavor %q: %s has flavor %v", c.service, c.flavor, ev.EventType, p["flavor"])
				}
				switch ev.EventType {
				case "post_call":
					calls++
				case "session_start":
					if got := p["context"].(map[string]any)["claude_code_version"]; got != "2.1.358" || p["sensor_version"] != "2.1.358" {
						t.Errorf("service %.20q: version %v, sensor_version %v", c.service, got, p["sensor_version"])
					}
				}
			}
		}
		if calls != 2 {
			t.Errorf("service %.20q: %d model calls, want 2", c.service, calls)
		}
	}

	// A scope without a version leaves the resource's.
	reqs := newRequests(t, "effort-json")
	for _, req := range reqs {
		req.ResourceLogs[0].ScopeLogs[0].Scope.Version = ""
	}
	events, _, _ := mapRecorded(t, reqs)
	if events[0].P["sensor_version"] != "2.1.358" {
		t.Errorf("sensor_version %v without a scope version", events[0].P["sensor_version"])
	}
}

// What is not Claude Code is refused by the router with its source or its
// scope named: Cowork under a Claude Code scope by its source, and any
// other scope by the scope, whatever service.name it comes with. A
// framework's scope is the framework's, Cowork's service.name included.
func TestRouterRefusesWhatIsNotClaudeCode(t *testing.T) {
	stager := &fakeStager{}
	router := newTestRouter(stager)

	cowork := ccLogRequests(t, "bash-json-prompts")[2]
	foreign := proto.Clone(cowork).(*collogs.ExportLogsServiceRequest)
	setServiceName([]*collogs.ExportLogsServiceRequest{cowork}, "cowork")
	foreign.ResourceLogs[0].ScopeLogs[0].Scope.Name = "io.other"
	coworkScope := proto.Clone(cowork).(*collogs.ExportLogsServiceRequest)
	coworkScope.ResourceLogs[0].ScopeLogs[0].Scope.Name = "com.anthropic.cowork.events"
	for want, req := range map[string]*collogs.ExportLogsServiceRequest{
		`3 log records not used: source "cowork" is not mapped (3)`:                     cowork,
		`3 log records not used: scope "io.other" is not mapped (3)`:                    foreign,
		`3 log records not used: scope "com.anthropic.cowork.events" is not mapped (3)`: coworkScope,
	} {
		if m := router.MapLogs(routerCtx(), req); len(m.Events) != 0 || m.Rejected != 3 || m.Message != want {
			t.Errorf("%d events, %d rejected %q, want %q", len(m.Events), m.Rejected, m.Message, want)
		}
	}

	spans := func(service, scope string) *coltrace.ExportTraceServiceRequest {
		return &coltrace.ExportTraceServiceRequest{ResourceSpans: []*tracepb.ResourceSpans{{
			Resource: resourceWith("service.name", service),
			ScopeSpans: []*tracepb.ScopeSpans{{
				Scope: &commonpb.InstrumentationScope{Name: scope},
				Spans: []*tracepb.Span{genaiSpan(traceID(1), spanIDb(1), "invoke_agent", "a")},
			}},
		}}}
	}
	for _, c := range []struct{ service, scope, want string }{
		{"cowork", "com.anthropic.claude_code.tracing", `1 span not used: source "cowork" is not mapped`},
		{"my-agent", "com.anthropic.claude_code.tracing", `1 span not used: source "my-agent" is not mapped`},
		{"claude-code", "io.other", `1 span not used: scope "io.other" is not mapped (1)`},
		{"claude-code", "pydantic-ai", ""},
		{"cowork", "io.other", `1 span not used: scope "io.other" is not mapped (1)`},
		{"cowork", "pydantic-ai", ""},
	} {
		m := router.MapTraces(routerCtx(), spans(c.service, c.scope))
		if m.Message != c.want || (m.Stage != nil) != (c.want == "") {
			t.Errorf("%s under %s: %q, staged %v", c.service, c.scope, m.Message, m.Stage != nil)
		}
	}
}

// OTEL_LOG_TOOL_NAMES names an MCP call's server and tool without its
// input, and OTEL_RESOURCE_INCLUDE_HOST the host.
func TestClaudeCodeToolNamesWithoutDetails(t *testing.T) {
	reqs := newRequests(t, "tool-names-json")
	setResourceAttr(reqs, otlpAttrCapturePrompts, "true")
	events, _, _ := mapRecorded(t, reqs)
	calls := ofType(events, "mcp_tool_call")
	if len(calls) != 1 {
		t.Fatalf("%v", eventTypes(events))
	}
	p := calls[0].P
	if p["server_name"] != "flightdeck-mcp-reference" || p["tool_name"] != "echo" || p["has_content"] != false {
		t.Errorf("mcp_tool_call %v", p)
	}
	if p["hostname"] != "host" {
		t.Errorf("hostname %v, want the resource's", p["hostname"])
	}
}

// A prompt sent while a tool runs is a prompt: one pre_call per record.
func TestClaudeCodeMidTurnPrompt(t *testing.T) {
	reqs := newRequests(t, "effort-json")
	mid := proto.Clone(recordNamed(t, reqs, ccUserPrompt)).(*logspb.LogRecord)
	setAttr(mid, "delivery.mode", strVal("mid_turn"))
	setAttr(mid, "event.sequence", strVal("900"))
	scope := reqs[1].ResourceLogs[0].ScopeLogs[0]
	scope.LogRecords = append(scope.LogRecords, mid)
	events, _, _ := mapRecorded(t, reqs)
	ids := map[any]bool{}
	for _, e := range ofType(events, "pre_call") {
		ids[e.P["id"]] = true
	}
	if len(ids) != 2 {
		t.Errorf("%d pre_calls with ids of their own, want 2: %v", len(ids), slices.Collect(maps.Keys(ids)))
	}
}
