// The tools that record the contract fixtures: what a recording keeps, the
// check that it names nobody, the watch on a transcript, the driver of a
// streamed run, and the comparison of the hook types. No Claude Code runs.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { appendFileSync, chmodSync, existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { delimiter, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { pollUntil } from "./contract_harness.mjs";
import { startClaude } from "./tools/claude-stream.mjs";
import { buildStopFailureEvent } from "../hooks/scripts/claude_code/stop_failure.mjs";
import { subagentResumeMessage, subagentResumedAfterFinalTurn } from "../hooks/scripts/claude_code/subagent.mjs";
import { readTurns } from "../hooks/scripts/claude_code/transcript.mjs";
import {
  ASSERTED_TEXTS,
  HOOK_INPUT,
  MARKERS,
  META,
  PROMPTS,
  TIMING,
  hookShape,
  transcriptShape,
} from "./tools/hook-recorder/contract.mjs";
import { identityLeaks, outsideContract, reduceFile, scrubber } from "./tools/hook-recorder/fixture.mjs";
import { watchedTranscript } from "./tools/hook-recorder/transcript-lines.mjs";
import { lineDiff, report, sdkVersion } from "./tools/hook-types/diff.mjs";

const RECORDER = join(dirname(fileURLToPath(import.meta.url)), "tools", "hook-recorder");
const jsonl = (records) => records.map((r) => JSON.stringify(r) + "\n").join("");

let dir;
before(() => {
  dir = mkdtempSync(join(tmpdir(), "fd-recorder-test-"));
});
after(() => rmSync(dir, { recursive: true, force: true }));

// Every file of every recording, so that a new one is checked without being named here.
const FIXTURES = join(RECORDER, "..", "..", "fixtures");
// opencode/ is not a recording of Claude Code: it is what the plugin sends
// for OpenCode's. The contract is not its shape; it is still searched for
// identities.
const CLAUDE_CODE_RECORDINGS = readdirSync(FIXTURES).filter((name) => name !== "opencode");
function recordedFiles(recording) {
  const path = join(FIXTURES, recording);
  if (statSync(path).isFile()) return [path];
  return readdirSync(path, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile())
    .map((entry) => join(entry.parentPath, entry.name));
}

const reduced = (name, records) =>
  reduceFile(name, jsonl(records)).split("\n").filter(Boolean).map((line) => JSON.parse(line));
const reducedRecord = (record) => reduced("s.jsonl", [record])[0];
const reducedInput = (input) => reduced("hooks.jsonl", [{ env: {}, input }])[0].input;

