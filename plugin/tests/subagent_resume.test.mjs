// Delivery of Claude Code transcript turns and the resume of subagents
// across coordinator sessions (ARCHITECTURE.md, Plugin > Subagent hooks).
// The real hook script runs against a capture server that can fail, slow
// down or hold chosen requests:
//
//   * a turn whose POST fails is sent again by the next hook, and a turn
//     ingestion refuses as invalid is not retried (a proxy's 400 and a
//     clock-skew refusal of a recent turn are retried);
//   * a turn is sent only under the Flightdeck session that was current
//     when it ran: after the plugin's markers are lost, and by a
//     SessionEnd worker still running when a resume minted a later one;
//   * a subagent resumed (SendMessage) or woken (task notification)
//     re-attaches its child with one session_start per execution, which
//     carries the message that resumed it and follows the previous
//     execution's end; a late hook of an ended execution never starts the
//     child again;
//   * a child session_end that failed is sent by a later hook, after the
//     child's turns;
//   * a subagent that hands its report back ends after its last call, or
//     stays open when it was resumed meanwhile, and a stop for a subagent
//     that never existed sends nothing;
//   * a subagent that was interrupted, which gets no SubagentStop, is ended
//     by the parent's Interrupt, Stop or SessionEnd: once, when two of them
//     find it at the same moment and when one is killed at any step;
//   * a subagent whose SubagentStop was killed is ended by a later hook.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  rmSync,
  statSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:http";
import { join } from "node:path";
import { promisify } from "node:util";

import { INGESTION_MAX_PAST_MS, postCallEventId, refusedForGood } from "../hooks/scripts/claude_code/post_call.mjs";
import {
  RESUME_PROMPT_WAIT_MS,
  SUBAGENT_FINAL_TURN_WAIT_MS,
  _subagentChildSessionId,
  subagentEndEventId,
  subagentResumedAfterFinalTurn,
  subagentResumeMessage,
  waitForFinalTurn,
  waitForResumePrompt,
} from "../hooks/scripts/claude_code/subagent.mjs";
import { SESSION_END_WORKER_FLAG } from "../hooks/scripts/claude_code/session_end.mjs";
import { markerKeyFor } from "../hooks/scripts/core/state.mjs";
import {
  assertIngestionContract,
  hookEnv,
  killedOnceMade,
  pollUntil,
  privateTmp,
  runScript,
  signalledAt,
  stands,
  startFaultyServer,
} from "./contract_harness.mjs";

const now = () => new Date().toISOString();
/** The time ``seconds`` from now. */
const at = (seconds) => new Date(Date.now() + seconds * 1000).toISOString();
// How far ahead a new call is dated where its time is compared with the
// session's start: the machine's clock can be set back by a second or two
// between the two.
const SOON = 5;

function userRecord(content, at = now()) {
  return { type: "user", timestamp: at, message: { role: "user", content } };
}

function assistantRecord(id, at = now()) {
  return {
    type: "assistant",
    timestamp: at,
    version: "2.1.316",
    message: {
      id,
      model: "claude-sonnet-4-5",
      role: "assistant",
      content: [{ type: "text", text: `turn ${id}` }],
      usage: { input_tokens: 10, output_tokens: 5 },
    },
  };
}

function append(path, records) {
  appendFileSync(path, records.map((r) => `${JSON.stringify(r)}\n`).join(""));
}

/**
 * A Claude Code conversation on disk: the parent transcript and one
 * subagent's transcript and meta file, where Claude Code keeps them.
 */
function conversation(agentType = "general-purpose") {
  const native = randomUUID();
  const dir = mkdtempSync(join(privateTmp, "conv-"));
  const parent = join(dir, `${native}.jsonl`);
  const agent = `a${randomUUID().replace(/-/g, "").slice(0, 16)}`;
  const subagents = join(dir, native, "subagents");
  mkdirSync(subagents, { recursive: true });
  const sub = join(subagents, `agent-${agent}.jsonl`);
  writeFileSync(join(subagents, `agent-${agent}.meta.json`), JSON.stringify({ agentType, toolUseId: "toolu_spawn" }));
  append(parent, [userRecord("coordinate the work")]);
  writeFileSync(sub, "");
  return { native, dir, parent, agent, agentType, sub, subagents };
}

const msgId = () => `msg_${randomUUID().replace(/-/g, "")}`;

// The prefix Claude Code puts on the message a SendMessage resumes a subagent with.
const RESUME_PREFIX = "The coordinator sent a message while you were working:\n";

/** The user record a SendMessage resume writes: a meta record naming its origin. */
function resumeRecord(text) {
  return {
    type: "user",
    timestamp: now(),
    isMeta: true,
    origin: { kind: "coordinator" },
    message: { role: "user", content: `${RESUME_PREFIX}${text}` },
  };
}

// The start of the notice Claude Code writes when a background task wakes a subagent.
const WAKE_NOTICE = "[SYSTEM NOTIFICATION - NOT USER INPUT]\nThis is an automated background-task event, NOT a message from the user.";

/**
 * The record a finished background task wakes a subagent with, as Claude
 * Code writes it: a meta user record naming a task notification as its
 * origin, whose text is Claude Code's notice of the task.
 */
function wakeRecord() {
  return {
    type: "user",
    timestamp: now(),
    isMeta: true,
    origin: { kind: "task-notification", producer: "session-task" },
    message: {
      role: "user",
      content: `${WAKE_NOTICE}\n\n<task-notification>\n<task-id>b0wake</task-id>\n<status>completed</status>\n</task-notification>`,
    },
  };
}

const REPORT = "4 files";

/** The request and the outcome ``uuid`` Claude Code records for the call that compacted the main conversation. */
function compactionRecords(uuid, at) {
  const call = { type: "attachment", agentId: "model-calls", timestamp: at };
  const sent = { model: "claude-sonnet-4-5", from: { runs: [{ first: "a", last: "b", count: 2 }] } };
  const came = { requestId: "req_c", stop_reason: "end_turn", usage: { input_tokens: 10, output_tokens: 5 } };
  return [
    { ...call, uuid: `${uuid}-sent`, parentUuid: null, attachment: { type: "model_call", source: "compact", sent } },
    { ...call, uuid, parentUuid: `${uuid}-sent`, attachment: { type: "model_call", source: "compact", came } },
  ];
}

/** A SubagentHandback call reporting ``report``, and its result. */
function handbackRecords(id, report = REPORT) {
  const call = assistantRecord(id);
  call.message.content = [{ type: "tool_use", id: `toolu_${id}`, name: "SubagentHandback", input: { message: report } }];
  return [call, userRecord([{ type: "tool_result", tool_use_id: `toolu_${id}`, content: "Report delivered." }])];
}

/** A task notification delivered to a running subagent. */
const queuedNotification = () => ({ type: "attachment", timestamp: now(), attachment: { type: "queued_command", prompt: WAKE_NOTICE } });

function rootHook(conv, name, extra = {}) {
  return { hook_event_name: name, session_id: conv.native, transcript_path: conv.parent, cwd: conv.dir, ...extra };
}

function agentHook(conv, name, extra = {}) {
  return rootHook(conv, name, { agent_id: conv.agent, agent_type: conv.agentType, ...extra });
}

const toolUse = (id = `toolu_${randomUUID().slice(0, 8)}`) => ({
  tool_name: "Bash",
  tool_use_id: id,
  tool_input: { command: "echo ok" },
  tool_response: "ok",
  duration_ms: 12,
});

/** The hook environment of one machine state: its plugin data and temp directories. */
function machine(port, root = mkdtempSync(join(privateTmp, "machine-"))) {
  const tmp = join(root, "tmp");
  mkdirSync(tmp, { recursive: true });
  return {
    stateDir: join(root, "plugin-data", "state"),
    env: hookEnv(
      {},
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        // Settles the billing mode without running `claude auth status`.
        FLIGHTDECK_BILLING_MODE: "subscription",
        // The SessionEnd hook waits for its worker, so the worker's
        // events are in before the hook returns.
        FLIGHTDECK_SESSION_END_GRACE_MS: "10000",
        CLAUDE_PLUGIN_DATA: join(root, "plugin-data"),
        TMPDIR: tmp,
        TEMP: tmp,
        TMP: tmp,
      },
    ),
  };
}

async function run(event, env) {
  const result = await runScript(JSON.stringify(event), env);
  assert.equal(result.code, 0, `${event.hook_event_name}: ${result.stderr}`);
  return result;
}

const ofConversation = (bodies, conv) => bodies.filter((b) => b.context?.claude_code_session_id === conv.native);
const rootStarts = (bodies) => bodies.filter((b) => b.event_type === "session_start" && b.parent_session_id == null);
const callsOf = (bodies, id) => bodies.filter((b) => b.event_type === "post_call" && b.id === postCallEventId(id));
const ofSession = (bodies, sid, type) => bodies.filter((b) => b.session_id === sid && (!type || b.event_type === type));

