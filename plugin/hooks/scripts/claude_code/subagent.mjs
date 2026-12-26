// Claude Code subagents: the child session SubagentStart /
// SubagentStop open and close (and re-open on a resume), interior-hook
// routing onto that child, the delivery of a child's turns and owed
// session_end, and the size-routed capture of the messages between
// parent and child.

import { randomUUID } from "node:crypto";
import { closeSync, existsSync, fstatSync, openSync, readdirSync, readFileSync, readSync, statSync } from "node:fs";
import { basename, dirname, join } from "node:path";

import { deriveAgentId, NAMESPACE_FLIGHTDECK } from "../agent_id.mjs";
import { PLUGIN_VERSION } from "../core/config.mjs";
import { sendEvent } from "../core/poster.mjs";
import {
  claimSessionStart,
  clearPendingSessionStart,
  clearSessionStarted,
  clearSubagentEnded,
  dropOwedSubagentEnd,
  isSessionStarted,
  isSubagentEnded,
  markSessionStarted,
  markSubagentEnded,
  owedSubagentEndHeld,
  owedToolCallHeld,
  oweSubagentEnd,
  oweSubagentEndOnce,
  pendingSessionStart,
  readOwedSubagentEnds,
  releaseOwedSubagentEnd,
  releaseSessionStart,
  subagentEndedAt,
  takeOwedSubagentEnd,
} from "../core/state.mjs";
import { uuid5 } from "../uuid5.mjs";
import { withCompactionCalls } from "./compaction_calls.mjs";
import { finishControl } from "./control.mjs";
import { defaultFlushDeadline, flushPostCallTurns, readTurnsBounded, refusedForGood } from "./post_call.mjs";
import { sendOwedToolCalls } from "./tool_events.mjs";
import { INTERRUPT_MARKER_RE, isInterruptMarker, readTurns } from "./transcript.mjs";

// ---------------------------------------------------------------------
// SubagentStart / SubagentStop emission.
//
// The plugin's standard dispatch emits events for the OUTER session
// — the one Claude Code invocation owns. When a Task subagent
// spawns, Claude Code fires SubagentStart with a hookEvent that
// carries:
//
//   * ``session_id`` — the outer session's id (the parent)
//   * the subagent's type / role (``subagent_type`` or
//     ``agent_type``, depending on Claude Code version; we read
//     either as the role string)
//   * ``agent_id`` (``tool_use_id`` on older versions) — a stable
//     correlator for THIS specific Task invocation; SubagentStop
//     carries the same value
//   * on older versions only, ``tool_input.prompt`` (the parent's
//     input to the subagent) and, on SubagentStop, ``tool_response``
//     (its response back); current versions send neither, so
//     subagentIncomingMessage / subagentOutgoingMessage read them from
//     the subagent's transcript and meta file
//
// We emit a CHILD session_start (or session_end) whose ``session_id``
// is a deterministic uuid5 derived from the outer Flightdeck session id
// and the subagent's correlator (``agent_id``, else ``tool_use_id``,
// ``subagent_id`` or ``id``, see _subagentCorrelator)
// so SubagentStart, every interior hook and the matching SubagentStop
// produce the same child id without any disk-marker plumbing.
// ``parent_session_id`` carries the outer session's id so the worker
// writes the relationship column. SubagentStart fires again when a
// stopped subagent is resumed (SendMessage) or woken (a finished
// background task): the same child id, which the new session_start
// re-attaches.
// ``agent_role`` joins the agent_id derivation as the conditional
// 6th input — same uuid the Python sensor produces for
// a parent / role pair on the same identity 5-tuple.
//
// SubagentStop is the canonical child end-of-life signal.
// PostToolUseFailure on a Task tool stays in the existing tool_call
// dispatch path (parent's event with the error block); we do NOT
// emit a child session_end here, because a delayed real
// SubagentStop would then race a synthetic one.
// ---------------------------------------------------------------------

export function _subagentRole(hookEvent) {
  // Claude Code's exact field name for the subagent's type label
  // varies by version. Try the documented ones in order; fall back
  // to the empty string (which the agent_id derivation collapses
  // to the 5-tuple form).
  const raw =
    hookEvent.subagent_type ||
    hookEvent.agent_type ||
    hookEvent.subagent ||
    "";
  return typeof raw === "string" ? raw : String(raw || "");
}

export function _subagentCorrelator(hookEvent) {
  // Stable correlator linking SubagentStart, every interior hook
  // fired during the subagent's execution, and SubagentStop to the
  // same child session.
  //
  // Real Claude Code (Opus 4.7+) populates ``agent_id`` on every
  // hook fired in subagent context — SubagentStart, every interior
  // PostToolUse / PreToolUse / Stop, and SubagentStop — with the
  // SAME value. This is the authoritative correlator for the modern
  // Agent tool surface and the only field present on SubagentStart
  // (which Claude Code does NOT supply tool_use_id for).
  //
  // ``tool_use_id`` / ``subagent_id`` / ``id`` remain as fallbacks
  // for older Claude Code versions, the playground/14 synthetic
  // harness, and any future surface that uses a different field
  // name. The first non-empty value wins; agent_id is checked first
  // so the modern surface routes correctly without touching the
  // playground / unit-test fixtures.
  return (
    hookEvent.agent_id ||
    hookEvent.tool_use_id ||
    hookEvent.subagent_id ||
    hookEvent.id ||
    null
  );
}

export function _subagentChildSessionId(outerSessionId, correlator) {
  // Deterministic uuid5 in the same NAMESPACE_FLIGHTDECK as agent_id
  // so future reverse-derivation tools have one constant to anchor
  // against. The path scheme starts with ``flightdeck:subagent://``
  // so it can't collide with the agent_id derivation's
  // ``flightdeck://`` paths even if a clever adversary chose
  // colliding inputs.
  return uuid5(
    NAMESPACE_FLIGHTDECK,
    `flightdeck:subagent://${outerSessionId}/${correlator}`,
  );
}

// Derive the subagent's per-execution transcript path from
// the parent's transcript path and the subagent's agent_id.
//
// Claude Code stores each subagent's LLM turns in a SEPARATE JSONL
// file at:
//
//   <parent_transcript_dir>/<parent_session_id>/subagents/agent-<agent_id>.jsonl
//
// e.g. parent ``…/<dir>/47a0eaef-…-9130fcdca5df.jsonl`` →
//   subagent ``…/<dir>/47a0eaef-…-9130fcdca5df/subagents/agent-a3017….jsonl``
//
// The plugin's transcript reader (``readTurns``) operates on a
// single .jsonl file. Without this derivation, interior PostToolUse
// hooks fired during a subagent's execution see the PARENT'S
// transcript — which contains the subagent's tool calls but NOT
// the subagent's LLM assistant turns (those live in the per-
// subagent file). The result: post_call events for the subagent
// land with tokens_input/output/total = 0 because the assistant
// turn carrying ``message.usage`` was never read.
//
// SubagentStop hooks DO carry an explicit ``agent_transcript_path``
// field on the hook payload — when present we prefer that over
// the derivation. Interior PostToolUse hooks don't, so the
// derivation is the only path.
//
// Returns null when either input is missing — callers must fall
// back to the parent's transcript_path so the function never
// silently produces a malformed path.
export function _subagentTranscriptPath(parentTranscriptPath, subagentAgentId) {
  if (!subagentAgentId || typeof subagentAgentId !== "string") {
    return null;
  }
  const dir = subagentTranscriptsDir(parentTranscriptPath);
  return dir ? join(dir, `agent-${subagentAgentId}.jsonl`) : null;
}

