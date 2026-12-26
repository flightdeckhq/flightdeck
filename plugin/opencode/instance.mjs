// One instance of the plugin: OpenCode makes one per folder, all in one
// process, and closes each on its own (ARCHITECTURE.md, Plugin (OpenCode)).
// It evaluates these files for each folder, so a variable of a module is one
// folder's; what is the process's is on globalThis.

import { appendFileSync, mkdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { log, setLog } from "../hooks/scripts/core/log.mjs";
import { Queue } from "./queue.mjs";
import { forgetContent } from "./runs.mjs";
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
const LEFT_BEHIND_VERSION = 2;

// How long it stays. OpenCode opens the next instance within milliseconds of
// the last one's end, so a minute is ample for a busy machine. After that
// none is coming: the plugin was turned off there, and with no instance left
// nobody would see that capture was turned off either.
export const LEFT_BEHIND_LIMIT_MS = 60_000;

// What the instances of all folders share, by version and settings file. The
// number changes when code from before the change could not use what code
// from after it made, or the other way round: with what others call on
// Settings and Queue, and with the shape of a session (v2.mjs) or its run
// (runs.mjs).
const SHARED = Symbol.for("flightdeck.opencode.shared");
const SHARED_VERSION = 3;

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

/** What this code left behind for `folder`, or null. */
const leftFor = (folder) => {
  const left = globalThis[LEFT_BEHIND]?.[folder];
  return left?.version === LEFT_BEHIND_VERSION ? left.data : null;
};

function leaveBehind(folder, data) {
  const all = (globalThis[LEFT_BEHIND] ??= {});
  const left = { version: LEFT_BEHIND_VERSION, data };
  all[folder] = left;
  const timer = setTimeout(() => {
    if (all[folder] === left) delete all[folder];
  }, LEFT_BEHIND_LIMIT_MS);
  timer.unref?.();
}

function takeLeft(folder) {
  const data = leftFor(folder);
  if (globalThis[LEFT_BEHIND]) delete globalThis[LEFT_BEHIND][folder];
  return data;
}

/** Drop the content of everything on globalThis but the queue, which drops its own. */
function dropContent(sessions) {
  for (const { run } of sessions.values()) if (run) forgetContent(run);
  for (const folder of Object.keys(globalThis[LEFT_BEHIND] ?? {})) {
    for (const run of leftFor(folder)?.runs ?? []) forgetContent(run);
  }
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
    const sessions = new Map();
    settings.watch((current) => {
      if (!current?.capturePrompts) dropContent(sessions);
    });
    shared.set(files.settings, { settings, queue: new Queue(settings), sessions });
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

  constructor(folder, shared, inherited) {
    Object.assign(this, shared);
    this.#folder = folder;
    this.inherited = inherited;
  }

  // Instances of other folders are of another evaluation of this class, so
  // what one asks of another cannot be private.

  /** Whether nothing more of this instance's sessions is taken. */
  get closed() {
    return this.#closed;
  }

  /** Resolves when what was taken in up to now is queued. */
  settled() {
    return this.#reporter?.settled();
  }

  /**
   * This instance has the session from now on. Resolves when the one that
   * had it has queued what it knew of it: nothing may be reported before.
   */
  async takeOver(sessionId) {
    const before = this.queue.ownerOf(sessionId);
    this.queue.own(sessionId, this);
    if (before !== this) await before?.settled();
  }

  /**
   * What reports this folder's sessions:
   *
   * - `stop()`: take nothing in any more; resolves when what was taken in is
   *   pushed;
   * - `settled()`: the same, without stopping;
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

  /**
   * Queue an event ({ event, content, toolInput }, see Queue) of a session
   * this instance has, or had when the event was taken in.
   */
  push(entry) {
    const owner = this.queue.ownerOf(entry.event.session_id) ?? this;
    if (!owner.closed) this.queue.push({ ...entry, owner });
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
    // Else there is nobody to report to, now or for the next instance.
    if (settings) {
      await guarded("ending the open sessions", () => {
        for (const { end } of childrenFirst(this.#reporter?.sessions() ?? [])) this.queue.push({ event: end, owner: this });
      })();
      await guarded("leaving the running calls", () => {
        const data = this.#reporter?.running({ capture: this.settings.last?.capturePrompts ?? false }) ?? null;
        if (data) leaveBehind(this.#folder, data);
      })();
    }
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
  const shared = sharedFor(files, env);
  // Looked at first: what was left loses its content when capture is off.
  const settings = await shared.settings.current();
  const left = takeLeft(folder);
  return new Instance(folder, shared, settings && left);
}