describe("a subagent across two coordinator sessions, a failed POST and two resumes", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  for (const variant of ["persistent", "reboot"]) {
    it(`reports every turn once, under the child of the session it ran in (${variant})`, async () => {
      const conv = conversation();
      let box = machine(capture.port);
      const [m1, m2, m3, m4] = [msgId(), msgId(), msgId(), msgId()];
      const mine = () => ofConversation(capture.accepted(), conv);
      const tried = () => ofConversation(capture.attempts(), conv);

      // Coordinator invocation S1: the subagent spawns, makes two calls
      // (the second one's POST fails once) and stops; its session_end
      // fails once too.
      await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
      const [s1] = rootStarts(mine()).map((b) => b.session_id);
      assert.ok(s1, "S1 started");
      const c1 = _subagentChildSessionId(s1, conv.agent);
      append(conv.sub, [userRecord("count the files")]);
      await run(agentHook(conv, "SubagentStart"), box.env);
      append(conv.sub, [assistantRecord(m1), userRecord([{ type: "tool_result", content: "4" }]), assistantRecord(m2)]);
      capture.fail((b) => b.event_type === "post_call" && b.id === postCallEventId(m2));
      await run(agentHook(conv, "PostToolUse", toolUse()), box.env);
      assert.equal(callsOf(mine(), m1).length, 1, "m1 sent");
      assert.equal(callsOf(mine(), m2).length, 0, "m2's POST failed");
      await run(agentHook(conv, "PostToolUse", toolUse()), box.env);
      assert.equal(callsOf(mine(), m2).length, 1, "the next hook sent m2 again");
      capture.fail((b) => b.event_type === "session_end" && b.session_id === c1);
      await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${m2}` }), box.env);
      assert.equal(ofSession(mine(), c1, "session_end").length, 0, "the child's end failed");
      await run(rootHook(conv, "Stop"), box.env);
      assert.equal(ofSession(mine(), c1, "session_end").length, 1, "the next flushing hook sent the owed end");
      await run(rootHook(conv, "SessionEnd", { reason: "prompt_input_exit" }), box.env);

      // Coordinator invocation S2: the conversation is resumed, on the
      // same machine state or after a reboot that lost it.
      if (variant === "reboot") box = machine(capture.port);
      await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
      const [s2] = rootStarts(mine())
        .map((b) => b.session_id)
        .filter((id) => id !== s1);
      assert.ok(s2, "S2 started");
      const c2 = _subagentChildSessionId(s2, conv.agent);
      assert.notEqual(c2, c1);

      // First resume (SendMessage): a new child under S2.
      append(conv.sub, [userRecord("The coordinator sent a message while you were working:\nrecount"), assistantRecord(m3)]);
      await run(agentHook(conv, "SubagentStart"), box.env);
      const resumed = await run(agentHook(conv, "PostToolUse", toolUse()), box.env);
      if (variant === "reboot") {
        assert.match(resumed.stderr, /2 transcript turn\(s\) older than this session were not sent/);
      }
      await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub }), box.env);

      // A late hook of the execution that ended, with the child's start
      // marker gone, must not start the child again. The marker is put
      // back afterwards, so the resume below has to re-send the start.
      const startedMarker = join(box.stateDir, `started-${c2}.txt`);
      assert.ok(existsSync(startedMarker), "the child's start was accepted");
      rmSync(startedMarker);
      await run(agentHook(conv, "Notification", { notification_type: "idle_prompt" }), box.env);
      assert.equal(ofSession(mine(), c2, "session_start").length, 1, "a late hook does not reopen the child");
      writeFileSync(startedMarker, now());

      // Second resume (a task-notification wake): the same child, re-attached.
      append(conv.sub, [userRecord("<task-notification>done</task-notification>"), assistantRecord(m4)]);
      await run(agentHook(conv, "SubagentStart"), box.env);
      await run(agentHook(conv, "PostToolUse", toolUse()), box.env);
      await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub }), box.env);
      await run(rootHook(conv, "SessionEnd", { reason: "prompt_input_exit" }), box.env);

      const bodies = mine();
      for (const body of bodies) assertIngestionContract(body);
      // Every call is stored once, under its message-derived id, in the
      // child of the session that was current when it ran.
      const calls = bodies.filter((b) => b.event_type === "post_call");
      assert.deepEqual(
        calls.map((b) => b.id).sort(),
        [m1, m2, m3, m4].map(postCallEventId).sort(),
        "each call once, its id derived from its message id",
      );
      for (const [m, child, parent] of [
        [m1, c1, s1],
        [m2, c1, s1],
        [m3, c2, s2],
        [m4, c2, s2],
      ]) {
        const [call] = callsOf(bodies, m);
        assert.equal(call.session_id, child, `${m} under the child of the session it ran in`);
        assert.equal(call.parent_session_id, parent);
      }
      // The failed turn and the failed end were each sent again once.
      assert.equal(callsOf(tried(), m2).length, 2);
      const ends = ofSession(tried(), c1, "session_end");
      assert.deepEqual(ends.map((b) => b.id), Array(2).fill(subagentEndEventId(c1, ends[0].timestamp)), "the same event again");
      // S1's child: one execution, its end after its calls.
      assert.equal(ofSession(bodies, c1, "session_start").length, 1);
      assert.equal(ofSession(bodies, c1, "session_end").length, 1);
      const c1Events = ofSession(bodies, c1).map((b) => b.event_type);
      assert.equal(c1Events.at(-1), "session_end", "the end follows the child's calls");
      // S2's child: two executions, each opened by its own start ahead
      // of its call and closed by its own end.
      const c2Events = ofSession(bodies, c2).filter((b) => b.event_type !== "tool_call" && b.event_type !== "session_signal");
      assert.deepEqual(
        c2Events.map((b) => (b.event_type === "post_call" ? b.id : b.event_type)),
        ["session_start", postCallEventId(m3), "session_end", "session_start", postCallEventId(m4), "session_end"],
      );
      assert.equal(new Set(ofSession(bodies, c2).map((b) => b.agent_id)).size, 1, "one agent identity");
      // The roots: S1 and S2, each started and ended once.
      for (const root of [s1, s2]) {
        assert.equal(ofSession(bodies, root, "session_start").length, 1);
        assert.equal(ofSession(bodies, root, "session_end").length, 1);
      }
    });
  }
});

describe("the mint that bounds a session's flushes", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  it("a resumed conversation's history is not sent under the new session; its new turns are", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [old1, old2, fresh] = [msgId(), msgId(), msgId()];
    // The history of an earlier session whose markers were lost.
    append(conv.parent, [assistantRecord(old1), assistantRecord(old2)]);
    await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
    append(conv.parent, [userRecord("go on"), assistantRecord(fresh)]);
    const stop = await run(rootHook(conv, "Stop"), box.env);
    const bodies = ofConversation(capture.accepted(), conv);
    for (const body of bodies) assertIngestionContract(body);
    assert.deepEqual(
      bodies.filter((b) => b.event_type === "post_call").map((b) => b.id),
      [postCallEventId(fresh)],
    );
    assert.match(stop.stderr, /2 transcript turn\(s\) older than this session were not sent/);
  });

  // The machine's clock can be set back at any moment, by a second or two
  // when it is synchronised. A record's time then says nothing of its order.
  it("a session whose clock was set back after its start keeps its first calls, a subagent's and a compaction's included", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [root, first, last, unsent] = [msgId(), msgId(), msgId(), msgId()];
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    append(conv.parent, [userRecord("go", at(-2)), assistantRecord(root, at(-2))]);
    const compaction = randomUUID();
    mkdirSync(join(conv.subagents, "model-calls"));
    append(join(conv.subagents, "model-calls", "calls.jsonl.record"), compactionRecords(compaction, at(-1.5)));
    const stop = await run(rootHook(conv, "Stop"), box.env);
    assert.doesNotMatch(stop.stderr, /older than this session/);
    append(conv.sub, [userRecord("count the files", at(-2)), assistantRecord(first, at(-2))]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    await run(agentHook(conv, "PostToolUse", toolUse()), box.env);
    append(conv.sub, [assistantRecord(last, at(-1))]);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${last}` }), box.env);
    // A subagent no hook reported, its transcript last written, by that
    // clock, before the session began.
    const other = join(conv.subagents, "agent-b1.jsonl");
    append(other, [assistantRecord(unsent, at(-2))]);
    writeFileSync(join(conv.subagents, "agent-b1.meta.json"), JSON.stringify({ agentType: "Explore" }));
    const written = Date.now() / 1000 - 60;
    utimesSync(other, written, written);
    await run(rootHook(conv, "SessionEnd", { reason: "other" }), box.env);
    const bodies = ofConversation(capture.accepted(), conv);
    const [sid] = rootStarts(bodies).map((b) => b.session_id);
    const child = _subagentChildSessionId(sid, conv.agent);
    assert.deepEqual(
      bodies.filter((b) => b.event_type === "post_call").map((b) => [b.id, b.session_id]),
      [
        [postCallEventId(root), sid],
        [postCallEventId(compaction), sid],
        [postCallEventId(first), child],
        [postCallEventId(last), child],
        [postCallEventId(unsent), _subagentChildSessionId(sid, "b1")],
      ],
    );
  });

  it("a resumed conversation whose clock was set back before the resume still leaves its history out", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [old, oldSub, fresh, freshSub] = [msgId(), msgId(), msgId(), msgId()];
    append(conv.parent, [assistantRecord(old, at(2))]);
    append(conv.sub, [userRecord("count the files", at(2)), assistantRecord(oldSub, at(2))]);
    await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
    append(conv.parent, [userRecord("go on", at(-1)), assistantRecord(fresh, at(-1))]);
    await run(rootHook(conv, "Stop"), box.env);
    append(conv.sub, [resumeRecord("count again"), assistantRecord(freshSub, at(-1))]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${freshSub}` }), box.env);
    assert.deepEqual(
      ofConversation(capture.accepted(), conv).filter((b) => b.event_type === "post_call").map((b) => b.id),
      [fresh, freshSub].map(postCallEventId),
    );
  });

  // Claude Code writes the history of a print-mode fork only with the fork's
  // first prompt, after SessionStart, with its own times.
  describe("a fork whose history is written after its SessionStart", () => {
    /** ``record`` as Claude Code copies it into the fork ``conv``: naming the conversation its request was made in. */
    const copied = (conv, record) => ({ ...record, sessionId: conv.native, requestSessionId: randomUUID() });

    /** The calls a fork sends of ``records``, written to its transcript once it has started. */
    async function sentByFork(records) {
      const conv = conversation();
      rmSync(conv.parent);
      const box = machine(capture.port);
      await run(rootHook(conv, "SessionStart", { source: "fork" }), box.env);
      append(conv.parent, records(conv));
      await run(rootHook(conv, "Stop"), box.env);
      return ofConversation(capture.accepted(), conv).filter((b) => b.event_type === "post_call").map((b) => b.id);
    }

    it("leaves it out by its mark, whatever the clock says, and keeps the fork's own calls", async () => {
      const [old, fresh] = [msgId(), msgId()];
      const sent = await sentByFork((conv) => [copied(conv, assistantRecord(old, at(2))), userRecord("go on", at(-1)), assistantRecord(fresh, at(-1))]);
      assert.deepEqual(sent, [postCallEventId(fresh)]);
    });

    it("leaves it out by its time when a Claude Code marks no copy", async () => {
      const [old, fresh] = [msgId(), msgId()];
      const sent = await sentByFork(() => [assistantRecord(old, at(-60)), userRecord("go on", at(SOON)), assistantRecord(fresh, at(SOON))]);
      assert.deepEqual(sent, [postCallEventId(fresh)]);
    });
  });

  // Someone cleared Claude Code's project folder, or the transcript went on
  // in another one: what the session measured at its start is not there.
  describe("a resumed conversation whose transcript was removed and begun again", () => {
    /** A resumed conversation: ``begin(path, records)`` begins one of its files again, ``calls()`` are the calls sent. */
    async function resumed(role) {
      const conv = conversation(role);
      const box = machine(capture.port);
      const history = [msgId(), msgId(), msgId()];
      for (const file of [conv.parent, conv.sub]) append(file, history.map((id) => assistantRecord(id + (file === conv.sub ? "s" : ""), at(-60))));
      await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
      const begin = (path, records) => {
        rmSync(path);
        append(path, records);
      };
      const calls = () => ofConversation(capture.accepted(), conv).filter((b) => b.event_type === "post_call").map((b) => b.id);
      return { conv, box, history, begin, calls };
    }

    it("sends its new calls and leaves out the history, however far the file has grown", async () => {
      const { conv, box, history, begin, calls } = await resumed();
      const measured = statSync(conv.parent).size;
      const [first, second, crossing, last] = [msgId(), msgId(), msgId(), msgId()];
      // One call of the history is in the new file too, as in a file moved in part.
      begin(conv.parent, [assistantRecord(history[2], at(-60)), assistantRecord(first, at(SOON))]);
      await run(rootHook(conv, "Stop"), box.env);
      assert.deepEqual(calls(), [first].map(postCallEventId));
      append(conv.parent, [assistantRecord(second, at(SOON))]);
      // The next call starts within the size measured, and its answer ends past it.
      const starts = statSync(conv.parent).size;
      const long = assistantRecord(crossing, at(SOON));
      long.message.content = [{ type: "text", text: "x".repeat(measured) }];
      append(conv.parent, [long]);
      assert.ok(starts < measured && statSync(conv.parent).size > measured, "the file has passed its old size");
      await run(rootHook(conv, "Stop"), box.env);
      append(conv.parent, [assistantRecord(last, at(SOON))]);
      await run(rootHook(conv, "Stop"), box.env);
      assert.deepEqual(calls(), [first, second, crossing, last].map(postCallEventId));
    });

    it("sends them too when its records are as long as the old ones, so that it passes through the same sizes", async () => {
      const { conv, box, history, begin, calls } = await resumed();
      begin(conv.parent, history.map((id) => assistantRecord(id, at(-60))));
      await run(rootHook(conv, "SessionEnd", { reason: "other" }), box.env);
      await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
      const { size } = statSync(conv.parent);
      const before = calls().length;
      const fresh = [msgId(), msgId(), msgId(), msgId()];
      rmSync(conv.parent);
      for (const [i, id] of fresh.entries()) {
        append(conv.parent, [assistantRecord(id, at(SOON))]);
        if (i === history.length - 1) assert.equal(statSync(conv.parent).size, size, "as long as it was");
        await run(rootHook(conv, "Stop"), box.env);
      }
      assert.deepEqual(calls().slice(before), fresh.map(postCallEventId));
    });

    it("sends a subagent's new calls, by its own hooks or with the session's end", async () => {
      const { conv, box, history, begin, calls } = await resumed("Explore");
      const [first, second] = [msgId(), msgId()];
      begin(conv.sub, [assistantRecord(`${history[2]}s`, at(-60)), resumeRecord("again"), assistantRecord(first, at(SOON))]);
      await run(agentHook(conv, "PostToolUse", toolUse()), box.env);
      assert.deepEqual(calls(), [first].map(postCallEventId));
      append(conv.sub, [assistantRecord(second, at(SOON))]);
      await run(rootHook(conv, "SessionEnd", { reason: "other" }), box.env);
      assert.deepEqual(calls(), [first, second].map(postCallEventId));
    });

    it("sends a subagent's new calls with the session's end from a file as long as the old one", async () => {
      const { conv, box, begin, calls } = await resumed("Explore");
      const { size } = statSync(conv.sub);
      const fresh = [msgId(), msgId(), msgId()].map((id) => `${id}s`);
      begin(conv.sub, fresh.map((id) => assistantRecord(id, at(SOON))));
      assert.equal(statSync(conv.sub).size, size);
      await run(rootHook(conv, "SessionEnd", { reason: "other" }), box.env);
      assert.deepEqual(calls(), fresh.map(postCallEventId));
    });

    it("sends the call of a compaction", async () => {
      const { conv, box, begin, calls } = await resumed();
      const record = join(conv.subagents, "model-calls", "calls.jsonl.record");
      mkdirSync(join(conv.subagents, "model-calls"));
      const old = [1, 2, 3].flatMap(() => compactionRecords(randomUUID(), at(-60)));
      append(record, old);
      await run(rootHook(conv, "SessionEnd", { reason: "other" }), box.env);
      await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
      const fresh = randomUUID();
      begin(record, [...old.slice(0, 2), ...compactionRecords(fresh, at(SOON))]);
      await run(rootHook(conv, "Stop"), box.env);
      assert.deepEqual(calls().slice(-1), [postCallEventId(fresh)]);
    });
  });

  it("a session an earlier release started, which recorded only the time, is bounded by the time", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [old, fresh] = [msgId(), msgId()];
    await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    writeFileSync(join(box.stateDir, `minted-${sid}.txt`), now());
    append(conv.parent, [assistantRecord(old, at(-60)), assistantRecord(fresh, at(SOON))]);
    await run(rootHook(conv, "Stop"), box.env);
    assert.deepEqual(
      ofConversation(capture.accepted(), conv).filter((b) => b.event_type === "post_call").map((b) => b.id),
      [postCallEventId(fresh)],
    );
  });

  it("a session minted by a hook other than SessionStart records no time and sends every turn", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const early = msgId();
    append(conv.parent, [assistantRecord(early, new Date(Date.now() - 60_000).toISOString())]);
    await run(rootHook(conv, "Stop"), box.env);
    const bodies = ofConversation(capture.accepted(), conv);
    assert.equal(callsOf(bodies, early).length, 1, "the turn before the first hook is sent");
    const [sid] = bodies.map((b) => b.session_id);
    assert.equal(existsSync(join(box.stateDir, `minted-${sid}.txt`)), false);
  });

  it("a marker an earlier release wrote, without a mint, keeps sending the whole transcript", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const sid = randomUUID();
    mkdirSync(box.stateDir, { recursive: true, mode: 0o700 });
    writeFileSync(join(box.stateDir, `session-${markerKeyFor(conv.native)}.txt`), sid);
    const old = msgId();
    append(conv.parent, [assistantRecord(old, new Date(Date.now() - 3_600_000).toISOString())]);
    const stop = await run(rootHook(conv, "Stop"), box.env);
    assert.equal(callsOf(capture.accepted(), old).length, 1);
    assert.equal(callsOf(capture.accepted(), old)[0].session_id, sid);
    assert.doesNotMatch(stop.stderr, /older than this session/);
  });
});

describe("a failed POST", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  it("stops the flush, and the next hook sends the turn and the ones after it, in order", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [m1, m2, m3] = [msgId(), msgId(), msgId()];
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    append(conv.parent, [assistantRecord(m1), assistantRecord(m2), assistantRecord(m3)]);
    capture.fail((b) => b.event_type === "post_call" && b.id === postCallEventId(m1), { status: 503 });
    await run(rootHook(conv, "Stop"), box.env);
    const tried = () => ofConversation(capture.attempts(), conv).filter((b) => b.event_type === "post_call");
    assert.deepEqual(tried().map((b) => b.id), [postCallEventId(m1)], "one failed POST, then the flush stops");
    await run(rootHook(conv, "Stop"), box.env);
    const sent = ofConversation(capture.accepted(), conv).filter((b) => b.event_type === "post_call");
    assert.deepEqual(sent.map((b) => b.id), [m1, m2, m3].map(postCallEventId));
    await run(rootHook(conv, "Stop"), box.env);
    assert.equal(tried().length, 4, "nothing is sent twice once accepted");
  });

  it("refused as invalid is not retried and does not hold back the turns after it", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [bad, good] = [msgId(), msgId()];
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    append(conv.parent, [assistantRecord(bad), assistantRecord(good)]);
    capture.fail((b) => b.event_type === "post_call" && b.id === postCallEventId(bad), { status: 400, times: Infinity });
    await run(rootHook(conv, "Stop"), box.env);
    await run(rootHook(conv, "Stop"), box.env);
    assert.equal(callsOf(capture.attempts(), bad).length, 1, "a refused turn is tried once");
    assert.equal(callsOf(capture.accepted(), good).length, 1, "the turn after it is sent");
  });
});

describe("an end still owed when the subagent is resumed", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  it("is sent before the resume's session_start, so it cannot close the resumed child", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [first, second] = [msgId(), msgId()];
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    const child = _subagentChildSessionId(sid, conv.agent);
    append(conv.sub, [userRecord("count the files")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    append(conv.sub, [assistantRecord(first)]);
    capture.fail((b) => b.event_type === "session_end" && b.session_id === child);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${first}` }), box.env);
    // No hook ran in between: the end is still owed when the subagent is resumed.
    append(conv.sub, [userRecord("The coordinator sent a message while you were working:\nagain")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    append(conv.sub, [assistantRecord(second)]);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${second}` }), box.env);
    const bodies = ofSession(ofConversation(capture.accepted(), conv), child);
    for (const body of bodies) assertIngestionContract(body);
    assert.deepEqual(
      bodies.map((b) => (b.event_type === "post_call" ? b.id : b.event_type)),
      ["session_start", postCallEventId(first), "session_end", "session_start", postCallEventId(second), "session_end"],
    );
    assert.equal(ofSession(ofConversation(capture.attempts(), conv), child, "session_end").length, 3, "the first end was sent twice");
  });
});

describe("SubagentStop and a final turn Claude Code writes after the hook starts", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  it("waits for the final turn, so the end follows the call it closes", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [first, last] = [msgId(), msgId()];
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    const child = _subagentChildSessionId(sid, conv.agent);
    append(conv.sub, [userRecord("count the files")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    append(conv.sub, [assistantRecord(first)]);
    const stopping = runScript(
      JSON.stringify(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${last}` })),
      box.env,
    );
    // The hook records the owed end, then waits for the final turn, which
    // Claude Code writes only now.
    await pollUntil(() => existsSync(join(box.stateDir, `subagent-ends-${sid}.json`)), "SubagentStop waiting");
    append(conv.sub, [assistantRecord(last)]);
    const result = await stopping;
    assert.equal(result.code, 0, result.stderr);
    const bodies = ofSession(ofConversation(capture.accepted(), conv), child);
    for (const body of bodies) assertIngestionContract(body);
    assert.deepEqual(
      bodies.map((b) => (b.event_type === "post_call" ? b.id : b.event_type)),
      ["session_start", postCallEventId(first), postCallEventId(last), "session_end"],
    );
  });
});

