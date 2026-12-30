// What the OpenCode plugin reports of each recorded run of OpenCode 2: its
// model calls, tools and errors (ARCHITECTURE.md, Plugin (OpenCode) >
// Events). The whole of it is in fixtures/opencode/expected/, which
// ingestion's handler takes in a Go test and the pipeline in an integration
// test. Where they hold `[system prompt: 1067 characters]` the recording does:
// OpenCode's own words to the model and a real model's are not in it
// (tests/otlp/content_rule.py), and the plugin sends on what it was given.
// After a wanted change:
//
//   UPDATE_EXPECTED=1 node --test plugin/tests/opencode_calls.test.mjs
import "./clean_env.mjs";
import assert from "node:assert/strict";
import { mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import { billingMode, errorTypeOf, messageOf } from "../opencode/payloads.mjs";
import { ASIDE_LIMIT_MS, handOver, newRun, take, takeHook } from "../opencode/runs.mjs";
import { load, recordings } from "./opencode_replay.mjs";
import { bySession, ofType, report, reportServer } from "./opencode_report.mjs";

const EXPECTED = fileURLToPath(new URL("./fixtures/opencode/expected/", import.meta.url));
const RECORDINGS = recordings().filter((name) => load(name).major === 2);
const fileOf = (name) => `${name.replace("/", "-")}.json`;

const server = reportServer();
const text = (step) => step.content.system.map((part) => part.text);

/** The recorded events of `type`, each once, as data. */
const recorded = (name, type) => [
  ...new Map(load(name).records.filter((r) => r.kind === "event" && r.name === type).map((r) => [r.data.id, r.data.data])).values(),
];
const totalOf = ({ input, output, reasoning, cache }) => input + output + reasoning + cache.read + cache.write;

/** What an event says whatever machine and version sent it. */
function settled(event) {
  const { context } = event;
  return {
    ...event,
    ...(event.sensor_version && { sensor_version: "flightdeck-plugin/0.0.0" }),
    ...(context && { context: { ...context, os: "Linux", arch: "x64", pid: 1 } }),
  };
}

describe("every recording of OpenCode 2", () => {
  it("has its file of expected events, and nothing else has", () => {
    if (process.env.UPDATE_EXPECTED) return;
    assert.deepEqual(readdirSync(EXPECTED).sort(), RECORDINGS.map(fileOf).sort());
  });

  for (const name of RECORDINGS) {
    it(`${name}: reported as expected, with the tokens OpenCode counts`, async (t) => {
      const { events, replay, box } = await report(t, server, name);
      assert.deepEqual(replay.hooks.filter(({ error }) => error), []);
      assert.equal(box.log(), "");

      const sessions = bySession(events);
      // Sessions send side by side: only the order within each is certain.
      const sorted = sessions.flatMap(([, list]) => list.map(settled));
      assert.equal(sorted.length, events.length, "every event is of a session that was started");
      const written = `[\n${sorted.map((event) => JSON.stringify(event)).join(",\n")}\n]\n`;
      if (process.env.UPDATE_EXPECTED) {
        mkdirSync(EXPECTED, { recursive: true });
        writeFileSync(join(EXPECTED, fileOf(name)), written);
      }
      assert.deepEqual(sorted, JSON.parse(readFileSync(join(EXPECTED, fileOf(name)), "utf8")));

      const totals = new Map(recorded(name, "session.usage.updated").map(({ sessionID, ...usage }) => [sessionID, usage]));
      for (const [session, list] of sessions) {
        const sum = (field) => list.reduce((all, event) => all + (event[field] ?? 0), 0);
        const usage = totals.get(session);
        assert.equal(sum("tokens_total"), usage ? totalOf(usage.tokens) : 0, session);
        assert.ok(Math.abs(sum("cost_reported") - (usage?.cost ?? 0)) < 1e-9, session);
        const last = list.findLast((event) => event.tokens_used_session !== undefined);
        assert.equal(last?.tokens_used_session ?? 0, sum("tokens_total"), "the running total says the same");
      }
      const ids = new Set(events.map((event) => event.id));
      assert.equal(ids.size, events.length, "no two events share an id");
    });
  }
});

describe("a model call", () => {
  it("has its tokens, times, model and way of paying", async (t) => {
    const { events } = await report(t, server, "2.6.7/reasoning");
    const [title, call] = ofType(events, "post_call");
    const [step] = recorded("2.6.7/reasoning", "session.step.ended");
    assert.deepEqual([call.tokens_input, call.tokens_output, call.tokens_reasoning, call.tokens_total], [945, 15, 8, 960]);
    assert.deepEqual([call.cost_reported, call.cost_source], [step.cost, "agent"]);
    assert.deepEqual([call.provider, call.provider_metadata.platform, call.billing_mode], ["openai", "openai", "metered"]);
    assert.deepEqual([call.effort, call.service_tier, call.stop_reason], ["high", "default", "stop"]);
    assert.equal(call.streaming.final_outcome, "completed");
    assert.ok(call.streaming.ttft_ms > 0 && call.latency_ms > call.streaming.ttft_ms);
    // The one for the title: another model, nothing OpenCode did not say.
    assert.equal(title.provider_metadata.query_source, "title");
    assert.notEqual(title.model, call.model);
    assert.deepEqual([title.latency_ms, title.streaming, title.content], [undefined, undefined, null]);
  });

  it("names the turn: the prompt that started the run", async (t) => {
    const { events } = await report(t, server, "2.6.7/archived");
    const prompts = recorded("2.6.7/archived", "session.inbox.enqueued").map(({ inboxID }) => inboxID);
    const turns = events.map((event) => [event.event_type, event.turn_id]);
    assert.deepEqual(turns, [
      ["session_start", undefined],
      ["pre_call", prompts[0]],
      ["post_call", prompts[0]],
      ["post_call", prompts[0]],
      ["session_end", undefined],
      ["session_start", undefined],
      ["pre_call", prompts[1]],
      ["post_call", prompts[1]],
      ["session_end", undefined],
    ]);
  });

  it("carries the system prompt of its own step, not of the next one", async (t) => {
    // Every hook shows another system prompt, so that a mix-up is seen.
    const recording = load("2.6.7/subagent");
    const shown = new Map();
    for (const { kind, name, data } of recording.records) {
      if (kind !== "hook" || name !== "session.context") continue;
      const { sessionID } = data.event;
      shown.set(sessionID, [...(shown.get(sessionID) ?? []), `prompt ${shown.size} ${shown.get(sessionID)?.length ?? 0}`]);
      data.event.system = [{ type: "text", text: shown.get(sessionID).at(-1), metadata: { kept: "planted-metadata" } }];
    }
    const { events } = await report(t, server, recording);
    const steps = bySession(events).map(([id, list]) => [id, ofType(list, "post_call").filter((e) => e.content).map(text).flat()]);
    assert.deepEqual(new Map(steps), shown);
    assert.equal(JSON.stringify(events).includes("planted-metadata"), false);
  });

  it("holds what the hook showed, what is new in the step, and the answer", async (t) => {
    const name = "2.6.7/read-file";
    const { events } = await report(t, server, name);
    const [first, second] = ofType(events, "post_call").filter((event) => event.content);
    const hook = load(name).records.find((r) => r.name === "session.context").data.event;
    assert.deepEqual(text(first), hook.system.map((part) => part.text));
    assert.deepEqual(first.content.messages, [{ role: "user", content: "Read the file notes.txt and tell me its second line, nothing else." }]);
    assert.deepEqual(first.content.tools.map(({ name: tool, input }) => [tool, input]), [["read", { path: "notes.txt" }]]);
    assert.deepEqual(first.content.response, []);
    assert.deepEqual([second.content.messages, second.content.tools], [[], []]);
    assert.deepEqual(second.content.response, [{ type: "text", text: "beta line two" }]);
  });

  it("without a cost says none, since zero means a plan or an unknown price", async (t) => {
    const recording = load("2.6.7/prompt");
    for (const { data } of recording.records) if (data.data?.cost) data.data.cost = 0;
    const { events } = await report(t, server, recording);
    for (const call of ofType(events, "post_call")) assert.deepEqual([call.cost_reported, call.cost_source], [undefined, undefined]);
  });

  it("has no first token on a version that reports none", async (t) => {
    const { events } = await report(t, server, "2.0.32/read-file");
    for (const call of ofType(events, "post_call")) assert.equal(call.streaming, undefined);
  });

  it("cut in the middle is aborted and has no tokens; cut in its tool it is complete", async (t) => {
    const cut = ofType((await report(t, server, "2.6.7/stop-in-answer")).events, "post_call").at(-1);
    assert.deepEqual([cut.streaming.final_outcome, cut.streaming.abort_reason, cut.tokens_total], ["aborted", "client_aborted", undefined]);
    assert.equal(cut.content.response[0].text, "start ");
    const whole = ofType((await report(t, server, "2.6.7/stop-in-tool")).events, "post_call").at(-1);
    assert.deepEqual([whole.streaming.final_outcome, whole.stop_reason, whole.tokens_total], ["completed", "tool_calls", 107]);
  });

  it("of a compaction is told apart, and counted once", async (t) => {
    const { events } = await report(t, server, "2.6.7/compaction-and-delete");
    const sources = ofType(events, "post_call").map((call) => call.provider_metadata.query_source);
    assert.deepEqual(sources, ["title", undefined, "compaction"]);
  });

  it("of a compaction made in the background is reported when it is made, and not again when it is used", async (t) => {
    const name = "2.6.7/background-compaction";
    const { events } = await report(t, server, name);
    const calls = ofType(events, "post_call").map((e) => [e.provider_metadata.query_source, e.tokens_total]);
    assert.deepEqual(calls, [["title", 107], [undefined, 45_107], ["compaction", 107], [undefined, 107]]);
    const prompts = recorded(name, "session.inbox.enqueued").map(({ inboxID }) => inboxID);
    assert.equal(ofType(events, "post_call")[2].turn_id, prompts[0], "the turn it was made in");
  });
});

describe("the tokens OpenCode does not announce", () => {
  const session = "ses_1";
  const settings = { capturePrompts: false, billingMode: "" };
  const usage = (input, cost = 0) => ({ cost, tokens: { input, output: 0, reasoning: 0, cache: { read: 0, write: 0 } } });
  let events = 0;
  const seen = (run, type, data = {}) =>
    take(run, { id: `evt_${(events += 1)}`, type, created: 1000 + events, data: { sessionID: session, ...data } }, { settings, parentTurn: null });
  const begun = () => newRun(session, { ...usage(100), model: { id: "m", providerID: "p" } }, "/f");
  const tokens = (reports) =>
    reports.filter(({ type }) => type === "post_call").map(({ fields }) => [fields.tokens_total, fields.provider_metadata.query_source]);

  it("start from what the session had, and a total that went down is a new base", () => {
    const run = begun();
    assert.deepEqual(seen(run, "session.usage.updated", usage(100)), []);
    assert.deepEqual(tokens(seen(run, "session.usage.updated", usage(130))), [[30, undefined]]);
    assert.deepEqual(seen(run, "session.usage.updated", usage(50)), []);
    assert.deepEqual(tokens(seen(run, "session.usage.updated", usage(60))), [[10, undefined]]);
  });

  it("wait for the end of a compaction, whose own are taken off first", () => {
    const run = begun();
    seen(run, "session.compaction.started");
    assert.deepEqual(seen(run, "session.usage.updated", usage(150)), []);
    assert.deepEqual(tokens(seen(run, "session.compaction.ended", usage(40))), [[40, "compaction"], [10, undefined]]);
    seen(run, "session.compaction.started");
    seen(run, "session.usage.updated", usage(160));
    assert.deepEqual(tokens(seen(run, "session.compaction.failed")), [[10, undefined]], "a failed one without tokens");
  });

  it("of a compaction made in the background are counted once", () => {
    const run = begun();
    takeHook(run, "compaction", { model: { id: "c", providerID: "p" }, system: null, at: 1000 });
    const ahead = seen(run, "session.usage.updated", usage(500, 4));
    assert.deepEqual(tokens(ahead), [[400, "compaction"]]);
    assert.deepEqual([ahead[0].fields.model, ahead[0].fields.cost_reported], ["c", 4]);
    seen(run, "session.compaction.started");
    assert.deepEqual(tokens(seen(run, "session.compaction.ended", usage(400, 4))), []);
    assert.deepEqual(tokens(seen(run, "session.usage.updated", usage(550, 5))), [[50, undefined]]);
    assert.equal(run.totals.input, 550);
  });

  it("of a compaction made partly in the background are counted once", () => {
    const run = begun();
    assert.deepEqual(tokens(seen(run, "session.usage.updated", usage(400))), [[300, undefined]]);
    seen(run, "session.compaction.started");
    seen(run, "session.usage.updated", usage(500));
    assert.deepEqual(tokens(seen(run, "session.compaction.ended", usage(400))), [[100, "compaction"]]);
  });

  it("are not called a compaction's when the compaction is over", () => {
    const run = begun();
    for (const [type, data] of [["ended", usage(40)], ["failed", {}]]) {
      takeHook(run, "compaction", { model: { id: "c", providerID: "p" }, system: null, at: 1000 });
      seen(run, "session.compaction.started");
      seen(run, `session.compaction.${type}`, data);
      const { input } = run.totals;
      assert.deepEqual(tokens(seen(run, "session.usage.updated", usage(input + 60))), [[60, undefined]], type);
    }
  });

  it("are not named after a call that must have failed long ago", () => {
    for (const [late, source] of [[0, "title"], [1, undefined]]) {
      const run = begun();
      takeHook(run, "title", { model: { id: "t", providerID: "p" }, system: null, at: 1000 });
      const event = { id: "evt_late", type: "session.usage.updated", created: 1000 + ASIDE_LIMIT_MS + late, data: usage(130) };
      const [{ fields }] = take(run, event, { settings, parentTurn: null });
      assert.deepEqual([fields.tokens_total, fields.model, fields.provider_metadata.query_source], [30, source ? "t" : "m", source]);
    }
  });

  it("keep a session for the next instance only while their call may still run", () => {
    const run = begun();
    seen(run, "session.execution.succeeded");
    takeHook(run, "title", { model: { id: "t", providerID: "p" }, system: null, at: 1000 });
    assert.equal(handOver(run, { capture: true, at: 1000 + ASIDE_LIMIT_MS }).aside.source, "title");
    assert.equal(handOver(run, { capture: true, at: 1000 + ASIDE_LIMIT_MS + 1 }), null);
  });

  it("keep a session for the next instance also when its run began before the plugin saw it", () => {
    const run = begun();
    assert.equal(handOver(run, { capture: true, at: 1000 }), null);
    takeHook(run, "context", { model: { id: "m", providerID: "p" }, system: null, at: 1000 });
    assert.equal(handOver(run, { capture: true, at: 1000 }).id, session);
  });

  it("hold what a step or a compaction used that the plugin did not see begin", () => {
    const run = begun();
    assert.deepEqual(seen(run, "session.step.ended", { assistantMessageID: "msg_x", ...usage(20) }), []);
    assert.deepEqual(tokens(seen(run, "session.usage.updated", usage(120))), [[20, undefined]]);
    assert.deepEqual(tokens(seen(run, "session.compaction.ended", usage(20))), []);
    assert.deepEqual(seen(run, "session.usage.updated", usage(120)), []);
  });

  it("are not known when OpenCode did not say what the session had", () => {
    const run = newRun(session, null, "/f");
    assert.deepEqual(seen(run, "session.usage.updated", usage(500)), []);
    assert.deepEqual(tokens(seen(run, "session.usage.updated", usage(507))), [[7, undefined]]);
  });

  it("of a failed step are on its error, the cache among the input", () => {
    const run = begun();
    seen(run, "session.step.started", { assistantMessageID: "msg_1", model: { id: "m", providerID: "p" }, started: 1000 });
    const data = { assistantMessageID: "msg_1", error: { type: "provider.internal", message: "no" }, cost: 0.5 };
    data.tokens = { input: 5, output: 2, reasoning: 3, cache: { read: 10, write: 1 } };
    const [{ type, fields }] = seen(run, "session.step.failed", data);
    assert.equal(type, "llm_error");
    assert.deepEqual([fields.error.partial_tokens_input, fields.error.partial_tokens_output], [16, 5]);
    assert.deepEqual([fields.cost_reported, fields.tokens_used_session, fields.terminal], [0.5, 121, true]);
    assert.deepEqual(seen(run, "session.execution.failed", { error: data.error }), [], "one failure, one error");
  });
});

describe("an error", () => {
  it("of a run that never reached a step is reported once, and so is one of a step", async (t) => {
    for (const [name, type, code] of [
      ["2.6.7/no-route", "not_found", "provider.no-route"],
      ["2.6.7/auth-error", "authentication", "provider.auth"],
    ]) {
      const errors = ofType((await report(t, server, name)).events, "llm_error");
      assert.deepEqual(errors.map((e) => [e.terminal, e.error.error_type, e.error.provider_error_code]), [[true, type, code]], name);
    }
  });

  it("that OpenCode tries again is not terminal, and counts the attempts that failed", async (t) => {
    const { events } = await report(t, server, "2.6.7/retry");
    const [error] = ofType(events, "llm_error");
    assert.deepEqual([error.terminal, error.retry_attempt, error.error.http_status, error.error.is_retryable], [false, 1, 500, true]);
    const answer = ofType(events, "post_call").at(-1);
    assert.equal(answer.content.messages.length, 1, "the second attempt has the prompt too");
  });

  it("never holds the response's body", async (t) => {
    const { events } = await report(t, server, "2.6.7/auth-error");
    assert.equal(JSON.stringify(events).includes("invalid_request_error"), false);
  });

  it("has a type for every type OpenCode has", () => {
    // sessionErrorType() of OpenCode 2.6.7.
    const types = {
      "provider.rate-limit": "rate_limit",
      "provider.quota": "quota_exceeded",
      "provider.invalid-request": "invalid_request",
      "provider.auth": "authentication",
      "provider.content-filter": "content_filter",
      "provider.internal": "api_error",
      "provider.unknown": "other",
      "provider.invalid-output": "other",
      "provider.timeout": "timeout",
      "provider.transport": "other",
      "provider.unsupported-operation": "other",
      "provider.no-route": "not_found",
      "output-limit": "other",
      "compaction.failed": "other",
      unknown: "other",
    };
    for (const [type, wanted] of Object.entries(types)) assert.equal(errorTypeOf({ type }), wanted, type);
    assert.equal(errorTypeOf({ type: "provider.internal", status: 529 }), "overloaded");
    assert.equal(errorTypeOf({ type: "provider.unknown", status: 503 }), "api_error");
    assert.equal(errorTypeOf({ type: "provider.invalid-request", status: 413 }), "request_too_large");
    assert.equal(errorTypeOf({ type: "provider.invalid-request", message: "prompt is too long: 210000 tokens" }), "context_overflow");
    assert.equal(errorTypeOf({}), "other");
  });
});

describe("a tool call", () => {
  it("has its name, id, time, input and output", async (t) => {
    const name = "2.6.7/read-file";
    const [tool] = ofType((await report(t, server, name)).events, "tool_call");
    const at = (type) => load(name).records.find((r) => r.name === type).data.created;
    assert.deepEqual([tool.tool_name, tool.tool_use_id], ["read", "toolu_01E1vATVZ1qFQwU8iTnxs3pi"]);
    assert.equal(tool.duration_ms, at("session.tool.success") - at("session.tool.called"));
    assert.deepEqual(JSON.parse(tool.tool_input), { file_path: "notes.txt" });
    assert.match(tool.content.response[0].content, /beta line two/);
  });

  it("does not count the time a question waited for its answer", async (t) => {
    const name = "2.6.7/permission-asked-rejected";
    const [tool] = ofType((await report(t, server, name)).events, "tool_call");
    const at = (type) => load(name).records.find((r) => r.name === type).data.created;
    const waited = at("permission.replied") - at("permission.asked");
    assert.ok(waited > 0);
    assert.equal(tool.duration_ms, at("session.tool.failed") - at("session.tool.called") - waited);
  });

  it("that failed says so, and whether it was stopped", async (t) => {
    const [refused] = ofType((await report(t, server, "2.6.7/mcp-refused")).events, "mcp_tool_call");
    assert.deepEqual([refused.error.message, refused.error.interrupted], ["Flightdeck: refused for the recording", false]);
    const [stopped] = ofType((await report(t, server, "2.6.7/stop-in-tool")).events, "tool_call");
    assert.equal(stopped.error.interrupted, true);
  });

  it("that starts a sub-agent is marked", async (t) => {
    const calls = ofType((await report(t, server, "2.6.7/subagent")).events, "tool_call");
    assert.deepEqual(calls.map((e) => [e.tool_name, e.is_subagent_call]), [["subagent", true]]);
  });
});

describe("a switch of the model", () => {
  it("is a signal, and the next call is the new model's", async (t) => {
    const { events } = await report(t, server, "2.6.7/switch-model");
    const [signal] = ofType(events, "session_signal");
    assert.deepEqual([signal.signal, signal.signal_data, signal.model], ["model_switched", { from_model: "tiny", to_model: "small" }, "small"]);
    assert.deepEqual(ofType(events, "post_call").map((e) => e.model), ["tiny", "tiny", "small"]);
  });
});

describe("how a call is paid", () => {
  it("is what connect saved, else what the provider and the login say", () => {
    assert.equal(billingMode("ollama", {}, "metered"), "metered");
    assert.equal(billingMode("ollama", {}, ""), "local");
    assert.equal(billingMode("ollama", {}, "nonsense"), "local", "ingestion would refuse the event");
    assert.equal(billingMode("github-copilot", {}, ""), "subscription");
    assert.equal(billingMode("openai", { openai: true }, ""), "subscription");
    assert.equal(billingMode("openai", { openai: false, anthropic: true }, ""), "metered");
    assert.equal(billingMode("openrouter", { openrouter: true }, ""), "metered");
  });

  it("is asked of OpenCode once per provider", async (t) => {
    const recording = load("2.6.7/subagent");
    for (const { name, data } of recording.records) {
      if (name === "integration.connection.active") data.result = { type: "credential", id: "x", label: "x", method: "oauth" };
    }
    const { events, replay } = await report(t, server, recording);
    const modes = new Set(ofType(events, "post_call").map((e) => e.billing_mode));
    assert.deepEqual([...modes], ["subscription"]);
    const asked = replay.calls.filter(({ name }) => name === "integration.connection.active");
    assert.equal(asked.length, 2, "one for each of the two sessions");
  });
});

describe("a prompt with files", () => {
  it("names them, and holds nothing of them", () => {
    const file = { name: "plan.png", mime: "image/png", uri: "media:abc", data: "AAAA", source: { type: "uri", uri: "file:///x" } };
    assert.deepEqual(messageOf({ text: "look", files: [file] }), {
      role: "user",
      content: [
        { type: "text", text: "look" },
        { type: "file", name: "plan.png", mime: "image/png" },
      ],
    });
  });
});
