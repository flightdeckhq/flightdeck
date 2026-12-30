// The model calls Claude Code made to compact a conversation. They are in
// no transcript: Claude Code records them in a file of the calls it makes
// for itself, one for a session and all its subagents (ARCHITECTURE.md,
// Plugin > Per-turn flush).

import { basename, dirname, join } from "node:path";

import { isRealModel, readJsonl } from "./transcript.mjs";

// The agent id Claude Code gives its own calls, and the directory they are in.
const OWN_CALLS = "model-calls";
const OWN_CALLS_FILE = "calls.jsonl.record";
// What such a record says the call was for. Only this kind was seen there;
// another could be in a transcript too, and would then be sent twice.
const COMPACTION = "compact";

/**
 * Where the calls made for the conversation of ``transcriptPath`` are
 * recorded, and the subagent whose conversation it is (null for the main
 * one). A subagent's transcript is ``<session>/subagents/agent-<id>.jsonl``.
 */
function ownCallsOf(transcriptPath) {
  const name = basename(transcriptPath);
  const dir = dirname(transcriptPath);
  const agentId = /^agent-(.+)\.jsonl$/i.exec(name)?.[1] ?? null;
  const subagents = agentId ? dir : join(dir, name.replace(/\.jsonl$/i, ""), "subagents");
  return { file: join(subagents, OWN_CALLS, OWN_CALLS_FILE), agentId };
}

/** The records of the file at ``path`` by uuid, in file order, each with its ``file`` and ``offset`` (readJsonl); none when it cannot be read. */
function readByUuid(path) {
  const records = new Map();
  let read;
  try {
    read = readJsonl(path);
  } catch {
    return records;
  }
  const { lines, file } = read;
  for (const { line, offset } of lines) {
    try {
      const record = JSON.parse(line);
      if (typeof record?.uuid === "string") records.set(record.uuid, { ...record, file, offset });
    } catch {
      // A line Claude Code is still writing.
    }
  }
  return records;
}

/**
 * What ``outcome`` answers: ``request``, its ancestor that says what was
 * sent, and the ``promptId`` the instruction between the two names. Null
 * without a request.
 */
function requestOf(outcome, records) {
  const seen = new Set();
  let promptId = null;
  let record = records.get(outcome.parentUuid);
  while (record && !seen.has(record.uuid)) {
    if (record.attachment?.sent) return { request: record, promptId };
    promptId ??= record.promptId;
    seen.add(record.uuid);
    record = records.get(record.parentUuid);
  }
  return null;
}

/**
 * The subagent whose conversation ``sent`` compacted, null for the main
 * one, undefined when the request does not say. The last stretch it was
 * made from, before the instruction, is that conversation's own.
 */
function compactedAgent(sent) {
  const runs = Array.isArray(sent.from?.runs) ? sent.from.runs : [];
  const last = runs.findLast((run) => run && run.agentId !== OWN_CALLS);
  return last ? (last.agentId ?? null) : undefined;
}

/**
 * The calls that compacted the conversation of ``transcriptPath``, oldest
 * first, in the shape readTurns gives a turn. ``querySource`` tells them
 * from one; ``messageId`` is the outcome record's own uuid, the only id
 * every one of them has.
 */
function readCompactionCalls(transcriptPath) {
  if (!transcriptPath) return [];
  const { file, agentId } = ownCallsOf(transcriptPath);
  const records = readByUuid(file);
  const calls = [];
  for (const record of records.values()) {
    const { source, came } = record.attachment ?? {};
    // An interrupted compaction has an outcome without usage.
    if (source !== COMPACTION || !came?.usage) continue;
    const { request, promptId } = requestOf(record, records) ?? {};
    if (!request || compactedAgent(request.attachment.sent) !== agentId) continue;
    const { model, output_config: outputConfig } = request.attachment.sent;
    calls.push({
      messageId: record.uuid,
      file: record.file,
      offset: record.offset,
      copied: null,
      querySource: COMPACTION,
      model: isRealModel(model) ? model : null,
      requestedModel: null,
      firstTimestamp: request.timestamp,
      lastTimestamp: record.timestamp,
      stopReason: came.stop_reason ?? null,
      requestId: came.requestId ?? null,
      effort: outputConfig?.effort ?? null,
      synthetic: false,
      usage: came.usage,
      contentBlocks: [],
      userTurn: { content: null, timestamp: request.timestamp, promptId },
    });
  }
  return calls;
}

/**
 * ``turns``, read from ``transcriptPath``, with the calls that compacted
 * that conversation among them, each before the first turn that started
 * after it. The turns keep their order.
 */
export function withCompactionCalls(turns, transcriptPath) {
  const merged = [...turns];
  for (const call of readCompactionCalls(transcriptPath)) {
    const at = Date.parse(call.lastTimestamp);
    const next = merged.findIndex((turn) => Date.parse(turn.firstTimestamp) > at);
    merged.splice(next < 0 ? merged.length : next, 0, call);
  }
  return merged;
}