describe("what a recorded transcript keeps", () => {
  it("keeps a turn's ids, times, model and usage, and drops the fields the plugin does not read", () => {
    const read = {
      type: "assistant",
      uuid: "u2",
      parentUuid: "u1",
      timestamp: "2026-01-01T00:00:00.000Z",
      requestId: "req_1",
      requestedModel: "claude-x[1m]",
      message: {
        id: "msg_1",
        model: "claude-x",
        stop_reason: "tool_use",
        usage: { input_tokens: 1, output_tokens: 2, cache_creation: { ephemeral_1h_input_tokens: 3 } },
      },
    };
    const record = structuredClone(read);
    Object.assign(record, { cwd: "/home/user/project", gitBranch: "HEAD", account: "acc_1" });
    Object.assign(record.message, { container: null });
    Object.assign(record.message.usage, { iterations: [{ input_tokens: 1 }] });
    assert.deepEqual(reducedRecord(record), read);
  });

  it("puts a placeholder with the text's length where a text was, one word too", () => {
    const { message } = reducedRecord({
      type: "assistant",
      uuid: "1",
      message: {
        content: [
          { type: "text", text: "Paris" },
          { type: "tool_use", id: "t1", name: "Write", caller: { type: "direct" }, input: { file_path: "/a b", lines: 3, content: "é𝄞\n" } },
        ],
      },
    });
    assert.deepEqual(message.content, [
      { type: "text", text: "[model text: 5 characters]" },
      {
        type: "tool_use",
        id: "t1",
        name: "Write",
        input: { file_path: "[model text: 4 characters]", lines: 3, content: "[model text: 2 characters]\n" },
      },
    ]);
  });

  it("keeps whether a text was empty", () => {
    assert.deepEqual(reducedInput({ tool_response: { stdout: "", stderr: " \n" } }).tool_response, { stdout: "", stderr: " \n" });
  });

  it("says of a user record whether someone wrote it or Claude Code", () => {
    const of = (fields) => reducedRecord({ type: "user", uuid: "1", message: { content: "words here" }, ...fields }).message.content;
    assert.equal(of({}), "[prompt: 10 characters]");
    for (const fields of [{ isMeta: true }, { isCompactSummary: true }, { origin: { kind: "peer", body: "words" } }]) {
      assert.equal(of(fields), "[Claude Code text: 10 characters]");
    }
  });

  it("keeps a tool result's place, call and error flag, and no copy of its output", () => {
    const record = {
      type: "user",
      uuid: "1",
      toolCallEnded: "stopped_during_run",
      toolUseResult: { stdout: "the output" },
      message: {
        content: [
          { type: "tool_result", tool_use_id: "t1", is_error: true, content: [{ type: "text", text: "the output" }] },
          { type: "tool_result", tool_use_id: "t2", content: "the output" },
        ],
      },
    };
    const placeholder = "[tool output: 10 characters]";
    assert.deepEqual(reducedRecord(record), {
      type: "user",
      uuid: "1",
      toolCallEnded: "stopped_during_run",
      message: {
        content: [
          { type: "tool_result", tool_use_id: "t1", is_error: true, content: [{ type: "text", text: placeholder }] },
          { type: "tool_result", tool_use_id: "t2", content: placeholder },
        ],
      },
    });
  });

  it("empties a thinking block, whose signature can name the API organization", () => {
    const { message } = reducedRecord({
      type: "assistant",
      uuid: "1",
      message: {
        content: [
          { type: "thinking", thinking: "hm", signature: "EvkBCkYIBxgC+/=" },
          { type: "redacted_thinking", data: "EvkBCkYIBxgC+/=" },
        ],
      },
    });
    assert.deepEqual(message.content, [{ type: "thinking", thinking: "", signature: "" }, { type: "redacted_thinking" }]);
  });

  it("keeps nothing of a signature in JSON inside a text", () => {
    const content = JSON.stringify([{ type: "thinking", signature: "EvkBCkYIBxgC+/=" }]);
    const text = reduceFile("s.jsonl", jsonl([{ type: "user", uuid: "1", message: { content } }]));
    assert.ok(!/signature|EvkB/.test(text));
  });

  it("cuts every other record down to its place in the chain", () => {
    const secret = "the user's connectors";
    const text = jsonl([
      { type: "attachment", uuid: "1", parentUuid: null, cwd: secret, attachment: { type: "environment", source: "x", text: secret } },
      { type: "system", subtype: "stop_hook_summary", uuid: "2", parentUuid: "1", hookInfos: [secret] },
      { type: "api-request", tools: [secret] },
    ]);
    const kept = reduceFile("s.jsonl", `${text}{"type":"user","cut off`);
    assert.deepEqual(kept.trim().split("\n").map((line) => JSON.parse(line)), [
      { omitted: true, type: "attachment", uuid: "1", parentUuid: null, attachment: { type: "environment" } },
      { omitted: true, type: "system", subtype: "stop_hook_summary", uuid: "2", parentUuid: "1" },
    ]);
  });

  it("keeps the outcome of a call Claude Code made for itself, and what the plugin reads of its request", () => {
    const own = { agentId: "model-calls", type: "attachment" };
    const came = { requestId: "req_1", stop_reason: "end_turn", usage: { output_tokens: 5 } };
    const read = { model: "claude-x", output_config: { effort: "low" }, from: { runs: [{ agentId: "a1" }, {}] } };
    const sent = {
      ...read,
      output_config: { ...read.output_config, format: "f" },
      from: { runs: [{ agentId: "a1", first: "a" }, { count: 2 }], edited: ["e"] },
      betas: ["a-beta"],
    };
    assert.deepEqual(
      reduced("calls.jsonl.record", [
        { ...own, uuid: "1", attachment: { type: "model_call", source: "compact", sent } },
        { type: "user", uuid: "2", parentUuid: "1", agentId: "model-calls", message: { content: "a prompt of Claude Code" } },
        { ...own, uuid: "3", attachment: { type: "model_call", source: "compact", came: { ...came, isAborted: false } } },
      ]),
      [
        { omitted: true, type: "attachment", uuid: "1", attachment: { type: "model_call", source: "compact", sent: read } },
        { omitted: true, type: "user", uuid: "2", parentUuid: "1" },
        { ...own, uuid: "3", attachment: { type: "model_call", source: "compact", came } },
      ],
    );
  });

  it("keeps the role and the call of a sub-agent's meta file, and not what the model called it", () => {
    const meta = { agentType: "general-purpose", toolUseId: "t1", description: "a description" };
    assert.deepEqual(reduced("agent-a.meta.json", [meta]), [{ agentType: "general-purpose", toolUseId: "t1" }]);
  });

  it("counts the length of a path after it replaced it", () => {
    const text = jsonl([{ type: "user", uuid: "1", message: { content: "see /tmp/long-name/a" } }]);
    const scrub = (raw) => raw.split("/tmp/long-name").join("/home/user");
    assert.equal(JSON.parse(reduceFile("s.jsonl", text, scrub)).message.content, "[prompt: 16 characters]");
  });
});

