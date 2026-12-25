// The Interrupt hook (ARCHITECTURE.md, Plugin > Per-turn flush, Tool calls
// and failures). The real hook script runs against a capture server that
// can fail chosen requests:
//
//   * the turns are sent before the turn_ended signal, the cut-off one
//     included once the interrupt marker follows it, and none twice;
//   * a last turn that can still change is left to the next flush;
//   * a tool call the interrupt stopped while it ran is reported once, one
//     that never ran is not;
//   * the signal carries the time of the interrupt, and is sent when the
//     flush fails.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { appendFileSync, mkdtempSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { INTERRUPT_SETTLE_MS } from "../hooks/scripts/claude_code/interrupt.mjs";
import { postCallEventId } from "../hooks/scripts/claude_code/post_call.mjs";
import { REDACTED_ERROR_MESSAGE, toolCallEventId } from "../hooks/scripts/claude_code/tools.mjs";
import { readTurns } from "../hooks/scripts/claude_code/transcript.mjs";
import { assertIngestionContract, hookEnv, pollUntil, privateTmp, runScript, startFaultyServer } from "./contract_harness.mjs";

const now = () => new Date().toISOString();
const msgId = () => `msg_${randomUUID().replace(/-/g, "")}`;
const toolUseId = () => `toolu_${randomUUID().replace(/-/g, "").slice(0, 24)}`;

const PROMPT = "prompt-1";
const user = (content, extra = {}) => ({ type: "user", timestamp: now(), promptId: PROMPT, message: { role: "user", content }, ...extra });
const marker = (extra) => user([{ type: "text", text: "[Request interrupted by user]" }], extra);
const assistant = (id, stopReason, content = [{ type: "text", text: `turn ${id}` }]) => ({
  type: "assistant",
  timestamp: now(),
  message: {
    id,
    model: "claude-haiku-5-5",
    role: "assistant",
    content,
    stop_reason: stopReason,
    usage: { input_tokens: 10, output_tokens: 5 },
  },
});
const toolUse = (id, tool, name = "Bash", input = { command: "sleep 30" }) =>
  assistant(id, "tool_use", [{ type: "tool_use", id: tool, name, input }]);
const RESULT_TEXT = "this call was stopped while running";
/** The result Claude Code writes for a call an interrupt ended; ``ended`` is its toolCallEnded. */
const stoppedResult = (tool, ended, extra = {}) =>
  user([{ type: "tool_result", tool_use_id: tool, content: RESULT_TEXT, is_error: true }], {
    ...(ended ? { toolCallEnded: ended } : {}),
    ...extra,
  });

describe("readTurns", () => {
  it("marks the turn an interrupt marker follows, and none before a prompt", () => {
    const path = join(mkdtempSync(join(privateTmp, "turns-")), "t.jsonl");
    const [first, cut, tool, last] = [msgId(), msgId(), msgId(), msgId()];
    const id = toolUseId();
    const records = [
      ...[user("one"), assistant(first, "end_turn")],
      // Interrupted before the model answered at all.
      ...[user("two"), marker()],
      ...[user("three"), assistant(cut, null), marker()],
      ...[user("four"), toolUse(tool, id), stoppedResult(id, "stopped_during_run"), { ...marker(), message: { content: "[Request interrupted by user for tool use]" } }],
      ...[user("five"), assistant(last, null)],
    ];
    writeFileSync(path, records.map((r) => `${JSON.stringify(r)}\n`).join(""));
    assert.deepEqual(
      readTurns(path).map((t) => [t.messageId, t.interrupted]),
      [
        [first, false],
        [cut, true],
        [tool, true],
        [last, false],
      ],
    );
  });
});

