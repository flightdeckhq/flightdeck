// Claude Code tool events: the tool's own duration, the event id derived
// from Claude Code's tool_use_id, and the tool_call payload. The rules for
// what a tool's input, response and error may hold are shared
// (core/tool_content.mjs) and exported from here again.

import { NAMESPACE_FLIGHTDECK } from "../agent_id.mjs";
import { boundedToken, MAX_MCP_IDENTITY_BYTES } from "../core/config.mjs";
import { withTruncated } from "../core/cut.mjs";
import { readCachedModel } from "../core/state.mjs";
import {
  boundToolOutput,
  captureErrorText,
  buildToolErrorBlock as errorBlockFor,
  sanitizeToolInput,
} from "../core/tool_content.mjs";
import { uuid5 } from "../uuid5.mjs";

export {
  REDACTED_ERROR_MESSAGE,
  TOOL_INPUT_CUT_MARK,
  TOOL_INPUT_PROMPT_MAX_CHARS,
  TOOL_INPUT_TEXT_MAX_CHARS,
  TOOL_OUTPUT_CUT_MARK,
  TOOL_OUTPUT_MAX_CHARS,
} from "../core/tool_content.mjs";
export { boundToolOutput, captureErrorText, sanitizeToolInput };

/** The error block of a failed tool call, from the fields of Claude Code's hook. */
export function buildToolErrorBlock(hookEvent, captureText) {
  return errorBlockFor(hookEvent, captureText, "Claude Code");
}

/**
 * The tool's real wall time as measured by Claude Code
 * (``hookEvent.duration_ms`` on PostToolUse / PostToolUseFailure).
 * Null when the hook does not carry it (older Claude Code): the plugin
 * never substitutes its own process runtime, which says nothing about
 * the tool.
 */
export function hookDurationMs(hookEvent) {
  const value = hookEvent && hookEvent.duration_ms;
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return null;
  return Math.round(value);
}

/**
 * The event id of a tool event (``tool_call`` or ``mcp_tool_call``),
 * derived from Claude Code's tool_use_id: every copy of one tool use,
 * the hook's and a rebuild's, has the same id, and the worker stores it
 * once.
 */
export function toolCallEventId(toolUseId) {
  return uuid5(NAMESPACE_FLIGHTDECK, `flightdeck://claude-code/tool_call/${toolUseId}`);
}

/**
 * The ``tool_call`` a PostToolUse / PostToolUseFailure hook reports for
 * a tool that is not an MCP tool, from the hook's fields: the tool's
 * name, its sanitised input, its response, its duration and, on a
 * failure, the error block. A rebuild after a failed POST passes the
 * same fields read back from its owed record and the transcript, and the
 * time the hook sent it.
 */
export function buildToolCallPayload({
  cfg,
  hookName,
  hookEvent,
  eventType = "tool_call",
  toolName,
  basePayload,
  sessionId,
  timestamp = new Date().toISOString(),
}) {
  const sanitized =
    cfg.captureToolInputs && hookEvent.tool_input
      ? sanitizeToolInput(hookEvent.tool_input)
      : null;
  const sanitizedInput = sanitized?.input ?? null;
  const toolInputJson = sanitizedInput ? JSON.stringify(sanitizedInput) : null;

  const isSubagentCall = toolName === "Task";
  const toolDurationMs = hookDurationMs(hookEvent);

  // Build event_content payload so the drawer's Prompts tab can show
  // real tool input + output.
  // Input is gated on captureToolInputs, output on capturePrompts (both
  // ON by default). Without the input the event has no content, so no
  // output either, and capturePrompts off turns captureToolInputs off
  // (resolveConfig).
  let content = null;
  let hasContent = false;
  if (cfg.captureToolInputs && toolName && sanitizedInput) {
    // The cut values are listed beside the input, not in it (core/cut.mjs).
    const tools = [withTruncated({ type: "tool_use", name: toolName, input: sanitizedInput }, sanitized.truncated)];
    const response = [];
    if (cfg.capturePrompts && hookEvent.tool_response != null) {
      // The values the bound cut are listed beside the content, never
      // inside the tool's response (core/cut.mjs).
      const output = boundToolOutput(hookEvent.tool_response);
      response.push(withTruncated({ type: "tool_result", content: output.content }, output.truncated ?? []));
    }
    content = {
      provider: "anthropic",
      model: readCachedModel(sessionId) || basePayload.model || "",
      system: null,
      messages: [],
      tools,
      response,
    };
    hasContent = true;
  }

  // parent_session_id is the parent of the session that made the call:
  // the outer session for a sub-agent's call, null for the main session's,
  // a Task call included.
  const payload = {
    ...basePayload,
    event_type: eventType,
    tool_name: toolName,
    tool_input: toolInputJson,
    tool_result: null,
    is_subagent_call: isSubagentCall,
    parent_session_id: basePayload.parent_session_id ?? null,
    // Real tool wall time from Claude Code on PostToolUse /
    // PostToolUseFailure, null when the hook does not carry it. The
    // same value lands as duration_ms so tool_call and mcp_tool_call
    // report the tool's duration under one name.
    latency_ms: toolDurationMs,
    duration_ms: toolDurationMs,
    timestamp,
    has_content: hasContent,
    content,
  };
  const toolUseId = boundedToken(hookEvent.tool_use_id, MAX_MCP_IDENTITY_BYTES);
  if (toolUseId) {
    payload.id = toolCallEventId(toolUseId);
    payload.tool_use_id = toolUseId;
  }
  if (hookName === "PostToolUseFailure") {
    payload.error = buildToolErrorBlock(hookEvent, captureErrorText(cfg));
  }
  return payload;
}
