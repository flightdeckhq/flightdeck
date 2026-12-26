// What leaves the machine of a session's content (ARCHITECTURE.md, Plugin
// (OpenCode) > Content; Prompt capture). Every text of a recording is
// replaced by one that can be told apart, and looked for in the bytes sent.
import "./clean_env.mjs";
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { until } from "./opencode_home.mjs";
import { load, recordings } from "./opencode_replay.mjs";
import { ofType, report, reporting, reportServer, sharedBy } from "./opencode_report.mjs";

const RECORDINGS = recordings().filter((name) => load(name).major === 2);
const server = reportServer();

// Per event type, the texts in its data, by what they are.
const TEXTS = {
  "session.inbox.enqueued": { prompt: ["item", "payload", "text"] },
  "session.text.ended": { answer: ["text"] },
  "session.reasoning.ended": { answer: ["text"] },
  "session.compaction.ended": { summary: ["text"] },
  "session.renamed": { title: ["title"] },
  "session.tool.input.ended": { input: ["text"] },
  "session.tool.failed": { error: ["error", "message"] },
  "session.step.failed": { error: ["error", "message"], body: ["error", "response", "body"] },
  "session.retry.scheduled": { error: ["error", "message"], body: ["error", "response", "body"] },
  "session.compaction.failed": { error: ["error", "message"] },
  "session.execution.failed": { error: ["error", "message"], body: ["error", "response", "body"] },
  "permission.asked": { question: ["message"], resource: ["resources", 0] },
};

const mark = (what) => `<<${what}>>`;

function replace(data, [key, ...rest], text) {
  if (rest.length > 0) return data?.[key] && replace(data[key], rest, text);
  if (typeof data?.[key] === "string") data[key] = text;
  return undefined;
}

/** Mark every value of a tool's input. */
function inputs(input) {
  for (const key of Object.keys(input)) input[key] = mark("input");
}

/** The recording with every content in it marked. */
function marked(name) {
  const recording = load(name);
  for (const { kind, name: type, data } of recording.records) {
    if (kind === "event") {
      for (const [what, path] of Object.entries(TEXTS[type] ?? {})) replace(data.data, path, mark(what));
      if (type === "session.tool.called") inputs(data.data.input);
      if (data.data?.metadata?.input) inputs(data.data.metadata.input);
      for (const call of data.data?.metadata?.toolCalls ?? []) inputs(call.input);
      if (type === "session.tool.success") {
        for (const part of data.data.content) part.text = mark("output");
        Object.assign((data.data.metadata ??= {}), { all: mark("output") });
      }
      if (type === "session.created") data.data.title = mark("title");
    } else if (kind === "hook") {
      const { system, messages, prompt, input, result, error, metadata } = data.event;
      if (input) inputs(input);
      if (metadata?.input) inputs(metadata.input);
      if (result) Object.assign(result, { output: mark("output"), content: [{ type: "text", text: mark("output") }] });
      if (error) error.message = mark("error");
      for (const part of system ?? []) Object.assign(part, { text: mark("system"), metadata: { text: mark("metadata") } });
      if (messages) data.event.messages = [{ role: "user", content: [{ type: "text", text: mark("history") }] }];
      if (prompt) prompt.text = mark("prompt");
    } else if (kind === "answer" && data.result?.title) data.result.title = mark("title");
  }
  return recording;
}

/** The kinds of content in what was sent. */
const found = (sent) => [...new Set([...JSON.stringify(sent).matchAll(/<<(\w+)>>/g)].map((m) => m[1]))].sort();

describe("with capture on", () => {
  it("prompts, system prompts, answers, summaries, tool inputs and outputs and error texts are sent, and nothing else", async (t) => {
    const all = new Set();
    for (const name of RECORDINGS) for (const what of found((await report(t, server, marked(name))).events)) all.add(what);
    assert.deepEqual([...all].sort(), ["answer", "error", "input", "output", "prompt", "summary", "system"]);
  });
});

describe("with capture off", () => {
  for (const name of RECORDINGS) {
    it(`${name}: no content leaves, and the rest is the same`, async (t) => {
      const on = (await report(t, server, marked(name))).events;
      t.mock.restoreAll();
      const off = (await report(t, server, marked(name), { saved: { capture_prompts: false } })).events;
      assert.deepEqual(found(off), []);
      for (const event of off) assert.deepEqual([event.has_content, event.content], [false, null]);
      assert.equal(off.length, on.length);
      const metadata = (events) =>
        events.map((e) => [e.id, e.event_type, e.tokens_total, e.tool_name, e.model, e.turn_id, e.error?.error_type]).sort();
      assert.deepEqual(metadata(off), metadata(on));
      for (const start of ofType(off, "session_start")) assert.equal(start.capture_prompts, false);
    });
  }

  it("a tool's error is there, without its text", async (t) => {
    const { events } = await report(t, server, "2.6.7/mcp-refused", { saved: { capture_prompts: false } });
    assert.equal(ofType(events, "mcp_tool_call")[0].error.message, "<redacted>");
    const failed = (await report(t, server, "2.6.7/auth-error", { saved: { capture_prompts: false } })).events;
    assert.equal(ofType(failed, "llm_error")[0].error.error_message, "OpenCode API error");
  });

  it("nothing of it is kept for the next instance", async (t) => {
    for (const [capture, wanted] of [
      [true, ["prompt", "system"]],
      [false, []],
    ]) {
      const { replay } = await reporting(t, server, marked("2.6.7/reload-in-answer"), { saved: { capture_prompts: capture } });
      await replay.until("cleanup end");
      const left = globalThis[Symbol.for("flightdeck.opencode")];
      assert.equal(Object.keys(left).length, 1);
      assert.deepEqual(found(left), wanted);
      await replay.run();
      t.mock.restoreAll();
    }
  });
});