describe("what a recorded hook keeps", () => {
  it("keeps the fields the plugin reads, and drops the others", () => {
    const input = { hook_event_name: "Stop", session_id: "s1", prompt_id: "p1", last_assistant_message: "all done" };
    const extra = { stop_hook_active: false, background_tasks: [{ description: "words" }] };
    assert.deepEqual(reducedInput({ ...input, ...extra }), { ...input, last_assistant_message: "[model text: 8 characters]" });
  });

  it("keeps the marks of another program that runs the plugin", () => {
    const line = { env: { CLAUDE_PLUGIN_ROOT: "/p", DROID_PLUGIN_ROOT: "/p", HOME: "/h" }, input: { cursor_version: "1.0", hookEventName: "Stop" } };
    assert.deepEqual(reduced("hooks.jsonl", [line]), [{ ...line, env: { CLAUDE_PLUGIN_ROOT: "/p", DROID_PLUGIN_ROOT: "/p" } }]);
  });

  it("replaces what a tool failed with, also when it is one word", () => {
    const error = (hook) => reducedInput({ hook_event_name: hook, error: "overloaded" }).error;
    assert.equal(error("PostToolUseFailure"), "[error: 10 characters]");
    assert.equal(error("StopFailure"), "overloaded", "a code, which the plugin maps");
  });

  it("replaces a sentence where a field should hold a word, and a text used as a field's name", () => {
    assert.equal(reducedInput({ reason: "it looked unsafe" }).reason, "[Claude Code text: 16 characters]");
    assert.deepEqual(reducedInput({ tool_response: { "Which one?": "that" } }).tool_response, {
      "[tool output: 10 characters]": "[tool output: 4 characters]",
    });
  });

  it("gives a last message and the turn it repeats the same placeholder, as the plugin compares them", () => {
    const message = "the report\nof a sub-agent";
    const content = [{ type: "tool_use", id: "t", name: "SubagentHandback", input: { message } }];
    const record = reducedRecord({ type: "assistant", uuid: "1", message: { id: "m", content } });
    assert.equal(record.message.content[0].input.message, reducedInput({ last_assistant_message: message }).last_assistant_message);
  });
});

