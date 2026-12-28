// What a tool call's content may hold, for every coding agent: the input
// sanitiser, the tool's response cut to its bound, the error block of a
// failed tool, and their limits.

import { CUT_MARK, charCount, cutChars, headChars, jsonPointer } from "./cut.mjs";

// Placeholder for a failed tool's error text when capture is off. The
// text is content (a command's stderr, an edit failure quoting the text
// it could not find, a token a failed command printed), so it follows the
// capture knobs; the block's class and abort flag stay.
export const REDACTED_ERROR_MESSAGE = "<redacted>";

// Tool error messages stay inline on the event payload, next to the
// metadata, so a failed tool is readable in the dashboard without a
// content fetch. 1000 characters holds a multi-line shell error or the
// head of a stack trace while keeping the row far below the ingestion
// request-body cap.
const TOOL_ERROR_MESSAGE_MAX_CHARS = 1000;

// ---------------------------------------------------------------------
// Tool input sanitisation -- safe whitelist only.
// ---------------------------------------------------------------------

// How much of a free-text tool input a tool event or a signal carries, in
// characters (code points): a shell command, a search query or a glob
// pattern up to 200, a sub-agent's prompt up to 100. They are privacy and
// size bounds: the values ride inline on the event row, next to the
// metadata, and a prompt can carry anything the user typed. The model's
// own tool_use blocks, in a captured response, are not cut.
export const TOOL_INPUT_TEXT_MAX_CHARS = 200;
export const TOOL_INPUT_PROMPT_MAX_CHARS = 100;

// What ends a value that was cut (core/cut.mjs).
export const TOOL_INPUT_CUT_MARK = CUT_MARK;

// The whitelisted free-text fields and their bounds, in the order they
// are reported.
const BOUNDED_TOOL_INPUT_FIELDS = [
  ["command", TOOL_INPUT_TEXT_MAX_CHARS],
  ["query", TOOL_INPUT_TEXT_MAX_CHARS],
  ["pattern", TOOL_INPUT_TEXT_MAX_CHARS],
  ["prompt", TOOL_INPUT_PROMPT_MAX_CHARS],
];

/**
 * The tool input the plugin reports: ``file_path``, and ``command``,
 * ``query``, ``pattern`` and ``prompt`` within their bounds; nothing
 * else (file bodies, message content, sub-agent context). Returns
 * ``{input, truncated}``: ``input`` holds those keys only, a value over
 * its bound keeping its first characters followed by
 * TOOL_INPUT_CUT_MARK, and ``truncated`` lists every such value as a
 * JSON Pointer relative to ``input`` (``/command``), in the order above,
 * for the ``tool_use`` block to carry beside the input. Null when no
 * whitelisted field is present.
 */
export function sanitizeToolInput(input) {
  if (!input || typeof input !== "object") return null;
  const safe = {};
  const truncated = [];
  if (input.file_path) safe.file_path = input.file_path;
  for (const [field, maxChars] of BOUNDED_TOOL_INPUT_FIELDS) {
    if (!input[field]) continue;
    const { text, cut } = cutChars(input[field], maxChars);
    safe[field] = text;
    if (cut) truncated.push(jsonPointer([field]));
  }
  return Object.keys(safe).length > 0 ? { input: safe, truncated } : null;
}

/**
 * Whether a failed tool's error text may leave the machine. The text is
 * whatever the tool produced -- a command's stderr, an edit failure
 * quoting the text it could not find, a token a failed command printed --
 * so it is content and can carry either tool input or tool output. Both
 * knobs must be on.
 */
export function captureErrorText(cfg) {
  return Boolean(cfg && cfg.capturePrompts && cfg.captureToolInputs);
}

/**
 * Structured error block for a failed tool call, in the shape the
 * sensor's error taxonomy uses (``error_type`` / ``error_class`` /
 * ``message``). ``failure`` holds the ``error`` the agent named
 * ``agentName`` reported, free-form, and ``is_interrupt``, true when the
 * failure reached it as an abort rather than as an error the tool
 * reported. So the taxonomy stays coarse: ``error_type=other``,
 * ``error_class=PluginToolError``, with ``interrupted`` carrying the
 * abort flag when the agent provides it. The message is content and is
 * sent only when ``captureText`` is true (see captureErrorText);
 * otherwise it is the fixed REDACTED_ERROR_MESSAGE, so the block still
 * says that the tool failed and how. A failure without an error text
 * still gets a block, otherwise the event would be indistinguishable
 * from a success.
 */
