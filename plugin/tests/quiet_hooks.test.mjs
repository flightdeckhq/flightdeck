// Claude Code shows the user every hook that fails, an asynchronous one
// included. So whatever happens to the Flightdeck server or the state
// directory, every handler hooks/hooks.json registers exits 0 and prints
// nothing, except SessionStart's one notice. A missing Node.js is another
// matter: no plugin code runs then, and the failure shown is the message.
// The handlers are read from hooks.json, so one added later is covered.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer as createHttpServer } from "node:http";
import { createServer as createTcpServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { randomUUID } from "node:crypto";

import { SESSION_END_WORKER_GRACE_MAX_MS } from "../hooks/scripts/claude_code/session_end.mjs";
import { HANDLERS, PLUGIN_ROOT, SHELLS, WINDOWS, hookProcessEnv, runHookCommand } from "./hook_shells.mjs";

// The shell of a machine without Git Bash on Windows, where a failing
// hook costs the most (it blocks the tool call); `sh` everywhere else.
const SHELL = SHELLS.find((shell) => shell.name === (WINDOWS ? "powershell" : "sh"));
const SCRIPT = join(PLUGIN_ROOT, "hooks", "scripts", "observe_cli.mjs");

// 30 handlers against four servers, up to six seconds each: run in
// sequence they take minutes. Eight at once keeps the file under a minute
// without starving the hooks' own two-second request timeout of CPU.
const CONCURRENCY = 8;

let root;
let transcript;
const servers = [];

async function listen(server) {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return `http://127.0.0.1:${server.address().port}`;
}

/** An address nothing listens on: a port just opened and closed again. */
async function refusedAddress() {
  const server = createTcpServer();
  const address = await listen(server);
  server.close();
  await once(server, "close");
  return address;
}

before(() => {
  root = mkdtempSync(join(tmpdir(), "fd-quiet-"));
  transcript = join(root, "transcript.jsonl");
  const timestamp = new Date().toISOString();
  const records = [
    { type: "user", uuid: "u1", timestamp, message: { role: "user", content: "hi" } },
    {
      type: "assistant",
      uuid: "a1",
      parentUuid: "u1",
      timestamp,
      requestId: "req_quiet",
      message: {
        id: "msg_quiet",
        role: "assistant",
        model: "claude-haiku-5-5",
        content: [{ type: "text", text: "done" }],
        stop_reason: "end_turn",
        usage: { input_tokens: 3, output_tokens: 1 },
      },
    },
  ];
  writeFileSync(transcript, records.map((record) => JSON.stringify(record)).join("\n") + "\n");
});
after(async () => {
  for (const server of servers) {
    server.closeAllConnections();
    server.close();
  }
  // Windows refuses to delete a file a process just ending still holds.
  rmSync(root, { recursive: true, force: true, maxRetries: 20, retryDelay: 250 });
});

/** A hook event with the fields the plugin reads from any of them. */
function payloadFor({ event, matcher }) {
  return {
    hook_event_name: event,
    session_id: randomUUID(),
    cwd: root,
    transcript_path: transcript,
    permission_mode: "default",
    tool_name: matcher === "^mcp__" ? "mcp__reference__echo" : "Bash",
    tool_input: { command: "echo hi" },
    tool_response: { stdout: "hi", stderr: "", interrupted: false },
    tool_use_id: "toolu_quiet",
    prompt: "hi",
    error: "unknown",
    source: "startup",
    trigger: "manual",
    compact_summary: "summary",
    from_model: "claude-haiku-5-5",
    to_model: "claude-sonnet-5-5",
    notification_type: "idle_prompt",
    message: "waiting",
    reason: "other",
    task_id: "1",
    task_subject: "a task",
    old_cwd: root,
    new_cwd: root,
    directory: root,
    command_name: "probe",
    mcp_server_name: "reference",
    ...(event.startsWith("Subagent")
      ? { agent_id: "agent-1", agent_type: "Explore", agent_transcript_path: transcript, last_assistant_message: "done" }
      : {}),
  };
}

function quietEnv(extra) {
  return hookProcessEnv(join(root, "bin"), {
    CLAUDE_PLUGIN_ROOT: PLUGIN_ROOT,
    // Off, the gates would not start Node.js (hook_commands.test.mjs).
    FLIGHTDECK_ENFORCEMENT: "1",
    FLIGHTDECK_TOKEN: "tok_test",
    // SessionEnd waits for its detached worker as long as it may, so the
    // worker is done with the state directory when it is deleted.
    FLIGHTDECK_SESSION_END_GRACE_MS: String(SESSION_END_WORKER_GRACE_MAX_MS),
    ...extra,
  });
}

/** Whether ``stdout`` is one JSON object with nothing but a message for the user. */
function isNotice(stdout) {
  const answer = JSON.parse(stdout);
  return Object.keys(answer).join() === "systemMessage" && answer.systemMessage.startsWith("Flightdeck: ");
}

const TROUBLES = [
  { name: "a port nothing listens on", address: refusedAddress },
  {
    name: "a server that never answers",
    address: () => {
      const server = createHttpServer(() => {});
      servers.push(server);
      return listen(server);
    },
  },
  {
    name: "a server that answers 500",
    address: () => {
      const server = createHttpServer((req, res) => {
        req.resume();
        res.writeHead(500, { "Content-Type": "application/json" });
        res.end('{"error":"internal error"}');
      });
      servers.push(server);
      return listen(server);
    },
  },
  {
    // A plain file where the directory belongs: removing permissions
    // stops neither root nor Windows from writing.
    name: "a state directory that cannot be written",
    address: refusedAddress,
    // SessionStart shows its notice once per session, and cannot record
    // here that it did, so it shows none.
    notice: false,
    prepare: (data) => {
      mkdirSync(data);
      writeFileSync(join(data, "state"), "");
    },
  },
];

for (const { name, address, prepare, notice = true } of TROUBLES) {
  describe(`every registered hook stays quiet with ${name}`, { concurrency: CONCURRENCY }, () => {
    let server;
    before(async () => {
      server = await address();
    });
    for (const handler of HANDLERS) {
      const gate = handler.command.includes("--gate");
      const label = [handler.event, handler.matcher, gate && "(gate)"].filter(Boolean).join(" ");
      it(label, async () => {
        const data = join(root, randomUUID());
        prepare?.(data);
        const run = await runHookCommand(SHELL, handler.command, {
          cwd: root,
          input: JSON.stringify(payloadFor(handler)),
          env: quietEnv({ CLAUDE_PLUGIN_DATA: data, FLIGHTDECK_SERVER: server }),
        });
        assert.equal(run.status, 0, `exit status; stderr: ${run.stderr}`);
        if (notice && handler.event === "SessionStart") assert.ok(isNotice(run.stdout), run.stdout);
        else assert.equal(run.stdout, "");
      });
    }
  });
}

/** Start the entry script itself, without a shell in between. */
function startScript(extra) {
  const child = spawn(process.execPath, [SCRIPT], {
    cwd: root,
    env: quietEnv({ CLAUDE_PLUGIN_DATA: join(root, randomUUID()), ...extra }),
    timeout: 60_000,
    windowsHide: true,
  });
  child.stdin.on("error", () => {});
  return child;
}

describe("the entry script exits 0 when", () => {
  for (const { stream, event } of [
    // Stop writes the failed-request line, SessionStart its notice.
    { stream: "stderr", event: "Stop" },
    { stream: "stdout", event: "SessionStart" },
  ]) {
    it(`whoever reads its ${stream} has gone away`, async () => {
      const child = startScript({ FLIGHTDECK_SERVER: await refusedAddress() });
      const closed = once(child, "close");
      child[stream].destroy();
      await once(child[stream], "close");
      child[stream === "stderr" ? "stdout" : "stderr"].resume();
      // The script writes only after it has read its input to the end.
      child.stdin.end(JSON.stringify(payloadFor({ event })));
      const [status] = await closed;
      assert.equal(status, 0);
    });
  }

  for (const [kind, failure] of [
    ["an exception is thrown outside main()", 'setImmediate(() => { throw new Error("boom"); });'],
    ["a promise is rejected with no handler", 'Promise.reject(new Error("boom"));'],
  ]) {
    it(kind, async () => {
      // The first request the hook makes sets the failure off.
      const preload = `let done = false; globalThis.fetch = async () => { if (!done) { done = true; ${failure} } throw new TypeError("fetch failed"); };`;
      const child = startScript({
        FLIGHTDECK_SERVER: await refusedAddress(),
        NODE_OPTIONS: `--import=data:text/javascript,${encodeURIComponent(preload)}`,
      });
      let stderr = "";
      child.stderr.setEncoding("utf8").on("data", (chunk) => (stderr += chunk));
      let stdout = "";
      child.stdout.setEncoding("utf8").on("data", (chunk) => (stdout += chunk));
      child.stdin.end(JSON.stringify(payloadFor({ event: "Stop" })));
      const [status] = await once(child, "close");
      assert.equal(status, 0, stderr);
      assert.equal(stdout, "");
      const lines = stderr.split("\n").filter((line) => line.includes("boom"));
      assert.deepEqual(lines, ["[flightdeck] WARN: hook failed: boom"]);
    });
  }
});
