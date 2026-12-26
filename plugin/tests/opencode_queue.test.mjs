// The delivery of the OpenCode plugin (ARCHITECTURE.md, Plugin (OpenCode) >
// Delivery): order, retries, bounds, and an outage from its first failure to
// the server's return.
import "./clean_env.mjs";
import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";

import { setLog } from "../hooks/scripts/core/log.mjs";
import { INGESTION_MAX_PAST_MS } from "../hooks/scripts/core/poster.mjs";
import { MAX_BYTES, MAX_EVENTS, MAX_SENDING, Queue, RETRY_DELAYS_MS } from "../opencode/queue.mjs";
import { Settings } from "../opencode/settings.mjs";
import { startFaultyServer } from "./contract_harness.mjs";
import { mockClock } from "./mock_clock.mjs";
import { eventOf, opencodeHome, until } from "./opencode_home.mjs";

let capture;
let lines;
beforeEach(async () => {
  capture = await startFaultyServer();
  lines = [];
  setLog((line) => lines.push(line));
});
afterEach(() => {
  setLog(null);
  capture.server.closeAllConnections();
  capture.server.close();
});

const types = (bodies) => bodies.map((b) => b.event_type);
const idsOf = (bodies) => bodies.map((b) => b.id);

async function queueTo(t, port = capture.port) {
  const box = opencodeHome(t);
  box.save({ server: `http://127.0.0.1:${port}` });
  const settings = new Settings(box.files.settings, {});
  await settings.current();
  const queue = new Queue(settings);
  return { box, settings, queue, server: `http://127.0.0.1:${port}` };
}

/** Let everything a step of the clock set off finish: requests, file looks, promises. */
async function settled(queue, attempts, n) {
  await until(() => attempts().length >= n, `attempt ${n}`);
  // The answer's way back into the queue.
  await until(() => queue.failing || queue.size === 0, "the answer");
}

/**
 * Wait until the queue is empty, one event after the other: each is a look
 * at the settings file, and thousands of those take as long as they take on
 * a busy machine.
 */
async function drained(queue) {
  while (queue.size > 0) {
    const { size } = queue;
    await until(() => queue.size < size, `the next of ${size} events`);
  }
}

describe("the clock of these tests", () => {
  it("still clears a timer set before it was mocked, and is the real one again afterwards", async (t) => {
    const { setTimeout: later, clearTimeout: clear } = globalThis;
    let ran = false;
    const early = later(() => (ran = true), 1);
    mockClock(t);
    clearTimeout(early);
    // Of two timers of one length the one set first runs first.
    await new Promise((resolve) => later(resolve, 1));
    assert.equal(ran, false);
    t.mock.reset();
    assert.equal(globalThis.clearTimeout, clear);
  });
});

describe("order", () => {
  it("is kept within a session, a slow event holding back the ones behind it", async (t) => {
    const { queue } = await queueTo(t);
    capture.hold((b) => b.event_type === "pre_call");
    const events = ["session_start", "pre_call", "post_call", "session_end"].map((type) => eventOf("a", type));
    for (const event of events) queue.push({ event });
    queue.push({ event: eventOf("b", "session_start") });
    await until(() => capture.heldCount() === 1 && capture.accepted().length === 2, "both starts");
    assert.deepEqual(types(capture.accepted()), ["session_start", "session_start"], "the other session goes on");
    capture.release();
    await until(() => queue.size === 0, "the rest");
    assert.deepEqual(idsOf(capture.accepted().filter((b) => b.session_id === "a")), idsOf(events));
  });

  it("at most four sessions send at the same time", async (t) => {
    const { queue } = await queueTo(t);
    capture.hold(() => true);
    for (let i = 0; i < MAX_SENDING + 3; i++) queue.push({ event: eventOf(`s${i}`, "session_start") });
    await until(() => capture.heldCount() >= MAX_SENDING, "the first four");
    // A fifth would have been sent in the same moment: give it a round trip.
    await fetch(`http://127.0.0.1:${capture.port}/other`).then((r) => r.text());
    assert.equal(capture.attempts().length, MAX_SENDING);
    capture.release();
    await until(() => queue.size === 0, "the rest");
    assert.equal(capture.accepted().length, MAX_SENDING + 3);
  });
});

