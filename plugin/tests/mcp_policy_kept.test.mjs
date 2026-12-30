// The MCP policy of a running session when it cannot be fetched again.
// Claude Code runs SessionStart after a compaction and on a resume too, and
// each fetches the policy. One whose fetch fails must leave the session as
// it was: with no policy nothing is refused. The real hooks run here against
// a server that answers for the API and for ingestion.

import "./clean_env.mjs";
import { after, before, describe, it } from "node:test";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, utimesSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { join } from "node:path";

import { hookEnv, isIngestPost, privateTmp, runScript, signalledAt } from "./contract_harness.mjs";

const TOKEN = "ftd_planted-token-7c1d";
const FLAVOR = "claude-code";
const API_ERROR = (error) => ({ status: 404, body: JSON.stringify({ error }) });

const deny = (serverUrl) => ({ id: `deny ${serverUrl}`, server_url: serverUrl, server_name: "entry", entry_kind: "deny", enforcement: "block" });
const globalPolicy = (mode, ...entries) => ({ id: "global-id", scope: "global", mode, block_on_uncertainty: false, entries });
const flavorPolicy = (...entries) => ({ id: "flavor-id", scope: "flavor", scope_value: FLAVOR, block_on_uncertainty: false, entries });

/** The servers of the project: one a global entry denies, one the flavor's does, one no entry names. */
const SERVERS = { globally: "https://globally.example/mcp", flavored: "https://flavored.example/mcp", unnamed: "https://unnamed.example/mcp" };

let server;
/** An address that refuses connections: a port that was free a moment ago. */
let refused;
/** What the API answers a session, by its token: ``{global, flavor}``, each a policy, ``{status, body}`` or "never". */
const answers = new Map();

before(async () => {
  server = createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      const send = (status, body, type = "application/json") => {
        res.writeHead(status, { "Content-Type": type });
        res.end(body);
      };
      if (isIngestPost(req)) return send(200, '{"status":"ok","attached":false}');
      const scope = { "/api/v1/mcp-policies/global": "global", [`/api/v1/mcp-policies/${FLAVOR}`]: "flavor" }[req.url];
      const answer = answers.get(req.headers.authorization)?.[scope];
      if (answer === "never") return undefined;
      if (answer === undefined) return send(404, "404 page not found\n", "text/plain");
      return "status" in answer ? send(answer.status, answer.body) : send(200, JSON.stringify(answer));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const gone = createServer();
  await new Promise((resolve) => gone.listen(0, "127.0.0.1", resolve));
  refused = { FLIGHTDECK_SERVER: `http://127.0.0.1:${gone.address().port}` };
  await new Promise((resolve) => gone.close(resolve));
});
after(() => {
  server.closeAllConnections();
  server.close();
});

