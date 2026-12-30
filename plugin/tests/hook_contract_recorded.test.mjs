// Hook-contract replay: the hook payloads and transcripts real Claude Code
// versions sent to the hook-recorder plugin (tests/tools/hook-recorder,
// record-scenarios.mjs), replayed through the plugin. Every emitted event
// must satisfy the ingestion validator, and each model call must carry the
// tokens its transcript records, so a Claude Code release that changes a
// hook payload or the transcript format fails here before it drops events
// in the field.
//
// Four scenarios are recorded from both versions: a Bash call that needs
// permission and one that runs, an MCP tool call, a sub-agent, and a slash
// command. 2.1.358 adds eleven, whose payloads and transcripts are pinned
// too. A recording holds structure and usage: but for the texts
// tools/hook-recorder/contract.mjs lists, a placeholder that states its
// length stands where each text was.
//
// Every replay also checks the turn of every event (ARCHITECTURE.md, Plugin
// > Turns): a model call's is the prompt its transcript gives it, any
// other's the prompt of the hook that sent it. The transcripts are complete
// from the start, so the first hook of a scenario that flushes sends the
// calls of later prompts too.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { cpSync, existsSync, mkdtempSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { postCallEventId } from "../hooks/scripts/claude_code/post_call.mjs";
import { subagentOutgoingMessage, subagentResumeMessage } from "../hooks/scripts/claude_code/subagent.mjs";
import {
  assertIngestionContract,
  hookEnv,
  pollUntil,
  privateTmp,
  runScript,
  startCaptureServer,
} from "./contract_harness.mjs";
import { SCENARIO_NAMES } from "./tools/hook-recorder/contract.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
// The scenario of each session of the recording made before the recorder
// wrote its name on every line.
const SCENARIOS_2_1_316 = {
  "fd54b481-1f54-464c-9ebb-4664e8a5ddd0": "bash failure and success",
  "576b365f-4f16-447f-b36b-f0b4b8294f10": "MCP tool call",
  "8400f3d5-15ac-4848-ac56-c14f80a11920": "sub-agent",
  "6891bc81-c674-4741-98af-a5ddcd77254d": "slash command",
};
// The hooks the plugin gets; the recorder registers a few more.
const REGISTERED = new Set(
  Object.keys(JSON.parse(readFileSync(join(HERE, "..", "hooks", "hooks.json"), "utf8")).hooks),
);
// Where the recorded payloads say the transcripts are; the replay points
// them at a copy of the fixture's.
const RECORDED_PROJECT_DIR = "/home/user/.claude/projects/-home-user-project";

const TIMESTAMP_RE = /"timestamp":"([^"]+)"/g;

/** The transcripts under ``dir``, at any depth, and Claude Code's records of its own calls. */
function jsonlFiles(dir) {
  return readdirSync(dir, { recursive: true })
    .filter((name) => /\.jsonl(\.record)?$/.test(String(name)))
    .map((name) => join(dir, String(name)));
}

/**
 * Move every record time in the copied transcripts by one offset, so the
 * newest is a minute old and the spacing between records is kept. The
 * replayed post_call events carry these times, and ingestion refuses an
 * event older than 48 hours; without the move the replay would fail two
 * days after the recording.
 */
function bringTranscriptsToNow(dir) {
  const files = jsonlFiles(dir);
  let newest = -Infinity;
  for (const file of files) {
    for (const [, at] of readFileSync(file, "utf8").matchAll(TIMESTAMP_RE)) {
      const ms = Date.parse(at);
      if (Number.isFinite(ms)) newest = Math.max(newest, ms);
    }
  }
  if (!Number.isFinite(newest)) return;
  const shift = Date.now() - 60_000 - newest;
  for (const file of files) {
    const moved = readFileSync(file, "utf8").replace(TIMESTAMP_RE, (whole, at) => {
      const ms = Date.parse(at);
      return Number.isFinite(ms) ? `"timestamp":"${new Date(ms + shift).toISOString()}"` : whole;
    });
    writeFileSync(file, moved);
  }
}

/** The JSON lines of a recording's file; none when it has no such file. */
function readJsonLines(path) {
  if (!existsSync(path)) return [];
  return readFileSync(path, "utf8").split("\n").filter(Boolean).map((line) => JSON.parse(line));
}

