// Enforcement for Claude Code sessions (ARCHITECTURE.md, Plugin >
// Enforcement). With the user's enforcement option on, a directive that
// a response carries is recorded in the session's control state; the
// PreToolUse and UserPromptSubmit gates then deny tool calls and block
// prompts of a stopped session and show the user budget notices, and the
// next regular hook sends the events the directive owes.

import { NAMESPACE_FLIGHTDECK } from "../agent_id.mjs";
import { boundedToken, displayServerUrl } from "../core/config.mjs";
import { eventsForDirective as eventsInWords, stopCause } from "../core/directives.mjs";
import { log } from "../core/log.mjs";
import { postHeartbeat, redactUserinfo, refusedForGood, sendEvent } from "../core/poster.mjs";
import {
  clearControlState,
  readControlState,
  readOwedDirectives,
  settleOwedDirective,
  takeOwedDirectives,
  updateControlState,
} from "../core/state.mjs";
import { uuid5 } from "../uuid5.mjs";

/** argv flag of the hook entries that only gate. */
export const GATE_FLAG = "--gate";

// The gate asks the server for a pending directive when it last asked
// more than this long ago. Any event POST also returns one, so in a busy
// session the poll rarely runs; in a quiet one, a stop reaches the next
// tool call or prompt within this window.
export const GATE_POLL_IDLE_MS = 5_000;

// Directive ids remembered per session so a directive seen twice is
// applied once; the server delivers each once, so this only guards a
// replayed response.
const MAX_APPLIED_IDS = 50;

// A directive's reason and target model reach the user's terminal and the
// event stream; anything longer than this, or with control characters
// removed, is not a reason or a model id.
const MAX_DIRECTIVE_TEXT_BYTES = 128;

function directiveText(value) {
  if (typeof value !== "string") return null;
  return boundedToken(value.replace(/[\x00-\x1f\x7f]+/g, " "), MAX_DIRECTIVE_TEXT_BYTES);
}

const STOP_ACTIONS = new Set(["shutdown", "shutdown_flavor"]);

/**
 * What the directive events say about Claude Code (core/directives.mjs).
 * ``after_stop`` is absent: Claude Code's refusal is stopMessage, below.
 */
export const CLAUDE_CODE_WORDS = {
  name: "Claude Code",
  integration: "Claude Code plugin",
  stop_effect: "Flightdeck's gate denies the session's further tool calls and prompts",
  warn_outcome: "the user was told",
  degrade: {
    outcome: "advisory, since a hook cannot change Claude Code's model: the user was asked to switch",
    result: "advisory: Claude Code's model cannot be changed from a hook",
    advisory: true,
  },
};

/** The text a stopped session's gates show. */
export function stopMessage(reason) {
  return `Stopped by Flightdeck: ${stopCause(reason)}.`;
}

function noticeFor(directive) {
  if (directive.action === "warn") {
    return "Flightdeck: this session crossed its token budget's warning threshold.";
  }
  const to = typeof directive.degrade_to === "string" && directive.degrade_to ? ` (${directive.degrade_to})` : "";
  return (
    "Flightdeck: this session crossed its token budget's degrade threshold. " +
    `A hook cannot change Claude Code's model; switch to a smaller one with /model${to} to make the budget last.`
  );
}

/**
 * Record ``directive``, delivered for ``sessionId``, in the session's
 * control state. A stop takes effect at once; the events it owes wait in
 * ``pending`` for a hook that can send them, with ``turnId``, the turn the
 * directive arrived in. Ignored with enforcement off.
 */
export function recordDirective(enforcement, sessionId, directive, turnId) {
  if (!enforcement || !sessionId || typeof directive?.action !== "string") return;
  const id = directiveText(directive.id) ?? "";
  updateControlState(sessionId, (state) => {
    const applied = Array.isArray(state.applied) ? state.applied : [];
    if (id && applied.includes(id)) return state;
    const next = { ...state, applied: id ? [...applied, id].slice(-MAX_APPLIED_IDS) : applied };
    next.pending = [
      ...(Array.isArray(state.pending) ? state.pending : []),
      {
        id,
        action: directive.action,
        reason: directiveText(directive.reason) ?? "",
        degrade_to: directiveText(directive.degrade_to),
        turnId,
      },
    ];
    if (STOP_ACTIONS.has(directive.action) && !state.stopped) {
      next.stopped = { reason: next.pending.at(-1).reason, at: new Date().toISOString() };
    }
    if (directive.action === "warn" || directive.action === "degrade") {
      next.notices = [...(Array.isArray(state.notices) ? state.notices : []), noticeFor(next.pending.at(-1))];
    }
    return next;
  });
}

/** The events a recorded directive owes for a Claude Code session, in the order they are sent. */
export function eventsForDirective(directive, basePayload) {
  return eventsInWords(directive, basePayload, CLAUDE_CODE_WORDS);
}

/**
 * The id of the ``type`` event of the owed directive ``key``, the same in
 * every send of it: a hook killed after the server accepted the event
 * leaves it owed, a later one sends it again, and the workers store an
 * event id once.
 */
function directiveEventId(key, type) {
  return uuid5(NAMESPACE_FLIGHTDECK, `flightdeck://claude-code/directive_event/${key}/${type}`);
}

/** Say what becomes of the ``type`` event of a directive the server did not accept. */
function logUnaccepted(server, type, reason, refused) {
  const where = displayServerUrl(server);
  log(
    refused
      ? `[flightdeck] ${where} refused a ${type} event (${reason}); it is not sent again.`
      : `[flightdeck] cannot reach ${where}: ${redactUserinfo(reason)}. a directive's events are kept for a later hook.`,
  );
}