describe("a failed POST", () => {
  it("is made again after 1, 2, 5, 15 and then every 30 seconds, and the session waits behind it", async (t) => {
    const { queue } = await queueTo(t);
    mockClock(t);
    capture.fail(() => true, { status: 503, times: 7 });
    queue.push({ event: eventOf("a", "session_start") });
    queue.push({ event: eventOf("a", "post_call") });
    await settled(queue, capture.attempts, 1);
    assert.deepEqual(RETRY_DELAYS_MS, [1000, 2000, 5000, 15_000, 30_000]);
    for (const [i, delay] of [...RETRY_DELAYS_MS, 30_000].entries()) {
      t.mock.timers.tick(delay - 1);
      await fetch(`http://127.0.0.1:${capture.port}/other`).then((r) => r.text());
      assert.equal(capture.attempts().length, i + 1, `not before ${delay} ms`);
      t.mock.timers.tick(1);
      await until(() => capture.attempts().length === i + 2, `the attempt after ${delay} ms`);
      // Back in the queue, with the next timer set.
      await fetch(`http://127.0.0.1:${capture.port}/other`).then((r) => r.text());
    }
    assert.deepEqual(types(capture.attempts()), Array(7).fill("session_start"));
    t.mock.timers.tick(30_000);
    await until(() => queue.size === 0, "the server's return");
    assert.deepEqual(types(capture.accepted()), ["session_start", "post_call"]);
    assert.equal(new Set(idsOf(capture.attempts().slice(0, 8))).size, 1, "every attempt is the same event");
  });

  it("starts the delays over once the session's event got through", async (t) => {
    const { queue } = await queueTo(t);
    mockClock(t);
    capture.fail((b) => b.event_type === "session_start", { times: 2 });
    capture.fail((b) => b.event_type === "post_call");
    queue.push({ event: eventOf("a", "session_start") });
    queue.push({ event: eventOf("a", "post_call") });
    for (const [n, delay] of [[1, 1000], [2, 2000], [4, 1000]]) {
      await until(() => capture.attempts().length === n, `attempt ${n}`);
      await fetch(`http://127.0.0.1:${capture.port}/other`).then((r) => r.text());
      t.mock.timers.tick(delay);
    }
    await until(() => queue.size === 0, "both events");
    assert.equal(capture.attempts().length, 5);
  });

  it("is given up when the server refuses the event itself, and the next one is sent", async (t) => {
    const { queue } = await queueTo(t);
    capture.fail((b) => b.event_type === "pre_call", { status: 400, body: '{"error":"invalid event"}' });
    for (const type of ["session_start", "pre_call", "post_call"]) queue.push({ event: eventOf("a", type) });
    await until(() => queue.size === 0, "the rest");
    assert.deepEqual(types(capture.accepted()), ["session_start", "post_call"]);
    assert.deepEqual(lines, ["the server refused a pre_call event (HTTP 400); it was dropped"]);
    assert.equal(queue.failing, false, "a refusal is an answer");
  });

  it("for its time is made again while the clocks may disagree, and given up two days later", async (t) => {
    const { queue } = await queueTo(t);
    const skew = { status: 400, body: '{"error":"occurred_at outside the clock-skew window"}' };
    capture.fail((b) => b.event_type === "pre_call", { ...skew, times: Infinity });
    const old = new Date(Date.now() - INGESTION_MAX_PAST_MS - 1000).toISOString();
    queue.push({ event: eventOf("a", "pre_call", { timestamp: old }) });
    await until(() => queue.size === 0, "the old one dropped");
    queue.push({ event: eventOf("b", "pre_call") });
    await until(() => queue.failing, "the recent one refused");
    assert.equal(queue.size, 1);
  });
});

