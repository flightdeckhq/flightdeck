#!/usr/bin/env node
// Records the plugin's contract fixtures from a real Claude Code: runs a
// few scenarios with only the hook-recorder plugin loaded, then writes,
// with machine paths scrubbed,
//
//   plugin/tests/fixtures/claude-code-<version>/hooks.jsonl
//   plugin/tests/fixtures/claude-code-<version>/timings.jsonl
//   plugin/tests/fixtures/claude-code-<version>/transcripts/<session>.jsonl
//   plugin/tests/fixtures/claude-code-<version>/transcripts/<session>/subagents/*
//
// Each scenario makes real model calls, so run it by hand when Claude Code
// changes, never in CI, and only through claude-sandbox.sh (it refuses
// otherwise); README.md in tests/tools has the command.
//
// FD_RECORD_PYTHON names a Python with the `mcp` package for the MCP
// scenario, by absolute path (default: python3). FD_RECORD_ONLY, a scenario
// name, runs that one and prints the recording instead of writing a fixture.
import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  realpathSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { homedir, hostname, tmpdir, userInfo } from "node:os";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { requireSandbox, startClaude } from "../claude-stream.mjs";
import { fixtureTranscript, identityLeaks, scrubber } from "./fixture.mjs";
import { watchedTranscript } from "./transcript-lines.mjs";

const RECORDER = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(RECORDER, "..", "..", "..", "..");
const FIXTURES = join(REPO, "plugin", "tests", "fixtures");
// A scenario is a few model turns; this bounds a stuck one.
const SCENARIO_TIMEOUT_MS = 240_000;
const MODEL = "claude-haiku-5-5";
// Claude Code drops the [1m] tag from the id of a model that always has the
// 1M window, as Haiku 5.5 and Sonnet 5.5 do; Sonnet 4.6 has it only with
// the tag, so its hooks carry it.
const TAGGED_MODEL = "claude-sonnet-4-6[1m]";
// Below the 10 s command of the background scenario, so Claude Code moves
// the command to the background.
const BASH_TIMEOUT_MS = "2000";
// Of the answer being written when it is interrupted: enough that the
// stream is under way, far less than the answer asked for.
const INTERRUPT_AFTER_CHARS = 400;
const OTHER_REPO = "other-repo";
// Makes Claude Code compact a sub-agent after the two long outputs of its
// scenario. The main conversation, near the same limit, is compacted too.
const EARLY_COMPACTION = { CLAUDE_CODE_AUTO_COMPACT_WINDOW: "100000", CLAUDE_AUTOCOMPACT_PCT_OVERRIDE: "24" };
// A one-pixel PNG.
const PIXEL =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";

// Claude Code's records of the calls it made for itself, a compaction's
// summary for one, are in `.jsonl.record` files.
const TRANSCRIPT_FILE = /\.jsonl(?:\.record)?$/;

const python = process.env.FD_RECORD_PYTHON || "python3";

const isResult = (message) => message.type === "result";

/** Sends a prompt and waits for the turn to end. */
async function turn(claude, prompt) {
  claude.send(prompt);
  return claude.next(isResult, "the end of the turn");
}

/** Interrupts the running turn, waits until the recorder has watched the
 * transcript, then prompts again, so a later write to the cut-off turn
 * would show. */
async function interruptThenPrompt(claude, recorded) {
  await claude.request({ subtype: "interrupt" });
  await claude.next(isResult, "the end of the interrupted turn");
  await claude.when(() => recorded.timings().length > 0, "the recorded timing of the interrupt");
  await turn(claude, "Reply with the one word: resumed.");
}

