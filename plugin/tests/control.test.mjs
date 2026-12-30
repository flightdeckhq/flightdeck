// claude_code/control.mjs: how a directive becomes a stopped session, a
// budget notice and the events it owes, and the gate's decision.

import "./clean_env.mjs";
import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { appendFileSync, mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { randomUUID } from "node:crypto";

import {
  GATE_FLAG,
  GATE_POLL_IDLE_MS,
  eventsForDirective,
  finishControl,
  gateDecision,
  recordDirective,
  sendPendingControlEvents,
  stopMessage,
} from "../hooks/scripts/claude_code/control.mjs";
import { setLog } from "../hooks/scripts/core/log.mjs";
import { setDirectiveSink } from "../hooks/scripts/core/poster.mjs";
import { _subagentChildSessionId } from "../hooks/scripts/claude_code/subagent.mjs";
import { readControlState, stateDir, updateControlState } from "../hooks/scripts/core/state.mjs";
import {
  assertIngestionContract,
  hookEnv,
  killedOnceMade,
  pollUntil,
  runScript,
  signalledAt,
  stands,
  startFaultyServer,
} from "./contract_harness.mjs";

let root;
let savedData;
before(() => {
  root = mkdtempSync(join(tmpdir(), "fd-control-"));
  savedData = process.env.CLAUDE_PLUGIN_DATA;
});
after(() => {
  if (savedData === undefined) delete process.env.CLAUDE_PLUGIN_DATA;
  else process.env.CLAUDE_PLUGIN_DATA = savedData;
  rmSync(root, { recursive: true, force: true });
});
beforeEach(() => {
  process.env.CLAUDE_PLUGIN_DATA = join(root, randomUUID());
});

const base = { session_id: "s", agent_id: "a", flavor: "claude-code", model: "claude-opus-5-5" };
const recentPoll = () => updateControlState("s1", (s) => ({ ...s, lastPollAt: new Date().toISOString() }));

describe("recordDirective", () => {
  it("does nothing with enforcement off", () => {
    recordDirective(false, "s1", { id: "d1", action: "shutdown", reason: "operator" });
    assert.deepEqual(readControlState("s1"), {});
  });

  it("stops the session on a shutdown and keeps its events pending, once per directive id", () => {
    const d = { id: "d1", action: "shutdown", reason: "manual stop" };
    recordDirective(true, "s1", d);
    recordDirective(true, "s1", d);
    const state = readControlState("s1");
    assert.equal(state.stopped.reason, "manual stop");
    assert.equal(state.pending.length, 1);
    assert.deepEqual(state.applied, ["d1"]);
  });

  it("turns a warn and a degrade into notices for the user", () => {
    recordDirective(true, "s1", { id: "w", action: "warn", reason: "token_budget_warning" });
    recordDirective(true, "s1", { id: "g", action: "degrade", reason: "token_budget_degrade", degrade_to: "claude-haiku-5-5" });
    const state = readControlState("s1");
    assert.equal(state.stopped, undefined);
    assert.equal(state.notices.length, 2);
    assert.match(state.notices[1], /\/model \(claude-haiku-5-5\)/);
  });

  it("is not undone by another hook's update that began before the directive arrived", () => {
    updateControlState("s1", (state) => {
      recordDirective(true, "s1", { id: "d1", action: "shutdown", reason: "manual stop" });
      return { ...state, lastPollAt: new Date().toISOString() };
    });
    const state = readControlState("s1");
    assert.equal(state.stopped?.reason, "manual stop");
    assert.ok(state.lastPollAt, "nor does it undo that update");
  });

  it("is read after a line that was cut short, which is skipped", () => {
    recordDirective(true, "s1", { id: "w", action: "warn" });
    // A full disk, or a hook killed as it wrote.
    appendFileSync(join(stateDir(), "directives-s1.jsonl"), '{"key":"cut","owed":{"id":"g","act');
    assert.deepEqual(readControlState("s1").pending.map((d) => d.id), ["w"]);
    recordDirective(true, "s1", { id: "d", action: "shutdown", reason: "manual stop" });
    const state = readControlState("s1");
    assert.equal(state.stopped?.reason, "manual stop");
    assert.deepEqual(state.pending.map((d) => d.id), ["w", "d"]);
    recentPoll();
    recordDirective(true, "s1", { id: "g2", action: "degrade" });
    assert.deepEqual(readControlState("s1").pending.map((d) => d.id), ["w", "d", "g2"]);
  });

  it("applies each directive once, whatever is left of the ones before it", () => {
    recordDirective(true, "s1", { id: "w", action: "warn" });
    recentPoll();
    recentPoll();
    recordDirective(true, "s1", { id: "g", action: "degrade" });
    assert.deepEqual(readControlState("s1").pending.map((d) => d.id), ["w", "g"]);
    recentPoll();
    // The daily prune can take the directives' file and leave the state's.
    rmSync(join(stateDir(), "directives-s1.jsonl"));
    recordDirective(true, "s1", { id: "d", action: "shutdown" });
    const state = readControlState("s1");
    assert.deepEqual(state.pending.map((d) => d.id), ["w", "g", "d"]);
    assert.equal(state.notices.length, 2);
    assert.ok(state.stopped);
  });
});

describe("eventsForDirective", () => {
  it("acknowledges a stop and ends the session", () => {
    const events = eventsForDirective({ action: "shutdown", reason: "manual" }, base);
    assert.deepEqual(events.map((e) => e.event_type), ["directive_result", "session_end"]);
    assert.equal(events[0].directive_status, "acknowledged");
    assert.equal(events[1].close_reason, "directive_shutdown");
  });

  it("adds a policy_block for a budget stop, with the policy_decision ingestion requires", () => {
    const events = eventsForDirective({ action: "shutdown", reason: "token_budget_exceeded" }, base);
    assert.deepEqual(events.map((e) => e.event_type), ["directive_result", "policy_block", "session_end"]);
    const decision = events[1].policy_decision;
    for (const field of ["policy_id", "scope", "decision", "reason"]) assert.ok(decision[field], field);
    assert.equal(decision.decision, "block");
  });

  it("reports a warn, and a degrade as advisory with its acknowledgement", () => {
    assert.deepEqual(eventsForDirective({ action: "warn", reason: "token_budget_warning" }, base).map((e) => e.event_type), ["policy_warn"]);
    const degrade = eventsForDirective({ action: "degrade", reason: "token_budget_degrade", degrade_to: "claude-haiku-5-5" }, base);
    assert.deepEqual(degrade.map((e) => e.event_type), ["policy_degrade", "directive_result"]);
    assert.equal(degrade[0].to_model, "claude-haiku-5-5");
    assert.equal(degrade[0].from_model, "claude-opus-5-5");
    assert.equal(degrade[1].result.advisory, true);
  });

  it("refuses a custom directive and ignores a policy update", () => {
    const [custom] = eventsForDirective({ action: "custom" }, base);
    assert.equal(custom.directive_status, "error");
    assert.deepEqual(eventsForDirective({ action: "policy_update" }, base), []);
  });
});

describe("gateDecision", () => {
  const cfg = { enforcement: true, server: "http://127.0.0.1:9", token: "t" };

  it("lets everything through with enforcement off", async () => {
    recordDirective(true, "s1", { id: "d", action: "shutdown" });
    assert.equal(await gateDecision({ cfg: { ...cfg, enforcement: false }, hookName: "PreToolUse", sessionIds: ["s1"] }), null);
  });

  it("denies a stopped session's tool calls and ends the turn, and blocks its prompts", async () => {
    recordDirective(true, "s1", { id: "d", action: "shutdown", reason: "token_budget_exceeded" });
    const tool = await gateDecision({ cfg, hookName: "PreToolUse", sessionIds: ["s1"] });
    assert.equal(tool.continue, false);
    assert.equal(tool.hookSpecificOutput.permissionDecision, "deny");
    assert.equal(tool.stopReason, stopMessage("token_budget_exceeded"));
    const prompt = await gateDecision({ cfg, hookName: "UserPromptSubmit", sessionIds: ["s1"] });
    assert.deepEqual(prompt, { decision: "block", reason: stopMessage("token_budget_exceeded") });
  });

  it("stops a subagent's hook when its parent session is stopped", async () => {
    recordDirective(true, "parent", { id: "d", action: "shutdown" });
    const out = await gateDecision({ cfg, hookName: "PreToolUse", sessionIds: ["parent", "child"] });
    assert.equal(out.continue, false);
  });

  it("shows budget notices once, and not to a stop-only gate", async () => {
    recentPoll();
    recordDirective(true, "s1", { id: "w", action: "warn" });
    assert.equal(await gateDecision({ cfg, hookName: "PreToolUse", sessionIds: ["s1"], stopOnly: true }), null);
    const first = await gateDecision({ cfg, hookName: "PreToolUse", sessionIds: ["s1"] });
    assert.match(first.systemMessage, /warning threshold/);
    assert.equal("decision" in first, false);
    assert.equal(await gateDecision({ cfg, hookName: "PreToolUse", sessionIds: ["s1"] }), null);
  });

  it("answers a prompt with a decision only for a stopped session, since Claude Code blocks on one", async () => {
    recentPoll();
    assert.equal(await gateDecision({ cfg, hookName: "UserPromptSubmit", sessionIds: ["s1"] }), null);
    recordDirective(true, "s1", { id: "g", action: "degrade", degrade_to: "claude-haiku-5-5" });
    const notice = await gateDecision({ cfg, hookName: "UserPromptSubmit", sessionIds: ["s1"] });
    assert.deepEqual(Object.keys(notice), ["systemMessage"]);
  });

  it("polls the heartbeat for a pending stop when the session has been quiet, and allows when the server is down", async () => {
    let heartbeats = 0;
    const server = createServer((req, res) => {
      req.resume();
      req.on("end", () => {
        heartbeats += 1;
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "ok", directive: { id: "hb1", action: "shutdown", reason: "operator" } }));
      });
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    setDirectiveSink((sid, d) => recordDirective(true, sid, d));
    try {
      const live = { ...cfg, server: `http://127.0.0.1:${server.address().port}` };
      const out = await gateDecision({ cfg: live, hookName: "PreToolUse", sessionIds: ["s1"] });
      assert.equal(out.continue, false);
      assert.equal(heartbeats, 1);
      // Within the idle window the gate does not poll again.
      await gateDecision({ cfg: live, hookName: "PreToolUse", sessionIds: ["s2"], now: Date.now() });
      await gateDecision({ cfg: live, hookName: "PreToolUse", sessionIds: ["s2"], now: Date.now() + GATE_POLL_IDLE_MS / 2 });
      assert.equal(heartbeats, 2);
      // An unreachable server fails open.
      assert.equal(await gateDecision({ cfg, hookName: "PreToolUse", sessionIds: ["s3"] }), null);
    } finally {
      setDirectiveSink(null);
      server.closeAllConnections();
      server.close();
    }
  });
});

