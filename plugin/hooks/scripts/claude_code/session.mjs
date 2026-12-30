// Claude Code session identity: the native session id Claude Code
// stamps on every hook, the Flightdeck session id resolved from it
// through the core/state.mjs marker, clearing those markers on
// SessionEnd, and the session_start backstop.

import { randomUUID } from "node:crypto";
import { readdirSync } from "node:fs";
import { basename, join } from "node:path";

import { PLUGIN_VERSION } from "../core/config.mjs";
import { sendEvent } from "../core/poster.mjs";
import {
  clearSessionMarkers,
  cwdMarkerKey,
  ephemeralSessionId,
  claimSessionStart,
  isSessionStartClaimed,
  isSessionStarted,
  markerKeyFor,
  markSessionStarted,
  clearPendingSessionStart,
  pendingSessionStart,
  releaseSessionStart,
  clearEndedMarker,
  readEndedMarker,
  readOrCreateSessionMarker,
  readSessionMarker,
  readSessionMint,
  touchSessionFiles,
} from "../core/state.mjs";
import { safeCollectContext } from "./context.mjs";
import { subagentTranscriptsDir } from "./subagent.mjs";
import { markFile } from "./transcript.mjs";

// ---------------------------------------------------------------------
// Session id: uuid4 random, cached once per Claude Code invocation
// in a marker file keyed on the Claude-Code-supplied invocation id so
// every hook in the same run shares one session_id -- regardless of
// ``cd`` or whatever cwd the hook process happens to inherit.
//
// Stability lives in ``agent_id`` (a deterministic function of the
// identity tuple), which is what frees ``session_id`` to be a
// per-invocation random uuid4. Keying the marker on
// ``sha256(cwd)[:16]`` instead breaks the "one session per
// invocation" invariant whenever a user runs ``cd`` between hooks --
// three sessions landed for one Claude Code invocation that way.
// ``hookEvent.session_id`` is the key because Claude Code guarantees
// a stable per-invocation id on every hook event.
// ---------------------------------------------------------------------

/**
 * Resolve a session id for the current hook invocation. Precedence
 * (top wins):
 *   1. process.env.CLAUDE_SESSION_ID
 *   2. process.env.ANTHROPIC_CLAUDE_SESSION_ID
 *   3. Marker file cache keyed on Claude Code's native session id --
 *      ``hookEvent.session_id``, else ``$CLAUDE_CODE_SESSION_ID``
 *      from the hook environment (populated by the fresh-uuid fallback
 *      on the first hook of this invocation; read verbatim by every
 *      subsequent hook in the same run)
 *   4. Fresh uuid4 -- written to the hook-id-keyed marker file so
 *      steps 3 and 4 converge the moment the file lands
 *   5. Cwd-sha fallback (keys the marker on ``sha256(cwd)[:16]``
 *      AND emits a ``[flightdeck] WARN`` stderr line) when the hook
 *      event carries no session_id. Only triggered on malformed or
 *      missing hook payloads -- the supported Claude Code path
 *      always provides a session_id.
 *   6. Final ephemeral sha256(cwd)[:32] backstop when even
 *      state directory is unusable (tests + recovery path only).
 */
export function getSessionId(hookEvent = {}) {
  const env =
    process.env.CLAUDE_SESSION_ID || process.env.ANTHROPIC_CLAUDE_SESSION_ID;
  if (env) return env;

  const cwd = process.cwd();

  // Primary: Claude Code's per-invocation session id. Hook events
  // carry this reliably; when present it is the authoritative
  // invocation scope and the marker key.
  let markerKey;
  const nativeId = claudeCodeSessionId(hookEvent);
  if (nativeId) {
    markerKey = markerKeyFor(nativeId);
  } else {
    // Fallback: cwd-sha marker + a single stderr warning so operators
    // know the plugin lost per-invocation scope. Kept as a safety net
    // for non-Claude-Code callers (playground scripts, integration
    // harnesses) that may invoke the entrypoint without a hook event.
    markerKey = cwdMarkerKey(cwd);
    process.stderr.write(
      "[flightdeck] WARN: hook event missing session_id; " +
        "falling back to cwd-keyed marker. Sessions may split on cd.\n",
    );
  }

  // A hook that starts after this run's SessionEnd keeps reporting
  // under the ended session instead of minting a new one; a SessionStart
  // (a resume) starts the session again.
  const isStart = hookEventName(hookEvent) === "SessionStart";
  if (isStart) {
    clearEndedMarker(markerKey);
  } else {
    const ended = readEndedMarker(markerKey);
    if (ended) return ended;
  }

  try {
    // A session SessionStart mints records what there was before it, so its
    // flushes skip the turns of a resumed conversation's earlier sessions.
    // One that any other hook mints records nothing: its conversation was
    // already running, so where it started is unknown.
    const lookAtMint = isStart ? () => conversationOnDisk(hookEvent) : null;
    const sessionId = readOrCreateSessionMarker(markerKey, { lookAtMint });
    // SessionEnd may have run between the check above and the marker
    // read; the ended id wins then too.
    const endedMeanwhile = isStart ? null : readEndedMarker(markerKey);
    if (endedMeanwhile) return endedMeanwhile;
    touchSessionFiles(markerKey, sessionId);
    return sessionId;
  } catch {
    return ephemeralSessionId(cwd);
  }
}