describe("the texts a recording keeps", () => {
  it("keeps the recorder's prompts and the asserted texts, and nothing longer that holds one", () => {
    for (const text of [...Object.values(PROMPTS), ...ASSERTED_TEXTS.map((t) => t.text)]) {
      assert.equal(reducedInput({ prompt: text }).prompt, text);
      assert.match(reducedInput({ prompt: `Also: ${text}` }).prompt, /^\[prompt: \d+ characters\]$/);
    }
  });

  it("keeps the start the plugin knows a text by, and replaces the rest", () => {
    const error = "429 Too Many Requests";
    assert.equal(reducedInput({ error_details: error }).error_details, "429 [error: 17 characters]");
    assert.equal(reducedInput({ prompt: error }).prompt, "[prompt: 21 characters]");
    assert.equal(reducedInput({ prompt: "[Request interrupted by user]" }).prompt, "[Request interrupted by user]");
  });

  // The plugin's own readers over a raw transcript and the reduced one: a
  // text they match that contract.mjs does not list shows here.
  it("leaves the plugin every answer it reads out of a text", () => {
    const at = (s) => new Date(Date.UTC(2026, 0, 1, 0, 0, s)).toISOString();
    const turn = (n) => ({
      type: "assistant",
      uuid: `a${n}`,
      timestamp: at(n),
      message: { id: `m${n}`, model: "claude-x", stop_reason: "end_turn", usage: { output_tokens: n }, content: [{ type: "text", text: "an answer" }] },
    });
    const user = (n, content, fields) => ({ type: "user", uuid: `u${n}`, timestamp: at(n), message: { content }, ...fields });
    const read = (records) => {
      const path = join(dir, "agent-read.jsonl");
      return [jsonl(records), reduceFile("agent-read.jsonl", jsonl(records))].map((text) => {
        writeFileSync(path, text);
        const run = { subagentTranscript: path, parentTranscript: null, role: "" };
        return {
          interrupted: readTurns(path).map((t) => [t.messageId, t.interrupted, t.usage.output_tokens]),
          resumed: subagentResumedAfterFinalTurn(run),
          message: subagentResumeMessage(run) !== null,
        };
      });
    };
    const start = [user(1, "do it"), turn(2)];
    for (const [after, resumed, message, interrupted] of [
      [[], false, false, false],
      [[user(3, "[Request interrupted by user]")], false, false, true],
      [[user(3, [{ type: "text", text: "[Request interrupted for a new reason]" }])], false, false, true],
      [[user(3, "[handback-send-enforce] Call the tool now.", { isMeta: true })], true, false, false],
      [[user(3, "a reminder", { isMeta: true })], false, false, false],
      [[user(3, "go on", { isMeta: true, origin: { kind: "coordinator" } })], true, true, false],
      [[user(3, "a task ended", { isMeta: true, origin: { kind: "task-notification" } })], true, false, false],
      [[{ type: "attachment", uuid: "q", attachment: { type: "queued_command", prompt: "words" } }], true, false, false],
    ]) {
      const [raw, kept] = read([...start, ...after]);
      assert.deepEqual(raw, { interrupted: [["m2", interrupted, 2]], resumed, message });
      assert.deepEqual(kept, raw);
    }
  });

  it("leaves the plugin the kind and the status of a failure Claude Code only words", () => {
    const failure = (input) => {
      const { error } = buildStopFailureEvent({ basePayload: {}, hookEvent: input, capturePrompts: false });
      return [error.error_type, error.http_status];
    };
    for (const [last, details, expected] of [
      ["Prompt is too long: 210000 tokens", undefined, ["context_overflow", null]],
      ["You've hit your weekly limit, it resets at 5pm", undefined, ["quota_exceeded", null]],
      ["You've hit your limit", undefined, ["quota_exceeded", null]],
      ["API Error: usage credits required for this model", undefined, ["quota_exceeded", null]],
      ["API Error: something else", "529 Overloaded", ["invalid_request", 529]],
    ]) {
      const input = { hook_event_name: "StopFailure", error: "invalid_request", last_assistant_message: last, error_details: details };
      assert.deepEqual(failure(input), expected);
      assert.deepEqual(failure(reducedInput(input)), expected, last);
    }
  });
});

