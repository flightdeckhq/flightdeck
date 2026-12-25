// The lines of a transcript that Claude Code may still be writing.
import { readFileSync } from "node:fs";

/** The complete lines of ``path``; none when it does not exist yet. */
export function completeLines(path) {
  let text;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    return [];
  }
  const lines = text.split("\n");
  // What follows the last line break is not finished.
  lines.pop();
  return lines;
}

// The hooks the plugin answers by waiting for the transcript, and the
// payload field naming the one it reads.
const WATCHED = { SubagentStop: "agent_transcript_path", Interrupt: "transcript_path" };

/** The transcript to watch after a hook with this payload, if any. */
export function watchedTranscript(input) {
  return input?.[WATCHED[input.hook_event_name]];
}