describe("sendPendingControlEvents", () => {
  it("sends the owed events once", async () => {
    const bodies = [];
    const server = createServer((req, res) => {
      let body = "";
      // Decode as one stream: per-chunk decoding splits multi-byte characters.
      req.setEncoding("utf8");
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        bodies.push(JSON.parse(body));
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end('{"status":"ok"}');
      });
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const cfg = { enforcement: true, server: `http://127.0.0.1:${server.address().port}`, token: "t" };
      recordDirective(true, "s1", { id: "d", action: "shutdown", reason: "manual" });
      await sendPendingControlEvents({ cfg, sessionId: "s1", basePayload: base });
      await sendPendingControlEvents({ cfg, sessionId: "s1", basePayload: base });
      assert.deepEqual(bodies.map((b) => b.event_type), ["directive_result", "session_end"]);
      assert.ok(readControlState("s1").stopped, "the stop stays in force after its events are sent");
      // At the session's end nothing more is owed; the state goes, and the
      // caller learns the session was stopped so it sends no other end.
      const ended = { stopped: true, owed: false, failed: false };
      assert.deepEqual(await finishControl({ cfg, sessionId: "s1", basePayload: base }), ended);
      assert.deepEqual(readControlState("s1"), {});
      assert.equal(bodies.length, 2);
      recordDirective(true, "s2", { id: "e", action: "shutdown" });
      assert.deepEqual(await finishControl({ cfg, sessionId: "s2", basePayload: base }), ended);
      assert.deepEqual(bodies.slice(2).map((b) => b.event_type), ["directive_result", "session_end"]);
      assert.deepEqual(await finishControl({ cfg, sessionId: "s3", basePayload: base }), { ...ended, stopped: false });
    } finally {
      server.closeAllConnections();
      server.close();
    }
  });
});