/**
 * One version's recording, with its transcripts copied to a temp directory
 * and the paths in the payloads pointing there: ``hooks(scenario)`` the
 * scenario's recorded hooks in order, ``timings(scenario)`` what was
 * written to the transcript around its SubagentStop and Interrupt hooks.
 */
function loadRecording(version) {
  const fixture = join(HERE, "fixtures", `claude-code-${version}`);
  const transcripts = mkdtempSync(join(privateTmp, "transcripts-"));
  cpSync(join(fixture, "transcripts"), transcripts, { recursive: true });
  bringTranscriptsToNow(transcripts);
  const moved = (rec) => JSON.parse(JSON.stringify(rec).split(RECORDED_PROJECT_DIR).join(transcripts));
  const scenarios = new Map();
  for (const rec of readJsonLines(join(fixture, "hooks.jsonl")).map(moved)) {
    const name = rec.scenario ?? SCENARIOS_2_1_316[rec.input.session_id];
    if (!scenarios.has(name)) scenarios.set(name, []);
    scenarios.get(name).push(rec);
  }
  const timings = readJsonLines(join(fixture, "timings.jsonl"));
  return {
    transcripts,
    scenarios,
    hooks: (name) => scenarios.get(name),
    timings: (name) => timings.filter((t) => t.scenario === name),
  };
}

/** Each real model call in a transcript, in order: its event's id, the
 * prompt of the user record before it, the model that answered and the one
 * asked for, and the input (cache reads and writes included) and output
 * tokens of its last streamed record. */
function transcriptCalls(path) {
  const calls = new Map();
  let prompt;
  for (const line of readFileSync(path, "utf8").split("\n")) {
    if (!line) continue;
    const rec = JSON.parse(line);
    // In the recordings every user record names its prompt.
    if (rec.type === "user") prompt = rec.promptId;
    const message = rec.type === "assistant" ? rec.message : null;
    if (!message?.id || message.model === "<synthetic>") continue;
    const u = message.usage ?? {};
    calls.set(message.id, {
      id: postCallEventId(message.id),
      turn: calls.get(message.id)?.turn ?? prompt,
      model: message.model,
      requested: rec.requestedModel,
      input: (u.input_tokens ?? 0) + (u.cache_read_input_tokens ?? 0) + (u.cache_creation_input_tokens ?? 0),
      output: u.output_tokens ?? 0,
    });
  }
  return [...calls.values()];
}

/** The one recorded payload of a hook in a scenario. */
function only(recs, hookName) {
  const found = recs.filter((r) => r.input.hook_event_name === hookName);
  assert.equal(found.length, 1, `one ${hookName}`);
  return found[0].input;
}

const promptIds = (recs, hookName) =>
  recs.filter((r) => r.input.hook_event_name === hookName).map((r) => r.input.prompt_id);

const signals = (posted, name) => posted.filter((b) => b.event_type === "session_signal" && b.signal === name);

/** Whether ``body`` belongs to a turn (ARCHITECTURE.md, Turn and call links). */
function inTurn(body) {
  if (body.event_type === "session_start") return Boolean(body.parent_session_id);
  return !["session_end", "directive_result"].includes(body.event_type);
}

let capture;
before(async () => {
  capture = await startCaptureServer();
});
after(() => capture.server.close());

/** Replay one recorded session; returns the Flightdeck session id and
 * every event the plugin posted for it, sub-agents included. */
async function replay(recs) {
  const sessionId = randomUUID();
  const from = capture.bodies().length;
  // State of its own: a scenario replayed twice sends its calls twice.
  const data = mkdtempSync(join(privateTmp, "data-"));
  for (const rec of recs) {
    if (!REGISTERED.has(rec.input.hook_event_name)) continue;
    const sentBefore = capture.bodies().length;
    const result = await runScript(
      JSON.stringify(rec.input),
      hookEnv(rec.env, {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: sessionId,
        CLAUDE_PLUGIN_DATA: data,
      }),
    );
    assert.equal(result.code, 0, `${rec.input.hook_event_name}: ${result.stderr}`);
    assert.equal(result.stderr, "", `${rec.input.hook_event_name} wrote to stderr`);
    for (const body of capture.bodies().slice(sentBefore).filter((b) => b.event_type !== "post_call")) {
      const prompt = inTurn(body) ? rec.input.prompt_id : undefined;
      assert.equal(body.turn_id, prompt, `the turn of ${rec.input.hook_event_name}'s ${body.event_type}`);
    }
  }
  await pollUntil(
    () => capture.bodies().slice(from).some((b) => b.event_type === "session_end" && b.session_id === sessionId),
    "session_end from the detached worker",
  );
  const posted = capture.bodies().slice(from);
  for (const body of posted) assertIngestionContract(body);
  return { sessionId, posted };
}

