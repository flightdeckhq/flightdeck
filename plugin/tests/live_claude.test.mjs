// Live contract suite: the plugin loaded into real `claude -p` runs,
// posting to a local capture server that applies the ingestion
// validator's rules to every event. The replay tests pin the plugin to
// recorded payloads; this one catches what a recording cannot: a Claude
// Code release that stops firing a hook, or fires it differently.
//
// It makes real model calls, so it runs only when asked, on a copied
// Claude Code (tests/tools/README.md):
//
//   plugin/tests/tools/claude-sandbox.sh <claude binary> -- \
//     env FLIGHTDECK_LIVE_CLAUDE=1 node --test "$PWD/plugin/tests/live_claude.test.mjs"
//
// User settings are not loaded (`--setting-sources project`), so
// no other plugin runs beside this one.
import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { existsSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { assertIngestionContract, pollUntil, startCaptureServer } from "./contract_harness.mjs";
import { requireSandbox, startClaude } from "./tools/claude-stream.mjs";

const PLUGIN = join(dirname(fileURLToPath(import.meta.url)), "..");
const LIVE = process.env.FLIGHTDECK_LIVE_CLAUDE === "1";
if (LIVE) requireSandbox();
const MODEL = "claude-haiku-5-5";
// Each scenario is a few short turns; this bounds a stuck run.
const RUN_TIMEOUT_MS = 240_000;
// The SessionEnd worker posts after the CLI exits; it gives up an
// unflushed backlog after 20 s, so 30 s is past any honest delivery.
const SESSION_END_DEADLINE_MS = 30_000;

const isResult = (message) => message.type === "result";

describe("the plugin in a real claude -p run", { skip: LIVE ? false : "set FLIGHTDECK_LIVE_CLAUDE=1 to run" }, () => {
  let capture;
  let workdir;
  before(async () => {
    capture = await startCaptureServer();
    workdir = mkdtempSync(join(tmpdir(), "fd-live-"));
  });
  after(() => {
    capture?.server.closeAllConnections?.();
    capture?.server.close();
    if (workdir) rmSync(workdir, { recursive: true, force: true });
  });

  /** Runs ``drive`` on a Claude Code with the plugin loaded. Resolves with
   * the events the plugin posted, checked, once the session's end is in. */
  async function runPlugin(drive, args) {
    const from = capture.bodies().length;
    const env = { ...process.env };
    for (const key of Object.keys(env)) {
      if (key.startsWith("FLIGHTDECK_") || key === "CLAUDECODE" || key.startsWith("CLAUDE_CODE_")) delete env[key];
    }
    Object.assign(env, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_QUIET: "1",
    });
    const claude = startClaude(
      ["--model", MODEL, "--plugin-dir", PLUGIN, "--setting-sources", "project", "--include-hook-events", ...args],
      { cwd: workdir, env, timeoutMs: RUN_TIMEOUT_MS },
    );
    let run;
    try {
      await drive(claude);
      run = await claude.finish();
    } finally {
      claude.kill();
    }
    assert.equal(run.status, 0, `claude exited ${run.status}: ${run.stderr}`);
    const events = await pollUntil(
      () => {
        const bodies = capture.bodies().slice(from);
        return bodies.some((b) => b.event_type === "session_end") ? bodies : null;
      },
      "session_end from the detached worker",
      SESSION_END_DEADLINE_MS,
    );
    checkQuiet(run.messages);
    for (const body of events) assertIngestionContract(body);
    const types = events.map((b) => b.event_type);
    assert.equal(types.filter((t) => t === "session_start").length, 1);
    assert.equal(types.filter((t) => t === "session_end").length, 1);
    assert.equal(types.at(-1), "session_end");
    assert.equal(new Set(events.map((b) => b.session_id)).size, 1, "one Flightdeck session");
    const calls = events.filter((b) => b.event_type === "post_call");
    assert.equal(new Set(calls.map((c) => c.id)).size, calls.length, "each model call is sent once");
    for (const call of calls) {
      assert.ok(call.tokens_input > 0 && call.tokens_output > 0, `post_call ${call.id} carries tokens`);
      assert.match(call.model, /^claude-haiku-5-5/);
    }
    return { events, calls };
  }

  /** No hook failed. An asynchronous one still running when the run ends
   * is "cancelled", which is not a failure. */
  function checkQuiet(messages) {
    const hooks = messages.filter((m) => m.type === "system" && m.subtype === "hook_response");
    assert.ok(hooks.length > 0, "the run reports its hooks");
    assert.deepEqual(
      hooks.filter((h) => !["success", "cancelled"].includes(h.outcome)),
      [],
    );
  }

  it("reports the session, its model calls and its tool call, and no hook fails", async () => {
    const { events, calls } = await runPlugin(
      async (claude) => {
        claude.send("Run `echo flightdeck-live` with the Bash tool, then reply with one word.");
        await claude.next(isResult, "the end of the turn");
      },
      ["--allowedTools", "Bash(echo:*)"],
    );
    assert.ok(calls.length >= 1, "at least one model call");
    const [bash] = events.filter((b) => b.event_type === "tool_call");
    assert.equal(bash?.tool_name, "Bash");
    assert.equal(events[0].context.entrypoint, "sdk-cli");
  });

  it("reports the call that compacted the session, once", async () => {
    const { events, calls } = await runPlugin(async (claude) => {
      for (const prompt of ["Reply with one word.", "/compact", "Reply with another word."]) {
        claude.send(prompt);
        await claude.next(isResult, `the end of ${prompt}`);
      }
    }, []);
    const compactions = calls.filter((c) => c.provider_metadata.query_source === "compact");
    assert.equal(compactions.length, 1);
    assert.ok(events.indexOf(compactions[0]) < events.findIndex((b) => b.signal === "context_compacted"));
    const total = calls.reduce((sum, c) => sum + c.tokens_total, 0);
    assert.equal(Math.max(...calls.map((c) => c.tokens_used_session)), total);
  });

  it("reports an interrupted turn and the command it stopped, and goes on after it", async () => {
    const { events, calls } = await runPlugin(
      async (claude) => {
        claude.send("Run exactly `touch started && sleep 30` with the Bash tool, in the foreground. Then reply with one word.");
        await claude.when(() => existsSync(join(workdir, "started")), "the command to start");
        await claude.request({ subtype: "interrupt" });
        await claude.next(isResult, "the end of the interrupted turn");
        claude.send("Reply with the one word: resumed.");
        await claude.next(isResult, "the end of the next turn");
      },
      ["--allowedTools", "Bash"],
    );
    assert.equal(calls[0].stop_reason, "tool_use", "the call that asked for the interrupted command");
    assert.equal(calls.at(-1).stop_reason, "end_turn", "the call after the interrupt");
    const stopped = events.filter((b) => b.event_type === "tool_call");
    assert.deepEqual(stopped.map((b) => [b.tool_name, b.error?.interrupted]), [["Bash", true]]);
    const ends = events.filter((b) => b.signal === "turn_ended");
    assert.deepEqual(ends.map((b) => [b.signal_data.outcome, b.signal_data.interrupted_by]), [["interrupted", "user"]]);
  });
});