describe("a full queue", () => {
  // No request goes there: every event stays, except for what is dropped.
  const nowhere = (t) => queueTo(t, 1);

  it("drops the oldest events and never a session_start, and says how many", async (t) => {
    const { settings, queue } = await nowhere(t);
    mockClock(t);
    queue.push({ event: eventOf("a", "session_start") });
    await until(() => queue.failing, "the first failure");
    const events = Array.from({ length: MAX_EVENTS + 9 }, () => eventOf("a", "post_call"));
    for (const event of events) queue.push({ event });
    assert.equal(queue.size, MAX_EVENTS);
    assert.equal(lines.filter((line) => /queue is full/.test(line)).length, 1);
    // The server is back at the same address: another one would be another
    // server, for which the queue is dropped.
    const sent = [];
    t.mock.method(globalThis, "fetch", async (_, { body }) => {
      sent.push(JSON.parse(body));
      return new Response('{"status":"ok"}', { status: 200 });
    });
    t.mock.timers.tick(RETRY_DELAYS_MS[0]);
    await drained(queue);
    assert.deepEqual(idsOf(sent.slice(1)), idsOf(events.slice(10)));
    assert.equal(sent[0].event_type, "session_start");
    assert.equal(lines.at(-1), `${settings.last.server} answers again; dropped meanwhile: 10 events, the content of 0`);
  });

  it("drops content before any event, the oldest content first", async (t) => {
    const { queue } = await nowhere(t);
    mockClock(t);
    const sent = [];
    queue.push({ event: eventOf("a", "session_start") });
    await until(() => queue.failing, "the first failure");
    const quarter = "x".repeat(MAX_BYTES / 4);
    for (let i = 0; i < 6; i++) queue.push({ event: eventOf("a", "post_call"), content: { content: `${i}${quarter}` } });
    // Larger than the whole queue: only its own content goes.
    queue.push({ event: eventOf("a", "post_call"), content: { content: "y".repeat(MAX_BYTES) } });
    assert.equal(queue.size, 8);
    t.mock.method(globalThis, "fetch", async (_, { body }) => {
      sent.push(JSON.parse(body));
      return new Response("{}", { status: 200 });
    });
    t.mock.timers.tick(RETRY_DELAYS_MS[0]);
    await until(() => queue.size === 0, "everything");
    assert.deepEqual(sent.slice(1).map((b) => b.content?.[0]), [undefined, undefined, undefined, "3", "4", "5", undefined]);
    assert.ok(lines.some((line) => /0 events, the content of 4$/.test(line)), lines.join("\n"));
  });

  it("is counted for one server: after a change of server the count starts over", async (t) => {
    const { box, settings, queue } = await nowhere(t);
    const overfill = async () => {
      queue.push({ event: eventOf("a", "session_start") });
      await until(() => queue.failing, "the failure");
      for (let i = 0; i < MAX_EVENTS; i++) queue.push({ event: eventOf("a", "post_call") });
    };
    mockClock(t);
    await overfill();
    box.save({ server: `http://127.0.0.1:${capture.port}` });
    await settings.current();
    capture.fail(() => true, { status: 503 });
    await overfill();
    assert.equal(lines.filter((line) => /queue is full/.test(line)).length, 2);
    t.mock.method(globalThis, "fetch", async () => new Response("{}", { status: 200 }));
    t.mock.timers.tick(RETRY_DELAYS_MS[0]);
    await drained(queue);
    assert.equal(lines.at(-1), `${settings.last.server} answers again; dropped meanwhile: 1 events, the content of 0`);
  });

  it("goes over the limit rather than drop a session_start", async (t) => {
    const { queue } = await nowhere(t);
    for (let i = 0; i < MAX_EVENTS + 5; i++) queue.push({ event: eventOf(`s${i}`, "session_start") });
    queue.push({ event: eventOf("s0", "post_call") });
    assert.equal(queue.size, MAX_EVENTS + 5);
    await until(() => queue.failing, "the failure, so that it is not logged in the next test");
  });
});

