// What the OpenCode plugin reports of a sub-agent: its session, open while it
// works, with what it was asked and what it answered (ARCHITECTURE.md, Plugin
// (OpenCode) > Sessions).
import "./clean_env.mjs";
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { sessionIdOf } from "../opencode/payloads.mjs";
import { newRun, take } from "../opencode/runs.mjs";
import { LOST_AFTER_MS } from "../opencode/v2.mjs";
import { load } from "./opencode_replay.mjs";
import { bySession, later, ofType, report, reportServer } from "./opencode_report.mjs";

const server = reportServer();

// OpenCode's own line before the first prompt of a sub-agent.
const SPAWNED = "You are a subagent spawned by another session.\n";

const types = (events) => events.map((event) => event.event_type);
const starts = (events) => ofType(events, "session_start");
const ends = (events) => ofType(events, "session_end");
const told = (events) =>
  events.filter(({ event_type: type }) => type === "session_start" || type === "session_end").map((e) => (e.incoming_message ?? e.outgoing_message)?.body);

/** The events of the sub-agents, one list for each, in the order they began. */
const children = (events) => bySession(events).map(([, list]) => list).filter(([start]) => start.parent_session_id);
const childOf = (recording) => recording.records.find((r) => r.name === "session.created" && r.data.data.parentID).data.data.sessionID;

/** The place of a record of the session `id`, the `nth` one named `name`. */
function placeOf({ records }, id, name, nth = 0) {
  const places = records.flatMap((r, i) => (r.name === name && (r.data.data ?? r.data.event)?.sessionID === id ? [i] : []));
  assert.ok(places[nth] !== undefined, name);
  return places[nth];
}

/**
 * What OpenCode gives the plugin when the sub-agent `id` is asked `text`:
 * the records of the hook, of the prompt that waits, and of the one that was
 * delivered or taken back.
 */
function asking({ records }, id, text, inboxID = "msg_more") {
  const place = (name) => structuredClone(records[placeOf({ records }, id, name)]);
  const hook = place("session.prompt");
  Object.assign(hook.data.event, { messageID: inboxID, prompt: { text } });
  const [enqueued, delivered] = ["enqueued", "delivered"].map((what) => {
    const record = place(`session.inbox.${what}`);
    record.data.id += inboxID;
    record.data.data.inboxID = inboxID;
    if (record.data.data.item) record.data.data.item.payload.text = text;
    return record;
  });
  return { hook, enqueued, delivered, cancelled: another(enqueued, "session.inbox.cancelled", { inboxID }) };
}

/** The same for one it gets while it works: records to put in. */
function askedMore(recording, id, text) {
  const { hook, enqueued, delivered } = asking(recording, id, text);
  return [hook, enqueued, delivered];
}

/** A copy of `record` as another event, with `data` laid over its own. */
function another(record, name, data) {
  const copy = structuredClone(record);
  Object.assign(copy.data, { id: `${record.data.id}x${name}`, type: name, data: { sessionID: record.data.data.sessionID, ...data } });
  return { ...copy, name };
}

