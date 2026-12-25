// One instance of the plugin: OpenCode makes one per folder, all in one
// process, and closes each on its own (ARCHITECTURE.md, Plugin (OpenCode)).
// It evaluates these files for each folder, so a variable of a module is one
// folder's; what is the process's is on globalThis.

import { appendFileSync, mkdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { log, setLog } from "../hooks/scripts/core/log.mjs";
import { Queue } from "./queue.mjs";
import { Settings } from "./settings.mjs";

// How long an instance may take to send what waits when OpenCode closes it.
// OpenCode waits for that on its way out and at every reload, so this is
// what a user can feel; one slow answer (the poster gives a request two
// seconds) fits.
export const CLOSE_LIMIT_MS = 2000;

// How much of that may go to what arrived and is not mapped yet. Mapping
// takes milliseconds; only a session's first event waits longer, for git.
export const SETTLE_LIMIT_MS = 500;

// The log's most, and what is kept of it when it gets there: enough for
// weeks of a line per outage.
export const MAX_LOG_BYTES = 256 * 1024;
const KEPT_LOG_BYTES = MAX_LOG_BYTES / 2;

// What a closing instance leaves the next one of its folder. The number
// changes with the shape of the data: a reload can bring other code.
const LEFT_BEHIND = Symbol.for("flightdeck.opencode");
const LEFT_BEHIND_VERSION = 1;

// What the instances of all folders share, by version and settings file. The
// number changes when code from before the change could not use what code
// from after it made, or the other way round: with what others call on
// Settings and Queue, and with the shape of a session (v2.mjs) or its run
// (runs.mjs).
const SHARED = Symbol.for("flightdeck.opencode.shared");
const SHARED_VERSION = 1;

/**
 * Where an installed plugin's files are, from the place of this one:
 * <data dir>/agents/opencode/code/<hash>/opencode/instance.mjs. Null for a
 * copy that lies elsewhere, such as a checkout.
 */
export function installedFiles(moduleUrl = import.meta.url) {
  const code = dirname(dirname(dirname(fileURLToPath(moduleUrl))));
  const agent = dirname(code);
  if (basename(code) !== "code" || basename(agent) !== "opencode" || basename(dirname(agent)) !== "agents") return null;
  return { settings: `${agent}.json`, state: join(agent, "state") };
}

/** A log for setLog: lines appended to `state`/flightdeck.log. */
export function fileLog(state) {
  const file = join(state, "flightdeck.log");
  return (line) => {
    // Not recursive: after `flightdeck connect opencode --remove` a running
    // plugin must not bring the folder back.
    try {
      mkdirSync(state, { mode: 0o700 });
    } catch (error) {
      if (error?.code !== "EEXIST") throw error;
    }
    // The shared modules open their lines with the name, for a log they share.
    const said = line.replace(/^\[flightdeck\] /, "").replace(/\s*[\r\n]+\s*/g, " ");
    const written = `${new Date().toISOString()} ${said}\n`;
    const size = statSync(file, { throwIfNoEntry: false })?.size ?? 0;
    if (size + Buffer.byteLength(written) > MAX_LOG_BYTES) {
      const kept = readFileSync(file).subarray(-KEPT_LOG_BYTES);
      writeFileSync(file, kept.subarray(kept.indexOf("\n") + 1), { mode: 0o600 });
    }
    appendFileSync(file, written, { mode: 0o600 });
  };
}

/**
 * { settings, queue, sessions }, one for every instance of the process that
 * has these files. `sessions` belongs to what reports them (v2.mjs). What
 * code of another version shares is left to it.
 */
function sharedFor(files, env) {
  const versions = (globalThis[SHARED] ??= new Map());
  if (!versions.has(SHARED_VERSION)) versions.set(SHARED_VERSION, new Map());
  const shared = versions.get(SHARED_VERSION);
  if (!shared.has(files.settings)) {
    const settings = new Settings(files.settings, env);
    shared.set(files.settings, { settings, queue: new Queue(settings), sessions: new Map() });
  }
  return shared.get(files.settings);
}

/** `promise`, or undefined when it takes longer than `ms`. */
export async function within(promise, ms) {
  let timer;
  const late = new Promise((resolve) => {
    timer = setTimeout(resolve, ms);
  });
  try {
    return await Promise.race([promise, late]);
  } finally {
    clearTimeout(timer);
  }
}

const said = new Set();

/**
 * `run`, for OpenCode to call: what it throws or rejects with goes to the
 * log and not to OpenCode. Once per `name`, and the error's kind only, since
 * a message can quote what the plugin was reading.
 */
export function guarded(name, run) {
  return async (...args) => {
    try {
      return await run(...args);
    } catch (error) {
      if (!said.has(name)) {
        said.add(name);
        log(`${name} failed (${error?.code ?? error?.name ?? "error"}); OpenCode goes on without it`);
      }
      return undefined;
    }
  };
}

/** `sessions` with every session after the ones below it. */
function childrenFirst(sessions) {
  const parents = new Map(sessions.map(({ id, parent }) => [id, parent]));
  const depth = (id) => {
    const above = new Set();
    for (let at = parents.get(id); parents.has(at) && !above.has(at); at = parents.get(at)) above.add(at);
    return above.size;
  };
  return sessions
    .map((session) => ({ session, depth: depth(session.id) }))
    .sort((a, b) => b.depth - a.depth)
    .map(({ session }) => session);
}

export class Instance {
  settings;
  queue;
  sessions;
  /** What the instance before this one in the folder left, or null. */
  inherited;
  #folder;
  #reporter = null;
  #closing = null;
  #closed = false;

  constructor(folder, files, env) {
    Object.assign(this, sharedFor(files, env));
    this.#folder = folder;
    const all = globalThis[LEFT_BEHIND];
    const left = all?.[folder];
    if (all) delete all[folder];
    this.inherited = left?.version === LEFT_BEHIND_VERSION ? left.data : null;
  }

  /**
   * What reports this folder's sessions:
   *
   * - `stop()`: take nothing in any more; resolves when what was taken in is
   *   pushed;
   * - `sessions()`: the open ones, as { id, parent, end }, `end` being the
   *   session_end to push;
   * - `running({ capture })`: plain data on the sessions with a model call
   *   still running, for the folder's next instance, or null. Without
   *   `capture` it holds no content;
   * - `forget()`: let go of all of them, called last.
   */
  reportWith(reporter) {
    this.#reporter = reporter;
  }

  /** Queue an event ({ event, content, toolInput }, see Queue) of a session of this instance. */
  push(entry) {
    if (!this.#closed) this.queue.push({ ...entry, owner: this });
  }

  /** The one way to close, awaited by OpenCode. Never rejects. */
  close() {
    this.#closing ??= this.#close().finally(() => this.#reporter?.forget());
    return this.#closing;
  }

  async #close() {
    const began = performance.now();
    if (this.#reporter) await within(this.#reporter.stop(), SETTLE_LIMIT_MS);
    this.#closed = true;
    const settings = await this.settings.current();
    // Nobody to report to, now or for the next instance.
    if (!settings) return;
    await guarded("ending the open sessions", () => {
      for (const { end } of childrenFirst(this.#reporter?.sessions() ?? [])) this.queue.push({ event: end, owner: this });
    })();
    await guarded("leaving the running calls", () => {
      const data = this.#reporter?.running({ capture: settings.capturePrompts }) ?? null;
      if (data) (globalThis[LEFT_BEHIND] ??= {})[this.#folder] = { version: LEFT_BEHIND_VERSION, data };
    })();
    await this.queue.flush(this, CLOSE_LIMIT_MS - (performance.now() - began));
  }
}

/**
 * The instance for a folder OpenCode opened, or null when this copy of the
 * plugin is not an installed one.
 */
export async function openInstance(folder, { files = installedFiles(), env = process.env } = {}) {
  if (!files) return null;
  setLog(fileLog(files.state));
  const instance = new Instance(folder, files, env);
  await instance.settings.current();
  return instance;
}
