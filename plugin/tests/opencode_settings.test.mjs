// The settings of the OpenCode plugin (ARCHITECTURE.md, Plugin (OpenCode) >
// Settings): what a file and the environment give, and what each change does
// to an OpenCode that is running, with events waiting in the queue.
import "./clean_env.mjs";
import { after, before, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { chmodSync, renameSync } from "node:fs";

import { log, setLog } from "../hooks/scripts/core/log.mjs";
import { Queue } from "../opencode/queue.mjs";
import { parseSettings, Settings } from "../opencode/settings.mjs";
import { startFaultyServer } from "./contract_harness.mjs";
import { eventOf, opencodeHome, SAVED, until } from "./opencode_home.mjs";

const parse = (saved = {}, env = {}) => parseSettings(JSON.stringify({ ...SAVED, ...saved }), env);

describe("the settings a file gives", () => {
  it("are what connect saved, with the defaults of a local server", () => {
    assert.deepEqual(parse({ server: "http://localhost:4100/ingest" }), {
      server: "http://localhost:4100",
      api: "http://localhost:4100/api",
      token: "tok_dev",
      user: "ana",
      hostname: "ana-laptop",
      flavor: "opencode",
      capturePrompts: true,
      captureToolInputs: true,
      enforcement: false,
      billingMode: "",
    });
    const own = { server: "https://fd.example/base", api: "https://api.fd.example/", token: "ftd_x", billing_mode: "local" };
    const { server, api, token, billingMode } = parse(own);
    assert.deepEqual([server, api, token, billingMode], ["https://fd.example/base", "https://api.fd.example", "ftd_x", "local"]);
  });

  it("use the development token on this machine's loopback only", () => {
    for (const server of ["http://127.0.0.1:4100", "http://127.8.0.1", "http://[::1]:4100", "http://LOCALHOST.:4100"]) {
      assert.equal(parse({ server }).token, "tok_dev", server);
    }
    for (const server of ["https://fd.example", "http://10.0.0.7:4100", "http://127.0.0.1.example", "http://localhost.example"]) {
      assert.equal(parse({ server }).token, "", server);
    }
  });

  it("capture nothing without a true in the file, and no tool inputs without prompts", () => {
    for (const value of [false, undefined, "false", "true", 1]) {
      const { capturePrompts, captureToolInputs } = parse({ capture_prompts: value });
      assert.deepEqual([capturePrompts, captureToolInputs], [false, false], String(value));
    }
    assert.equal(parse({ capture_tool_inputs: false }).captureToolInputs, false);
    assert.equal(parse({ capture_tool_inputs: false }).capturePrompts, true);
  });

  it("cannot be used without a server, a user and a host", () => {
    for (const saved of [{ server: "" }, { server: "ftp://x" }, { server: "localhost:4100" }, { user: " " }, { hostname: null }]) {
      assert.throws(() => parse(saved), JSON.stringify(saved));
    }
    for (const source of ["", "{", "null", "[]", "7"]) assert.throws(() => parseSettings(source, {}), source);
  });

  it("say nothing when a newer flightdeck wrote them", () => {
    assert.equal(parse({ version: 2 }), null);
  });
});

describe("the environment", () => {
  const all = { capture_prompts: true, capture_tool_inputs: true, enforcement: true };

  it("turns content and stops off", () => {
    assert.equal(parse(all, { FLIGHTDECK_CAPTURE_PROMPTS: "false" }).capturePrompts, false);
    assert.equal(parse(all, { FLIGHTDECK_CAPTURE_PROMPTS: "0" }).captureToolInputs, false);
    const inputs = parse(all, { FLIGHTDECK_CAPTURE_TOOL_INPUTS: "false" });
    assert.deepEqual([inputs.capturePrompts, inputs.captureToolInputs], [true, false]);
    assert.equal(parse(all, { FLIGHTDECK_ENFORCEMENT: "0" }).enforcement, false);
  });

  it("turns nothing on and changes nothing else", () => {
    const none = { capture_prompts: false, capture_tool_inputs: false, enforcement: false };
    const env = {
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
      FLIGHTDECK_CAPTURE_TOOL_INPUTS: "true",
      FLIGHTDECK_ENFORCEMENT: "1",
      FLIGHTDECK_SERVER: "https://elsewhere.example",
      FLIGHTDECK_TOKEN: "ftd_elsewhere",
      FLIGHTDECK_API_URL: "https://elsewhere.example/api",
      FLIGHTDECK_HOSTNAME: "elsewhere",
      FLIGHTDECK_AGENT_NAME: "someone",
      FLIGHTDECK_BILLING_MODE: "local",
    };
    assert.deepEqual(parse(none, env), parse(none));
  });
});

describe("a change while OpenCode runs", () => {
  let first;
  let second;
  let lines;
  before(async () => {
    first = await startFaultyServer();
    second = await startFaultyServer();
  });
  after(() => {
    setLog(null);
    for (const { server } of [first, second]) {
      server.closeAllConnections();
      server.close();
    }
  });
  beforeEach(() => {
    lines = [];
    setLog((line) => lines.push(line));
  });

  const url = ({ port }) => `http://127.0.0.1:${port}`;
  let count = 0;

  /**
   * A session "s" whose start the first server has, with one of its POSTs
   * held there and a call with content waiting behind it.
   */
  async function waiting(t, saved = {}, env = {}) {
    const box = opencodeHome(t);
    box.save({ server: url(first), ...saved });
    const settings = new Settings(box.files.settings, env);
    const queue = new Queue(settings);
    await settings.current();
    const s = `s${(count += 1)}`;
    const got = (server) => server.accepted().filter((body) => body.session_id === s);
    const call = () =>
      queue.push({
        event: eventOf(s, "post_call"),
        content: { has_content: true, content: { text: "secret words" } },
        toolInput: { tool_input: { command: "secret command" } },
      });
    queue.push({ event: eventOf(s, "session_start") });
    await until(() => got(first).length === 1 && queue.size === 0, "the start");
    first.hold((body) => body.session_id === s);
    const held = first.heldCount();
    queue.push({ event: eventOf(s, "pre_call") });
    await until(() => first.heldCount() > held, "the held POST");
    call();
    const release = async () => {
      first.release();
      await until(() => queue.size === 0, "an empty queue");
    };
    return { box, settings, queue, s, got, call, release };
  }

  it("none: everything waiting arrives in order, with its content", async (t) => {
    const { got, release } = await waiting(t);
    await release();
    assert.deepEqual(got(first).map((b) => b.event_type), ["session_start", "pre_call", "post_call"]);
    const [start, , call] = got(first);
    assert.equal(start.capture_prompts, true);
    assert.deepEqual([call.has_content, call.content.text, call.tool_input.command], [true, "secret words", "secret command"]);
  });

  it("capture turned off: what waits leaves without its content, and does not get it back", async (t) => {
    const { box, settings, got, call, release } = await waiting(t);
    box.save({ server: url(first), capture_prompts: false });
    await settings.current();
    call();
    box.save({ server: url(first) });
    await settings.current();
    call();
    await release();
    const [, , before, meanwhile, afterwards] = got(first);
    assert.equal(before.has_content, false);
    assert.equal(JSON.stringify([before, meanwhile]).includes("secret"), false);
    assert.equal(afterwards.content.text, "secret words", "turned on again: the session was started with it");
  });

  it("capture turned off is seen by the queue itself, before the next POST", async (t) => {
    const { box, got, release } = await waiting(t);
    box.save({ server: url(first), capture_prompts: false });
    await release();
    assert.equal(got(first).length, 3);
    assert.equal(JSON.stringify(got(first)).includes("secret"), false);
  });

  it("tool inputs turned off: the rest of the content stays", async (t) => {
    const { box, got, release } = await waiting(t);
    box.save({ server: url(first), capture_tool_inputs: false });
    await release();
    assert.equal(got(first)[2].content.text, "secret words");
    assert.equal("tool_input" in got(first)[2], false);
  });

  it("capture turned on: a session that began without stays without, a new one has it", async (t) => {
    const { box, settings, queue, s, got, call, release } = await waiting(t, { capture_prompts: false });
    box.save({ server: url(first) });
    await settings.current();
    call();
    // The same session started again declares what it did at first.
    queue.push({ event: eventOf(s, "session_start") });
    const other = `${s}-new`;
    queue.push({ event: eventOf(other, "session_start") });
    queue.push({ event: eventOf(other, "post_call"), content: { content: { text: "secret words" } } });
    await release();
    assert.deepEqual(got(first).filter((b) => b.event_type === "session_start").map((b) => b.capture_prompts), [false, false]);
    assert.equal(JSON.stringify(got(first)).includes("secret"), false);
    const [start, call2] = first.accepted().filter((b) => b.session_id === other);
    assert.deepEqual([start.capture_prompts, call2.content.text], [true, "secret words"]);
  });

  for (const began of [false, true]) {
    it(`capture turned ${began ? "off and on" : "on"} after the session_end: resumed, the session is as it began`, async (t) => {
      const box = opencodeHome(t);
      box.save({ server: url(first), capture_prompts: began });
      const settings = new Settings(box.files.settings, {});
      const queue = new Queue(settings);
      const s = `s${(count += 1)}`;
      const push = async (...types) => {
        await settings.current();
        for (const type of types) queue.push({ event: eventOf(s, type), content: type === "post_call" ? { content: { text: "secret words" } } : null });
        await until(() => queue.size === 0, `${types} accepted`);
      };
      await push("session_start", "session_end");
      assert.equal(queue.started(s), false);
      box.save({ server: url(first), capture_prompts: !began });
      await push("session_start", "post_call", "session_end");
      box.save({ server: url(first) });
      await push("session_start", "post_call");
      const got = first.accepted().filter((b) => b.session_id === s);
      assert.deepEqual(got.filter((b) => b.event_type === "session_start").map((b) => b.capture_prompts), [began, began, began]);
      // Never what the session began without, and nothing while capture is off.
      const calls = got.filter((b) => b.event_type === "post_call").map((b) => b.content?.text);
      assert.deepEqual(calls, [undefined, began ? "secret words" : undefined]);
    });
  }

  for (const [what, between] of [
    ["another token", (box, on) => box.save({ server: url(first), token: "ftd_other", ...on })],
    ["the file gone and back", (box) => box.forget()],
  ]) {
    it(`capture turned on, with ${what}: a session of the same server stays without content`, async (t) => {
      const { box, settings, queue, s, got, call, release } = await waiting(t, { capture_prompts: false });
      await release();
      between(box, { capture_prompts: true });
      await settings.current();
      box.save({ server: url(first), token: "ftd_other" });
      await settings.current();
      call();
      queue.push({ event: eventOf(s, "session_start") });
      call();
      await until(() => queue.size === 0, "an empty queue");
      const starts = got(first).filter((b) => b.event_type === "session_start");
      assert.deepEqual(starts.map((b) => b.capture_prompts), [false, false]);
      assert.equal(JSON.stringify(got(first)).includes("secret"), false);
    });
  }

  it("a session whose start was never pushed gets no content", async (t) => {
    const { queue, s, release } = await waiting(t);
    queue.push({ event: eventOf(`${s}-x`, "post_call"), content: { content: { text: "secret words" } } });
    await release();
    const [body] = first.accepted().filter((b) => b.session_id === `${s}-x`);
    assert.equal("content" in body, false);
  });

  for (const [what, change] of [
    ["another server", () => ({ server: url(second) })],
    ["another token", () => ({ server: url(first), token: "ftd_other" })],
  ]) {
    it(`${what}: what waits is dropped, and the session has to be started again`, async (t) => {
      const { box, settings, queue, s, got, release } = await waiting(t);
      const { target } = settings.last;
      assert.equal(queue.started(s), true);
      box.save(change());
      await settings.current();
      assert.equal(settings.last.target, target + 1);
      assert.equal(queue.started(s), false);
      assert.equal(queue.size, 0);
      queue.push({ event: eventOf(s, "session_start", { again: true }) });
      assert.equal(queue.started(s), true);
      await release();
      const all = [...got(first), ...got(second)];
      assert.equal(all.some((b) => b.event_type === "post_call"), false);
      assert.equal(all.at(-1).again, true);
      if (what === "another server") assert.deepEqual(got(second).map((b) => b.event_type), ["session_start"]);
    });
  }

  it("enforcement: the next look has it, and what waits is sent", async (t) => {
    const { box, settings, queue, s, got, release } = await waiting(t, { enforcement: true });
    assert.equal(settings.last.enforcement, true);
    box.save({ server: url(first), enforcement: false });
    assert.equal((await settings.current()).enforcement, false);
    assert.equal(queue.started(s), true);
    await release();
    assert.equal(got(first).length, 3);
  });

  it("the file is gone: quiet, whatever the environment says, until it is back", async (t) => {
    const env = { FLIGHTDECK_SERVER: url(first), FLIGHTDECK_TOKEN: "tok_dev", FLIGHTDECK_CAPTURE_PROMPTS: "true" };
    const { box, settings, queue, s, got, call, release } = await waiting(t, {}, env);
    box.forget();
    assert.equal(await settings.current(), null);
    assert.equal(queue.size, 0);
    call();
    queue.push({ event: eventOf(s, "session_start") });
    await release();
    assert.equal(queue.size, 0);
    // The POST under way when the file went, and nothing after it.
    assert.deepEqual(got(first).map((b) => b.event_type), ["session_start", "pre_call"]);
    box.save({ server: url(first) });
    await settings.current();
    assert.equal(queue.started(s), false, "its next event is a session_start");
    queue.push({ event: eventOf(s, "session_start") });
    await until(() => got(first).length === 3, "the new start");
    assert.deepEqual(lines, []);
  });

  it("the file is moved away and the same one put back: reported to again", async (t) => {
    const { box, settings } = await waiting(t);
    renameSync(box.files.settings, `${box.files.settings}.away`);
    assert.equal(await settings.current(), null);
    renameSync(`${box.files.settings}.away`, box.files.settings);
    assert.equal((await settings.current()).user, "ana");
    first.release();
  });

  it("a file of a newer version: quiet too", async (t) => {
    const { box, settings, queue } = await waiting(t);
    box.save({ server: url(first), version: 2 });
    assert.equal(await settings.current(), null);
    assert.equal(queue.size, 0);
    first.release();
  });

  it("a file that cannot be used: the last good settings stay, with one line that quotes nothing", async (t) => {
    const { box, settings, got, release } = await waiting(t, { token: "ftd_secret" });
    const good = settings.last;
    for (const text of ['{"token":"ftd_secret", broken', JSON.stringify({ ...SAVED, server: "" })]) {
      box.write(text);
      assert.equal(await settings.current(), good);
      await settings.current();
    }
    assert.deepEqual(lines, ["cannot read the settings (SyntaxError); keeping the last ones"]);
    await release();
    assert.equal(got(first)[2].content.text, "secret words");
    box.save({ server: url(first), token: "ftd_secret", user: "bo" });
    assert.equal((await settings.current()).user, "bo");
    box.write("{");
    await settings.current();
    assert.equal(lines.length, 2, "a new failure is a new line");
  });

  it("a file nobody may read counts as one that cannot be used", { skip: process.platform === "win32" || process.getuid() === 0 }, async (t) => {
    const box = opencodeHome(t);
    box.save();
    chmodSync(box.files.settings, 0o000);
    assert.equal(await new Settings(box.files.settings, {}).current(), null);
    assert.deepEqual(lines, ["cannot read the settings (EACCES); nothing is reported"]);
  });

  it("is seen in the order of the looks", async (t) => {
    const box = opencodeHome(t);
    box.save({ user: "one" });
    const settings = new Settings(box.files.settings, {});
    const looks = [settings.current()];
    box.save({ user: "two" });
    looks.push(settings.current(), settings.current());
    const users = (await Promise.all(looks)).map((s) => s.user);
    assert.equal(users.at(-1), "two");
    assert.equal(settings.last.user, "two");
    log("still the test's own log");
    assert.equal(lines.length, 1);
  });
});