describe("the committed recordings", () => {
  for (const recording of CLAUDE_CODE_RECORDINGS) {
    it(`${recording} holds only what contract.mjs lists`, () => {
      const files = recordedFiles(recording);
      assert.ok(files.length > 0);
      for (const file of files) {
        const text = readFileSync(file, "utf8");
        // The paths of what is outside it, never the text.
        assert.deepEqual(outsideContract(file, text), [], file);
      }
    });
  }

  it("use every asserted text and every prompt but the compaction's, which no hook or record repeats", () => {
    const all = CLAUDE_CODE_RECORDINGS.flatMap(recordedFiles).map((file) => readFileSync(file, "utf8")).join("");
    const listed = [...Object.values(PROMPTS), ...ASSERTED_TEXTS.map((t) => t.text)];
    assert.deepEqual(listed.filter((text) => !all.includes(JSON.stringify(text))), [PROMPTS.compact]);
  });

  const turn = { type: "assistant", uuid: "1", message: { id: "m", content: [{ type: "text", text: "[model text: 5 characters]" }] } };
  const edited = (edit) => {
    const record = structuredClone(turn);
    edit(record);
    return outsideContract("s.jsonl", jsonl([turn, record]));
  };
  for (const [what, edit, path] of [
    ["an unlisted field", (r) => (r.gitBranch = "HEAD"), ".gitBranch"],
    ["an unlisted field deep in a listed one", (r) => (r.message.usage = { input_tokens: 1, iterations: [] }), ".message.usage.iterations"],
    ["a text of the model", (r) => (r.message.content[0].text = "I ran it."), ".message.content[0].text"],
    ["a text of one word", (r) => (r.message.content[0].text = "Paris"), ".message.content[0].text"],
    ["a word after a placeholder", (r) => (r.message.content[0].text += " more"), ".message.content[0].text"],
    ["a text after a marker", (r) => (r.message.content[0].text = "[Request interrupted by user] secret"), ".message.content[0].text"],
    ["a sentence in a field for a word", (r) => (r.effort = "very high indeed"), ".effort"],
    ["a thinking signature", (r) => r.message.content.push({ type: "thinking", signature: "EvkB" }), ".message.content[1].signature"],
  ]) {
    it(`${what} is outside it`, () => assert.deepEqual(edited(edit), [`line 2: ${path}`]));
  }

  it("a line that is not JSON, or no link of the transcript, is outside it", () => {
    const text = `${jsonl([{ type: "api-request", omitted: true }])}{"cut off`;
    assert.deepEqual(outsideContract("s.jsonl", text), ["line 1: ", "line 2: not JSON"]);
  });

  it("README.md names every field and every start of a text that stays", () => {
    const readme = readFileSync(join(RECORDER, "..", "README.md"), "utf8");
    const names = new Set();
    const collect = (shape) => {
      if (shape.leaf) (shape.blocks ?? []).forEach(collect);
      else if (Array.isArray(shape)) collect(shape[0]);
      else for (const [name, inner] of Object.entries(shape)) names.add(name) && collect(inner);
    };
    const records = [
      { type: "user" },
      { type: "assistant" },
      { type: "system", subtype: "compact_boundary" },
      { type: "attachment", attachment: { type: "model_call", came: {} } },
      { type: "attachment", agentId: "model-calls", attachment: { type: "model_call", sent: {} } },
    ];
    for (const record of records) collect(transcriptShape(record).shape);
    for (const shape of [HOOK_INPUT, META, TIMING, hookShape({})]) collect(shape);
    assert.deepEqual([...names].filter((name) => !readme.includes(`\`${name}\``)), []);
    assert.deepEqual(MARKERS.map(({ pattern }) => pattern.source).filter((source) => !readme.includes(`\`${source}\``)), []);
  });
});