describe("the SessionEnd worker's last pass over the subagents", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  it("sends the turns no hook sent, a dead hook's claim included, only under the session they ran in", async () => {
    const conv = conversation("Explore");
    const box = machine(capture.port);
    const [claimed, unsent] = [msgId(), msgId()];
    // A subagent of an earlier session, its transcript untouched since:
    // its unsent turn stays unsent.
    const earlier = `a${randomUUID().replace(/-/g, "").slice(0, 16)}`;
    const earlierTranscript = join(conv.subagents, `agent-${earlier}.jsonl`);
    const earlierTurn = msgId();
    append(earlierTranscript, [assistantRecord(earlierTurn, new Date(Date.now() - 600_000).toISOString())]);
    writeFileSync(join(conv.subagents, `agent-${earlier}.meta.json`), JSON.stringify({ agentType: "Explore" }));
    const past = (Date.now() - 600_000) / 1000;
    utimesSync(earlierTranscript, past, past);

    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    await run(agentHook(conv, "SubagentStart"), box.env);
    // The user stops the subagent: a hook killed mid-flush left its claim
    // on one turn, and the last turn had no hook at all.
    append(conv.sub, [assistantRecord(claimed), assistantRecord(unsent)]);
    writeFileSync(join(box.stateDir, `emitted-${claimed}.txt`), "claimed 2147483646");
    await run(rootHook(conv, "SessionEnd", { reason: "prompt_input_exit" }), box.env);

    const child = _subagentChildSessionId(sid, conv.agent);
    const bodies = ofConversation(capture.accepted(), conv);
    for (const body of bodies) assertIngestionContract(body);
    for (const m of [claimed, unsent]) {
      const [call] = callsOf(bodies, m);
      assert.equal(call?.session_id, child, `${m} under the subagent's own child`);
      assert.equal(call.parent_session_id, sid);
      assert.equal(call.agent_role, "Explore");
    }
    assert.equal(callsOf(bodies, earlierTurn).length, 0, "an earlier session's turn is not sent");
    // The pass runs after the root's session_end, which it cannot delay.
    const rootEnd = bodies.findIndex((b) => b.session_id === sid && b.event_type === "session_end");
    assert.ok(rootEnd >= 0, "the root ended");
    for (const m of [claimed, unsent]) {
      assert.ok(bodies.indexOf(callsOf(bodies, m)[0]) > rootEnd, `${m} follows the root's session_end`);
    }
    assert.deepEqual(readdirSync(box.stateDir).filter((n) => n.startsWith("subagent-ends-")), []);
  });
});