// A scenario with a ``prompt`` is one `claude -p <prompt>`; one with
// ``drive`` talks to a run that takes its input as a stream.
const SCENARIOS = [
  {
    name: "bash failure and success",
    prompt:
      "Run `ls /fd-probe-does-not-exist` with the Bash tool (it fails), then run `echo recorded` with Bash. Reply with one word.",
    args: ["--allowedTools", "Bash(ls:*)", "Bash(echo:*)"],
  },
  {
    name: "MCP tool call",
    prompt: "Call the echo tool of the flightdeck-mcp-reference MCP server with the text hi. Reply with one word.",
    args: ["--mcp-config", "mcp.json", "--allowedTools", "mcp__flightdeck-mcp-reference__echo"],
    setup: (project) =>
      writeFileSync(
        join(project, "mcp.json"),
        JSON.stringify({
          mcpServers: {
            "flightdeck-mcp-reference": {
              command: python,
              args: ["-m", "playground._mcp_reference_server"],
              env: { PYTHONPATH: REPO },
            },
          },
        }),
      ),
  },
  {
    name: "sub-agent",
    prompt:
      "Use the Agent tool to start a general-purpose sub-agent whose only job is to run `echo from-child` with the Bash tool and report the output. Then reply with one word.",
    args: ["--allowedTools", "Agent", "Bash(echo:*)"],
  },
  {
    // The embedded command runs before the model sees the prompt.
    name: "slash command",
    prompt: "/fdprobe",
    args: ["--allowedTools", "Bash(echo:*)"],
    setup: (project) => {
      mkdirSync(join(project, ".claude", "commands"), { recursive: true });
      writeFileSync(
        join(project, ".claude", "commands", "fdprobe.md"),
        "The probe says: !`echo embedded`\n\nRun `echo from-command` with the Bash tool, then reply with one word.\n",
      );
    },
  },
  {
    name: "interrupted command",
    args: ["--allowedTools", "Bash"],
    drive: async (claude, recorded) => {
      claude.send("Run exactly `touch started && sleep 30` with the Bash tool, in the foreground. Then reply with one word.");
      await claude.when(() => existsSync(join(recorded.project, "started")), "the command to start");
      await interruptThenPrompt(claude, recorded);
    },
  },
  {
    name: "interrupted answer",
    args: ["--include-partial-messages"],
    drive: async (claude, recorded) => {
      claude.send("Without using a tool, write a story of 2000 words about a lighthouse.");
      let written = 0;
      await claude.next((message) => {
        const delta = message.type === "stream_event" ? message.event?.delta : null;
        if (delta?.type === "text_delta") written += delta.text.length;
        return written >= INTERRUPT_AFTER_CHARS;
      }, "the answer to be under way");
      await interruptThenPrompt(claude, recorded);
    },
  },
  {
    name: "background move",
    prompt: "Run exactly `sleep 10 && echo late` with the Bash tool, in the foreground. Then reply with one word.",
    args: ["--allowedTools", "Bash"],
    env: { BASH_DEFAULT_TIMEOUT_MS: BASH_TIMEOUT_MS },
  },
  {
    name: "directory added",
    // The control request takes only a directory inside the project.
    setup: (project) => mkdirSync(join(project, OTHER_REPO)),
    drive: async (claude, recorded) => {
      await turn(claude, "Reply with one word.");
      await claude.request({ subtype: "register_repo_root", directory: join(recorded.project, OTHER_REPO) });
      await turn(claude, "Reply with another word.");
    },
  },
  {
    name: "attachment",
    drive: (claude) =>
      turn(claude, [
        { type: "text", text: "Reply with the one word: seen." },
        { type: "image", source: { type: "base64", media_type: "image/png", data: PIXEL } },
      ]),
  },
  {
    name: "tagged model",
    model: TAGGED_MODEL,
    prompt: "Run `echo tagged` with the Bash tool, then reply with one word.",
    args: ["--allowedTools", "Bash(echo:*)"],
  },
  {
    // Claude Code gives a sub-agent the SubagentHandback tool in auto mode.
    name: "hand-back",
    prompt:
      "Use the Agent tool to start a general-purpose sub-agent whose only job is to run `echo from-child` with the Bash tool and report the output. Then reply with one word.",
    args: ["--permission-mode", "auto"],
  },
  {
    name: "compaction",
    args: ["--allowedTools", "Bash(echo:*)"],
    drive: async (claude) => {
      await turn(claude, "Run `echo before-compaction` with the Bash tool, then reply with one word.");
      await turn(claude, "/compact");
      await turn(claude, "Run `echo after-compaction` with the Bash tool, then reply with one word.");
    },
  },
  {
    // Claude Code records the call in the same file as the session's own.
    name: "sub-agent compaction",
    prompt:
      "Use the Agent tool once to start a general-purpose sub-agent that runs `seq 1 3000`, `seq 3001 5500` and `echo end` with the Bash tool, one call each, one after another, and reports the last line. Do nothing else. Then reply with one word.",
    args: ["--allowedTools", "Agent", "Bash(seq:*)", "Bash(echo:*)"],
    env: EARLY_COMPACTION,
  },
  {
    // Outside auto mode Claude Code does not demand a hand-back, so the
    // resumed sub-agent, which handed back before, ends in plain text.
    name: "resumed after a hand-back",
    args: ["--permission-mode", "auto"],
    drive: async (claude, recorded) => {
      await turn(
        claude,
        "Use the Agent tool to start one general-purpose sub-agent in the foreground whose only job is to run `echo from-child` with the Bash tool and report the output. Then reply with one word.",
      );
      await claude.when(() => recorded.timings().length > 0, "the recorded timing of the first stop");
      await claude.request({ subtype: "set_permission_mode", mode: "acceptEdits" });
      await turn(
        claude,
        "Use the SendMessage tool to send that same sub-agent this exact message: 'What is the capital of France? Answer in plain text and end your turn.' Then wait for its answer and reply with one word.",
      );
      await claude.when(() => recorded.timings().length > 1, "the recorded timing of the second stop");
    },
  },
  {
    name: "interrupted sub-agent",
    args: ["--allowedTools", "Agent", "Bash"],
    drive: async (claude, recorded) => {
      claude.send(
        "Use the Agent tool to start one general-purpose sub-agent, in the foreground (run_in_background false), whose only job is to run exactly `touch started && sleep 30` with the Bash tool in the foreground. Then reply with one word.",
      );
      await claude.when(() => existsSync(join(recorded.project, "started")), "the sub-agent's command to start");
      await interruptThenPrompt(claude, recorded);
    },
  },
];