describe("what names the recording machine", () => {
  it("replaces its paths, the longest first", () => {
    const scrub = scrubber({
      scenario: "/tmp/fd-record-1",
      config: "/tmp/sandbox/config",
      recorder: "/home/jane/repo/plugin/tests/tools/hook-recorder",
      repo: "/home/jane/repo",
      home: "/tmp/sandbox/home",
    });
    assert.equal(scrub("/tmp/fd-record-1/project/a"), "/home/user/project/a");
    assert.equal(
      scrub("/tmp/sandbox/config/projects/-tmp-fd-record-1-project/s.jsonl"),
      "/home/user/.claude/projects/-home-user-project/s.jsonl",
    );
    assert.equal(
      scrub("/home/jane/repo/plugin/tests/tools/hook-recorder/record.mjs"),
      "/home/user/.claude/plugins/cache/fd-hook-recorder/record.mjs",
    );
    assert.equal(scrub("/home/jane/repo/playground"), "/home/user/flightdeck/playground");
    assert.equal(scrub("/tmp/sandbox/home/.local"), "/home/user/.local");
  });

  const identity = { "user name": "jane", "host name": "box.local", "git user name": "" };
  for (const [what, text] of [
    ["the user name", 'owner "Jane"'],
    ["the host name", "on box.local now"],
    ["an email address", "mail j.doe@company.org"],
    ["a home directory", "/home/someone/project"],
    ["a macOS home directory", "/Users/someone/project"],
    ["a Windows drive", "/mnt/c/work"],
    ["a scratch directory", "/tmp/fd-record-aB1/project"],
    ["the sandbox", "/tmp/claude-sandbox.aB1/config"],
    ["an API key", "sk-ant-api03-abc"],
  ]) {
    it(`finds ${what}`, () => assert.equal(identityLeaks(text, identity).length, 1));
  }

  for (const [where, output] of [
    ["after a line break", "total 0\njane"],
    ["after a Windows line break", "total 0\r\njane\r\n"],
    ["after a tab", "\tjane"],
    ["after a control character", "\u0000jane"],
    ["in a terminal colour", "\u001b[01;34mjane\u001b[0m"],
    ["after a backslash", "C:\\jane"],
    ["in JSON inside a string", JSON.stringify({ stdout: "total 0\njane" })],
  ]) {
    it(`finds a name ${where}`, () => {
      const turn = (content) => jsonl([{ type: "user", uuid: "1", message: { content } }]);
      const leaks = (content) => identityLeaks(turn(content), identity);
      assert.deepEqual(leaks(output), ["the user name"]);
      assert.deepEqual(leaks(output.replace("jane", "box.local")), ["the host name"]);
      assert.deepEqual(leaks(output.replace("jane", "janet")), []);
    });
  }

  it("lets a scrubbed text through", () => {
    const text = "/home/user/project janet boxXlocal noreply@anthropic.com /tmp/claude-1000/-home-user-project";
    assert.deepEqual(identityLeaks(text, identity), []);
  });

  for (const recording of readdirSync(FIXTURES)) {
    it(`finds nothing in the committed ${recording}, and no signature`, () => {
      for (const file of recordedFiles(recording)) {
        const text = readFileSync(file, "utf8");
        assert.deepEqual(identityLeaks(text, {}), [], file);
        // Also one in JSON inside a string. Not assert.doesNotMatch, which
        // would print the text, and with it the signature.
        assert.ok(!/\\*"signature\\*":\s*\\*"[^"\\]/.test(text), `${file} holds the signature of a thinking block`);
      }
    });
  }
});

