package handlers

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	"github.com/flightdeckhq/flightdeck/ingestion/internal/genai"
	collogs "go.opentelemetry.io/proto/slim/otlp/collector/logs/v1"
	colmetrics "go.opentelemetry.io/proto/slim/otlp/collector/metrics/v1"
	coltrace "go.opentelemetry.io/proto/slim/otlp/collector/trace/v1"
	commonpb "go.opentelemetry.io/proto/slim/otlp/common/v1"
	logspb "go.opentelemetry.io/proto/slim/otlp/logs/v1"
	resourcepb "go.opentelemetry.io/proto/slim/otlp/resource/v1"
)

// otlpMetricsReason is why every metric data point is counted as
// rejected: the GenAI frameworks' metrics total the usage their spans
// already report, and Claude Code's its log records', so mapping them
// would count it twice. Claude Code's metrics keep that dialect's own
// reason.
const otlpMetricsReason = "metrics repeat span usage"

// OTLPRouter maps each resource of an export request by the dialect its
// instrumentation scope names: Claude Code (a scope under
// com.anthropic.claude_code) through the Claude Code dialect, unchanged
// and matched first, since its own claude_code.tool spans carry a GenAI
// operation name; a resource carrying one of the recorded GenAI scopes
// through the GenAI dialect, which stages its spans (and Google ADK's
// details log records) for the assembler; and any other resource counted
// as rejected, its scope named.
//
// It is also where the server's own setting is applied: with content off
// (WithContentOff) it removes the capture declaration from every resource
// before a dialect reads it, so no dialect knows the setting.
// ARCHITECTURE.md (OTLP ingest > Dialects and > Content) is the contract.
type OTLPRouter struct {
	claudeCode OTLPDialect
	stager     GenAIStager
	contentOff bool
}

// RouterOption configures an OTLPRouter.
type RouterOption func(*OTLPRouter)

// WithContentOff keeps no content from any OTLP source, whatever its
// exporter declares.
func WithContentOff() RouterOption {
	return func(r *OTLPRouter) { r.contentOff = true }
}

// NewOTLPRouter returns the router over the Claude Code dialect and the
// GenAI staging store.
func NewOTLPRouter(claudeCode OTLPDialect, stager GenAIStager, opts ...RouterOption) *OTLPRouter {
	r := &OTLPRouter{claudeCode: claudeCode, stager: stager}
	for _, opt := range opts {
		opt(r)
	}
	return r
}

// otlpSource is an agent with a dialect of its own and how a resource is
// recognised as its.
type otlpSource struct {
	name    string
	matches func(*resourcepb.Resource, []*commonpb.InstrumentationScope) bool
}

// sourceClaudeCode names Claude Code in the source table.
const sourceClaudeCode = "claude_code"

// otlpSources are matched in order, before the GenAI frameworks' scopes.
var otlpSources = []otlpSource{
	{name: sourceClaudeCode, matches: isClaudeCodeResource},
}

// ownDialect is the name of the source with a dialect of its own that a
// resource belongs to, "" when there is none.
func ownDialect(res *resourcepb.Resource, scopes []*commonpb.InstrumentationScope) string {
	for _, s := range otlpSources {
		if s.matches(res, scopes) {
			return s.name
		}
	}
	return ""
}

// Sources names every source the router maps: the ones with a dialect of
// their own, then the GenAI frameworks.
func (r *OTLPRouter) Sources() []string {
	var out []string
	for _, s := range otlpSources {
		out = append(out, s.name)
	}
	return append(out, genai.Labels()...)
}

// withhold applies the server's setting to one resource: with content off
// it removes every occurrence of the capture declaration (a key sent twice
// keeps its first value, so leaving one could turn capture on) and reports
// whether the resource had declared capture. With content on it does
// nothing.
func (r *OTLPRouter) withhold(res *resourcepb.Resource) bool {
	if !r.contentOff || res == nil {
		return false
	}
	declared := newOTLPAttrs(res.GetAttributes()).declaresCapture()
	res.Attributes = slices.DeleteFunc(res.GetAttributes(), func(kv *commonpb.KeyValue) bool {
		return kv.GetKey() == otlpAttrCapturePrompts
	})
	return declared
}

// withContentWithheld adds to a mapping the n records whose content was
// withheld, and the warning that tells the exporter.
func withContentWithheld(m OTLPMapping, n int64, record string) OTLPMapping {
	if n == 0 {
		return m
	}
	if n != 1 {
		record += "s"
	}
	m.ContentWithheld = n
	m.Message = joinOTLPMessages(m.Message,
		fmt.Sprintf("content not stored: content capture is off on this server (%d %s asked for it)", n, record))
	return m
}