describe("an outage", () => {
  it("costs one line when it begins and one when it ends, and the events are kept", async (t) => {
    const { settings, queue } = await queueTo(t);
    mockClock(t);
    capture.fail(() => true, { status: 502, times: 3 });
    for (const type of ["session_start", "post_call"]) queue.push({ event: eventOf("a", type) });
    for (const [i, delay] of RETRY_DELAYS_MS.slice(0, 3).entries()) {
      await until(() => capture.attempts().length === i + 1, `attempt ${i + 1}`);
      await fetch(`http://127.0.0.1:${capture.port}/other`).then((r) => r.text());
      assert.equal(queue.failing, true);
      t.mock.timers.tick(delay);
    }
    await until(() => queue.size === 0, "the server's return");
    const { server } = settings.last;
    assert.deepEqual(lines, [`cannot reach ${server} (HTTP 502); events are kept and sent later`, `${server} answers again`]);
    assert.equal(queue.failing, false);
  });

  it("names a refused token, without the token", async (t) => {
    const { box, settings, queue, server } = await queueTo(t);
    box.save({ server, token: "ftd_secret" });
    await settings.current();
    capture.fail(() => true, { status: 401 });
    queue.push({ event: eventOf("a", "session_start") });
    await until(() => queue.failing, "the refusal");
    assert.deepEqual(lines, [`the token was refused by ${server} (HTTP 401); events are kept and sent later`]);
  });

  it("ends for the queue when the server is changed: the new one is tried at once", async (t) => {
    const { box, settings, queue } = await queueTo(t, 1);
    // No timer runs out here: "at once" is without one.
    mockClock(t, ["setTimeout"]);
    queue.push({ event: eventOf("a", "session_start") });
    await until(() => queue.failing, "the first failure");
    box.save({ server: `http://127.0.0.1:${capture.port}` });
    await settings.current();
    assert.equal(queue.failing, false);
    queue.push({ event: eventOf("a", "session_start") });
    await until(() => capture.accepted().length === 1, "the start at the new server");
  });

  it("does not keep the process alive with a timer, and an empty queue sets none", async (t) => {
    const made = [];
    const real = globalThis.setTimeout;
    t.mock.method(globalThis, "setTimeout", (run, ms, ...rest) => {
      const timer = real(run, ms, ...rest);
      made.push({ ms, timer });
      return timer;
    });
    const { queue } = await queueTo(t);
    queue.push({ event: eventOf("a", "session_start") });
    await until(() => queue.size === 0, "the start");
    const retries = () => made.filter(({ ms }) => ms > 0 && ms <= RETRY_DELAYS_MS[0]);
    assert.equal(retries().length, 0);
    capture.fail(() => true, { times: Infinity });
    queue.push({ event: eventOf("a", "post_call") });
    await until(() => retries().length === 1, "the retry's timer");
    assert.equal(retries()[0].timer.hasRef(), false);
  });
});

describe("an event that cannot be sent at all", () => {
  it("is refused by push, and leaves nothing behind", async (t) => {
    const { queue } = await queueTo(t);
    const circular = {};
    circular.self = circular;
    assert.throws(() => queue.push({ event: eventOf("a", "pre_call", { circular }) }));
    assert.equal(queue.size, 0);
    queue.push({ event: eventOf("a", "post_call") });
    await until(() => queue.size === 0, "the rest");
    assert.deepEqual(types(capture.accepted()), ["post_call"]);
  });
});

describe("a session", () => {
  it("is started from its session_start to its session_end, and can start again", async (t) => {
    const { queue } = await queueTo(t);
    assert.equal(queue.started("a"), false);
    queue.push({ event: eventOf("a", "session_start") });
    assert.equal(queue.started("a"), true);
    queue.push({ event: eventOf("a", "session_end") });
    assert.equal(queue.started("a"), false);
    queue.push({ event: eventOf("a", "session_start") });
    queue.push({ event: eventOf("a", "post_call"), content: { content: "words" } });
    await until(() => queue.size === 0, "all four");
    assert.equal(queue.started("a"), true);
    assert.equal(capture.accepted().at(-1).content, "words");
  });
});

describe("a turn", () => {
  it("is on the events that belong to one, when its id can be one", async (t) => {
    const { queue } = await queueTo(t);
    const push = (type, fields) => queue.push({ event: eventOf("turns", type, { turn_id: "msg_1", ...fields }) });
    push("session_start");
    push("session_start", { parent_session_id: "above" });
    push("post_call");
    push("post_call", { turn_id: "two words" });
    push("post_call", { turn_id: "x".repeat(129) });
    push("directive_result");
    push("session_end");
    await until(() => queue.size === 0, "an empty queue");
    const turns = capture.accepted().filter((b) => b.session_id === "turns").map((b) => b.turn_id);
    assert.deepEqual(turns, [undefined, "msg_1", "msg_1", undefined, undefined, undefined, undefined]);
  });
});

describe("a server that never answers", () => {
  it("is a failure after the poster's two seconds", async (t) => {
    const deaf = createServer(() => {});
    await new Promise((resolve) => deaf.listen(0, "127.0.0.1", resolve));
    t.after(() => {
      deaf.closeAllConnections();
      deaf.close();
    });
    const { queue } = await queueTo(t, deaf.address().port);
    queue.push({ event: eventOf("a", "session_start") });
    await until(() => queue.failing, "the timeout");
    assert.equal(queue.size, 1);
    assert.match(lines[0], /\(timeout\)/);
  });
});