describe("the recorder", () => {
  it("refuses to run outside the sandbox", () => {
    const { CLAUDE_CONFIG_DIR, ...env } = process.env;
    const run = spawnSync(process.execPath, [join(RECORDER, "record-scenarios.mjs")], { env, encoding: "utf8" });
    assert.equal(run.status, 1);
    assert.match(run.stderr, /claude-sandbox\.sh/);
  });

  it("shares that refusal with the live suite", () => {
    const { CLAUDE_CONFIG_DIR, NODE_TEST_CONTEXT, ...env } = process.env;
    // No `claude` is on this PATH, should the refusal ever be missing.
    const run = spawnSync(process.execPath, [join(RECORDER, "..", "..", "live_claude.test.mjs")], {
      env: { ...env, PATH: join(dir, "nowhere"), FLIGHTDECK_LIVE_CLAUDE: "1" },
      encoding: "utf8",
    });
    assert.notEqual(run.status, 0);
    assert.match(run.stdout + run.stderr, /claude-sandbox\.sh/);
  });

  it("waits only for a hook whose payload names a transcript", () => {
    assert.equal(watchedTranscript({ hook_event_name: "SubagentStop", agent_transcript_path: "/a" }), "/a");
    assert.equal(watchedTranscript({ hook_event_name: "Interrupt", transcript_path: "/b" }), "/b");
    assert.equal(watchedTranscript({ hook_event_name: "SubagentStop", transcript_path: "/b" }), undefined);
    assert.equal(watchedTranscript({ hook_event_name: "Stop", transcript_path: "/b" }), undefined);
    assert.equal(watchedTranscript(null), undefined);
  });

  it("records a hook at once, then what is written to the transcript after it", async () => {
    const out = join(dir, "hooks.jsonl");
    const transcript = join(dir, "transcript.jsonl");
    const call = { type: "tool_use", name: "SubagentHandback", input: { message: "a secret report" } };
    writeFileSync(transcript, jsonl([{ type: "assistant", message: { id: "m1", stop_reason: "tool_use", content: [call] } }]));
    const input = { hook_event_name: "SubagentStop", session_id: "s", agent_id: "a", agent_transcript_path: transcript };
    const run = spawnSync(process.execPath, [join(RECORDER, "record.mjs")], {
      env: {
        ...process.env,
        FD_HOOK_RECORD: out,
        CLAUDE_CODE_ENTRYPOINT: "sdk-cli",
        NEW_PLUGIN_ROOT: "/a/plugin",
        ANTHROPIC_API_KEY: "a-key",
      },
      input: JSON.stringify(input),
      encoding: "utf8",
    });
    assert.deepEqual([run.status, run.stdout, run.stderr], [0, "", ""]);
    const hook = JSON.parse(readFileSync(out, "utf8"));
    assert.deepEqual(hook.input, input);
    assert.equal(hook.env.CLAUDE_CODE_ENTRYPOINT, "sdk-cli");
    assert.equal(hook.env.NEW_PLUGIN_ROOT, "/a/plugin");
    assert.equal(hook.env.ANTHROPIC_API_KEY, undefined);

    appendFileSync(transcript, jsonl([{ type: "user", message: { content: "[Request interrupted by user]" } }]));
    await pollUntil(() => existsSync(`${out}.timings`), "the end of the watch");
    const timing = JSON.parse(readFileSync(`${out}.timings`, "utf8"));
    assert.equal(timing.hook, "SubagentStop");
    assert.equal(timing.started_at, hook.at);
    assert.ok(timing.watched_ms >= 3000);
    assert.deepEqual(timing.before, [
      { type: "assistant", blocks: ["tool_use SubagentHandback"], message_id: "m1", stop_reason: "tool_use" },
    ]);
    const [{ seen_ms, ...marker }, ...rest] = timing.after;
    assert.deepEqual(rest, []);
    assert.deepEqual(marker, { type: "user", blocks: ["text"], interrupt_marker: true });
    assert.ok(seen_ms > 0 && seen_ms <= timing.watched_ms);
  });
});

// A stand-in for `claude` that answers each line of its input: a prompt
// with a result, a control request with success or a refusal, "quit" by
// ending in the middle.
const FAKE_CLAUDE = `#!${process.execPath}
const say = (m) => process.stdout.write(JSON.stringify(m) + "\\n");
process.stdout.write("a warning, not JSON\\n");
require("node:readline").createInterface({ input: process.stdin }).on("line", (line) => {
  const m = JSON.parse(line);
  if (m.type === "user" && m.message.content === "quit") { console.error("gave up"); process.exit(3); }
  if (m.type === "user") say({ type: "result", result: m.message.content });
  else if (m.request.subtype === "interrupt") say({ type: "control_response", response: { subtype: "success", request_id: m.request_id, response: { still_queued: [] } } });
  else say({ type: "control_response", response: { subtype: "error", request_id: m.request_id, error: "no" } });
});
`;

