// The Interrupt hook, which Claude Code runs instead of Stop when someone
// stops a turn: the wait until the cut-off turn is final in the transcript,
// and the tool calls the interrupt stopped, which no post-tool hook
// reports (ARCHITECTURE.md, Plugin > Per-turn flush, Tool calls and
// failures).

import { oweToolCall, readOwedToolCalls, releaseOwedToolCall } from "../core/state.mjs";
import { buildMcpToolCallPayload, resolveMcpToolIdentity } from "./mcp.mjs";
import { owedToolCallEntry } from "./tool_events.mjs";
import { buildToolCallPayload } from "./tools.mjs";
import { readToolUses } from "./transcript.mjs";

// How long the hook waits for the last turn to be final. Claude Code writes
// the interrupt marker just before it runs the hook (7 to 15 ms before, in
// the runs recorded), so the wait is for a slow disk. Claude Code runs the
// hook in the foreground, so it is short.
export const INTERRUPT_SETTLE_MS = 1000;
const INTERRUPT_POLL_MS = 50;

/** Whether Claude Code is done with ``turn``'s record: it stopped by itself, or the interrupt marker follows it. */
function isFinal(turn) {
  return turn.interrupted || turn.synthetic || turn.stopReason !== null;
}

/**
 * ``turns`` without a last one that can still change. A turn is sent once,
 * so that one is left to the next flush.
 */
export function finalTurns(turns) {
  return turns.length === 0 || isFinal(turns.at(-1)) ? turns : turns.slice(0, -1);
}

/** Whether the transcript has all it will get of the interrupted turn: a tool it called has its result too. */
function isSettled(turns, transcriptPath) {
  const last = turns.at(-1);
  if (!last || last.interrupted) return true;
  if (!isFinal(last)) return false;
  const called = last.contentBlocks.filter((block) => block?.type === "tool_use");
  if (called.length === 0) return true;
  const uses = readToolUses(transcriptPath);
  return called.every((block) => uses.get(block.id)?.result);
}

/** Wait, up to INTERRUPT_SETTLE_MS, until the transcript's last turn (``read()`` returns its turns) is settled. */
export async function waitForInterruptedTurn(read, transcriptPath) {
  const deadline = Date.now() + INTERRUPT_SETTLE_MS;
  while (!isSettled(read(), transcriptPath) && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, INTERRUPT_POLL_MS));
  }
}

/**
 * Record as owed the tool calls the interrupt stopped while they ran, each
 * as the failure hook would have reported it. The flush that follows sends
 * them after the turns, with the input and the result read back from the
 * transcript (sendOwedToolCalls).
 */
export function oweInterruptedToolCalls({ cfg, sessionId, basePayload, hookEvent, transcriptPath }) {
  const owed = readOwedToolCalls(sessionId);
  const hookName = "PostToolUseFailure";
  for (const [toolUseId, { name: toolName, result }] of readToolUses(transcriptPath)) {
    if (!toolName || !result?.stoppedDuringRun || toolUseId in owed) continue;
    // One that an interrupt of an earlier prompt stopped was reported then.
    if (hookEvent.prompt_id && result.promptId !== hookEvent.prompt_id) continue;
    const fields = { tool_name: toolName, tool_use_id: toolUseId, is_interrupt: true };
    const mcpIdentity = resolveMcpToolIdentity(fields, toolName);
    const call = { cfg, sessionId, basePayload, hookEvent: fields, hookName, timestamp: result.timestamp ?? undefined };
    const payload = mcpIdentity
      ? buildMcpToolCallPayload({ ...call, mcpIdentity })
      : buildToolCallPayload({ ...call, toolName });
    oweToolCall(sessionId, toolUseId, owedToolCallEntry({ payload, hookName, hookEvent: fields, toolName, transcriptPath }));
    // Not held: when the flush stops before it, any later hook sends it.
    releaseOwedToolCall(sessionId, toolUseId);
  }
}
