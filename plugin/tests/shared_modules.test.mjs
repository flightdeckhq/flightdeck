// The shared modules (ARCHITECTURE.md, Plugin > Shared modules): what
// another agent's integration runs holds no part of the Claude Code
// binding, and every message goes where the integration's log is.

import "./clean_env.mjs";
import { afterEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { basename, dirname, join, relative, resolve } from "node:path";

import { resolveConfig } from "../hooks/scripts/core/config.mjs";
import { log, setLog } from "../hooks/scripts/core/log.mjs";
import { MAX_EVENT_BODY_BYTES, postEvent, serializeEvent } from "../hooks/scripts/core/poster.mjs";
import { PLUGIN_ROOT } from "./hook_shells.mjs";

const SCRIPTS = join(PLUGIN_ROOT, "hooks", "scripts");
// The hook entry of the Claude Code plugin, which is part of its binding.
const CLAUDE_CODE_ENTRY = "observe_cli.mjs";

function modulesIn(dir, { recursive = false } = {}) {
  if (!existsSync(dir)) return [];
  return readdirSync(dir, { recursive })
    .filter((name) => name.endsWith(".mjs"))
    .map((name) => join(dir, name));
}

const shared = [
  ...modulesIn(join(SCRIPTS, "core"), { recursive: true }),
  ...modulesIn(SCRIPTS).filter((file) => basename(file) !== CLAUDE_CODE_ENTRY),
];
// Integrations of other agents, each in a folder of its own beside hooks/.
const integrations = readdirSync(PLUGIN_ROOT, { withFileTypes: true })
  .filter((entry) => entry.isDirectory() && !["hooks", "tests", "skills", "node_modules"].includes(entry.name))
  .flatMap((entry) => modulesIn(join(PLUGIN_ROOT, entry.name), { recursive: true }));

/** The files ``source``, at ``file``, imports or exports from, by any form of import. */
function relativeImports(file, source = readFileSync(file, "utf8")) {
  return [...source.matchAll(/(?:\bfrom|\bimport)\s*\(?\s*["'](\.[^"']*)["']/g)].map((m) => resolve(dirname(file), m[1]));
}

describe("the import boundary", () => {
  it("reads every form of import", () => {
    const source = [
      'import a from "./a.mjs";',
      "import './b.mjs';",
      'export {\n  c,\n} from "./c.mjs";',
      'const d = await import("./d.mjs");',
      'import e from "node:fs";',
    ].join("\n");
    assert.deepEqual(
      relativeImports(join(SCRIPTS, "x.mjs"), source).map((file) => basename(file)),
      ["a.mjs", "b.mjs", "c.mjs", "d.mjs"],
    );
  });

  it("covers the shared modules", () => {
    const names = shared.map((file) => relative(SCRIPTS, file).replaceAll("\\", "/"));
    for (const name of ["core/directives.mjs", "core/log.mjs", "core/tool_content.mjs", "remembered_decisions.mjs"]) {
      assert.ok(names.includes(name), name);
    }
  });

  for (const file of shared) {
    it(`${relative(PLUGIN_ROOT, file)} imports shared modules only`, () => {
      for (const target of relativeImports(file)) assert.ok(shared.includes(target), target);
    });
  }

  for (const file of integrations) {
    it(`${relative(PLUGIN_ROOT, file)} imports nothing of the Claude Code binding`, () => {
      for (const target of relativeImports(file)) assert.ok([...shared, ...integrations].includes(target), target);
    });
  }
});

describe("the log", () => {
  afterEach(() => setLog(null));

  /** What ``run`` writes to stderr. */
  async function stderrOf(t, run) {
    const write = t.mock.method(process.stderr, "write", () => true);
    try {
      await run();
      return write.mock.calls.map((call) => call.arguments[0]).join("");
    } finally {
      write.mock.restore();
    }
  }

  it("is stderr, a line per message, until another is set and again after null", async (t) => {
    const lines = [];
    const written = await stderrOf(t, () => {
      log("one");
      setLog((line) => lines.push(line));
      log("two");
      setLog(null);
      log("three");
    });
    assert.equal(written, "one\nthree\n");
    assert.deepEqual(lines, ["two"]);
  });

  it("that fails does not fail the caller", () => {
    setLog(() => {
      throw new Error("disk full");
    });
    log("lost");
  });

  it("gets every message of the shared modules, and stderr none", async (t) => {
    const lines = [];
    setLog((line) => lines.push(line));
    const written = await stderrOf(t, async () => {
      resolveConfig({ FLIGHTDECK_SERVER: "http://user:secret@127.0.0.1:9" });
      // Nothing listens on the discard port.
      await postEvent("http://127.0.0.1:9", "tok_test", "s1", { event_type: "tool_call" });
      serializeEvent({ event_type: "post_call", content: "x".repeat(MAX_EVENT_BODY_BYTES) });
    });
    assert.equal(written, "");
    assert.equal(lines.length, 4, lines.join("\n"));
    assert.match(lines[0], /credentials/);
    assert.match(lines[1], /default token/);
    assert.match(lines[2], /cannot reach http:\/\/127\.0\.0\.1:9/);
    assert.match(lines[3], /cut to fit/);
    assert.ok(lines.every((line) => !line.includes("\n") && !line.includes("secret")));
  });

  it("is the only way the shared modules write to stderr", () => {
    for (const file of shared.filter((name) => basename(name) !== "log.mjs")) {
      assert.doesNotMatch(readFileSync(file, "utf8"), /process\.(stderr|stdout)|console\./, file);
    }
  });
});