// isClaudeCodeResource reports a resource with a scope of Claude Code's.
// Its service.name is not asked: Claude Desktop and Agent SDK apps send
// their own. The dialect refuses the one product that is not Claude Code
// (coworkServiceName), so its answer names the source.
func isClaudeCodeResource(_ *resourcepb.Resource, scopes []*commonpb.InstrumentationScope) bool {
	for _, sc := range scopes {
		if strings.HasPrefix(sc.GetName(), claudeCodeScopePrefix) {
			return true
		}
	}
	return false
}

func scopeNotMapped(scope string) string {
	return fmt.Sprintf("scope %q is not mapped", truncateUTF8(scope, maxEchoedOTLPSourceBytes))
}

// MapLogs maps Claude Code's log records through its dialect and stages
// Google ADK's gen_ai.client.inference.operation.details records; ADK's
// other records, the other scopes of a GenAI resource and every other
// resource are counted as rejected.
func (r *OTLPRouter) MapLogs(ctx context.Context, req *collogs.ExportLogsServiceRequest) OTLPMapping {
	token, hasToken := otlpToken(ctx)
	rejected := newRejectionSet()
	cc := &collogs.ExportLogsServiceRequest{}
	g := newGenAIRequest(token, "log record")
	var withheld int64
	for _, rl := range req.GetResourceLogs() {
		if r.withhold(rl.GetResource()) {
			for _, sl := range rl.GetScopeLogs() {
				withheld += int64(len(sl.GetLogRecords()))
			}
		}
		scopes := make([]*commonpb.InstrumentationScope, 0, len(rl.GetScopeLogs()))
		for _, sl := range rl.GetScopeLogs() {
			scopes = append(scopes, sl.GetScope())
		}
		if ownDialect(rl.GetResource(), scopes) == sourceClaudeCode {
			cc.ResourceLogs = append(cc.ResourceLogs, rl)
			continue
		}
		src, scope, recognised := genai.Recognize(scopes)
		if !recognised || !hasToken {
			for _, sl := range rl.GetScopeLogs() {
				rejected.add(scopeNotMapped(sl.GetScope().GetName()), int64(len(sl.GetLogRecords())))
			}
			continue
		}
		res := newGenAIResource(src, scope, rl.GetResource().GetAttributes())
		for _, sl := range rl.GetScopeLogs() {
			s, ok := genai.SourceForScope(sl.GetScope().GetName())
			if !ok || s.Label != genai.LabelGoogleADK {
				rejected.add(scopeNotMapped(sl.GetScope().GetName()), int64(len(sl.GetLogRecords())))
				continue
			}
			for _, lr := range sl.GetLogRecords() {
				r.stageLog(g, rejected, res, sl.GetScope(), lr)
			}
		}
	}
	m := r.merge(ctx, g, rejected, "log record", len(cc.GetResourceLogs()) > 0,
		func(ctx context.Context) OTLPMapping { return r.claudeCode.MapLogs(ctx, cc) })
	return withContentWithheld(m, withheld, "log record")
}

func (r *OTLPRouter) stageLog(g *genaiRequest, rejected *rejectionSet, res genaiResource, scope *commonpb.InstrumentationScope, lr *logspb.LogRecord) {
	if !genai.IsADKDetails(lr) {
		name := lr.GetEventName()
		if name == "" {
			name = newOTLPAttrs(lr.GetAttributes()).text("event.name")
		}
		rejected.add(fmt.Sprintf("Google ADK log record %q is not mapped",
			truncateUTF8(name, maxEchoedOTLPSourceBytes)), 1)
		return
	}
	trace, f, err := genai.LogFact(scope, lr)
	if err != nil || !placeable(trace, f) {
		rejected.add(genai.ErrRecordIDs.Error(), 1)
		return
	}
	var content json.RawMessage
	if res.capture {
		content = genai.LogContent(lr)
	}
	g.add(trace, res, f, content)
}

