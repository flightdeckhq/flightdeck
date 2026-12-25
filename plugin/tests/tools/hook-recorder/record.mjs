// Hook recorder for the plugin's contract fixtures: appends each hook's
// stdin payload, with the Claude Code variables the plugin reads, as one
// JSON line to $FD_HOOK_RECORD. Prints nothing, so it never changes what
// the session does. See record-scenarios.mjs.
//
// Only the variables below are kept, and any other plugin-root variable: a
// second one would make the plugin take Claude Code for another program
// (host.mjs). Anything else Claude Code exports to a hook (credentials
// among them) never reaches a fixture.
//
// For the hooks watchedTranscript names it also starts watch.mjs, which notes what
// Claude Code writes to the transcript after the hook started.
import { spawn } from "node:child_process";
import { appendFileSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { completeLines, watchedTranscript } from "./transcript-lines.mjs";

const RECORDED_ENV = [
  "CLAUDECODE",
  "CLAUDE_CODE_ENTRYPOINT",
  "CLAUDE_CODE_SESSION_ATTENDED",
  "CLAUDE_CODE_CHILD_SESSION",
  "CLAUDE_CODE_SESSION_ID",
  "CLAUDE_CODE_EXECPATH",
  "CLAUDE_CODE_REMOTE",
  "CLAUDE_CODE_REMOTE_SESSION_ID",
  "CLAUDE_PLUGIN_ROOT",
  "CLAUDE_PLUGIN_DATA",
  "CLAUDE_PROJECT_DIR",
  "CLAUDE_ENV_FILE",
];
const PLUGIN_ROOT_NAME = /^(?:.+_)?PLUGIN_ROOT$/i;

const out = process.env.FD_HOOK_RECORD;
if (out) {
  let input;
  try {
    input = JSON.parse(readFileSync(0, "utf8"));
  } catch {
    input = null;
  }
  const env = {};
  for (const key of [...RECORDED_ENV, ...Object.keys(process.env).filter((name) => PLUGIN_ROOT_NAME.test(name))]) {
    if (process.env[key] !== undefined) env[key] = process.env[key];
  }
  // When this process started: the earliest moment a hook can act.
  const startedAt = performance.timeOrigin;
  const transcript = watchedTranscript(input);
  if (transcript) {
    // Detached, so the hook itself ends at once: Claude Code waits for this
    // hook, and a wait here would hold back the records being timed.
    const job = {
      hook: input.hook_event_name,
      session_id: input.session_id,
      agent_id: input.agent_id,
      transcript,
      started_at: startedAt,
      lines_at_start: completeLines(transcript).length,
    };
    spawn(process.execPath, [join(dirname(fileURLToPath(import.meta.url)), "watch.mjs"), JSON.stringify(job)], {
      detached: true,
      stdio: "ignore",
    }).unref();
  }
  appendFileSync(out, JSON.stringify({ at: new Date(startedAt).toISOString(), env, input }) + "\n");
}