describe("the Interrupt hook", () => {
  let capture;
  before(async () => {
    capture = await startFaultyServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  /** A Claude Code session with ``records`` in its transcript, and what it has sent. */
  function session(records, overrides = {}) {
    const native = randomUUID();
    const dir = mkdtempSync(join(privateTmp, "conv-"));
    const transcript = join(dir, `${native}.jsonl`);
    const add = (more) => appendFileSync(transcript, more.map((r) => `${JSON.stringify(r)}\n`).join(""));
    writeFileSync(transcript, "");
    add([user("do the work"), ...records]);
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
    const hook = async (name, extra = {}) => {
      const event = { hook_event_name: name, session_id: native, transcript_path: transcript, cwd: dir, prompt_id: PROMPT, ...extra };
      const result = await runScript(JSON.stringify(event), env);
      assert.equal(result.code, 0, result.stderr);
      assert.equal(result.stdout, "");
      return result;
    };
    const mine = (b) => b.context?.claude_code_session_id === native;
    const bodies = () => capture.accepted().filter(mine);
    return {
      add,
      hook,
      mine,
      bodies,
      interrupt: (extra) => hook("Interrupt", { source: "user", reason: "stop", via: "terminal", ...extra }),
      /** What was sent after the session_start: ids of calls and tools, names of signals. */
      sent: () =>
        bodies()
          .filter((b) => b.event_type !== "session_start")
          .map((b) => (b.event_type === "session_signal" ? b.signal : b.id)),
    };
  }

  it("sends the finished turns and the cut-off one, then the signal; the next Stop sends none of them again", async () => {
    const [done, cut, next] = [msgId(), msgId(), msgId()];
    const s = session([assistant(done, "tool_use"), assistant(cut, null), marker()]);
    await s.interrupt();
    const expected = [postCallEventId(done), postCallEventId(cut), "turn_ended"];
    assert.deepEqual(s.sent(), expected);
    for (const body of s.bodies()) assertIngestionContract(body);
    assert.deepEqual(s.bodies().at(-1).signal_data, {
      outcome: "interrupted",
      interrupted_by: "user",
      reason: "stop",
      via: "terminal",
    });
    s.add([user("go on", { promptId: "prompt-2" }), assistant(next, "end_turn")]);
    await s.hook("Stop");
    assert.deepEqual(s.sent(), [...expected, postCallEventId(next)]);
  });

  it("waits for a marker that comes after the hook has started", async () => {
    const cut = msgId();
    const s = session([assistant(cut, null)]);
    const interrupting = s.interrupt();
    // The session_start backstop goes out just before the wait.
    await pollUntil(() => s.bodies().length > 0, "the hook at work");
    s.add([marker()]);
    await interrupting;
    assert.deepEqual(s.sent(), [postCallEventId(cut), "turn_ended"]);
  });

  it("leaves a last turn that can still change to the next Stop, which sends it once", async () => {
    const [done, cut] = [msgId(), msgId()];
    const s = session([assistant(done, "tool_use"), assistant(cut, null)]);
    capture.delay((b) => s.mine(b) && b.event_type === "session_start", 100);
    await s.interrupt();
    assert.deepEqual(s.sent(), [postCallEventId(done), "turn_ended"]);
    const [start, , signal] = s.bodies();
    // The signal is dated when the hook started, before its first POST and
    // before its wait.
    assert.ok(signal.timestamp <= start.timestamp, `${signal.timestamp}, ${start.timestamp}`);
    const waited = Date.now() - Date.parse(signal.timestamp);
    assert.ok(waited >= INTERRUPT_SETTLE_MS, `${waited} ms`);
    await s.hook("Stop");
    await s.hook("Stop");
    assert.deepEqual(s.sent(), [postCallEventId(done), "turn_ended", postCallEventId(cut)]);
  });

  it("reports a command it stopped as one failed tool_call, between its call and the signal", async () => {
    const [call, tool] = [msgId(), toolUseId()];
    const result = stoppedResult(tool, "stopped_during_run");
    const s = session([toolUse(call, tool), result, marker()]);
    await s.interrupt();
    // A second interrupt of the same turn sends the call again under the
    // same id, which the server stores once; one of a later prompt does not.
    await s.interrupt();
    s.add([user("again", { promptId: "prompt-2" }), marker({ promptId: "prompt-2" })]);
    await s.interrupt({ prompt_id: "prompt-2" });
    const stopped = [toolCallEventId(tool), "turn_ended"];
    assert.deepEqual(s.sent(), [postCallEventId(call), ...stopped, ...stopped, "turn_ended"]);
    const event = s.bodies().find((b) => b.event_type === "tool_call");
    assertIngestionContract(event);
    assert.equal(event.tool_name, "Bash");
    assert.equal(event.tool_use_id, tool);
    assert.equal(event.timestamp, result.timestamp);
    assert.equal(event.duration_ms, null);
    assert.deepEqual(JSON.parse(event.tool_input), { command: "sleep 30" });
    assert.deepEqual(event.error, {
      error_type: "other",
      error_class: "PluginToolError",
      message: RESULT_TEXT,
      interrupted: true,
    });
  });

  it("waits for the result of the command it stopped", async () => {
    const [call, tool] = [msgId(), toolUseId()];
    const s = session([toolUse(call, tool)]);
    const interrupting = s.interrupt();
    await pollUntil(() => s.bodies().length > 0, "the hook at work");
    s.add([stoppedResult(tool, "stopped_during_run"), marker()]);
    await interrupting;
    assert.deepEqual(s.sent(), [postCallEventId(call), toolCallEventId(tool), "turn_ended"]);
  });

  it("reports an MCP call it stopped as an mcp_tool_call naming its server", async () => {
    const [call, tool] = [msgId(), toolUseId()];
    const s = session([
      toolUse(call, tool, "mcp__github__create_issue", { title: "t" }),
      stoppedResult(tool, "stopped_during_run"),
      marker(),
    ]);
    await s.interrupt();
    const [event] = s.bodies().filter((b) => b.event_type === "mcp_tool_call");
    assertIngestionContract(event);
    assert.equal(event.server_name, "github");
    assert.equal(event.tool_name, "create_issue");
    assert.equal(event.error.interrupted, true);
  });

  it("does not report a call that never ran, nor one its own hook reported", async () => {
    const [call, finished, queued, denied] = [msgId(), toolUseId(), toolUseId(), toolUseId()];
    const s = session([
      toolUse(call, finished),
      user([{ type: "tool_result", tool_use_id: finished, content: "ok" }]),
      toolUse(call, queued),
      toolUse(call, denied),
      stoppedResult(queued, "stopped_before_run"),
      stoppedResult(denied, null, { toolDenialKind: "user-rejected" }),
      marker(),
    ]);
    await s.interrupt({ reason: "permission_denied" });
    assert.deepEqual(s.sent(), [postCallEventId(call), "turn_ended"]);
  });

  it("sends no text of the command it stopped with capture off", async () => {
    const [call, tool] = [msgId(), toolUseId()];
    const s = session([toolUse(call, tool), stoppedResult(tool, "stopped_during_run"), marker()], {
      FLIGHTDECK_CAPTURE_PROMPTS: "false",
      FLIGHTDECK_CAPTURE_TOOL_INPUTS: "false",
    });
    await s.interrupt();
    const event = s.bodies().find((b) => b.event_type === "tool_call");
    assert.equal(event.tool_input, null);
    assert.equal(event.has_content, false);
    assert.equal(event.error.message, REDACTED_ERROR_MESSAGE);
    assert.ok(!JSON.stringify(s.bodies()).includes("sleep 30"));
    assert.ok(!JSON.stringify(s.bodies()).includes(RESULT_TEXT));
  });

  it("sends the signal when the flush fails, and the next Stop sends the turn and the tool call", async () => {
    const [call, tool] = [msgId(), toolUseId()];
    const s = session([toolUse(call, tool), stoppedResult(tool, "stopped_during_run"), marker()]);
    capture.fail((b) => s.mine(b) && b.event_type === "post_call");
    await s.interrupt();
    assert.deepEqual(s.sent(), ["turn_ended"]);
    await s.hook("Stop");
    assert.deepEqual(s.sent(), ["turn_ended", postCallEventId(call), toolCallEventId(tool)]);
    assert.equal(s.bodies().at(-1).error.interrupted, true);
  });
});
