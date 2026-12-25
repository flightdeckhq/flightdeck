package writer

import "testing"

// Each place captured content is kept inline, and what stands beside it.
// The input is written with the escapes, spacing and large numbers that
// re-encoding would change: the neighbours must come back byte for byte.
func TestRemoveInlineContent(t *testing.T) {
	const neighbours = `"a":{"n": 9007199254740993, "s":"<b>&\u00e9"}`
	cases := []struct {
		name, eventType, in, want string
	}{
		{"an MCP resource body", "mcp_resource_read",
			`{` + neighbours + `,"content":{"text":"secret"},"content_bytes":6,"mime_type":"text/plain"}`,
			`{` + neighbours + `,"content_bytes":6,"mime_type":"text/plain"}`},
		{"an older MCP call", "mcp_tool_call",
			`{` + neighbours + `,"arguments":{"q":"secret"},"result":[1],"server_name":"files"}`,
			`{` + neighbours + `,"server_name":"files"}`},
		{"an older MCP prompt", "mcp_prompt_get",
			`{"arguments":{"q":"secret"},"prompt_name":"p","rendered":["secret"]}`, `{"prompt_name":"p"}`},
		{"nothing but content", "mcp_resource_read", `{"content":"secret"}`, `{}`},
		{"a sub-agent's task", "session_start",
			`{` + neighbours + `,"incoming_message":{"body":"secret","captured_at":"2026-12-25T00:00:00Z"}}`,
			`{` + neighbours + `,"incoming_message":{"captured_at":"2026-12-25T00:00:00Z"}}`},
		{"a large sub-agent answer", "session_end",
			`{"outgoing_message":{"captured_at":"t","content_bytes":9000,"has_content":true}}`,
			`{"outgoing_message":{"captured_at":"t","content_bytes":9000}}`},
		{"a failed tool", "tool_call",
			`{"error":{"error_class":"PluginToolError","interrupted": false,"message":"secret"},"tool_use_id":"x"}`,
			`{"error":{"error_class":"PluginToolError","interrupted":false,"message":"\u003cremoved\u003e"},"tool_use_id":"x"}`},
		{"a failed MCP call", "mcp_tool_list",
			`{"error":{"code":-32602,"data":{"arg":"secret"},"message":"secret"}}`,
			`{"error":{"code":-32602,"message":"\u003cremoved\u003e"}}`},
		{"MCP error data alone", "mcp_tool_call",
			`{"error":{"data":"secret","message":""}}`, `{"error":{"message":""}}`},
		{"a failed sub-agent", "session_end",
			`{"error":{"message":"secret","type":"ValueError"},"state":"error"}`,
			`{"error":{"message":"\u003cremoved\u003e","type":"ValueError"},"state":"error"}`},
		{"a permission signal", "session_signal",
			`{"signal":"permission_requested","signal_data":{"command":"secret","file_path":"/secret","pattern":"p","prompt":"p",` +
				`"query":"q","tool_name":"Bash","truncated":"command"}}`,
			`{"signal":"permission_requested","signal_data":{"tool_name":"Bash"}}`},
		{"a refused call", "session_signal",
			`{"signal":"permission_denied","signal_data":{"command":"secret","mcp_server":"m","reason":"[r]","tool_use_id":"x"}}`,
			`{"signal":"permission_denied","signal_data":{"mcp_server":"m","reason":"[r]","tool_use_id":"x"}}`},
		{"a skill's shell command", "session_signal",
			`{"signal":"skill_command_requested","signal_data":{"command":"secret","command_name":"c","command_source":"s","invoked_by":"user","tool_name":"Bash","truncated":"command"}}`,
			`{"signal":"skill_command_requested","signal_data":{"command_name":"c","command_source":"s","invoked_by":"user","tool_name":"Bash"}}`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			out, held, err := RemoveInlineContent(tc.eventType, []byte(tc.in))
			if err != nil || !held {
				t.Fatalf("held = %v, err = %v; want content found", held, err)
			}
			if got := string(out); got != tc.want {
				t.Errorf("payload\n got %s\nwant %s", got, tc.want)
			}
			again, held, err := RemoveInlineContent(tc.eventType, out)
			if err != nil || held || string(again) != string(out) {
				t.Errorf("a second pass: held = %v, err = %v, payload %s", held, err, again)
			}
		})
	}
}