// The hook's name; older callers send it as ``event``.
function hookEventName(hookEvent) {
  return hookEvent.hook_event_name || hookEvent.event || "";
}

// How a conversation begins that has no earlier turns.
const NEW_CONVERSATION_SOURCES = new Set(["startup", "clear"]);

/**
 * What of a conversation is on disk as its SessionStart runs: ``files``, the
 * mark (markFile) of its transcript, of its subagents' transcripts and of
 * the record of the calls Claude Code made for itself, by file name. Claude
 * Code only appends to these files, so what lies within the size marked ran
 * before the session and what follows it ran in it. Claude Code writes
 * the history of a print-mode fork only with the fork's first prompt:
 * ``copyInto`` names the transcript it is still to be written to.
 */
function conversationOnDisk({ transcript_path: transcript, source }) {
  const files = {};
  const dir = subagentTranscriptsDir(transcript);
  if (!dir) return {};
  const mark = (path) => {
    try {
      files[basename(path)] = markFile(path);
    } catch {
      /* not there yet */
    }
  };
  mark(transcript);
  try {
    for (const name of readdirSync(dir, { recursive: true })) {
      if (/\.jsonl(\.record)?$/.test(name)) mark(join(dir, name));
    }
  } catch {
    /* no subagents */
  }
  const main = basename(transcript);
  const copyDue = !(main in files) && !NEW_CONVERSATION_SOURCES.has(source);
  return { files, ...(copyDue && { copyInto: main }) };
}

/**
 * The mint (readSessionMint) of a later Flightdeck session that has taken
 * this Claude Code session over from ``sessionId``, or null when there is
 * none (or it recorded none). A later session is named by the marker
 * while it runs and, once its SessionEnd has deleted the marker, by the
 * ended-session marker. The marker is read first, so when the two name
 * different ones its own is the earlier. The ended-session marker never
 * names a session older than ``sessionId`` to a process still reporting
 * under it: SessionStart removes it before minting, and each SessionEnd
 * overwrites it. A process that keeps reporting under ``sessionId`` after
 * a resume minted a new session (the SessionEnd worker, a late hook) sends
 * no turn that ran after it: that turn is the new session's.
 */
export function laterSessionMint(hookEvent, sessionId) {
  const nativeId = claudeCodeSessionId(hookEvent);
  const markerKey = nativeId ? markerKeyFor(nativeId) : cwdMarkerKey(process.cwd());
  for (const later of [readSessionMarker(markerKey), readEndedMarker(markerKey)]) {
    const mint = later && later !== sessionId ? readSessionMint(later) : null;
    if (mint !== null) return mint;
  }
  return null;
}

/**
 * True when this hook runs after its Claude Code session's SessionEnd
 * and ``sessionId`` is that ended session: the hook must not re-send its
 * session_start, which would reopen it.
 */
export function sessionHasEnded(hookEvent, sessionId) {
  if (hookEventName(hookEvent) === "SessionStart") return false;
  const nativeId = claudeCodeSessionId(hookEvent);
  const markerKey = nativeId ? markerKeyFor(nativeId) : cwdMarkerKey(process.cwd());
  return readEndedMarker(markerKey) === sessionId;
}

// On SessionEnd we invalidate both on-disk cache files so the next
// hook fire mints a fresh sessionId AND re-emits its own
// session_start. Without this, subsequent /clear / re-`claude -p`
// invocations reuse the closed session_id and the worker drops their
// events under state=closed (per the worker's closed-skip path). The
// session-${markerKey}.txt cache is keyed by sha256(hookEvent.
// session_id); the started-${sessionId}.txt dedup marker is keyed by
// the resolved sessionId (see getSessionId + ensureSessionStarted).
// Best-effort by design — ENOENT is fine, other errors log and
// continue so the SessionEnd emission isn't blocked.
export function clearSessionCacheFiles(hookEvent = {}, sessionId = "") {
  let markerKey;
  const nativeId = claudeCodeSessionId(hookEvent);
  if (nativeId) {
    markerKey = markerKeyFor(nativeId);
  } else {
    markerKey = cwdMarkerKey(process.cwd());
  }
  // The ended-session marker only for a real Claude Code session: on the
  // working-directory fallback key it would capture every later run in
  // that directory.
  clearSessionMarkers(markerKey, sessionId, { recordEnded: Boolean(nativeId) });
}

// ---------------------------------------------------------------------
// Claude Code native session id.
// ---------------------------------------------------------------------

/**
 * Claude Code's own session id for this invocation. Every hook payload
 * carries it as ``session_id``; the hook environment repeats it as
 * ``CLAUDE_CODE_SESSION_ID``, which is the only source when a caller
 * invokes the script without a hook payload. Returns null when neither
 * is set. This is NOT the Flightdeck session id (see getSessionId) --
 * it keys the per-invocation marker file and rides on the wire as
 * ``context.claude_code_session_id`` so a dashboard session can be
 * traced back to the Claude Code transcript it came from.
 */