/** A Claude Code session in a project that declares SERVERS. */
function session() {
  const root = mkdtempSync(join(privateTmp, "kept-"));
  const project = join(root, "project");
  mkdirSync(project);
  writeFileSync(
    join(project, ".mcp.json"),
    JSON.stringify({ mcpServers: Object.fromEntries(Object.entries(SERVERS).map(([name, url]) => [name, { type: "http", url }])) }),
  );
  const token = `${TOKEN}-${randomUUID()}`;
  const env = hookEnv(
    {},
    {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${server.address().port}`,
      FLIGHTDECK_TOKEN: token,
      FLIGHTDECK_BILLING_MODE: "subscription",
      FLIGHTDECK_SESSION_END_GRACE_MS: "10000",
      CLAUDE_PLUGIN_DATA: join(root, "data"),
      TMPDIR: root,
      HOME: root,
      USERPROFILE: root,
    },
  );
  const native = randomUUID();
  const hook = (name, extra = {}, over = {}) =>
    runScript(JSON.stringify({ hook_event_name: name, session_id: native, cwd: project, ...extra }), { ...env, ...over }, [], project);
  return {
    env,
    state: join(root, "data", "state"),
    hook,
    /** Set what the API answers from here on. */
    answer: (global, flavor) => answers.set(`Bearer ${token}`, { global, flavor }),
    /** SessionStart; returns the lines it logged about the policy. */
    start: async (source, over) => {
      const { code, stdout, stderr } = await hook("SessionStart", { source }, over);
      assert.equal(code, 0, stderr);
      assert.equal(stdout, "", "the user is shown nothing");
      assert.ok(!stderr.includes(TOKEN), "no token in the log");
      return stderr.split("\n").filter((line) => line.includes("MCP policy"));
    },
    /** What the gate answers to a call of each server's tool: "deny", "ask", or null when it lets it through. */
    gate: async () => {
      const said = await Promise.all(
        Object.keys(SERVERS).map(async (name) => {
          const { stdout } = await hook("PreToolUse", { tool_name: `mcp__${name}__run`, tool_input: {}, mcp_server: { name, source: "project" } });
          return [name, stdout ? JSON.parse(stdout).hookSpecificOutput.permissionDecision : null];
        }),
      );
      return Object.fromEntries(said);
    },
  };
}

const NOTHING_REFUSED = { globally: null, flavored: null, unnamed: null };
// An allowlist asks about a server no entry names; a blocklist lets it through.
const REFUSED = {
  allowlist: { globally: "deny", flavored: "deny", unnamed: "ask" },
  blocklist: { globally: "deny", flavored: "deny", unnamed: null },
};
const policiesOf = (mode) => [globalPolicy(mode, deny(SERVERS.globally)), flavorPolicy(deny(SERVERS.flavored))];

const both = (answer) => [answer, answer];
/** Every way a fetch can fail: what the API answers, or null when nothing does. */
const FAILURES = [
  ["nothing listens at the address", null, /ECONNREFUSED/],
  ["the server never answers", both("never"), /timeout/],
  ["it answers 500", both({ status: 500, body: '{"error":"internal server error"}' }), /HTTP 500/],
  ["it answers 503 with a page", both({ status: 503, body: "<html>planted-page</html>" }), /HTTP 503/],
  ["it answers 401", both({ status: 401, body: '{"error":"invalid token"}' }), /HTTP 401/],
  ["a proxy or a wrong address answers 404", both({ status: 404, body: "404 page not found\n" }), /HTTP 404/],
  ["it answers a page", both({ status: 200, body: "<html>planted-page</html>" }), /no policy/],
  ["it answers half a policy", both({ status: 200, body: '{"id":"planted-page","mo' }), /no policy/],
  ["it answers nothing", both({ status: 200, body: "" }), /no policy/],
  ["it answers null", both({ status: 200, body: "null" }), /no policy/],
  ["it answers an object that is no policy", both({ status: 200, body: '{"status":"planted-page"}' }), /no policy/],
];

describe("a session whose policy cannot be fetched again keeps the one it has", { concurrency: 4 }, () => {
  for (const [failure, failing, reason] of FAILURES) {
    for (const mode of ["allowlist", "blocklist"]) {
      it(`${mode}: ${failure}`, async () => {
        const s = session();
        s.answer(...policiesOf(mode));
        assert.deepEqual(await s.start("startup"), []);
        assert.deepEqual(await s.gate(), REFUSED[mode]);

        if (failing) s.answer(...failing);
        for (const source of ["compact", "resume"]) {
          const lines = await s.start(source, failing ? {} : refused);
          assert.deepEqual(await s.gate(), REFUSED[mode], `after a ${source}`);
          assert.equal(lines.length, 2, "one line for each policy");
          for (const line of lines) {
            assert.match(line, reason);
            assert.match(line, /fetched before stays in force/);
            assert.doesNotMatch(line, /planted-page|example/, "nothing of the answer or of a policy");
          }
        }

        // The next fetch that succeeds brings what changed meanwhile.
        s.answer(globalPolicy("blocklist", deny(SERVERS.unnamed)), API_ERROR("flavor policy not found"));
        assert.deepEqual(await s.start("compact"), []);
        assert.deepEqual(await s.gate(), { globally: null, flavored: null, unnamed: "deny" });
      });
    }
  }

  it("each policy for itself: one that was fetched replaces its own", async () => {
    const s = session();
    s.answer(...policiesOf("allowlist"));
    await s.start("startup");
    s.answer({ status: 500, body: '{"error":"internal server error"}' }, flavorPolicy(deny(SERVERS.unnamed)));
    const lines = await s.start("compact");
    assert.equal(lines.length, 1);
    assert.match(lines[0], /global MCP policy/);
    // The flavor's entry is new; the allowlist asks about the server it named before.
    assert.deepEqual(await s.gate(), { globally: "deny", flavored: "ask", unnamed: "deny" });
  });

  it("only a flavor can have none: the API's 404 takes its policy away, and never the global one", async () => {
    const s = session();
    s.answer(...policiesOf("allowlist"));
    await s.start("startup");
    s.answer(API_ERROR("not found"), API_ERROR("flavor policy not found"));
    const lines = await s.start("compact");
    assert.equal(lines.length, 1);
    assert.match(lines[0], /global MCP policy.*HTTP 404/);
    assert.deepEqual(await s.gate(), { globally: "deny", flavored: "ask", unnamed: "ask" });
  });

  it("also one that did not end, resumed days later", async () => {
    const s = session();
    s.answer(...policiesOf("blocklist"));
    await s.start("startup");
    const days = Date.now() / 1000 - 6 * 24 * 60 * 60;
    for (const name of readdirSync(s.state)) utimesSync(join(s.state, name), days, days);
    await s.start("resume", refused);
    assert.deepEqual(await s.gate(), REFUSED.blocklist);
  });

  it("credentials in the address of the API are not logged", async () => {
    const s = session();
    s.answer(...policiesOf("blocklist"));
    await s.start("startup");
    const lines = await s.start("compact", { FLIGHTDECK_API_URL: "http://someone:planted-secret@127.0.0.1:1/api" });
    assert.equal(lines.length, 2);
    for (const line of lines) assert.doesNotMatch(line, /planted-secret|someone/);
    assert.deepEqual(await s.gate(), REFUSED.blocklist);
  });
});

describe("a session that has no policy yet", { concurrency: 4 }, () => {
  it("lets every call through when the first fetch fails, says so, and refuses after the next that succeeds", async () => {
    const s = session();
    s.answer(...both({ status: 503, body: "" }));
    const lines = await s.start("startup");
    assert.equal(lines.length, 2);
    for (const line of lines) assert.match(line, /no MCP call is checked against it/);
    assert.deepEqual(await s.gate(), NOTHING_REFUSED);
    s.answer(...policiesOf("allowlist"));
    assert.deepEqual(await s.start("compact"), []);
    assert.deepEqual(await s.gate(), REFUSED.allowlist);
  });

  it("is a new one after SessionEnd, which a resume starts without the policy of the run before", async () => {
    const s = session();
    s.answer(...policiesOf("allowlist"));
    await s.start("startup");
    await s.hook("SessionEnd", { reason: "other" });
    assert.deepEqual(readdirSync(s.state).filter((name) => name.startsWith("mcp-policy-")), []);
    s.answer(...both({ status: 503, body: "" }));
    await s.start("resume");
    assert.deepEqual(await s.gate(), NOTHING_REFUSED);
  });
});

// The policy is written beside its file and renamed over it: a hook killed
// at any point leaves the old policy or the new one, and never an empty file.
describe("a SessionStart killed as it writes the policy", () => {
  for (const [moment, step, taken] of [
    ["before it has written it", { fn: "writeFileSync" }, false],
    ["once it is written beside the file", { fn: "writeFileSync", done: true }, false],
    ["once it is in place", { fn: "renameSync", done: true }, true],
  ]) {
    it(`${moment}: ${taken ? "the new" : "the old"} policy is in force`, async () => {
      const s = session();
      s.answer(...policiesOf("allowlist"));
      await s.start("startup");
      s.answer(globalPolicy("blocklist", deny(SERVERS.unnamed)), API_ERROR("flavor policy not found"));
      const killed = await s.hook("SessionStart", { source: "compact" }, signalledAt(s.env, { part: "mcp-policy-", ...step }));
      assert.notEqual(killed.code, 0, "the hook was killed");
      assert.deepEqual(await s.gate(), taken ? { globally: null, flavored: null, unnamed: "deny" } : REFUSED.allowlist);
      const cache = readdirSync(s.state).find((name) => /^mcp-policy-[\w-]+\.json$/.test(name));
      assert.ok(cache && existsSync(join(s.state, cache)));
      assert.ok(JSON.parse(readFileSync(join(s.state, cache), "utf8")).global.id);
    });
  }
});
