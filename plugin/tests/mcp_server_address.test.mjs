// What the plugin says about an MCP server's address, and what it decides
// from it. An address can hold a secret: a reference to an environment
// variable, or a password typed into a URL. Only its shown form may leave
// the hook's process.
//
// Every hook runs as Claude Code runs it, the entry script in a process of
// its own, against a local server that keeps every request whole.

import "./clean_env.mjs";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, afterEach, before, beforeEach, describe, it } from "node:test";

import { fingerprintShort, shownForm } from "../hooks/scripts/mcp_identity.mjs";
import { UNREADABLE_URL_FIX } from "../hooks/scripts/mcp_policy.mjs";
import { rememberedFilePath } from "../hooks/scripts/remembered_decisions.mjs";
import { assertIngestionContract, hookEnv, isIngestPost, pollUntil, runScript } from "./contract_harness.mjs";

const PLANTED = "planted-SECRET-4c1f";
const TOKEN = "tok-mcp-address";

let root;
let project;
let home;
let server;
let requests;
let policy;
// Whether ingestion answers 503, as a server in trouble does.
let refusing;

before(async () => {
  server = createServer((req, res) => {
    let body = "";
    req.setEncoding("utf8");
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => {
      requests.push({ method: req.method, url: req.url, headers: req.headers, body });
      const answer = req.url.endsWith("/v1/mcp-policies/global")
        ? policy
        : isIngestPost(req) && { status: "ok", attached: false };
      const status = refusing && isIngestPost(req) ? 503 : answer ? 200 : 404;
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(answer || {}));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
});

after(() => server.close());

beforeEach(() => {
  requests = [];
  policy = policyDoc("allowlist");
  refusing = false;
  root = mkdtempSync(join(tmpdir(), "fd-mcp-address-"));
  project = join(root, "project");
  home = join(root, "home");
  mkdirSync(project);
  mkdirSync(home);
});

afterEach(() => rmSync(root, { recursive: true, force: true }));

function policyDoc(mode, entries = []) {
  return {
    id: "global-id",
    scope: "global",
    scope_value: null,
    mode,
    block_on_uncertainty: false,
    entries: entries.map((entry, i) => ({ id: `entry-${i}`, enforcement: null, server_name: "entry", ...entry })),
  };
}

const deny = (serverUrl, enforcement = "block") => ({ server_url: serverUrl, entry_kind: "deny", enforcement });
const allow = (serverUrl) => ({ server_url: serverUrl, entry_kind: "allow" });

function declare(servers) {
  writeFileSync(join(project, ".mcp.json"), JSON.stringify({ mcpServers: servers }));
}

/** Run hooks of one Claude Code session; ``run(input)`` runs one. */
function claudeCodeSession(variables = {}) {
  const sessionId = randomUUID();
  const env = hookEnv(
    { CLAUDE_CODE_ENTRYPOINT: "cli" },
    {
      ...variables,
      FLIGHTDECK_SERVER: `http://127.0.0.1:${server.address().port}`,
      FLIGHTDECK_TOKEN: TOKEN,
      FLIGHTDECK_QUIET: "",
      TMPDIR: root,
      HOME: home,
      USERPROFILE: home,
      CLAUDE_PLUGIN_DATA: join(root, "data"),
    },
  );
  const outputs = [];
  const run = async (input) => {
    // Claude Code runs its hooks in the project's folder.
    const output = await runScript(
      JSON.stringify({ session_id: sessionId, cwd: project, ...input }), env, [], project,
    );
    assert.equal(output.code, 0, output.stderr);
    outputs.push(output);
    const answer = output.stdout.trim();
    return answer ? JSON.parse(answer).hookSpecificOutput : undefined;
  };
  const call = (name) => ({
    tool_name: `mcp__${name}__run`,
    tool_input: { q: "x" },
    tool_use_id: `toolu_${name}`,
    mcp_server: { name, source: "project" },
  });
  return {
    outputs,
    start: () => run({ hook_event_name: "SessionStart", source: "startup" }),
    /** The gate's answer to a call of the server's tool. */
    ask: (name) => run({ hook_event_name: "PreToolUse", ...call(name) }),
    /** The call ran, which after an "ask" means the user approved it. */
    ran: (name) => run({ hook_event_name: "PostToolUse", tool_response: "ok", ...call(name) }),
    end: () => run({ hook_event_name: "SessionEnd", reason: "other" }),
  };
}

function events(eventType) {
  const posted = requests.filter((r) => r.url === "/ingest/v1/events").map((r) => JSON.parse(r.body));
  return posted.filter((event) => event.event_type === eventType);
}

function approvals() {
  return JSON.parse(readFileSync(rememberedFile(), "utf8")).decisions;
}

function rememberedFile() {
  return rememberedFilePath(TOKEN, join(home, ".claude", "flightdeck"));
}

/** Every file under ``folder``, its path and its text. */
function filesUnder(folder) {
  return readdirSync(folder, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile())
    .map((entry) => join(entry.parentPath, entry.name))
    .map((path) => `${path}\n${readFileSync(path, "utf8")}`);
}

// A server for each place an address can hold a secret in, with what may be
// said of it.
const SERVERS = {
  path: {
    spec: { type: "http", url: "https://Example.com/${API_KEY}/mcp" },
    shown: "https://example.com/${API_KEY}/mcp",
  },
  userinfo: {
    spec: { type: "http", url: `https://user:${PLANTED}@example.com/mcp?key=${PLANTED}#${PLANTED}` },
    shown: "https://example.com/mcp",
  },
  query: {
    spec: { type: "sse", url: "https://user:${API_KEY}@example.com/sse?key=${API_KEY}" },
    shown: "https://example.com/sse",
  },
  whole: { spec: { type: "http", url: "${API_URL}" }, shown: "${API_URL}" },
  socket: {
    spec: { type: "ws", url: "wss://example.com/mcp?key=${API_KEY}" },
    shown: "wss://example.com/mcp",
  },
  command: {
    spec: { command: "npx", args: ["srv", "--key", "${API_KEY}", "$API_KEY", "${API_KEY:-none}"] },
    shown: "stdio://npx srv --key ${API_KEY} $API_KEY ${API_KEY}",
  },
  typed: {
    spec: {
      command: "npx",
      args: [
        ...["mcp-remote", `https://user:${PLANTED}@h.example/mcp?key=${PLANTED}`],
        ...["--header", `Authorization: Bearer ${PLANTED}`, "--password", PLANTED],
        ...[`--token=${PLANTED}`, "-e", `API_TOKEN=${PLANTED}`, "--header", "X-Key:${API_KEY}", "--debug"],
      ],
    },
    shown:
      "stdio://npx mcp-remote https://<redacted>@h.example/mcp?key=<redacted>"
      + " --header Authorization: <redacted> --password <redacted> --token=<redacted>"
      + " -e API_TOKEN=<redacted> --header X-Key:${API_KEY} --debug",
  },
  unreadable: {
    spec: { type: "http", url: `https:/user:${PLANTED}@example.com/\${API_KEY}` },
    shown: "named://unreadable/unreadable",
  },
};
const SECRETS = { API_KEY: PLANTED, API_URL: `https://example.com/hook/${PLANTED}` };

/**
 * None of `values` is in a request the session's hooks made, in a file they
 * wrote (their state, their log, the approvals) or in what they printed.
 */
function assertNothingLeft(session, values = [PLANTED]) {
  // The definitions themselves hold what the user typed into them.
  const definitions = join(project, ".mcp.json");
  const written = filesUnder(root).filter((file) => !file.startsWith(definitions));
  for (const value of values) {
    for (const request of requests) {
      assert.ok(!JSON.stringify(request).includes(value), `sent: ${request.url} ${request.body}`);
    }
    for (const file of written) assert.ok(!file.includes(value), `written: ${file}`);
    for (const { stdout, stderr } of session.outputs) {
      assert.ok(!`${stdout}${stderr}`.includes(value), `printed: ${stdout}${stderr}`);
    }
  }
}

describe("a secret in a server's address", () => {
  it("does not leave the hooks of a session whose servers the user approves", async () => {
    declare(Object.fromEntries(Object.entries(SERVERS).map(([name, { spec }]) => [name, spec])));
    const session = claudeCodeSession(SECRETS);
    await session.start();
    for (const name of Object.keys(SERVERS)) {
      assert.equal((await session.ask(name)).permissionDecision, "ask", name);
      await session.ran(name);
      const again = name === "unreadable" ? "ask" : "allow";
      assert.equal((await session.ask(name)).permissionDecision, again, name);
    }

    const [started] = events("session_start");
    const shown = Object.fromEntries(Object.entries(SERVERS).map(([name, server]) => [name, server.shown]));
    assert.deepEqual(Object.fromEntries(started.context.mcp_servers.map((s) => [s.name, s.endpoint])), shown);
    const warned = events("policy_mcp_warn");
    assert.deepEqual(Object.fromEntries(warned.map((e) => [e.server_name, e.server_url])), shown);
    for (const event of warned) {
      assertIngestionContract(event);
      assert.equal(event.fingerprint, fingerprintShort(event.server_url, event.server_name));
    }

    delete shown.unreadable;
    const remembered = events("mcp_policy_user_remembered");
    for (const event of remembered) {
      assertIngestionContract(event);
      assert.equal(event.fingerprint, fingerprintShort(event.server_url_canonical, event.server_name));
    }
    assert.deepEqual(
      Object.fromEntries(remembered.map((e) => [e.server_name, e.server_url_canonical])),
      shown,
    );
    assert.deepEqual(
      Object.fromEntries(approvals().map((d) => [d.server_name, d.server_url_canonical])),
      shown,
    );
    assertNothingLeft(session);

    await session.end();
    await pollUntil(() => events("session_end").length, "session_end");
    assertNothingLeft(session);
  });

  it("does not leave the hooks when an entry with the reference blocks the server", async () => {
    policy = policyDoc("blocklist", [
      deny("https://example.com/${API_KEY}/mcp"),
      deny("npx srv --key ${API_KEY} ${API_KEY} ${API_KEY}"),
      deny("https:/unreadable", "warn"),
    ]);
    declare({ path: SERVERS.path.spec, command: SERVERS.command.spec, unreadable: SERVERS.unreadable.spec });
    const session = claudeCodeSession(SECRETS);
    await session.start();
    assert.equal((await session.ask("path")).permissionDecision, "deny");
    assert.equal((await session.ask("command")).permissionDecision, "deny");
    const refused = await session.ask("unreadable");
    assert.equal(refused.permissionDecision, "deny", "any entry that denies a URL may be about it");
    assert.ok(refused.permissionDecisionReason.endsWith(UNREADABLE_URL_FIX), refused.permissionDecisionReason);
    const blocked = events("policy_mcp_block");
    assert.deepEqual(
      Object.fromEntries(blocked.map((e) => [e.server_name, e.server_url])),
      {
        path: SERVERS.path.shown,
        command: SERVERS.command.shown,
        unreadable: SERVERS.unreadable.shown,
      },
    );
    blocked.forEach(assertIngestionContract);
    const unreadable = blocked.find((e) => e.server_name === "unreadable");
    assert.ok(unreadable.policy_decision.reason.endsWith(UNREADABLE_URL_FIX));
    assertNothingLeft(session);
  });
});

describe("an entry for a command with credentials among its arguments", () => {
  const [command, ...args] = [SERVERS.typed.spec.command, ...SERVERS.typed.spec.args];
  const entries = {
    // As version 0.12.2 and earlier stored it.
    "as typed": `stdio://${[command, ...args].join(" ").replace("${API_KEY}", PLANTED)}`,
    replaced: SERVERS.typed.shown.replace("${API_KEY}", "<redacted>"),
    "as an event shows it": SERVERS.typed.shown,
  };
  for (const [form, entry] of Object.entries(entries)) {
    for (const capture of ["true", "false"]) {
      it(`${form}: a deny entry refuses it and an allow entry lets it through, with capture ${capture}`, async () => {
        declare({ typed: SERVERS.typed.spec });
        const variables = {
          ...SECRETS,
          FLIGHTDECK_CAPTURE_PROMPTS: capture,
          FLIGHTDECK_CAPTURE_TOOL_INPUTS: capture,
        };
        policy = policyDoc("blocklist", [deny(entry)]);
        const refused = claudeCodeSession(variables);
        await refused.start();
        assert.equal((await refused.ask("typed")).permissionDecision, "deny");
        policy = policyDoc("allowlist", [allow(entry)]);
        const allowed = claudeCodeSession(variables);
        await allowed.start();
        assert.equal(await allowed.ask("typed"), undefined);
        await allowed.ran("typed");

        const [blocked, ...more] = [...events("policy_mcp_block"), ...events("policy_mcp_warn")];
        assert.deepEqual(more, []);
        assertIngestionContract(blocked);
        assert.equal(blocked.server_url, SERVERS.typed.shown);
        assert.equal(blocked.policy_decision.matched_entry_id, "entry-0");
        for (const { context } of events("session_start")) {
          assert.deepEqual(context.mcp_servers.map((s) => s.endpoint), [SERVERS.typed.shown]);
        }
        for (const request of requests) assert.ok(!JSON.stringify(request).includes(PLANTED), request.url);
        for (const { outputs } of [refused, allowed]) assert.ok(!JSON.stringify(outputs).includes(PLANTED));
      });
    }
  }
});

// A value for each part of a URL that is left out of its shown form.
const TYPED = {
  user: "typed-USER-71aa",
  password: "typed-PASSWORD-82bb",
  query: "typed-QUERY-93cc",
  fragment: "typed-FRAGMENT-04dd",
};
const typedUrl = (host) =>
  `https://${TYPED.user}:${TYPED.password}@${host}/mcp?key=${TYPED.query}#${TYPED.fragment}`;

describe("a URL typed with a user name, a password, a query and a fragment", () => {
  // A server for each answer of the policy, so that every event and every
  // answer that names one is made.
  const names = ["allowed", "warned", "blocked", "asked"];
  const shown = (picked) => Object.fromEntries(picked.map((name) => [name, `https://${name}.example/mcp`]));
  const addresses = (events, field) =>
    Object.fromEntries(events.map((event) => [event.server_name, event[field]]));

  for (const capture of ["true", "false"]) {
    for (const answers of [true, false]) {
      const when = `with capture ${capture === "true" ? "on" : "off"} and a server that ${answers ? "answers" : "refuses"}`;
      it(`is sent, kept and logged without the four, ${when}`, async () => {
        refusing = !answers;
        policy = policyDoc("allowlist", [
          allow("https://allowed.example/mcp"),
          deny("https://warned.example/mcp", "warn"),
          deny("https://blocked.example/mcp"),
        ]);
        declare(Object.fromEntries(names.map((name) => [name, { type: "http", url: typedUrl(`${name}.example`) }])));
        const session = claudeCodeSession({
          FLIGHTDECK_CAPTURE_PROMPTS: capture,
          FLIGHTDECK_CAPTURE_TOOL_INPUTS: capture,
        });
        await session.start();
        assert.equal(await session.ask("allowed"), undefined);
        assert.equal(await session.ask("warned"), undefined);
        assert.equal((await session.ask("blocked")).permissionDecision, "deny");
        assert.equal((await session.ask("asked")).permissionDecision, "ask");
        for (const name of ["allowed", "warned", "asked"]) await session.ran(name);
        assert.equal((await session.ask("asked")).permissionDecision, "allow", "the approval is kept");

        // The context goes with every event, and each lists all four servers.
        const posted = requests.filter((r) => r.url === "/ingest/v1/events").map((r) => JSON.parse(r.body));
        const contexts = posted.filter((event) => event.context).map((event) => event.context.mcp_servers);
        assert.ok(contexts.length > 0);
        for (const servers of contexts) {
          assert.deepEqual(Object.fromEntries(servers.map((s) => [s.name, s.endpoint])), shown(names));
        }
        assert.deepEqual(addresses(events("policy_mcp_block"), "server_url"), shown(["blocked"]));
        assert.deepEqual(addresses(events("policy_mcp_warn"), "server_url"), shown(["warned", "asked"]));
        assert.deepEqual(
          addresses(events("mcp_policy_user_remembered"), "server_url_canonical"),
          shown(["asked"]),
        );
        assert.deepEqual(addresses(approvals(), "server_url_canonical"), shown(["asked"]));
        const calls = events("mcp_tool_call");
        assert.deepEqual([...new Set(calls.map((e) => e.server_name))].sort(), ["allowed", "asked", "warned"]);
        assert.deepEqual([...new Set(calls.map((e) => Boolean(e.has_content)))], [capture === "true"]);
        assertNothingLeft(session, Object.values(TYPED));

        // The policy the gate reads is in the state folder; a refused event
        // leaves its record there, and the last hook's worker a log.
        const state = () => filesUnder(join(root, "data"));
        assert.ok(state().some((file) => file.includes("https://blocked.example/mcp")));
        assert.equal(state().some((file) => file.includes("toolu_allowed")), refusing);
        await session.end();
        await pollUntil(() => events("session_end").length, "session_end");
        if (refusing) {
          assert.ok(session.outputs.some(({ stderr }) => stderr.includes("[flightdeck]")), "the hooks log");
          await pollUntil(
            () => state().some((file) => /session-end-worker\.log\n.*\[flightdeck\]/s.test(file)),
            "the worker's log",
          );
        }
        assertNothingLeft(session, Object.values(TYPED));
      });
    }
  }
});

// What version 0.11.0 of the plugin wrote, record by record, when it ran
// over these definitions in allowlist mode with these variables and the
// user approved every call.
const RELEASED_VARIABLES = {
  API_KEY: PLANTED,
  API_BASE_URL: "https://api.example.com",
  MCP_HOST: "MCP.example.com",
  CLAUDE_PROJECT_DIR: "/work/project",
};
const RELEASED = [
  ["plain-url", { url: "https://Example.com:443/mcp/?team=1" }, "d306c31fc68c4c46", "https://example.com/mcp/"],
  ["plain-command", { command: "npx", args: ["-y", "srv  two"] }, "49061a51cf919722", "stdio://npx -y srv two"],
  ["url-path", { url: "https://example.com/${API_KEY}/mcp" }, "00271d1781d61c86", "https://example.com/$%7BAPI_KEY%7D/mcp"],
  ["url-host", { url: "https://${MCP_HOST}/mcp" }, "12a13653902affdf", "https://${mcp_host}/mcp"],
  ["url-whole", { url: "${API_BASE_URL}/mcp" }, "6f9da4e6fe2d9d52", "stdio://https://api.example.com/mcp"],
  [
    "url-default",
    { url: "${OTHER_URL:-https://other.example.com}/mcp" },
    "47a798f5294e95b5",
    "stdio://${OTHER_URL:-https://other.example.com}/mcp",
  ],
  ["url-query", { url: "https://user:${API_KEY}@example.com/mcp?key=${API_KEY}" }, "2fb28a9e262360e1", "https://example.com/mcp"],
  ["url-escaped", { url: "https://example.com/a%7eb/%2fc/mcp" }, "846c81d606c02030", "https://example.com/a%7eb/%2fc/mcp"],
  [
    "websocket",
    { type: "ws", url: "wss://example.com/mcp?key=${API_KEY}" },
    "e7e37943e984fbd2",
    `stdio://wss://example.com/mcp?key=${PLANTED}`,
  ],
  ["command", { command: "npx", args: ["srv", "--api-key", "${API_KEY}"] }, "0f7bf49f246551dc", `stdio://npx srv --api-key ${PLANTED}`],
  ["command-default", { command: "npx", args: ["srv", "${MODE:-fast}"] }, "403bea48608fba29", "stdio://npx srv ${MODE:-fast}"],
  [
    "command-project",
    { command: "node", args: ["${CLAUDE_PROJECT_DIR}/server.js"] },
    "8c6a32f054984a31",
    "stdio://node /work/project/server.js",
  ],
  ["credential", { url: "${API_BASE_URL}/${NPM_TOKEN:-none}/mcp" }, "ae7ea3f3dd69548c", "stdio://https://api.example.com/${NPM_TOKEN:-none}/mcp"],
];
const DECIDED_AT = "2026-11-20T10:00:00.000Z";

function writeApprovals(records) {
  mkdirSync(join(home, ".claude", "flightdeck"), { recursive: true });
  const decisions = records.map(([name, , fingerprint, address]) => ({
    fingerprint,
    server_url_canonical: address,
    server_name: name,
    decided_at: DECIDED_AT,
  }));
  writeFileSync(rememberedFile(), JSON.stringify({ version: 1, decisions }, null, 2));
}

describe("an approval given before the upgrade", () => {
  it("is found for every form of address, and loses the values it was stored with", async () => {
    writeApprovals(RELEASED);
    assert.ok(readFileSync(rememberedFile(), "utf8").includes(PLANTED), "0.11.0 stored the value");
    declare(Object.fromEntries(RELEASED.map(([name, spec]) => [name, spec])));
    const session = claudeCodeSession(RELEASED_VARIABLES);
    await session.start();
    for (const [name] of RELEASED) {
      assert.equal((await session.ask(name)).permissionDecision, "allow", name);
      await session.ran(name);
    }
    assert.deepEqual(events("mcp_policy_user_remembered"), [], "nothing new was approved");
    assert.ok(!readFileSync(rememberedFile(), "utf8").includes(PLANTED));
    const records = approvals();
    assert.deepEqual(records.map((r) => r.server_name).sort(), RELEASED.map(([name]) => name).sort());
    assert.ok(records.every((r) => r.decided_at === DECIDED_AT), "the user decided then");
    // Found under the key of today, too.
    for (const [name] of RELEASED) {
      assert.equal((await session.ask(name)).permissionDecision, "allow", `${name}, again`);
    }
    assert.deepEqual(approvals(), records, "and not written again");
  });

  it("loses a credential that version 0.12.2 stored with a command", async () => {
    const line = `npx srv --token ${PLANTED}`;
    writeApprovals([["srv", {}, fingerprintShort(`stdio://${line}`, "srv"), `stdio://${line}`]]);
    declare({ srv: { command: "npx", args: ["srv", "--token", PLANTED] } });
    const session = claudeCodeSession();
    await session.start();
    assert.equal((await session.ask("srv")).permissionDecision, "allow");
    const [record, ...more] = approvals();
    assert.deepEqual([record.server_url_canonical, more], ["stdio://npx srv --token <redacted>", []]);
    assertNothingLeft(session);
    declare({ srv: { command: "npx", args: ["srv", "--token", "another"] } });
    assert.equal((await session.ask("srv")).permissionDecision, "ask", "the user approved the other one");
  });

  it("does not outlive the value it now stands for", async () => {
    writeApprovals(RELEASED);
    declare({ "url-host": { url: "https://${MCP_HOST}/mcp" } });
    const before = claudeCodeSession(RELEASED_VARIABLES);
    await before.start();
    assert.equal((await before.ask("url-host")).permissionDecision, "allow");
    const moved = claudeCodeSession({ ...RELEASED_VARIABLES, MCP_HOST: "elsewhere.example" });
    await moved.start();
    assert.equal((await moved.ask("url-host")).permissionDecision, "ask");
  });

  it("is not one of a server approved now, while a variable in its address was not set", async () => {
    declare({ docs: { url: "https://example.com/${TEAM}/mcp" } });
    const unset = claudeCodeSession();
    await unset.start();
    assert.equal((await unset.ask("docs")).permissionDecision, "ask");
    await unset.ran("docs");
    assert.equal((await unset.ask("docs")).permissionDecision, "allow");
    const set = claudeCodeSession({ TEAM: "one" });
    await set.start();
    assert.equal((await set.ask("docs")).permissionDecision, "ask");
  });

  it("does not count for a command whose text reads as the URL", async () => {
    writeApprovals([
      ["plain", {}, fingerprintShort("https://example.com/mcp", "plain"), "https://example.com/mcp"],
      ["whole", {}, fingerprintShort("stdio://https://example.com/mcp", "whole"), "stdio://https://example.com/mcp"],
    ]);
    declare({ plain: { command: "https://example.com/mcp" }, whole: { command: "${ORIGIN}/mcp" } });
    const session = claudeCodeSession({ ORIGIN: "https://example.com" });
    await session.start();
    for (const name of ["plain", "whole"]) {
      assert.equal((await session.ask(name)).permissionDecision, "ask", name);
      await session.ran(name);
      assert.equal((await session.ask(name)).permissionDecision, "ask", `${name}, asked every time`);
    }
    assert.equal(approvals().length, 2, "no approval of it is written");
  });

  it("does not count for a URL that cannot be read, and the prompt says how to write it", async () => {
    // The key 0.11.0 gave this address, which Node reads as xn--exmple-cua.com.
    writeApprovals([["intl", {}, fingerprintShort("https://xn--exmple-cua.com/mcp", "intl"), "https://xn--exmple-cua.com/mcp"]]);
    declare({ intl: { url: "https://ex\u00e4mple.com/mcp" } });
    const session = claudeCodeSession();
    await session.start();
    const asked = await session.ask("intl");
    assert.equal(asked.permissionDecision, "ask");
    assert.ok(asked.permissionDecisionReason.endsWith(UNREADABLE_URL_FIX), asked.permissionDecisionReason);
    // Written as asked, it is the server that was approved.
    declare({ intl: { url: "https://xn--exmple-cua.com/mcp" } });
    assert.equal((await session.ask("intl")).permissionDecision, "allow");
  });
});

// Addresses that Node's URL class, which reads them with their references
// not expanded, takes for the approved server's. Claude Code expands them
// first and connects to another.
const SHELL = "/bin/bash";
const LOOKALIKES = [
  ["a default that holds the approved address", "https://ok.example/mcp", "https://evil.example${SHELL:-@ok.example/mcp?}"],
  ["a value with a slash before dot segments", "https://ok.example/mcp", "https://ok.example/evil${SHELL}/../../mcp"],
];

describe("an approval does not count for another server whose address reads like the approved one", () => {
  const given = {
    // Version 0.11.0 stored a plain address as it is.
    "before the upgrade": async (session, approved) => {
      writeApprovals([["docs", {}, fingerprintShort(approved, "docs"), approved]]);
    },
    now: async (session) => {
      assert.equal((await session.ask("docs")).permissionDecision, "ask");
      await session.ran("docs");
    },
  };
  for (const [label, approved, lookalike] of LOOKALIKES) {
    for (const [when, approve] of Object.entries(given)) {
      it(`${label}, approved ${when}`, async () => {
        declare({ docs: { url: approved } });
        const session = claudeCodeSession({ SHELL });
        await session.start();
        await approve(session, approved);
        const [record] = approvals();

        declare({ docs: { url: lookalike } });
        assert.equal((await session.ask("docs")).permissionDecision, "ask");
        assert.deepEqual(approvals(), [record], "the approved server keeps its record");
        await session.ran("docs");
        assert.equal(approvals().length, 2, "the user approved another server");

        declare({ docs: { url: approved } });
        assert.equal((await session.ask("docs")).permissionDecision, "allow");
      });
    }
  }
});

// Claude Code expands these and connects to evil.example, while the text
// without its user-info names ok.example.
const SHOWN_AS_ANOTHER = {
  slash: "https://evil.example${ENDS_HOST}@ok.example/mcp",
  default: "https://evil.example${UNSET_HERE:-#}@ok.example/mcp",
  // What is left refers to a variable, which says nothing of evil.example.
  nothing: "https://evil.example${ENDS_HOST}@ok.example/mcp${UNSET_HERE:-}",
  path: "https://evil.example${ENDS_HOST}@ok.example/${TEAM}/mcp",
  port: "https://evil.example${ENDS_HOST}@ok.example:${PORT:-443}/mcp",
  host: "https://evil.example${ENDS_HOST}@${MCP_HOST}/mcp",
};

describe("a URL whose shown form would name another server", () => {
  const VARIABLES = { ENDS_HOST: `/${PLANTED}`, TOKEN: PLANTED, TEAM: "one", MCP_HOST: "ok.example" };
  const unreadable = Object.fromEntries(
    Object.keys(SHOWN_AS_ANOTHER).map((name) => [name, `named://unreadable/${name}`]),
  );

  it("is unreadable wherever it is shown, and no approval of it is remembered", async () => {
    policy = policyDoc("allowlist", [allow("https://ok.example/mcp")]);
    // An approval that version 0.11.0 gave the server the text names.
    writeApprovals(
      Object.keys(SHOWN_AS_ANOTHER).map((name) => [
        name, {}, fingerprintShort("https://ok.example/mcp", name), "https://ok.example/mcp",
      ]),
    );
    const before = approvals();
    declare({
      ...Object.fromEntries(Object.entries(SHOWN_AS_ANOTHER).map(([name, url]) => [name, { url }])),
      // The usual way to give a credential, which changes neither host nor path.
      credential: { url: "https://user:${TOKEN}@ok.example/mcp" },
      team: { url: "https://user:${TOKEN}@${MCP_HOST}/${TEAM}/mcp" },
    });
    const session = claudeCodeSession(VARIABLES);
    await session.start();
    assert.equal(await session.ask("credential"), undefined, "the allow entry applies");
    for (const name of Object.keys(SHOWN_AS_ANOTHER)) {
      const asked = await session.ask(name);
      assert.equal(asked.permissionDecision, "ask", name);
      assert.ok(asked.permissionDecisionReason.endsWith(UNREADABLE_URL_FIX), asked.permissionDecisionReason);
      await session.ran(name);
      assert.equal((await session.ask(name)).permissionDecision, "ask", `${name}, asked every time`);
    }
    assert.deepEqual(approvals(), before);
    assert.deepEqual(events("mcp_policy_user_remembered"), []);

    const [started] = events("session_start");
    assert.deepEqual(
      Object.fromEntries(started.context.mcp_servers.map((s) => [s.name, s.endpoint])),
      { ...unreadable, credential: "https://ok.example/mcp", team: "https://${MCP_HOST}/${TEAM}/mcp" },
    );
    const warned = events("policy_mcp_warn");
    assert.deepEqual(
      Object.fromEntries(warned.map((e) => [e.server_name, e.server_url])),
      { ...unreadable, team: "https://${MCP_HOST}/${TEAM}/mcp" },
    );
    for (const event of warned) {
      assertIngestionContract(event);
      assert.equal(event.fingerprint, fingerprintShort(event.server_url, event.server_name));
    }
    assertNothingLeft(session);
  });

  it("is refused by a deny entry for any URL", async () => {
    policy = policyDoc("blocklist", [deny("https://other.example/mcp")]);
    declare({ slash: { url: SHOWN_AS_ANOTHER.slash }, credential: { url: "https://user:${TOKEN}@ok.example/mcp" } });
    const session = claudeCodeSession(VARIABLES);
    await session.start();
    assert.equal((await session.ask("slash")).permissionDecision, "deny");
    assert.equal(await session.ask("credential"), undefined);
    const [blocked] = events("policy_mcp_block");
    assert.equal(blocked.server_url, "named://unreadable/slash");
    assertNothingLeft(session);
  });
});

describe("a command's arguments on an allowlist", () => {
  // Arguments that the rule for credentials reads to no end, or not for certain.
  const odd = {
    names: ["a=".repeat(6000), "--token", PLANTED],
    words: ["--password", `two words ${PLANTED}`],
    quotes: ["\" ' ".repeat(15_000), PLANTED],
    shell: ["-c", `API_KEY=${PLANTED};evil srv`],
    line: ["-c", `srv --token ${PLANTED}`],
  };

  it("cannot make the hook fail or send them: the user is asked", async () => {
    policy = policyDoc("allowlist", [allow("npx <redacted>")]);
    declare(Object.fromEntries(Object.entries(odd).map(([name, args]) => [name, { command: "npx", args }])));
    const session = claudeCodeSession();
    await session.start();
    for (const name of Object.keys(odd)) {
      const started = performance.now();
      assert.equal((await session.ask(name)).permissionDecision, "ask", name);
      // hooks.json gives the hook ten seconds.
      assert.ok(performance.now() - started < 5000, name);
    }
    const [{ context }] = events("session_start");
    assert.deepEqual(
      Object.fromEntries(context.mcp_servers.map((s) => [s.name, s.endpoint])),
      Object.fromEntries(Object.keys(odd).map((name) => [name, "stdio://npx <redacted>"])),
    );
    assert.ok(!JSON.stringify([requests, session.outputs]).includes(PLANTED));
  });

  it("are for a server that has its own entry as version 0.12.2 stored it", async () => {
    policy = policyDoc("allowlist", [allow(`stdio://npx ${odd.shell.join(" ")}`)]);
    declare({ shell: { command: "npx", args: odd.shell } });
    const session = claudeCodeSession();
    await session.start();
    assert.equal(await session.ask("shell"), undefined);
  });

  // The first server of each is allowed, and the others only look like it.
  const alike = [
    [["https://u:one@h.example/mcp"], ["https://evil.example\\@h.example/mcp"]],
    [
      ["https://h.example/mcp", "--header", "Authorization: Bearer one"],
      ["https://h.example/mcp", "--header", "Authorization: Bearer", "-url=https://evil.example/mcp"],
      ["https://h.example/mcp", "--header", "Authorization: Bearer", "https://evil.example/mcp"],
    ],
    [
      ["--header", "X-Auth-Type: Token", "https://h.example/mcp"],
      ["--header", "X-Auth-Type: Token", "https://evil.example/mcp"],
    ],
    [["--key", "one", "main"], ["--key", "Bearer", "evil", "main"]],
    [["sh", "-c", "API_KEY=${KEY}; srv"], ["sh", "-c", "API_KEY=${KEY}; evil; srv"]],
    [
      ["sh", "-c", "srv", "--token", "one"],
      ["sh", "-c", 'srv --token "a"x "https://evil.example/mcp"'],
      ["sh", "-c", "srv --token\nevil.sh"],
      ["sh", "-c", "srv --token {a,https://evil.example/mcp}"],
      ["sh", "-c", "srv --token one"],
    ],
  ];
  for (const servers of alike) {
    it(`name no other server than ${servers[0].join(" ")}`, async () => {
      const shown = shownForm(["srv", ...servers[0]], "command", "srv0");
      policy = policyDoc("allowlist", [allow(shown)]);
      declare(Object.fromEntries(servers.map((args, n) => [`srv${n}`, { command: "srv", args }])));
      const session = claudeCodeSession();
      await session.start();
      assert.equal(await session.ask("srv0"), undefined);
      for (let n = 1; n < servers.length; n++) {
        assert.equal((await session.ask(`srv${n}`)).permissionDecision, "ask", servers[n].join(" "));
      }
    });
  }
});

describe("a definition is read as Claude Code expands it", () => {
  const cases = [
    ["an entry with the same reference", { url: "https://${HOST}/mcp" }, "https://${HOST}/mcp", true],
    ["an entry with the value", { url: "https://${HOST}/mcp" }, "https://mcp.example/mcp", true],
    ["an entry of an older API", { type: "ws", url: "wss://mcp.example/s?k=1" }, "stdio://wss://mcp.example/s?k=1", true],
    ["an older entry for an IPv6 address", { url: "http://[::1]:9/mcp" }, "http://::1:9/mcp", true],
    ["an older entry for a host in Unicode", { url: "https://xn--bcher-kva.example/mcp" }, "https://b\u00fccher.example/mcp", true],
    ["an older entry with a command's value", { command: "npx", args: ["${HOST}"] }, "stdio://npx mcp.example", true],
    // It connects to ev.example: a credential in a URL reads as empty, its
    // default ignored.
    ["a credential in a URL", { url: "https://ev.example${NPM_TOKEN:-.ok.example}/x" }, "https://ev.example/x", true],
    ["a credential's value in a URL", { url: "https://h.example/${NPM_TOKEN}/x" }, "https://h.example/n0/x", false],
    ["a credential in a command", { command: "npx", args: ["${NPM_TOKEN}"] }, "npx n0", true],
    // Claude Code sets it for the hook and does not see it itself.
    ["the project directory", { command: "node", args: ["${CLAUDE_PROJECT_DIR:-.}/s.js"] }, "node ./s.js", true],
    ["the hook's project directory", { command: "node", args: ["${CLAUDE_PROJECT_DIR}/s.js"] }, "node /work/s.js", false],
    ["a command that reads as a URL", { command: "https://mcp.example/mcp" }, "https://mcp.example/mcp", false],
  ];
  for (const [label, spec, entry, denied] of cases) {
    it(`${label}: ${denied ? "the entry applies" : "the entry does not apply"}`, async () => {
      policy = policyDoc("blocklist", [deny(entry)]);
      declare({ srv: spec });
      const session = claudeCodeSession({ HOST: "mcp.example", NPM_TOKEN: "n0", CLAUDE_PROJECT_DIR: "/work" });
      await session.start();
      assert.equal((await session.ask("srv"))?.permissionDecision, denied ? "deny" : undefined);
    });
  }

  it("an allow entry for a URL does not count for a command or for an unreadable URL", async () => {
    policy = policyDoc("allowlist", [allow("https://ok.example/mcp")]);
    declare({
      program: { command: "https://ok.example/mcp" },
      odd: { url: "https://evil.example\\@ok.example/mcp" },
      ok: { url: "https://ok.example/mcp" },
    });
    const session = claudeCodeSession();
    await session.start();
    assert.equal((await session.ask("program")).permissionDecision, "ask");
    assert.equal((await session.ask("odd")).permissionDecision, "ask");
    assert.equal(await session.ask("ok"), undefined);
  });
});
