// Plays a recording of the real OpenCode (tests/fixtures/agents/opencode-*)
// to a plugin, in place of OpenCode:
//
//   const replay = new Replay(load("2.6.7/read-file"), plugin);
//   await replay.until("event session.step.ended");
//   await replay.run();
//
// Every record reaches the plugin in the recorded order, on the plugin
// instance it was recorded on, and is finished with before the next one: a
// hook has returned, an event was taken in and what `settled` waits for is
// over. Three kinds of record are
// answers or what the recording's own plugin did, and are not played.
//
// What the plugin asks OpenCode is answered from the recording. What it does
// (`interrupt`, `switchModel`) changes nothing: the recording goes on as it
// was made. To test a stop, play a recording in which a plugin stopped the
// run. `calls` lists both, `hooks` what the plugin made of each hook.
//
// tests/fixtures/agents/README.md describes the records. The servers a
// plugin can report to are in contract_harness.mjs.
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

export const FIXTURES = fileURLToPath(new URL("../../tests/fixtures/agents/", import.meta.url));

// How long a plugin may take over one record. A plugin waits at most a few
// seconds for its own server; one that takes longer than this hangs.
const STALL_MS = 15_000;
// A number this close to the recording's own time is a time of it.
const NEAR_MS = 24 * 60 * 60 * 1000;
// What OpenCode answers to a call no recording has an answer for.
const DEFAULT_RESULTS = { "session.interrupt": { interrupted: true } };

// Taken now, so that a test's mocked timers do not stop the replay's own.
const { setTimeout, clearTimeout } = globalThis;

/** Every recording, as "<version>/<scenario>". */
export function recordings() {
  return readdirSync(FIXTURES)
    .filter((name) => name.startsWith("opencode-"))
    .flatMap((name) =>
      readdirSync(join(FIXTURES, name))
        .filter((scenario) => existsSync(join(FIXTURES, name, scenario, "manifest.json")))
        .map((scenario) => `${name.slice("opencode-".length)}/${scenario}`),
    )
    .sort();
}

/**
 * Read a recording. With `startAt` (unix milliseconds) every time in it moves
 * by the same amount, so that it starts then: ingestion refuses an event that
 * is two days old. A time written as text stays: OpenCode 1 puts one in the
 * title of a new session.
 */
export function load(name, { startAt } = {}) {
  const folder = join(FIXTURES, `opencode-${name}`);
  const manifest = JSON.parse(readFileSync(join(folder, "manifest.json"), "utf8"));
  const text = readFileSync(join(folder, manifest.files[0].file), "utf8");
  const lines = text.trimEnd().split("\n");
  const began = JSON.parse(lines[0]).t;
  const move = startAt === undefined ? 0 : startAt - began;
  const moved = (key, value) =>
    Number.isInteger(value) && Math.abs(value - began) < NEAR_MS ? value + move : value;
  return {
    name,
    manifest,
    major: Number(manifest.version.split(".")[0]),
    records: lines.map((line) => JSON.parse(line, moved)),
  };
}

const copy = (value) => (value === undefined ? undefined : structuredClone(value));

async function within(promise, ms, what) {
  let timer;
  const stalled = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`the plugin is stuck in ${what}`)), ms);
  });
  try {
    return await Promise.race([promise, stalled]);
  } finally {
    clearTimeout(timer);
  }
}

/** One `ctx.event.subscribe()`: events in, and word when each was dealt with. */
class Subscription {
  #waiting = [];
  #taken;
  #wake;
  #ended = false;

  constructor(signal) {
    if (signal?.aborted) this.end();
    signal?.addEventListener("abort", () => this.end(), { once: true });
  }

