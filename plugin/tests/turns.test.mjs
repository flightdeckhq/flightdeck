// The turn an event says it is in (ARCHITECTURE.md, Plugin > Turns). The
// real hook script runs against a capture server that can fail chosen
// requests:
//
//   * a model call has the prompt id its transcript gives it, whichever
//     prompt's hook sends it;
//   * any other event has its hook's, and one sent late has the one it was
//     owed in, never that of the hook that sends it;
//   * an event whose hook names no usable id is sent without one.
//
// hook_contract_recorded.test.mjs checks the same on recorded sessions, and
// poster.test.mjs which event types carry a turn at all.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { appendFileSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { postCallEventId } from "../hooks/scripts/claude_code/post_call.mjs";
import { readTurns } from "../hooks/scripts/claude_code/transcript.mjs";
import { assertIngestionContract, hookEnv, privateTmp, runScript, startFaultyServer } from "./contract_harness.mjs";

const [FIRST, SECOND, THIRD] = [randomUUID(), randomUUID(), randomUUID()];

const now = () => new Date().toISOString();
const msgId = () => `msg_${randomUUID().replace(/-/g, "")}`;
const toolUseId = () => `toolu_${randomUUID().replace(/-/g, "").slice(0, 24)}`;
/** A user record of the prompt ``promptId``, or one that names none. */
const user = (promptId, content = "go on") => ({ type: "user", timestamp: now(), promptId, message: { role: "user", content } });
const assistant = (id, content = [{ type: "text", text: "done" }]) => ({
  type: "assistant",
  timestamp: now(),
  message: { id, model: "claude-haiku-5-5", role: "assistant", content, stop_reason: "end_turn", usage: { input_tokens: 10, output_tokens: 5 } },
});
const append = (path, records) => appendFileSync(path, records.map((r) => `${JSON.stringify(r)}\n`).join(""));

describe("readTurns", () => {
  it("gives a call the prompt of the user record before it, else the last one a record named", () => {
    const path = join(mkdtempSync(join(privateTmp, "turns-")), "t.jsonl");
    const result = [{ type: "tool_result", tool_use_id: "t", content: "ok" }];
    append(path, [
      ...[user(undefined), assistant("before any id")],
      ...[user(FIRST), assistant("a")],
      ...[user(undefined, result), assistant("b")],
      ...[user(null), user(7), assistant("c")],
      ...[user(SECOND), assistant("d")],
    ]);
    assert.deepEqual(
      readTurns(path).map((t) => [t.messageId, t.userTurn.promptId]),
      [
        ["before any id", null],
        ["a", FIRST],
        ["b", FIRST],
        ["c", FIRST],
        ["d", SECOND],
      ],
    );
  });
});

