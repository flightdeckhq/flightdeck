// Where a sub-agent's prompt (its session_start's ``incoming_message``)
// and its answer (its session_end's ``outgoing_message``) go, for every
// coding agent (ARCHITECTURE.md, Sub-agent framework coverage).

import { log } from "./log.mjs";

// The constants mirror sensor/flightdeck_sensor/core/session.py, so that a
// body gets one wire shape for its size whoever sends it. A body up to the
// threshold rides inline on the payload; one above it goes to
// event_content, in the PromptContent shape the worker's
// InsertEventContent expects; one above the hard cap is dropped with a
// line in the log.
const SUBAGENT_INLINE_THRESHOLD_BYTES = 8 * 1024;
const SUBAGENT_HARD_CAP_BYTES = 2 * 1024 * 1024;
const SUBAGENT_OVERFLOW_PROVIDER = "flightdeck-subagent";

/**
 * The payload fields that carry ``body`` as the sub-agent's message in
 * ``direction`` (``incoming`` or ``outgoing``): the message alone, or the
 * message's stub with ``has_content`` and ``content``. No fields for a body
 * that is null or over the hard cap. The caller decides whether content
 * may be sent at all.
 */
export function subagentMessageFields(body, direction, capturedAt = new Date().toISOString()) {
  if (body == null) return {};
  const field = `${direction}_message`;
  // Sized in the encoding the worker sees, so this byte count is the
  // authoritative measure for the inline-vs-overflow decision.
  const size = Buffer.byteLength(JSON.stringify(body), "utf8");
  if (size > SUBAGENT_HARD_CAP_BYTES) {
    log(
      `flightdeck: sub-agent ${field} body exceeds ${SUBAGENT_HARD_CAP_BYTES}-byte hard cap ` +
        `(size=${size} bytes); dropped.`,
    );
    return {};
  }
  if (size <= SUBAGENT_INLINE_THRESHOLD_BYTES) return { [field]: { body, captured_at: capturedAt } };
  // The PromptContent envelope's NOT NULL columns (``messages``,
  // ``response``) are satisfied by an empty messages list and a response
  // that carries the body and its direction. ``provider`` lets the
  // dashboard's content-fetch consumer pick the sub-agent renderer over
  // PromptViewer.
  return {
    [field]: { has_content: true, content_bytes: size, captured_at: capturedAt },
    has_content: true,
    content: {
      provider: SUBAGENT_OVERFLOW_PROVIDER,
      model: "",
      system: null,
      messages: [],
      tools: null,
      response: { direction, body, captured_at: capturedAt },
      input: null,
    },
  };
}