/** The directory of a session's subagent transcripts, or null without a parent transcript path. */
export function subagentTranscriptsDir(parentTranscriptPath) {
  if (!parentTranscriptPath || typeof parentTranscriptPath !== "string") {
    return null;
  }
  const parentBase = basename(parentTranscriptPath).replace(/\.jsonl$/i, "");
  if (!parentBase) return null;
  return join(dirname(parentTranscriptPath), parentBase, "subagents");
}

// Interior-event routing for Claude Code subagents.
//
// When Claude Code runs an Agent-tool subagent, every interior hook
// (PostToolUse, PreToolUse, Stop, etc.) fires with the OUTER session's
// ``session_id`` but with two extra fields populated:
//
//   * ``agent_id``   — the subagent's stable correlator (same value
//                      Claude Code passed on SubagentStart and will
//                      pass on SubagentStop).
//   * ``agent_type`` — the subagent's role label (e.g. ``"Explore"``).
//
// Both fields are absent (null / undefined) on hooks fired outside
// subagent context — i.e. the parent's own tool-call lifecycle.
// Their presence is the discriminator: when we see ``agent_id`` set
// on a non-Subagent-named hook, we are inside the subagent's
// execution and the event must land under the CHILD session, not
// the parent.
//
// Using the parent's session_id for these interior events would
// leave the child session row empty in the dashboard while the
// parent collected the subagent's tool calls and LLM turns. The
// playground/14 synthetic harness cannot catch that regression
// because it never simulates the SubagentStart →
// interior-PostToolUse → SubagentStop sequence (it fires the
// boundary events alone); only a real Claude Code run exercises it.
//
// Returns null when the hook is NOT in subagent context (parent's
// own event); returns a context object with the remapped child
// identity when it IS. The caller (dispatchHookEvent) overlays the returned
// fields onto basePayload before emission so every downstream event
// type — pre_call, post_call, tool_call, mcp_*, the synthetic
// session_start backstop — automatically lands under the child.
export function _subagentInteriorContext({
  hookEvent,
  hookName,
  parentSessionId,
  parentAgentName,
  identityUser,
  identityHostname,
}) {
  // SubagentStart / SubagentStop have their own dedicated dispatch
  // (emitSubagentEvent) and do NOT take this path. Recognising them
  // here would double-emit the child session_start / session_end.
  if (hookName === "SubagentStart" || hookName === "SubagentStop") {
    return null;
  }
  const agentIdField = hookEvent && hookEvent.agent_id;
  if (!agentIdField || typeof agentIdField !== "string") {
    return null;
  }
  const role =
    hookEvent.subagent_type ||
    hookEvent.agent_type ||
    hookEvent.subagent ||
    "";
  const childSessionId = _subagentChildSessionId(parentSessionId, agentIdField);
  const childAgentName = role ? `${parentAgentName}/${role}` : parentAgentName;
  const childAgentId = deriveAgentId({
    agent_type: "coding",
    user: identityUser,
    hostname: identityHostname,
    client_type: "claude_code",
    agent_name: parentAgentName,
    agent_role: role,
  });
  // Subagent's per-execution transcript path. Interior PostToolUse
  // hooks fired during the subagent's run carry the PARENT'S
  // transcript_path on hookEvent — the per-subagent JSONL lives at
  // a derived location (see _subagentTranscriptPath). flushPostCall
  // Turns reads this path so the subagent's assistant turns
  // (carrying ``message.usage``) emit post_call events with real
  // tokens_input/output/total instead of zeros.
  const subagentTranscriptPath = _subagentTranscriptPath(
    hookEvent && hookEvent.transcript_path,
    agentIdField,
  );
  return {
    sessionId: childSessionId,
    parentSessionId,
    agentRole: role || null,
    agentId: childAgentId,
    agentName: childAgentName,
    subagentTranscriptPath,
  };
}

// Sub-agent message routing thresholds. Mirror the
// constants in sensor/flightdeck_sensor/core/session.py so the
// plugin and Python sensor produce identical wire shapes for
// equivalent body sizes — same inline / overflow / hard-reject
// boundaries.
//
// Bodies up to SUBAGENT_INLINE_THRESHOLD_BYTES ride inline on the
// payload's ``incoming_message`` / ``outgoing_message`` field;
// bodies above the threshold but at or below SUBAGENT_HARD_CAP_BYTES
// route through the existing event_content path
// (has_content=true on the event, full body on payload.content
// in the PromptContent envelope shape the worker's
// InsertEventContent expects); bodies above the hard cap are
// dropped with a stderr WARN.
const SUBAGENT_INLINE_THRESHOLD_BYTES = 8 * 1024;
const SUBAGENT_HARD_CAP_BYTES = 2 * 1024 * 1024;
const SUBAGENT_OVERFLOW_PROVIDER = "flightdeck-subagent";

/**
 * Resolve a sub-agent message into ``{stubOrInline, contentEnvelope}``
 * by body size. Mirrors :py:meth:`Session._route_subagent_message`
 * on the sensor side — same byte-size measurement (JSON-encoded
 * body), same threshold values, same wire shapes for inline / stub
 * / overflow envelopes.
 *
 * Returns ``{stubOrInline: null, contentEnvelope: null}`` when the
 * body is absent / capture is off / body exceeds the hard cap.
 */
