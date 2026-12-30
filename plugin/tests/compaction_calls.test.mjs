// The model call Claude Code makes to compact a conversation
// (ARCHITECTURE.md, Plugin > Per-turn flush): read from its record of the
// calls it makes for itself, sent once on the session that was compacted.
// The real hook script runs against a capture server that can fail chosen
// requests. hook_contract_recorded.test.mjs has the recorded sessions.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { appendFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { withCompactionCalls } from "../hooks/scripts/claude_code/compaction_calls.mjs";
import { postCallEventId } from "../hooks/scripts/claude_code/post_call.mjs";
import { assertIngestionContract, hookEnv, pollUntil, privateTmp, runScript, startFaultyServer } from "./contract_harness.mjs";

const MODEL = "claude-haiku-5-5";
const USAGE = { input_tokens: 1764, cache_creation_input_tokens: 9, cache_read_input_tokens: 18599, output_tokens: 590 };
const iso = (ms) => new Date(ms).toISOString();
/** A time that reads as earlier than what a test dates later, also when the machine's clock is set back by a second or two in between. */
const earlier = () => Date.now() - 5000;
const lines = (records) => records.map((r) => `${JSON.stringify(r)}\n`).join("");

/** The three records Claude Code writes for one call of its own. */
function ownCall({ at = Date.now(), agentId, runs, source = "compact", usage = USAGE, uuid = randomUUID() } = {}) {
  const [sent, instruction] = [randomUUID(), randomUUID()];
  const conversation = { ...(agentId ? { agentId } : {}), first: randomUUID(), last: randomUUID(), count: 14 };
  const instructionRun = { agentId: "model-calls", first: randomUUID(), last: randomUUID(), count: 1 };
  const record = (type, fields) => ({ type, isSidechain: true, agentId: "model-calls", ...fields });
  return [
    record("attachment", {
      uuid: sent,
      parentUuid: null,
      timestamp: iso(at - 3000),
      attachment: {
        type: "model_call",
        source,
        sent: {
          model: MODEL,
          output_config: { effort: "medium" },
          from: { runs: runs ? [...runs, instructionRun] : [conversation, instructionRun] },
        },
      },
    }),
    record("user", { uuid: instruction, parentUuid: sent, timestamp: iso(at - 3000), message: { content: "Summarise." } }),
    record("attachment", {
      uuid,
      parentUuid: instruction,
      timestamp: iso(at),
      attachment: {
        type: "model_call",
        source,
        came: { requestId: `req_${uuid.slice(0, 8)}`, isAborted: !usage, isAnswered: Boolean(usage), ...(usage ? { stop_reason: "end_turn", usage } : {}) },
      },
    }),
  ];
}

const turn = (id, at) => [
  { type: "user", timestamp: iso(at - 500), message: { role: "user", content: "go on" } },
  {
    type: "assistant",
    timestamp: iso(at),
    message: { id, model: MODEL, role: "assistant", content: [{ type: "text", text: id }], stop_reason: "end_turn", usage: { input_tokens: 10, output_tokens: 5 } },
  },
];

/** A conversation on disk: ``transcript``, a sub-agent's, and the calls Claude Code made for itself. */
function conversation() {
  const native = randomUUID();
  const dir = mkdtempSync(join(privateTmp, "conv-"));
  const subagents = join(dir, native, "subagents");
  const ownCalls = join(subagents, "model-calls", "calls.jsonl.record");
  mkdirSync(join(subagents, "model-calls"), { recursive: true });
  const transcript = join(dir, `${native}.jsonl`);
  writeFileSync(transcript, "");
  return { native, dir, transcript, ownCalls, subagentTranscript: (id) => join(subagents, `agent-${id}.jsonl`) };
}

