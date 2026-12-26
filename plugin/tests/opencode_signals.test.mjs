// The changes of a session the OpenCode plugin tells as signals: compactions
// and permission questions (ARCHITECTURE.md, session_signal).
import "./clean_env.mjs";
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { load } from "./opencode_replay.mjs";
import { changed, delayed, ofType, report, reportServer } from "./opencode_report.mjs";

const server = reportServer();

const signals = (events) => ofType(events, "session_signal").map((e) => [e.signal, e.signal_data]);

describe("a compaction", () => {
  for (const [name, trigger] of [
    ["2.6.7/compaction-and-delete", "manual"],
    ["2.6.7/background-compaction", "auto"],
  ]) {
    it(`${name}: is told when it begins and when it is over, with its summary`, async (t) => {
      const { events } = await report(t, server, name);
      assert.deepEqual(signals(events), [["context_compaction_started", { trigger }], ["context_compacted", { trigger }]]);
      const [began, over] = ofType(events, "session_signal");
      const { text } = load(name).records.find((r) => r.name === "session.compaction.ended").data.data;
      assert.deepEqual([began.content, over.content.provider, over.content.response], [null, "flightdeck-signal", { compact_summary: text }]);
      assert.deepEqual([over.model, over.turn_id], [undefined, began.turn_id]);
    });
  }

  it("that failed is only told to have begun", async (t) => {
    const { events } = await report(t, server, "2.6.7/stop-in-compaction");
    assert.deepEqual(signals(events), [["context_compaction_started", { trigger: "manual" }]]);
  });

  it("keeps its summary to itself with capture off", async (t) => {
    const { events } = await report(t, server, "2.6.7/compaction-and-delete", { saved: { capture_prompts: false } });
    const [, over] = ofType(events, "session_signal");
    assert.deepEqual([over.has_content, over.content], [false, null]);
  });
});

describe("a permission question", () => {
  it("is told with the tool and its input, and so is a refusal", async (t) => {
    const { events } = await report(t, server, "2.6.7/permission-asked-rejected");
    assert.deepEqual(signals(events), [
      ["permission_requested", { tool_name: "read", file_path: "notes.txt" }],
      ["permission_denied", { tool_name: "read", tool_use_id: "call_1_0", file_path: "notes.txt" }],
    ]);
    const [tool] = ofType(events, "tool_call");
    for (const signal of ofType(events, "session_signal")) assert.equal(signal.turn_id, tool.turn_id);
  });

  it("that was answered yes is told alone", async (t) => {
    const { events } = await report(t, server, "2.6.7/permission-asked-auto");
    assert.deepEqual(signals(events).map(([signal]) => signal), ["permission_requested"]);
    const always = changed("2.6.7/permission-asked-auto", ({ name, data }) => {
      if (name === "permission.replied") data.data.reply = "always";
    });
    assert.equal(signals((await report(t, server, always)).events).length, 1);
  });

  for (const saved of [{ capture_prompts: false }, { capture_tool_inputs: false }]) {
    it(`has no input with ${Object.keys(saved)} off`, async (t) => {
      const { events } = await report(t, server, "2.6.7/permission-asked-rejected", { saved });
      assert.deepEqual(signals(events), [
        ["permission_requested", { tool_name: "read" }],
        ["permission_denied", { tool_name: "read", tool_use_id: "call_1_0" }],
      ]);
    });
  }

  it("about an MCP tool names its server, and never its arguments", async (t) => {
    const { events } = await report(t, server, "2.6.7/mcp-asked-rejected");
    const calls = ofType(events, "mcp_tool_call");
    const about = { tool_name: "echo", mcp_server: "demo.srv" };
    assert.deepEqual(signals(events), [
      ["permission_requested", about],
      ["permission_requested", about],
      ["permission_denied", { ...about, tool_use_id: calls[0].tool_use_id }],
      ["permission_denied", { ...about, tool_use_id: calls[1].tool_use_id }],
    ]);
  });

  it("about an MCP tool the model calls names it the same way", async (t) => {
    const recording = load("2.6.7/mcp-direct");
    const [asked, replied] = load("2.6.7/mcp-asked-rejected").records.filter((r) => /^permission\.(asked|replied)$/.test(r.name)).filter((_, i) => i % 2 === 0);
    const at = recording.records.findIndex((r) => r.name === "tool.execute.after");
    const { event } = recording.records[at].data;
    Object.assign(asked.data.data, { sessionID: event.sessionID, source: { type: "tool", messageID: event.messageID, id: event.id } });
    replied.data.data.sessionID = event.sessionID;
    recording.records.splice(at, 0, asked, replied);
    for (const record of [asked, replied]) record.t = record.data.created = recording.records[at - 1].t;
    const { events } = await report(t, server, recording);
    const about = { tool_name: "echo", mcp_server: "demo.srv" };
    assert.deepEqual(signals(events), [["permission_requested", about], ["permission_denied", { ...about, tool_use_id: event.id }]]);
  });

  it("about the `execute` itself is about its code", async (t) => {
    const recording = changed("2.6.7/mcp-asked", ({ name, data }) => {
      if (name === "permission.asked") Object.assign(data.data, { action: "execute", metadata: undefined });
    });
    const [[, data]] = signals((await report(t, server, recording)).events);
    assert.deepEqual([data.tool_name, data.mcp_server, data.command.startsWith("const [a, b]")], ["execute", undefined, true]);
  });

  it("shows a long input cut, and says so", async (t) => {
    const recording = changed("2.6.7/permission-asked-auto", ({ name, data }) => {
      if (name === "session.tool.called") data.data.input = { command: `echo\n${"x".repeat(300)}` };
    });
    const [[, data]] = signals((await report(t, server, recording)).events);
    assert.deepEqual([data.command, data.truncated], [`echo ${"x".repeat(195)}…`, "command"]);
  });

  it("is told of a tool nothing else was said of", async (t) => {
    const recording = changed("2.6.7/permission-asked-auto", ({ name, data }) => {
      if (name === "permission.asked") Object.assign(data.data, { action: "external_directory", source: undefined });
    });
    assert.deepEqual(signals((await report(t, server, recording)).events), [["permission_requested", { tool_name: "external_directory" }]]);
  });

  it("does not add its waiting time to the tool's", async (t) => {
    const name = "2.6.7/permission-asked-auto";
    const time = async (recording) => {
      const { events } = await report(t, server, recording);
      t.mock.restoreAll();
      return ofType(events, "tool_call")[0].duration_ms;
    };
    assert.equal(await time(delayed(name, (r) => r.name === "permission.replied", 60_000)), await time(name));
  });
});