const isCompaction = (call) => call.provider_metadata.query_source === "compact";
const callsOf = (posted, sessionId) => posted.filter((b) => b.event_type === "post_call" && b.session_id === sessionId);

function checkCalls(posted, sessionId, transcriptPath) {
  // A compaction's call is in no transcript; its tests check it.
  const calls = callsOf(posted, sessionId).filter((b) => !isCompaction(b));
  const expected = transcriptCalls(transcriptPath);
  assert.ok(expected.length > 0, `the transcript records model calls (${transcriptPath})`);
  assert.deepEqual(
    calls.map((c) => ({
      id: c.id,
      turn: c.turn_id,
      model: c.model_served,
      requested: c.model_requested,
      input: c.tokens_input,
      output: c.tokens_output,
    })),
    expected,
    "one post_call per model call, with the transcript's prompt, models and tokens",
  );
}

function checkLifecycle(posted, sessionId) {
  const own = posted.filter((b) => b.session_id === sessionId).map((b) => b.event_type);
  assert.equal(own.filter((t) => t === "session_start").length, 1, "one session_start");
  assert.equal(own.filter((t) => t === "session_end").length, 1, "one session_end");
  assert.equal(own[0], "session_start");
  assert.equal(own.at(-1), "session_end");
}

/** Replays a scenario and checks what holds for every one of them. */
async function checkReplay(recs) {
  const { sessionId, posted } = await replay(recs);
  // Recorded in the sandbox, which no Claude Code session started.
  assert.ok(posted.every((b) => b.context.child_session === undefined), "no event says it is a child session's");
  checkLifecycle(posted, sessionId);
  checkCalls(posted, sessionId, recs[0].input.transcript_path);
  return { sessionId, posted };
}

// Token counts read off the recorded transcripts, [input, output] per call
// of the Bash scenario: transcriptCalls shares the plugin's token rule
// (input counts cache reads and writes), and these pin the rule itself.
const BASH_CALL_TOKENS = {
  "2.1.316": [
    [22073, 203],
    [25162, 62],
  ],
  "2.1.358": [
    [18371, 169],
    [18691, 251],
  ],
};

// The same for the call of the compaction scenario: [input, of it cache
// reads, cache writes, output].
const COMPACTION_TOKENS = [20190, 18426, 0, 561];

for (const version of Object.keys(BASH_CALL_TOKENS)) {
  describe(`recorded Claude Code ${version} hooks replayed through the plugin`, () => {
    const recording = loadRecording(version);

    it("a permission request is a session_signal and the Bash call a tool_call", async () => {
      const recs = recording.hooks("bash failure and success");
      const { posted } = await checkReplay(recs);
      assert.ok(posted.some((b) => b.event_type === "session_signal" && b.signal === "permission_requested"));
      assert.deepEqual(
        posted.filter((b) => b.event_type === "tool_call").map((b) => b.tool_name),
        ["Bash"],
      );
      assert.deepEqual(
        posted.filter((b) => b.event_type === "post_call").map((b) => [b.tokens_input, b.tokens_output]),
        BASH_CALL_TOKENS[version],
      );
      const start = posted[0];
      assert.equal(start.context.entrypoint, "sdk-cli");
      assert.equal(start.context.claude_code_session_id, recs[0].input.session_id);
    });

    it("an MCP tool call is an mcp_tool_call naming its server", async () => {
      const { posted } = await checkReplay(recording.hooks("MCP tool call"));
      const [mcp] = posted.filter((b) => b.event_type === "mcp_tool_call");
      assert.equal(mcp.server_name, "flightdeck-mcp-reference");
      assert.equal(mcp.tool_name, "echo");
    });

    it("a sub-agent is a child session with its own calls, from its own transcript", async () => {
      const recs = recording.hooks("sub-agent");
      const { sessionId, posted } = await checkReplay(recs);
      const childStart = posted.filter((b) => b.event_type === "session_start" && b.session_id !== sessionId);
      assert.equal(childStart.length, 1, "one session_start for the sub-agent");
      const child = childStart[0];
      assert.equal(child.parent_session_id, sessionId);
      assert.equal(child.agent_role, "general-purpose");
      checkLifecycle(posted, child.session_id);
      checkCalls(posted, child.session_id, only(recs, "SubagentStop").agent_transcript_path);
      assert.ok(
        posted.some((b) => b.event_type === "tool_call" && b.session_id === child.session_id && b.tool_name === "Bash"),
        "the sub-agent's Bash call is its own tool_call",
      );
    });

    it("a slash command is a command_expanded session_signal", async () => {
      const { posted } = await checkReplay(recording.hooks("slash command"));
      assert.ok(posted.some((b) => b.event_type === "session_signal" && b.signal === "command_expanded"));
    });

    it("the fixture's transcripts are the ones the scenarios name", () => {
      const names = readdirSync(recording.transcripts).filter((n) => n.endsWith(".jsonl"));
      const named = [...recording.scenarios.values()].map((recs) => `${recs[0].input.session_id}.jsonl`);
      assert.deepEqual(named.sort(), names.sort());
    });
  });
}