export function buildToolErrorBlock(failure, captureText, agentName) {
  const raw = failure ? failure.error : null;
  let message;
  if (!captureText) {
    message = REDACTED_ERROR_MESSAGE;
  } else if (raw == null) {
    message = `tool failed (${agentName} reported no error detail)`;
  } else if (typeof raw === "string") {
    message = raw;
  } else {
    message = JSON.stringify(raw);
  }
  const block = {
    error_type: "other",
    error_class: "PluginToolError",
    message:
      message.length > TOOL_ERROR_MESSAGE_MAX_CHARS
        ? `${message.slice(0, TOOL_ERROR_MESSAGE_MAX_CHARS)}…`
        : message,
  };
  if (failure && typeof failure.is_interrupt === "boolean") {
    block.interrupted = failure.is_interrupt;
  }
  return block;
}

// ---------------------------------------------------------------------
// Tool output -- the head of a tool's response, cut inside its
// structure, the cut values named beside it.
// ---------------------------------------------------------------------

// How much of a tool's response a tool_call's content keeps, in
// characters (code points) of the stored text. It is a preview for the
// Prompts tab: the head of a command's output or of a file read shows
// what the tool returned, while the whole response (a test run's log, a
// file of thousands of lines) would be stored again on every tool call
// of a session.
export const TOOL_OUTPUT_MAX_CHARS = 2000;

// What ends a cut string after the characters kept (core/cut.mjs): the
// same mark a cut tool input ends with.
export const TOOL_OUTPUT_CUT_MARK = CUT_MARK;

// Nesting below this depth is not walked: the response is then kept as
// the head of its JSON text (see boundToolOutput). Claude Code's tool
// responses nest three or four levels.
const TOOL_OUTPUT_MAX_DEPTH = 32;

// More keys than this never fit the bound, however their values are cut:
// a key costs at least four characters of JSON (``"":0``). A cut keeps
// every key of every object it keeps, so a response, or a list element,
// whose kept objects hold more is not walked further (see
// keepsTooManyKeys): a response of a million keys would otherwise be
// copied and serialised a dozen times, for seconds, inside the hook.
const TOOL_OUTPUT_MAX_KEPT_KEYS = Math.floor(TOOL_OUTPUT_MAX_CHARS / 4);

// Stands for the elements of a list from the first one no cut can keep
// on: cutAt stops there and names the list as cut.
const UNKEEPABLE_TAIL = Object.freeze({});

/**
 * Whether the objects every cut of ``value`` keeps hold more than
 * TOOL_OUTPUT_MAX_KEPT_KEYS keys: a cut keeps every key of an object it
 * keeps, and a list's first element. Stops counting at the limit, so it
 * reads at most that many keys whatever the response's size.
 */
function keepsTooManyKeys(value) {
  let keys = 0;
  const pending = [value];
  while (pending.length > 0) {
    const item = pending.pop();
    if (Array.isArray(item)) {
      if (item.length > 0) pending.push(item[0]);
    } else if (item !== null && typeof item === "object") {
      for (const key in item) {
        if (!Object.prototype.hasOwnProperty.call(item, key)) continue;
        keys += 1;
        if (keys > TOOL_OUTPUT_MAX_KEPT_KEYS) return true;
        pending.push(item[key]);
      }
    }
  }
  return false;
}

/**
 * ``value`` without what no cut keeps: strings shortened to one
 * character more than the bound, lists to one element more (an element
 * costs at least two characters of JSON) and to the elements before the
 * first one with too many keys to fit (UNKEEPABLE_TAIL in its place),
 * so every cut of it is the cut of ``value``. Null when it nests deeper
 * than TOOL_OUTPUT_MAX_DEPTH. Bounds the work of every later step by the
 * bound, whatever the response's size.
 */
function trimForCut(value, depth = 0) {
  if (depth > TOOL_OUTPUT_MAX_DEPTH) return null;
  if (typeof value === "string") return headChars(value, TOOL_OUTPUT_MAX_CHARS + 1).head;
  if (Array.isArray(value)) {
    const out = [];
    for (const item of value.slice(0, TOOL_OUTPUT_MAX_CHARS + 1)) {
      // The first element is kept by every cut: the caller checked it.
      if (out.length > 0 && keepsTooManyKeys(item)) {
        out.push(UNKEEPABLE_TAIL);
        break;
      }
      const trimmed = trimForCut(item, depth + 1);
      if (trimmed === null && item !== null) return null;
      out.push(trimmed);
    }
    return out;
  }
  if (value && typeof value === "object") {
    const entries = [];
    for (const [key, item] of Object.entries(value)) {
      const trimmed = trimForCut(item, depth + 1);
      if (trimmed === null && item !== null) return null;
      entries.push([key, trimmed]);
    }
    // fromEntries defines every key as an own field, ``__proto__`` too.
    return Object.fromEntries(entries);
  }
  return value;
}

/**
 * ``value`` with every string and list longer than ``cap`` cut to it: a
 * string to its first ``cap`` characters followed by the mark, a list to
 * the leading elements whose JSON fits in ``cap`` characters (the first
 * always stays, cut in its turn). Keys, and every other value, stay as
 * the tool sent them. The JSON Pointer of each cut value is appended to
 * ``cuts``, in document order (a list before the values cut inside it).
 */