describe("the turn of an event", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  /**
   * A started Claude Code session with a sub-agent's files beside its
   * transcript. ``hook(name, turn, extra)`` runs a hook of the prompt
   * ``turn``; ``tried(type)`` is every event of a type it has sent, a POST
   * that failed included.
   */
  async function session(overrides = {}) {
    const native = randomUUID();
    const dir = mkdtempSync(join(privateTmp, "conv-"));
    const transcript = join(dir, `${native}.jsonl`);
    const subagents = join(dir, native, "subagents");
    mkdirSync(subagents, { recursive: true });
    writeFileSync(transcript, "");
    writeFileSync(join(subagents, "agent-a1.jsonl"), "");
    writeFileSync(join(subagents, "agent-a1.meta.json"), JSON.stringify({ agentType: "Explore" }));
    const env = hookEnv(
      {},
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        FLIGHTDECK_BILLING_MODE: "subscription",
        CLAUDE_PLUGIN_DATA: join(dir, "plugin-data"),
        ...overrides,
      },
    );
    const mine = (b) => b.context?.claude_code_session_id === native;
    const tried = (type) => capture.attempts().filter((b) => mine(b) && (!type || b.event_type === type));
    const hook = async (name, turn, extra = {}) => {
      const event = { hook_event_name: name, session_id: native, transcript_path: transcript, cwd: dir, prompt_id: turn, ...extra };
      const result = await runScript(JSON.stringify(event), env);
      assert.equal(result.code, 0, result.stderr);
    };
    await hook("SessionStart", undefined, { source: "startup" });
    return {
      hook,
      tried,
      add: (records) => append(transcript, records),
      /** Answer the session's next event ``matches`` picks with ``answer``. */
      answer: (matches, answer) => capture.fail((b) => mine(b) && matches(b), answer),
      stateFile: (kind) => join(dir, "plugin-data", "state", `${kind}-${tried()[0].session_id}.json`),
    };
  }

  const subagent = { agent_id: "a1", agent_type: "Explore" };
  const notification = { notification_type: "idle_prompt" };
  const turns = (events) => events.map((b) => b.turn_id);

  it("a call sent by the next prompt's hook keeps the prompt it answered", async () => {
    const s = await session();
    const [late, own] = [msgId(), msgId()];
    s.add([user(FIRST), assistant(late)]);
    s.answer((b) => b.event_type === "post_call");
    await s.hook("Stop", FIRST);
    s.add([user(SECOND), assistant(own)]);
    await s.hook("Stop", SECOND);
    assert.deepEqual(
      s.tried("post_call").map((b) => [b.id, b.turn_id]),
      [
        [postCallEventId(late), FIRST],
        [postCallEventId(late), FIRST],
        [postCallEventId(own), SECOND],
      ],
    );
  });

  it("a call whose transcript names no prompt has none, though the hook names one", async () => {
    const s = await session();
    s.add([user(undefined), assistant(msgId())]);
    await s.hook("Stop", FIRST);
    const [call] = s.tried("post_call");
    assert.equal("turn_id" in call, false);
  });

  it("a hook without a usable prompt id sends its event without one", async () => {
    const s = await session();
    const longest = "x".repeat(128);
    const unusable = [undefined, null, "", "two words", "caf\u00e9", `${longest}x`, 7, [FIRST]];
    for (const id of [...unusable, longest]) await s.hook("Notification", id, notification);
    const signals = s.tried("session_signal");
    for (const signal of signals) assertIngestionContract(signal);
    assert.deepEqual(turns(signals), [...unusable.map(() => undefined), longest]);
  });

  describe("a tool event whose POST failed", () => {
    /**
     * One the first prompt's hook could not send, sent by the second's;
     * ``between`` runs between the two. In the transcript the call that asked
     * for the tool answers ``promptId``, and the tool's result names
     * ``resultPromptId``.
     */
    async function sentAgain({ tool = "Bash", promptId = FIRST, resultPromptId = promptId, between = () => {} } = {}) {
      const s = await session();
      const id = toolUseId();
      const type = tool.startsWith("mcp__") ? "mcp_tool_call" : "tool_call";
      s.add([
        user(promptId),
        assistant(msgId(), [{ type: "tool_use", id, name: tool, input: {} }]),
        user(resultPromptId, [{ type: "tool_result", tool_use_id: id, content: "a" }]),
      ]);
      s.answer((b) => b.event_type === type);
      await s.hook("PostToolUse", FIRST, { tool_name: tool, tool_use_id: id, tool_input: {}, tool_response: "a" });
      between(s);
      await s.hook("Stop", SECOND);
      const [failed, again, ...more] = s.tried(type);
      assert.deepEqual(more, []);
      assert.equal(again.id, failed.id);
      assert.equal(failed.turn_id, FIRST);
      return again;
    }

    /** The owed record as a plugin release that kept no turn in it wrote it. */
    function forgetTurn(s) {
      const file = s.stateFile("tool-calls");
      const owed = JSON.parse(readFileSync(file, "utf8"));
      for (const entry of Object.values(owed)) {
        assert.equal(entry.turnId, FIRST);
        delete entry.turnId;
      }
      writeFileSync(file, JSON.stringify(owed));
    }

    // The rebuild makes the two types of tool event each in its own way.
    for (const tool of ["Bash", "mcp__fs__read_file"]) {
      it(`is sent again with the turn of the first attempt (${tool})`, async () => {
        assert.equal((await sentAgain({ tool })).turn_id, FIRST);
      });
    }

    // Claude Code 2.1.358 wrote a hand-back's result under the prompt after
    // the one whose call asked for it.
    it("has the turn of the call that asked for it when its record holds none, whichever prompt its result names", async () => {
      assert.equal((await sentAgain({ resultPromptId: SECOND, between: forgetTurn })).turn_id, FIRST);
    });

    it("has none when that call has none either", async () => {
      const again = await sentAgain({ promptId: null, resultPromptId: SECOND, between: forgetTurn });
      assert.equal("turn_id" in again, false);
    });
  });

  for (const [directive, owed] of [
    [{ action: "warn", reason: "token_budget_warning" }, [["policy_warn", FIRST]]],
    [
      { action: "degrade", reason: "token_budget_degrade", degrade_to: "claude-haiku-5-5" },
      [
        ["policy_degrade", FIRST],
        ["directive_result", undefined],
      ],
    ],
    [
      { action: "shutdown", reason: "token_budget_exceeded" },
      [
        ["directive_result", undefined],
        ["policy_block", FIRST],
        ["session_end", undefined],
      ],
    ],
  ]) {
    it(`a ${directive.action} that arrived in one prompt and is answered in the next has the first's turn`, async () => {
      const s = await session({ FLIGHTDECK_ENFORCEMENT: "1" });
      s.answer((b) => b.event_type === "session_signal", { status: 200, body: JSON.stringify({ status: "ok", directive: { id: "d1", ...directive } }) });
      await s.hook("Notification", FIRST, notification);
      await s.hook("Notification", SECOND, notification);
      const [start, arrived, ...rest] = s.tried();
      assert.deepEqual([start.event_type, arrived.turn_id], ["session_start", FIRST]);
      assert.deepEqual(
        rest.map((b) => [b.event_type, b.turn_id]),
        [...owed, ["session_signal", SECOND]],
      );
      for (const body of rest) assertIngestionContract(body);
    });
  }

  for (const [first, later] of [
    ["SubagentStart", "PostToolUse"],
    ["PostToolUse", "PostToolUse"],
    ["PostToolUse", "SubagentStart"],
  ]) {
    it(`a child's session_start ${first} could not send keeps its turn when a later prompt's ${later} sends it`, async () => {
      const s = await session();
      const tool = { ...subagent, tool_name: "Bash", tool_input: {}, tool_response: "" };
      s.answer((b) => b.event_type === "session_start" && b.parent_session_id);
      await s.hook(first, FIRST, { ...tool, tool_use_id: toolUseId() });
      await s.hook(later, SECOND, { ...tool, tool_use_id: toolUseId() });
      const starts = () => s.tried("session_start").filter((b) => b.parent_session_id);
      const [failed, again, ...more] = starts();
      assert.deepEqual(more, []);
      assert.deepEqual([again.id, again.timestamp, again.turn_id], [failed.id, failed.timestamp, FIRST]);
      if (later === "PostToolUse") assert.equal(s.tried("tool_call").at(-1).turn_id, SECOND);

      // Run again for another prompt, it starts in that one's turn.
      await s.hook("SubagentStop", SECOND, subagent);
      await s.hook("SubagentStart", THIRD, subagent);
      assert.equal(starts().at(-1).turn_id, THIRD);
      assert.deepEqual(turns(s.tried("session_end")), [undefined]);
    });
  }
});