// A payload with none comes back as it is.
func TestRemoveInlineContent_NothingHeld(t *testing.T) {
	cases := []struct{ name, eventType, in string }{
		{"no payload", "post_call", ``},
		{"an empty payload", "post_call", `{}`},
		{"a call's metadata", "post_call", `{ "stop_reason": "end_turn", "streaming": {"ttft_ms": 5} }`},
		{"a settings change's path", "session_signal", `{"signal":"config_changed","signal_data":{"file_path":"/s.json","source":"user_settings"}}`},
		{"a permission signal's metadata", "session_signal", `{"signal":"permission_denied","signal_data":{"tool_name":"Bash","reason":"[r]"}}`},
		{"a custom directive's result", "directive_result", `{"result":{"message":"done"},"error":"boom","directive_name":"d"}`},
		{"text withheld from the start", "tool_call", `{"error":{"message":"<redacted>"}}`},
		{"text already removed", "session_end", `{"error":{"message":"<removed>"}}`},
		{"null fields", "mcp_resource_read", `{"content":null,"arguments":null,"error":{"message":null,"data":null}}`},
		{"a null message", "session_start", `{"incoming_message":{"body":null,"captured_at":"t"}}`},
		{"an error that is no object", "tool_call", `{"error":null}`},
	}
	for _, tc := range cases {
		out, held, err := RemoveInlineContent(tc.eventType, []byte(tc.in))
		if err != nil || held || string(out) != tc.in {
			t.Errorf("%s: payload %s, held = %v, err = %v; want it unchanged", tc.name, out, held, err)
		}
	}
	if out, held, err := RemoveInlineContent("post_call", nil); out != nil || held || err != nil {
		t.Errorf("a NULL payload: %q, %v, %v", out, held, err)
	}
	if _, _, err := RemoveInlineContent("post_call", []byte(`[1]`)); err == nil {
		t.Error("a payload that is no object: want an error")
	}
}

// An llm_error's message keeps what the client wrote before the
// provider's text. want is the message afterwards; the same as the
// message when it held none.
func TestRemoveInlineContent_LLMErrorMessage(t *testing.T) {
	cases := []struct{ message, want string }{
		{"BadRequestError", "BadRequestError"},
		{"openai.BadRequestError", "openai.BadRequestError"},
		{"StopFailure: rate_limit", "StopFailure: rate_limit"},
		{"Claude Code API error", "Claude Code API error"},
		{"Claude Code API error (HTTP 529)", "Claude Code API error (HTTP 529)"},
		{"model call failed", "model call failed"},
		{"stop_reason=refusal", "stop_reason=refusal"},
		{"<redacted>", "<redacted>"},
		{"", ""},
		{"BadRequestError: <removed>", "BadRequestError: <removed>"},

		{"BadRequestError: your prompt: secret", "BadRequestError: <removed>"},
		{"BadRequestError: secret\nsecond line", "BadRequestError: <removed>"},
		{"StopFailure: rate_limit: secret", "StopFailure: rate_limit: <removed>"},
		{"StopFailure: secret words", "StopFailure: <removed>"},
		{"Claude Code API error: secret", "Claude Code API error: <removed>"},
		{"Claude Code API error (HTTP 400): secret", "Claude Code API error (HTTP 400): <removed>"},
		{"model call failed: secret", "model call failed: <removed>"},
		{"secret words with no beginning", "<removed>"},
		{"secret words: and more", "<removed>"},
	}
	for _, tc := range cases {
		in := `{"error":{"error_message":` + string(encodeText(tc.message)) + `,"error_type":"other"}}`
		want := `{"error":{"error_message":` + string(encodeText(tc.want)) + `,"error_type":"other"}}`
		out, held, err := RemoveInlineContent("llm_error", []byte(in))
		if err != nil || held != (tc.message != tc.want) || string(out) != want {
			t.Errorf("%q: payload %s, held = %v, err = %v; want %s", tc.message, out, held, err, want)
		}
	}
}
