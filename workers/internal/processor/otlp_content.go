package processor

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"strings"

	"github.com/flightdeckhq/flightdeck/workers/internal/consumer"
	"github.com/flightdeckhq/flightdeck/workers/internal/logcap"
)

// With OTLP content turned off, the receiver publishes none, but events
// it accepted before the setting changed can still be on the bus, and a
// hook that reports beside an agent's telemetry declares its own capture.
// The rules here remove the content of every event whose session came
// over OTLP, before anything else in Process reads the event.

const (
	// telemetryOTLP is the context.telemetry value of a session that the
	// OTLP receiver started.
	telemetryOTLP = "otlp"
	// telemetryOTLPPrefix starts the value of a session with another
	// channel beside its telemetry (telemetryWithHooks).
	telemetryOTLPPrefix = telemetryOTLP + "+"
	// clientTypeOTLP and clientTypeSensor are the client types that
	// settle the question alone: every event of the first comes over
	// OTLP, none of the second does.
	clientTypeOTLP   = "otlp"
	clientTypeSensor = "flightdeck_sensor"
	// llmErrorTextSeparator ends the summary of an llm_error's
	// error_message; the provider's text follows it.
	llmErrorTextSeparator = ": "
)

// overOTLP reports whether a context.telemetry value names OTLP.
func overOTLP(telemetry string) bool {
	return telemetry == telemetryOTLP || strings.HasPrefix(telemetry, telemetryOTLPPrefix)
}

// withholdOTLPContent returns the event without its content when its
// session came over OTLP, and unchanged otherwise. An event with nothing
// to remove costs no read. It returns consumer.ErrRetryLater while the
// session's row cannot say yet; on the last delivery the budget allows,
// an unknown session or a failed read counts as OTLP, so the event is
// stored, without its content.
func (p *Processor) withholdOTLPContent(ctx context.Context, e consumer.EventPayload) (consumer.EventPayload, error) {
	stripped, changed := stripOTLPContent(e)
	if !changed {
		return e, nil
	}
	otlp, err := p.cameOverOTLP(ctx, e)
	if err != nil {
		if !e.FinalDelivery {
			return e, err
		}
		if !errors.Is(err, consumer.ErrRetryLater) {
			slog.Warn("could not read whether a session came over OTLP; storing its event without content",
				"err", logcap.Err(err), "event_type", logcap.EventType(e.EventType), "session_id", e.SessionID)
		}
		otlp = true
	}
	if !otlp {
		return e, nil
	}
	return stripped, nil
}

// cameOverOTLP decides whether the event's session came over OTLP: by
// its client type, by a session_start's own context, else by the context
// on the session's row. It returns consumer.ErrRetryLater when the row
// does not exist or its session_start has not been processed.
func (p *Processor) cameOverOTLP(ctx context.Context, e consumer.EventPayload) (bool, error) {
	switch e.ClientType {
	case clientTypeSensor:
		return false, nil
	case clientTypeOTLP:
		return true, nil
	}
	if e.EventType == "session_start" {
		telemetry, _ := e.Context["telemetry"].(string)
		return overOTLP(telemetry), nil
	}
	telemetry, known, err := p.w.SessionTelemetry(ctx, e.SessionID)
	if err != nil {
		return false, err
	}
	if !known {
		return false, consumer.ErrRetryLater
	}
	return overOTLP(telemetry), nil
}

// stripOTLPContent returns the event without everything the capture
// setting governs, and whether that removed anything. Names, ids, types
// and counts stay. The event passed in is not changed.
func stripOTLPContent(e consumer.EventPayload) (stripped consumer.EventPayload, changed bool) {
	if e.HasContent || !isAbsent(e.Content) {
		e.HasContent, e.Content = false, nil
		changed = true
	}
	if e.IncomingMessage != nil || e.OutgoingMessage != nil {
		e.IncomingMessage, e.OutgoingMessage = nil, nil
		changed = true
	}
	// A call's input and output, which MCP events carry: removed from any
	// event, since BuildEventExtra stores them whatever the type. Only a
	// directive_result's result is not content.
	if !isAbsent(e.Arguments) || !isAbsent(e.Rendered) {
		e.Arguments, e.Rendered = nil, nil
		changed = true
	}
	if e.EventType != "directive_result" && !isAbsent(e.Result) {
		e.Result = nil
		changed = true
	}
	if signalInputNeedsCaptureCheck(e) {
		e.SignalData = signalMetadataOnly(e.SignalData)
		changed = true
	}
	if e.EventType == "session_start" && e.CapturePrompts {
		e.CapturePrompts = false
		changed = true
	}
	if block, removed := stripErrorText(e.EventType, e.Error); removed {
		e.Error = block
		changed = true
	}
	return e, changed
}

// stripErrorText removes the text of an event's error block, keeping its
// other keys as they were sent, and reports whether there was any. A
// failed tool's message becomes the placeholder, a session_end's goes,
// and an llm_error keeps the summary in front of its text. An error that
// is not an object has no key to keep and is treated as text whole.
// Other event types' errors are not content.
func stripErrorText(eventType string, raw json.RawMessage) (json.RawMessage, bool) {
	key, left := "message", ""
	switch eventType {
	case "tool_call", "mcp_tool_call":
		left = RedactedToolErrorMessage
	case "session_end":
	case "llm_error":
		key = "error_message"
	default:
		return raw, false
	}
	if isAbsent(raw) {
		return raw, false
	}
	var block map[string]json.RawMessage
	if json.Unmarshal(raw, &block) != nil {
		return stringOrNothing(left), true
	}
	value, has := block[key]
	if !has || isAbsent(value) {
		return raw, false
	}
	var text string
	if json.Unmarshal(value, &text) == nil {
		if eventType == "llm_error" {
			left, _, _ = strings.Cut(text, llmErrorTextSeparator)
		}
		if text == left {
			return raw, false
		}
	}
	if left == "" {
		delete(block, key)
	} else {
		block[key] = stringOrNothing(left)
	}
	out, err := json.Marshal(block)
	if err != nil {
		return nil, true
	}
	return out, true
}

// stringOrNothing encodes s as a JSON string, or as an absent field when
// it is empty.
func stringOrNothing(s string) json.RawMessage {
	if s == "" {
		return nil
	}
	out, err := json.Marshal(s)
	if err != nil {
		return nil
	}
	return out
}
