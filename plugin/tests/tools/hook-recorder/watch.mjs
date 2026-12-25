// Started by record.mjs, detached: watches a transcript for WATCH_MS after
// a hook started, then appends one JSON line to $FD_HOOK_RECORD.timings:
//
//   {hook, session_id, agent_id, transcript, started_at, watched_ms,
//    before: [record...], after: [record...]}
//
// ``before`` is the end of the file when the hook ran, ``after`` what was
// written since. A record is described by its shape, never its text:
// ``stamped_ms`` is its own timestamp and ``seen_ms`` when it was on disk,
// both counted from the hook's start.
import { appendFileSync } from "node:fs";

import { completeLines } from "./transcript-lines.mjs";

// Longer than the plugin waits after either hook (2 s after SubagentStop),
// so a record that comes too late for it still shows.
const WATCH_MS = 3_000;
// Bounds how late ``seen_ms`` can be.
const POLL_MS = 10;
// Enough of the end of the file to show the turn the hook followed.
const RECORDS_BEFORE = 4;
// The text Claude Code writes as a user record when a turn is interrupted.
const INTERRUPT_MARKER = /^\[Request interrupted/;

const job = JSON.parse(process.argv[2]);

function describe(line) {
  let rec;
  try {
    rec = JSON.parse(line);
  } catch {
    return { type: "unreadable" };
  }
  const out = { type: rec.type };
  const kind = rec.subtype ?? rec.attachment?.type;
  if (kind) out.kind = kind;
  const content = rec.message?.content;
  const blocks = typeof content === "string" ? [{ type: "text", text: content }] : content;
  if (Array.isArray(blocks)) {
    out.blocks = blocks.map((b) => (b.type === "tool_use" ? `tool_use ${b.name}` : b.type));
    if (rec.type === "user" && blocks.some((b) => INTERRUPT_MARKER.test(b.text ?? ""))) out.interrupt_marker = true;
  }
  if (rec.type === "assistant") {
    out.message_id = rec.message?.id;
    out.stop_reason = rec.message?.stop_reason ?? null;
  }
  const stamped = Date.parse(rec.timestamp ?? "");
  if (Number.isFinite(stamped)) out.stamped_ms = Math.round(stamped - job.started_at);
  return out;
}

const now = () => performance.timeOrigin + performance.now() - job.started_at;
const after = [];
let known = job.lines_at_start;
const before = completeLines(job.transcript).slice(Math.max(0, known - RECORDS_BEFORE), known).map(describe);

function look() {
  const lines = completeLines(job.transcript);
  const seen = Math.round(now());
  for (; known < lines.length; known += 1) after.push({ ...describe(lines[known]), seen_ms: seen });
  if (seen < WATCH_MS) {
    setTimeout(look, POLL_MS);
    return;
  }
  const { hook, session_id, agent_id, transcript, started_at } = job;
  const line = {
    hook,
    session_id,
    agent_id,
    transcript,
    started_at: new Date(started_at).toISOString(),
    watched_ms: seen,
    before,
    after,
  };
  appendFileSync(`${process.env.FD_HOOK_RECORD}.timings`, JSON.stringify(line) + "\n");
}
look();