describe("the turn of a directive's events", () => {
  it("is the one the directive arrived in, on a second attempt too, and none for a record without one", async () => {
    const capture = await startFaultyServer();
    try {
      const cfg = { enforcement: true, server: `http://127.0.0.1:${capture.port}`, token: "t" };
      const warn = { action: "warn", reason: "token_budget_warning" };
      recordDirective(true, "s1", { id: "a", ...warn }, "prompt-1");
      // As an earlier plugin release recorded it.
      recordDirective(true, "s1", { id: "b", ...warn });
      capture.fail(() => true);
      for (const turn of ["prompt-2", "prompt-3"]) {
        await sendPendingControlEvents({ cfg, sessionId: "s1", basePayload: { ...base, turn_id: turn } });
      }
      assert.deepEqual(capture.attempts().map((b) => b.turn_id), ["prompt-1", undefined, "prompt-1"]);
      assert.deepEqual(readControlState("s1").pending, []);
    } finally {
      capture.server.closeAllConnections();
      capture.server.close();
    }
  });
});

describe("hostile or malformed directives", () => {
  it("bounds and cleans the text a directive carries, and ignores one without a string action", () => {
    recordDirective(true, "s1", { id: "h1", action: "degrade", degrade_to: "\u001b[31mmodel\u0007", reason: "r".repeat(500) });
    const state = readControlState("s1");
    assert.equal(state.pending[0].degrade_to, "[31mmodel");
    assert.equal(state.pending[0].reason, "");
    assert.doesNotMatch(state.notices[0], /[\x00-\x1f]/);
    recordDirective(true, "s2", { id: "h2", action: 7 });
    recordDirective(true, "s2", ["shutdown"]);
    recordDirective(true, "s2", null);
    assert.deepEqual(readControlState("s2"), {});
  });
});

