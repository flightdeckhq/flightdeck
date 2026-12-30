// Claude Code's JSONL transcript: the per-call turns (model, usage,
// content, timing) the hooks themselves do not carry.

import { createHash } from "node:crypto";
import { closeSync, fstatSync, openSync, readFileSync, readSync } from "node:fs";
import { basename } from "node:path";

// ---------------------------------------------------------------------
// Transcript reader. Pulls the final LLM turn out of Claude Code's
// JSONL transcript so post_call events carry real tokens + model.
// ---------------------------------------------------------------------

// Claude Code stamps ``model: "<synthetic>"`` on assistant records it
// synthesises into the transcript itself — tool-result coordination
// turns, internal Agent SDK orchestration messages, etc. — that did
// not originate from a real LLM call. Forwarding that literal as the
// pre_call / post_call model name pollutes the events table (the
// model facet ends up with a ``<synthetic>`` bucket) and breaks
// downstream provider detection. The constant is exported so the
// test suite can verify the skip without re-spelling the literal.
export const SYNTHETIC_MODEL = "<synthetic>";

// The text Claude Code writes as a user record when the user interrupts a
// turn; it is not a prompt anyone gave.
export const INTERRUPT_MARKER_RE = /^\[Request interrupted/;

/** Whether the content of a user record is that marker. */
export function isInterruptMarker(content) {
  const text = Array.isArray(content) ? content[0]?.text : content;
  return typeof text === "string" && INTERRUPT_MARKER_RE.test(text);
}

// How Claude Code marks the result it wrote for a tool call it stopped
// while the tool ran. One it stopped before that, still waiting for
// permission or for another call, has another mark or none.
const STOPPED_DURING_RUN = "stopped_during_run";

// How much of a file's end markFile takes. A transcript's last kilobyte
// holds record ids and times, so no two files share it, and reading it for
// every subagent of a long conversation still takes no time.
const MARK_BYTES = 1024;

const digest = (bytes) => createHash("sha256").update(bytes).digest("hex").slice(0, 16);

/**
 * The mark by which a file that is only appended to is known later
 * (readJsonl ``holds``): its ``size`` and a digest of its last bytes
 * (``tail``), never the bytes. Throws when the file cannot be read.
 */
export function markFile(path) {
  const fd = openSync(path, "r");
  try {
    const { size } = fstatSync(fd);
    const last = Buffer.alloc(Math.min(size, MARK_BYTES));
    readSync(fd, last, 0, last.length, size - last.length);
    return { size, tail: digest(last) };
  } finally {
    closeSync(fd);
  }
}

/** Whether two marks (markFile) are of the same file with nothing written to it in between. */
export function sameMark(a, b) {
  return a?.size === b?.size && a?.tail === b?.tail;
}

/**
 * The lines of the JSONL file at ``path`` that are not empty, each with the
 * byte it starts at (``offset``). ``file`` says what they were read from:
 * its ``name``, and whether it still ``holds(mark)``, all that was in it
 * when it was marked. Throws when the file cannot be read.
 */
export function readJsonl(path) {
  const bytes = readFileSync(path);
  const lines = [];
  let offset = 0;
  for (const line of bytes.toString("utf8").split("\n")) {
    if (line.length > 0) lines.push({ line, offset });
    offset += Buffer.byteLength(line, "utf8") + 1;
  }
  const known = new Map();
  const holds = (mark) => {
    if (!known.has(mark)) {
      const { size, tail } = mark;
      known.set(mark, bytes.length >= size && digest(bytes.subarray(Math.max(0, size - MARK_BYTES), size)) === tail);
    }
    return known.get(mark);
  };
  return { lines, file: { name: basename(path), holds } };
}

/**
 * Returns ``true`` when ``model`` is a usable LLM identifier — i.e.,
 * non-empty AND not Claude Code's synthetic-turn sentinel. Callers
 * use this when picking the most recent ``message.model`` out of a
 * transcript: synthetic-turn records are skipped in favour of the
 * preceding real assistant turn (or the cached SessionStart model).
 */
export function isRealModel(model) {
  return Boolean(model) && model !== SYNTHETIC_MODEL;
}

/**
 * Read a JSONL transcript and return every LLM turn, in order.
 *
 * One LLM call can span multiple assistant JSONL records (one per
 * streamed content block -- thinking, text, tool_use). All records
 * that belong to the same call share the same `message.id`. The final
 * record's `usage` object is the authoritative accumulated usage. We
 * group by `message.id` in order and pair each group with the most
 * recent user-role turn that preceded it (for latency calculation).
 *
 * Multi-LLM-turn conversations (assistant makes a tool call, gets a
 * tool_result user-role reply, makes another LLM call) produce one
 * entry in the returned array per LLM call, not per user prompt. That
 * matches the Python sensor's one-post_call-per-LLM-call semantics.
 *
 * ``interrupted`` is true for a turn the interrupt marker follows, with no
 * prompt between the two: Claude Code never writes such a turn again.
 * ``userTurn.promptId`` is the id of the prompt a turn answers: that of the
 * user record before it, or, when that record names none, the last one a
 * user record named; null while none has.
 * ``file`` and ``offset`` say where a turn is: the transcript (readJsonl) and
 * the byte its first record starts at. ``copied`` is true for a turn another
 * conversation made, which a fork's transcript starts with: Claude Code
 * names that conversation on each of its records. It is null when the
 * transcript has no such turn, since an older Claude Code marks none.
 *
 * Returns [] when the transcript is missing or has no assistant records.
 */
export function readTurns(transcriptPath) {
  if (!transcriptPath) return [];
  let read;
  try {
    read = readJsonl(transcriptPath);
  } catch {
    return [];
  }
  const { lines, file } = read;
  // "Last user-role record we saw" -- both real prompts and tool_result
  // injections. We track it per-record rather than per-prompt because
  // every new assistant turn (including follow-up turns after a
  // tool_result) wants its latency measured against the immediately
  // preceding user-role record, which is the tool_result reply when
  // the assistant is continuing a tool-use loop.
  let lastUser = null;
  let promptId = null;
  // The turn the last prompt led to, null until it has one.
  let current = null;
  let lastClaudeVersion = null;
  const groups = new Map();
  const groupOrder = [];
  for (const { line, offset } of lines) {
    let rec;
    try {
      rec = JSON.parse(line);
    } catch {
      continue;
    }
    if (typeof rec !== "object" || rec === null) continue;
    if (rec.version && typeof rec.version === "string") {
      lastClaudeVersion = rec.version;
    }
    if (rec.type === "user") {
      if (typeof rec.promptId === "string" && rec.promptId) promptId = rec.promptId;
      const content = rec.message?.content;
      // Normalise to a string for downstream content capture -- either
      // the raw prompt or a short description of the tool_result reply.
      const userContent =
        typeof content === "string"
          ? content
          : Array.isArray(content)
            ? content
            : null;
      if (userContent !== null) {
        if (isInterruptMarker(userContent)) {
          if (current) current.interrupted = true;
        } else if (rec.isMeta !== true && !(Array.isArray(userContent) && userContent.some((b) => b?.type === "tool_result"))) {
          current = null;
        }
        lastUser = {
          content: userContent,
          timestamp: rec.timestamp,
          promptId,
        };
      }
    } else if (rec.type === "assistant") {
      const messageId = rec.message?.id;
      if (!messageId) continue;
      // Synthetic-turn records (model="<synthetic>", no real LLM
      // call) must never set the group's model. Real turns can land
      // in any order relative to the synthetic ones in the same
      // message-id group; ``isRealModel`` is the gate so a synthetic
      // record arriving first does not poison the bucket. A later
      // real record can still upgrade ``model`` once the gate
      // passes.
      const recModel = rec.message?.model;
      let group = groups.get(messageId);
      if (!group) {
        group = {
          messageId,
          offset,
          copied: typeof rec.requestSessionId === "string" && rec.requestSessionId !== rec.sessionId,
          model: isRealModel(recModel) ? recModel : null,
          // Every record so far is Claude Code's synthetic stand-in
          // (an API error or an interruption), not a model call.
          synthetic: recModel === SYNTHETIC_MODEL,
          apiError: false,
          firstTimestamp: rec.timestamp,
          lastTimestamp: rec.timestamp,
          usage: rec.message?.usage || null,
          contentBlocks: [],
          userAtStart: lastUser,
        };
        groups.set(messageId, group);
        groupOrder.push(messageId);
      } else if (!isRealModel(group.model) && isRealModel(recModel)) {
        group.model = recModel;
      }
      current = group;
      if (recModel !== SYNTHETIC_MODEL) group.synthetic = false;
      if (rec.isApiErrorMessage === true) {
        group.apiError = true;
        // Claude Code's own classification of the failure, when it
        // records one (usage_limit_reached, long_context_credits_required),
        // and the HTTP status it got.
        if (typeof rec.apiError === "string") group.apiErrorKind = rec.apiError;
        if (Number.isInteger(rec.apiErrorStatus)) group.apiErrorStatus = rec.apiErrorStatus;
      }
      group.lastTimestamp = rec.timestamp || group.lastTimestamp;
      if (rec.message?.usage) group.usage = rec.message.usage;
      if (typeof rec.message?.stop_reason === "string" && rec.message.stop_reason) {
        group.stopReason = rec.message.stop_reason;
      }
      // The API request id and the reasoning effort Claude Code ran the
      // call at, on each of the call's records.
      if (typeof rec.requestId === "string" && rec.requestId) group.requestId = rec.requestId;
      if (typeof rec.effort === "string" && rec.effort) group.effort = rec.effort;
      // The model Claude Code asked for, a context-window tag ("[1m]")
      // included; ``message.model`` is the one that answered.
      if (typeof rec.requestedModel === "string" && isRealModel(rec.requestedModel)) {
        group.requestedModel = rec.requestedModel;
      }
      const blocks = rec.message?.content;
      if (Array.isArray(blocks)) {
        for (const b of blocks) group.contentBlocks.push(b);
      }
    }
  }
  const out = [];
  const marksCopies = [...groups.values()].some((group) => group.copied);
  for (const id of groupOrder) {
    const group = groups.get(id);
    out.push({
      messageId: group.messageId,
      file,
      offset: group.offset,
      copied: marksCopies ? group.copied : null,
      model: group.model,
      requestedModel: group.requestedModel || null,
      firstTimestamp: group.firstTimestamp,
      lastTimestamp: group.lastTimestamp,
      stopReason: group.stopReason || null,
      requestId: group.requestId || null,
      effort: group.effort || null,
      synthetic: group.synthetic,
      interrupted: group.interrupted === true,
      apiError: group.apiError,
      apiErrorKind: group.apiErrorKind ?? null,
      apiErrorStatus: group.apiErrorStatus ?? null,
      usage: group.usage || {},
      contentBlocks: group.contentBlocks,
      userTurn: group.userAtStart,
      claudeCodeVersion: lastClaudeVersion,
    });
  }
  return out;
}

/**
 * The tool uses a transcript records, keyed by tool_use_id: the tool's
 * name and input from the assistant's ``tool_use`` block, and its result
 * from the ``tool_result`` block of the user record that answered it
 * (the content Claude Code gave the model, whether it was an error,
 * whether Claude Code stopped the tool while it ran, and the record's
 * prompt id and time), null while the transcript holds no result.
 * Returns an empty map when the transcript is missing.
 */
export function readToolUses(transcriptPath) {
  const uses = new Map();
  if (!transcriptPath) return uses;
  let raw;
  try {
    raw = readFileSync(transcriptPath, "utf8");
  } catch {
    return uses;
  }
  for (const line of raw.split("\n")) {
    // Both block types contain the string; most records have neither.
    if (!line.includes('"tool_')) continue;
    let rec;
    try {
      rec = JSON.parse(line);
    } catch {
      continue;
    }
    const blocks = rec?.message?.content;
    if (!Array.isArray(blocks)) continue;
    for (const block of blocks) {
      if (rec.type === "assistant" && block?.type === "tool_use" && typeof block.id === "string") {
        const known = uses.get(block.id);
        uses.set(block.id, {
          name: typeof block.name === "string" ? block.name : null,
          input: block.input ?? null,
          result: known?.result ?? null,
        });
      } else if (rec.type === "user" && block?.type === "tool_result" && typeof block.tool_use_id === "string") {
        const known = uses.get(block.tool_use_id);
        uses.set(block.tool_use_id, {
          name: known?.name ?? null,
          input: known?.input ?? null,
          result: {
            content: block.content ?? null,
            isError: block.is_error === true,
            stoppedDuringRun: rec.toolCallEnded === STOPPED_DURING_RUN,
            promptId: typeof rec.promptId === "string" ? rec.promptId : null,
            timestamp: typeof rec.timestamp === "string" ? rec.timestamp : null,
          },
        });
      }
    }
  }
  return uses;
}

/**
 * Convenience wrapper: return the most recent turn, or null. Kept for
 * callers that only want the final turn (e.g. version-probe on
 * SessionStart).
 */
export function readLatestTurn(transcriptPath) {
  const turns = readTurns(transcriptPath);
  return turns.length > 0 ? turns.at(-1) : null;
}

/**
 * Compute token fields from a transcript usage object, matching the
 * Python sensor's AnthropicProvider semantics:
 *   tokens_input = uncached + cache_read + cache_creation
 *   tokens_cache_read / tokens_cache_creation surfaced separately
 *   tokens_output = output_tokens
 * Missing fields default to 0.
 */
export function tokensFromUsage(usage = {}) {
  const uncached = Number(usage.input_tokens || 0);
  const cacheRead = Number(usage.cache_read_input_tokens || 0);
  const cacheCreation = Number(usage.cache_creation_input_tokens || 0);
  const output = Number(usage.output_tokens || 0);
  const input = uncached + cacheRead + cacheCreation;
  return {
    tokens_input: input,
    tokens_output: output,
    tokens_total: input + output,
    tokens_cache_read: cacheRead,
    tokens_cache_creation: cacheCreation,
  };
}

/**
 * Compute latency_ms between a user turn and the assistant response.
 * Falls back to null when either timestamp is missing or malformed.
 */
export function computeLatencyMs(userTurn, assistantLastTimestamp) {
  if (!userTurn || !userTurn.timestamp || !assistantLastTimestamp) return null;
  const t0 = Date.parse(userTurn.timestamp);
  const t1 = Date.parse(assistantLastTimestamp);
  if (Number.isNaN(t0) || Number.isNaN(t1) || t1 < t0) return null;
  return t1 - t0;
}
