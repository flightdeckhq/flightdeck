// The command lines of hooks/hooks.json, run by each shell Claude Code
// may hand them to: sh, bash (Git Bash on Windows), Windows PowerShell 5.1
// and PowerShell 7. A command that is an error in one of them blocks every
// tool call there, so what each does is pinned: when Node.js starts, with
// which arguments and input, and what the hook prints when it does not.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { randomUUID } from "node:crypto";

import { HANDLERS, PLUGIN_ROOT, SHELLS, WINDOWS, hookProcessEnv, runHookCommand } from "./hook_shells.mjs";

const COMMANDS = [...new Set(HANDLERS.map((handler) => handler.command))];
const GATES = COMMANDS.filter((command) => command.includes("--gate"));
const OBSERVERS = COMMANDS.filter((command) => !command.includes("--gate"));

// Larger than a pipe's buffer, with characters of two, three and four
// UTF-8 bytes, so a shell that re-encodes or cuts the input shows.
const PAYLOAD = JSON.stringify({ hook_event_name: "PreToolUse", tool_input: { text: "é漢🛫 \"'`$".repeat(8000) } });

// A plugin whose script records how it was started.
const RECORDER = `
import { writeFileSync } from "node:fs";
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
writeFileSync(process.env.FD_TEST_RECORD, JSON.stringify({ args: process.argv.slice(2), input: Buffer.concat(chunks).toString("base64") }));
console.log("STARTED");
`;

const ENFORCEMENT = [
  { name: "unset", env: {}, on: false },
  { name: "off by the option", env: { CLAUDE_PLUGIN_OPTION_ENFORCEMENT: "false" }, on: false },
  { name: "on by the option", env: { CLAUDE_PLUGIN_OPTION_ENFORCEMENT: "true" }, on: true },
  { name: "on by the variable", env: { FLIGHTDECK_ENFORCEMENT: "1" }, on: true },
  { name: "on by the variable, upper case", env: { FLIGHTDECK_ENFORCEMENT: "TRUE" }, on: true },
  { name: "off by the variable", env: { FLIGHTDECK_ENFORCEMENT: "false" }, on: false },
  {
    name: "off by the variable over the option",
    env: { FLIGHTDECK_ENFORCEMENT: "0", CLAUDE_PLUGIN_OPTION_ENFORCEMENT: "true" },
    on: false,
  },
  {
    name: "an empty variable leaves it to the option",
    env: { FLIGHTDECK_ENFORCEMENT: "", CLAUDE_PLUGIN_OPTION_ENFORCEMENT: "on" },
    on: true,
  },
];

let root;
before(() => {
  root = mkdtempSync(join(tmpdir(), "fd-hook-commands-"));
  mkdirSync(join(root, "recorder plugin", "hooks", "scripts"), { recursive: true });
  writeFileSync(join(root, "recorder plugin", "hooks", "scripts", "observe_cli.mjs"), RECORDER);
  mkdirSync(join(root, "real plugin"));
  for (const part of ["hooks", ".claude-plugin", "package.json"]) {
    cpSync(join(PLUGIN_ROOT, part), join(root, "real plugin", part), { recursive: true });
  }
});
after(() => rmSync(root, { recursive: true, force: true }));

/** Run ``command`` against the recorder plugin; ``started`` is null when Node.js did not run. */
async function record(shell, command, env) {
  const file = join(root, `${randomUUID()}.json`);
  const run = await runHookCommand(shell, command, {
    cwd: root,
    input: PAYLOAD,
    env: hookProcessEnv(join(root, "bin"), {
      CLAUDE_PLUGIN_ROOT: join(root, "recorder plugin"),
      FD_TEST_RECORD: file,
      ...env,
    }),
  });
  let started = null;
  try {
    started = JSON.parse(readFileSync(file, "utf8"));
  } catch {
    /* no record: the script did not run */
  }
  return { ...run, stdout: run.stdout.trim(), started };
}

function assertStarted(run, args) {
  assert.deepEqual({ status: run.status, stdout: run.stdout, stderr: run.stderr }, { status: 0, stdout: "STARTED", stderr: "" });
  assert.deepEqual(run.started?.args, args);
  assert.ok(Buffer.from(run.started.input, "base64").equals(Buffer.from(PAYLOAD)), "stdin arrives byte for byte");
}

it("hooks.json holds one observing command and one gate", () => {
  assert.equal(OBSERVERS.length, 1);
  assert.equal(GATES.length, 1);
});

it("every shell is there on the Windows CI runner", { skip: WINDOWS && process.env.CI ? false : "Windows CI only" }, () => {
  assert.deepEqual(SHELLS.filter((shell) => !shell.path).map((shell) => shell.name), []);
});

for (const shell of SHELLS) {
  describe(`hook commands in ${shell.name}`, { skip: shell.path ? false : `${shell.name} is not installed` }, () => {
    it("the observing command starts Node.js with the hook's input", async () => {
      assertStarted(await record(shell, OBSERVERS[0], {}), []);
    });

    for (const { name, env, on } of ENFORCEMENT) {
      it(`the gate ${on ? "starts Node.js" : "answers without Node.js"} with enforcement ${name}`, async () => {
        const run = await record(shell, GATES[0], env);
        if (on) {
          assertStarted(run, ["--gate"]);
          return;
        }
        // PowerShell answers with an empty decision: another program that
        // runs the plugin through it can take silence for a failure.
        const stdout = shell.kind === "powershell" ? "{}" : "";
        assert.deepEqual(run, { status: 0, stdout, stderr: "", started: null });
      });
    }

    it("the gate prints the deny of a stopped session", async () => {
      const sessionId = randomUUID();
      const data = join(root, `data-${sessionId}`);
      mkdirSync(join(data, "state"), { recursive: true });
      writeFileSync(join(data, "state", `control-${sessionId}.json`), JSON.stringify({ stopped: { reason: "manual stop" } }));
      const run = await runHookCommand(shell, GATES[0], {
        cwd: root,
        input: JSON.stringify({ hook_event_name: "PreToolUse", session_id: randomUUID(), tool_name: "Bash", tool_input: {} }),
        env: hookProcessEnv(join(root, "bin"), {
          CLAUDE_PLUGIN_ROOT: join(root, "real plugin"),
          CLAUDE_PLUGIN_DATA: data,
          CLAUDE_SESSION_ID: sessionId,
          FLIGHTDECK_ENFORCEMENT: "1",
          // A stopped session is denied from its state file; were the gate
          // to ask, this address is not a server.
          FLIGHTDECK_SERVER: "http://127.0.0.1:9",
          FLIGHTDECK_TOKEN: "tok_test",
        }),
      });
      assert.equal(run.status, 0, run.stderr);
      const answer = JSON.parse(run.stdout);
      assert.equal(answer.continue, false);
      assert.equal(answer.hookSpecificOutput.permissionDecision, "deny");
    });
  });
}