/**
 * Send the events the session's recorded directives owe. A directive stays
 * owed, held by this process, until the server has answered its last
 * event, with the events already done noted beside it. So a failed
 * POST, or a hook killed at any point, leaves the rest for a later hook,
 * in order. One the server refuses as invalid is done too: it would be
 * refused again, and hold back the stop's end. A directive a live process
 * holds is left to it. The events have the turn the directive arrived in,
 * not that of the hook sending them. Returns whether a POST failed.
 */
export async function sendPendingControlEvents({ cfg, sessionId, basePayload }) {
  if (!cfg.enforcement || readOwedDirectives(sessionId).length === 0) return { failed: false };
  let failed = false;
  for (const directive of takeOwedDirectives(sessionId)) {
    const { key, at } = directive;
    const sent = new Set(Array.isArray(directive.sent) ? directive.sent : []);
    const owed = eventsForDirective(directive, { ...basePayload, turn_id: directive.turnId })
      .map((payload, i) => ({
        ...payload,
        id: directiveEventId(key, payload.event_type),
        // A millisecond apart: events of one time are listed in no set order.
        timestamp: new Date(Date.parse(at) + i).toISOString(),
      }))
      .filter((payload) => !sent.has(payload.event_type));
    while (owed.length > 0) {
      const [payload] = owed;
      const result = await sendEvent(cfg.server, cfg.token, sessionId, payload, () => {});
      const refused = !result.clockSkew && refusedForGood(result, payload.timestamp);
      if (!result.accepted) logUnaccepted(cfg.server, payload.event_type, result.reason, refused);
      if (!result.accepted && !refused) {
        // Refused for its time, the event can never be stored with it: the
        // next take gives the directive a new one.
        const fresh = result.clockSkew ? { key: undefined, at: undefined } : {};
        settleOwedDirective(sessionId, key, { ...directive, sent: [...sent], pid: null, ...fresh });
        failed = true;
        break;
      }
      sent.add(payload.event_type);
      owed.shift();
      if (owed.length > 0) settleOwedDirective(sessionId, key, { ...directive, sent: [...sent] });
    }
    if (owed.length === 0) settleOwedDirective(sessionId, key, null);
  }
  return { failed };
}

/**
 * The gate's decision for a hook, over the control state of each of
 * ``sessionIds`` (the session, and for a subagent's hook its child
 * session): a Claude Code hook output, or null to let the call through.
 * Polls the server for a pending directive when the session has been
 * quiet. ``stopOnly`` leaves budget notices for a gate that shows them.
 */
export async function gateDecision({ cfg, hookName, sessionIds, stopOnly = false, now = Date.now() }) {
  if (!cfg.enforcement) return null;
  const ids = sessionIds.filter(Boolean);
  const stopped = () => ids.map((id) => readControlState(id).stopped).find(Boolean);
  if (!stopped()) {
    for (const id of ids) {
      const last = Date.parse(readControlState(id).lastPollAt ?? "") || 0;
      if (now - last < GATE_POLL_IDLE_MS) continue;
      updateControlState(id, (state) => ({ ...state, lastPollAt: new Date(now).toISOString() }));
      await postHeartbeat(cfg.server, cfg.token, id);
    }
  }
  const stop = stopped();
  if (stop) {
    const message = stopMessage(stop.reason);
    if (hookName === "UserPromptSubmit") return { decision: "block", reason: message };
    return {
      continue: false,
      stopReason: message,
      hookSpecificOutput: { hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: message },
    };
  }
  if (stopOnly) return null;
  const notices = [];
  for (const id of ids) {
    if (!(readControlState(id).notices?.length > 0)) continue;
    updateControlState(id, (state) => {
      notices.push(...(Array.isArray(state.notices) ? state.notices : []));
      return { ...state, notices: [] };
    });
  }
  return notices.length > 0 ? { systemMessage: notices.join("\n") } : null;
}

// How long the SessionEnd worker, which no hook follows, waits for a live
// hook that is sending a directive's events: that hook can be killed when
// Claude Code exits, and the worker then sends the rest. A hook spends at
// most TIMEOUT_MS (2 s, core/poster.mjs) on a POST; one second is margin.
export const DIRECTIVE_EVENTS_WAIT_MS = 3_000;
const DIRECTIVE_EVENTS_POLL_MS = 50;

/**
 * At the end of a session, or of a subagent's execution: send what its
 * directives still owe, and drop its control state once nothing is owed.
 * For up to ``waitMs`` it waits for a live hook that holds a directive, and
 * sends what a directive that arrives meanwhile owes. Returns ``stopped``,
 * true when a directive stopped the session: the stop's own events carry
 * its session_end (close_reason directive_shutdown), so the caller sends no
 * other; ``owed``, true when some of them are not accepted yet; and
 * ``failed``, true when that is because a POST failed.
 */
export async function finishControl({ cfg, sessionId, basePayload, waitMs = 0 }) {
  if (!cfg.enforcement) return { stopped: false, owed: false, failed: false };
  const deadline = Date.now() + waitMs;
  let failed = false;
  for (;;) {
    ({ failed } = await sendPendingControlEvents({ cfg, sessionId, basePayload }));
    if (failed || readOwedDirectives(sessionId).length === 0 || Date.now() >= deadline) break;
    await new Promise((resolve) => setTimeout(resolve, DIRECTIVE_EVENTS_POLL_MS));
  }
  const stopped = Boolean(readControlState(sessionId).stopped);
  const owed = readOwedDirectives(sessionId).length > 0;
  // Kept while something is owed: a late hook of the session sends it.
  if (!owed) clearControlState(sessionId);
  return { stopped, owed, failed };
}