describe("a streamed run", { skip: process.platform === "win32" ? "the stand-in is a script with a shebang" : false }, () => {
  let env;
  before(() => {
    writeFileSync(join(dir, "claude"), FAKE_CLAUDE);
    chmodSync(join(dir, "claude"), 0o755);
    env = { ...process.env, PATH: `${dir}${delimiter}${process.env.PATH}` };
  });
  const isResult = (m) => m.type === "result";
  // Far past what the stand-in takes; ends the test if it hangs.
  const timeoutMs = 10_000;

  it("sends prompts and control requests and returns the answers in order", async () => {
    const claude = startClaude([], { env, timeoutMs });
    claude.send("one");
    claude.send("two");
    assert.equal((await claude.next(isResult, "a result")).result, "one");
    assert.equal((await claude.next(isResult, "a result")).result, "two");
    assert.deepEqual(await claude.request({ subtype: "interrupt" }), { still_queued: [] });
    await assert.rejects(claude.request({ subtype: "other" }), /other was refused: no/);
    const { status, messages } = await claude.finish();
    assert.equal(status, 0);
    assert.equal(messages.filter(isResult).length, 2);
  });

  it("fails a wait when the run ends first, with its stderr", async () => {
    const claude = startClaude([], { env, timeoutMs });
    claude.send("quit");
    await assert.rejects(claude.when(() => false, "a file"), /ended \(3\) before a file: gave up/);
    assert.equal((await claude.finish()).status, 3);
  });

  it("kills a run that takes too long", async () => {
    const claude = startClaude([], { env, timeoutMs: 300 });
    await assert.rejects(claude.next(isResult, "a result"), /killed after 300 ms/);
  });

  it("reports a claude that cannot be started", async () => {
    const claude = startClaude([], { env: { PATH: join(dir, "nowhere") }, timeoutMs });
    await assert.rejects(claude.next(isResult, "a result"), /ENOENT/);
  });
});

describe("the hook type comparison", () => {
  // The SDK's file has Windows line endings.
  const types = (...lines) => ["declare type Other = {", "    a: 1;", "};", ...lines, ""].join("\r\n");
  const stop = (...fields) => ["export declare type StopHookInput = Base & {", ...fields.map((f) => `    ${f};`), "};"];

  it("names the version of the Agent SDK that bundles a Claude Code", () => {
    assert.equal(sdkVersion("2.1.358"), "0.3.358");
    assert.equal(sdkVersion("0.3.316"), "0.3.316");
    assert.throws(() => sdkVersion("3.0.1"), /not a version/);
  });

  it("prints added, removed and changed hook types and names the unchanged", () => {
    const before = types(
      ...stop("a: string", "gone: string"),
      "export declare type HookEvent = 'Stop';",
      "export declare type OldHookInput = Base;",
      "export declare type ExitReason = 'other';",
    );
    const after = types(
      ...stop("a: string", "model?: string"),
      "export declare type HookEvent = 'Stop' | 'Interrupt';",
      "export declare type InterruptHookInput = Base;",
      "export declare type ExitReason = 'other';",
    );
    assert.deepEqual(report(before, after).split("\n"), [
      "===== removed: OldHookInput",
      "===== changed: HookEvent",
      "-export declare type HookEvent = 'Stop';",
      "+export declare type HookEvent = 'Stop' | 'Interrupt';",
      "===== added: InterruptHookInput",
      "export declare type InterruptHookInput = Base;",
      "===== changed: StopHookInput",
      "-    gone: string;",
      "+    model?: string;",
      "===== unchanged: ExitReason",
    ]);
  });

  it("fails when it finds no hook type, instead of reporting no change", () => {
    assert.throws(() => report(types(), types()), /no hook types found/);
  });

  it("keeps common lines out of a difference", () => {
    assert.deepEqual(lineDiff(["a", "b", "c"], ["a", "x", "c", "d"]), ["-b", "+x", "+d"]);
  });
});
