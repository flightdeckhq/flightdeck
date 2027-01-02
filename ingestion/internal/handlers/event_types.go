package handlers

import (
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"strings"
)

// wireEvent is an event as the worker decodes it: the fields and Go types
// of its EventPayload (workers/internal/consumer), without the two the
// worker sets itself. The worker terminates a message that does not
// decode, so checkFieldTypes decodes each body into this type first and
// the client is told. It is a copy because the worker's package cannot be
// imported from here; a test builds the worker's types from its source
// and fails when a value the worker cannot decode is accepted, and
// another when the field names differ.
type wireEvent struct {
	ID                     string               `json:"id"`
	SessionID              string               `json:"session_id"`
	Flavor                 string               `json:"flavor"`
	AgentType              string               `json:"agent_type"`
	AgentID                string               `json:"agent_id"`
	AgentName              string               `json:"agent_name"`
	ClientType             string               `json:"client_type"`
	User                   string               `json:"user"`
	Hostname               string               `json:"hostname"`
	EventType              string               `json:"event_type"`
	Host                   string               `json:"host"`
	Framework              string               `json:"framework"`
	Model                  string               `json:"model"`
	TokensInput            *int                 `json:"tokens_input"`
	TokensOutput           *int                 `json:"tokens_output"`
	TokensTotal            *int                 `json:"tokens_total"`
	TokensCacheRead        *int64               `json:"tokens_cache_read"`
	TokensCacheCreation    *int64               `json:"tokens_cache_creation"`
	TokensReasoning        *int64               `json:"tokens_reasoning"`
	ModelRequested         string               `json:"model_requested"`
	ModelServed            string               `json:"model_served"`
	Provider               string               `json:"provider"`
	BillingMode            string               `json:"billing_mode"`
	CostReported           *float64             `json:"cost_reported"`
	CostSource             string               `json:"cost_source"`
	TokensCacheCreation1h  *int64               `json:"tokens_cache_creation_1h"`
	ServiceTier            string               `json:"service_tier"`
	Speed                  string               `json:"speed"`
	InferenceGeo           string               `json:"inference_geo"`
	InferenceScope         string               `json:"inference_scope"`
	ServerToolUse          map[string]int64     `json:"server_tool_use"`
	StopReason             string               `json:"stop_reason"`
	Effort                 string               `json:"effort"`
	TokensUsedSess         int                  `json:"tokens_used_session"`
	TokenLimitSess         *int                 `json:"token_limit_session"`
	LatencyMs              *int                 `json:"latency_ms"`
	ToolName               *string              `json:"tool_name"`
	ToolUseID              string               `json:"tool_use_id"`
	HasContent             bool                 `json:"has_content"`
	Content                json.RawMessage      `json:"content"`
	CapturePrompts         bool                 `json:"capture_prompts"`
	Timestamp              string               `json:"timestamp"`
	DirectiveName          string               `json:"directive_name"`
	DirectiveAction        string               `json:"directive_action"`
	DirectiveStatus        string               `json:"directive_status"`
	Result                 json.RawMessage      `json:"result"`
	Error                  json.RawMessage      `json:"error"`
	DurationMs             *int64               `json:"duration_ms"`
	Streaming              json.RawMessage      `json:"streaming"`
	Source                 string               `json:"source"`
	ThresholdPct           *int                 `json:"threshold_pct"`
	TokensUsed             *int64               `json:"tokens_used"`
	TokenLimit             *int64               `json:"token_limit"`
	FromModel              string               `json:"from_model"`
	ToModel                string               `json:"to_model"`
	IntendedModel          string               `json:"intended_model"`
	Reason                 string               `json:"reason"`
	Context                map[string]any       `json:"context"`
	TokenID                string               `json:"token_id"`
	TokenName              string               `json:"token_name"`
	ServerName             string               `json:"server_name"`
	Transport              string               `json:"transport"`
	Count                  *int                 `json:"count"`
	Arguments              json.RawMessage      `json:"arguments"`
	ResourceURI            string               `json:"resource_uri"`
	ContentBytes           *int64               `json:"content_bytes"`
	MimeType               string               `json:"mime_type"`
	PromptName             string               `json:"prompt_name"`
	Rendered               json.RawMessage      `json:"rendered"`
	MCPServer              json.RawMessage      `json:"mcp_server"`
	ParentSessionID        string               `json:"parent_session_id"`
	AgentRole              string               `json:"agent_role"`
	IncomingMessage        *wireSubagentMessage `json:"incoming_message"`
	OutgoingMessage        *wireSubagentMessage `json:"outgoing_message"`
	State                  string               `json:"state"`
	ServerURL              string               `json:"server_url"`
	Fingerprint            string               `json:"fingerprint"`
	PolicyID               string               `json:"policy_id"`
	Scope                  string               `json:"scope"`
	DecisionPath           string               `json:"decision_path"`
	BlockOnUncertainty     *bool                `json:"block_on_uncertainty"`
	ServerURLCanonical     string               `json:"server_url_canonical"`
	FingerprintOld         string               `json:"fingerprint_old"`
	FingerprintNew         string               `json:"fingerprint_new"`
	NameOld                string               `json:"name_old"`
	NameNew                string               `json:"name_new"`
	DecidedAt              string               `json:"decided_at"`
	PermissionMode         string               `json:"permission_mode"`
	Signal                 string               `json:"signal"`
	SignalData             json.RawMessage      `json:"signal_data"`
	ProtocolVersion        json.RawMessage      `json:"protocol_version"`
	Version                string               `json:"version"`
	Capabilities           json.RawMessage      `json:"capabilities"`
	Instructions           string               `json:"instructions"`
	AttachedAt             string               `json:"attached_at"`
	PolicyDecision         json.RawMessage      `json:"policy_decision"`
	OriginatingEventID     string               `json:"originating_event_id"`
	OriginatingCallContext string               `json:"originating_call_context"`
	TurnID                 string               `json:"turn_id"`
	ItemNames              []string             `json:"item_names"`
	Truncated              bool                 `json:"truncated"`
	SensorVersion          string               `json:"sensor_version"`
	InterceptorVersions    map[string]string    `json:"interceptor_versions"`
	PolicySnapshot         map[string]any       `json:"policy_snapshot"`
	CloseReason            string               `json:"close_reason"`
	EndReason              string               `json:"end_reason"`
	PolicyActionsSummary   map[string]int       `json:"policy_actions_summary"`
	LastEventID            string               `json:"last_event_id"`
	PolicyDecisionAtAttach json.RawMessage      `json:"policy_decision_at_attach"`
	PolicyEntriesOrphaned  map[string]any       `json:"policy_entries_orphaned"`
	EstimatedVia           string               `json:"estimated_via"`
	ProviderMetadata       map[string]any       `json:"provider_metadata"`
	PolicyDecisionPre      json.RawMessage      `json:"policy_decision_pre"`
	PolicyDecisionPost     json.RawMessage      `json:"policy_decision_post"`
	OutputDimensions       map[string]int       `json:"output_dimensions"`
	RetryAttempt           *int                 `json:"retry_attempt"`
	Terminal               *bool                `json:"terminal"`
	DirectiveSessionIDs    []string             `json:"directive_session_ids"`
}

