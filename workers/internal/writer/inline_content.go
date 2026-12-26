package writer

import (
	"bytes"
	"encoding/json"
	"fmt"
	"maps"
	"regexp"
	"slices"
)

const (
	// RemovedText stands in events.payload for captured text that was
	// stored and has been taken out.
	RemovedText = "<removed>"
	// RedactedText stands there for text that was withheld because
	// capture is off, and so was never stored: it is no content.
	RedactedText = "<redacted>"
)

// ToolInputSignalMetadata are the signal_data keys of a signal about a
// tool call (IsToolInputSignal) that say what was asked, refused or run
// without quoting the call. Every other key (command, file_path, query,
// pattern, prompt, and truncated, which names cut ones) comes from the
// tool's input. The list names what may stay, so a key a newer client
// adds counts as content until it is listed here. The capture gate and
// RemoveInlineContent both read it.
var ToolInputSignalMetadata = []string{"tool_name", "tool_use_id", "reason", "mcp_server", "command_name", "command_source", "invoked_by"}

// ToolInputSignals are the session_signal signals whose signal_data can
// hold a tool's input: a permission prompt, a refused call, and a shell
// command a skill or command file runs. A test keeps this list and
// ToolInputSignalMetadata equal to tests/fixtures/session_signals.json,
// where a new signal is added first.
var ToolInputSignals = []string{"permission_requested", "permission_denied", "skill_command_requested"}

// IsToolInputSignal reports whether signal is one of ToolInputSignals.
func IsToolInputSignal(signal string) bool {
	return slices.Contains(ToolInputSignals, signal)
}

// IsMCPEventType reports whether eventType is one of the six MCP event
// types, whose captured content can be inline in events.payload.
func IsMCPEventType(eventType string) bool {
	switch eventType {
	case "mcp_tool_list", "mcp_tool_call",
		"mcp_resource_list", "mcp_resource_read",
		"mcp_prompt_list", "mcp_prompt_get":
		return true
	}
	return false
}

// llmErrorBeginning matches an llm_error's error_message as the beginning
// a client wrote and, after ": ", the provider's text. The beginnings
// are the ones the sensor, the Claude Code plugin and the OpenTelemetry
// receiver write: "StopFailure: <code>", "Claude Code API error" with or
// without its status, "model call failed", "stop_reason=<reason>", and
// an exception class, one word of letters, digits, "_" and ".".
var llmErrorBeginning = regexp.MustCompile(
	`(?s)^(StopFailure: [A-Za-z0-9_.]+|Claude Code API error(?: \(HTTP \d+\))?|model call failed|stop_reason=[A-Za-z0-9_.]+|[A-Za-z0-9_.]+)(?:: (.*))?$`)

