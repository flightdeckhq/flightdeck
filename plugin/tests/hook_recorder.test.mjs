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
import { fixtureTranscript, identityLeaks, scrubber } from "./tools/hook-recorder/fixture.mjs";
import { watchedTranscript } from "./tools/hook-recorder/transcript-lines.mjs";
import { lineDiff, report, sdkVersion } from "./tools/hook-types/diff.mjs";

const RECORDER = join(dirname(fileURLToPath(import.meta.url)), "tools", "hook-recorder");
const jsonl = (records) => records.map((r) => JSON.stringify(r) + "\n").join("");

let dir;
before(() => {
  dir = mkdtempSync(join(tmpdir(), "fd-recorder-test-"));
});
after(() => rmSync(dir, { recursive: true, force: true }));

describe("what a recorded transcript keeps", () => {
  const same = (text) => text;

  it("keeps turns and the mark of a compaction whole", () => {
    const text = jsonl([
      { type: "user", uuid: "1", message: { content: "hi" } },
      { type: "assistant", uuid: "2", message: { content: [] } },
      { type: "system", subtype: "compact_boundary", uuid: "3", compactMetadata: { trigger: "manual" } },
    ]);
    assert.equal(fixtureTranscript(text, same), text);
  });

  it("empties the signature of a thinking block, which can name the API organization", () => {
    const text = (signature) =>
      jsonl([{ type: "assistant", uuid: "1", message: { content: [{ type: "thinking", thinking: "", signature }] } }]);
    assert.equal(fixtureTranscript(text("EvkBCkYIBxgC+/="), same), text(""));
  });

  it("empties a signature in JSON inside a string, however deep, and nothing after it", () => {
    const quoted = (signature, depth) => {
      let content = JSON.stringify([{ signature, text: "kept" }, { signature }], null, 1);
      for (let i = 1; i < depth; i++) content = JSON.stringify({ stdout: content });
      return jsonl([{ type: "user", uuid: "1", message: { content } }]);
    };
    for (const depth of [1, 2, 3]) {
      assert.equal(fixtureTranscript(quoted("EvkBCkYIBxgC+/=", depth), same), quoted("", depth), `depth ${depth}`);
    }
  });

  it("empties a signature the string around it cuts off, and keeps the fields after that string", () => {
    const record = (signature) => {
      const content = `[{"type":"thinking","signature":"${signature}`;
      return jsonl([{ type: "user", uuid: "1", message: { content }, toolUseResult: { stdout: "kept" } }]);
    };
    assert.equal(fixtureTranscript(record("EvkBCkYIBxgC+/"), same), record(""));
  });

  it("cuts every other record down to its place in the chain", () => {
    const secret = "the user's connectors";
    const text = jsonl([
      { type: "attachment", uuid: "1", parentUuid: null, cwd: secret, attachment: { type: "environment", text: secret } },
      { type: "system", subtype: "stop_hook_summary", uuid: "2", parentUuid: "1", hookInfos: [secret] },
      { type: "api-request", tools: [secret] },
    ]);
    const kept = fixtureTranscript(`${text}{"type":"user","cut off`, same);
    assert.ok(!kept.includes(secret));
    assert.deepEqual(kept.trim().split("\n").map((line) => JSON.parse(line)), [
      { omitted: true, type: "attachment", uuid: "1", parentUuid: null, attachment: { type: "environment" } },
      { omitted: true, type: "system", subtype: "stop_hook_summary", uuid: "2", parentUuid: "1" },
    ]);
  });

  it("keeps the outcome of a call Claude Code made for itself, and what the plugin reads of its request", () => {
    const came = {
      type: "attachment",
      uuid: "3",
      agentId: "model-calls",
      attachment: { type: "model_call", source: "compact", came: { usage: { output_tokens: 5 } } },
    };
    const read = { model: "claude-x", output_config: { effort: "low" }, from: { runs: [{ first: "a", last: "b", count: 2 }] } };
    const sent = {
      ...read,
      output_config: { ...read.output_config, format: "f" },
      from: { ...read.from, edited: ["e"] },
      betas: ["a-beta"],
    };
    const text = jsonl([
      { type: "attachment", uuid: "1", agentId: "model-calls", attachment: { type: "model_call", source: "compact", sent } },
      { type: "user", uuid: "2", parentUuid: "1", agentId: "model-calls", message: { content: "a prompt of Claude Code" } },
      came,
    ]);
    assert.equal(
      fixtureTranscript(text, same),
      jsonl([
        { omitted: true, type: "attachment", uuid: "1", attachment: { type: "model_call", source: "compact", sent: read } },
        { omitted: true, type: "user", uuid: "2", parentUuid: "1" },
        came,
      ]),
    );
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
      const leaks = (content) => identityLeaks(fixtureTranscript(turn(content), (text) => text), identity);
      assert.deepEqual(leaks(output), ["the user name"]);
      assert.deepEqual(leaks(output.replace("jane", "box.local")), ["the host name"]);
      assert.deepEqual(leaks(output.replace("jane", "janet")), []);
    });
  }

  it("lets a scrubbed text through", () => {
    const text = "/home/user/project janet boxXlocal noreply@anthropic.com /tmp/claude-1000/-home-user-project";
    assert.deepEqual(identityLeaks(text, identity), []);
  });

  // Every recording, so that a new one is checked without being named here.
  const fixtures = join(RECORDER, "..", "..", "fixtures");
  for (const recording of readdirSync(fixtures)) {
    it(`finds nothing in the committed ${recording}, and no signature`, () => {
      const path = join(fixtures, recording);
      const files = statSync(path).isFile()
        ? [path]
        : readdirSync(path, { recursive: true, withFileTypes: true })
            .filter((entry) => entry.isFile())
            .map((entry) => join(entry.parentPath, entry.name));
      assert.ok(files.length > 0);
      for (const file of files) {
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