// wireSubagentMessage is an incoming_message or an outgoing_message as
// the worker decodes it, its SubagentMessage.
type wireSubagentMessage struct {
	Body         json.RawMessage `json:"body"`
	CapturedAt   string          `json:"captured_at"`
	HasContent   bool            `json:"has_content"`
	ContentBytes *int64          `json:"content_bytes"`
}

// checkFieldTypes refuses a body the worker could not decode. It runs the
// decoder the worker runs, so it agrees with the worker on every rule: an
// integer written with a fraction or an exponent does not decode, one
// that overflows does not, a repeated key is decoded each time, and null
// decodes into anything. It returns a message naming the first field that
// does not decode and what the field takes, never the value, or "".
func checkFieldTypes(body []byte) string {
	var event wireEvent
	err := json.Unmarshal(body, &event)
	if err == nil {
		return ""
	}
	var typeErr *json.UnmarshalTypeError
	if errors.As(err, &typeErr) {
		if name, t := declaredField(reflect.TypeFor[wireEvent](), typeErr.Field); t != nil {
			return fmt.Sprintf("%s must be %s", name, describeType(t))
		}
	}
	return "invalid JSON"
}

// declaredField is the field of the struct t that path, a decoder error's
// dotted path, leads to: its name as declared and its type. The path can
// go on into a map or a list, with a key or an index, and spells a name
// as the client did; the field that holds the map or the list is the one
// returned, so no key a client made up is repeated to it. The type is nil
// when the path names no field.
func declaredField(t reflect.Type, path string) (string, reflect.Type) {
	key, rest, _ := strings.Cut(path, ".")
	for i := range t.NumField() {
		name, field := jsonFieldName(t.Field(i)), t.Field(i).Type
		if foldName(name) != foldName(key) {
			continue
		}
		inner := field
		if inner.Kind() == reflect.Pointer {
			inner = inner.Elem()
		}
		if rest != "" && inner.Kind() == reflect.Struct {
			if sub, t := declaredField(inner, rest); t != nil {
				return name + "." + sub, t
			}
		}
		return name, field
	}
	return "", nil
}

// describeType says which JSON a field of type t takes.
func describeType(t reflect.Type) string {
	switch t.Kind() {
	case reflect.Pointer:
		return describeType(t.Elem())
	case reflect.String:
		return "a string"
	case reflect.Bool:
		return "a boolean"
	case reflect.Int, reflect.Int64:
		return "a 64-bit integer without a fraction or an exponent"
	case reflect.Float64:
		return "a number"
	case reflect.Slice:
		return "a list, each entry " + describeType(t.Elem())
	case reflect.Map:
		if t.Elem().Kind() == reflect.Interface {
			return "an object"
		}
		return "an object, each value " + describeType(t.Elem())
	}
	return "an object"
}

// jsonFieldNames are the JSON names of the struct t's fields.
func jsonFieldNames(t reflect.Type) []string {
	names := make([]string, 0, t.NumField())
	for i := range t.NumField() {
		names = append(names, jsonFieldName(t.Field(i)))
	}
	return names
}

func jsonFieldName(f reflect.StructField) string {
	name, _, _ := strings.Cut(f.Tag.Get("json"), ",")
	return name
}