describe("a sub-agent", () => {
  for (const [name, prompt] of [
    // A real model wrote this one, so the recording has its length only.
    ["2.6.7/subagent", "[prompt: 47 characters]"],
    ["2.0.32/subagent", "Reply with ok"],
  ]) {
    it(`${name}: starts with its prompt and ends with its answer`, async (t) => {
      const [child, ...more] = children((await report(t, server, name)).events);
      assert.deepEqual(more, []);
      assert.deepEqual(types(child), ["session_start", "post_call", "session_end"], "the prompt is told once");
      assert.deepEqual(told(child), [SPAWNED + prompt, "ok"]);
      assert.deepEqual([ends(child)[0].end_reason, ends(child)[0].close_reason], ["subagent_finished", "normal_exit"]);
      assert.equal(child[0].incoming_message.captured_at, child[0].timestamp);
    });
  }

  it("called again is the same session, open once for each of its runs", async (t) => {
    const { events } = await report(t, server, "2.6.7/subagent-twice");
    const [child, ...more] = children(events);
    assert.deepEqual(more, []);
    assert.deepEqual(types(child), ["session_start", "post_call", "session_end", "session_start", "post_call", "session_end"]);
    assert.deepEqual(told(child), [`${SPAWNED}The first task`, "first", "Say it again", "second"]);
    // Each run is of the turn its parent was in then.
    const calls = ofType(events, "tool_call");
    assert.deepEqual(starts(child).map((e) => e.turn_id), calls.map((e) => e.turn_id));
    assert.notEqual(calls[0].turn_id, calls[1].turn_id);
  });

  it("of a sub-agent has that one as its parent, and wakes it", async (t) => {
    const recording = load("2.6.7/subagent-nested");
    const [outer, inner] = children((await report(t, server, recording)).events);
    const { sessionID: root } = recording.records.find((r) => r.name === "session.prompt").data.event;
    assert.equal(outer[0].parent_session_id, sessionIdOf(root));
    assert.equal(inner[0].parent_session_id, outer[0].session_id);
    assert.deepEqual(told(inner), [`${SPAWNED}The inner task`, "inner done"]);
    // Nobody asked it anything the second time: the inner one's result came.
    assert.deepEqual(told(outer), [`${SPAWNED}The outer task`, "inner started", undefined, "outer done"]);
    assert.equal(ofType(outer, "pre_call").length, 0);
  });

  it("that was interrupted ends so, without an answer", async (t) => {
    const [child] = children((await report(t, server, "2.6.7/subagent-stopped")).events);
    assert.deepEqual(types(child), ["session_start", "post_call", "session_end"]);
    assert.deepEqual([ends(child)[0].end_reason, ends(child)[0].outgoing_message], ["interrupted", undefined]);
  });

  it("whose run failed ends after the error", () => {
    const run = newRun("ses_c", { parentID: "ses_p", agent: "general" }, "/f");
    const settings = { capturePrompts: true, billingMode: "" };
    const event = (type, data = {}) => take(run, { id: `evt_${type}`, type, created: 1, data }, { settings, parentTurn: "msg_t" });
    event("session.execution.started");
    event("session.step.started", { assistantMessageID: "msg_1", model: { id: "m", providerID: "p" }, started: 1 });
    event("session.text.ended", { assistantMessageID: "msg_1", text: "half" });
    const reports = event("session.execution.failed", { error: { type: "provider.no-route", message: "no" } });
    assert.deepEqual(reports.map(({ type, content }) => [type, content?.outgoing_message]), [["llm_error", undefined], ["session_end", undefined]]);
    assert.equal(reports[1].fields.end_reason, "subagent_finished");
  });

  it("answers with all the texts of its last answer, and only of that", async (t) => {
    const recording = load("2.6.7/subagent-twice");
    const at = placeOf(recording, childOf(recording), "session.text.ended");
    const text = recording.records[at];
    const more = another(text, "session.text.ended", { ...text.data.data, text: "and more" });
    recording.records.splice(at + 1, 0, more);
    const [child] = children((await report(t, server, recording)).events);
    assert.deepEqual(ends(child).map((e) => e.outgoing_message.body), ["first\n\nand more", "second"]);
  });

  it("asked something while it works has a pre_call for that", async (t) => {
    const recording = load("2.0.32/subagent");
    const id = childOf(recording);
    recording.records.splice(placeOf(recording, id, "session.step.started") + 1, 0, ...askedMore(recording, id, "be quick"));
    const [child] = children((await report(t, server, recording)).events);
    assert.deepEqual(types(child), ["session_start", "pre_call", "post_call", "session_end"]);
    assert.equal(ofType(child, "pre_call")[0].content.messages[0].content, "be quick");
    assert.equal(starts(child)[0].incoming_message.body, `${SPAWNED}Reply with ok`);
  });

  it("asked something while it works is not asked it by the start of its next run", async (t) => {
    const recording = load("2.6.7/subagent-nested");
    const id = childOf(recording);
    recording.records.splice(placeOf(recording, id, "session.step.started") + 1, 0, ...askedMore(recording, id, "be quick"));
    const [outer] = children((await report(t, server, recording)).events);
    assert.deepEqual(told(outer), [`${SPAWNED}The outer task`, "inner started", undefined, "outer done"]);
  });

  it("asked something that was taken back before it got it is asked nothing", async (t) => {
    const recording = load("2.6.7/subagent-nested");
    const id = childOf(recording);
    const { hook, enqueued, cancelled } = asking(recording, id, "never mind");
    recording.records.splice(placeOf(recording, id, "session.step.started") + 1, 0, hook, enqueued, cancelled);
    const { events } = await report(t, server, recording);
    const [outer] = children(events);
    assert.deepEqual(told(outer), [`${SPAWNED}The outer task`, "inner started", undefined, "outer done"]);
    assert.equal(ofType(outer, "pre_call").length, 0);
    assert.equal(JSON.stringify(events).includes("never mind"), false);
  });

  it("asked two things, one of them taken back, has the other as the prompt of its next run", async (t) => {
    const recording = load("2.6.7/subagent-nested");
    const id = childOf(recording);
    const first = asking(recording, id, "never mind", "msg_first");
    const second = asking(recording, id, "be quick", "msg_second");
    recording.records.splice(placeOf(recording, id, "session.execution.started", 1) + 1, 0, second.delivered);
    const waiting = [first.hook, first.enqueued, second.hook, second.enqueued, first.cancelled];
    recording.records.splice(placeOf(recording, id, "session.step.started") + 1, 0, ...waiting);
    const [outer] = children((await report(t, server, recording)).events);
    assert.deepEqual(told(outer), [`${SPAWNED}The outer task`, "inner started", "be quick", "outer done"]);
    assert.equal(ofType(outer, "pre_call").length, 0);
  });

  it("whose run fails after the server took it for lost starts once more and ends once", async (t) => {
    const recording = load("2.6.7/subagent-stopped");
    const id = childOf(recording);
    recording.records.splice(placeOf(recording, id, "session.step.failed"), 1);
    const over = placeOf(recording, id, "session.execution.interrupted");
    const error = { type: "provider.no-route", message: "no" };
    recording.records[over] = another(recording.records[over], "session.execution.failed", { error });
    later(recording, over, LOST_AFTER_MS + 60_000);
    const [child] = children((await report(t, server, recording)).events);
    assert.deepEqual(types(child), ["session_start", "session_start", "llm_error", "session_end"]);
  });

  for (const hook of ["session.prompt", "session.context"]) {
    it(`asked again before OpenCode told that it was done (${hook} came first) is one run after the other all the same`, async (t) => {
      const recording = load("2.6.7/subagent-twice");
      const id = childOf(recording);
      const [done] = recording.records.splice(placeOf(recording, id, "session.execution.succeeded"), 1);
      recording.records.splice(placeOf(recording, id, hook, 1) + 1, 0, done);
      const [child] = children((await report(t, server, recording)).events);
      assert.deepEqual(types(child), ["session_start", "post_call", "session_end", "session_start", "post_call", "session_end"]);
      assert.deepEqual(told(child), [`${SPAWNED}The first task`, "first", "Say it again", "second"]);
    });
  }

  it("that said something before it was done answers with the end of it", async (t) => {
    const recording = load("2.6.7/subagent-nested");
    const id = childOf(recording);
    const { data } = recording.records[placeOf(recording, id, "session.text.ended")];
    const at = placeOf(recording, id, "session.step.started");
    const { assistantMessageID } = recording.records[at].data.data;
    recording.records.splice(at + 1, 0, another(recording.records[at], "session.text.ended", { ...data.data, assistantMessageID, text: "let me see" }));
    const [outer] = children((await report(t, server, recording)).events);
    assert.equal(ofType(outer, "post_call")[0].content.response[0].text, "let me see");
    assert.equal(ends(outer)[0].outgoing_message.body, "inner started");
  });

  it("whose context is summed up after its run is opened for that call alone", async (t) => {
    const recording = load("2.6.7/subagent-stopped");
    const { records } = recording;
    const id = childOf(recording);
    const over = placeOf(recording, id, "session.execution.interrupted");
    const hook = structuredClone(records[placeOf(recording, id, "session.context")]);
    Object.assign(hook, { name: "session.compaction", t: records[over].t });
    const tokens = { input: 90, output: 0, reasoning: 0, cache: { read: 0, write: 0 } };
    const moved = another(records[over], "session.usage.updated", { cost: 0, tokens });
    records.splice(over + 1, 0, hook, moved);
    const [child] = children((await report(t, server, recording)).events);
    assert.deepEqual(types(child), ["session_start", "post_call", "session_end", "session_start", "post_call", "session_end"]);
    const [, summary] = ofType(child, "post_call");
    assert.deepEqual([summary.tokens_total, summary.provider_metadata.query_source], [90, "compaction"]);
    assert.deepEqual(told(child).slice(2), [undefined, undefined]);
    assert.deepEqual(ends(child).map((e) => e.end_reason), ["interrupted", "subagent_finished"]);
    assert.equal(ends(child)[1].timestamp, summary.timestamp);
  });

  it("cut by a reload goes on in the next instance, and its answer is kept", async (t) => {
    const recording = load("2.0.32/subagent");
    const { records } = recording;
    const at = placeOf(recording, childOf(recording), "session.text.ended") + 1;
    for (const record of records.slice(at)) record.inst = 1;
    const { t: now } = records[at - 1];
    const setups = records.filter((r) => r.kind === "setup" || r.name === "mcp.transform").map((r) => ({ ...r, inst: 1, t: now }));
    records.splice(at, 0, ...["start", "end"].map((name) => ({ n: 0, t: now, inst: 0, kind: "cleanup", name, data: {} })), ...setups);
    const [child] = children((await report(t, server, recording)).events);
    assert.deepEqual(types(child), ["session_start", "session_end", "session_start", "post_call", "session_end"]);
    assert.deepEqual(ends(child).map((e) => e.end_reason), ["unloaded", "subagent_finished"]);
    assert.deepEqual(told(child), [`${SPAWNED}Reply with ok`, undefined, undefined, "ok"]);
  });

  it("with a long prompt has it in the event's content", async (t) => {
    const recording = load("2.0.32/subagent");
    const long = "word ".repeat(2000);
    recording.records[placeOf(recording, childOf(recording), "session.prompt")].data.event.prompt.text = long;
    for (const capture of [true, false]) {
      const [[start]] = children((await report(t, server, recording, { saved: { capture_prompts: capture } })).events);
      if (capture) {
        assert.equal(start.incoming_message.has_content, true);
        assert.deepEqual([start.content.provider, start.content.response.body], ["flightdeck-subagent", long]);
      } else {
        assert.deepEqual([start.incoming_message, start.has_content, start.content], [undefined, false, null]);
      }
      t.mock.restoreAll();
    }
  });
});
