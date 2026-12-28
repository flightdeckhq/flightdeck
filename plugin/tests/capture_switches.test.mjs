// What leaves the machine under each combination of the two capture
// switches, FLIGHTDECK_CAPTURE_PROMPTS and FLIGHTDECK_CAPTURE_TOOL_INPUTS
// (ARCHITECTURE.md, Content Capture). The real hook script plays one
// session against a capture server; every kind of tool input in it holds
// a marker of its own, and the test looks for each marker in every body
// posted.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import {
  assertIngestionContract,
  hookEnv,
  pollUntil,
  privateTmp,
  runScript,
  startCaptureServer,
} from "./contract_harness.mjs";

// The input of a tool, by the way it reaches a hook.
const INPUT = {
  bash: "MARK-BASH-COMMAND",
  write: "MARK-WRITE-BODY",
  mcp: "MARK-MCP-ARGUMENT",
  serverTool: "MARK-SERVER-TOOL-QUERY",
  serverMcp: "MARK-SERVER-MCP-ARGUMENT",
  permission: "MARK-PERMISSION-COMMAND",
  denied: "MARK-DENIED-COMMAND",
  skill: "MARK-SKILL-COMMAND",
};
// The rest of the conversation.
const PROMPT = "MARK-USER-PROMPT";
const ANSWER = "MARK-MODEL-ANSWER";
const RESULT = "MARK-TOOL-RESULT";

const ids = {
  bash: "toolu_bash",
  write: "toolu_write",
  mcp: "toolu_mcp",
  serverTool: "srvtoolu_search",
  serverMcp: "mcptoolu_lookup",
};
const inputs = {
  bash: { command: `echo ${INPUT.bash}` },
  write: { file_path: "/w/notes.txt", content: `first line\n${INPUT.write}\n` },
  mcp: { table: "users", password: INPUT.mcp },
  serverTool: { query: INPUT.serverTool },
  serverMcp: { key: INPUT.serverMcp },
};
const names = { bash: "Bash", write: "Write", mcp: "mcp__db__query", serverTool: "web_search", serverMcp: "lookup" };
const call = (key, type = "tool_use") => ({ type, id: ids[key], name: names[key], input: inputs[key] });

// How far after its writing the transcript is dated. A turn dated before its
// session's start is not sent, and a virtual machine's clock can step back by
// a second or two between the two; ingestion takes up to five minutes ahead.
const TURN_LEAD_MS = 60_000;

/** The transcript of one prompt that led to a model call, three tools and a last call. */
function writeTranscript(path, native) {
  const timestamp = new Date(Date.now() + TURN_LEAD_MS).toISOString();
  const user = (content) => ({ type: "user", timestamp, message: { role: "user", content } });
  const assistant = (id, content) => ({
    type: "assistant",
    timestamp,
    version: "2.1.358",
    message: {
      id: `${id}_${native}`,
      model: "claude-sonnet-4-5",
      role: "assistant",
      content,
      usage: { input_tokens: 10, output_tokens: 5 },
    },
  });
  const result = (key, content) => ({ type: "tool_result", tool_use_id: ids[key], content });
  const records = [
    user(`please run it ${PROMPT}`),
    assistant("msg_tools", [
      { type: "text", text: ANSWER },
      call("serverTool", "server_tool_use"),
      call("serverMcp", "mcp_tool_use"),
      call("bash"),
      call("write"),
      call("mcp"),
    ]),
    user([result("bash", RESULT), result("write", "File created successfully"), result("mcp", "[]")]),
    assistant("msg_done", [{ type: "text", text: "done" }]),
  ];
  writeFileSync(path, records.map((record) => `${JSON.stringify(record)}\n`).join(""));
}

/** The fields of ``body`` that hold ``marker``, as ``<event>.<field>``. */
function fieldsWith(body, marker) {
  const name = body.signal ?? body.event_type;
  const fields = [];
  const visit = (value, path) => {
    if (value !== null && typeof value === "object") {
      for (const [key, item] of Object.entries(value)) {
        // The place within a list says nothing here.
        visit(item, Array.isArray(value) ? path : `${path}.${key}`);
      }
    } else if (String(value).includes(marker)) fields.push(path);
  };
  visit(body, name);
  // Whatever the walk above misses (a marker in a key) still counts.
  if (fields.length === 0 && JSON.stringify(body).includes(marker)) fields.push(name);
  return fields;
}