function _routeSubagentMessage(body, capturePrompts, direction) {
  if (body == null || !capturePrompts) {
    return { stubOrInline: null, contentEnvelope: null };
  }
  // JSON-encode once to size — same encoding the worker sees, so
  // this byte count is the authoritative measure for the
  // inline-vs-overflow decision.
  const jsonBody = JSON.stringify(body);
  const size = Buffer.byteLength(jsonBody, "utf8");
  const capturedAt = new Date().toISOString();
  if (size > SUBAGENT_HARD_CAP_BYTES) {
    process.stderr.write(
      `flightdeck: sub-agent ${direction}_message body exceeds ` +
        `${SUBAGENT_HARD_CAP_BYTES}-byte hard cap (size=${size} ` +
        `bytes); dropped.\n`,
    );
    return { stubOrInline: null, contentEnvelope: null };
  }
  if (size <= SUBAGENT_INLINE_THRESHOLD_BYTES) {
    return {
      stubOrInline: { body, captured_at: capturedAt },
      contentEnvelope: null,
    };
  }
  // Overflow → event_content via the existing prompt-capture path. The
  // PromptContent envelope's NOT NULL columns
  // (``messages`` default ``[]``, ``response`` JSONB NOT NULL) are
  // satisfied by an empty messages list and a response object that
  // carries the body + direction discriminator. ``provider`` =
  // "flightdeck-subagent" lets the dashboard's content-fetch
  // consumer pick the sub-agent renderer over PromptViewer.
  return {
    stubOrInline: {
      has_content: true,
      content_bytes: size,
      captured_at: capturedAt,
    },
    contentEnvelope: {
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

// How long SubagentStart waits for Claude Code to write the subagent's
// transcript and meta file. Claude Code writes both before the
// asynchronous hook runs, so the wait covers a slow disk only; it stays
// short because the child's session_start waits behind it.
export const SUBAGENT_FILES_WAIT_MS = 1000;
const SUBAGENT_FILES_POLL_MS = 50;

// How much of the parent transcript's end SubagentStart searches for the
// Agent call that launched the subagent. The call is the parent's latest
// turn when the hook runs, so the tail holds it; reading only the tail
// keeps a long session's multi-megabyte transcript off this path.
export const PARENT_TAIL_BYTES = 4 * 1024 * 1024;

/** The lines of a JSONL file, or of its last ``maxBytes`` when given. */
function readLines(path, maxBytes = Infinity) {
  if (!path) return [];
  let raw;
  try {
    if (maxBytes === Infinity) {
      raw = readFileSync(path, "utf8");
    } else {
      const fd = openSync(path, "r");
      try {
        const size = fstatSync(fd).size;
        const length = Math.min(size, maxBytes);
        const buffer = Buffer.alloc(length);
        readSync(fd, buffer, 0, length, size - length);
        raw = buffer.toString("utf8");
      } finally {
        closeSync(fd);
      }
    }
  } catch {
    return [];
  }
  return raw.split("\n").filter((line) => line.length > 0);
}

/** A JSONL line parsed, or null for a partly written or cut line. */
function parseLine(line) {
  try {
    const record = JSON.parse(line);
    return record && typeof record === "object" ? record : null;
  } catch {
    return null;
  }
}

function readRecords(path) {
  return readLines(path).map(parseLine).filter((record) => record !== null);
}

/** The meta file Claude Code writes beside a subagent's transcript. */
export function _subagentMetaPath(subagentTranscript) {
  return subagentTranscript.replace(/\.jsonl$/i, ".meta.json");
}

function readSubagentMeta(subagentTranscript) {
  if (!subagentTranscript) return null;
  try {
    const meta = JSON.parse(readFileSync(_subagentMetaPath(subagentTranscript), "utf8"));
    return meta && typeof meta === "object" && !Array.isArray(meta) ? meta : null;
  } catch {
    return null;
  }
}

function contentBlocks(record) {
  const content = record?.message?.content;
  return Array.isArray(content) ? content : [];
}

function hasToolUse(record, toolUseId) {
  return contentBlocks(record).some((block) => block?.type === "tool_use" && block.id === toolUseId);
}

/** The ``prompt`` input of the tool call ``toolUseId`` in ``record``. */
function toolUsePrompt(record, toolUseId) {
  for (const block of contentBlocks(record)) {
    if (block?.type === "tool_use" && block.id === toolUseId && typeof block.input?.prompt === "string") {
      return block.input.prompt;
    }
  }
  return null;
}

/** Whether a subagent is a fork, which starts from the parent's history. */
export function isForkSubagent(role, subagentTranscript) {
  return role === "fork" || readSubagentMeta(subagentTranscript)?.isFork === true;
}

/** The message ids of the parent transcript's assistant turns. */
export function parentMessageIds(parentTranscript) {
  const ids = new Set();
  for (const line of readLines(parentTranscript)) {
    if (!line.includes('"assistant"')) continue;
    const record = parseLine(line);
    if (record?.type === "assistant" && typeof record.message?.id === "string") ids.add(record.message.id);
  }
  return ids;
}

/**
 * The message ids of a fork's copied history: every assistant record up
 * to and including the parent's Agent call that launched it (the meta
 * file's ``toolUseId``), which ends the copy. Without a meta file, the
 * ids its transcript shares with the parent's.
 */
function copiedMessageIds(subagentRecords, subagentTranscript, parentTranscript) {
  const toolUseId = readSubagentMeta(subagentTranscript)?.toolUseId;
  const end = typeof toolUseId === "string" ? subagentRecords.findLastIndex((r) => hasToolUse(r, toolUseId)) : -1;
  if (end >= 0) {
    const ids = new Set();
    for (const record of subagentRecords.slice(0, end + 1)) {
      if (record.type === "assistant" && typeof record.message?.id === "string") ids.add(record.message.id);
    }
    return ids;
  }
  return parentMessageIds(parentTranscript);
}

/**
 * The turns of a subagent's transcript that are its own. A fork's
 * transcript starts with a copy of the parent's history, which repeats
 * the parent's turns under their message ids; those are the parent's
 * to report.
 */
export function ownSubagentTurns(turns, { role, subagentTranscript, parentTranscript }) {
  if (!isForkSubagent(role, subagentTranscript)) return turns;
  const copied = copiedMessageIds(readRecords(subagentTranscript), subagentTranscript, parentTranscript);
  return turns.filter((turn) => !copied.has(turn.messageId));
}

/** Wait, up to SUBAGENT_FILES_WAIT_MS, for the subagent's transcript and meta file. */
export async function waitForSubagentFiles(subagentTranscript) {
  const deadline = Date.now() + SUBAGENT_FILES_WAIT_MS;
  while (!(existsSync(subagentTranscript) && existsSync(_subagentMetaPath(subagentTranscript)))) {
    if (Date.now() >= deadline) return;
    await new Promise((resolve) => setTimeout(resolve, SUBAGENT_FILES_POLL_MS));
  }
}

/** The ``prompt`` of the Agent call ``toolUseId`` in the parent transcript's tail. */
function parentToolUsePrompt(parentTranscript, toolUseId) {
  const lines = readLines(parentTranscript, PARENT_TAIL_BYTES);
  for (let i = lines.length - 1; i >= 0; i--) {
    if (!lines[i].includes(toolUseId)) continue;
    const prompt = toolUsePrompt(parseLine(lines[i]), toolUseId);
    if (prompt !== null) return prompt;
  }
  return null;
}

/**
 * The prompt the parent gave a subagent: the hook's own
 * ``tool_input.prompt`` (older Claude Code), else the ``prompt`` of the
 * Agent tool call the meta file names, else (not for a fork, whose
 * transcript opens with the parent's history) the subagent transcript's
 * first user message given as a string.
 */
export function subagentIncomingMessage({ hookEvent, subagentTranscript, parentTranscript, role }) {
  const legacy = hookEvent?.tool_input?.prompt;
  if (typeof legacy === "string") return legacy;
  if (!subagentTranscript) return null;
  const records = readRecords(subagentTranscript);
  const toolUseId = readSubagentMeta(subagentTranscript)?.toolUseId;
  if (typeof toolUseId === "string") {
    for (const record of records) {
      const prompt = toolUsePrompt(record, toolUseId);
      if (prompt !== null) return prompt;
    }
    const prompt = parentToolUsePrompt(parentTranscript, toolUseId);
    if (prompt !== null) return prompt;
  }
  if (isForkSubagent(role, subagentTranscript)) return null;
  for (const record of records) {
    if (record.type === "user" && typeof record.message?.content === "string") return record.message.content;
  }
  return null;
}

/** The tool a subagent hands its report back through. */
export const HANDBACK_TOOL = "SubagentHandback";

/** The report a SubagentHandback call in ``record`` carries, or null. */
function handbackMessage(record) {
  for (const block of contentBlocks(record)) {
    const message = block?.input?.message;
    if (block?.type === "tool_use" && block.name === HANDBACK_TOOL && typeof message === "string" && message.trim() !== "") {
      return message;
    }
  }
  return null;
}

/** The text of the last assistant message in ``records``, its blocks joined. */
function lastAssistantText(records) {
  for (let i = records.length - 1; i >= 0; i--) {
    const id = records[i].message?.id;
    const group = id ? records.filter((r) => r.message?.id === id) : [records[i]];
    const text = group
      .flatMap(contentBlocks)
      .filter((block) => block?.type === "text" && typeof block.text === "string")
      .map((block) => block.text)
      .join("\n");
    if (text.trim() !== "") return text;
  }
  return null;
}

/**
 * A subagent's report back to its parent: the hook's own
 * ``tool_response`` (older Claude Code), else the ``message`` of the last
 * SubagentHandback call of the execution that ends, else the hook's
 * ``last_assistant_message``, else the text of that execution's last
 * assistant message. The execution starts at the last prompt before the
 * subagent's last turn: what an earlier one reported is not repeated. A
 * prompt after that turn means the turn that answered it is not on disk
 * yet, so what is there is an earlier execution's and the hook's text is
 * taken. A fork's copied history is not the subagent's.
 */
export function subagentOutgoingMessage({ hookEvent, subagentTranscript, parentTranscript, role }) {
  if (hookEvent?.tool_response != null) return hookEvent.tool_response;
  const records = readRecords(subagentTranscript);
  const copied = isForkSubagent(role, subagentTranscript)
    ? copiedMessageIds(records, subagentTranscript, parentTranscript)
    : new Set();
  const isOwn = (record) => record.type === "assistant" && !copied.has(record.message?.id);
  const lastOwn = records.findLastIndex(isOwn);
  const last = hookEvent?.last_assistant_message;
  const hookText = typeof last === "string" && last.trim() !== "" ? last : null;
  if (hookText !== null && records.slice(lastOwn + 1).some((record) => promptText(record) !== null)) return hookText;
  const start = records.slice(0, Math.max(lastOwn, 0)).findLastIndex((record) => promptText(record) !== null);
  const own = records.slice(start + 1).filter(isOwn);
  for (let i = own.length - 1; i >= 0; i--) {
    const message = handbackMessage(own[i]);
    if (message !== null) return message;
  }
  return hookText ?? lastAssistantText(own);
}

/**
 * The identity fields of the child session of the subagent ``correlator``
 * under ``outerSessionId``, laid over the outer session's ``basePayload``:
 * the child id, the link to the parent, the role, and the agent id and
 * name the role joins (the parent's agent name plus ``/<role>``).
 */
export function subagentChildBase({
  basePayload,
  outerSessionId,
  correlator,
  role,
  agentName,
  identityUser,
  identityHostname,
}) {
  return {
    ...basePayload,
    session_id: _subagentChildSessionId(outerSessionId, correlator),
    parent_session_id: outerSessionId,
    agent_role: role || null,
    agent_id: deriveAgentId({
      agent_type: "coding",
      user: identityUser,
      hostname: identityHostname,
      client_type: "claude_code",
      agent_name: agentName,
      agent_role: role,
    }),
    agent_name: role ? `${agentName}/${role}` : agentName,
  };
}

/**
 * SubagentStart and SubagentStop. ``basePayload`` is the outer session's;
 * ``notBefore`` is its mint time, null when it recorded none;
 * ``laterMint`` looks for a later session that has taken the
 * conversation over (laterSessionMint); no transcript POST starts after
 * ``deadline``. Returns
 * ``{failed}``: true when a POST of SubagentStop's failed, so the caller
 * leaves the session's other owed ends alone while the server is not
 * answering.
 */
export async function emitSubagentEvent({
  cfg,
  hookName,
  hookEvent,
  outerSessionId,
  basePayload,
  agentName,
  identityUser,
  identityHostname,
  notBefore = null,
  laterMint = null,
  deadline = defaultFlushDeadline(),
}) {
  const role = _subagentRole(hookEvent);
  const correlator = _subagentCorrelator(hookEvent);
  if (!correlator) {
    // Without a correlator we can't pair Start with Stop. Log and
    // bail rather than emitting half a relationship that the
    // worker would later struggle to close. The modern Claude Code
    // surface populates ``agent_id`` on Subagent hooks; older
    // surfaces fell back to ``tool_use_id``. Either should be
    // present; absence here means a Claude Code version skew the
    // plugin's correlator list doesn't yet cover.
    process.stderr.write(
      `flightdeck: ${hookName} payload missing agent_id and ` +
        `tool_use_id; child session emission skipped.\n`,
    );
    return { failed: false };
  }
  const childBase = subagentChildBase({
    basePayload,
    outerSessionId,
    correlator,
    role,
    agentName,
    identityUser,
    identityHostname,
  });
  const bounds = { notBefore, laterMint, deadline };
  if (hookName === "SubagentStart") {
    await startSubagent({ cfg, hookEvent, outerSessionId, childBase, role, correlator, bounds });
    return { failed: false };
  }
  return stopSubagent({ cfg, hookEvent, outerSessionId, childBase, role, correlator, bounds });
}

async function startSubagent({ cfg, hookEvent, outerSessionId, childBase, role, correlator, bounds }) {
  const childSessionId = childBase.session_id;
  // A SubagentStart for a child its last SubagentStop closed is a resume
  // (SendMessage) or a wake (a background task it started finished):
  // the same child runs again, and its new session_start re-attaches the
  // closed row, so the resumed execution's calls count toward it.
  const resumed = isSubagentEnded(childSessionId);
  if (resumed) await settleOwedEndBeforeResume({ cfg, outerSessionId, childBase, bounds });

  const payload = {
    ...childBase,
    event_type: "session_start",
    tool_name: null,
    tool_input: null,
    is_subagent_call: false,
    latency_ms: null,
    timestamp: new Date().toISOString(),
    has_content: false,
    content: null,
    // Match the parent session_start contract: ingestion requires
    // sensor_version on every session_start.
    sensor_version: PLUGIN_VERSION,
    // Declare capture posture so the worker enforces it server-side
    // for the child session too (parity with the parent session_start).
    capture_prompts: cfg.capturePrompts,
  };

  // Sub-agent message routing. Body size decides
  // whether the message lives inline on payload (≤ 8 KiB) or rides
  // through the existing event_content path (> 8 KiB and ≤ 2
  // MiB). _routeSubagentMessage handles capture-off + hard-cap
  // rejection inline; here we just stamp whatever it returns.
  let promptBody = null;
  if (cfg.capturePrompts) {
    const subagentTranscript = _subagentTranscriptPath(hookEvent.transcript_path, correlator);
    if (typeof hookEvent.tool_input?.prompt !== "string" && subagentTranscript) {
      await waitForSubagentFiles(subagentTranscript);
    }
    // A subagent that runs again starts on the message that resumed it:
    // the last user prompt after its last turn of its own. Without one (a
    // wake by a task notification has none), a resume carries no message
    // rather than repeat the spawn's, and a first start carries the prompt
    // it was spawned with.
    const run = { subagentTranscript, parentTranscript: hookEvent.transcript_path, role };
    // When the subagent ran last, for one that has: under this session (its
    // ended marker) or, with turns older than it, under an earlier one.
    const since = resumed ? subagentEndedAt(childSessionId) : bounds.notBefore;
    if (since !== null) await waitForResumePrompt({ ...run, since });
    const resumeMessage = subagentResumeMessage({ ...run, since });
    if (resumeMessage !== null) {
      promptBody = resumeMessage;
    } else if (!resumed) {
      promptBody = subagentIncomingMessage({
        hookEvent,
        subagentTranscript,
        parentTranscript: hookEvent.transcript_path,
        role,
      });
    }
  }
  const { stubOrInline, contentEnvelope } = _routeSubagentMessage(
    promptBody, cfg.capturePrompts, "incoming",
  );
  if (stubOrInline) payload.incoming_message = stubOrInline;
  if (contentEnvelope) {
    payload.has_content = true;
    payload.content = contentEnvelope;
  }

  if (resumed) {
    // From here the child is live again: its hooks may start it (it is
    // no longer ended), and this start is sent although the previous
    // execution's was accepted.
    clearSubagentEnded(childSessionId);
    clearSessionStarted(childSessionId);
  }
  // The child's session_start goes through the same claim and marker as
  // any other, so the child's interior hooks do not send another one.
  if (isSessionStarted(childSessionId) || !claimSessionStart(childSessionId)) return;
  try {
    // The child's pending session_start, as for any session's (state.mjs
    // pendingSessionStart): one id and time for every send of it, this
    // one and a child hook's backstop after a POST the server stored but
    // answered late, so the worker keeps one. A resume cleared the
    // previous execution's above, so its start is a new event.
    const pending = pendingSessionStart(childSessionId, { id: randomUUID(), timestamp: payload.timestamp });
    payload.id = pending.id;
    payload.timestamp = pending.timestamp;
    const sent = await sendEvent(cfg.server, cfg.token, childSessionId, payload);
    if (sent.accepted) markSessionStarted(childSessionId);
    // Refused for its time: that id and time can never be stored.
    else if (sent.clockSkew) clearPendingSessionStart(childSessionId);
  } finally {
    releaseSessionStart(childSessionId);
  }
}

// How long a resume's SubagentStart waits for a live process (the
// previous execution's SubagentStop, or a hook retrying its end) to
// finish with the end that execution owes, so that the resume's
// session_start follows that end: the end's POST (TIMEOUT_MS, 2 s in
// core/poster.mjs) and a margin for the hook's own start-up. The
// SessionEnd worker waits as long for a live hook that holds a subagent's
// end, or is still sending one of its tool events, before its last try at
// that end.
export const SUBAGENT_OWED_END_WAIT_MS = 3000;

/**
 * Before a resumed child's session_start: send the end its previous
 * execution still owes, so it lands before the start, or drop it, since
 * an end that reached the server after the start would close the resumed
 * child. While a live process holds the end, wait for it to finish, up to
 * SUBAGENT_OWED_END_WAIT_MS; past that the start goes out, and that
 * process sees the resume before it posts (finishSubagentExecution).
 */
async function settleOwedEndBeforeResume({ cfg, outerSessionId, childBase, bounds }) {
  const childSessionId = childBase.session_id;
  const waitUntil = Date.now() + SUBAGENT_OWED_END_WAIT_MS;
  while (childSessionId in readOwedSubagentEnds(outerSessionId)) {
    const entry = takeOwedSubagentEnd(outerSessionId, childSessionId);
    if (entry) {
      try {
        await finishSubagentExecution({ cfg, childBase, entry, bounds });
      } finally {
        dropOwedSubagentEnd(outerSessionId, childSessionId);
      }
      return;
    }
    if (Date.now() >= waitUntil) return;
    await new Promise((resolve) => setTimeout(resolve, SUBAGENT_RESUME_POLL_MS));
  }
}

/**
 * Whether a SubagentStop is the one Claude Code fires when a compaction
 * has written its summary: it names no subagent type, no SubagentStart
 * started its child, and the transcript it names does not exist. There
 * was no subagent, so there is no child to end.
 */
function isStopOfNoSubagent(hookEvent, childSessionId, subagentTranscript) {
  return (
    hookEvent.agent_type === "" &&
    !isSessionStarted(childSessionId) &&
    !(subagentTranscript && existsSync(subagentTranscript))
  );
}

async function stopSubagent({ cfg, hookEvent, outerSessionId, childBase, role, correlator, bounds }) {
  const childSessionId = childBase.session_id;
  // Prefer the explicit ``agent_transcript_path`` on the SubagentStop
  // payload (Claude Code provides it); fall back to the derived path so
  // older Claude Code versions or subtle layout differences still work.
  const subagentTranscript =
    (typeof hookEvent.agent_transcript_path === "string" && hookEvent.agent_transcript_path) ||
    _subagentTranscriptPath(hookEvent.transcript_path, correlator);
  if (isStopOfNoSubagent(hookEvent, childSessionId, subagentTranscript)) return { failed: false };
  const at = new Date().toISOString();
  // The execution has ended: no later hook of it starts the child again,
  // and a later SubagentStart re-attaches it. The end is owed until the
  // server accepts it, so a failed POST or a hook killed mid-way leaves
  // it to the next hook that flushes a transcript.
  const entry = {
    agent: correlator,
    role,
    transcript: subagentTranscript || null,
    parentTranscript: typeof hookEvent.transcript_path === "string" ? hookEvent.transcript_path : null,
    at,
    ended: markSubagentEnded(childSessionId, at),
  };
  oweSubagentEnd(outerSessionId, childSessionId, entry);
  const finalTurn = await waitForFinalTurn(entry.transcript, hookEvent.last_assistant_message);
  // A subagent resumed or woken right as it stopped has its next prompt
  // in the transcript already, and the resume's SubagentStart may have
  // looked for the ended marker before this hook wrote it, and so sent no
  // session_start. The execution goes on in the same child, so it is not
  // ended: its own SubagentStop ends it later. Only checked once the final
  // turn is in the transcript, so a message that arrived during the run
  // cannot pass for one that came after it. The same goes for one Claude
  // Code sends back to work because it owes a hand-back.
  const run = { subagentTranscript: entry.transcript, parentTranscript: entry.parentTranscript, role };
  const resumedMeanwhile =
    finalTurn !== null &&
    (subagentResumedAfterFinalTurn({ ...run, afterHandback: finalTurn === "handback" }) ||
      (finalTurn === "text" && (await handbackDemandedSoon(run))));
  if (resumedMeanwhile) {
    clearSubagentEnded(childSessionId);
    dropOwedSubagentEnd(outerSessionId, childSessionId);
    return { failed: false };
  }
  const outcome = await finishSubagentExecution({ cfg, childBase, entry, bounds, hookEvent });
  // Failed, or pending behind a tool event a live hook is still sending:
  // the end stays owed for a later flush. Only a failure stops the flush.
  if (outcome === "failed" || outcome === "pending") {
    releaseOwedSubagentEnd(outerSessionId, childSessionId);
    return { failed: outcome === "failed" };
  }
  dropOwedSubagentEnd(outerSessionId, childSessionId);
  return { failed: false };
}

// Claude Code runs SubagentStop before it has written the subagent's
// final turn to its transcript: in a print-mode run the turn was still
// missing a tenth of a second after its own timestamp. The hook carries
// that turn's text, or the report the subagent handed back
// (``last_assistant_message``), so SubagentStop looks for it in the
// transcript, for at most this long, before it flushes; otherwise the
// final call would be sent by a later hook, after the session_end that
// closed the child, and would not count toward it.
export const SUBAGENT_FINAL_TURN_WAIT_MS = 2000;

/**
 * What the transcript's tail holds of the final turn SubagentStop names
 * (``expected``, trimmed): "text" when the turn is there, "handback" when
 * the last turn is the SubagentHandback call that carries ``expected``,
 * which a closing message may still follow, else null.
 */
function finalTurnOnDisk(subagentTranscript, expected) {
  const records = readLines(subagentTranscript, PARENT_TAIL_BYTES).map(parseLine).filter(Boolean);
  const assistant = records.filter((record) => record.type === "assistant");
  const handback = records.findLastIndex((record) => record.type === "assistant" && handbackMessage(record) !== null);
  if (handback >= 0 && handbackMessage(records[handback]).trim() === expected) {
    const { id } = records[handback].message;
    for (const record of records.slice(handback + 1)) {
      // The closing message belongs to the same run as the hand-back. Past
      // a prompt the subagent runs again, and can hand back the same words.
      if (promptText(record) !== null) break;
      if (record.type === "assistant" && record.message?.id !== id && lastAssistantText([record]) !== null) return "text";
    }
    if (assistant.at(-1).message?.id === id) return "handback";
  }
  return lastAssistantText(assistant)?.trim() === expected ? "text" : null;
}

/**
 * Wait, up to SUBAGENT_FINAL_TURN_WAIT_MS, for the transcript to hold the
 * subagent's final turn. "text" as soon as it does; "handback" when the
 * wait ran out with the hand-back as the last turn, the usual end of a
 * subagent that hands back; null when it found neither, at once without a
 * transcript or a ``last_assistant_message`` to look for.
 */
export async function waitForFinalTurn(subagentTranscript, lastAssistantMessage) {
  const expected = typeof lastAssistantMessage === "string" ? lastAssistantMessage.trim() : "";
  if (!subagentTranscript || expected === "") return null;
  const deadline = Date.now() + SUBAGENT_FINAL_TURN_WAIT_MS;
  for (;;) {
    const found = finalTurnOnDisk(subagentTranscript, expected);
    if (found === "text" || Date.now() >= deadline) return found;
    await new Promise((resolve) => setTimeout(resolve, SUBAGENT_FILES_POLL_MS));
  }
}

/**
 * The text of a prompt a subagent was given (a user record of text: its
 * spawn prompt, or a message that resumed it), or null for anything
 * else: a tool result, an interrupt marker, or one of Claude Code's own
 * meta records. A message that resumes a subagent is a meta record too,
 * but one that names its ``origin`` (the coordinator's SendMessage, a
 * task notification).
 */
function promptText(record) {
  if (record?.type !== "user") return null;
  if (record.isMeta === true && !(record.origin && typeof record.origin === "object")) return null;
  const content = record.message?.content;
  let text;
  if (typeof content === "string") {
    text = content;
  } else if (Array.isArray(content) && !content.some((block) => block?.type === "tool_result")) {
    text = content
      .filter((block) => block?.type === "text" && typeof block.text === "string")
      .map((block) => block.text)
      .join("\n");
  } else {
    return null;
  }
  return text.trim() === "" || INTERRUPT_MARKER_RE.test(text.trim()) ? null : text;
}

/** Whether ``record`` is the marker Claude Code writes when it cuts a run off. */
function isInterruptRecord(record) {
  return record.type === "user" && isInterruptMarker(record.message?.content);
}

// How the meta user record opens that Claude Code writes when a subagent
// that must report through SubagentHandback ended its turn without it.
const HANDBACK_DEMAND_RE = /^\[handback-send-enforce\]/;

/**
 * Whether ``record`` tells a subagent to hand its report back. Claude Code
 * has run SubagentStop by then, and the subagent runs on in the same
 * execution, with no SubagentStart, to another SubagentStop.
 */
function demandsHandback(record) {
  const content = record.message?.content;
  return record.type === "user" && record.isMeta === true && typeof content === "string" && HANDBACK_DEMAND_RE.test(content);
}

// How long SubagentStop goes on looking for that demand once the final text
// is on disk. It was there at once in the runs seen, but a synchronous
// SubagentStop hook of the user's own could hold it back. Half a second
// covers a quick one, in a background hook nobody waits for; behind a
// slower one the call that follows the demand is not counted.
export const HANDBACK_DEMAND_WAIT_MS = 500;

/** Whether the demand for a hand-back follows the subagent's last turn, now or within HANDBACK_DEMAND_WAIT_MS. */
async function handbackDemandedSoon(run) {
  const deadline = Date.now() + HANDBACK_DEMAND_WAIT_MS;
  for (;;) {
    if (recordsAfterOwnTurns(run)?.some(demandsHandback)) return true;
    if (Date.now() >= deadline) return false;
    await new Promise((resolve) => setTimeout(resolve, SUBAGENT_FILES_POLL_MS));
  }
}

/**
 * The records of a subagent transcript's tail after its last assistant
 * record of its own; null when it has none. With ``since`` (epoch
 * milliseconds), after the last such record from before that time, when
 * there is one, and up to the first one that follows a prompt: a subagent
 * that was resumed may have answered already, and the closing message of
 * the execution before can carry a later time than ``since``.
 */
function recordsAfterOwnTurns({ subagentTranscript, parentTranscript, role, since = null }) {
  if (!subagentTranscript) return null;
  const records = readLines(subagentTranscript, PARENT_TAIL_BYTES).map(parseLine).filter(Boolean);
  const copied = isForkSubagent(role, subagentTranscript)
    ? copiedMessageIds(readRecords(subagentTranscript), subagentTranscript, parentTranscript)
    : new Set();
  const isOwn = (record) => record.type === "assistant" && !copied.has(record.message?.id);
  const earlier = since === null ? -1 : records.findLastIndex((r) => isOwn(r) && Date.parse(r.timestamp) < since);
  if (earlier >= 0) {
    const after = records.slice(earlier + 1);
    const prompt = after.findIndex((record) => promptText(record) !== null);
    const answer = prompt < 0 ? -1 : after.findIndex((record, i) => i > prompt && isOwn(record));
    return answer < 0 ? after : after.slice(0, answer);
  }
  const last = records.findLastIndex(isOwn);
  return last < 0 ? null : records.slice(last + 1);
}

// How long a resume's SubagentStart waits for the message that resumed the
// subagent. Claude Code runs the hook first: the record was on disk 0.1 to
// 0.15 s after the hook started, in the runs seen. As long as the wait for
// a new subagent's files, and for the same reason: a slow disk.
export const RESUME_PROMPT_WAIT_MS = SUBAGENT_FILES_WAIT_MS;

/**
 * Wait, up to RESUME_PROMPT_WAIT_MS, until a prompt (a message, or a
 * wake's notice) follows the turns a subagent made before ``since``. At
 * once for a subagent with no such turn, which is new, and for one that
 * has already answered.
 */
export async function waitForResumePrompt({ since, ...run }) {
  const deadline = Date.now() + RESUME_PROMPT_WAIT_MS;
  const turns = ownSubagentTurns(readTurns(run.subagentTranscript), run);
  if (!turns.some((turn) => Date.parse(turn.lastTimestamp) < since)) return;
  for (;;) {
    if (recordsAfterOwnTurns({ ...run, since })?.some((record) => promptText(record) !== null)) return;
    if (Date.now() >= deadline) return;
    await new Promise((resolve) => setTimeout(resolve, SUBAGENT_FILES_POLL_MS));
  }
}

// The origin Claude Code names on the meta user record a finished
// background task wakes a subagent with. The record's text is Claude
// Code's notice of the task, not a message to the subagent, so a wake
// starts with no message; it is still a resume
// (subagentResumedAfterFinalTurn).
const TASK_NOTIFICATION_ORIGIN = "task-notification";

/**
 * The message a subagent that has run before was resumed with: the text of
 * the last user prompt after its last turn of its own other than a task
 * notification's wake, or null when it has no turn yet (a spawn) or no
 * such prompt follows one. ``since`` as for recordsAfterOwnTurns.
 */
export function subagentResumeMessage({ subagentTranscript, parentTranscript, role, since = null }) {
  const after = recordsAfterOwnTurns({ subagentTranscript, parentTranscript, role, since });
  if (!after) return null;
  for (let i = after.length - 1; i >= 0; i--) {
    if (after[i].origin?.kind === TASK_NOTIFICATION_ORIGIN) continue;
    const text = promptText(after[i]);
    if (text !== null) return text;
  }
  return null;
}

/**
 * Whether the subagent runs on after its final turn: a prompt follows its
 * last turn of its own in the transcript (a SendMessage's message or a task
 * notification's wake, each a meta user record naming its origin), Claude
 * Code's demand for a hand-back, or a queued command (a task notification
 * delivered to the running subagent). ``afterHandback``: the final turn is
 * a hand-back, after which only a prompt counts, because a notification can
 * arrive with the hand-back's own result, and taking it for a resume would
 * leave the child open for good.
 */
export function subagentResumedAfterFinalTurn({ subagentTranscript, parentTranscript, role, afterHandback = false }) {
  const after = recordsAfterOwnTurns({ subagentTranscript, parentTranscript, role });
  if (!after) return false;
  return after.some(
    (record) =>
      promptText(record) !== null ||
      demandsHandback(record) ||
      (!afterHandback && record.type === "attachment" && record.attachment?.type === "queued_command"),
  );
}

/**
 * Finish one execution of a subagent, recorded as ``entry`` (an owed
 * end): send the turns of its transcript no hook has sent, then, once
 * they are all sent, its session_end, so the end follows every call it
 * closes. ``hookEvent`` is SubagentStop's own, absent on a retry;
 * ``bounds`` holds the session's mint time (``notBefore``), the look at
 * the marker for a later session (``laterMint``) and the flush deadline.
 * Returns "sent" (the end was accepted, refused for good, or carried by a
 * directive's stop), "failed" (a POST failed or the flush ran out of
 * time: the end is still owed), "pending" (a tool event of the execution
 * is still owed, being sent by a live hook or past the deadline: the end
 * waits for a later flush, so that it follows that event, and the caller
 * goes on) or "superseded" (the subagent was resumed meanwhile, and an
 * end now would close the resumed child).
 */
export async function finishSubagentExecution({ cfg, childBase, entry, bounds = {}, hookEvent = null }) {
  const { notBefore = null, laterMint = null, deadline = defaultFlushDeadline() } = bounds;
  const childSessionId = childBase.session_id;
  if (entry.transcript) {
    try {
      const { turns, notAfter } = readTurnsBounded(
        () =>
          withCompactionCalls(
            ownSubagentTurns(readTurns(entry.transcript), {
              role: entry.role,
              subagentTranscript: entry.transcript,
              parentTranscript: entry.parentTranscript,
            }),
            entry.transcript,
          ),
        laterMint,
      );
      const flushed = await flushPostCallTurns({
        cfg,
        sessionId: childSessionId,
        basePayload: childBase,
        turns,
        capturePrompts: cfg.capturePrompts,
        deadline,
        notBefore,
        notAfter,
        // A killed hook's claims are taken over only under the bound,
        // which keeps the take-over to this session's own turns.
        reclaimOrphaned: notBefore !== null,
      });
      if (!flushed.complete) return "failed";
    } catch (err) {
      // Transcript-read failures are not fatal — we still emit the
      // session_end so the child session closes cleanly. The missing
      // post_calls just means the subagent's final turn won't show in
      // the dashboard; the worker's lazy-create path still tracks the
      // session itself.
      process.stderr.write(
        `flightdeck: SubagentStop transcript flush failed for ` +
          `${childSessionId}: ${err?.message || err}\n`,
      );
    }
  }
  // The tool events the execution still owes, after the turns that
  // decided on them and before the end; this is their last chance
  // unless the subagent is resumed.
  const tools = await sendOwedToolCalls({
    cfg,
    sessionId: childSessionId,
    basePayload: childBase,
    lastChance: true,
    deadline,
  });
  if (tools.failed) return "failed";
  if (!tools.complete) return "pending";
  // Built first (it reads the transcript), so that the resume check below
  // is the last step before the POST.
  const payload = subagentEndPayload({ cfg, childBase, entry, hookEvent });
  if (entry.ended !== false && !isSubagentEnded(childSessionId)) return "superseded";
  // A subagent a directive stopped has ended with that stop's own
  // session_end; send what it still owes and drop its control state.
  if (await finishControl({ cfg, sessionId: childSessionId, basePayload: childBase })) return "sent";
  const sent = await sendEvent(cfg.server, cfg.token, childSessionId, payload);
  return sent.accepted || refusedForGood(sent, entry.at) ? "sent" : "failed";
}

// The end_reason of a subagent that was interrupted.
const INTERRUPTED_END_REASON = "interrupted";

/**
 * The event id of the session_end of one subagent execution, derived from
 * its child session and its time, so every send of it is the same event: a
 * hook killed after the server accepted the end leaves it owed, a later
 * one sends it again, and the workers store an event id once.
 */
export function subagentEndEventId(childSessionId, at) {
  return uuid5(NAMESPACE_FLIGHTDECK, `flightdeck://claude-code/subagent_end/${childSessionId}/${at}`);
}

/** The session_end of one subagent execution, dated when its SubagentStop ran or when it was interrupted. */
function subagentEndPayload({ cfg, childBase, entry, hookEvent }) {
  const payload = {
    ...childBase,
    id: subagentEndEventId(childBase.session_id, entry.at),
    event_type: "session_end",
    tool_name: null,
    tool_input: null,
    is_subagent_call: false,
    latency_ms: null,
    timestamp: entry.at,
    has_content: false,
    content: null,
  };
  // An interrupted subagent reported nothing.
  if (entry.interrupted) payload.end_reason = INTERRUPTED_END_REASON;
  // The subagent's report back to its parent (cross-agent message
  // capture). A retry has no hook event and reads it from the transcript.
  const report = cfg.capturePrompts && !entry.interrupted
    ? subagentOutgoingMessage({
        hookEvent: hookEvent ?? {},
        subagentTranscript: entry.transcript,
        parentTranscript: entry.parentTranscript,
        role: entry.role,
      })
    : null;
  const { stubOrInline, contentEnvelope } = _routeSubagentMessage(report, cfg.capturePrompts, "outgoing");
  if (stubOrInline) payload.outgoing_message = stubOrInline;
  if (contentEnvelope) {
    payload.has_content = true;
    payload.content = contentEnvelope;
  }
  return payload;
}

/**
 * When the subagent of a transcript was interrupted: the time of the
 * interrupt marker that ends it, or null when a turn or a prompt follows
 * the marker, or there is none.
 */
function interruptedAt(subagentTranscript) {
  const records = readLines(subagentTranscript, PARENT_TAIL_BYTES).map(parseLine).filter(Boolean);
  for (let i = records.length - 1; i >= 0; i--) {
    const record = records[i];
    if (isInterruptRecord(record)) return typeof record.timestamp === "string" ? record.timestamp : new Date().toISOString();
    if (record.type === "assistant" || promptText(record) !== null) return null;
  }
  return null;
}

/**
 * Record as owed the ends of the session's subagents that were
 * interrupted, for which Claude Code runs no SubagentStop: each that has
 * started and not ended, and whose transcript ends in the interrupt
 * marker. The flush that follows sends them (sendOwedSubagentEnds). Waits
 * up to ``waitMs`` for the marker of one that has none yet; one still
 * without it is running on, and its own SubagentStop ends it.
 */
export async function oweInterruptedSubagentEnds({ outerSessionId, parentTranscript, waitMs = 0 }) {
  const dir = subagentTranscriptsDir(parentTranscript);
  let running = [];
  try {
    running = (dir ? readdirSync(dir) : [])
      .map((name) => /^agent-(.+)\.jsonl$/.exec(name)?.[1])
      .filter(Boolean)
      .map((agent) => ({ agent, child: _subagentChildSessionId(outerSessionId, agent), transcript: join(dir, `agent-${agent}.jsonl`) }))
      .filter(({ child }) => isSessionStarted(child));
  } catch {
    return; // no subagents
  }
  const deadline = Date.now() + waitMs;
  for (;;) {
    running = running.filter(({ agent, child, transcript }) => {
      if (isSubagentEnded(child)) return false;
      const at = interruptedAt(transcript);
      if (at === null) return true;
      // The child's agent id joins the subagent's type, which only the meta
      // file gives outside its hooks; without it the child cannot be named.
      const meta = readSubagentMeta(transcript);
      if (!meta) return false;
      const role = typeof meta.agentType === "string" ? meta.agentType : "";
      // Another hook of the session can find the same child at the same
      // moment. The flush that follows, or any later one, sends the end.
      oweSubagentEndOnce(outerSessionId, child, { agent, role, transcript, parentTranscript, at, interrupted: true });
      return false;
    });
    if (running.length === 0 || Date.now() >= deadline) return;
    await new Promise((resolve) => setTimeout(resolve, SUBAGENT_FILES_POLL_MS));
  }
}

/**
 * Send the subagent ends ``outerSessionId`` still owes, each after the
 * turns and tool events its execution had not sent. ``basePayload`` is
 * the outer session's. An entry a live process holds is left to it.
 * Returns ``{failed, pending}``: ``failed`` is true once a POST failed,
 * which stops the pass; ``pending`` lists the children whose end a live
 * hook holds, or waits for a tool event a live hook is still sending (then
 * released for a later flush), while the pass goes on with the other ends.
 */
export async function sendOwedSubagentEnds({
  cfg,
  outerSessionId,
  basePayload,
  agentName,
  identityUser,
  identityHostname,
  notBefore,
  laterMint = null,
  deadline = defaultFlushDeadline(),
}) {
  const pending = [];
  for (const childSessionId of Object.keys(readOwedSubagentEnds(outerSessionId))) {
    const entry = takeOwedSubagentEnd(outerSessionId, childSessionId);
    if (!entry) {
      pending.push(childSessionId);
      continue;
    }
    const role = typeof entry.role === "string" ? entry.role : "";
    const valid =
      typeof entry.agent === "string" &&
      entry.agent !== "" &&
      typeof entry.at === "string" &&
      (entry.transcript === null || typeof entry.transcript === "string") &&
      (entry.parentTranscript === null || typeof entry.parentTranscript === "string");
    const childBase = valid
      ? subagentChildBase({
          basePayload,
          outerSessionId,
          correlator: entry.agent,
          role,
          agentName,
          identityUser,
          identityHostname,
        })
      : null;
    // Not an entry this plugin wrote for this session: nothing to send.
    if (!childBase || childBase.session_id !== childSessionId) {
      dropOwedSubagentEnd(outerSessionId, childSessionId);
      continue;
    }
    const outcome = await finishSubagentExecution({
      cfg,
      childBase,
      entry: { ...entry, role },
      bounds: { notBefore, laterMint, deadline },
    });
    if (outcome === "failed") {
      releaseOwedSubagentEnd(outerSessionId, childSessionId);
      return { failed: true, pending };
    }
    if (outcome === "pending") {
      releaseOwedSubagentEnd(outerSessionId, childSessionId);
      pending.push(childSessionId);
      continue;
    }
    dropOwedSubagentEnd(outerSessionId, childSessionId);
  }
  return { failed: false, pending };
}

/**
 * The SessionEnd worker's last pass over the session's subagents, their
 * last chance to be reported under their own child sessions: the ends
 * still owed, an interrupted subagent's included, then the unsent turns
 * of every subagent transcript written since the session was minted (one
 * killed with the session has no SubagentStop to send them), then once
 * more any end left to a live hook, or waiting for a tool event one was
 * still sending, and that of an interrupted subagent that still has not
 * ended. Only for a session with a mint time: without that bound the
 * pass could send an earlier session's turns under this session's
 * children. ``laterMint`` looks for a later session a resume has minted
 * meanwhile, whose turns the pass leaves to it.
 */
export async function finishSubagentsAtSessionEnd({
  cfg,
  outerSessionId,
  basePayload,
  agentName,
  identityUser,
  identityHostname,
  parentTranscript,
  notBefore,
  laterMint = null,
  deadline,
}) {
  if (notBefore == null) return;
  const identity = { basePayload, outerSessionId, agentName, identityUser, identityHostname };
  const owedEnds = { cfg, ...identity, notBefore, laterMint, deadline };
  await oweInterruptedSubagentEnds({ outerSessionId, parentTranscript });
  const ends = await sendOwedSubagentEnds(owedEnds);
  if (ends.failed) return;
  const dir = subagentTranscriptsDir(parentTranscript);
  let names = [];
  try {
    if (dir) names = readdirSync(dir);
  } catch {
    names = []; // no subagents
  }
  for (const name of names) {
    const match = /^agent-(.+)\.jsonl$/.exec(name);
    if (!match) continue;
    const transcript = join(dir, name);
    try {
      // Not written since the session began: none of its turns ran in it.
      if (statSync(transcript).mtimeMs < notBefore) continue;
    } catch {
      continue;
    }
    // The child's agent id joins the subagent's type, which only the meta
    // file gives outside its hooks; without it the child cannot be named.
    const meta = readSubagentMeta(transcript);
    if (!meta) continue;
    const role = typeof meta.agentType === "string" ? meta.agentType : "";
    const childBase = subagentChildBase({ ...identity, correlator: match[1], role });
    const { turns, notAfter } = readTurnsBounded(
      () =>
        withCompactionCalls(
          ownSubagentTurns(readTurns(transcript), { role, subagentTranscript: transcript, parentTranscript }),
          transcript,
        ),
      laterMint,
    );
    const flushed = await flushPostCallTurns({
      cfg,
      sessionId: childBase.session_id,
      basePayload: childBase,
      turns,
      capturePrompts: cfg.capturePrompts,
      deadline,
      notBefore,
      notAfter,
      reclaimOrphaned: true,
    });
    if (!flushed.complete) return;
    const tools = await sendOwedToolCalls({
      cfg,
      sessionId: childBase.session_id,
      basePayload: childBase,
      lastChance: true,
      deadline,
    });
    if (tools.failed) return;
  }
  // An end a live hook holds, or that waits for a tool event one is still
  // sending, gets its last try once those hooks are done or dead (a hook
  // still running can be killed when Claude Code exits), waiting for them at
  // most SUBAGENT_OWED_END_WAIT_MS so that the end still follows the event.
  // A hook still at work after that leaves the end to itself.
  if (ends.pending.length > 0) {
    const waitUntil = Math.min(Date.now() + SUBAGENT_OWED_END_WAIT_MS, deadline ?? Infinity);
    const held = (child) => owedToolCallHeld(child) || owedSubagentEndHeld(outerSessionId, child);
    while (ends.pending.some(held) && Date.now() < waitUntil) {
      await new Promise((resolve) => setTimeout(resolve, SUBAGENT_RESUME_POLL_MS));
    }
  }
  // The end of a hook killed before it left the ended marker is dropped by
  // the flush that takes it, this pass's own or a live hook's, so an
  // interrupted subagent can still be without its end when none is pending.
  await oweInterruptedSubagentEnds({ outerSessionId, parentTranscript });
  await sendOwedSubagentEnds(owedEnds);
}

// How long a hook of an ended child waits for a resume's SubagentStart to
// re-open it before taking itself for a late hook of the execution that
// ended: the same second interior hooks give SubagentStart to send a new
// child's session_start (SUBAGENT_START_GRACE_MS in session.mjs).
export const SUBAGENT_RESUME_GRACE_MS = 1000;
const SUBAGENT_RESUME_POLL_MS = 50;

/**
 * True when the child session ``childSessionId`` has ended and no resume
 * re-opens it within SUBAGENT_RESUME_GRACE_MS: the hook asking is a late
 * hook of the execution that ended and must not start the child again.
 */
export async function subagentStaysEnded(childSessionId) {
  if (!isSubagentEnded(childSessionId)) return false;
  const deadline = Date.now() + SUBAGENT_RESUME_GRACE_MS;
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, SUBAGENT_RESUME_POLL_MS));
    if (!isSubagentEnded(childSessionId)) return false;
  }
  return true;
}

/**
 * The time of a tool event whose hook started at ``startedAt`` in the child
 * session ``childSessionId``, or undefined (now) while the child runs. An
 * event of an execution that has ended is a late hook's, or a hand-back's,
 * whose PostToolUse Claude Code runs after SubagentStop: it is dated when
 * the hook started, and before the child's end.
 */
export function lateToolEventTime(childSessionId, startedAt) {
  const endedAt = subagentEndedAt(childSessionId);
  // One millisecond: events of one time are listed in no set order.
  return endedAt === null ? undefined : new Date(Math.min(Date.parse(startedAt), endedAt - 1)).toISOString();
}