  /** Resolves when the plugin comes back for the next event, or stops. */
  deliver(event) {
    if (this.#ended) return Promise.resolve();
    return new Promise((done) => {
      this.#waiting.push({ event, done });
      this.#wake?.();
    });
  }

  end() {
    this.#ended = true;
    this.#taken?.();
    for (const { done } of this.#waiting.splice(0)) done();
    this.#wake?.();
  }

  async next() {
    this.#taken?.();
    this.#taken = undefined;
    while (!this.#ended && this.#waiting.length === 0) {
      await new Promise((resolve) => (this.#wake = resolve));
    }
    if (this.#ended) return { done: true, value: undefined };
    const { event, done } = this.#waiting.shift();
    this.#taken = done;
    return { done: false, value: event };
  }

  async return() {
    this.end();
    return { done: true, value: undefined };
  }

  [Symbol.asyncIterator]() {
    return this;
  }
}

export class Replay {
  /** The time of the record being played: what a plugin's clock would show. */
  now;
  /** { n, inst, name, input } of every call the plugin made on OpenCode, n
   * being the record that was played then. */
  calls = [];
  /** { n, inst, name, payload, error } of every hook that was played. The
   * payload is as the plugin left it; `error` is what it threw. */
  hooks = [];
  #next = 0;
  #instances = new Map();
  #pluginOf;
  #settled;
  #behind;
  #stallMs;

  /**
   * `plugin` is the plugin's default export, or a function from an instance's
   * number to one, for a recording in which the plugin is loaded twice.
   * `settled` resolves when the plugin has dealt with the events it took in:
   * one that takes the next event before that would else make a test differ
   * from run to run. With `behind` nothing waits for an event to be taken in,
   * as OpenCode does not. A record the plugin is not done with after
   * `stallMs` fails the replay.
   */
  constructor(recording, plugin, { settled = () => {}, behind = false, stallMs = STALL_MS } = {}) {
    this.recording = recording;
    this.now = recording.records[0].t;
    this.#pluginOf = typeof plugin === "function" ? plugin : () => plugin;
    this.#settled = settled;
    this.#behind = behind;
    this.#stallMs = stallMs;
  }

  get done() {
    return this.#next >= this.recording.records.length;
  }

  /** Play one record and return it. */
  async step() {
    const record = this.recording.records[this.#next];
    this.now = record.t;
    const what = `${record.kind} ${record.name} (record ${record.n} of ${this.recording.name})`;
    await within(this.#play(record), this.#stallMs, what);
    this.#next += 1;
    return record;
  }

  /** Play up to and including the next record named "<kind> <name>", or that
   * `match` is true for. */
  async until(match) {
    const wanted =
      typeof match === "function" ? match : (r) => `${r.kind} ${r.name}` === match;
    while (!this.done) {
      const record = await this.step();
      if (wanted(record)) return record;
    }
    throw new Error(`${this.recording.name} has no further ${match}`);
  }

  /** Play the rest. */
  async run() {
    while (!this.done) await this.step();
    return this;
  }

  async #play(record) {
    const { kind, name, data } = record;
    if (kind === "setup") return this.#start(record);
    const instance = this.#instances.get(record.inst);
    if (kind === "event") {
      await instance.v1?.event?.({ event: copy(data) });
      const delivered = Promise.all(instance.subscriptions.map((s) => s.deliver(copy(data))));
      // OpenCode itself does not wait here. A test has to, to be the same
      // every time.
      if (this.#behind) return void (await new Promise((resolve) => setImmediate(resolve)));
      await delivered;
      await this.#settled();
    } else if (kind === "hook") {
      await this.#hook(record, instance);
    } else if (kind === "answer" && name === "mcp.transform") {
      // OpenCode runs the callbacks after transform() has returned, and again
      // when the configuration changes.
      const list = copy(data.result);
      const editor = { list: () => list, get: (id) => list.find(([other]) => other === id)?.[1] };
      for (const callback of instance.transforms) await callback(editor);
    } else if (kind === "cleanup" && name === "start") {
      // Not awaited: what lies between "start" and "end" happens meanwhile.
      instance.closing = Promise.resolve().then(() => instance.cleanup?.());
      instance.closing.catch(() => {});
    } else if (kind === "cleanup" && name === "end") {
      await instance.closing;
      for (const subscription of instance.subscriptions) subscription.end();
    }
  }

  async #start({ inst, name, data }) {
    const instance = { inst, hooks: new Map(), transforms: [], subscriptions: [] };
    this.#instances.set(inst, instance);
    const plugin = this.#pluginOf(inst);
    if (name === "setup") {
      instance.cleanup = await plugin.setup?.(this.#context(instance, data));
    } else {
      const { directory, worktree, project } = copy(data);
      instance.v1 = await plugin.server?.({ directory, worktree, project });
      instance.cleanup = instance.v1?.dispose;
    }
  }

  async #hook({ n, name, data }, { inst, hooks, v1 }) {
    const payload = copy(data);
    const played = v1
      ? // `config` gets one argument, every other hook an output to change.
        v1[name] && [() => v1[name](payload.input, payload.output)]
      : hooks.get(name)?.map((callback) => () => callback(payload.event));
    if (!played) return;
    const outcome = { n, inst, name, payload: v1 ? payload : payload.event };
    this.hooks.push(outcome);
    try {
      for (const call of played) await call();
    } catch (error) {
      outcome.error = error;
    }
  }

  /** What OpenCode answered to a call: the last answer recorded so far, else
   * the first one after, which was asked for at the same moment. A session is
   * the same for every instance, so any instance's answer counts. The rest
   * belongs to a folder: there the instance's own answers come first. */
  #answer(inst, name, input) {
    const { records } = this.recording;
    const same = (r) =>
      r.kind === "answer" &&
      r.name === name &&
      JSON.stringify(r.data.input) === JSON.stringify(input);
    const own = (r) => same(r) && r.inst === inst;
    const nearest = (wanted) =>
      records.slice(0, this.#next).findLast(wanted) ?? records.slice(this.#next).find(wanted);
    const found = (name === "session.get" ? undefined : nearest(own)) ?? nearest(same);
    if (!found) throw new Error(`${this.recording.name} has no answer to ${name} ${JSON.stringify(input)}`);
    if (found.data.error) throw new Error(found.data.error);
    return copy(found.data.result);
  }

  /** The `ctx` of OpenCode 2, as far as a recording can answer for it. Only
   * the parts the recorded one had are there. */
  #context(instance, { app, location, options, keys }) {
    const { inst, hooks } = instance;
    const called = (name, input) =>
      this.calls.push({ n: this.#next, inst, name, input: copy(input) });
    const ask = (name) => async (input) => {
      called(name, input);
      return this.#answer(inst, name, input);
    };
    const act = (name) => async (input) => {
      called(name, input);
      const recorded = this.recording.records.find((r) => r.kind === "act" && r.name === name);
      return copy(recorded ? recorded.data.result : DEFAULT_RESULTS[name]);
    };
    const hook = (domain) => async (name, callback) => {
      const full = `${domain}.${name}`;
      hooks.set(full, [...(hooks.get(full) ?? []), callback]);
    };
    const ctx = {
      app: copy(app),
      location: copy(location),
      options: copy(options),
      event: {
        subscribe: ({ signal } = {}) => {
          const subscription = new Subscription(signal);
          instance.subscriptions.push(subscription);
          return subscription;
        },
      },
      session: {
        hook: hook("session"),
        get: ask("session.get"),
        interrupt: act("session.interrupt"),
        switchModel: act("session.switchModel"),
        compact: act("session.compact"),
        remove: act("session.remove"),
      },
      permission: { hook: hook("permission") },
      tool: { hook: hook("tool") },
      mcp: {
        list: ask("mcp.list"),
        transform: async (callback) => void instance.transforms.push(callback),
      },
      model: { list: ask("model.list") },
      integration: { connection: { active: ask("integration.connection.active") } },
    };
    return Object.fromEntries(Object.entries(ctx).filter(([key]) => keys.includes(key)));
  }
}