// RemoveInlineContent returns payload without the captured content an
// event of this type holds inline, and whether it held any. It is the one
// list of the places in events.payload where captured content is kept
// (ARCHITECTURE.md, Content Capture > Content kept inline): the worker
// asks it, when it inserts an event, whether the row holds content.
//
// A client field that can hold captured content and is stored in
// events.payload is added here, and to the processor package's marker
// test, in the same change. No migration is needed, but rows stored
// before that change are marked as holding none and are not looked at
// again, so the field has to be here when its first event is stored.
//
// The input is returned as it is when it held nothing; otherwise every
// part that is no content keeps its bytes. A payload that is not a JSON
// object is an error: the worker stores none.
func RemoveInlineContent(eventType string, payload []byte) (out []byte, held bool, err error) {
	if len(payload) == 0 {
		return payload, false, nil
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(payload, &fields); err != nil {
		return payload, false, fmt.Errorf("event payload: %w", err)
	}

	mcp := IsMCPEventType(eventType)
	if mcp {
		held = dropValues(fields, "content", "arguments", "result", "rendered")
	}
	for _, key := range []string{"incoming_message", "outgoing_message"} {
		held = editObject(fields, key, removeMessageBody) || held
	}
	if mcp || eventType == "tool_call" || eventType == "session_end" {
		held = editObject(fields, "error", func(e map[string]json.RawMessage) bool {
			text := replaceText(e, "message")
			return mcp && dropValues(e, "data") || text
		}) || held
	}
	if eventType == "llm_error" {
		held = editObject(fields, "error", removeProviderText) || held
	}
	if eventType == "session_signal" && IsToolInputSignal(textOf(fields["signal"])) {
		held = editObject(fields, "signal_data", removeToolInput) || held
	}
	if !held {
		return payload, false, nil
	}
	return encodeObject(fields), true, nil
}

// removeMessageBody takes a sub-agent message's body out, and the
// has_content that points at a larger one in event_content.
func removeMessageBody(message map[string]json.RawMessage) bool {
	held := dropValues(message, "body")
	if string(message["has_content"]) == "true" {
		delete(message, "has_content")
		held = true
	}
	return held
}

// removeProviderText replaces what an llm_error's error_message quotes
// from the provider and keeps the beginning the client wrote. A message
// with no such beginning is replaced whole.
func removeProviderText(e map[string]json.RawMessage) bool {
	text := textOf(e["error_message"])
	parts := llmErrorBeginning.FindStringSubmatch(text)
	if parts == nil {
		return replaceText(e, "error_message")
	}
	if beginning, provider := parts[1], parts[2]; provider != "" && provider != RemovedText {
		e["error_message"] = encodeText(beginning + ": " + RemovedText)
		return true
	}
	return false
}

// removeToolInput takes the tool input out of a signal about a tool call.
func removeToolInput(data map[string]json.RawMessage) bool {
	held := false
	for key := range data {
		if !slices.Contains(ToolInputSignalMetadata, key) {
			held = dropValues(data, key) || held
		}
	}
	return held
}

// dropValues deletes the keys that hold a value and reports whether any
// did. A JSON null is no content: it stays.
func dropValues(object map[string]json.RawMessage, keys ...string) bool {
	held := false
	for _, key := range keys {
		if value, ok := object[key]; ok && string(value) != "null" {
			delete(object, key)
			held = true
		}
	}
	return held
}

// replaceText puts RemovedText in place of the key's value and reports
// whether there was content to replace: null, an empty string and the
// two placeholders are none.
func replaceText(object map[string]json.RawMessage, key string) bool {
	value, ok := object[key]
	if !ok || string(value) == "null" {
		return false
	}
	var text string
	if json.Unmarshal(value, &text) == nil && (text == "" || text == RedactedText || text == RemovedText) {
		return false
	}
	object[key] = encodeText(RemovedText)
	return true
}

// editObject runs edit on the object at key and stores the result when
// edit says it changed it. Anything but an object is left as it is.
func editObject(fields map[string]json.RawMessage, key string, edit func(map[string]json.RawMessage) bool) bool {
	var object map[string]json.RawMessage
	if json.Unmarshal(fields[key], &object) != nil || !edit(object) {
		return false
	}
	fields[key] = encodeObject(object)
	return true
}

// textOf is a JSON string's text, "" for anything else.
func textOf(value json.RawMessage) string {
	var text string
	_ = json.Unmarshal(value, &text)
	return text
}

// encodeText is text as a JSON string. json.Marshal cannot fail on one.
func encodeText(text string) json.RawMessage {
	out, _ := json.Marshal(text)
	return out
}

// encodeObject writes the object with its keys in order and each value's
// bytes as they are; json.Marshal would rewrite them (its HTML escapes,
// its spacing).
func encodeObject(object map[string]json.RawMessage) json.RawMessage {
	var b bytes.Buffer
	b.WriteByte('{')
	for i, key := range slices.Sorted(maps.Keys(object)) {
		if i > 0 {
			b.WriteByte(',')
		}
		b.Write(encodeText(key))
		b.WriteByte(':')
		b.Write(object[key])
	}
	b.WriteByte('}')
	return b.Bytes()
}
