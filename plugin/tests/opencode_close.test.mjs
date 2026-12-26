// One instance of the OpenCode plugin from its start to its end
// (ARCHITECTURE.md, Plugin (OpenCode) > Loading, Closing), and the promise
// that nothing of it reaches OpenCode as an error.
import "./clean_env.mjs";
import { after, before, describe, it } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, readFileSync, rmSync, statSync, existsSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

import { setLog } from "../hooks/scripts/core/log.mjs";
import plugin from "../opencode/index.mjs";
import { CLOSE_LIMIT_MS, fileLog, guarded, installedFiles, LEFT_BEHIND_LIMIT_MS, MAX_LOG_BYTES, openInstance } from "../opencode/instance.mjs";
import { startFaultyServer } from "./contract_harness.mjs";
import { mockClock } from "./mock_clock.mjs";
import { eventOf, opencodeHome, until } from "./opencode_home.mjs";
import { load, recordings, Replay } from "./opencode_replay.mjs";

const LEFT_BEHIND = Symbol.for("flightdeck.opencode");
const SHARED = Symbol.for("flightdeck.opencode.shared");
const FOLDER = "/home/ana/project";

let capture;
before(async () => {
  capture = await startFaultyServer();
});
after(() => {
  setLog(null);
  capture.server.closeAllConnections();
  capture.server.close();
});
const server = () => `http://127.0.0.1:${capture.port}`;

/** An instance with `ids` open: { id: parent }. */
async function instanceWith(t, ids, { saved = {}, running = () => null, box = opencodeHome(t) } = {}) {
  box.save({ server: server(), ...saved });
  const instance = await openInstance(FOLDER, { files: box.files, env: {} });
  for (const id of Object.keys(ids)) instance.push({ event: eventOf(id, "session_start") });
  instance.reportWith({
    stop: async () => {},
    settled: async () => {},
    forget: () => {},
    sessions: () => Object.entries(ids).map(([id, parent]) => ({ id, parent, end: eventOf(id, "session_end") })),
    running,
  });
  return { box, instance };
}

const endsOf = (bodies, ids) => bodies.filter((b) => b.event_type === "session_end" && b.session_id in ids).map((b) => b.session_id);