describe("events the server did not accept", () => {
  it("go back to pending and are sent later, in order, none twice", async () => {
    const bodies = [];
    let refuseEnd = true;
    const server = createServer((req, res) => {
      let body = "";
      // Decode as one stream: per-chunk decoding splits multi-byte characters.
      req.setEncoding("utf8");
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        const event = JSON.parse(body);
        if (event.event_type === "session_end" && refuseEnd) {
          refuseEnd = false;
          res.writeHead(503);
          res.end();
          return;
        }
        bodies.push(event.event_type);
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end('{"status":"ok"}');
      });
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const cfg = { enforcement: true, server: `http://127.0.0.1:${server.address().port}`, token: "t" };
      recordDirective(true, "s1", { id: "b", action: "shutdown", reason: "token_budget_exceeded" });
      await sendPendingControlEvents({ cfg, sessionId: "s1", basePayload: base });
      assert.deepEqual(bodies, ["directive_result", "policy_block"]);
      assert.deepEqual(readControlState("s1").pending[0].sent, ["directive_result", "policy_block"]);
      await sendPendingControlEvents({ cfg, sessionId: "s1", basePayload: base });
      assert.deepEqual(bodies, ["directive_result", "policy_block", "session_end"]);
      assert.deepEqual(readControlState("s1").pending, []);
    } finally {
      server.closeAllConnections();
      server.close();
    }
  });
});