describe("withCompactionCalls", () => {
  const ids = (turns) => turns.map((t) => t.messageId);

  it("puts each call before the first turn that started after it", () => {
    const { transcript, ownCalls } = conversation();
    const at = Date.now();
    const [first, second] = [ownCall({ at: at + 10 }), ownCall({ at: at + 30 })];
    writeFileSync(ownCalls, lines([...first, ...second]));
    const turns = [at, at + 20].map((ms, i) => ({ messageId: `t${i}`, firstTimestamp: iso(ms), lastTimestamp: iso(ms) }));
    assert.deepEqual(ids(withCompactionCalls(turns, transcript)), ["t0", first[2].uuid, "t1", second[2].uuid]);
    assert.deepEqual(ids(turns), ["t0", "t1"], "the turns it was given are untouched");
  });

  it("gives a call to the conversation it compacted", () => {
    const { transcript, ownCalls, subagentTranscript } = conversation();
    const main = ownCall();
    const child = ownCall({ agentId: "a1" });
    // A fork is compacted together with the history it copied.
    const fork = ownCall({ runs: [{ first: "x", last: "y", count: 3 }, { agentId: "f1", first: "x", last: "y", count: 2 }] });
    writeFileSync(ownCalls, lines([...main, ...child, ...fork]));
    assert.deepEqual(ids(withCompactionCalls([], transcript)), [main[2].uuid]);
    assert.deepEqual(ids(withCompactionCalls([], subagentTranscript("a1"))), [child[2].uuid]);
    assert.deepEqual(ids(withCompactionCalls([], subagentTranscript("f1"))), [fork[2].uuid]);
    assert.deepEqual(withCompactionCalls([], subagentTranscript("other")), []);
  });

  it("leaves out what is no finished compaction of a known conversation", () => {
    const { transcript, ownCalls } = conversation();
    const interrupted = ownCall({ usage: null });
    const otherKind = ownCall({ source: "something_new" });
    const noRequest = ownCall().slice(1);
    const noOwner = ownCall({ runs: [] });
    const good = ownCall();
    const unfinished = JSON.stringify(ownCall()[2]).slice(0, 80);
    writeFileSync(ownCalls, lines([...interrupted, ...otherKind, ...noRequest, ...noOwner, ...good]) + unfinished);
    assert.deepEqual(ids(withCompactionCalls([], transcript)), [good[2].uuid]);
  });

  it("takes the prompt from the call's instruction, none when that names none", () => {
    const { transcript, ownCalls } = conversation();
    const [named, unnamed] = [ownCall(), ownCall({ at: Date.now() + 10 })];
    named[1].promptId = "prompt-1";
    writeFileSync(ownCalls, lines([...named, ...unnamed]));
    assert.deepEqual(
      withCompactionCalls([], transcript).map((call) => call.userTurn.promptId ?? null),
      ["prompt-1", null],
    );
  });

  it("changes nothing when Claude Code records no calls of its own", () => {
    const { transcript, ownCalls } = conversation();
    rmSync(ownCalls, { force: true });
    assert.deepEqual(withCompactionCalls([{ messageId: "t" }], transcript), [{ messageId: "t" }]);
    assert.deepEqual(withCompactionCalls([], undefined), []);
  });
});