// MapTraces stages every span of a resource carrying a recognised GenAI
// scope, the spans of its other scopes included (a framework's spans
// nest those of the provider SDK it calls); Claude Code's spans go to
// its dialect, which counts them as rejected; every other resource's
// spans are counted as rejected.
func (r *OTLPRouter) MapTraces(ctx context.Context, req *coltrace.ExportTraceServiceRequest) OTLPMapping {
	token, hasToken := otlpToken(ctx)
	rejected := newRejectionSet()
	cc := &coltrace.ExportTraceServiceRequest{}
	g := newGenAIRequest(token, "span")
	var withheld int64
	for _, rs := range req.GetResourceSpans() {
		if r.withhold(rs.GetResource()) {
			for _, ss := range rs.GetScopeSpans() {
				withheld += int64(len(ss.GetSpans()))
			}
		}
		scopes := make([]*commonpb.InstrumentationScope, 0, len(rs.GetScopeSpans()))
		for _, ss := range rs.GetScopeSpans() {
			scopes = append(scopes, ss.GetScope())
		}
		if ownDialect(rs.GetResource(), scopes) == sourceClaudeCode {
			cc.ResourceSpans = append(cc.ResourceSpans, rs)
			continue
		}
		src, scope, recognised := genai.Recognize(scopes)
		if !recognised || !hasToken {
			for _, ss := range rs.GetScopeSpans() {
				rejected.add(scopeNotMapped(ss.GetScope().GetName()), int64(len(ss.GetSpans())))
			}
			continue
		}
		res := newGenAIResource(src, scope, rs.GetResource().GetAttributes())
		for _, ss := range rs.GetScopeSpans() {
			for _, sp := range ss.GetSpans() {
				trace, f, err := genai.SpanFact(ss.GetScope(), sp)
				if err != nil || !placeable(trace, f) {
					rejected.add(genai.ErrRecordIDs.Error(), 1)
					continue
				}
				// Content is read only from a resource that declares
				// capture; without it nothing of the span's content
				// leaves the request.
				var content json.RawMessage
				if res.capture {
					f = genai.MarkProviderError(f, sp)
					content = genai.SpanContent(f, sp)
				}
				g.add(trace, res, f, content)
			}
		}
	}
	m := r.merge(ctx, g, rejected, "span", len(cc.GetResourceSpans()) > 0,
		func(ctx context.Context) OTLPMapping { return r.claudeCode.MapTraces(ctx, cc) })
	return withContentWithheld(m, withheld, "span")
}

// MapMetrics counts every data point as rejected: Claude Code's through
// its dialect, unchanged; every other source's because metrics repeat
// the usage spans report.
func (r *OTLPRouter) MapMetrics(ctx context.Context, req *colmetrics.ExportMetricsServiceRequest) OTLPMapping {
	rejected := newRejectionSet()
	cc := &colmetrics.ExportMetricsServiceRequest{}
	for _, rm := range req.GetResourceMetrics() {
		scopes := make([]*commonpb.InstrumentationScope, 0, len(rm.GetScopeMetrics()))
		for _, sm := range rm.GetScopeMetrics() {
			scopes = append(scopes, sm.GetScope())
		}
		if ownDialect(rm.GetResource(), scopes) == sourceClaudeCode {
			cc.ResourceMetrics = append(cc.ResourceMetrics, rm)
			continue
		}
		var n int64
		for _, sm := range rm.GetScopeMetrics() {
			for _, m := range sm.GetMetrics() {
				n += countDataPoints(m)
			}
		}
		rejected.add(otlpMetricsReason, n)
	}
	m := OTLPMapping{}
	if len(cc.GetResourceMetrics()) > 0 {
		m = r.claudeCode.MapMetrics(ctx, cc)
	}
	m.Rejected += rejected.total
	m.Message = joinOTLPMessages(m.Message, rejected.message("data point"))
	return m
}

// merge combines the Claude Code part of a request with its GenAI part.
// The budget is checked for the GenAI records before the Claude Code
// dialect does any costly work, and that dialect's own check is handed
// the GenAI units as well, so the request is refused (413 or 429) as a
// whole, having read and staged nothing. A Claude Code refusal or
// failure ends the request with nothing staged.
func (r *OTLPRouter) merge(
	ctx context.Context,
	g *genaiRequest,
	rejected *rejectionSet,
	record string,
	hasClaudeCode bool,
	mapClaudeCode func(context.Context) OTLPMapping,
) OTLPMapping {
	if refusal := otlpBudgetCheck(ctx, g.units); refusal != nil {
		return OTLPMapping{Refused: refusal}
	}
	m := OTLPMapping{}
	if hasClaudeCode {
		extra := g.units
		ccCtx := withOTLPBudget(ctx, func(events int) *OTLPRefusal { return otlpBudgetCheck(ctx, events+extra) })
		m = mapClaudeCode(ccCtx)
		if m.Refused != nil || m.Err != nil {
			return m
		}
	}
	m.Rejected += rejected.total
	m.Message = joinOTLPMessages(m.Message, rejected.message(record))
	m.Stage, m.StagedUnits = g.mapping(r.stager)
	return m
}
