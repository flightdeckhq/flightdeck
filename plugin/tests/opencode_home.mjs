// The OpenCode plugin as `flightdeck connect opencode` installs it, in a
// throwaway data dir: the files it runs from, its settings and its log.
// Import ./clean_env.mjs before this.
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";
import { pathToFileURL } from "node:url";

import { PLUGIN_ROOT } from "./hook_shells.mjs";

// What the files of an installed plugin are a copy of, under plugin/.
const INSTALLED = ["package.json", "opencode", "hooks/scripts"];
// Of the shared folder, the parts another agent does not get.
const LEFT_OUT = new Set(["claude_code", "observe_cli.mjs", "billing.mjs"]);

/** Settings as connect saves them for a user who chose nothing. */
export const SAVED = {
  version: 1,
  server: "http://127.0.0.1:1",
  api: "",
  token: "",
  user: "ana",
  hostname: "ana-laptop",
  flavor: "opencode",
  capture_prompts: true,
  capture_tool_inputs: true,
  enforcement: false,
  billing_mode: "",
  written_by: "v0.0.0-test",
  agent: { entry_file: "/home/ana/.config/opencode/plugins/flightdeck.js" },
};

/** A data dir of its own, whose path has a space. Removed when the test `t` ends. */
export function opencodeHome(t) {
  const root = mkdtempSync(join(tmpdir(), "fd opencode "));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const agent = join(root, "agents", "opencode");
  const code = join(agent, "code", "0123456789ab");
  const files = { settings: `${agent}.json`, state: join(agent, "state") };
  mkdirSync(agent, { recursive: true });
  /** Replace the settings file by rename, as connect does. */
  const write = (text) => {
    writeFileSync(`${files.settings}.tmp`, text);
    renameSync(`${files.settings}.tmp`, files.settings);
  };
  return {
    root,
    agent,
    files,
    write,
    save: (settings = {}) => write(JSON.stringify({ ...SAVED, ...settings })),
    forget: () => rmSync(files.settings),
    log: () => (existsSync(join(files.state, "flightdeck.log")) ? readFileSync(join(files.state, "flightdeck.log"), "utf8") : ""),
    /** Copy the plugin's files into place and load it from there. */
    async load() {
      for (const name of INSTALLED) {
        const target = join(code, name);
        mkdirSync(dirname(target), { recursive: true });
        cpSync(join(PLUGIN_ROOT, name), target, { recursive: true, filter: (from) => !LEFT_OUT.has(basename(from)) });
      }
      return (await import(pathToFileURL(join(code, "opencode", "index.mjs")).href)).default;
    },
  };
}

let ids = 0;

/** An event of `sessionId` without content. */
export function eventOf(sessionId, type, fields = {}) {
  ids += 1;
  const event = { id: `e${ids}`, session_id: sessionId, event_type: type, timestamp: new Date().toISOString() };
  return { ...event, has_content: false, ...fields };
}

/**
 * Mock `apis` of the clock until the test `t` ends, for the plugin and not
 * for Node's HTTP client, which takes its timers from the same place. The
 * mocked clearTimeout passes over a timer set before it. An earlier test's
 * connection that closes now would so leave its keep-alive timer running,
 * and Node 22 throws when that runs out after the connection was collected.
 */
export function mockClock(t, apis = ["setTimeout", "Date"]) {
  const { clearTimeout: clearReal } = globalThis;
  t.mock.timers.enable({ apis, now: Date.now() });
  const { clearTimeout: clearMocked } = globalThis;
  t.mock.method(globalThis, "clearTimeout", (timer) => {
    clearMocked(timer);
    clearReal(timer);
  });
}

/** Wait until `condition` holds, on a turn of the event loop and no timer: a test may have mocked them. */
export async function until(condition, what) {
  const deadline = performance.now() + 10_000;
  while (!condition()) {
    if (performance.now() > deadline) throw new Error(`never came: ${what}`);
    await new Promise((resolve) => setImmediate(resolve));
  }
}