/** Every string that must not be in a fixture, by what it is. */
function identity() {
  const { username, homedir: home } = userInfo();
  const git = (key) =>
    spawnSync("git", ["-C", REPO, "config", "--get", key], {
      encoding: "utf8",
      env: { ...process.env, HOME: home },
    }).stdout?.trim();
  return {
    "user name": username,
    "host name": hostname(),
    "home directory": home,
    "git user name": git("user.name"),
    "git email address": git("user.email"),
  };
}

function claudeVersion() {
  const out = spawnSync("claude", ["--version"], { encoding: "utf8" });
  const match = /^(\d+\.\d+\.\d+)/.exec(out.stdout || "");
  if (!match) throw new Error(`cannot read the claude version: ${out.stderr || out.stdout}`);
  return match[1];
}

const jsonLines = (path) => (existsSync(path) ? readFileSync(path, "utf8").split("\n").filter(Boolean) : []);

async function runScenario(scenario, project, recordFile) {
  const env = { ...process.env };
  for (const key of Object.keys(env)) {
    if (key.startsWith("FLIGHTDECK_") || key === "CLAUDECODE" || key.startsWith("CLAUDE_CODE_")) delete env[key];
  }
  Object.assign(env, scenario.env, { FD_HOOK_RECORD: recordFile });
  const args = [
    ...["--model", scenario.model ?? MODEL, "--plugin-dir", RECORDER, "--setting-sources", "project"],
    ...(scenario.args ?? []),
  ];
  const options = { cwd: project, env };
  if (scenario.prompt) {
    const run = spawnSync("claude", ["-p", scenario.prompt, ...args], {
      ...options,
      encoding: "utf8",
      input: "",
      timeout: SCENARIO_TIMEOUT_MS,
    });
    if (run.status !== 0) throw new Error(`claude exited ${run.status}: ${run.stderr || run.stdout}`);
    return;
  }
  const claude = startClaude(args, { ...options, timeoutMs: SCENARIO_TIMEOUT_MS });
  try {
    await scenario.drive(claude, { project, timings: () => jsonLines(`${recordFile}.timings`) });
    const { status, stderr } = await claude.finish();
    if (status !== 0) throw new Error(`claude exited ${status}: ${stderr}`);
  } finally {
    claude.kill();
  }
}