describe("closing", () => {
  it("ends every open session, children first, after what waited, and is done when the server has it all", async (t) => {
    const ids = { root: null, child: "root", grandchild: "child", other: null, orphan: "unknown" };
    const { instance } = await instanceWith(t, ids);
    // One at a time, so that the order they were queued in shows.
    const pushed = t.mock.method(instance.queue, "push");
    instance.push({ event: eventOf("root", "post_call") });
    await instance.close();
    assert.equal(instance.queue.size, 0);
    const order = pushed.mock.calls.map(({ arguments: [{ event }] }) => event).filter((e) => e.event_type === "session_end").map((e) => e.session_id);
    assert.deepEqual(order, ["grandchild", "child", "root", "other", "orphan"]);
    assert.deepEqual(endsOf(capture.accepted(), ids).sort(), Object.keys(ids).sort());
    const root = capture.accepted().filter((b) => b.session_id === "root").map((b) => b.event_type);
    assert.deepEqual(root, ["session_start", "post_call", "session_end"]);
  });

  it("happens once, and takes nothing afterwards", async (t) => {
    const ids = { once: null };
    const { instance } = await instanceWith(t, ids);
    await Promise.all([instance.close(), instance.close()]);
    await instance.close();
    instance.push({ event: eventOf("once", "post_call") });
    assert.equal(instance.queue.size, 0);
    assert.deepEqual(endsOf(capture.accepted(), ids), ["once"]);
  });

  it("two sessions that name each other as parent end too", async (t) => {
    const ids = { x1: "x2", x2: "x1" };
    const { instance } = await instanceWith(t, ids);
    await instance.close();
    assert.equal(endsOf(capture.accepted(), ids).length, 2);
  });

  it("takes two seconds at most when the server is slow, and drops the rest", async (t) => {
    const { box, instance } = await instanceWith(t, { slow: null });
    for (let i = 0; i < 6; i++) instance.push({ event: eventOf("slow", "post_call") });
    // Eight events one after the other: more than six seconds in all.
    capture.delay((b) => b.session_id === "slow", 800);
    const started = performance.now();
    await instance.close();
    assert.ok(performance.now() - started < CLOSE_LIMIT_MS + 2000);
    assert.ok(capture.accepted().some((b) => b.session_id === "slow"));
    assert.equal(instance.queue.size, 0);
    assert.match(box.log(), /\d events were not sent before OpenCode closed the folder/);
  });

  it("ends with the first request a server never answers", async (t) => {
    const deaf = createServer(() => {});
    await new Promise((resolve) => deaf.listen(0, "127.0.0.1", resolve));
    t.after(() => {
      deaf.closeAllConnections();
      deaf.close();
    });
    const { box, instance } = await instanceWith(t, { deaf: null }, { saved: { server: `http://127.0.0.1:${deaf.address().port}` } });
    const started = performance.now();
    await instance.close();
    const took = performance.now() - started;
    assert.ok(took < CLOSE_LIMIT_MS + 1500, `${took} ms`);
    assert.equal(instance.queue.size, 0);
    assert.match(box.log(), /2 events were not sent before OpenCode closed the folder/);
  });

  it("does not wait at all while the last request failed", async (t) => {
    const { instance } = await instanceWith(t, { down: null }, { saved: { server: "http://127.0.0.1:1" } });
    await until(() => instance.queue.failing, "the first failure");
    const asked = t.mock.method(globalThis, "fetch");
    await instance.close();
    assert.equal(asked.mock.callCount(), 0);
    assert.equal(instance.queue.size, 0);
  });

  it("sends at once what was waiting for its next attempt, once the server answers another session", async (t) => {
    const { instance } = await instanceWith(t, { late: null });
    // No timer runs out here, neither the retry's nor the limit's.
    mockClock(t, ["setTimeout"]);
    await until(() => instance.queue.size === 0, "the start");
    capture.fail((b) => b.event_type === "post_call" && b.session_id === "late");
    instance.push({ event: eventOf("late", "post_call") });
    await until(() => instance.queue.failing, "the failure");
    instance.push({ event: eventOf("late-other", "session_start") });
    await until(() => !instance.queue.failing, "the other session's answer");
    await instance.close();
    assert.deepEqual(
      capture.accepted().filter((b) => b.session_id === "late").map((b) => b.event_type),
      ["session_start", "post_call", "session_end"],
    );
  });

  it("of one folder leaves the events of another", async (t) => {
    const { box, instance } = await instanceWith(t, { "folder-a": null });
    await until(() => instance.queue.size === 0, "the start");
    const other = await openInstance("/home/ana/other", { files: box.files, env: {} });
    assert.equal(other.queue, instance.queue, "one queue for the process");
    capture.hold((b) => b.session_id === "folder-b");
    other.push({ event: eventOf("folder-b", "session_start") });
    await instance.close();
    assert.deepEqual(endsOf(capture.accepted(), { "folder-a": null }), ["folder-a"]);
    assert.equal(other.queue.size, 1);
    capture.release();
    await other.close();
    assert.equal(capture.accepted().at(-1).session_id, "folder-b");
  });

  it("neither waits for nor drops what waits of a session another folder takes meanwhile", async (t) => {
    const { box, instance } = await instanceWith(t, {});
    const other = await openInstance("/home/ana/other", { files: box.files, env: {} });
    capture.hold((b) => b.session_id === "moving");
    instance.push({ event: eventOf("moving", "session_start") });
    instance.push({ event: eventOf("moving", "post_call") });
    await until(() => capture.heldCount() === 1, "the start on its way");
    // Only the other folder's taking it can end this: no timer runs out.
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const flush = t.mock.method(instance.queue, "flush");
    let closed = false;
    void instance.close().then(() => (closed = true));
    await until(() => flush.mock.callCount() === 1, "the flush");
    await other.takeOver("moving");
    await until(() => closed, "the end of the closing");
    // Taken in before, mapped only now.
    instance.push({ event: eventOf("moving", "tool_call") });
    instance.push({ event: eventOf("left", "tool_call") });
    assert.equal(other.queue.size, 3);
    capture.release();
    await other.close();
    const got = capture.accepted().filter((b) => b.session_id === "moving").map((b) => b.event_type);
    assert.deepEqual(got, ["session_start", "post_call", "tool_call"]);
    assert.equal(box.log(), "");
  });

  it("has let go of its sessions, also when the settings are gone", async (t) => {
    for (const gone of [false, true]) {
      const { box, instance } = await instanceWith(t, { mine: null });
      assert.equal(instance.queue.ownerOf("mine"), instance);
      if (gone) box.forget();
      await instance.close();
      assert.equal(instance.queue.ownerOf("mine"), undefined);
    }
  });

  it("sends nothing once the settings are gone", async (t) => {
    const ids = { removed: null };
    const { box, instance } = await instanceWith(t, ids, { running: () => ({ step: 1 }) });
    await until(() => instance.queue.size === 0, "the start");
    box.forget();
    await instance.close();
    assert.deepEqual(endsOf(capture.accepted(), ids), []);
    assert.equal(globalThis[LEFT_BEHIND]?.[FOLDER], undefined);
  });

  it("goes on when a part of it fails, and the log names no content", async (t) => {
    const ids = { half: null };
    const running = () => {
      throw new TypeError("secret words");
    };
    const { box, instance } = await instanceWith(t, ids, { running });
    await instance.close();
    assert.deepEqual(endsOf(capture.accepted(), ids), ["half"]);
    assert.match(box.log(), /leaving the running calls failed \(TypeError\)/);
    assert.equal(box.log().includes("secret"), false);
  });
});