describe("a SessionEnd worker still running when a resume mints a later session", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  for (const s2Ends of [false, true]) {
    const variant = s2Ends ? "the later session has ended too" : "the later session still runs";
    it(`leaves the later session's turns to it, rather than sending them under the ended session's child (${variant})`, async () => {
      const conv = conversation();
      const box = machine(capture.port);
      const [m1, m3] = [msgId(), msgId()];
      const mine = () => ofConversation(capture.accepted(), conv);
      await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
      const [s1] = rootStarts(mine()).map((b) => b.session_id);
      const c1 = _subagentChildSessionId(s1, conv.agent);
      append(conv.sub, [userRecord("count the files")]);
      await run(agentHook(conv, "SubagentStart"), box.env);
      append(conv.sub, [assistantRecord(m1)]);
      await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${m1}` }), box.env);
      // S1 ends: its SessionEnd hook clears the marker and leaves the
      // ended-session marker. The worker it hands off to finds no server
      // and sends nothing. S1's worker is slow (a slow server, a backlog):
      // it runs here later, in the foreground, once the conversation has
      // been resumed (S2) and the subagent, resumed too, has written a turn
      // that no hook of S2 has flushed yet. (Holding the worker's POST
      // instead would not do: the poster gives up on a POST after two
      // seconds, and a worker whose session_end failed skips its pass.)
      await run(rootHook(conv, "SessionEnd", { reason: "prompt_input_exit" }), { ...box.env, FLIGHTDECK_SERVER: await unreachableServer() });
      await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
      const [s2] = rootStarts(mine())
        .map((b) => b.session_id)
        .filter((id) => id !== s1);
      append(conv.sub, [resumeRecord("count again"), assistantRecord(m3)]);
      if (s2Ends) {
        // S2 ends as well before S1's worker reads the subagent's
        // transcript. Its SessionEnd deletes the marker that named it, and
        // its root session_end fails, so its own pass over the subagents,
        // m3's last chance in S2, does not run.
        capture.fail((b) => b.event_type === "session_end" && b.session_id === s2 && !b.parent_session_id, {
          times: Infinity,
        });
        await run(rootHook(conv, "SessionEnd", { reason: "prompt_input_exit" }), box.env);
        assert.equal(callsOf(mine(), m3).length, 0, "S2's pass did not run");
      }
      const done = await runScript(
        JSON.stringify(rootHook(conv, "SessionEnd", { reason: "prompt_input_exit" })),
        { ...box.env, CLAUDE_SESSION_ID: s1 },
        [SESSION_END_WORKER_FLAG],
      );
      assert.equal(done.code, 0, done.stderr);
      // Its session_end was accepted and no POST failed, so its pass over
      // the subagents ran and read the transcript with m3 in it.
      assert.equal(ofSession(mine(), s1, "session_end").length, 1, "S1's worker sent its session_end");
      assert.doesNotMatch(done.stderr, /cannot reach/, "every POST of S1's worker was answered");
      assert.equal(ofSession(mine(), c1).some((b) => b.id === postCallEventId(m3)), false, "never under S1's child");
      // S1's worker is done; a later hook of S2 (after its end, one that
      // reports under the ended S2) sends m3 under S2's child.
      await run(agentHook(conv, "SubagentStart"), box.env);
      await run(agentHook(conv, "PostToolUse", toolUse()), box.env);
      const calls = callsOf(mine(), m3);
      assert.equal(calls.length, 1, "m3 sent once");
      assert.equal(calls[0].session_id, _subagentChildSessionId(s2, conv.agent), "under S2's child");
      assert.equal(calls[0].parent_session_id, s2);
    });
  }
});

describe("a SessionEnd worker still running when a resume mints a later session, on a clock that was set back", () => {
  it("sends the ended session's calls and leaves it the later one's", async () => {
    const capture = await startFaultyServer();
    try {
      const conv = conversation();
      const box = machine(capture.port);
      const [own, later] = [msgId(), msgId()];
      const mine = () => ofConversation(capture.accepted(), conv);
      await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
      const [s1] = rootStarts(mine()).map((b) => b.session_id);
      // The clock is set back between S1's last call and the resume.
      append(conv.parent, [assistantRecord(own, at(2))]);
      await run(rootHook(conv, "SessionEnd", { reason: "other" }), { ...box.env, FLIGHTDECK_SERVER: await unreachableServer() });
      await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
      append(conv.parent, [userRecord("go on", at(-1)), assistantRecord(later, at(-1))]);
      const worker = { ...box.env, CLAUDE_SESSION_ID: s1 };
      await runScript(JSON.stringify(rootHook(conv, "SessionEnd", { reason: "other" })), worker, [SESSION_END_WORKER_FLAG]);
      assert.deepEqual(callsOf(mine(), own).map((b) => b.session_id), [s1]);
      assert.deepEqual(callsOf(mine(), later), []);
      await run(rootHook(conv, "Stop"), box.env);
      assert.deepEqual(callsOf(mine(), own).length, 1);
      const [s2] = rootStarts(mine()).map((b) => b.session_id).filter((id) => id !== s1);
      assert.deepEqual(callsOf(mine(), later).map((b) => b.session_id), [s2]);
    } finally {
      capture.server.closeAllConnections();
      capture.server.close();
    }
  });
});

/** A server address nothing listens on: a POST to it fails at once. */
async function unreachableServer() {
  const server = createServer();
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  await new Promise((resolve) => server.close(resolve));
  return `http://127.0.0.1:${port}`;
}

describe("a resume and the previous execution's end", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  const childEvents = (conv, child) =>
    ofSession(ofConversation(capture.accepted(), conv), child)
      .filter((b) => b.event_type !== "tool_call")
      .map((b) => (b.event_type === "post_call" ? b.id : b.event_type));

  it("a resume waits for the end a live SubagentStop is still sending, so its start follows that end", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [m1, m2] = [msgId(), msgId()];
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    const child = _subagentChildSessionId(sid, conv.agent);
    append(conv.sub, [userRecord("count the files")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    append(conv.sub, [assistantRecord(m1)]);
    // The server is slow to answer the end, so SubagentStop still holds it
    // when the resume's SubagentStart runs.
    capture.delay((b) => b.event_type === "session_end" && b.session_id === child, 1500);
    const stopping = runScript(
      JSON.stringify(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${m1}` })),
      box.env,
    );
    await pollUntil(
      () => capture.attempts().some((b) => b.event_type === "session_end" && b.session_id === child),
      "the end on its way",
    );
    append(conv.sub, [resumeRecord("count again")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    const stopped = await stopping;
    assert.equal(stopped.code, 0, stopped.stderr);
    append(conv.sub, [assistantRecord(m2)]);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${m2}` }), box.env);
    assert.deepEqual(childEvents(conv, child), [
      "session_start",
      postCallEventId(m1),
      "session_end",
      "session_start",
      postCallEventId(m2),
      "session_end",
    ]);
  });

  it("SubagentStop leaves the child open when a resume is already queued after the final turn", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [m1, m2] = [msgId(), msgId()];
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    const child = _subagentChildSessionId(sid, conv.agent);
    append(conv.sub, [userRecord("count the files")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    append(conv.sub, [assistantRecord(m1)]);
    // The subagent is resumed right as it stops: the resume's prompt is in
    // the transcript, and its SubagentStart runs before SubagentStop has
    // marked the child ended, so it sends no session_start.
    append(conv.sub, [resumeRecord("count again")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${m1}` }), box.env);
    append(conv.sub, [assistantRecord(m2)]);
    await run(agentHook(conv, "PostToolUse", toolUse()), box.env);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${m2}` }), box.env);
    assert.deepEqual(
      childEvents(conv, child),
      ["session_start", postCallEventId(m1), postCallEventId(m2), "session_end"],
      "one execution, open until its last stop",
    );
  });

  it("a resume's session_start carries the message that resumed it, or none", async () => {
    const conv = conversation();
    const box = machine(capture.port);
    const [m1, m2] = [msgId(), msgId()];
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    const child = _subagentChildSessionId(sid, conv.agent);
    const starts = () => ofSession(ofConversation(capture.accepted(), conv), child, "session_start");
    append(conv.sub, [userRecord("count the files")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    append(conv.sub, [assistantRecord(m1)]);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${m1}` }), box.env);
    append(conv.sub, [resumeRecord("count them again")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    append(conv.sub, [assistantRecord(m2)]);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${m2}` }), box.env);
    // A finished background task wakes it: a meta user record whose text
    // is Claude Code's notice, not a message to the subagent.
    append(conv.sub, [wakeRecord()]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    const [spawn, resumed, woken] = starts();
    for (const body of starts()) assertIngestionContract(body);
    assert.equal(spawn.incoming_message?.body, "count the files", "the spawn's prompt");
    assert.equal(resumed.incoming_message?.body, `${RESUME_PREFIX}count them again`, "the message that resumed it");
    assert.equal("incoming_message" in woken, false, "a wake: no message, neither the notice nor the spawn's prompt");
  });
});

describe("the message a subagent is resumed with", () => {
  /** The transcript arguments for a subagent whose transcript holds ``records``. */
  function transcriptOf(records) {
    const conv = conversation();
    append(conv.sub, records);
    return { subagentTranscript: conv.sub, parentTranscript: conv.parent, role: conv.agentType };
  }
  const ran = () => [userRecord("count the files"), assistantRecord(msgId())];

  it("a wake carries no message but is a resume; a coordinator's resume carries its message", () => {
    const woken = transcriptOf([...ran(), wakeRecord()]);
    assert.equal(subagentResumeMessage(woken), null, "a wake: no message, not Claude Code's notice");
    assert.equal(subagentResumedAfterFinalTurn(woken), true, "a wake is still a resume");

    const resumed = transcriptOf([...ran(), resumeRecord("count them again")]);
    assert.equal(subagentResumeMessage(resumed), `${RESUME_PREFIX}count them again`);
    assert.equal(subagentResumedAfterFinalTurn(resumed), true);

    // A coordinator's message and a wake both waiting when it runs again:
    // the message, whichever came last.
    const both = transcriptOf([...ran(), resumeRecord("and the dirs"), wakeRecord()]);
    assert.equal(subagentResumeMessage(both), `${RESUME_PREFIX}and the dirs`);

    const idle = transcriptOf(ran());
    assert.equal(subagentResumeMessage(idle), null, "nothing after its last turn");
    assert.equal(subagentResumedAfterFinalTurn(idle), false);
  });

  it("is waited for while it is not on disk yet", async () => {
    for (const [record, message] of [
      [resumeRecord("count them again"), `${RESUME_PREFIX}count them again`],
      [wakeRecord(), null],
    ]) {
      const run = { ...transcriptOf(ran()), since: Date.now() + 1 };
      const started = performance.now();
      const waiting = waitForResumePrompt(run); // looks once before it returns
      append(run.subagentTranscript, [record]);
      await waiting;
      assert.ok(performance.now() - started < RESUME_PROMPT_WAIT_MS, "no longer than it takes");
      assert.equal(subagentResumeMessage(run), message);
    }
  });

  it("is found when the subagent has answered it already, and never waited for by a new one", async () => {
    const before = [userRecord("count the files", at(-60)), assistantRecord(msgId(), at(-50))];
    const run = { ...transcriptOf([...before, resumeRecord("again"), assistantRecord(msgId())]), since: Date.parse(at(-40)) };
    assert.equal(subagentResumeMessage(run), `${RESUME_PREFIX}again`);
    const spawned = { ...transcriptOf(ran()), since: Date.parse(at(-40)) };
    const started = performance.now();
    await waitForResumePrompt(run);
    await waitForResumePrompt(spawned);
    assert.ok(performance.now() - started < RESUME_PROMPT_WAIT_MS);
    assert.equal(subagentResumeMessage(spawned), null);
  });

  it("is found behind a closing message dated after the previous execution's end", async () => {
    const since = Date.parse(at(-40));
    const closing = assistantRecord(msgId(), at(-39));
    const before = [userRecord("count the files", at(-60)), assistantRecord(msgId(), at(-50)), closing];
    const waiting = { ...transcriptOf([...before, resumeRecord("again")]), since };
    const answered = { ...transcriptOf([...before, resumeRecord("again"), assistantRecord(msgId()), resumeRecord("later")]), since };
    const started = performance.now();
    for (const run of [waiting, answered]) {
      await waitForResumePrompt(run);
      assert.equal(subagentResumeMessage(run), `${RESUME_PREFIX}again`);
    }
    assert.ok(performance.now() - started < RESUME_PROMPT_WAIT_MS);
  });

  describe("in SubagentStart", () => {
    let capture;
    before(async () => {
      capture = await startFaultyServer();
    });
    after(() => {
      capture.server.closeAllConnections();
      capture.server.close();
    });

    /** Runs SubagentStart for a resume whose message never comes; returns how long it took and the start. */
    async function startWithoutMessage(conv, env) {
      const started = Date.now();
      await run(agentHook(conv, "SubagentStart"), env);
      const starts = ofConversation(capture.accepted(), conv).filter((b) => b.event_type === "session_start" && b.parent_session_id);
      return { took: Date.now() - started, start: starts.at(-1), count: starts.length };
    }

    it("a resume waits for the message, and starts without it when it never comes", async () => {
      const conv = conversation();
      const box = machine(capture.port);
      await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
      append(conv.sub, [userRecord("count the files")]);
      await run(agentHook(conv, "SubagentStart"), box.env);
      const id = msgId();
      append(conv.sub, [assistantRecord(id)]);
      await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${id}` }), box.env);
      const { took, start, count } = await startWithoutMessage(conv, box.env);
      assert.ok(took >= RESUME_PROMPT_WAIT_MS);
      assert.equal(count, 2);
      assert.equal("incoming_message" in start, false);
    });

    it("so does the first start under a new session of a subagent that ran before it", async () => {
      const conv = conversation();
      const box = machine(capture.port);
      append(conv.sub, [userRecord("count the files", at(-60)), assistantRecord(msgId(), at(-50))]);
      await run(rootHook(conv, "SessionStart", { source: "resume" }), box.env);
      const { took } = await startWithoutMessage(conv, box.env);
      assert.ok(took >= RESUME_PROMPT_WAIT_MS);
    });
  });
});

describe("the final turn of a subagent that hands its report back", () => {
  /** What the wait finds in a transcript of ``records``, and whether it took all of its time. */
  async function wait(records, expected = REPORT) {
    const conv = conversation();
    append(conv.sub, [userRecord("count the files"), ...records]);
    const started = Date.now();
    const found = await waitForFinalTurn(conv.sub, expected);
    // The last look can start a poll before the deadline's timer rounds up.
    return [found, Date.now() - started >= SUBAGENT_FINAL_TURN_WAIT_MS];
  }

  it("is there at once with a closing message after the hand-back", async () => {
    assert.deepEqual(await wait([...handbackRecords(msgId()), assistantRecord(msgId())]), ["text", false]);
  });

  it("is the hand-back when nothing followed it in the whole wait", async () => {
    const id = msgId();
    // Text beside the call, in the same message, is no closing message,
    // even when it repeats the report.
    const beside = assistantRecord(id);
    beside.message.content = [{ type: "text", text: REPORT }];
    const found = await Promise.all([
      wait(handbackRecords(id)),
      wait([beside, ...handbackRecords(id)]),
      wait([...handbackRecords(id), queuedNotification()]),
      wait([...handbackRecords(id), resumeRecord("count again")]),
    ]);
    assert.deepEqual(found, Array(4).fill(["handback", true]));
  });

  it("is not an earlier hand-back of the same words, before the prompt that resumed the subagent", async () => {
    const again = [...handbackRecords(msgId()), resumeRecord("count again"), assistantRecord(msgId())];
    assert.deepEqual(await wait(again), [null, true]);
  });

  it("is not found when the report never appears, nor looked for without one", async () => {
    assert.deepEqual(await wait(handbackRecords(msgId(), "another report")), [null, true]);
    assert.deepEqual(await wait(handbackRecords(msgId()), ""), [null, false]);
  });
});

describe("SubagentStop of a subagent that hands its report back", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  /** A started subagent, and what its child session has received so far. */
  async function startedSubagent() {
    const conv = conversation();
    const box = machine(capture.port);
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    const child = _subagentChildSessionId(sid, conv.agent);
    append(conv.sub, [userRecord("count the files")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    const bodies = () => ofSession(ofConversation(capture.accepted(), conv), child);
    const events = () => bodies().map((b) => (b.event_type === "post_call" ? b.id : b.event_type));
    const stop = (text = REPORT) =>
      run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: text }), box.env);
    return { conv, box, sid, bodies, events, stop };
  }

  it("ends the child after the hand-back's call, with the report", async () => {
    const { conv, bodies, events, stop } = await startedSubagent();
    const [work, handback] = [msgId(), msgId()];
    append(conv.sub, [assistantRecord(work), ...handbackRecords(handback)]);
    await stop();
    assert.deepEqual(events(), ["session_start", postCallEventId(work), postCallEventId(handback), "session_end"]);
    for (const body of bodies()) assertIngestionContract(body);
    assert.equal(bodies().at(-1).outgoing_message.body, REPORT);
  });

  it("sends a closing message written after the hook started before the end", async () => {
    const { conv, box, sid, events, stop } = await startedSubagent();
    const [handback, closing] = [msgId(), msgId()];
    append(conv.sub, handbackRecords(handback));
    const stopping = stop();
    await pollUntil(() => existsSync(join(box.stateDir, `subagent-ends-${sid}.json`)), "SubagentStop waiting");
    append(conv.sub, [assistantRecord(closing)]);
    await stopping;
    assert.deepEqual(events(), ["session_start", postCallEventId(handback), postCallEventId(closing), "session_end"]);
  });

  it("leaves the child open when a prompt follows the hand-back, until its next stop", async () => {
    const { conv, box, events, stop } = await startedSubagent();
    const [first, second] = [msgId(), msgId()];
    append(conv.sub, [...handbackRecords(first), resumeRecord("count again")]);
    // The resume's SubagentStart ran before SubagentStop marked the child ended.
    await run(agentHook(conv, "SubagentStart"), box.env);
    await stop();
    assert.deepEqual(events(), ["session_start"]);
    append(conv.sub, handbackRecords(second));
    await stop();
    assert.deepEqual(events(), ["session_start", postCallEventId(first), postCallEventId(second), "session_end"]);
  });

  it("a resume that starts while SubagentStop waits is not closed by it", async () => {
    const { conv, box, sid, events, stop } = await startedSubagent();
    const [first, second] = [msgId(), msgId()];
    append(conv.sub, [...handbackRecords(first), resumeRecord("count again")]);
    const stopping = stop();
    await pollUntil(() => existsSync(join(box.stateDir, `subagent-ends-${sid}.json`)), "SubagentStop waiting");
    await run(agentHook(conv, "SubagentStart"), box.env);
    await stopping;
    assert.equal(events().at(-1), "session_start", "open, with no end after the resume's start");
    append(conv.sub, handbackRecords(second));
    await stop();
    assert.deepEqual(
      events().filter((e) => e !== "session_start"),
      [postCallEventId(first), postCallEventId(second), "session_end"],
    );
  });

  for (const late of [false, true]) {
    const when = late ? "written after the hook found the final text" : "on disk when the hook starts";
    it(`leaves the child open when Claude Code demands the hand-back the subagent left out, ${when}`, async () => {
      const { conv, box, sid, bodies, events, stop } = await startedSubagent();
      const [text, handback] = [msgId(), msgId()];
      // The record as 2.1.358 writes it: a meta record that names no origin.
      const demand = {
        ...userRecord(
          "[handback-send-enforce] Your report has not been delivered. Call SubagentHandback({message: <your full report>}) now; the call ends your run.",
        ),
        isMeta: true,
      };
      append(conv.sub, late ? [assistantRecord(text)] : [assistantRecord(text), demand]);
      const stopping = stop(`turn ${text}`);
      if (late) {
        await pollUntil(() => existsSync(join(box.stateDir, `subagent-ends-${sid}.json`)), "SubagentStop at work");
        append(conv.sub, [demand]);
      }
      await stopping;
      assert.deepEqual(events(), ["session_start"]);
      append(conv.sub, handbackRecords(handback));
      await stop();
      assert.deepEqual(events(), ["session_start", postCallEventId(text), postCallEventId(handback), "session_end"]);
      assert.equal(bodies().at(-1).outgoing_message.body, REPORT);
    });
  }

  it("a resumed subagent that ends in plain text reports it, not its earlier hand-back, on a retry too", async () => {
    const { conv, box, bodies, stop } = await startedSubagent();
    const [first, second] = [msgId(), msgId()];
    append(conv.sub, handbackRecords(first));
    await stop();
    append(conv.sub, [resumeRecord("the capital of France?")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    append(conv.sub, [assistantRecord(second)]);
    capture.fail((b) => b.event_type === "session_end" && b.session_id === bodies()[0].session_id);
    await stop(`turn ${second}`);
    const reports = () => bodies().filter((b) => b.event_type === "session_end").map((b) => b.outgoing_message.body);
    assert.deepEqual(reports(), [REPORT], "the second end's POST failed");
    // The retry reads the transcript, which holds the next resume's prompt.
    append(conv.sub, [resumeRecord("and of Italy?")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    assert.deepEqual(reports(), [REPORT, `turn ${second}`]);
  });

  it("a resumed subagent whose last turn never reaches the disk reports the hook's text, not its earlier hand-back", async () => {
    const { conv, box, bodies, stop } = await startedSubagent();
    append(conv.sub, handbackRecords(msgId()));
    await stop();
    append(conv.sub, [resumeRecord("the capital of France?")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    await stop("Paris");
    const reports = bodies().filter((b) => b.event_type === "session_end").map((b) => b.outgoing_message.body);
    assert.deepEqual(reports, [REPORT, "Paris"]);
  });

  /** The hand-back's PostToolUse, which Claude Code runs after SubagentStop. */
  const handbackHook = (conv, id) =>
    agentHook(conv, "PostToolUse", {
      tool_name: "SubagentHandback",
      tool_use_id: `toolu_${id}`,
      tool_input: { message: REPORT },
      tool_response: "Report delivered.",
    });
  const isBefore = (a, b) => assert.ok(Date.parse(a.timestamp) < Date.parse(b.timestamp), `${a.timestamp} < ${b.timestamp}`);

  it("the hand-back's own tool call reaches the server before the end, and is dated before it", async () => {
    const { conv, box, sid, bodies, events, stop } = await startedSubagent();
    const id = msgId();
    append(conv.sub, handbackRecords(id));
    const stopping = stop();
    await pollUntil(() => existsSync(join(box.stateDir, `subagent-ends-${sid}.json`)), "SubagentStop at work");
    await run(handbackHook(conv, id), box.env);
    await stopping;
    assert.deepEqual(events(), ["session_start", postCallEventId(id), "tool_call", "session_end"]);
    isBefore(bodies().at(-2), bodies().at(-1));
  });

  it("a tool event sent after the end is dated before it and starts nothing", async () => {
    const { conv, box, bodies, events, stop } = await startedSubagent();
    const id = msgId();
    append(conv.sub, handbackRecords(id));
    await stop();
    await run(handbackHook(conv, id), box.env);
    await run(agentHook(conv, "PostToolUse", toolUse()), box.env);
    assert.deepEqual(events(), ["session_start", postCallEventId(id), "session_end", "tool_call", "tool_call"]);
    const end = bodies()[2];
    for (const late of bodies().slice(3)) isBefore(late, end);
  });

  it("ends the child when only a queued notification follows the hand-back", async () => {
    const { conv, events, stop } = await startedSubagent();
    const handback = msgId();
    append(conv.sub, [...handbackRecords(handback), queuedNotification()]);
    await stop();
    assert.deepEqual(events(), ["session_start", postCallEventId(handback), "session_end"]);
  });
});

describe("a subagent that was interrupted", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  // The records 2.1.358 ends an interrupted subagent's transcript with.
  const markerRecord = () => userRecord([{ type: "text", text: "[Request interrupted by user for tool use]" }]);
  const cutOff = (id) => {
    const call = assistantRecord(id);
    call.message.content.push({ type: "tool_use", id: `toolu_${id}`, name: "Bash", input: { command: "sleep 40" } });
    const result = userRecord([{ type: "tool_result", tool_use_id: `toolu_${id}`, content: "stopped", is_error: true }]);
    return [call, { ...result, toolCallEnded: "stopped_during_run" }];
  };

  /** A subagent at work, and what its child session has received so far. */
  async function working() {
    const conv = conversation();
    const box = machine(capture.port);
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    const child = _subagentChildSessionId(sid, conv.agent);
    append(conv.sub, [userRecord("count the files")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    const bodies = () => ofSession(ofConversation(capture.accepted(), conv), child);
    const events = () => bodies().map((b) => (b.event_type === "post_call" ? b.id : b.event_type));
    const hook = (name, extra) => run(rootHook(conv, name, extra), box.env);
    return { conv, box, sid, child, bodies, events, hook };
  }
  const INTERRUPT = { source: "user", reason: "stop", via: "client" };

  for (const [name, extra] of [
    ["Interrupt", INTERRUPT],
    ["Stop", {}],
    ["SessionEnd", { reason: "other" }],
  ]) {
    it(`is ended by the parent's ${name}, after its last call, once`, async () => {
      const { conv, bodies, events, hook } = await working();
      const id = msgId();
      const marker = markerRecord();
      append(conv.sub, [...cutOff(id), marker]);
      await hook(name, extra);
      const ended = ["session_start", postCallEventId(id), "session_end"];
      assert.deepEqual(events(), ended);
      await hook("Stop");
      assert.deepEqual(events(), ended, "not again by a later hook");
      const end = bodies().at(-1);
      assertIngestionContract(end);
      assert.equal(end.end_reason, "interrupted");
      assert.equal(end.timestamp, marker.timestamp);
      assert.equal(end.agent_role, conv.agentType);
      assert.equal("outgoing_message" in end, false, "it reported nothing");
    });
  }

  it("is ended by the Interrupt hook although its marker is written after the hook started", async () => {
    const { conv, box, sid, events, hook } = await working();
    const [id, spawn] = [msgId(), msgId()];
    append(conv.sub, cutOff(id));
    // The parent's stopped Agent call, which the hook records just before it
    // looks at the subagents.
    append(conv.parent, [...cutOff(spawn), markerRecord()]);
    const interrupting = hook("Interrupt", INTERRUPT);
    await pollUntil(() => existsSync(join(box.stateDir, `tool-calls-${sid}.json`)), "the hook at work");
    append(conv.sub, [markerRecord()]);
    await interrupting;
    assert.deepEqual(events(), ["session_start", postCallEventId(id), "session_end"]);
  });

  it("is not a background subagent that runs on, which its own SubagentStop ends", async () => {
    const { conv, box, bodies, events, hook } = await working();
    const id = msgId();
    append(conv.sub, [assistantRecord(id)]);
    await hook("Interrupt", INTERRUPT);
    await hook("Stop");
    assert.deepEqual(events(), ["session_start"]);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${id}` }), box.env);
    assert.deepEqual(events(), ["session_start", postCallEventId(id), "session_end"]);
    assert.equal("end_reason" in bodies().at(-1), false);
  });

  it("is not one that was resumed since", async () => {
    const { conv, events, hook } = await working();
    append(conv.sub, [...cutOff(msgId()), markerRecord(), resumeRecord("go on")]);
    await hook("Stop");
    assert.deepEqual(events(), ["session_start"]);
  });

  /**
   * Another interrupted subagent that has started: ``agent``, with its files
   * beside those of ``parent``'s conversation. Returns its child session id.
   */
  function interruptedSubagent({ agent, agentType, parent, sid, stateDir }) {
    const subagents = join(parent.replace(/\.jsonl$/, ""), "subagents");
    mkdirSync(subagents, { recursive: true });
    append(join(subagents, `agent-${agent}.jsonl`), [...cutOff(msgId()), markerRecord()]);
    writeFileSync(join(subagents, `agent-${agent}.meta.json`), JSON.stringify({ agentType }));
    const child = _subagentChildSessionId(sid, agent);
    writeFileSync(join(stateDir, `started-${child}.txt`), now());
    return child;
  }
  /** How many ends the server accepted for each of ``children``. */
  const endCounts = (children) => children.map((child) => ofSession(capture.accepted(), child, "session_end").length);

  it("is ended once when two hooks find it at the same moment", async () => {
    const { conv, box, sid } = await working();
    // Ten of them, each found by both processes at one agreed time.
    const found = Array.from({ length: 10 }, (_, i) => {
      const parent = join(conv.dir, `a${i}.jsonl`);
      return { parent, child: interruptedSubagent({ agent: `a${i}`, agentType: conv.agentType, parent, sid, stateDir: box.stateDir }) };
    });
    const subagentModule = new URL("../hooks/scripts/claude_code/subagent.mjs", import.meta.url).href;
    const hookScript = `
      import { oweInterruptedSubagentEnds, sendOwedSubagentEnds } from ${JSON.stringify(subagentModule)};
      const [sid, parents, start, server] = JSON.parse(process.argv[1]);
      const session = { outerSessionId: sid, basePayload: { session_id: sid }, agentName: "a", identityUser: "u", identityHostname: "h" };
      for (const [i, parentTranscript] of parents.entries()) {
        while (Date.now() < start + i * 100);
        await oweInterruptedSubagentEnds({ outerSessionId: sid, parentTranscript });
        await sendOwedSubagentEnds({ cfg: { server, token: "tok_test" }, ...session });
      }`;
    // Late enough that both processes have loaded.
    const args = [sid, found.map(({ parent }) => parent), Date.now() + 1500, box.env.FLIGHTDECK_SERVER];
    const hook = () =>
      promisify(execFile)(process.execPath, ["--input-type=module", "-e", hookScript, JSON.stringify(args)], {
        env: box.env,
        timeout: 20_000,
      });
    await Promise.all([hook(), hook()]);
    assert.deepEqual(endCounts(found.map(({ child }) => child)), found.map(() => 1));
  });

  for (const [moment, call, sent, next, extra] of [
    ["has owed the end and not left the marker", { fn: "renameSync", part: "subagent-ends-", done: true }, 0, "Stop", {}],
    ["has left the marker", { fn: "writeFileSync", part: "subagent-ended-", done: true }, 0, "SessionEnd", { reason: "other" }],
    ["has sent the end and not noted it", { fn: "unlinkSync", part: "subagent-ends-" }, 1, "Stop", {}],
  ]) {
    it(`is ended by the next ${next} when the hook that found it is killed once it ${moment}`, async () => {
      const { conv, box, child, bodies, hook } = await working();
      const marker = markerRecord();
      append(conv.sub, [...cutOff(msgId()), marker]);
      const killed = await runScript(JSON.stringify(rootHook(conv, "Stop")), signalledAt(box.env, call));
      assert.notEqual(killed.code, 0, "the hook was killed");
      assert.deepEqual(endCounts([child]), [sent]);
      await hook(next, extra);
      await hook("Stop");
      const ends = ofSession(bodies(), child, "session_end");
      assert.equal(ends.length, sent + 1);
      // A copy is the same event, which the workers store once.
      for (const end of ends) {
        assertIngestionContract(end);
        assert.equal(end.id, subagentEndEventId(child, marker.timestamp));
        assert.equal(end.timestamp, marker.timestamp);
        assert.equal(end.end_reason, "interrupted");
      }
    });
  }

  // Where the hook that finds an interrupted subagent is stopped or killed.
  const UNMARKED = ["has owed the end and not left the marker", { fn: "mkdirSync", part: "subagent-ends-", nth: 2 }];
  const TAKEN = ["has taken the end to send it", { fn: "linkSync", part: "emitted-" }];

  /**
   * Run SessionEnd while the hook ``event``, which holds the end of the
   * subagent of ``session`` (working()), stands still at ``call``, and send
   * that hook ``signal`` once the worker has passed the end over.
   */
  async function heldUnderSessionEnd(t, { conv, box, sid, child, hook }, event, call, signal) {
    const other = interruptedSubagent({ agent: "b1", agentType: conv.agentType, parent: conv.parent, sid, stateDir: box.stateDir });
    const standing = runScript(JSON.stringify(event), signalledAt(box.env, { ...call, signal: "SIGSTOP" }));
    const holder = await stands(t, box.env);
    const ending = hook("SessionEnd", { reason: "other" });
    // The worker sends the other subagent's end in the same pass.
    await pollUntil(() => endCounts([child, other]).includes(1), "the worker's first end");
    assert.deepEqual(endCounts([child, other]).sort(), [0, 1]);
    process.kill(holder, signal);
    const [{ code }] = await Promise.all([standing, ending]);
    assert.equal(code === 0, signal === "SIGCONT", "the hook went on, or was killed");
    assert.deepEqual(endCounts([child, other]), [1, 1]);
  }

  for (const [moment, call] of [UNMARKED, TAKEN]) {
    for (const [fate, signal] of [
      ["is ended by the SessionEnd worker when the hook that found it is killed under it", "SIGKILL"],
      ["is ended once when the hook that found it goes on under the SessionEnd worker", "SIGCONT"],
    ]) {
      it(`${fate}, once it ${moment}`, async (t) => {
        const session = await working();
        append(session.conv.sub, [...cutOff(msgId()), markerRecord()]);
        await heldUnderSessionEnd(t, session, rootHook(session.conv, "Stop"), call, signal);
      });
    }
  }

  // An end without the marker is dropped by the flush that takes it. Here
  // that happens right after the worker's look at the subagents, which
  // passed this one over because its end was held.
  for (const dropper of ["the worker itself", "another hook"]) {
    it(`is ended by the SessionEnd worker when the hook that found it is killed before the marker and ${dropper} drops the end`, async (t) => {
      const { conv, box, sid, events } = await working();
      const id = msgId();
      append(conv.sub, [...cutOff(id), markerRecord()]);
      const stoppedAt = (event, call) => runScript(JSON.stringify(event), signalledAt(box.env, { ...call, signal: "SIGSTOP" }));

      const finding = stoppedAt(rootHook(conv, "Stop"), UNMARKED[1]);
      const finder = await stands(t, box.env);
      const kill = async () => {
        process.kill(finder, "SIGKILL");
        await finding;
      };
      let flush;
      let flushing;
      if (dropper === "another hook") {
        await kill();
        // It sends what is owed, and looks for no interrupted subagent.
        flushing = stoppedAt(rootHook(conv, "PostToolUse", toolUse()), TAKEN[1]);
        flush = await stands(t, box.env);
      }
      const ending = stoppedAt(rootHook(conv, "SessionEnd", { reason: "other" }), { fn: "rmdirSync", part: "subagent-ends-", nth: 2, done: true });
      const worker = await stands(t, box.env);
      if (flush) {
        process.kill(flush, "SIGCONT");
        await flushing;
        assert.equal(existsSync(join(box.stateDir, `subagent-ends-${sid}.json`)), false, "dropped");
        assert.deepEqual(events(), ["session_start", postCallEventId(id)]);
      } else {
        await kill();
      }
      process.kill(worker, "SIGCONT");
      await ending;
      assert.deepEqual(events(), ["session_start", postCallEventId(id), "session_end"]);
    });
  }

  it("beside one that stopped by itself, whose SubagentStop is killed under the SessionEnd worker, leaves neither open", async (t) => {
    const session = await working();
    const id = msgId();
    append(session.conv.sub, [assistantRecord(id)]);
    const stop = { agent_transcript_path: session.conv.sub, last_assistant_message: `turn ${id}` };
    await heldUnderSessionEnd(t, session, agentHook(session.conv, "SubagentStop", stop), TAKEN[1], "SIGKILL");
    assert.deepEqual(session.events(), ["session_start", postCallEventId(id), "session_end"]);
  });

  it("keeps its reason when the end's POST fails, and can be resumed", async () => {
    const { conv, box, child, bodies, events, hook } = await working();
    const [first, second] = [msgId(), msgId()];
    append(conv.sub, [...cutOff(first), markerRecord()]);
    capture.fail((b) => b.event_type === "session_end" && b.session_id === child);
    await hook("Interrupt", INTERRUPT);
    assert.deepEqual(events(), ["session_start", postCallEventId(first)]);
    await hook("Stop");
    assert.equal(bodies().at(-1).end_reason, "interrupted");
    append(conv.sub, [resumeRecord("go on")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    assert.equal(bodies().at(-1).incoming_message.body, `${RESUME_PREFIX}go on`);
    append(conv.sub, [assistantRecord(second)]);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${second}` }), box.env);
    assert.deepEqual(events(), [
      ...["session_start", postCallEventId(first), "session_end"],
      ...["session_start", postCallEventId(second), "session_end"],
    ]);
    assert.equal("end_reason" in bodies().at(-1), false);
  });
});