/** Waits for the watchers of this recording, which outlive their hooks. */
async function watchersDone(recordFile) {
  const deadline = Date.now() + SCENARIO_TIMEOUT_MS;
  const expected = jsonLines(recordFile).filter((line) => watchedTranscript(JSON.parse(line).input)).length;
  while (jsonLines(`${recordFile}.timings`).length < expected) {
    if (Date.now() > deadline) throw new Error("a transcript watcher did not finish");
    await new Promise((done) => setTimeout(done, 50));
  }
}

/** Runs one scenario; adds its scrubbed files to ``files`` (path to text). */
async function recordScenario(scenario, files) {
  // The raw records are not scrubbed; this directory goes at the end.
  const scratch = realpathSync(mkdtempSync(join(tmpdir(), "fd-record-")));
  try {
    const project = join(scratch, "project");
    const recordFile = join(scratch, "recorded", "hooks.jsonl");
    mkdirSync(project);
    mkdirSync(dirname(recordFile));
    scenario.setup?.(project);
    await runScenario(scenario, project, recordFile);
    await watchersDone(recordFile);

    const scrub = scrubber({
      scenario: scratch,
      config: realpathSync(process.env.CLAUDE_CONFIG_DIR),
      recorder: RECORDER,
      repo: REPO,
      home: realpathSync(homedir()),
    });
    const add = (path, text) => files.set(path, (files.get(path) ?? "") + text);
    const named = (line) => scrub(JSON.stringify({ scenario: scenario.name, ...JSON.parse(line) })) + "\n";
    const hooks = jsonLines(recordFile);
    const transcripts = new Set();
    for (const line of hooks) {
      const path = JSON.parse(line).input?.transcript_path;
      if (typeof path === "string") transcripts.add(path);
      add("hooks.jsonl", named(line));
    }
    for (const line of jsonLines(`${recordFile}.timings`)) add("timings.jsonl", named(line));
    for (const path of transcripts) {
      if (!existsSync(path)) continue;
      const session = path.split("/").pop().replace(/\.jsonl$/, "");
      add(`transcripts/${session}.jsonl`, fixtureTranscript(readFileSync(path, "utf8"), scrub));
      // Sub-agent transcripts sit beside the parent's, in <session>/subagents.
      const subagents = join(dirname(path), session, "subagents");
      if (!existsSync(subagents)) continue;
      for (const entry of readdirSync(subagents, { recursive: true, withFileTypes: true })) {
        if (!entry.isFile()) continue;
        const file = join(entry.parentPath, entry.name);
        const name = relative(subagents, file);
        if (!TRANSCRIPT_FILE.test(name) && !name.endsWith(".meta.json")) continue;
        const text = readFileSync(file, "utf8");
        add(
          `transcripts/${session}/subagents/${name}`,
          TRANSCRIPT_FILE.test(name) ? fixtureTranscript(text, scrub) : scrub(text),
        );
      }
    }
    console.log(`recorded: ${scenario.name} (${hooks.length} hooks)`);
  } catch (error) {
    throw new Error(`scenario "${scenario.name}": ${error.message}`, { cause: error });
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}

async function main() {
  requireSandbox();
  const only = process.env.FD_RECORD_ONLY;
  const scenarios = SCENARIOS.filter((scenario) => !only || scenario.name === only);
  if (scenarios.length === 0) throw new Error(`no scenario is named "${only}"`);
  const version = claudeVersion();
  const files = new Map();
  for (const scenario of scenarios) await recordScenario(scenario, files);

  const who = identity();
  const leaks = [...files].flatMap(([path, text]) => identityLeaks(text, who).map((leak) => `${path}: ${leak}`));
  if (leaks.length > 0) throw new Error(`nothing written, the recording still holds\n  ${leaks.join("\n  ")}`);
  if (only) {
    for (const [path, text] of files) console.log(`--- ${path}\n${text}`);
    return;
  }
  const outDir = join(FIXTURES, `claude-code-${version}`);
  rmSync(outDir, { recursive: true, force: true });
  for (const [path, text] of files) {
    mkdirSync(dirname(join(outDir, path)), { recursive: true });
    writeFileSync(join(outDir, path), text);
  }
  console.log(`wrote ${outDir}`);
}

main().catch((error) => {
  console.error(`record-scenarios: ${error.message}`);
  process.exitCode = 1;
});