describe("with tool inputs off", () => {
  it("no input leaves, in a tool's event or in the call that asked for it, and no error text", async (t) => {
    const saved = { capture_tool_inputs: false };
    const { events } = await report(t, server, marked("2.6.7/read-file"), { saved });
    assert.deepEqual(found(events), ["answer", "output", "prompt", "system"]);
    const [call] = ofType(events, "post_call").filter((event) => event.content);
    assert.deepEqual(call.content.tools, [{ type: "tool_use", id: "toolu_01E1vATVZ1qFQwU8iTnxs3pi", name: "read" }]);
    const [tool] = ofType(events, "tool_call");
    assert.deepEqual([tool.tool_input, tool.content.tools], [null, [{ type: "tool_use", name: "read" }]]);
    const mcp = (await report(t, server, marked("2.6.7/mcp-code-mode"), { saved })).events;
    assert.deepEqual(found(mcp), ["answer", "output", "prompt", "system"]);
    assert.equal(ofType(mcp, "mcp_tool_call")[0].content.tool_input, null);
    const failed = (await report(t, server, marked("2.6.7/mcp-refused"), { saved })).events;
    assert.equal(ofType(failed, "mcp_tool_call")[0].error.message, "<redacted>");
  });
});

describe("capture turned on after a session began without", () => {
  for (const [what, name, moment] of [
    ["moved to another folder", "2.6.7/moved", "event session.moved"],
    ["cut by a reload", "2.6.7/reload-in-answer", "cleanup end"],
  ]) {
    it(`sends none of its content when it is ${what}`, async (t) => {
      const { replay, save, sent } = await reporting(t, server, marked(name), { saved: { capture_prompts: false } });
      await replay.until(moment);
      save({ capture_prompts: true });
      await replay.run();
      const starts = ofType(sent(), "session_start");
      assert.ok(starts.length > 0);
      for (const start of starts) assert.equal(start.capture_prompts, false);
      assert.ok(ofType(sent(), "post_call").length > 1);
      assert.deepEqual(found(sent()), []);
    });
  }
});