// SubagentStop records two things before it does any work: the end it owes
// and the ended marker. Claude Code can kill it between the two.
describe("a SubagentStop killed as it records that the subagent ended", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  /** A subagent that made one call and stopped, with the hook that says so killed at ``point`` (a hook environment of the one given). */
  async function killedStop(point) {
    const conv = conversation();
    const box = machine(capture.port);
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    const child = _subagentChildSessionId(sid, conv.agent);
    append(conv.sub, [userRecord("count the files")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    const id = msgId();
    append(conv.sub, [assistantRecord(id)]);
    const stop = agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${id}` });
    const killed = await runScript(JSON.stringify(stop), point(box.env));
    assert.notEqual(killed.code, 0, "the hook was killed");
    const bodies = () => ofSession(ofConversation(capture.accepted(), conv), child);
    const events = () => bodies().map((b) => (b.event_type === "post_call" ? b.id : b.event_type));
    assert.deepEqual(events(), ["session_start"]);
    return { conv, box, child, call: postCallEventId(id), bodies, events };
  }
  const atTheFirst = (env) => killedOnceMade(env, /subagent-(ended|ends)-[\w-]+\.(txt|json)$/);
  const atTheSecond = (env) => signalledAt(env, { fn: "writeFileSync", part: "subagent-ended-", done: true });

  for (const [moment, point] of [
    ["the first of the two", atTheFirst],
    ["both", atTheSecond],
  ]) {
    for (const [next, extra] of [
      ["Stop", {}],
      ["SessionEnd", { reason: "other" }],
    ]) {
      it(`once it has ${moment}: the next ${next} sends the end, once`, async () => {
        const { conv, box, child, call, bodies, events } = await killedStop(point);
        await run(rootHook(conv, next, extra), box.env);
        await run(rootHook(conv, "Stop"), box.env);
        assert.deepEqual(events(), ["session_start", call, "session_end"]);
        const end = bodies().at(-1);
        assertIngestionContract(end);
        assert.equal(end.id, subagentEndEventId(child, end.timestamp));
        // The marker keeps a late hook of the execution from starting it again.
        assert.ok(existsSync(join(box.stateDir, `subagent-ended-${child}.txt`)), "marked as ended");
      });
    }

    it(`once it has ${moment}: a resume follows the end`, async () => {
      const { conv, box, call, events } = await killedStop(point);
      const again = msgId();
      append(conv.sub, [resumeRecord("count again")]);
      await run(agentHook(conv, "SubagentStart"), box.env);
      assert.deepEqual(events(), ["session_start", call, "session_end", "session_start"]);
      append(conv.sub, [assistantRecord(again)]);
      const stop = { agent_transcript_path: conv.sub, last_assistant_message: `turn ${again}` };
      await run(agentHook(conv, "SubagentStop", stop), box.env);
      assert.deepEqual(events().slice(4), [postCallEventId(again), "session_end"]);
    });
  }

  it("a resume that did not wait for the hook that took the end over is not closed by it, though its flush fails", async (t) => {
    const { conv, box, child, call, events } = await killedStop(atTheFirst);
    // That hook has left the marker and is about to send the call.
    const flushing = runScript(
      JSON.stringify(rootHook(conv, "Stop")),
      signalledAt(box.env, { fn: "linkSync", part: "emitted-", signal: "SIGSTOP" }),
    );
    const flush = await stands(t, box.env);
    append(conv.sub, [resumeRecord("count again")]);
    await run(agentHook(conv, "SubagentStart"), box.env);
    assert.deepEqual(events(), ["session_start", "session_start"], "the resume waited as long as it does, and went ahead");
    capture.fail((b) => b.id === call);
    process.kill(flush, "SIGCONT");
    await flushing;
    // The old end is dropped: the resume's start has re-attached the child.
    await run(rootHook(conv, "Stop"), box.env);
    assert.deepEqual(events(), ["session_start", "session_start", call]);
    assert.equal(existsSync(join(box.stateDir, `subagent-ended-${child}.txt`)), false, "it runs on");
    const again = msgId();
    append(conv.sub, [assistantRecord(again)]);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${again}` }), box.env);
    assert.deepEqual(events().slice(3), [postCallEventId(again), "session_end"]);
  });
});

