// The suite never reports to the developer's Flightdeck: clean_env.mjs, the
// first import of every test file, removes the FLIGHTDECK_* variables of
// the shell and the plugin's saved options, which name it.

import { NO_SERVER } from "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const TESTS = fileURLToPath(new URL(".", import.meta.url));
const HOOK = join(TESTS, "..", "hooks", "scripts", "observe_cli.mjs");
// The inner run takes a few seconds; past this it has hung.
const RUN_TIMEOUT_MS = 60_000;

// One hook, started with the environment its test process has.
const INNER_TEST = (imports) => `${imports}
import { it } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
it("runs a hook with the inherited environment", () => {
  const input = JSON.stringify({ hook_event_name: "SessionStart", session_id: "s", source: "startup", cwd: process.cwd() });
  const run = spawnSync(process.execPath, [${JSON.stringify(HOOK)}], { input, encoding: "utf8" });
  assert.equal(run.status, 0, run.stderr);
});
`;

describe("the developer's Flightdeck", () => {
  let root;
  let server;
  let requests;
  before(async () => {
    root = mkdtempSync(join(tmpdir(), "fd-developer-"));
    server = createServer((req, res) => {
      requests.push(`${req.method} ${req.url}`);
      req.resume();
      res.writeHead(200, { "content-type": "application/json" }).end('{"status":"ok","directive":null}');
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  });
  after(() => {
    server.closeAllConnections();
    server.close();
    rmSync(root, { recursive: true, force: true });
  });

  /** Runs one inner test file from a shell whose variables name the server. */
  async function requestsOf(name, imports) {
    requests = [];
    const file = join(root, name);
    writeFileSync(file, INNER_TEST(imports));
    const url = `http://127.0.0.1:${server.address().port}`;
    const { NODE_TEST_CONTEXT, ...inherited } = process.env;
    const env = {
      ...inherited,
      FLIGHTDECK_SERVER: url,
      FLIGHTDECK_TOKEN: "made-up",
      CLAUDE_PLUGIN_OPTION_SERVER: url,
      CLAUDE_PLUGIN_OPTION_TOKEN: "made-up",
      CLAUDE_PLUGIN_DATA: join(root, `${name}-data`),
      HOME: root,
      USERPROFILE: root,
    };
    const run = await new Promise((resolve) => {
      execFile(process.execPath, ["--test", file], { env, timeout: RUN_TIMEOUT_MS }, (error, stdout, stderr) =>
        resolve({ error, output: stdout + stderr }),
      );
    });
    assert.equal(run.error, null, run.output);
    return requests;
  }

  it("receives nothing from a test file that starts from the clean environment", async () => {
    const cleanEnv = pathToFileURL(join(TESTS, "clean_env.mjs")).href;
    assert.deepEqual(await requestsOf("clean.test.mjs", `import ${JSON.stringify(cleanEnv)};`), []);
    // The same file without the import reports there, so the check can fail.
    assert.notDeepEqual(await requestsOf("inherited.test.mjs", ""), []);
  });

  it("is out of reach of every test file, because each imports clean_env.mjs first", () => {
    for (const name of readdirSync(TESTS).filter((entry) => entry.endsWith(".test.mjs"))) {
      const first = readFileSync(join(TESTS, name), "utf8").split(/\r?\n/).find((line) => /^import\b/.test(line));
      assert.match(first ?? "", /"\.\/clean_env\.mjs";$/, name);
    }
  });

  it("is not the server a hook of this process falls back to", () => {
    assert.equal(process.env.FLIGHTDECK_SERVER, NO_SERVER);
    assert.deepEqual(Object.keys(process.env).filter((key) => /^CLAUDE_PLUGIN_OPTION_/i.test(key)), []);
  });
});
