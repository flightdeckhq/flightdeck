// Drives one Claude Code run over its stream-json input: sends user
// messages and control requests, and waits for what the run reports. For
// the hook recorder and the live suite, which run `claude` from PATH
// (README.md: only ever the copy claude-sandbox.sh put there).
import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { homedir, userInfo } from "node:os";

// How often ``when`` asks again: short beside anything it waits for.
const POLL_MS = 20;

/** Throws outside claude-sandbox.sh, where a run would use the user's own
 * `claude`, login and history. */
export function requireSandbox() {
  if (!process.env.CLAUDE_CONFIG_DIR || homedir() === userInfo().homedir) {
    throw new Error("run this through plugin/tests/tools/claude-sandbox.sh; see the README beside it");
  }
}

/**
 * Starts ``claude -p`` with ``args`` and stream-json on both sides.
 *
 *   send(content)       a user message: a string, or content blocks
 *   request(request)    a control request; resolves with its response
 *   next(predicate, what)  the first message matching, seen or to come,
 *                       after the last one ``next`` returned
 *   when(check, what)   the first true answer of ``check()``, for what the
 *                       run does to files
 *   finish()            ends the input and waits for the process; resolves
 *                       with ``{status, stderr, messages}``
 *
 * Every wait fails when the process ends first or ``timeoutMs`` has passed
 * since the start; the whole process group is then killed, hooks included.
 */
export function startClaude(args, { timeoutMs, ...options }) {
  const child = spawn(
    "claude",
    ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", ...args],
    { ...options, stdio: ["pipe", "pipe", "pipe"], detached: true },
  );
  const messages = [];
  const waiters = new Set();
  let from = 0;
  let stderr = "";
  let ended = null;
  const wake = () => {
    for (const check of [...waiters]) check();
  };
  let partial = "";
  child.stdout.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    const lines = (partial + chunk).split("\n");
    partial = lines.pop();
    for (const line of lines) {
      try {
        messages.push(JSON.parse(line));
      } catch {
        // Not a message: a warning some dependency printed.
      }
    }
    wake();
  });
  child.stderr.on("data", (chunk) => (stderr += chunk));
  // Writing to a process that already ended is reported by its exit.
  child.stdin.on("error", () => {});
  const kill = () => {
    try {
      process.kill(-child.pid, "SIGKILL");
    } catch {
      child.kill("SIGKILL");
    }
  };
  const timer = setTimeout(() => {
    stderr += `\nkilled after ${timeoutMs} ms`;
    kill();
  }, timeoutMs);
  const end = (status, error) => {
    if (ended) return;
    clearTimeout(timer);
    if (error) stderr += String(error);
    ended = { status, stderr, messages };
    wake();
  };
  child.on("error", (error) => end(null, error));
  child.on("close", (status) => end(status));

  /** Resolves with the first true answer of ``check``. */
  function until(check, what) {
    return new Promise((resolve, reject) => {
      const attempt = () => {
        const found = check();
        if (!found && !ended) return;
        waiters.delete(attempt);
        if (found) resolve(found);
        else reject(new Error(`claude ended (${ended.status}) before ${what}: ${ended.stderr}`));
      };
      waiters.add(attempt);
      attempt();
    });
  }

  const write = (message) => child.stdin.write(JSON.stringify(message) + "\n");
  return {
    send: (content) => write({ type: "user", message: { role: "user", content }, parent_tool_use_id: null }),
    async request(request) {
      const id = randomUUID();
      write({ type: "control_request", request_id: id, request });
      const answer = await until(
        () => messages.find((m) => m.type === "control_response" && m.response?.request_id === id),
        `the answer to ${request.subtype}`,
      );
      if (answer.response.subtype !== "success") {
        throw new Error(`${request.subtype} was refused: ${answer.response.error}`);
      }
      return answer.response.response;
    },
    next: (predicate, what) =>
      until(() => {
        const index = messages.findIndex((m, i) => i >= from && predicate(m));
        if (index < 0) return null;
        from = index + 1;
        return messages[index];
      }, what),
    async when(check, what) {
      const poll = setInterval(wake, POLL_MS);
      try {
        return await until(check, what);
      } finally {
        clearInterval(poll);
      }
    },
    async finish() {
      child.stdin.end();
      return until(() => ended, "its end");
    },
    kill,
  };
}
