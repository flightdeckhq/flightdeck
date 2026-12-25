// What a recording may keep: which transcript records, with which paths
// replaced, and the check that nothing of the recording machine or its
// user is left. Used by record-scenarios.mjs.

// The stand-ins for the recording machine's paths. A scenario's project
// and any other directory it uses sit side by side in one directory,
// which reads as the home directory.
export const FAKE_HOME = "/home/user";
const FAKE_CONFIG = `${FAKE_HOME}/.claude`;
const FAKE_RECORDER = `${FAKE_CONFIG}/plugins/cache/fd-hook-recorder`;

/**
 * Whether a transcript record goes whole into a fixture: the turns the plugin
 * reads, the mark of a compaction, and the outcome of a model call Claude
 * Code made for itself (request id, stop reason and usage). Claude Code
 * also writes records of the requests it sent (the tools on offer, the
 * user's connectors, account context), and beside such a call of its own
 * the prompt it used; those never do, but linkOnly keeps a few fields of
 * the request of a call of its own.
 */
function kept(record) {
  if (record.agentId === "model-calls" && record.type !== "attachment") return false;
  if (record.type === "user" || record.type === "assistant") return true;
  if (record.type === "system") return record.subtype === "compact_boundary";
  return record.type === "attachment" && record.attachment?.type === "model_call" && Boolean(record.attachment.came);
}

/**
 * What a fixture keeps of any other record: its type and its place in the
 * transcript, so the chain of ``parentUuid`` holds; null for a record that
 * is no link of it. ``omitted`` marks it as cut down.
 */
function linkOnly(record) {
  if (typeof record.uuid !== "string") return null;
  const link = { omitted: true, type: record.type };
  for (const key of ["subtype", "uuid", "parentUuid", "logicalParentUuid", "promptId", "timestamp", "sessionId"]) {
    if (record[key] !== undefined) link[key] = record[key];
  }
  if (record.attachment?.type) link.attachment = { type: record.attachment.type };
  // What the plugin reads of the request of a call Claude Code made for
  // itself: its model, its effort and whose conversation it was made from.
  if (record.agentId === "model-calls" && record.attachment?.sent) {
    const { model, output_config, from } = record.attachment.sent;
    link.attachment.source = record.attachment.source;
    link.attachment.sent = {
      model,
      output_config: { effort: output_config?.effort },
      from: { runs: from?.runs },
    };
  }
  return link;
}

// The signature of a thinking block. Some models' signatures hold, in
// base64, the id of the API organization the call was billed to, where a
// search of the text cannot find it. Nothing reads them, so all go, one in
// JSON inside a string too, where every quote has the same backslashes
// before it. The value is base64, so it ends at the first quote or
// backslash, also where the string around it was cut off inside it.
const SIGNATURE = /(\\*)"signature\1":(\s*)\1"[^"\\]*/g;

/** A transcript with only what a fixture keeps, scrubbed. */
export function fixtureTranscript(text, scrub) {
  let out = "";
  for (const line of text.split("\n")) {
    let record;
    try {
      record = JSON.parse(line);
    } catch {
      continue;
    }
    if (kept(record)) {
      out += `${line.replace(SIGNATURE, '$1"signature$1":$2$1"')}\n`;
      continue;
    }
    const link = linkOnly(record);
    if (link) out += `${JSON.stringify(link)}\n`;
  }
  return scrub(out);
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