describe("the events of a directive, one by one", () => {
  const STOP = { id: "b", action: "shutdown", reason: "token_budget_exceeded" };
  const SKEW = '{"error":"timestamp out of allowed clock-skew window; check sensor host clock"}';

  /** ``run(send, capture)`` with a server to fail; ``send()`` sends what s1 owes and returns the lines it logged. */
  async function withServer(run) {
    const capture = await startFaultyServer();
    const cfg = { enforcement: true, server: `http://127.0.0.1:${capture.port}`, token: "t" };
    const send = async () => {
      const lines = [];
      setLog((line) => lines.push(line));
      try {
        await sendPendingControlEvents({ cfg, sessionId: "s1", basePayload: base });
      } finally {
        setLog(null);
      }
      return lines;
    };
    try {
      await run(send, capture);
    } finally {
      capture.server.closeAllConnections();
      capture.server.close();
    }
  }
  const types = (bodies) => bodies.map((b) => b.event_type);

  it("one the server refuses as invalid is not sent again and does not hold back the end", async () => {
    await withServer(async (send, capture) => {
      recordDirective(true, "s1", STOP);
      capture.fail((b) => b.event_type === "directive_result", { status: 400, times: Infinity });
      const lines = await send();
      assert.deepEqual(types(capture.attempts()), ["directive_result", "policy_block", "session_end"]);
      assert.deepEqual(types(capture.accepted()), ["policy_block", "session_end"]);
      assert.deepEqual(readControlState("s1").pending, [], "nothing is owed any more");
      assert.equal(lines.length, 1);
      assert.match(lines[0], /refused a directive_result event \(HTTP 400\); it is not sent again/);
      await send();
      assert.equal(capture.attempts().length, 3);
    });
  });

  it("one refused for its time stays owed, and goes out as a new event", async () => {
    await withServer(async (send, capture) => {
      recordDirective(true, "s1", STOP);
      capture.fail((b) => b.event_type === "directive_result", { status: 400, body: SKEW });
      await send();
      assert.deepEqual(types(capture.attempts()), ["directive_result"]);
      await send();
      assert.deepEqual(types(capture.accepted()), ["directive_result", "policy_block", "session_end"]);
      assert.notEqual(capture.attempts()[0].id, capture.accepted()[0].id);
    });
  });

  it("are dated a millisecond apart, in their order, in every send", async () => {
    await withServer(async (send, capture) => {
      recordDirective(true, "s1", STOP);
      capture.fail((b) => b.event_type === "policy_block", { times: 2 });
      for (let i = 0; i < 3; i++) await send();
      assert.deepEqual(types(capture.accepted()), ["directive_result", "policy_block", "session_end"]);
      const start = Date.parse(capture.accepted()[0].timestamp);
      assert.deepEqual(capture.accepted().map((b) => Date.parse(b.timestamp) - start), [0, 1, 2]);
      const blocks = capture.attempts().filter((b) => b.event_type === "policy_block");
      assert.equal(blocks.length, 3);
      assert.equal(new Set(blocks.map((b) => `${b.id} ${b.timestamp}`)).size, 1, "the same event each time");
    });
  });

  it("are said to be kept when a POST fails, not dropped", async () => {
    await withServer(async (send, capture) => {
      recordDirective(true, "s1", STOP);
      capture.fail((b) => b.event_type === "directive_result", { status: 503 });
      const lines = await send();
      assert.equal(lines.length, 1);
      assert.match(lines[0], /cannot reach http:\/\/127\.0\.0\.1:\d+: HTTP 503\. a directive's events are kept for a later hook\./);
    });
  });
});

// The hook that sends a stop's events is asynchronous, and Claude Code
// kills it when a print-mode or SDK run ends: at any of its steps. The real
// hooks run here, against a server that records what it accepted.
describe("a stopped session ends on the server whatever becomes of the hook sending its events", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  const SUBAGENT = { agent_id: "a1", agent_type: "Explore" };

  /** A session a directive has stopped, whose events no hook has sent yet; with ``child``, its subagent is the one stopped. Not stopped yet without ``arrived``. */
  async function stoppedSession({ reason = "manual", child = false, arrived = true } = {}) {
    const dir = mkdtempSync(join(root, "stopped-"));
    const native = randomUUID();
    const transcript = join(dir, `${native}.jsonl`);
    const env = hookEnv(
      {},
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        FLIGHTDECK_BILLING_MODE: "subscription",
        FLIGHTDECK_ENFORCEMENT: "1",
        // The SessionEnd hook waits for its worker.
        FLIGHTDECK_SESSION_END_GRACE_MS: "10000",
        CLAUDE_PLUGIN_DATA: join(dir, "plugin-data"),
        TMPDIR: dir,
      },
    );
    const hook = (name, extra = {}, hookEnvironment = env, args = []) =>
      runScript(JSON.stringify({ hook_event_name: name, session_id: native, transcript_path: transcript, cwd: dir, ...extra }), hookEnvironment, args);
    const mine = () => capture.accepted().filter((b) => b.context?.claude_code_session_id === native);
    await hook("SessionStart", { source: "startup" });
    const sid = mine()[0].session_id;
    if (child) await hook("SubagentStart", SUBAGENT);
    const stopped = child ? _subagentChildSessionId(sid, SUBAGENT.agent_id) : sid;
    process.env.CLAUDE_PLUGIN_DATA = env.CLAUDE_PLUGIN_DATA;
    if (arrived) recordDirective(true, stopped, { id: "d1", action: "shutdown", reason }, "prompt-1");
    /** The answer of the gate before the next tool call. */
    const gate = async () => JSON.parse((await hook("PreToolUse", { tool_name: "Bash", tool_input: {} }, env, [GATE_FLAG])).stdout || "{}");
    const prompt = (hookEnvironment) => hook("UserPromptSubmit", { prompt: "go on", prompt_id: "prompt-2" }, hookEnvironment);
    /** What the server stores of the stopped session: a copy of an event it has is dropped. */
    const stored = () => {
      const seen = new Map();
      for (const body of mine().filter((b) => b.session_id === stopped)) {
        assertIngestionContract(body);
        seen.set(body.id ? `${body.id} ${body.timestamp}` : randomUUID(), body);
      }
      return [...seen.values()];
    };
    const ends = () => stored().filter((b) => b.event_type === "session_end").map((b) => b.close_reason);
    /** The environment in which a hook gets ``signal`` at ``step`` of its work on that control state. */
    const signalled = (step, signal) => signalledAt(env, { part: `control-${stopped}`, ...step, signal });
    return { env, hook, gate, prompt, transcript, sid, stopped, stored, ends, signalled, standing: (t) => stands(t, env) };
  }

  // Without the prompt's own pre_call, which a hook that goes on sends too.
  const typesOf = (bodies) => bodies.map((b) => b.event_type).filter((type) => !["session_start", "pre_call"].includes(type));

  // The steps of the hook, each a write of the session's control state
  // under its lock: once it has let go of the first one, or before the nth.
  const TAKEN = { fn: "rmdirSync", done: true };
  const notNoted = (nth) => ({ fn: "mkdirSync", nth });

  for (const [moment, call, sent] of [
    ["has taken the events and posted none", TAKEN, []],
    ["has posted the first and not noted it", notNoted(2), ["directive_result"]],
    ["has posted the second and not noted it", notNoted(3), ["directive_result", "policy_block"]],
    ["has posted the last and not noted it", notNoted(4), ["directive_result", "policy_block", "session_end"]],
  ]) {
    it(`killed once it ${moment}: SessionEnd sends the rest, and nothing is stored twice`, async () => {
      const s = await stoppedSession({ reason: "token_budget_exceeded" });
      const killed = await s.prompt(s.signalled(call));
      assert.notEqual(killed.code, 0, "the hook was killed");
      assert.deepEqual(typesOf(s.stored()), sent);
      await s.hook("SessionEnd", { reason: "other" });
      assert.deepEqual(typesOf(s.stored()), ["directive_result", "policy_block", "session_end"]);
      assert.deepEqual(s.ends(), ["directive_shutdown"]);
      const block = s.stored().find((b) => b.event_type === "policy_block");
      assert.equal(block.turn_id, "prompt-1", "the turn the stop arrived in");
      assert.deepEqual(readControlState(s.stopped), {}, "nothing is owed any more");
    });
  }

  for (const [fate, signal] of [
    ["is killed under it", "SIGKILL"],
    ["goes on under it", "SIGCONT"],
  ]) {
    it(`SessionEnd waits for a hook still at it, which ${fate}`, async (t) => {
      const s = await stoppedSession();
      const sending = s.prompt(s.signalled(TAKEN, "SIGSTOP"));
      const holder = await s.standing(t);
      // The worker sends this call just before it turns to the stop.
      writeFileSync(
        s.transcript,
        `${JSON.stringify({ type: "assistant", timestamp: new Date(Date.now() + 60_000).toISOString(), message: { id: `msg_${randomUUID()}`, model: "claude-opus-5-5", role: "assistant", content: [], usage: { output_tokens: 1 } } })}\n`,
      );
      const ending = s.hook("SessionEnd", { reason: "other" });
      await pollUntil(() => typesOf(s.stored()).includes("post_call"), "the worker at work");
      process.kill(holder, signal);
      await Promise.all([sending, ending]);
      assert.deepEqual(typesOf(s.stored()), ["post_call", "directive_result", "session_end"]);
      assert.deepEqual(s.ends(), ["directive_shutdown"]);
    });
  }

  // The server hands a directive out once. Whatever the hook writes first
  // of all with the answer in hand, a lock included, is where it dies.
  describe("although the hook the directive came to is killed at its first step", () => {
    async function killedAsItArrives(directive) {
      const s = await stoppedSession({ arrived: false });
      const notify = { notification_type: "idle_prompt" };
      capture.direct((b) => b.session_id === s.sid && b.event_type === "session_signal", { id: randomUUID(), ...directive });
      const killed = await s.hook("Notification", notify, killedOnceMade(s.env, /\/(control|directives)-[^/]+$/));
      assert.notEqual(killed.code, 0, "the hook was killed");
      assert.deepEqual(typesOf(s.stored()), ["session_signal"]);
      return s;
    }

    it("a stop refuses the next tool call and closes the session", async () => {
      const s = await killedAsItArrives({ action: "shutdown", reason: "manual" });
      assert.equal((await s.gate()).continue, false);
      await s.hook("SessionEnd", { reason: "other" });
      assert.deepEqual(typesOf(s.stored()), ["session_signal", "directive_result", "session_end"]);
      assert.deepEqual(s.ends(), ["directive_shutdown"]);
      const left = readdirSync(stateDir()).filter((name) => /^(control|directives)-.*\.jsonl?$/.test(name));
      assert.deepEqual(left, [], "nothing is owed any more");
    });

    it("a budget's warning is shown, once, and reported", async () => {
      const s = await killedAsItArrives({ action: "warn", reason: "token_budget_warning" });
      assert.match((await s.gate()).systemMessage, /warning threshold/);
      assert.deepEqual(await s.gate(), {});
      await s.hook("SessionEnd", { reason: "other" });
      assert.deepEqual(typesOf(s.stored()), ["session_signal", "policy_warn", "session_end"]);
    });
  });

  it("a stop whose end the server did not accept at SessionEnd stays owed, and a late hook sends it", async () => {
    const s = await stoppedSession();
    capture.fail((b) => b.session_id === s.sid && b.event_type === "session_end");
    await s.hook("SessionEnd", { reason: "other" });
    assert.deepEqual(typesOf(s.stored()), ["directive_result"]);
    await s.hook("Notification", { notification_type: "idle_prompt" });
    assert.deepEqual(s.ends(), ["directive_shutdown"]);
  });

  it("a stopped subagent ends with SubagentStop when the hook sending its events was killed", async () => {
    const s = await stoppedSession({ child: true });
    const killed = await s.hook("Notification", { notification_type: "idle_prompt", ...SUBAGENT }, s.signalled(TAKEN));
    assert.notEqual(killed.code, 0, "the hook was killed");
    await s.hook("SubagentStop", SUBAGENT);
    assert.deepEqual(s.ends(), ["directive_shutdown"]);
  });

  it("a stopped subagent no SubagentStop ended ends with the session", async () => {
    const s = await stoppedSession({ child: true });
    const subagents = join(s.transcript.replace(/\.jsonl$/, ""), "subagents");
    mkdirSync(subagents, { recursive: true });
    writeFileSync(join(subagents, "agent-a1.jsonl"), "");
    writeFileSync(join(subagents, "agent-a1.meta.json"), JSON.stringify({ agentType: SUBAGENT.agent_type }));
    await s.hook("SessionEnd", { reason: "other" });
    assert.deepEqual(typesOf(s.stored()), ["directive_result", "session_end"]);
    assert.deepEqual(s.ends(), ["directive_shutdown"]);
  });

  it("a stopped subagent whose events a hook still held at SubagentStop ends with the session", async (t) => {
    const s = await stoppedSession({ child: true });
    const sending = s.hook("Notification", { notification_type: "idle_prompt", ...SUBAGENT }, s.signalled(TAKEN, "SIGSTOP"));
    const holder = await s.standing(t);
    await s.hook("SubagentStop", SUBAGENT);
    assert.deepEqual(s.ends(), [], "left to the hook that holds it");
    process.kill(holder, "SIGKILL");
    await sending;
    await s.hook("SessionEnd", { reason: "other" });
    assert.deepEqual(s.ends(), ["directive_shutdown"]);
  });
});

describe("a stop that arrives in the answer to the session's last events", () => {
  it("still ends the session, once", async () => {
    const types = [];
    const server = createServer((req, res) => {
      let body = "";
      req.setEncoding("utf8");
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        const { event_type: type } = JSON.parse(body);
        types.push(type);
        const directive = type === "policy_warn" ? { id: "late", action: "shutdown", reason: "manual" } : null;
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "ok", directive }));
      });
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    setDirectiveSink((sid, d) => recordDirective(true, sid, d));
    try {
      const cfg = { enforcement: true, server: `http://127.0.0.1:${server.address().port}`, token: "t" };
      recordDirective(true, "s1", { id: "w", action: "warn", reason: "token_budget_warning" });
      const { stopped } = await finishControl({ cfg, sessionId: "s1", basePayload: base, waitMs: 1000 });
      assert.equal(stopped, true);
      assert.deepEqual(types, ["policy_warn", "directive_result", "session_end"]);
      assert.deepEqual(readControlState("s1"), {});
    } finally {
      setDirectiveSink(null);
      server.closeAllConnections();
      server.close();
    }
  });
});