describe("the capture switches decide what a hook sends", () => {
  let capture;
  before(async () => {
    capture = await startCaptureServer();
  });
  after(() => {
    capture.server.closeAllConnections();
    capture.server.close();
  });

  /** Play the session under ``switches`` and return the bodies it posted. */
  async function play(switches) {
    const native = randomUUID();
    const root = mkdtempSync(join(privateTmp, "capture-"));
    const tmp = join(root, "tmp");
    mkdirSync(tmp);
    const env = hookEnv(
      {},
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        FLIGHTDECK_BILLING_MODE: "subscription",
        CLAUDE_PLUGIN_DATA: join(root, "plugin-data"),
        TMPDIR: tmp,
        TEMP: tmp,
        TMP: tmp,
        ...switches,
      },
    );
    const transcript = join(root, `${native}.jsonl`);
    const tool = (key, response) => ({
      tool_name: names[key],
      tool_use_id: ids[key],
      tool_input: inputs[key],
      tool_response: response,
      duration_ms: 3,
    });
    const hooks = [
      ["SessionStart", { source: "startup", model: "claude-sonnet-4-5" }],
      ["UserPromptSubmit", { prompt: `please run it ${PROMPT}` }],
      ["PermissionRequest", { tool_name: "Bash", tool_input: { command: `rm ${INPUT.permission}` } }],
      [
        "PermissionDenied",
        { tool_name: "Bash", tool_use_id: "toolu_denied", tool_input: { command: `curl ${INPUT.denied}` }, reason: "[Rule]" },
      ],
      [
        "PreSkillShellCommand",
        { tool_name: "Bash", command_name: "review", invoked_by: "user", tool_input: { command: `git log ${INPUT.skill}` } },
      ],
      ["PostToolUse", tool("bash", { stdout: RESULT, stderr: "" })],
      // Claude Code's own response to a Write holds the file's body too.
      ["PostToolUse", tool("write", { type: "create", filePath: "/w/notes.txt", content: inputs.write.content })],
      ["PostToolUse", { ...tool("mcp", "[]"), mcp_server: { name: "db", source: "project" } }],
      ["Stop", {}],
      ["SessionEnd", { reason: "other" }],
    ];
    const ofRun = () => capture.bodies().filter((body) => body.context?.claude_code_session_id === native);
    for (const [name, fields] of hooks) {
      const event = { hook_event_name: name, session_id: native, transcript_path: transcript, cwd: root, ...fields };
      const result = await runScript(JSON.stringify(event), env);
      assert.equal(result.code, 0, `${name}: ${result.stderr}`);
      // The turns come after the session's start, as in a real one.
      if (name === "SessionStart") writeTranscript(transcript, native);
    }
    // SessionEnd posts from a detached worker.
    await pollUntil(() => ofRun().some((body) => body.event_type === "session_end"), "session_end");
    return ofRun();
  }

  const EVENTS = [
    "mcp_tool_call",
    "permission_denied",
    "permission_requested",
    "post_call",
    "post_call",
    "pre_call",
    "session_end",
    "session_start",
    "skill_command_requested",
    "tool_call",
    "tool_call",
  ];
  const holding = (bodies, marker) => [...new Set(bodies.flatMap((body) => fieldsWith(body, marker)))].sort();
  const named = (bodies, name) => bodies.filter((body) => (body.signal ?? body.event_type) === name);

  /** What holds whatever the switches say. */
  function assertSound(bodies) {
    assert.deepEqual(bodies.map((body) => body.signal ?? body.event_type).sort(), EVENTS, "the same events");
    for (const body of bodies) {
      assertIngestionContract(body);
      assert.equal(Boolean(body.has_content), body.content != null, `${body.event_type}: has_content says what is there`);
    }
    // The metadata stays.
    assert.deepEqual(named(bodies, "tool_call").map((body) => body.tool_name).sort(), ["Bash", "Write"]);
    const [mcp] = named(bodies, "mcp_tool_call");
    assert.deepEqual([mcp.server_name, mcp.tool_name, mcp.duration_ms], ["db", "query", 3]);
    assert.equal(named(bodies, "permission_requested")[0].signal_data.tool_name, "Bash");
    assert.equal(named(bodies, "permission_denied")[0].signal_data.reason, "[Rule]");
    assert.equal(named(bodies, "skill_command_requested")[0].signal_data.command_name, "review");
  }

  it("with both on, tool input is in the tool's own event, its signal and the model's call", async () => {
    const bodies = await play({});
    assertSound(bodies);
    assert.equal(named(bodies, "session_start")[0].capture_prompts, true);
    assert.deepEqual(holding(bodies, INPUT.bash), [
      "post_call.content.tools.input.command",
      "tool_call.content.tools.input.command",
      "tool_call.tool_input",
    ]);
    // The whitelist keeps a written file's body out of the tool event's
    // input; the model's call and the tool's response hold it.
    assert.deepEqual(holding(bodies, INPUT.write), [
      "post_call.content.tools.input.content",
      "tool_call.content.response.content",
    ]);
    assert.deepEqual(holding(bodies, INPUT.mcp), [
      "mcp_tool_call.content.tool_input.password",
      "post_call.content.tools.input.password",
    ]);
    assert.deepEqual(holding(bodies, INPUT.serverTool), ["post_call.content.response.input.query"]);
    assert.deepEqual(holding(bodies, INPUT.serverMcp), ["post_call.content.response.input.key"]);
    assert.deepEqual(holding(bodies, INPUT.permission), ["permission_requested.signal_data.command"]);
    assert.deepEqual(holding(bodies, INPUT.denied), ["permission_denied.signal_data.command"]);
    assert.deepEqual(holding(bodies, INPUT.skill), ["skill_command_requested.signal_data.command"]);
    // The model's tool_use blocks go as the transcript has them.
    const [first] = named(bodies, "post_call");
    assert.deepEqual(first.content.tools, [call("bash"), call("write"), call("mcp")]);
  });

  it("with tool inputs off, the conversation stays and no tool input is sent", async () => {
    const bodies = await play({ FLIGHTDECK_CAPTURE_TOOL_INPUTS: "false" });
    assertSound(bodies);
    assert.equal(named(bodies, "session_start")[0].capture_prompts, true);
    for (const marker of Object.values(INPUT)) assert.deepEqual(holding(bodies, marker), [], marker);
    const [first] = named(bodies, "post_call");
    const bare = (key, type = "tool_use") => ({ type, id: ids[key], name: names[key] });
    assert.deepEqual(first.content.tools, [bare("bash"), bare("write"), bare("mcp")]);
    assert.deepEqual(first.content.response, [
      { type: "text", text: ANSWER },
      bare("serverTool", "server_tool_use"),
      bare("serverMcp", "mcp_tool_use"),
    ]);
    assert.deepEqual(holding(bodies, PROMPT), ["post_call.content.messages.content", "pre_call.content.messages.content"]);
    assert.deepEqual(holding(bodies, RESULT), ["post_call.content.messages.content.content"]);
    for (const body of named(bodies, "tool_call")) assert.equal(body.tool_input, null);
  });

  for (const toolInputs of ["true", "false"]) {
    it(`with prompts off, no content is sent, tool inputs ${toolInputs === "true" ? "on" : "off"}`, async () => {
      const bodies = await play({ FLIGHTDECK_CAPTURE_PROMPTS: "false", FLIGHTDECK_CAPTURE_TOOL_INPUTS: toolInputs });
      assertSound(bodies);
      assert.equal(named(bodies, "session_start")[0].capture_prompts, false);
      for (const marker of [...Object.values(INPUT), PROMPT, ANSWER, RESULT]) {
        assert.deepEqual(holding(bodies, marker), [], marker);
      }
      for (const body of bodies) {
        assert.equal(Boolean(body.has_content), false, `${body.event_type} claims no content`);
        assert.equal(body.tool_input ?? null, null, `${body.event_type} has no tool_input`);
      }
    });
  }
});