function cutAt(value, cap, pointer, cuts) {
  if (typeof value === "string") {
    const { head, more } = headChars(value, cap);
    if (!more) return value;
    cuts.push(pointer);
    return head + TOOL_OUTPUT_CUT_MARK;
  }
  if (Array.isArray(value)) {
    const at = cuts.length;
    const out = [];
    let used = 0;
    for (let i = 0; i < value.length; i += 1) {
      if (value[i] === UNKEEPABLE_TAIL) break;
      const itemCuts = [];
      const item = cutAt(value[i], cap, pointer + jsonPointer([i]), itemCuts);
      const cost = charCount(JSON.stringify(item)) + (out.length > 0 ? 1 : 0);
      if (out.length > 0 && used + cost > cap) break;
      out.push(item);
      used += cost;
      cuts.push(...itemCuts);
    }
    if (out.length < value.length) cuts.splice(at, 0, pointer);
    return out;
  }
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, cutAt(item, cap, pointer + jsonPointer([key]), cuts)]),
    );
  }
  return value;
}

/**
 * A tool's response as the tool_call's ``tool_result``: ``content``, a
 * string of at most TOOL_OUTPUT_MAX_CHARS characters, and ``truncated``,
 * the RFC 6901 JSON Pointers of the values cut, relative to the parsed
 * content (null when nothing was cut). Nothing is added inside the
 * response: the list goes beside it, on the block.
 *
 * - A string response (plain text) over the bound keeps its first
 *   characters followed by TOOL_OUTPUT_CUT_MARK; ``truncated`` is
 *   ``[""]``, the whole value.
 * - Any other response is its JSON text. Over the bound, it is cut
 *   inside its structure so the text stays valid JSON: every string
 *   and list longer than one common length is cut to it (the largest
 *   length that fits), so short fields (a command's stderr, a path, a
 *   status) stay whole and the long ones (stdout, a file's content)
 *   give up the characters. A cut string ends with the mark; a cut list
 *   keeps its leading elements. ``truncated`` names each,
 *   ``["/stdout"]``, ``["/content/0/text"]``.
 * - A response whose structure alone is over the bound (more keys than
 *   TOOL_OUTPUT_MAX_KEPT_KEYS in the objects every cut keeps), or that
 *   nests deeper than TOOL_OUTPUT_MAX_DEPTH, is kept as
 *   the head of its JSON text followed by the mark, with ``[""]``: a
 *   text cut at the bound, as a string response is. Wrapping it in an
 *   object would put a key in the tool's output that the tool never
 *   sent.
 *
 * A response at or under the bound is kept whole, with no list.
 */
export function boundToolOutput(response) {
  if (typeof response === "string") {
    if (charCount(response) <= TOOL_OUTPUT_MAX_CHARS) return { content: response, truncated: null };
    return { content: headText(response), truncated: [""] };
  }
  let text;
  try {
    text = JSON.stringify(response);
  } catch {
    // Too deep for the serialiser (a response read from JSON has no
    // cycle): nothing of it can be kept as JSON.
    text = null;
  }
  // A text longer than twice the bound in UTF-16 units has more than
  // the bound in code points: no need to count them.
  if (text != null && text.length <= 2 * TOOL_OUTPUT_MAX_CHARS && charCount(text) <= TOOL_OUTPUT_MAX_CHARS) {
    return { content: text, truncated: null };
  }
  // No cut fits a response whose kept objects alone are over the bound:
  // it is not copied or cut.
  const trimmed = text == null || keepsTooManyKeys(response) ? null : trimForCut(response);
  if (trimmed !== null) {
    const fits = (cap) => {
      const cuts = [];
      const content = JSON.stringify(cutAt(trimmed, cap, "", cuts));
      return charCount(content) <= TOOL_OUTPUT_MAX_CHARS ? { content, truncated: cuts } : null;
    };
    let best = fits(0);
    if (best !== null) {
      // Binary search for the largest common length that fits: about
      // eleven serialisations of the trimmed response.
      let lo = 1;
      let hi = TOOL_OUTPUT_MAX_CHARS;
      while (lo <= hi) {
        const cap = Math.floor((lo + hi) / 2);
        const candidate = fits(cap);
        if (candidate !== null) {
          best = candidate;
          lo = cap + 1;
        } else {
          hi = cap - 1;
        }
      }
      return best;
    }
  }
  return { content: headText(text ?? ""), truncated: [""] };
}

/** ``text``'s first characters followed by the mark, within the bound. */
function headText(text) {
  return headChars(text, TOOL_OUTPUT_MAX_CHARS - 1).head + TOOL_OUTPUT_CUT_MARK;
}
