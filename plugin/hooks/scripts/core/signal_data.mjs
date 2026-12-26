// The values of a session_signal's signal_data (ARCHITECTURE.md,
// session_signal), for every coding agent: scalars within ingestion's
// bound, and a tool's sanitised input among them.

import { boundedToken, truncateUtf8 } from "./config.mjs";
import { jsonPointer } from "./cut.mjs";
import { sanitizeToolInput, TOOL_INPUT_CUT_MARK } from "./tool_content.mjs";

// Bound on a string in signal_data, matching ingestion's.
export const MAX_SIGNAL_DATA_VALUE_BYTES = 256;

// The content envelope's provider, which tells the dashboard to render
// the signal's text rather than an LLM call.
export const SIGNAL_CONTENT_PROVIDER = "flightdeck-signal";

/** The content of a signal with the texts ``texts``, by their names. */
export const signalContent = (texts) => ({
  provider: SIGNAL_CONTENT_PROVIDER,
  model: "",
  system: null,
  messages: [],
  tools: null,
  response: texts,
});

/**
 * One value as signal_data keeps it: a bounded string, a finite number, a
 * boolean or null; anything else is dropped.
 */
export function signalValue(value) {
  if (value === null || typeof value === "boolean") return value;
  if (typeof value === "number") return Number.isFinite(value) ? value : undefined;
  if (typeof value === "string") return boundedToken(value, MAX_SIGNAL_DATA_VALUE_BYTES) ?? undefined;
  return undefined;
}

const oneLineOf = (value) => value.replace(/[\x00-\x1f\x7f]+/g, " ");

/**
 * A string cut to the signal_data bound, with line breaks and tabs as
 * spaces, or undefined when nothing printable is left.
 */
export function cutValue(value) {
  if (typeof value !== "string") return undefined;
  const bounded = signalValue(truncateUtf8(oneLineOf(value), MAX_SIGNAL_DATA_VALUE_BYTES));
  return typeof bounded === "string" ? bounded : undefined;
}

/**
 * A tool input value for signal_data: on one line and within
 * MAX_SIGNAL_DATA_VALUE_BYTES, ending with TOOL_INPUT_CUT_MARK when the
 * bound cut it. ``cut`` says whether it did. Undefined when nothing
 * usable is left.
 */
function cutMarkedValue(value) {
  const oneLine = oneLineOf(value);
  if (Buffer.byteLength(oneLine, "utf8") <= MAX_SIGNAL_DATA_VALUE_BYTES) {
    const whole = signalValue(oneLine);
    return typeof whole === "string" ? { value: whole, cut: false } : undefined;
  }
  const room = MAX_SIGNAL_DATA_VALUE_BYTES - Buffer.byteLength(TOOL_INPUT_CUT_MARK, "utf8");
  const kept = truncateUtf8(oneLine, room).replace(new RegExp(`${TOOL_INPUT_CUT_MARK}$`), "");
  const marked = signalValue(kept + TOOL_INPUT_CUT_MARK);
  return typeof marked === "string" ? { value: marked, cut: true } : undefined;
}

/**
 * A built-in tool's input as signal_data entries: what the whitelist
 * tool_call events use lets through (file path, command, query, pattern,
 * prompt). Line breaks and tabs (a heredoc command) become spaces so the
 * value is cut to the bound rather than dropped. A value the whitelist
 * cut, or that this byte bound cuts, ends with the cut mark, and
 * ``truncated`` names it: a cut command must not read as the whole
 * command. signal_data is Flightdeck's own structure and holds scalars
 * only, so the list is of field names, comma-separated, in the order of
 * the fields.
 */
export function toolInputData(input) {
  const safe = sanitizeToolInput(input);
  const cutBefore = new Set(safe?.truncated ?? []);
  const data = {};
  const truncated = [];
  for (const [key, value] of Object.entries(safe?.input ?? {})) {
    const bounded = cutMarkedValue(String(value));
    if (bounded === undefined) continue;
    data[key] = bounded.value;
    if (bounded.cut || cutBefore.has(jsonPointer([key]))) truncated.push(key);
  }
  if (truncated.length > 0) data.truncated = truncated.join(",");
  return data;
}
