// Other coding agents load plugins made for Claude Code. Under one of
// them the plugin does nothing: no request, no decision, no file. Every
// case runs the entry script itself against a server that records what it
// is sent, and the cases at the end prove that Claude Code is still
// reported where its environment or payload only resembles another host.
import "./clean_env.mjs";
import { after, before, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { once } from "node:events";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { foreignHost } from "../hooks/scripts/claude_code/host.mjs";
import { PLUGIN_ROOT, hookProcessEnv } from "./hook_shells.mjs";

const SCRIPT = join(PLUGIN_ROOT, "hooks", "scripts", "observe_cli.mjs");
const BYTE_ORDER_MARK = "\uFEFF";

let root;
let server;
let address;
let requests;

before(async () => {
  root = mkdtempSync(join(tmpdir(), "fd-host-"));
  server = createServer((req, res) => {
    let body = "";
    req.setEncoding("utf8").on("data", (chunk) => (body += chunk));
    req.on("end", () => {
      requests.push({ path: req.url, body });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end('{"status":"ok"}');
    });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  address = `http://127.0.0.1:${server.address().port}`;
});
beforeEach(() => {
  requests = [];
});
after(() => {
  server.closeAllConnections();
  server.close();
  rmSync(root, { recursive: true, force: true, maxRetries: 20, retryDelay: 250 });
});

/**
 * Run the entry script on ``payload``. No token is set, so a run that
 * gets as far as reading its configuration warns about the default one.
 * ``files`` lists what it wrote to its state and temp directories.
 */
async function runHook(payload, { env = {}, gate = false, enforcement = false, prefix = "" } = {}) {
  const home = join(root, randomUUID());
  const temp = join(home, "tmp");
  const data = join(home, "data");
  mkdirSync(temp, { recursive: true });
  const child = spawn(process.execPath, gate ? [SCRIPT, "--gate"] : [SCRIPT], {
    cwd: root,
    timeout: 60_000,
    windowsHide: true,
    env: hookProcessEnv(join(root, "bin"), {
      TMPDIR: temp,
      TEMP: temp,
      TMP: temp,
      CLAUDE_PLUGIN_ROOT: PLUGIN_ROOT,
      CLAUDE_PLUGIN_DATA: data,
      FLIGHTDECK_SERVER: address,
      ...(enforcement ? { FLIGHTDECK_ENFORCEMENT: "1" } : {}),
      ...env,
    }),
  });
  const out = { stdout: "", stderr: "" };
  for (const name of ["stdout", "stderr"]) {
    child[name].setEncoding("utf8").on("data", (chunk) => (out[name] += chunk));
  }
  child.stdin.on("error", () => {});
  child.stdin.end(prefix + JSON.stringify(payload));
  const [status] = await once(child, "close");
  return { status, ...out, files: [...readdirSync(temp), ...(existsSync(data) ? ["data"] : [])] };
}

const SILENCE = { status: 0, stdout: "", stderr: "", files: [] };

function claudePayload(event) {
  return {
    session_id: randomUUID(),
    cwd: root,
    hook_event_name: event,
    source: "startup",
    tool_name: "Bash",
    tool_input: { command: "ls" },
    tool_use_id: "toolu_host",
  };
}

// The regular hook and the gate, each with enforcement off and on.
const ENTRIES = [
  { entry: "a regular hook", event: "SessionStart", gate: false },
  { entry: "a gate", event: "PreToolUse", gate: true },
].flatMap((entry) => [false, true].map((enforcement) => ({ ...entry, enforcement })));

/** Run ``check(options, payload)`` for every entry of ENTRIES. */
function forEveryEntry(check) {
  for (const { entry, event, gate, enforcement } of ENTRIES) {
    it(`${entry}, enforcement ${enforcement ? "on" : "off"}`, () => check({ gate, enforcement }, claudePayload(event)));
  }
}

describe("a host that sets its own variable to the plugin's directory gets silence", () => {
  for (const [host, names] of [
    ["Copilot CLI", ["PLUGIN_ROOT", "COPILOT_PLUGIN_ROOT"]],
    ["Factory Droid", ["DROID_PLUGIN_ROOT"]],
    ["Grok Build", ["GROK_PLUGIN_ROOT"]],
    ["Codex", ["PLUGIN_ROOT"]],
  ]) {
    describe(host, () => {
      forEveryEntry(async (options, payload) => {
        const env = Object.fromEntries(names.map((name) => [name, PLUGIN_ROOT]));
        assert.deepEqual(await runHook(payload, { ...options, env }), SILENCE);
        assert.deepEqual(requests, []);
      });
    });
  }

  describe("an unknown one, with one line in the log", () => {
    forEveryEntry(async (options, payload) => {
      assert.deepEqual(await runHook(payload, { ...options, env: { ACME_PLUGIN_ROOT: PLUGIN_ROOT } }), {
        ...SILENCE,
        stderr: "flightdeck: ACME_PLUGIN_ROOT says another program runs this plugin; nothing is recorded\n",
      });
      assert.deepEqual(requests, []);
    });
  });
});

describe("Grok Build's payload gets silence without any variable", () => {
  forEveryEntry(async (options, payload) => {
    const grok = { hookEventName: payload.hook_event_name, sessionId: payload.session_id, ...payload };
    assert.deepEqual(await runHook(grok, options), SILENCE);
    assert.deepEqual(requests, []);
  });
});

describe("Cursor is answered {}", () => {
  const EMPTY_ANSWER = { ...SILENCE, stdout: "{}" };
  // The events of Cursor's hooks page.
  const CURSOR_EVENTS = [
    "sessionStart",
    "sessionEnd",
    "beforeSubmitPrompt",
    "preToolUse",
    "postToolUse",
    "postToolUseFailure",
    "subagentStart",
    "subagentStop",
    "beforeShellExecution",
    "afterShellExecution",
    "beforeMCPExecution",
    "afterMCPExecution",
    "beforeReadFile",
    "afterFileEdit",
    "beforeTabFileRead",
    "afterTabFileEdit",
    "afterAgentResponse",
    "afterAgentThought",
    "preCompact",
    "stop",
  ];
  function cursorPayload(event) {
    const id = randomUUID();
    return {
      conversation_id: id,
      session_id: id,
      generation_id: randomUUID(),
      model: "default",
      hook_event_name: event,
      cursor_version: "3.35.2",
      workspace_roots: [root],
      user_email: "user@example.com",
      transcript_path: null,
    };
  }

  for (const event of CURSOR_EVENTS) {
    for (const [name, prefix] of [["", ""], [" behind a byte-order mark", BYTE_ORDER_MARK]]) {
      it(`${event}${name}`, async () => {
        const payload = cursorPayload(event);
        for (const gate of [false, true]) {
          assert.deepEqual(await runHook(payload, { prefix, gate, enforcement: gate }), EMPTY_ANSWER);
        }
        assert.deepEqual(requests, []);
      });
    }
  }

  describe("by its variable alone, whatever else is set", () => {
    forEveryEntry(async (options, payload) => {
      const env = { PLUGIN_ROOT, CURSOR_PLUGIN_ROOT: PLUGIN_ROOT };
      assert.deepEqual(await runHook(payload, { ...options, env }), EMPTY_ANSWER);
      assert.deepEqual(requests, []);
    });
  });
});

describe("Claude Code is still reported", () => {
  for (const [name, options] of [
    ["with nothing else set", {}],
    ["when PLUGIN_ROOT holds another path", { env: { PLUGIN_ROOT: join(PLUGIN_ROOT, "..", "other") } }],
    ["from another agent's hook, whose variables hold another path", { env: { COPILOT_PLUGIN_ROOT: "/opt/other", GROK_PLUGIN_ROOT: "" } }],
    ["in Cursor's terminal", { env: { CURSOR_VERSION: "3.35.2", CURSOR_AGENT: "1", CURSOR_TRACE_ID: "abc" } }],
    ["when FLIGHTDECK_PLUGIN_ROOT is the plugin's directory", { env: { FLIGHTDECK_PLUGIN_ROOT: PLUGIN_ROOT } }],
    ["when its payload follows a byte-order mark", { prefix: BYTE_ORDER_MARK }],
  ]) {
    it(name, async () => {
      const { status, stderr } = await runHook(claudePayload("SessionStart"), options);
      assert.equal(status, 0);
      const events = requests.filter(({ path }) => path === "/ingest/v1/events").map(({ body }) => JSON.parse(body));
      assert.deepEqual(events.map((event) => [event.event_type, event.client_type]), [["session_start", "claude_code"]], stderr);
      requests = [];
      // The gate's heartbeat is what the silent cases above must not send.
      await runHook(claudePayload("PreToolUse"), { ...options, gate: true, enforcement: true });
      assert.equal(requests.length, 1);
    });
  }

  // These catch a payload mark or a known variable that Claude Code itself
  // sends. They cannot catch a second plugin-root variable: when these were
  // recorded, the recorder kept a fixed list of names with only
  // CLAUDE_PLUGIN_ROOT of that kind. It now keeps every such name, so a
  // later recording can. The evidence until then is the strings of the
  // 2.1.339, 2.1.353 and 2.1.358 binaries, which hold no other such name.
  for (const recording of [
    "claude-code-2.1.306-hooks.jsonl",
    join("claude-code-2.1.316", "hooks.jsonl"),
    join("claude-code-2.1.358", "hooks.jsonl"),
  ]) {
    it(`in every hook of ${recording}`, () => {
      const lines = readFileSync(join(PLUGIN_ROOT, "tests", "fixtures", recording), "utf8").trim().split("\n");
      assert.ok(lines.length > 0);
      for (const line of lines) {
        const { env, input } = JSON.parse(line);
        assert.ok(env.CLAUDE_PLUGIN_ROOT);
        assert.equal(foreignHost(input, env), null, line);
      }
    });
  }
});

describe("foreignHost", () => {
  const event = { hook_event_name: "Stop" };

  it("compares names without regard to case", () => {
    assert.equal(foreignHost(event, { Claude_Plugin_Root: "/p", Droid_Plugin_Root: "/p" }).name, "Factory Droid");
    assert.equal(foreignHost(event, { CLAUDE_PLUGIN_ROOT: "/p", flightdeck_plugin_root: "/p" }), null);
  });

  it("compares values exactly", () => {
    for (const value of ["/P", "/p/", "/p ", ""]) {
      assert.equal(foreignHost(event, { CLAUDE_PLUGIN_ROOT: "/p", DROID_PLUGIN_ROOT: value }), null, value);
    }
  });

  it("needs CLAUDE_PLUGIN_ROOT to compare with", () => {
    assert.equal(foreignHost(event, { DROID_PLUGIN_ROOT: "/p" }), null);
    assert.equal(foreignHost(event, { CLAUDE_PLUGIN_ROOT: "", PLUGIN_ROOT: "" }), null);
  });

  it("reads only whole variable names", () => {
    for (const name of ["PLUGIN_ROOT_DIR", "MYPLUGIN_ROOT", "CLAUDE_CODE_PLUGIN_ROOT", "PWD"]) {
      assert.equal(foreignHost(event, { CLAUDE_PLUGIN_ROOT: "/p", [name]: "/p" }), null, name);
    }
  });

  it("takes only string marks from the payload", () => {
    assert.equal(foreignHost({ ...event, cursor_version: null, hookEventName: null }, {}), null);
    assert.equal(foreignHost({ ...event, tool_input: { cursor_version: "1", hookEventName: "x" } }, {}), null);
    assert.equal(foreignHost(null, {}), null);
  });
});