describe("capture turned off in the middle of a run", () => {
  it("nothing leaves from then on, of what waits either, nor of a step that had begun", async (t) => {
    const { replay, save, sent } = await reporting(t, server, marked("2.6.7/read-file"));
    await replay.until("event session.tool.called");
    await until(() => sent().length === 3, "what came before");
    // Held back, so that events wait.
    server.capture.hold(() => true);
    await replay.until("event session.step.ended");
    save({ capture_prompts: false });
    await replay.until("event session.step.started");
    server.capture.release();
    save();
    await replay.run();
    const after = sent().slice(3);
    assert.deepEqual(after.map((e) => e.event_type), ["tool_call", "post_call", "post_call", "session_end"]);
    // The first of them was on its way already.
    assert.deepEqual(found(after.slice(1)), []);
  });

  it("nothing of a step that ran while it was off, though it is on again at its end", async (t) => {
    const { replay, save, sent } = await reporting(t, server, marked("2.6.7/prompt"));
    await replay.until("event session.step.started");
    save({ capture_prompts: false });
    await replay.until("event session.step.first-token");
    save();
    await replay.run();
    const call = ofType(sent(), "post_call").at(-1);
    assert.deepEqual([call.tokens_total, call.content], [107, null]);
  });

  it("nothing a hook showed while it was off, though it is on again when the step begins", async (t) => {
    const recording = marked("2.6.7/prompt");
    const context = recording.records.find((r) => r.name === "session.context");
    // Asked about once the plugin has taken the hook in, which nothing else shows.
    context.data.event.model.providerID = "other";
    const { replay, save, sent } = await reporting(t, server, recording);
    await replay.until("event session.inbox.delivered");
    save({ capture_prompts: false });
    await replay.until("hook session.context");
    await until(() => replay.calls.some(({ input }) => input === "other"), "the hook");
    save();
    await replay.run();
    assert.equal(found(sent()).includes("system"), false);
    assert.equal(ofType(sent(), "post_call").at(-1).tokens_total, 107);
  });

  it("nothing a hook showed of a call, or asked a sub-agent, while it was off, though it is on again at the end", async (t) => {
    const calls = await reporting(t, server, marked("2.6.7/mcp-code-mode"));
    await calls.replay.until(({ name, data }) => name === "tool.execute.before" && data.event.tool === "read");
    calls.save({ capture_prompts: false });
    for (let i = 0; i < 2; i += 1) await calls.replay.until("hook tool.execute.before");
    await calls.settled();
    calls.save();
    await calls.replay.run();
    const sent = ofType(calls.sent(), "mcp_tool_call");
    assert.deepEqual(sent.map((call) => [call.content.tool_input, found(call)]), Array(2).fill([null, ["output"]]));
    t.mock.restoreAll();

    // Asked again before the end of its first run was told: the prompt waits.
    const recording = marked("2.6.7/subagent-twice");
    const [child] = recording.records.filter((r) => r.name === "session.created").map((r) => r.data.data).filter((data) => data.parentID);
    const isOf = (name) => (r) => r.name === name && (r.data.event ?? r.data.data).sessionID === child.sessionID;
    const [done] = recording.records.splice(recording.records.findIndex(isOf("session.execution.succeeded")), 1);
    const asked = recording.records.findLast(isOf("session.prompt"));
    recording.records.splice(recording.records.indexOf(asked) + 1, 0, done);
    const again = await reporting(t, server, recording);
    await again.replay.until((r) => recording.records.indexOf(r) === recording.records.indexOf(asked) - 1);
    again.save({ capture_prompts: false });
    await again.replay.step();
    await again.settled();
    again.save();
    await again.replay.run();
    const starts = ofType(again.sent(), "session_start").filter((e) => e.parent_session_id);
    assert.deepEqual(starts.map((e) => found(e.incoming_message ?? null)), [["prompt"], []]);
  });

  it("nothing stays in the process of a sub-agent's prompt and answer, or of calls inside an `execute`", async (t) => {
    const isHook = (what, tool) => (r) => r.name === `tool.execute.${what}` && r.data.event.tool === tool;
    for (const [name, moment, held] of [
      ["2.0.32/subagent", "event session.text.ended", ["answer", "input", "prompt", "system"]],
      ["2.6.7/mcp-code-mode", isHook("before", "demo_srv_echo"), ["input", "prompt", "system"]],
      // Over, and waiting for the answer to their questions.
      ["2.6.7/mcp-asked-rejected", isHook("after", "demo_srv_echo"), ["error", "input", "prompt", "system"]],
    ]) {
      const played = await reporting(t, server, marked(name));
      await played.replay.until(moment);
      await played.settled();
      const runs = () => [...sharedBy(played.box).sessions.values()].map(({ run }) => run);
      assert.deepEqual(found(runs()), held, name);
      played.save({ capture_prompts: false });
      await sharedBy(played.box).settings.current();
      assert.deepEqual(found(runs()), [], name);
      await played.replay.run();
      t.mock.restoreAll();
    }
  });

  for (const [what, change] of [
    ["capture is off", ({ save }) => save({ capture_prompts: false })],
    ["the settings are gone", ({ box }) => box.forget()],
  ]) {
    it(`nothing of it stays in the process once an instance finds that ${what}`, async (t) => {
      let played;
      for (const [moment, held] of [
        ["event session.step.started", () => [...sharedBy(played.box).sessions.values()].map(({ run }) => run)],
        ["cleanup end", () => globalThis[Symbol.for("flightdeck.opencode")]],
      ]) {
        played = await reporting(t, server, marked("2.6.7/reload-in-answer"));
        await played.replay.until(moment);
        assert.deepEqual(found(held()), ["prompt", "system"], moment);
        change(played);
        // Any folder's look: they share the settings.
        await sharedBy(played.box).settings.current();
        assert.deepEqual(found(held()), [], moment);
        played.save();
        const before = played.sent().length;
        await played.replay.run();
        assert.deepEqual(found(ofType(played.sent().slice(before), "post_call")).filter((kind) => kind !== "answer"), []);
        t.mock.restoreAll();
      }
    });
  }

  it("a session's title, which OpenCode tells with the session, is not kept, whatever the settings", async (t) => {
    const played = await reporting(t, server, marked("2.6.7/subagent"));
    await played.replay.until("event session.step.ended");
    const held = [...sharedBy(played.box).sessions.values()];
    assert.deepEqual(held.map(({ info }) => info), [null, null]);
    assert.equal(found(held.map(({ run }) => run)).includes("title"), false);
    await played.replay.run();
  });

  it("nothing is left for the next instance of an answer that had begun", async (t) => {
    const { replay, save } = await reporting(t, server, marked("2.6.7/reload-in-answer"));
    await replay.until("event session.text.started");
    save({ capture_prompts: false });
    await replay.until("cleanup end");
    const left = globalThis[Symbol.for("flightdeck.opencode")];
    assert.equal(Object.keys(left).length, 1);
    assert.deepEqual(found(left), []);
    await replay.run();
  });
});