export function claudeCodeSessionId(hookEvent = {}, env = process.env) {
  if (hookEvent && typeof hookEvent.session_id === "string" && hookEvent.session_id) {
    return hookEvent.session_id;
  }
  const fromEnv = (env.CLAUDE_CODE_SESSION_ID || "").trim();
  return fromEnv || null;
}

// ---------------------------------------------------------------------
// Session-start de-duplication -- once per session id per machine.
// ---------------------------------------------------------------------

// How long a hook that finds another hook sending its session's
// session_start waits for the server to accept it, so that its own
// event lands after the session_start, which carries the capture
// posture the worker needs to keep the event's content. A session_start
// POST takes at most 2 s.
const SESSION_START_WAIT_MS = 2_500;
// How long a subagent's interior hook leaves the subagent's own
// SubagentStart, whose session_start carries the prompt the subagent was
// given, to claim the child's session_start before sending one itself.
const SUBAGENT_START_GRACE_MS = 1_000;
const SESSION_START_POLL_MS = 50;

async function waitUntil(condition, maxMs) {
  const deadline = Date.now() + maxMs;
  while (!condition() && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, SESSION_START_POLL_MS));
  }
}

/**
 * Send ``sessionId``'s session_start unless it was accepted already or
 * another hook is sending it. Returns the sendEvent result of the POST
 * this call made, with the event it sent as ``payload``, or null when it
 * made none. ``extras.payload``, a ``payload`` an earlier call returned,
 * is sent again as it is: see buildSessionStartPayload.
 */
export async function ensureSessionStarted(server, token, sessionId, basePayload, extras = {}) {
  if (isSessionStarted(sessionId)) return null;
  if (basePayload.parent_session_id) {
    await waitUntil(() => isSessionStarted(sessionId) || isSessionStartClaimed(sessionId), SUBAGENT_START_GRACE_MS);
  }
  if (!claimSessionStart(sessionId)) {
    // Another hook is sending it: let it land before this hook's event.
    await waitUntil(() => isSessionStarted(sessionId) || !isSessionStartClaimed(sessionId), SESSION_START_WAIT_MS);
    return null;
  }
  try {
    return await sendSessionStart(server, token, sessionId, basePayload, extras);
  } finally {
    releaseSessionStart(sessionId);
  }
}

/**
 * The session_start event of ``sessionId``. A server can store an event
 * and answer after the poster has given up on it, and the worker stores
 * an event once per ``id`` and time, so every send of a session's
 * session_start is the same event: SessionStart's retry sends this same
 * object, and a later hook's backstop rebuilds it with the ``id``,
 * ``timestamp`` and turn of the pending one (state.mjs pendingSessionStart),
 * until a session_start is acknowledged. The copy is dropped instead of
 * becoming a second session_start.
 */
export function buildSessionStartPayload(sessionId, basePayload, extras = {}) {
  const { id, timestamp, turnId } = pendingSessionStart(sessionId, {
    id: randomUUID(),
    timestamp: new Date().toISOString(),
    turnId: basePayload.turn_id,
  });
  const startPayload = {
    ...basePayload,
    id,
    turn_id: turnId,
    event_type: "session_start",
    tool_name: null,
    tool_input: null,
    is_subagent_call: false,
    latency_ms: null,
    timestamp,
    // Ingestion requires a non-empty sensor_version on every
    // session_start (plugin parity with the Python sensor's wire
    // contract). Plugin reports its own version since the Python
    // sensor version is not available here; the field's purpose is
    // "what build emitted this session" and the plugin's own version
    // satisfies that.
    sensor_version: PLUGIN_VERSION,
    // Declare capture posture on session_start so the worker can
    // enforce it server-side (parity with the Python sensor). Without
    // this the server treats the session as capture-off and drops the
    // plugin's captured content even though capturePrompts is on.
    capture_prompts: Boolean(extras.capturePrompts),
  };
  const startContext = safeCollectContext({
    claudeCodeVersion: extras.claudeCodeVersion,
    claudeCodeSessionId: extras.claudeCodeSessionId,
    sessionSource: extras.sessionSource,
  });
  if (startContext) startPayload.context = startContext;
  if (extras.model) startPayload.model = extras.model;
  return startPayload;
}

async function sendSessionStart(server, token, sessionId, basePayload, extras) {
  // A hook that held the claim before this one may have sent it.
  if (isSessionStarted(sessionId)) return null;

  const startPayload = extras.payload ?? buildSessionStartPayload(sessionId, basePayload, extras);

  // Mark the session started only once the server has accepted the
  // session_start. If ingestion is down or rejects it, the next hook
  // sends it again: session_start carries the capture posture, and a
  // session whose row was created from a later event (posture unknown,
  // so content is dropped) only learns it from a session_start.
  const sent = await sendEvent(server, token, sessionId, startPayload);
  if (sent.accepted) markSessionStarted(sessionId);
  // Refused for its time (outside ingestion's clock-skew window): that
  // id and time can never be stored, so the next send is a new event.
  else if (sent.clockSkew) clearPendingSessionStart(sessionId);
  return { ...sent, payload: startPayload };
}