describe("a SubagentStop with an empty agent_type", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  /** Stops a subagent without a type; returns the events its child got. */
  async function stopUntyped({ started, transcript }) {
    const conv = conversation("");
    const box = machine(capture.port);
    await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
    const [sid] = rootStarts(ofConversation(capture.accepted(), conv)).map((b) => b.session_id);
    if (started) await run(agentHook(conv, "SubagentStart"), box.env);
    const id = msgId();
    if (transcript) append(conv.sub, [assistantRecord(id)]);
    else rmSync(conv.sub);
    await run(agentHook(conv, "SubagentStop", { agent_transcript_path: conv.sub, last_assistant_message: `turn ${id}` }), box.env);
    const child = _subagentChildSessionId(sid, conv.agent);
    return {
      events: ofSession(capture.accepted(), child).map((b) => b.event_type),
      state: readdirSync(box.stateDir).filter((name) => name.includes(child) || name.startsWith("subagent-ends-")),
    };
  }

  it("sends nothing when the subagent never started and has no transcript", async () => {
    assert.deepEqual(await stopUntyped({ started: false, transcript: false }), { events: [], state: [] });
  });

  it("still ends a subagent that started, or whose transcript exists", async () => {
    const started = await stopUntyped({ started: true, transcript: false });
    assert.deepEqual(started.events, ["session_start", "session_end"]);
    const written = await stopUntyped({ started: false, transcript: true });
    assert.deepEqual(written.events, ["post_call", "session_end"]);
  });
});

