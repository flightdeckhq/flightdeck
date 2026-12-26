// Turns a raw recording into what is committed: only the fields and texts
// contract.mjs lists, with this machine's paths replaced. Also the checks
// that a recording holds nothing else and that nothing of the recording
// machine or its user is left. Used by record-scenarios.mjs.
import {
  ASSERTED_TEXTS,
  KINDS,
  MARKERS,
  META,
  PROMPTS,
  SCENARIO_NAMES,
  TIMING,
  hookShape,
  transcriptShape,
} from "./contract.mjs";

// The stand-ins for the recording machine's paths. A scenario's project
// and any other directory it uses sit side by side in one directory,
// which reads as the home directory.
export const FAKE_HOME = "/home/user";
const FAKE_CONFIG = `${FAKE_HOME}/.claude`;
const FAKE_RECORDER = `${FAKE_CONFIG}/plugins/cache/fd-hook-recorder`;

// A value that says no more than its field does: one word, a path, an id
// or a time. "tool_use <name>" is how watch.mjs writes a block. Longer than
// the longest path recorded (171), shorter than a thinking signature.
const VALUE_TEXT = /^(?:tool_use )?[\w.:/<>[\]-]{1,200}$/;
// The word a content block, of any tool, says its kind with.
const TYPE_WORD = /^[a-z_]{1,32}$/;
// A field's name, not an answer or a file name used as a key.
const FIELD_NAME = /^[A-Za-z_][\w-]{0,63}$/;
const PLACEHOLDER = new RegExp(`^\\[(?:${KINDS.join("|")}): \\d+ characters\\]$`);
const KEPT_TEXTS = new Set([...SCENARIO_NAMES, ...Object.values(PROMPTS), ...ASSERTED_TEXTS.map(({ text }) => text)]);

/** ``text`` between the white space around it, which the plugin trims or tests for. */
function trimmed(text) {
  const inner = text.trim();
  const at = text.indexOf(inner);
  return { before: text.slice(0, at), inner, after: text.slice(at + inner.length) };
}

const isKept = (inner) => inner === "" || KEPT_TEXTS.has(inner) || PLACEHOLDER.test(inner);

/** ``text`` as a placeholder saying what was there and how long it was, unless it is one that stays. */
function reduceText(text, kind) {
  const { before, inner, after } = trimmed(text);
  if (isKept(inner)) return text;
  const marker = MARKERS.find((m) => (!m.kind || m.kind === kind) && m.pattern.test(inner));
  if (marker) {
    const [start] = marker.pattern.exec(inner);
    const rest = trimmed(inner.slice(start.length));
    return before + start + rest.before + (isKept(rest.inner) ? rest.inner : placeholder(rest.inner, kind)) + after;
  }
  return before + placeholder(inner, kind) + after;
}

const placeholder = (inner, kind) => `[${kind}: ${[...inner].length} characters]`;

/** A text, or a whole object with every text in it replaced: its fields, numbers and flags stay. */
function reduceTexts(value, kind) {
  if (typeof value === "string") return reduceText(value, kind);
  if (Array.isArray(value)) return value.map((item) => reduceTexts(item, kind));
  if (value === null || typeof value !== "object") return value;
  return Object.fromEntries(
    Object.entries(value).map(([key, item]) => [
      FIELD_NAME.test(key) ? key : reduceText(key, kind),
      key === "type" && TYPE_WORD.test(item) ? item : reduceTexts(item, kind),
    ]),
  );
}

/** ``value`` with only what ``shape`` keeps (contract.mjs); undefined when that is nothing. */
function reduceTo(value, shape) {
  if (value === null) return null;
  if (shape.leaf === "text") return reduceTexts(value, shape.kind);
  if (shape.leaf === "content") return reduceTo(value, Array.isArray(value) ? shape.blocks : shape.text);
  if (shape.leaf === "emptied") return "";
  if (shape.leaf === "value") {
    if (typeof value === "object") return undefined;
    // A field that should hold one word and holds a sentence.
    return typeof value !== "string" || VALUE_TEXT.test(value) ? value : reduceText(value, "Claude Code text");
  }
  if (Array.isArray(shape)) return Array.isArray(value) ? value.map((item) => reduceTo(item, shape[0]) ?? null) : undefined;
  if (typeof value !== "object" || Array.isArray(value)) return undefined;
  const out = {};
  for (const [key, item] of Object.entries(value)) {
    const kept = Object.hasOwn(shape, key) ? reduceTo(item, shape[key]) : undefined;
    if (kept !== undefined) out[key] = kept;
  }
  return out;
}

/** A transcript record as a recording keeps it; null for one that is no link of the transcript. */
function reduceRecord(record) {
  const { shape, omitted } = transcriptShape(record);
  if (omitted && typeof record.uuid !== "string") return null;
  return reduceTo(omitted ? { omitted: true, ...record } : record, shape);
}

/** What reduces one parsed line, or the whole, of a recording's file. */
function reducerOf(name) {
  if (name.endsWith("hooks.jsonl")) return (line) => reduceTo(line, hookShape(line));
  if (name.endsWith("timings.jsonl")) return (line) => reduceTo(line, TIMING);
  if (name.endsWith(".meta.json")) return (meta) => reduceTo(meta, META);
  return reduceRecord;
}