describe("what a closing instance leaves the next one", () => {
  it("is taken out by the next instance of the same folder only, once", async (t) => {
    const asked = [];
    const running = (options) => {
      asked.push(options);
      return { step: "msg_1" };
    };
    const { box, instance } = await instanceWith(t, {}, { running, saved: { capture_prompts: false } });
    assert.equal(instance.inherited, null);
    await instance.close();
    assert.deepEqual(asked, [{ capture: false }]);
    const open = (folder) => openInstance(folder, { files: box.files, env: {} });
    assert.equal((await open("/home/ana/other")).inherited, null);
    assert.deepEqual((await open(FOLDER)).inherited, { step: "msg_1" });
    assert.equal((await open(FOLDER)).inherited, null);
  });

  it("is deleted after a minute when none came", async (t) => {
    const { instance } = await instanceWith(t, {}, { running: () => ({ step: "msg_1" }) });
    t.mock.timers.enable({ apis: ["setTimeout"] });
    await instance.close();
    t.mock.timers.tick(LEFT_BEHIND_LIMIT_MS - 1);
    assert.ok(globalThis[LEFT_BEHIND][FOLDER]);
    t.mock.timers.tick(1);
    assert.equal(FOLDER in globalThis[LEFT_BEHIND], false);
  });

  it("is passed over when other code wrote it in another shape", async (t) => {
    globalThis[LEFT_BEHIND] = { [FOLDER]: { version: 99, data: { step: "msg_1" } } };
    const { instance } = await instanceWith(t, {});
    assert.equal(instance.inherited, null);
    assert.equal(FOLDER in globalThis[LEFT_BEHIND], false);
  });
});

describe("what the instances of a process share", () => {
  /** What the plugin's modules, evaluated once more, open for `folder`. */
  async function openedBy(box, hash, folder) {
    await box.load(hash);
    const url = pathToFileURL(join(box.agent, "code", hash, "opencode", "instance.mjs")).href;
    return (await import(url)).openInstance(folder, { env: {} });
  }

  it("is one queue, one look at the settings and one list of sessions, however often the modules are loaded", async (t) => {
    const box = opencodeHome(t);
    box.save({ server: server() });
    const [one, two] = [await openedBy(box, "a", FOLDER), await openedBy(box, "b", "/home/ana/other")];
    assert.notEqual(one.constructor, two.constructor, "two copies");
    for (const part of ["queue", "settings", "sessions"]) assert.equal(one[part], two[part], part);
  });

  it("is kept apart from what another version of the code shares, and that is left alone", async (t) => {
    const box = opencodeHome(t);
    box.save({ server: server() });
    const before = globalThis[SHARED];
    t.after(() => {
      globalThis[SHARED] = before;
    });
    const theirs = { queue: "in another shape" };
    globalThis[SHARED] = new Map([[99, new Map([[box.files.settings, theirs]])]]);
    const instance = await openedBy(box, "a", FOLDER);
    instance.push({ event: eventOf("own-set", "session_start") });
    await instance.close();
    assert.equal(capture.accepted().filter((b) => b.session_id === "own-set").length, 1);
    assert.equal(globalThis[SHARED].get(99).get(box.files.settings), theirs);
    assert.deepEqual(theirs, { queue: "in another shape" });
  });
});