describe("a compaction's call through the hooks", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  function session() {
    const conv = conversation();
    const from = capture.accepted().length;
    const env = hookEnv(
      {},
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        FLIGHTDECK_BILLING_MODE: "subscription",
        CLAUDE_PLUGIN_DATA: join(conv.dir, "plugin-data"),
      },
    );
    const hook = async (name, extra = {}) => {
      const event = { hook_event_name: name, session_id: conv.native, transcript_path: conv.transcript, cwd: conv.dir, ...extra };
      const result = await runScript(JSON.stringify(event), env);
      assert.equal(result.code, 0, result.stderr);
    };
    const mine = (b) => b.context?.claude_code_session_id === conv.native;
    const sent = () => capture.accepted().slice(from).filter(mine);
    const calls = () => sent().filter((b) => b.event_type === "post_call");
    return { ...conv, hook, mine, sent, calls };
  }

  it("is sent by PostCompact, before its signal, and by no later hook", async () => {
    const s = session();
    await s.hook("SessionStart", { source: "startup" });
    const call = ownCall({ at: earlier() });
    writeFileSync(s.ownCalls, lines(call));
    await s.hook("PostCompact", { trigger: "manual", compact_summary: "The summary." });
    await s.hook("Stop");
    await s.hook("PostCompact", { trigger: "manual" });

    const [post, ...more] = s.calls();
    assert.deepEqual(more, []);
    assertIngestionContract(post);
    assert.equal(post.id, postCallEventId(call[2].uuid));
    assert.equal(post.timestamp, call[2].timestamp);
    assert.equal(post.latency_ms, 3000);
    assert.equal(post.model, MODEL);
    assert.equal(post.model_requested, MODEL);
    assert.equal(post.model_served, undefined, "the record does not name the model that answered");
    assert.equal(post.effort, "medium");
    assert.equal(post.stop_reason, "end_turn");
    assert.equal(post.provider_metadata.query_source, "compact");
    assert.equal(post.provider_metadata.request_id, call[2].attachment.came.requestId);
    assert.deepEqual(
      [post.tokens_input, post.tokens_cache_read, post.tokens_cache_creation, post.tokens_output, post.tokens_total],
      [20372, 18599, 9, 590, 20962],
    );
    assert.equal(post.tokens_used_session, 20962);
    // Capture is on by default; the summary is on the signal.
    assert.equal(post.has_content, false);
    assert.equal(post.content, null);
    const sent = s.sent();
    const signal = sent.findIndex((b) => b.signal === "context_compacted");
    assert.ok(sent.indexOf(post) < signal);
    assert.equal(sent[signal].content.response.compact_summary, "The summary.");
    assert.ok(Date.parse(sent[signal].timestamp) >= Date.parse(post.timestamp));
  });

  it("goes out with a later hook when its POST fails, and the signal goes out all the same", async () => {
    const s = session();
    await s.hook("SessionStart", { source: "startup" });
    writeFileSync(s.ownCalls, lines(ownCall()));
    capture.fail((b) => s.mine(b) && b.event_type === "post_call");
    await s.hook("PostCompact", { trigger: "auto" });
    assert.equal(s.calls().length, 0);
    assert.equal(s.sent().filter((b) => b.signal === "context_compacted").length, 1);
    await s.hook("Stop");
    assert.equal(s.calls().length, 1);
  });

  it("goes out with the SessionEnd worker when no other hook ran", async () => {
    const s = session();
    await s.hook("SessionStart", { source: "startup" });
    writeFileSync(s.ownCalls, lines(ownCall()));
    await s.hook("SessionEnd", { reason: "other" });
    await pollUntil(() => s.sent().some((b) => b.event_type === "session_end"), "session_end");
    assert.equal(s.calls().length, 1);
  });

  it("is not sent again by a resumed session, with or without its markers", async () => {
    const s = session();
    await s.hook("SessionStart", { source: "startup" });
    const first = ownCall();
    writeFileSync(s.ownCalls, lines(first));
    await s.hook("PostCompact", { trigger: "manual" });
    await s.hook("SessionEnd", { reason: "other" });
    await pollUntil(() => s.sent().some((b) => b.event_type === "session_end"), "session_end");
    // A reboot clears the state directory when it is under TMPDIR.
    rmSync(join(s.dir, "plugin-data"), { recursive: true, force: true });
    await s.hook("SessionStart", { source: "resume" });
    const second = ownCall();
    appendFileSync(s.ownCalls, lines(second));
    await s.hook("PostCompact", { trigger: "manual" });

    const calls = s.calls();
    assert.deepEqual(calls.map((c) => c.id), [first, second].map((c) => postCallEventId(c[2].uuid)));
    assert.notEqual(calls[0].session_id, calls[1].session_id, "each on the session it ran in");
  });

  it("counts in the running total of the turn after it, whose model it does not change", async () => {
    const s = session();
    await s.hook("SessionStart", { source: "startup" });
    const at = Date.now();
    appendFileSync(s.transcript, lines([...turn("msg_before", at), ...turn("msg_after", at + 2000)]));
    writeFileSync(s.ownCalls, lines(ownCall({ at: at + 1000 })));
    await s.hook("Stop");
    const calls = s.calls();
    assert.deepEqual(calls.map((c) => c.provider_metadata.query_source), [undefined, "compact", undefined]);
    assert.deepEqual(calls.map((c) => c.tokens_used_session), [15, 15 + 20962, 30 + 20962]);
  });

  /** A session with a running sub-agent whose conversation was just compacted. */
  async function compactedSubagent() {
    const s = session();
    const subagent = { agent_id: "a1", agent_type: "general-purpose" };
    await s.hook("SessionStart", { source: "startup" });
    writeFileSync(s.subagentTranscript("a1"), "");
    writeFileSync(s.subagentTranscript("a1").replace(".jsonl", ".meta.json"), JSON.stringify({ agentType: "general-purpose" }));
    await s.hook("SubagentStart", subagent);
    const call = ownCall({ agentId: "a1", at: earlier() });
    writeFileSync(s.ownCalls, lines(call));
    const started = s.sent().filter((b) => b.event_type === "session_start");
    const child = started.find((b) => b.parent_session_id);
    return { ...s, subagent, call, child: child.session_id, parent: child.parent_session_id };
  }

  /** The call was sent once, on the child session. */
  function assertSentOnChild(s) {
    assert.deepEqual(
      s.calls().map((b) => [b.id, b.session_id, b.parent_session_id]),
      [[postCallEventId(s.call[2].uuid), s.child, s.parent]],
    );
  }

  /** The child's own PostCompact, whose POST of the call fails. */
  async function failChildPostCompact(s) {
    capture.fail((b) => s.mine(b) && b.event_type === "post_call");
    await s.hook("PostCompact", { trigger: "auto", ...s.subagent });
    assert.equal(s.calls().length, 0);
  }

  it("of a sub-agent is sent on the child session", async () => {
    const s = await compactedSubagent();
    // The parent's own hook does not take it.
    await s.hook("Stop");
    assert.equal(s.calls().length, 0);
    await s.hook("PostCompact", { trigger: "auto", ...s.subagent });
    assertSentOnChild(s);
  });

  it("of a sub-agent goes out with SubagentStop when its POST failed, before the child's end", async () => {
    const s = await compactedSubagent();
    await failChildPostCompact(s);
    appendFileSync(s.subagentTranscript("a1"), lines(turn("msg_child", Date.now() + 1000)));
    await s.hook("SubagentStop", s.subagent);
    const child = s.sent().filter((b) => b.session_id === s.child && ["post_call", "session_end"].includes(b.event_type));
    assert.deepEqual(
      child.map((b) => b.id),
      [postCallEventId(s.call[2].uuid), postCallEventId("msg_child"), child.at(-1).id],
    );
    assert.equal(child.at(-1).event_type, "session_end");
    assert.deepEqual(child.slice(0, 2).map((b) => b.tokens_used_session), [20962, 20962 + 15]);
    assert.equal(s.calls().length, 2, "neither call is on another session");
  });

  it("of a sub-agent goes out with the SessionEnd worker when its POST failed and it never stopped", async () => {
    const s = await compactedSubagent();
    await failChildPostCompact(s);
    await s.hook("SessionEnd", { reason: "other" });
    // After the parent's own session_end.
    await pollUntil(() => s.calls().length > 0, "the call");
    assertSentOnChild(s);
  });
});