describe("refusals that are not for good", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  for (const [label, fault] of [
    ["a 400 that is not ingestion's own (a proxy's)", { status: 400, body: "<html>400 Bad Request</html>", contentType: "text/html" }],
    [
      "ingestion's clock-skew refusal of a recent turn",
      { status: 400, body: JSON.stringify({ error: "timestamp out of allowed clock-skew window; check sensor host clock" }) },
    ],
  ]) {
    it(`${label} is a failed POST: the next hook sends the turn again`, async () => {
      const conv = conversation();
      const box = machine(capture.port);
      const m1 = msgId();
      await run(rootHook(conv, "SessionStart", { source: "startup" }), box.env);
      append(conv.parent, [assistantRecord(m1)]);
      capture.fail((b) => b.event_type === "post_call" && b.id === postCallEventId(m1), fault);
      await run(rootHook(conv, "Stop"), box.env);
      await run(rootHook(conv, "Stop"), box.env);
      assert.equal(callsOf(capture.attempts(), m1).length, 2);
      assert.equal(callsOf(capture.accepted(), m1).length, 1);
    });
  }

  it("a clock-skew refusal is for good only once the event is older than ingestion's past window", () => {
    const now = Date.parse("2026-11-02T12:00:00Z");
    const skew = { accepted: false, retryable: false, status: 400, clockSkew: true };
    const invalid = { accepted: false, retryable: false, status: 400, clockSkew: false };
    const recent = new Date(now - 60_000).toISOString();
    const stale = new Date(now - INGESTION_MAX_PAST_MS - 60_000).toISOString();
    assert.equal(refusedForGood(skew, recent, now), false);
    assert.equal(refusedForGood(skew, stale, now), true);
    assert.equal(refusedForGood(invalid, recent, now), true);
    assert.equal(refusedForGood({ ...invalid, retryable: true }, recent, now), false);
    assert.equal(refusedForGood({ ...invalid, accepted: true }, recent, now), false);
  });
});