/** The JSON values of a recording's file, one a line but for a meta file, which is one; undefined for a cut line. */
function parsed(name, text) {
  return (name.endsWith(".meta.json") ? [text] : text.split("\n").filter(Boolean)).map((line) => {
    try {
      const value = JSON.parse(line);
      return value !== null && typeof value === "object" ? value : undefined;
    } catch {
      return undefined;
    }
  });
}

/**
 * The file ``name`` of a recording with only what a committed one holds.
 * ``scrub`` replaces this machine's paths (scrubber); it runs first, so a
 * placeholder counts the path everyone sees.
 */
export function reduceFile(name, text, scrub = (raw) => raw) {
  const reduce = reducerOf(name);
  return parsed(name, scrub(text))
    .filter((value) => value !== undefined)
    .map(reduce)
    .filter((value) => value !== null)
    .map((value) => `${JSON.stringify(value)}\n`)
    .join("");
}

/** Whether a recording may hold ``text``, wherever it is. */
function isAllowed(text) {
  const { inner } = trimmed(text);
  if (isKept(inner) || VALUE_TEXT.test(inner)) return true;
  return MARKERS.some(({ pattern }) => pattern.test(inner) && isKept(inner.replace(pattern, "").trim()));
}

/** Where ``value`` holds something ``reduced`` does not, and every text no recording may hold, by its path. */
function differences(value, reduced, path) {
  if (typeof value === "string") return value === reduced && isAllowed(value) ? [] : [path];
  if (value === null || typeof value !== "object") return value === reduced ? [] : [path];
  if (reduced === null || typeof reduced !== "object") return [path];
  return Object.entries(value).flatMap(([key, item]) => {
    const at = Array.isArray(value) ? `${path}[${key}]` : `${path}.${key}`;
    return Object.hasOwn(reduced, key) ? differences(item, reduced[key], at) : [at];
  });
}

/**
 * What in the file ``name`` a committed recording must not hold: the line
 * and path of each field that is not in the contract and of each text that
 * is neither a placeholder nor listed there. Never the text itself.
 */
export function outsideContract(name, text) {
  const reduce = reducerOf(name);
  return parsed(name, text).flatMap((value, i) =>
    value === undefined ? [`line ${i + 1}: not JSON`] : differences(value, reduce(value), `line ${i + 1}: `),
  );
}

/** Claude Code names a project's transcript directory after its path. */
export function projectSlug(path) {
  return path.replace(/[^A-Za-z0-9]/g, "-");
}

/**
 * Replaces this machine's paths with the stand-ins, longest first:
 * ``scenario`` the directory holding the scenario's project, ``config``
 * Claude Code's, ``recorder`` the recorder plugin, ``repo`` the checkout,
 * ``home`` the home directory of the run.
 */
export function scrubber({ scenario, config, recorder, repo, home }) {
  const pairs = [
    [projectSlug(scenario), projectSlug(FAKE_HOME)],
    [scenario, FAKE_HOME],
    [config, FAKE_CONFIG],
    [recorder, FAKE_RECORDER],
    [repo, `${FAKE_HOME}/flightdeck`],
    [home, FAKE_HOME],
  ].sort((a, b) => b[0].length - a[0].length);
  return (text) => pairs.reduce((acc, [from, to]) => acc.split(from).join(to), text);
}

const EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}/g;
// Addresses Claude Code writes into its own prompts.
const PUBLIC_EMAIL = /@(?:example\.com|anthropic\.com)$/i;
// A home directory other than the stand-in, a Windows drive in WSL, or a
// scratch directory of the recorder or the sandbox that was not replaced.
const FOREIGN_PATH =
  /\/(?:home|Users)\/(?!user\b)[^/\s"\\]+|\/mnt\/[a-z]\/[^\s"\\]*|\/(?:fd-record-|claude-sandbox\.)[^\s"\\]*/g;
const API_KEY = /sk-ant-[A-Za-z0-9_-]+/;
// Where a word can start in JSON text: after anything but a letter or a
// digit, after an escape (\n, \t, \u2028), and after the escape sequence
// that starts a terminal colour (\u001b[32m).
const WORD_START = String.raw`(?:(?<![A-Za-z0-9])|(?<=\\[bfnrt])|(?<=\\u[0-9a-f]{4})|(?<=\\u001b\[[0-9;]*m))`;

/**
 * What in ``text`` names the recording machine or its user: a list of
 * descriptions, empty when the text may be committed. ``identity`` holds
 * the strings to look for, by what each one is; an empty one is skipped.
 * ``text`` is JSON, so a line break or a tab in it is an escape.
 */
export function identityLeaks(text, identity) {
  const leaks = [];
  for (const [what, value] of Object.entries(identity)) {
    if (!value) continue;
    // As a word of its own: a short user name is part of many words. The
    // letter that ends a JSON escape is not part of the word after it.
    const escaped = value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    if (new RegExp(`${WORD_START}${escaped}(?![A-Za-z0-9])`, "i").test(text)) leaks.push(`the ${what}`);
  }
  for (const [email] of text.matchAll(EMAIL)) {
    if (!PUBLIC_EMAIL.test(email)) leaks.push(`an email address (${email})`);
  }
  for (const [path] of text.matchAll(FOREIGN_PATH)) leaks.push(`a path of this machine (${path})`);
  if (API_KEY.test(text)) leaks.push("an API key");
  return [...new Set(leaks)];
}