describe("the plugin's own files", () => {
  it("are found from its place on disk, and only from an installed one", () => {
    const place = (...path) => pathToFileURL(join("/data dir", ...path, "opencode", "instance.mjs")).href;
    assert.deepEqual(installedFiles(place("agents", "opencode", "code", "3f9c1a7be210")), {
      settings: join("/data dir", "agents", "opencode.json"),
      state: join("/data dir", "agents", "opencode", "state"),
    });
    assert.equal(installedFiles(place("agents", "opencode", "code")), null);
    assert.equal(installedFiles(place("flightdeck", "plugin")), null);
    assert.equal(installedFiles(), null, "this checkout");
  });

  it("the log is private, bounded, and one line per message", (t) => {
    const { files, log } = opencodeHome(t);
    const write = fileLog(files.state);
    write("[flightdeck] one\n  two");
    assert.match(log(), /^\d{4}-\d\d-\d\dT[\d:.]+Z one two\n$/);
    const file = join(files.state, "flightdeck.log");
    if (process.platform !== "win32") {
      assert.equal(statSync(file).mode & 0o777, 0o600);
      assert.equal(statSync(files.state).mode & 0o777, 0o700);
    }
    writeFileSync(file, `${"x".repeat(99)}\n`.repeat(MAX_LOG_BYTES / 100));
    write("the newest");
    assert.ok(statSync(file).size <= MAX_LOG_BYTES);
    const kept = readFileSync(file, "utf8").split("\n");
    assert.equal(kept[0].length, 99, "whole lines");
    assert.match(kept.at(-2), /the newest$/);
  });

  it("the log does not bring back a folder that was removed", (t) => {
    const { agent, files } = opencodeHome(t);
    rmSync(agent, { recursive: true });
    assert.throws(() => fileLog(files.state)("late"));
    assert.equal(existsSync(agent), false);
  });
});

describe("what OpenCode loads", () => {
  it("is an object for both majors that does nothing in a checkout", async () => {
    assert.equal(plugin.id, "flightdeck");
    assert.equal(await plugin.setup({ session: {}, location: { directory: FOLDER } }), undefined);
    assert.deepEqual(await plugin.server({ directory: FOLDER }), {});
  });

  it("does nothing in setup when OpenCode 1 calls it too", async (t) => {
    const box = opencodeHome(t);
    box.save({ server: server() });
    const installed = await box.load();
    assert.equal(await installed.setup({ options: {}, agent: {}, plugin: {} }), undefined);
    assert.equal(await installed.setup(undefined), undefined);
    assert.equal(typeof (await installed.server({ directory: FOLDER })).dispose, "function");
  });

  it("throws nothing when OpenCode gives it something else, or its folder is spoiled", async (t) => {
    const box = opencodeHome(t);
    box.save({ server: server() });
    const installed = await box.load();
    assert.equal(await installed.setup({ session: {} }), undefined);
    assert.deepEqual(await installed.server(undefined), {});
    // The log cannot be written, the settings cannot be read.
    rmSync(box.files.state, { recursive: true, force: true });
    writeFileSync(box.files.state, "");
    box.forget();
    mkdirSync(box.files.settings);
    const cleanup = await installed.setup({ session: {}, location: { directory: FOLDER } });
    await cleanup();
  });

  it("guards every function it hands out, sync or not, with one line for each", async () => {
    const lines = [];
    setLog((line) => lines.push(line));
    const fails = guarded("a hook", async () => {
      throw Object.assign(new Error("secret words"), { code: "EIO" });
    });
    assert.equal(await fails(), undefined);
    assert.equal(await fails(), undefined);
    assert.equal(await guarded("another hook", () => 7)(), 7);
    assert.deepEqual(lines, ["a hook failed (EIO); OpenCode goes on without it"]);
  });

  it("starts and closes with every recorded OpenCode 1, and reports nothing of it", async (t) => {
    const box = opencodeHome(t);
    box.save({ server: server() });
    const installed = await box.load();
    const sent = capture.attempts().length;
    for (const recording of recordings().map((name) => load(name)).filter(({ major }) => major === 1)) {
      const replay = await new Replay(recording, installed).run();
      assert.deepEqual(replay.hooks.filter(({ error }) => error), [], recording.name);
    }
    assert.equal(capture.attempts().length, sent);
    assert.equal(box.log(), "");
  });
});