describe("what Claude Code 2.1.358 sends beyond the four scenarios", () => {
  const recording = loadRecording("2.1.358");
  const transcript = (recs) => readJsonLines(recs[0].input.transcript_path);
  /** The outcomes of the calls Claude Code made for itself in a session. */
  const ownCalls = (recs) =>
    readJsonLines(
      join(recs[0].input.transcript_path.replace(/\.jsonl$/, ""), "subagents", "model-calls", "calls.jsonl.record"),
    ).filter((r) => r.attachment?.came);
  /** An outcome's time as recorded, before the replay moved it (the hooks' times are not moved). */
  const recordedOutcomeTime = (outcome) => {
    const session = `${outcome.sessionId}/subagents/model-calls/calls.jsonl.record`;
    return readJsonLines(join(HERE, "fixtures", "claude-code-2.1.358", "transcripts", session)).find((r) => r.uuid === outcome.uuid).timestamp;
  };

  it("holds every scenario the recorder runs", () => {
    assert.deepEqual([...recording.scenarios.keys()], SCENARIO_NAMES);
  });

  it("a shell command embedded in a command file fires PreSkillShellCommand and no PreToolUse", async () => {
    const recs = recording.hooks("slash command");
    const input = only(recs, "PreSkillShellCommand");
    assert.equal(input.tool_name, "Bash");
    assert.equal(input.tool_input.command, "echo embedded");
    assert.equal(input.command_name, "fdprobe");
    assert.equal(input.command_source, "projectSettings");
    assert.equal(input.invoked_by, "user");
    assert.deepEqual(
      recs.filter((r) => r.input.hook_event_name === "PreToolUse").map((r) => r.input.tool_input.command),
      ["echo from-command"],
    );
    // It names no tool call of the transcript.
    assert.doesNotMatch(input.tool_use_id, /^toolu_/);
    const { posted } = await checkReplay(recs);
    assert.deepEqual(
      signals(posted, "skill_command_requested").map((b) => b.signal_data),
      [{
        tool_name: "Bash",
        command_name: "fdprobe",
        command_source: "projectSettings",
        invoked_by: "user",
        command: "echo embedded",
      }],
    );
  });

  for (const scenario of ["interrupted command", "interrupted answer"]) {
    it(`${scenario}: Interrupt says who stopped the turn, after the marker is written`, async () => {
      const recs = recording.hooks(scenario);
      const input = only(recs, "Interrupt");
      assert.equal(input.source, "user");
      assert.equal(input.reason, "stop");
      assert.equal(input.via, "client");
      const [cutOff, resumed] = promptIds(recs, "UserPromptSubmit");
      assert.equal(input.prompt_id, cutOff);
      assert.deepEqual(promptIds(recs, "Stop"), [resumed], "the interrupted turn has no Stop");

      const [timing] = recording.timings(scenario);
      const marker = timing.before.find((r) => r.interrupt_marker);
      assert.ok(marker, "the marker was on disk when the hook started");
      assert.ok(marker.stamped_ms <= 0);
      assert.deepEqual(timing.after, [], "nothing is written to the cut-off turn after the hook");
      const { posted } = await checkReplay(recs);
      const [signal, ...others] = signals(posted, "turn_ended");
      assert.deepEqual(others, []);
      assert.deepEqual(signal.signal_data, { outcome: "interrupted", interrupted_by: "user", reason: "stop", via: "client" });
      // The cut-off call goes out with the interrupt, not with a later hook.
      const calls = posted.filter((b) => b.event_type === "post_call");
      assert.equal(calls.length, 2);
      assert.ok(posted.indexOf(calls[0]) < posted.indexOf(signal));
    });
  }

  it("an interrupted command has no post-tool hook, only an error result in the transcript, and is one interrupted tool_call", async () => {
    const recs = recording.hooks("interrupted command");
    const toolUseId = only(recs, "PreToolUse").tool_use_id;
    assert.ok(!recs.some((r) => /^PostToolUse/.test(r.input.hook_event_name)));
    const result = transcript(recs)
      .flatMap((r) => (Array.isArray(r.message?.content) ? r.message.content : []))
      .find((b) => b.type === "tool_result" && b.tool_use_id === toolUseId);
    assert.equal(result.is_error, true);

    const { posted } = await checkReplay(recs);
    const [call, ...others] = posted.filter((b) => b.event_type === "tool_call");
    assert.deepEqual(others, []);
    assert.equal(call.tool_name, "Bash");
    assert.equal(call.tool_use_id, toolUseId);
    assert.equal(call.error.interrupted, true);
    assert.equal(call.duration_ms, null);
    assert.deepEqual(JSON.parse(call.tool_input), { command: "touch started && sleep 30" });
    assert.ok(posted.indexOf(call) < posted.indexOf(signals(posted, "turn_ended")[0]));
  });

  it("an answer cut off while it is written has no stop_reason", () => {
    const records = transcript(recording.hooks("interrupted answer"));
    const marker = records.findIndex((r) => r.message?.content?.[0]?.text === "[Request interrupted by user]");
    const cutOff = records.slice(0, marker).filter((r) => r.type === "assistant");
    assert.ok(cutOff.length > 0);
    for (const record of cutOff) assert.equal(record.message.stop_reason, null);
    const ids = new Set(cutOff.map((r) => r.message.id));
    assert.equal(ids.size, 1);
    assert.ok(!records.slice(marker).some((r) => ids.has(r.message?.id)), "it is never written again");
  });

  it("a command moved to the background answers PostToolUse with an empty success", async () => {
    const recs = recording.hooks("background move");
    const input = recs.find((r) => r.input.hook_event_name === "PostToolUse" && r.input.tool_name === "Bash").input;
    assert.equal(input.tool_response.stdout, "");
    assert.equal(input.tool_response.interrupted, false);
    assert.equal(typeof input.tool_response.backgroundTaskId, "string");
    assert.equal(input.tool_response.timedOutAfterMs, 2000);
    const { posted } = await checkReplay(recs);
    const bash = posted.filter((b) => b.event_type === "tool_call" && b.tool_name === "Bash");
    assert.equal(bash.length, 1);
    assert.equal(bash[0].error, undefined, "reported as a success");
  });

  it("a plugin's DirectoryAdded hook runs, naming the directory", async () => {
    const recs = recording.hooks("directory added");
    const input = only(recs, "DirectoryAdded");
    assert.equal(input.directory, "/home/user/project/other-repo");
    assert.equal(input.source, "register_repo_root");
    const { posted } = await checkReplay(recs);
    assert.deepEqual(
      signals(posted, "directory_added").map((b) => b.signal_data),
      [{ source: "register_repo_root", directory: "/home/user/project/other-repo" }],
    );
  });

  it("an attached image is listed on UserPromptSubmit and kept in the transcript", async () => {
    const recs = recording.hooks("attachment");
    const [attachment, ...rest] = only(recs, "UserPromptSubmit").attachments;
    assert.deepEqual(rest, []);
    assert.equal(attachment.type, "image");
    assert.equal(attachment.media_type, "image/png");
    assert.equal(typeof attachment.file_path, "string");
    const prompt = transcript(recs).find((r) => r.type === "user");
    assert.deepEqual(
      prompt.message.content.map((b) => b.type),
      ["text", "image"],
    );
    await checkReplay(recs);
  });

  it("hooks and requestedModel carry the [1m] tag, the answering model does not", async () => {
    const recs = recording.hooks("tagged model");
    for (const name of ["PreToolUse", "PostToolUse", "Stop"]) {
      const input = only(recs, name);
      assert.equal(input.model, "claude-sonnet-4-6[1m]");
      assert.equal(input.context_window.context_window_size, 1_000_000);
    }
    const turns = transcript(recs).filter((r) => r.type === "assistant");
    for (const turn of turns) {
      assert.equal(turn.requestedModel, "claude-sonnet-4-6[1m]");
      assert.equal(turn.message.model, "claude-sonnet-4-6");
    }
    const { posted } = await checkReplay(recs);
    for (const call of posted.filter((b) => b.event_type === "post_call")) {
      assert.equal(call.model, "claude-sonnet-4-6");
      assert.equal(call.model_requested, "claude-sonnet-4-6[1m]");
      assert.equal(call.model_served, "claude-sonnet-4-6");
    }
  });

  it("a hand-back is SubagentStop's last message, and the sub-agent's last turn", async () => {
    const recs = recording.hooks("hand-back");
    const stop = only(recs, "SubagentStop");
    const records = readJsonLines(stop.agent_transcript_path).filter((r) => !r.omitted);
    const last = records.findLastIndex((r) => r.type === "assistant");
    const call = records[last].message.content.find((b) => b.type === "tool_use");
    assert.equal(call.name, "SubagentHandback");
    assert.equal(call.input.message, stop.last_assistant_message);
    // Only the call's result follows it.
    assert.deepEqual(
      records.slice(last + 1).map((r) => r.message.content.map((b) => b.type)),
      [["tool_result"]],
    );

    const [timing] = recording.timings("hand-back");
    assert.ok(timing.watched_ms >= 3000);
    assert.ok(timing.before.some((r) => r.blocks?.includes("tool_use SubagentHandback")), "on disk when the hook started");
    assert.ok(!timing.after.some((r) => r.type === "assistant"), "no turn follows within 3 s");

    const { sessionId, posted } = await checkReplay(recs);
    const child = posted.find((b) => b.event_type === "session_start" && b.session_id !== sessionId);
    checkCalls(posted, child.session_id, stop.agent_transcript_path);
    const own = posted.filter((b) => b.session_id === child.session_id);
    const end = own.findIndex((b) => b.event_type === "session_end");
    assert.ok(end > own.findLastIndex((b) => b.event_type === "post_call"), "the end follows every call");
    assert.equal(own[end].outgoing_message.body, call.input.message);

    // Claude Code runs the hand-back's own PostToolUse after SubagentStop;
    // the timeline, which goes by time, has the end last all the same.
    const names = recs.filter((r) => r.input.agent_id).map((r) => `${r.input.hook_event_name} ${r.input.tool_name ?? ""}`);
    assert.ok(names.indexOf("PostToolUse SubagentHandback") > names.indexOf("SubagentStop "));
    const handback = own.find((b) => b.tool_name === "SubagentHandback");
    assert.ok(Date.parse(handback.timestamp) < Date.parse(own[end].timestamp));
    assert.equal(own.filter((b) => b.event_type === "session_start").length, 1, "the late hook starts nothing");
  });

  it("a sub-agent resumed after a hand-back that ends in plain text reports that text", () => {
    const recs = recording.hooks("resumed after a hand-back");
    const [first, second] = recs.filter((r) => r.input.hook_event_name === "SubagentStop").map((r) => r.input);
    assert.equal(first.agent_id, second.agent_id);
    assert.notEqual(first.last_assistant_message, second.last_assistant_message, "two reports the checks below can tell apart");
    const records = readJsonLines(second.agent_transcript_path).filter((r) => !r.omitted);
    const handbacks = records.flatMap((r) => (Array.isArray(r.message.content) ? r.message.content : [])).filter((b) => b.name === "SubagentHandback");
    assert.deepEqual(handbacks.map((b) => b.input.message), [first.last_assistant_message], "one hand-back, of the first run");
    const paths = { subagentTranscript: second.agent_transcript_path, parentTranscript: second.transcript_path, role: second.agent_type };
    // From the hook, and from the transcript alone, as a retry reads it.
    assert.equal(subagentOutgoingMessage({ hookEvent: second, ...paths }), second.last_assistant_message);
    assert.equal(subagentOutgoingMessage({ hookEvent: {}, ...paths }), second.last_assistant_message);
    // What it was resumed with, although it has answered by now.
    const resumed = records.find((r) => r.origin?.kind === "coordinator");
    assert.equal(subagentResumeMessage({ ...paths, since: Date.parse(resumed.timestamp) }), resumed.message.content);
  });

  it("a sub-agent an interrupt cuts off has no SubagentStop, only the marker, and is ended as interrupted", async () => {
    const recs = recording.hooks("interrupted sub-agent");
    assert.ok(!recs.some((r) => r.input.hook_event_name === "SubagentStop"));
    const { sessionId, posted } = await checkReplay(recs);
    const child = posted.find((b) => b.event_type === "session_start" && b.session_id !== sessionId);
    checkLifecycle(posted, child.session_id);
    const { agent_id: agent } = only(recs, "SubagentStart");
    const path = join(recs[0].input.transcript_path.replace(/\.jsonl$/, ""), "subagents", `agent-${agent}.jsonl`);
    checkCalls(posted, child.session_id, path);
    const marker = readJsonLines(path).at(-1);
    assert.match(marker.message.content[0].text, /^\[Request interrupted/);
    const end = posted.find((b) => b.event_type === "session_end" && b.session_id === child.session_id);
    assert.equal(end.end_reason, "interrupted");
    assert.equal(end.timestamp, marker.timestamp);
    assert.equal(end.outgoing_message, undefined);
    assert.ok(posted.indexOf(end) < posted.indexOf(signals(posted, "turn_ended")[0]), "with the interrupt, not a later hook");
  });

  it("a compaction is a prompt of its own, and the next prompt has a new id", async () => {
    const recs = recording.hooks("compaction");
    const [first, next] = promptIds(recs, "UserPromptSubmit");
    const compact = only(recs, "PreCompact");
    assert.equal(compact.trigger, "manual");
    assert.equal(new Set([first, compact.prompt_id, next]).size, 3);
    // /compact fires no UserPromptSubmit and no Stop.
    assert.deepEqual(promptIds(recs, "UserPromptSubmit"), [first, next]);
    assert.deepEqual(promptIds(recs, "Stop"), [first, next]);
    assert.equal(only(recs, "PostCompact").prompt_id, compact.prompt_id);
    const restart = recs.find((r) => r.input.hook_event_name === "SessionStart" && r.input.source === "compact");
    assert.equal(restart.input.prompt_id, compact.prompt_id);
    // One session and one transcript throughout.
    assert.equal(new Set(recs.map((r) => r.input.transcript_path)).size, 1);
    assert.equal(new Set(recs.map((r) => r.input.session_id)).size, 1);
    // Its SubagentStop is of no sub-agent (below), so no child is reported.
    const { sessionId, posted } = await checkReplay(recs);
    assert.deepEqual(posted.filter((b) => b.session_id !== sessionId), []);
  });

  it("the call that writes a compaction's summary ends with a SubagentStop of no sub-agent", () => {
    const recs = recording.hooks("compaction");
    const stop = only(recs, "SubagentStop");
    assert.equal(stop.agent_type, "");
    assert.equal(stop.prompt_id, only(recs, "PreCompact").prompt_id);
    assert.ok(!recs.some((r) => r.input.hook_event_name === "SubagentStart"));
    assert.equal(existsSync(stop.agent_transcript_path), false, "the transcript it names is never written");
    assert.equal(ownCalls(recs).length, 1);
  });

  it("the call that compacts a session is sent once, among the turns, with its own tokens", async () => {
    const recs = recording.hooks("compaction");
    const { sessionId, posted } = await checkReplay(recs);
    const calls = callsOf(posted, sessionId);
    assert.deepEqual(calls.map(isCompaction), [false, false, true, false, false]);
    const call = calls[2];
    const [outcome] = ownCalls(recs);
    // Read off the recording; input counts the cache.
    assert.deepEqual([call.tokens_input, call.tokens_cache_read, call.tokens_cache_creation, call.tokens_output], COMPACTION_TOKENS);
    assert.equal(call.model, "claude-haiku-5-5");
    assert.equal(call.timestamp, outcome.timestamp);
    assert.equal(call.provider_metadata.request_id, outcome.attachment.came.requestId);
    // /compact is a prompt of its own, between the two around it.
    const [first, next] = promptIds(recs, "UserPromptSubmit");
    assert.deepEqual(calls.map((c) => c.turn_id), [first, first, only(recs, "PreCompact").prompt_id, next, next]);
    assert.equal(calls.at(-1).tokens_used_session, calls.reduce((sum, c) => sum + c.tokens_total, 0));
    // It was on disk before the hooks that end a compaction ran.
    for (const hook of ["SubagentStop", "PostCompact"]) {
      const { at } = recs.find((r) => r.input.hook_event_name === hook);
      assert.ok(Date.parse(recordedOutcomeTime(outcome)) < Date.parse(at), hook);
    }
  });

  it("a sub-agent's compactions are on its child session, though one file holds them and the session's own", async () => {
    const recs = recording.hooks("sub-agent compaction");
    const { sessionId, posted } = await checkReplay(recs);
    const child = posted.find((b) => b.event_type === "session_start" && b.session_id !== sessionId);
    const compactions = (id) => callsOf(posted, id).filter(isCompaction).map((c) => c.provider_metadata.request_id);
    // Claude Code runs a sub-agent's PostCompact with the sub-agent's id.
    const agents = recs.filter((r) => r.input.hook_event_name === "PostCompact").map((r) => r.input.agent_id);
    const requests = ownCalls(recs).map((r) => r.attachment.came.requestId);
    assert.deepEqual(agents.map(Boolean), [true, true, false]);
    assert.deepEqual(compactions(child.session_id), requests.slice(0, 2));
    assert.deepEqual(compactions(sessionId), requests.slice(2));
    // An automatic one is of the prompt it interrupts; the sub-agent's is its parent's.
    const [first, woken] = promptIds(recs, "UserPromptSubmit");
    const turnsOf = (id) => callsOf(posted, id).filter(isCompaction).map((c) => c.turn_id);
    assert.deepEqual([turnsOf(child.session_id), turnsOf(sessionId)], [[first, first], [woken]]);
    assert.deepEqual([...new Set(posted.map((b) => b.session_id))].sort(), [sessionId, child.session_id].sort());
  });

  it("the transcript marks a compaction, its summary and /compact under the compaction's prompt id", () => {
    const recs = recording.hooks("compaction");
    const [first, next] = promptIds(recs, "UserPromptSubmit");
    const compactId = only(recs, "PreCompact").prompt_id;
    const records = transcript(recs);
    const at = records.findIndex((r) => r.type === "system" && r.subtype === "compact_boundary");
    const boundary = records[at];
    // The boundary has no prompt id. It starts a new chain of parents, and
    // names the last record of the old one.
    assert.equal(boundary.promptId, undefined);
    assert.equal(boundary.parentUuid, null);
    assert.equal(boundary.logicalParentUuid, records[at - 1].uuid);
    assert.equal(boundary.compactMetadata.trigger, "manual");
    const summary = records[at + 1];
    assert.equal(summary.isCompactSummary, true);
    assert.equal(summary.parentUuid, boundary.uuid);
    assert.equal(summary.promptId, compactId);

    const users = records.filter((r) => r.type === "user");
    assert.ok(users.every((r) => typeof r.promptId === "string"), "every user record has a prompt id");
    assert.deepEqual([...new Set(users.map((r) => r.promptId))], [first, compactId, next]);
    // The records of the command itself are written after the summary, with
    // the earlier time at which it was typed: file order is not time order.
    const command = records.find((r) => String(r.message?.content).includes("<command-name>/compact</command-name>"));
    assert.ok(records.indexOf(command) > at);
    assert.ok(Date.parse(command.timestamp) < Date.parse(boundary.timestamp));

    // The next prompt hangs from the summary: its chain of parents ends at
    // the boundary and meets no turn from before it.
    const byUuid = new Map(records.map((r) => [r.uuid, r]));
    const chain = [];
    for (let r = records.find((u) => u.promptId === next); r; r = byUuid.get(r.parentUuid)) chain.push(r);
    assert.equal(chain.at(-1), boundary);
    assert.equal(chain.at(-2), summary);
    assert.ok(!chain.some((r) => r.type === "assistant"));
  });
});
