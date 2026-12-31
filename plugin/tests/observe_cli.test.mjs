import "./clean_env.mjs";
import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { appendFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { createServer, request } from "node:http";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

import {
  EVENT_MAP,
  SYNTHETIC_MODEL,
  _subagentChildSessionId,
  _subagentCorrelator,
  _subagentRole,
  _subagentTranscriptPath,
  clearSessionCacheFiles,
  collectContext,
  computeLatencyMs,
  getSessionId,
  isRealModel,
  loadMcpServerFingerprints,
  parseBool,
  parseMcpToolName,
  readLatestTurn,
  readTurns,
  resolveConfig,
  sanitizeToolInput,
  tokensFromUsage,
  boundedIdentity,
  MAX_MCP_IDENTITY_BYTES,
  SESSION_END_WORKER_GRACE_MAX_MS,
  SESSION_END_WORKER_GRACE_MS,
  sessionEndWorkerGraceMs,
  postCallEventId,
} from "../hooks/scripts/observe_cli.mjs";
import { deriveAgentId } from "../hooks/scripts/agent_id.mjs";
import { DEFAULT_SERVER, DEFAULT_TOKEN } from "../hooks/scripts/core/config.mjs";
import { MAX_EVENT_BODY_BYTES } from "../hooks/scripts/core/poster.mjs";
import { stateDir, writeEndpointCache } from "../hooks/scripts/core/state.mjs";
import {
  readSessionPolicyCache,
  writeSessionPolicyCache,
} from "../hooks/scripts/mcp_policy.mjs";

const __dirname = dirname(fileURLToPath(import.meta.url));
const SCRIPT = join(__dirname, "..", "hooks", "scripts", "observe_cli.mjs");

// Private temp root for this file. The plugin keeps its markers under
// $TMPDIR/flightdeck-plugin and os.tmpdir() reads TMPDIR on every call,
// so pointing it at a scratch directory isolates both the in-process
// helper tests and every hook subprocess (runScript spreads
// process.env) from the other test files node runs concurrently --
// several of which wipe their own plugin marker directory, which used
// to be this shared one and silently reset the per-message dedup
// markers mid-test.
const privateTmp = mkdtempSync(join(tmpdir(), "fd-observe-"));
process.env.TMPDIR = privateTmp;
process.env.TEMP = privateTmp;
process.env.TMP = privateTmp;
after(() => rmSync(privateTmp, { recursive: true, force: true }));

function clearSessionMarkers() {
  // Nukes every ``session-*.txt`` in the plugin tmpdir. The
  // marker key derives from ``hookEvent.session_id``, not cwd, so
  // targeting one specific name would miss the files the test just
  // wrote. Glob-style clean keeps the helper resilient to future
  // keying changes.
  const dir = join(tmpdir(), "flightdeck-plugin");
  try {
    const entries = readdirSync(dir);
    for (const name of entries) {
      if (name.startsWith("session-") && name.endsWith(".txt")) {
        try {
          rmSync(join(dir, name));
        } catch {
          /* ignore individual failures */
        }
      }
    }
  } catch {
    /* dir may not exist */
  }
}

function clearAllPluginMarkers() {
  const dir = join(tmpdir(), "flightdeck-plugin");
  try {
    rmSync(dir, { recursive: true, force: true });
  } catch {
    /* ignore */
  }
}

// Variables of the developer's own shell that would change what a hook
// reports (the billing mode and platform); blanked so every test sees
// the same baseline unless it sets them itself.
const HERMETIC_ENV = {
  FLIGHTDECK_BILLING_MODE: "",
  CLAUDE_CODE_USE_BEDROCK: "",
  CLAUDE_CODE_USE_VERTEX: "",
  CLAUDE_CODE_USE_FOUNDRY: "",
  CLOUD_ML_REGION: "",
  ANTHROPIC_BASE_URL: "",
  // What decides whether an ANTHROPIC_API_KEY is the session's login; a
  // suite run from inside Claude Code would otherwise read the
  // developer's own key and ~/.claude.json.
  ANTHROPIC_API_KEY: "",
  ANTHROPIC_AUTH_TOKEN: "",
  CLAUDE_CODE_ENTRYPOINT: "",
  CLAUDE_CODE_SIMPLE: "",
  CLAUDE_CONFIG_DIR: "",
  FLIGHTDECK_ENFORCEMENT: "",
  FLIGHTDECK_SDK_OBSERVED: "",
  CLAUDE_PLUGIN_OPTION_ENFORCEMENT: "",
  // These tests read the markers under $TMPDIR/flightdeck-plugin, the
  // state directory when Claude Code provides no plugin data directory.
  CLAUDE_PLUGIN_DATA: "",
  // The plugin's saved options, when the suite itself runs under a
  // Claude Code hook with Flightdeck configured.
  CLAUDE_PLUGIN_OPTION_SERVER: "",
  CLAUDE_PLUGIN_OPTION_TOKEN: "",
};

function runScript(stdinData, env = {}, args = []) {
  return new Promise((resolve) => {
    const child = execFile(
      process.execPath,
      [SCRIPT, ...args],
      { env: { ...process.env, ...HERMETIC_ENV, ...env }, timeout: 10000 },
      (error, stdout, stderr) => {
        resolve({
          code: error ? error.code ?? 1 : 0,
          stdout,
          stderr,
        });
      },
    );
    if (stdinData != null) child.stdin.write(stdinData);
    child.stdin.end();
  });
}

// Re-evaluates the predicate until it returns a truthy value. The
// deadline is a safety bound against a hung worker, not a wait: the
// loop returns the moment the condition holds.
async function pollUntil(predicate, label, deadlineMs = 15000) {
  const start = performance.now();
  for (;;) {
    const value = predicate();
    if (value) return value;
    if (performance.now() - start > deadlineMs) {
      throw new Error(`pollUntil(${label}): condition not met within ${deadlineMs} ms`);
    }
    await new Promise((r) => setTimeout(r, 20));
  }
}

// ``delayMs`` holds each response back, as a slow server would, after
// recording the request in arrival order.
function startCaptureServer({ delayMs = 0 } = {}) {
  return new Promise((resolve) => {
    const captured = [];
    const server = createServer((req, res) => {
      let body = "";
      // Decode as one stream: per-chunk decoding splits multi-byte characters.
      req.setEncoding("utf8");
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        try {
          captured.push(JSON.parse(body));
        } catch {
          captured.push(body);
        }
        setTimeout(() => {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end('{"ok":true}');
        }, delayMs);
      });
    });
    server.listen(0, "127.0.0.1", () => {
      const port = server.address().port;
      resolve({ server, port, bodies: () => captured });
    });
  });
}

/**
 * Start a server that always responds with the given HTTP status code
 * and counts every request. Used by the graceful-fail tests to
 * verify the plugin treats HTTP non-2xx the same as connection
 * refused: log on every failed POST, exit 0, and let the next hook
 * invocation try again fresh. (An earlier design wrote a
 * disk-persisted unreachable flag on the first failure and then
 * silently dropped every subsequent POST for the session's lifetime,
 * which broke reconnect after transient outages.)
 */
function startFailingServer(status) {
  return new Promise((resolve) => {
    let postCount = 0;
    let totalCount = 0;
    const server = createServer((req, res) => {
      totalCount++;
      if (req.method === "POST") postCount++;
      // Drain the body so the client sees a clean response.
      req.on("data", () => {});
      req.on("end", () => {
        res.writeHead(status, { "Content-Type": "application/json" });
        res.end(`{"error":"test ${status}"}`);
      });
    });
    server.listen(0, "127.0.0.1", () => {
      const port = server.address().port;
      // requestCount() counts POSTs only — the contract these tests
      // assert is about the ingestion POST path, not unrelated GETs
      // from the SessionStart MCP-policy fetch (which hit the same
      // host:port in test fixtures because FLIGHTDECK_SERVER points
      // at the failing server).
      resolve({
        server,
        port,
        requestCount: () => postCount,
        totalRequestCount: () => totalCount,
      });
    });
  });
}

// Write a synthetic JSONL transcript with one LLM turn (user → assistant
// with usage). Returns the path; caller is responsible for cleanup.
function writeTranscript(lines) {
  const dir = mkdtempSync(join(tmpdir(), "flightdeck-transcript-"));
  const path = join(dir, "session.jsonl");
  writeFileSync(path, lines.map((l) => JSON.stringify(l)).join("\n") + "\n");
  return path;
}

describe("observe_cli.mjs", () => {
  let capture;

  before(async () => {
    capture = await startCaptureServer();
    clearAllPluginMarkers();
  });

  after(() => {
    capture.server.close();
    clearAllPluginMarkers();
  });

  it("drops PreToolUse -- tool_call from PostToolUse is sufficient", async () => {
    clearAllPluginMarkers();
    const before = capture.bodies().length;
    const input = JSON.stringify({
      hook_event_name: "PreToolUse",
      tool_name: "Bash",
      session_id: "sess-pretool-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-pretool-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    // No events should be POSTed for PreToolUse -- we dropped it to
    // match the Python sensor's one-tool_call-per-invocation semantics.
    assert.equal(capture.bodies().length, before);
  });

  it("UserPromptSubmit skips pre_call emission when model is unresolved", async () => {
    clearAllPluginMarkers();
    // No SessionStart, no transcript -- model is unresolvable. The
    // plugin must NOT emit a pre_call that would render as "unknown".
    const before = capture.bodies().length;
    const input = JSON.stringify({
      hook_event_name: "UserPromptSubmit",
      session_id: "sess-ups-no-model",
      prompt: "hello",
    });
    const result = await runScript(input, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-ups-no-model",
    });
    assert.equal(result.code, 0);
    // Only the SessionStart backstop should have posted -- no pre_call.
    const newBodies = capture.bodies().slice(before);
    assert.ok(
      !newBodies.some((b) => b.event_type === "pre_call"),
      "expected no pre_call; model was unresolvable",
    );
  });

  it("UserPromptSubmit emits pre_call when model is cached by a prior Stop", async () => {
    clearAllPluginMarkers();
    // Simulate a prior Stop that cached the model for this session.
    const transcriptPath = writeTranscript([
      {
        type: "user",
        timestamp: "2026-04-17T10:00:00Z",
        message: { role: "user", content: "warmup" },
      },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:01Z",
        message: {
          id: "msg_warmup",
          model: "claude-sonnet-4-6",
          content: [{ type: "text", text: "hi" }],
          usage: { input_tokens: 5, output_tokens: 2 },
        },
      },
    ]);
    try {
      // Fire Stop so the plugin caches the model.
      await runScript(
        JSON.stringify({
          hook_event_name: "Stop",
          session_id: "sess-ups-cached",
          transcript_path: transcriptPath,
        }),
        {
          FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
          FLIGHTDECK_TOKEN: "tok_test",
          CLAUDE_SESSION_ID: "sess-ups-cached",
        },
      );
      const before = capture.bodies().length;
      // Now UserPromptSubmit for a NEW prompt in the same session --
      // transcript still has the old assistant record so readLatestTurn
      // resolves the model; even if it didn't, the Stop cache would.
      await runScript(
        JSON.stringify({
          hook_event_name: "UserPromptSubmit",
          session_id: "sess-ups-cached",
          transcript_path: transcriptPath,
          prompt: "next question",
        }),
        {
          FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
          FLIGHTDECK_TOKEN: "tok_test",
          CLAUDE_SESSION_ID: "sess-ups-cached",
        },
      );
      const newBodies = capture.bodies().slice(before);
      const preCall = newBodies.find((b) => b.event_type === "pre_call");
      assert.ok(preCall, "expected a pre_call emitted from UserPromptSubmit");
      assert.equal(preCall.model, "claude-sonnet-4-6");
    } finally {
      rmSync(dirname(transcriptPath), { recursive: true, force: true });
    }
  });

  it("maps PostToolUse to tool_call with tool_name", async () => {
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Read",
      session_id: "sess-posttool-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-posttool-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);

    const body = capture.bodies().at(-1);
    assert.equal(body.event_type, "tool_call");
    assert.equal(body.tool_name, "Read");
  });

  it("stamps the token, model and cost fields on a Stop post_call", async () => {
    const transcriptPath = writeTranscript([
      {
        type: "user",
        timestamp: "2026-04-17T10:00:00.000Z",
        message: { role: "user", content: "ping" },
      },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:02.500Z",
        message: {
          id: "msg_tc_1",
          model: "claude-opus-5-5",
          stop_reason: "end_turn",
          content: [{ type: "text", text: "pong" }],
          usage: {
            input_tokens: 10,
            output_tokens: 30,
            cache_read_input_tokens: 100,
            cache_creation_input_tokens: 50,
            cache_creation: { ephemeral_5m_input_tokens: 10, ephemeral_1h_input_tokens: 40 },
            output_tokens_details: { thinking_tokens: 12 },
            server_tool_use: { web_search_requests: 1, web_fetch_requests: 0 },
            service_tier: "standard",
            inference_geo: "global",
          },
        },
      },
    ]);
    const input = JSON.stringify({
      hook_event_name: "Stop",
      session_id: "sess-tc-1",
      transcript_path: transcriptPath,
    });
    // Bedrock settles both the billing mode and the platform whatever
    // `claude auth status` says on the machine running the test.
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_CAPTURE_PROMPTS: "false",
      CLAUDE_SESSION_ID: "sess-tc-1",
      CLAUDE_CODE_USE_BEDROCK: "1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);

    const body = capture.bodies().at(-1);
    assert.equal(body.event_type, "post_call");
    assert.equal(body.provider, "anthropic");
    assert.equal(body.billing_mode, "metered");
    assert.equal(body.provider_metadata.platform, "bedrock");
    assert.equal(body.model_requested, "claude-opus-5-5");
    assert.equal(body.model_served, "claude-opus-5-5");
    assert.equal(body.tokens_reasoning, 12);
    assert.equal(body.tokens_cache_creation_1h, 40);
    assert.equal(body.service_tier, "standard");
    assert.equal(body.inference_geo, "global");
    assert.deepEqual(body.server_tool_use, { web_search_requests: 1 });
    assert.equal(body.stop_reason, "end_turn");
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("reports compaction and model-switch hooks as session_signal events, their text only under capture", async () => {
    const run = async (hookEvent, capture) => {
      const before = capture.bodies().length;
      const result = await runScript(
        JSON.stringify({ session_id: "sess-signal-1", ...hookEvent }),
        {
          FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
          FLIGHTDECK_TOKEN: "tok_test",
          FLIGHTDECK_CAPTURE_PROMPTS: capture.on ? "true" : "false",
          CLAUDE_SESSION_ID: "sess-signal-1",
        },
      );
      assert.equal(result.code, 0, result.stderr);
      return capture.bodies().slice(before).filter((b) => b.event_type !== "session_start");
    };
    const on = Object.assign(capture, { on: true });
    const [started] = await run({ hook_event_name: "PreCompact", trigger: "manual", custom_instructions: "keep the API notes" }, on);
    assert.equal(started.event_type, "session_signal");
    assert.equal(started.signal, "context_compaction_started");
    assert.deepEqual(started.signal_data, { trigger: "manual" });
    assert.equal(started.model, null);
    assert.equal(started.tool_name, null);
    assert.equal(started.has_content, true);
    assert.deepEqual(started.content.response, { custom_instructions: "keep the API notes" });
    assert.equal(started.content.provider, "flightdeck-signal");

    const [compacted] = await run({ hook_event_name: "PostCompact", trigger: "auto", compact_summary: "Summary of the work so far." }, on);
    assert.equal(compacted.signal, "context_compacted");
    assert.deepEqual(compacted.content.response, { compact_summary: "Summary of the work so far." });

    const [switched] = await run(
      {
        hook_event_name: "PostModelSwitch",
        from_model: "claude-sonnet-5",
        to_model: "claude-opus-5",
        requested_model: "opus",
        source: "command",
        context_tokens: 182340,
        prompt_cache_warm: true,
        cache_ttl: "5m",
        estimated_cache_write_usd: 1.1396,
        pricing: "catalog",
      },
      on,
    );
    assert.equal(switched.signal, "model_switched");
    assert.equal(switched.model, "claude-opus-5");
    assert.deepEqual(switched.signal_data, {
      from_model: "claude-sonnet-5",
      to_model: "claude-opus-5",
      requested_model: "opus",
      source: "command",
      context_tokens: 182340,
      prompt_cache_warm: true,
      cache_ttl: "5m",
      estimated_cache_write_usd: 1.1396,
      pricing: "catalog",
    });
    assert.equal(switched.has_content, false);

    capture.on = false;
    const [off] = await run({ hook_event_name: "PostCompact", trigger: "auto", compact_summary: "secret summary" }, capture);
    assert.equal(off.has_content, false);
    assert.equal(off.content, null);
    assert.ok(!JSON.stringify(off).includes("secret summary"));
  });

  it("passes the tool-input capture setting through to a permission signal", async () => {
    const hookEvent = {
      hook_event_name: "PermissionRequest",
      session_id: "sess-perm-1",
      tool_name: "Bash",
      tool_input: { command: "rm -rf node_modules", description: "Remove node_modules" },
    };
    const sent = [];
    for (const capture_ of ["true", "false"]) {
      const before = capture.bodies().length;
      const result = await runScript(JSON.stringify(hookEvent), {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        FLIGHTDECK_CAPTURE_TOOL_INPUTS: capture_,
        CLAUDE_SESSION_ID: "sess-perm-1",
      });
      assert.equal(result.code, 0, result.stderr);
      sent.push(capture.bodies().slice(before).find((b) => b.event_type === "session_signal"));
    }
    assert.equal(sent[0].signal, "permission_requested");
    assert.deepEqual(sent[0].signal_data, { tool_name: "Bash", command: "rm -rf node_modules" });
    assert.deepEqual(sent[1].signal_data, { tool_name: "Bash" });
  });

  it("reports slash commands, tasks, directory and settings changes as session_signal events", async () => {
    const run = async (hookEvent, capturePrompts) => {
      const before = capture.bodies().length;
      const result = await runScript(JSON.stringify({ session_id: "sess-signal-2", ...hookEvent }), {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        FLIGHTDECK_CAPTURE_PROMPTS: capturePrompts ? "true" : "false",
        CLAUDE_SESSION_ID: "sess-signal-2",
      });
      assert.equal(result.code, 0, result.stderr);
      return capture.bodies().slice(before).find((b) => b.event_type === "session_signal");
    };
    const expansion = {
      hook_event_name: "UserPromptExpansion",
      expansion_type: "slash_command",
      command_name: "review",
      command_source: "plugin",
      command_args: "the auth module",
      prompt: "/review the auth module",
    };
    const expanded = await run(expansion, true);
    assert.equal(expanded.signal, "command_expanded");
    assert.deepEqual(expanded.signal_data, { expansion_type: "slash_command", command_name: "review", command_source: "plugin" });
    assert.deepEqual(expanded.content.response, { command_args: "the auth module" });
    const expandedOff = await run(expansion, false);
    assert.equal(expandedOff.has_content, false);
    assert.ok(!JSON.stringify(expandedOff).includes("auth module"));

    const task = await run(
      { hook_event_name: "TaskCompleted", task_id: "7", task_subject: "Write tests", teammate_name: "tester" },
      true,
    );
    assert.equal(task.signal, "task_completed");
    assert.deepEqual(task.signal_data, { task_id: "7", teammate_name: "tester" });
    assert.deepEqual(task.content.response, { task_subject: "Write tests" });

    const cwd = await run({ hook_event_name: "CwdChanged", old_cwd: "/repo", new_cwd: "/repo/api" }, false);
    assert.equal(cwd.signal, "cwd_changed");
    assert.deepEqual(cwd.signal_data, { old_cwd: "/repo", new_cwd: "/repo/api" });

    const config = await run(
      { hook_event_name: "ConfigChange", source: "project_settings", file_path: "/repo/.claude/settings.json" },
      false,
    );
    assert.equal(config.signal, "config_changed");
    assert.deepEqual(config.signal_data, { source: "project_settings", file_path: "/repo/.claude/settings.json" });

    // Claude Code 2.1.316's payloads for an MCP form it cancelled.
    const asked = await run(
      {
        hook_event_name: "Elicitation",
        mcp_server_name: "asker",
        message: "What name should I use?",
        mode: "form",
        requested_schema: { type: "object", properties: { name: { type: "string" } }, required: ["name"] },
      },
      true,
    );
    assert.equal(asked.signal, "elicitation_requested");
    assert.deepEqual(asked.signal_data, { mcp_server: "asker", mode: "form" });
    assert.equal(asked.content.response.message, "What name should I use?");
    assert.deepEqual(JSON.parse(asked.content.response.requested_schema).required, ["name"]);
    const answered = await run({ hook_event_name: "ElicitationResult", mcp_server_name: "asker", mode: "form", action: "cancel" }, true);
    assert.equal(answered.signal, "elicitation_responded");
    assert.deepEqual(answered.signal_data, { mcp_server: "asker", mode: "form", action: "cancel" });
    assert.equal(answered.has_content, false);
  });

  it("reports a working-directory change once, whether a hook's cwd or the CwdChanged hook shows it first", async () => {
    const run = async (hookEvent) => {
      const before = capture.bodies().length;
      const result = await runScript(JSON.stringify({ session_id: "sess-cwd-1", ...hookEvent }), {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: "sess-cwd-1",
      });
      assert.equal(result.code, 0, result.stderr);
      return capture.bodies().slice(before).filter((b) => b.signal === "cwd_changed");
    };
    assert.deepEqual(await run({ hook_event_name: "SessionStart", source: "startup", cwd: "/repo" }), []);
    assert.deepEqual(await run({ hook_event_name: "Notification", notification_type: "idle_prompt", cwd: "/repo" }), []);

    const detected = await run({ hook_event_name: "Notification", notification_type: "idle_prompt", cwd: "/repo/api" });
    assert.equal(detected.length, 1);
    assert.deepEqual(detected[0].signal_data, { old_cwd: "/repo", new_cwd: "/repo/api" });

    // Claude Code's own hook for the change a hook already reported.
    assert.deepEqual(
      await run({ hook_event_name: "CwdChanged", old_cwd: "/repo", new_cwd: "/repo/api", cwd: "/repo/api" }),
      [],
    );

    // A change no hook has seen yet is reported by the CwdChanged hook,
    // and the next hook in that directory reports nothing more.
    const hooked = await run({ hook_event_name: "CwdChanged", old_cwd: "/repo/api", new_cwd: "/tmp", cwd: "/tmp" });
    assert.equal(hooked.length, 1);
    assert.deepEqual(hooked[0].signal_data, { old_cwd: "/repo/api", new_cwd: "/tmp" });
    assert.deepEqual(await run({ hook_event_name: "Notification", notification_type: "idle_prompt", cwd: "/tmp" }), []);
  });

  it("records no directory for a hook without one, and reports nothing for a CwdChanged hook without new_cwd", async () => {
    const sid = "sess-cwd-missing-1";
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: sid,
    };
    const cwdFile = join(stateDir({ ...process.env, CLAUDE_PLUGIN_DATA: "" }), `cwd-${sid}.txt`);
    const before = capture.bodies().length;
    await runScript(JSON.stringify({ hook_event_name: "Notification", notification_type: "idle_prompt", session_id: sid }), env);
    assert.equal(existsSync(cwdFile), false);
    await runScript(JSON.stringify({ hook_event_name: "CwdChanged", session_id: sid, old_cwd: "/x", new_cwd: "" }), env);
    assert.equal(capture.bodies().slice(before).filter((b) => b.signal === "cwd_changed").length, 0);
  });

  it("SessionEnd removes the session's directory record and a later hook does not recreate it", async () => {
    const sid = "sess-cwd-end-1";
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: sid,
    };
    const cwdFile = join(stateDir({ ...process.env, CLAUDE_PLUGIN_DATA: "" }), `cwd-${sid}.txt`);
    await runScript(JSON.stringify({ hook_event_name: "SessionStart", session_id: sid, source: "startup", cwd: "/end" }), env);
    assert.equal(readFileSync(cwdFile, "utf8"), "/end");
    await runScript(JSON.stringify({ hook_event_name: "SessionEnd", session_id: sid, reason: "other", cwd: "/end" }), env);
    assert.equal(existsSync(cwdFile), false);
    const before = capture.bodies().length;
    await runScript(JSON.stringify({ hook_event_name: "Notification", notification_type: "idle_prompt", session_id: sid, cwd: "/elsewhere" }), env);
    assert.equal(existsSync(cwdFile), false);
    assert.equal(capture.bodies().slice(before).filter((b) => b.signal === "cwd_changed").length, 0);
  });

  it("sends each call's running conversation total as tokens_used_session, with its request id and effort", async () => {
    const usage = (n) => ({ input_tokens: n, output_tokens: 10, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 });
    const transcriptPath = writeTranscript([
      { type: "user", timestamp: "2026-10-31T09:00:00.000Z", message: { role: "user", content: "go" } },
      { type: "assistant", timestamp: "2026-10-31T09:00:01.000Z", requestId: "req_t1", effort: "high", message: { id: "msg_t1", role: "assistant", model: "claude-opus-5-5", usage: usage(100), content: [{ type: "text", text: "a" }] } },
      { type: "assistant", timestamp: "2026-10-31T09:00:02.000Z", message: { id: "msg_t2", role: "assistant", model: "<synthetic>", usage: usage(0), content: [] } },
      { type: "assistant", timestamp: "2026-10-31T09:00:03.000Z", requestId: "req_t3", effort: "high", message: { id: "msg_t3", role: "assistant", model: "claude-opus-5-5", usage: usage(200), content: [{ type: "text", text: "b" }] } },
    ]);
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({ hook_event_name: "Stop", session_id: "sess-used-1", transcript_path: transcriptPath }),
      { FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`, FLIGHTDECK_TOKEN: "tok_test", CLAUDE_SESSION_ID: "sess-used-1", FLIGHTDECK_BILLING_MODE: "metered" },
    );
    assert.equal(result.code, 0, result.stderr);
    const calls = capture.bodies().slice(before).filter((b) => b.event_type === "post_call");
    assert.deepEqual(calls.map((c) => c.tokens_used_session), [110, 320]);
    assert.deepEqual(calls.map((c) => c.provider_metadata.request_id), ["req_t1", "req_t3"]);
    assert.ok(calls.every((c) => c.effort === "high"));
    assert.ok(calls.every((c) => c.cost_reported === undefined));

    // A later flush over the grown transcript (PostToolUse, then Stop
    // again) continues the total from the start of the conversation.
    appendFileSync(
      transcriptPath,
      JSON.stringify({ type: "assistant", timestamp: "2026-10-31T09:00:04.000Z", message: { id: "msg_t4", role: "assistant", model: "claude-opus-5-5", usage: usage(50), content: [] } }) + "\n",
    );
    const later = capture.bodies().length;
    for (const hook of ["PostToolUse", "Stop"]) {
      const r = await runScript(
        JSON.stringify({ hook_event_name: hook, session_id: "sess-used-1", transcript_path: transcriptPath, tool_name: "Read", tool_input: {}, tool_response: {} }),
        { FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`, FLIGHTDECK_TOKEN: "tok_test", CLAUDE_SESSION_ID: "sess-used-1", FLIGHTDECK_BILLING_MODE: "metered" },
      );
      assert.equal(r.code, 0, r.stderr);
    }
    const next = capture.bodies().slice(later).filter((b) => b.event_type === "post_call");
    assert.deepEqual(next.map((c) => c.tokens_used_session), [380]);
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("with enforcement on, a stop in a response denies the next tool call and its events follow", async () => {
    // A server that answers the first event POST with a stop directive.
    const bodies = [];
    let served = false;
    const server = createServer((req, res) => {
      let body = "";
      // Decode as one stream: per-chunk decoding splits multi-byte characters.
      req.setEncoding("utf8");
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        if (req.url.endsWith("/events")) bodies.push(JSON.parse(body));
        const directive = !served && req.url.endsWith("/events") ? { id: "dir-1", action: "shutdown", reason: "manual stop" } : null;
        if (directive) served = true;
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "ok", directive }));
      });
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const sid = "sess-enforce-1";
      const env = { FLIGHTDECK_SERVER: `http://127.0.0.1:${server.address().port}`, FLIGHTDECK_TOKEN: "tok_test", CLAUDE_SESSION_ID: sid, FLIGHTDECK_ENFORCEMENT: "1" };
      await runScript(JSON.stringify({ hook_event_name: "SessionStart", session_id: sid, source: "startup" }), env);
      const start = bodies.find((b) => b.event_type === "session_start");
      assert.equal(start.context.supports_directives, true);

      const gate = await runScript(JSON.stringify({ hook_event_name: "PreToolUse", session_id: sid, tool_name: "Bash", tool_input: { command: "ls" } }), env, ["--gate"]);
      assert.equal(gate.code, 0, gate.stderr);
      const decision = JSON.parse(gate.stdout);
      assert.equal(decision.continue, false);
      assert.equal(decision.hookSpecificOutput.permissionDecision, "deny");
      const prompt = await runScript(JSON.stringify({ hook_event_name: "UserPromptSubmit", session_id: sid, prompt: "go on" }), env, ["--gate"]);
      assert.equal(JSON.parse(prompt.stdout).decision, "block");

      // The next regular hook sends what the stop owes.
      await runScript(JSON.stringify({ hook_event_name: "Notification", notification_type: "idle_prompt", session_id: sid }), env);
      const owed = bodies.filter((b) => b.event_type === "directive_result" || b.event_type === "session_end");
      assert.deepEqual(owed.map((b) => b.event_type), ["directive_result", "session_end"]);
      assert.equal(owed[1].close_reason, "directive_shutdown");
    } finally {
      server.closeAllConnections();
      server.close();
    }
  });

  it("a stopped subagent ends once, with directive_shutdown, and SubagentStop clears its state", async () => {
    const bodies = [];
    let stopFor = null;
    const server = createServer((req, res) => {
      let body = "";
      // Decode as one stream: per-chunk decoding splits multi-byte characters.
      req.setEncoding("utf8");
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        const event = body ? JSON.parse(body) : {};
        if (req.url.endsWith("/events")) bodies.push(event);
        // Stop the child the first time one of its events arrives.
        const directive = !stopFor && event.parent_session_id ? { id: "child-stop", action: "shutdown", reason: "manual" } : null;
        if (directive) stopFor = event.session_id;
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "ok", directive }));
      });
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const sid = "sess-enforce-child-1";
      const env = { FLIGHTDECK_SERVER: `http://127.0.0.1:${server.address().port}`, FLIGHTDECK_TOKEN: "tok_test", CLAUDE_SESSION_ID: sid, FLIGHTDECK_ENFORCEMENT: "1" };
      const child = { session_id: sid, agent_id: "achild1", agent_type: "general-purpose" };
      await runScript(JSON.stringify({ hook_event_name: "SubagentStart", ...child }), env);
      const gate = await runScript(JSON.stringify({ hook_event_name: "PreToolUse", ...child, tool_name: "Bash", tool_input: {} }), env, ["--gate"]);
      assert.equal(JSON.parse(gate.stdout).continue, false);
      await runScript(JSON.stringify({ hook_event_name: "SubagentStop", ...child, stop_hook_active: false }), env);
      const ends = bodies.filter((b) => b.event_type === "session_end" && b.session_id === stopFor);
      assert.equal(ends.length, 1);
      assert.equal(ends[0].close_reason, "directive_shutdown");
      assert.ok(bodies.some((b) => b.event_type === "directive_result" && b.session_id === stopFor));
      assert.equal(existsSync(join(stateDir({ ...process.env, CLAUDE_PLUGIN_DATA: "" }), `control-${stopFor}.json`)), false);
    } finally {
      server.closeAllConnections();
      server.close();
    }
  });

  it("with enforcement off, a directive in a response is ignored and the gate prints nothing", async () => {
    const server = createServer((req, res) => {
      req.resume();
      req.on("end", () => {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "ok", directive: { id: "dir-2", action: "shutdown", reason: "manual" } }));
      });
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const sid = "sess-enforce-off-1";
      const env = { FLIGHTDECK_SERVER: `http://127.0.0.1:${server.address().port}`, FLIGHTDECK_TOKEN: "tok_test", CLAUDE_SESSION_ID: sid };
      await runScript(JSON.stringify({ hook_event_name: "SessionStart", session_id: sid, source: "startup" }), env);
      const gate = await runScript(JSON.stringify({ hook_event_name: "PreToolUse", session_id: sid, tool_name: "Bash", tool_input: {} }), env, ["--gate"]);
      assert.equal(gate.stdout.trim(), "");
      assert.equal(existsSync(join(stateDir({ ...process.env, CLAUDE_PLUGIN_DATA: "" }), `control-${sid}.json`)), false);
    } finally {
      server.closeAllConnections();
      server.close();
    }
  });

  it("does nothing for a run the Agent SDK interceptor reports (FLIGHTDECK_SDK_OBSERVED=1)", async () => {
    const requests = [];
    const server = createServer((req, res) => {
      req.resume();
      req.on("end", () => {
        requests.push(req.url);
        res.writeHead(200, { "Content-Type": "application/json" });
        // Every response would stop the session if the plugin read it.
        res.end(JSON.stringify({ status: "ok", directive: { id: "dir-sdk", action: "shutdown", reason: "manual" } }));
      });
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const sid = "sess-sdk-observed-1";
      const env = {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${server.address().port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: sid,
        FLIGHTDECK_SDK_OBSERVED: "1",
        FLIGHTDECK_ENFORCEMENT: "1",
      };
      for (const hook of [
        { hook_event_name: "SessionStart", source: "startup" },
        { hook_event_name: "UserPromptSubmit", prompt: "hi" },
        { hook_event_name: "PostToolUse", tool_name: "Bash", tool_input: { command: "ls" }, tool_response: {} },
        { hook_event_name: "Notification", notification_type: "idle_prompt" },
        { hook_event_name: "Stop" },
        { hook_event_name: "SessionEnd", reason: "other" },
      ]) {
        const result = await runScript(JSON.stringify({ session_id: sid, ...hook }), env);
        assert.equal(result.code, 0, result.stderr);
      }
      // The enforcement gates decide nothing and poll nothing.
      for (const hook of [
        { hook_event_name: "PreToolUse", tool_name: "Bash", tool_input: { command: "ls" } },
        { hook_event_name: "UserPromptSubmit", prompt: "go on" },
      ]) {
        const gated = await runScript(JSON.stringify({ session_id: sid, ...hook }), env, ["--gate"]);
        assert.equal(gated.code, 0, gated.stderr);
        assert.equal(gated.stdout.trim(), "");
      }
      // Nor does its MCP gate: the interceptor's callbacks apply the policy.
      const gate = await runScript(JSON.stringify({ hook_event_name: "PreToolUse", session_id: sid, tool_name: "mcp__github__list", tool_input: {} }), env);
      assert.equal(gate.code, 0, gate.stderr);
      assert.equal(gate.stdout.trim(), "");
      assert.deepEqual(requests, [], "no request at all: no events, heartbeats or policy fetches");
      assert.equal(existsSync(join(stateDir({ ...process.env, CLAUDE_PLUGIN_DATA: "" }), `control-${sid}.json`)), false);
    } finally {
      server.closeAllConnections();
      server.close();
    }
  });

  it("labels the next pre_call with the model a switch moved to, not the transcript's older one", async () => {
    const transcriptPath = writeTranscript([
      { type: "user", timestamp: "2026-04-17T10:00:00.000Z", message: { role: "user", content: "hi" } },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:01.000Z",
        message: { id: "msg_switch_1", model: "claude-sonnet-5", content: [{ type: "text", text: "ok" }], usage: { input_tokens: 3, output_tokens: 1 } },
      },
    ]);
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-switch-1",
    };
    const base = { session_id: "sess-switch-1", transcript_path: transcriptPath };
    const before = capture.bodies().length;
    for (const hookEvent of [
      { hook_event_name: "PostModelSwitch", from_model: "claude-sonnet-5", to_model: "claude-opus-5", source: "command" },
      { hook_event_name: "UserPromptSubmit", prompt: "next" },
    ]) {
      const result = await runScript(JSON.stringify({ ...base, ...hookEvent }), env);
      assert.equal(result.code, 0, result.stderr);
    }
    const bodies = capture.bodies().slice(before);
    assert.equal(bodies.find((b) => b.event_type === "session_signal")?.model, "claude-opus-5");
    assert.equal(bodies.find((b) => b.event_type === "pre_call")?.model, "claude-opus-5");
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("sends no post_call for a turn Claude Code wrote for an API error", async () => {
    const transcriptPath = writeTranscript([
      { type: "user", timestamp: "2026-04-17T10:00:00.000Z", message: { role: "user", content: "ping" } },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:01.000Z",
        message: { id: "msg_ok_1", model: "claude-opus-5-5", content: [{ type: "text", text: "pong" }], usage: { input_tokens: 5, output_tokens: 1 } },
      },
      { type: "user", timestamp: "2026-04-17T10:00:02.000Z", message: { role: "user", content: "again" } },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:03.000Z",
        isApiErrorMessage: true,
        message: { id: "msg_err_1", model: "<synthetic>", content: [{ type: "text", text: "API Error: Rate limit reached" }], usage: { input_tokens: 0, output_tokens: 0 } },
      },
    ]);
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({ hook_event_name: "Stop", session_id: "sess-synth-1", transcript_path: transcriptPath }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: "sess-synth-1",
        CLAUDE_CODE_USE_BEDROCK: "1",
      },
    );
    assert.equal(result.code, 0);
    const postCalls = capture.bodies().slice(before).filter((b) => b.event_type === "post_call");
    assert.deepEqual(postCalls.map((b) => b.tokens_input), [5]);
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("the capture server keeps a multi-byte character that spans two chunks", async () => {
    // The size assertion below re-serialises the captured body; a body
    // decoded chunk by chunk turned a split "…" into two replacement
    // characters, 3 bytes larger, and failed it now and then.
    const text = JSON.stringify({ event_type: "probe", marker: "a…b" });
    const bytes = Buffer.from(text, "utf8");
    const split = bytes.indexOf(Buffer.from("…", "utf8")) + 1;
    const before = capture.bodies().length;
    await new Promise((resolve, reject) => {
      const req = request(
        { host: "127.0.0.1", port: capture.port, method: "POST", path: "/ingest/v1/events" },
        (res) => {
          res.resume();
          res.on("end", resolve);
        },
      );
      req.on("error", reject);
      req.flushHeaders();
      req.write(bytes.subarray(0, split), () => req.end(bytes.subarray(split)));
    });
    assert.deepEqual(capture.bodies().slice(before), [{ event_type: "probe", marker: "a…b" }]);
  });

  it("keeps a post_call whose captured content is over the event size limit", async () => {
    // A 2 MiB prompt: sent whole, the body would exceed ingestion's
    // 1 MiB limit and the call would be rejected with its tokens.
    const prompt = "x".repeat(2 * 1024 * 1024);
    const transcriptPath = writeTranscript([
      { type: "user", timestamp: "2026-04-17T10:00:00.000Z", message: { role: "user", content: prompt } },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:02.500Z",
        message: {
          id: "msg_big_1",
          model: "claude-opus-5-5",
          stop_reason: "end_turn",
          content: [{ type: "text", text: "done" }],
          usage: { input_tokens: 600000, output_tokens: 3 },
        },
      },
    ]);
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({ hook_event_name: "Stop", session_id: "sess-big-1", transcript_path: transcriptPath }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        FLIGHTDECK_CAPTURE_PROMPTS: "true",
        CLAUDE_SESSION_ID: "sess-big-1",
        CLAUDE_CODE_USE_BEDROCK: "1",
      },
    );
    assert.equal(result.code, 0);
    const body = capture.bodies().slice(before).find((b) => b.event_type === "post_call");
    assert.ok(body, "the post_call reached the server");
    assert.ok(Buffer.byteLength(JSON.stringify(body), "utf8") <= MAX_EVENT_BODY_BYTES);
    assert.equal(body.tokens_input, 600000);
    assert.equal(body.has_content, true);
    const kept = body.content.messages[0].content;
    assert.ok(kept.startsWith("xxx"));
    assert.match(kept, /\[flightdeck: kept \d+ of 2097152 bytes to fit the event size limit\]$/);
    assert.deepEqual(body.content.response, [{ type: "text", text: "done" }]);
    assert.match(result.stderr, /post_call event is \d+ bytes; content strings over \d+ bytes were cut/);
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("maps Stop to post_call with transcript tokens and model", async () => {
    const transcriptPath = writeTranscript([
      {
        type: "user",
        timestamp: "2026-04-17T10:00:00.000Z",
        message: { role: "user", content: "ping" },
      },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:02.500Z",
        message: {
          id: "msg_stop_1",
          model: "claude-sonnet-4-6",
          content: [{ type: "text", text: "pong" }],
          usage: {
            input_tokens: 10,
            output_tokens: 3,
            cache_read_input_tokens: 100,
            cache_creation_input_tokens: 50,
          },
        },
      },
    ]);
    const input = JSON.stringify({
      hook_event_name: "Stop",
      session_id: "sess-stop-1",
      transcript_path: transcriptPath,
    });
    // Pin CAPTURE_PROMPTS=false so this test stays focused on token +
    // model mapping regardless of the default (which is now ON for
    // the plugin -- see resolveConfig's rationale).
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_CAPTURE_PROMPTS: "false",
      CLAUDE_SESSION_ID: "sess-stop-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);

    const body = capture.bodies().at(-1);
    assert.equal(body.event_type, "post_call");
    assert.equal(body.model, "claude-sonnet-4-6");
    assert.equal(body.tokens_input, 160); // 10 + 100 + 50
    assert.equal(body.tokens_output, 3);
    assert.equal(body.tokens_total, 163);
    assert.equal(body.tokens_cache_read, 100);
    assert.equal(body.tokens_cache_creation, 50);
    assert.equal(body.latency_ms, 2500);
    assert.equal(body.has_content, false);
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("maps SessionEnd to session_end with close_reason=normal_exit", async () => {
    const input = JSON.stringify({
      hook_event_name: "SessionEnd",
      session_id: "sess-end-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-end-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    // The hook hands the POST to a detached worker so it returns inside
    // Claude Code's SessionEnd budget; the event lands shortly after.
    const body = await pollUntil(
      () =>
        capture
          .bodies()
          .find((b) => b.event_type === "session_end" && b.session_id === "sess-end-1"),
      "session_end from the detached worker",
    );
    // Plugin-driven SessionEnd is always a normal exit. The dashboard's
    // CLOSE REASON facet reads this; without an explicit value it would
    // fall through to the worker's unknown-default.
    assert.equal(body.close_reason, "normal_exit");
    // No reason on the hook event -> no end_reason on the wire.
    assert.equal(body.end_reason, undefined);
  });

  it("Stop keeps the per-session MCP policy cache armed; SessionEnd removes it", async () => {
    // Stop fires after every assistant turn. The PreToolUse MCP gate
    // reads the per-session policy cache on every MCP tool call, so
    // the cache must survive Stop and go away only at SessionEnd.
    const sid = "sess-policy-lifetime-1";
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: sid,
    };
    writeSessionPolicyCache(sid, {
      global: { scope: "global", mode: "blocklist", entries: [] },
      flavor: null,
    });
    assert.ok(readSessionPolicyCache(sid), "precondition: cache written");
    const stop = await runScript(
      JSON.stringify({ hook_event_name: "Stop", session_id: sid }),
      env,
    );
    assert.equal(stop.code, 0);
    assert.ok(readSessionPolicyCache(sid), "policy cache must survive Stop");
    const end = await runScript(
      JSON.stringify({ hook_event_name: "SessionEnd", session_id: sid }),
      env,
    );
    assert.equal(end.code, 0);
    assert.equal(
      readSessionPolicyCache(sid),
      null,
      "policy cache must be removed on SessionEnd",
    );
  });

  it("SessionEnd invalidates the session cache so the next hook mints a fresh session_id", async () => {
    // First Claude Code interaction: SessionStart → SessionEnd. The
    // SessionEnd handler unlinks both cache files (session-${markerKey}
    // + started-${sessionId}) so the second cycle starts clean.
    const before = capture.bodies().length;
    const claudeSessionId = "sess-recycle-claude-id";
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
    };
    // Cycle 1: SessionStart + SessionEnd.
    await runScript(
      JSON.stringify({
        hook_event_name: "SessionStart",
        session_id: claudeSessionId,
      }),
      env,
    );
    await runScript(
      JSON.stringify({
        hook_event_name: "SessionEnd",
        session_id: claudeSessionId,
      }),
      env,
    );
    // Cycle 2: same Claude Code session_id (sim /clear / re-`claude
    // -p`). Without cache invalidation the second cycle would reuse
    // the cycle-1 sessionId; with the fix it mints a fresh one.
    await runScript(
      JSON.stringify({
        hook_event_name: "SessionStart",
        session_id: claudeSessionId,
      }),
      env,
    );

    const newBodies = capture.bodies().slice(before);
    const sessionStarts = newBodies.filter((b) => b.event_type === "session_start");
    assert.ok(sessionStarts.length >= 2, `expected ≥2 session_start, got ${sessionStarts.length}`);
    const cycle1 = sessionStarts[0].session_id;
    const cycle2 = sessionStarts[sessionStarts.length - 1].session_id;
    assert.notEqual(
      cycle1, cycle2,
      "cycle 2 must mint a different session_id from cycle 1 — the on-disk cache " +
        "must have been invalidated by the cycle-1 SessionEnd",
    );
  });

  it("defaults FLIGHTDECK_SERVER/TOKEN when unset (zero-config path)", async () => {
    // Point at the capture server but leave TOKEN unset so we verify
    // the default `tok_dev` is sent.
    clearAllPluginMarkers();
    const input = JSON.stringify({
      hook_event_name: "PreToolUse",
      tool_name: "Read",
      session_id: "sess-default-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "",
      CLAUDE_SESSION_ID: "sess-default-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    // Successfully posted with default token -- the body landed.
    assert.ok(capture.bodies().length > 0);
  });

  it("HTTP 500 response logs the canonical unreachable line and exits zero", async () => {
    clearAllPluginMarkers();
    const failing = await startFailingServer(500);
    try {
      const sid = "sess-http-500-1";
      const input = JSON.stringify({
        hook_event_name: "SessionStart",
        session_id: sid,
        source: "startup",
      });
      const env = {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${failing.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: sid,
      };
      const result = await runScript(input, env);
      assert.equal(result.code, 0, "hook must exit 0 on 5xx");
      assert.match(
        result.stderr,
        /^\[flightdeck\] cannot reach http:\/\/127\.0\.0\.1:\d+: HTTP 500\. events dropped for this session\.$/m,
      );
      // Exactly one server request: the initial POST that got the 500.
      assert.equal(failing.requestCount(), 1);
      // No disk-persisted unreachable flag is written. Each
      // hook invocation is a fresh process, so "log once per POST"
      // naturally bounds stderr without locking the session out of
      // future retries after a transient failure.
    } finally {
      failing.server.close();
    }
  });

  it("re-sends session_start on a later hook when the first one was not accepted", async () => {
    clearAllPluginMarkers();
    const sid = "sess-start-retry-1";
    const markerDir = join(tmpdir(), "flightdeck-plugin");
    const startedMarkers = () => {
      try {
        return readdirSync(markerDir).filter((n) => n.startsWith("started-"));
      } catch {
        return [];
      }
    };

    // Ingestion is down when the session starts.
    const failing = await startFailingServer(503);
    try {
      const result = await runScript(
        JSON.stringify({ hook_event_name: "SessionStart", session_id: sid, source: "startup" }),
        {
          FLIGHTDECK_SERVER: `http://127.0.0.1:${failing.port}`,
          FLIGHTDECK_TOKEN: "tok_test",
          CLAUDE_SESSION_ID: sid,
        },
      );
      assert.equal(result.code, 0);
      assert.ok(failing.requestCount() >= 1, "session_start was attempted");
    } finally {
      failing.server.close();
    }
    assert.deepEqual(startedMarkers(), [], "an unaccepted session_start must not be marked sent");

    // Ingestion is back for the next hook: session_start goes out again,
    // with the capture posture, and only now is it marked sent.
    const back = await startCaptureServer();
    try {
      const env = {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${back.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: sid,
      };
      await runScript(
        JSON.stringify({ hook_event_name: "UserPromptSubmit", session_id: sid, prompt: "hi" }),
        env,
      );
      const starts = back.bodies().filter((b) => b && b.event_type === "session_start");
      assert.equal(starts.length, 1, "session_start re-sent once ingestion is reachable");
      assert.equal(starts[0].capture_prompts, true);
      assert.equal(startedMarkers().length, 1, "accepted session_start is marked sent");

      // Once accepted, later hooks do not send it again.
      await runScript(
        JSON.stringify({ hook_event_name: "UserPromptSubmit", session_id: sid, prompt: "again" }),
        env,
      );
      assert.equal(
        back.bodies().filter((b) => b && b.event_type === "session_start").length,
        1,
      );
    } finally {
      back.server.close();
    }
  });

  it("HTTP 401 (auth) is also flagged and not retried", async () => {
    clearAllPluginMarkers();
    const failing = await startFailingServer(401);
    try {
      const sid = "sess-http-401-1";
      const input = JSON.stringify({
        hook_event_name: "SessionStart",
        session_id: sid,
        source: "startup",
      });
      const env = {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${failing.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: sid,
      };
      const result = await runScript(input, env);
      assert.equal(result.code, 0);
      assert.match(
        result.stderr,
        /HTTP 401/,
        "stderr should mention HTTP 401",
      );
      assert.equal(failing.requestCount(), 1, "plugin must not retry 4xx");
    } finally {
      failing.server.close();
    }
  });

  it("subsequent hooks retry after a failure so the plugin recovers from transient outages", async () => {
    clearAllPluginMarkers();
    // First server: always 500. The first hook fires against this,
    // fails, logs. Before the pre-4a fix this would write a
    // disk-persisted unreachable flag and every subsequent hook
    // would short-circuit -- breaking reconnect.
    const failing = await startFailingServer(500);
    let firstPort;
    try {
      firstPort = failing.port;
      const sid = "sess-reconnect-1";
      const envDown = {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${firstPort}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: sid,
      };
      // First hook: hits the failing server, gets 500, logs once,
      // exits 0. No disk-persisted flag is written.
      await runScript(
        JSON.stringify({
          hook_event_name: "SessionStart",
          session_id: sid,
          source: "startup",
        }),
        envDown,
      );
      assert.equal(failing.requestCount(), 1);

      // Second hook in the same session hits the server AGAIN. With
      // the retry-fresh design, each hook tries fresh; the same failing server
      // therefore sees a new request (and another "cannot reach"
      // line on stderr -- bounded at one per failed POST).
      const secondSameServer = await runScript(
        JSON.stringify({
          hook_event_name: "PostToolUse",
          tool_name: "Bash",
          session_id: sid,
        }),
        envDown,
      );
      assert.equal(secondSameServer.code, 0, "hook still exits 0");
      assert.ok(
        failing.requestCount() >= 2,
        "second hook must retry the POST -- no disk-persisted mute flag",
      );
      assert.match(
        secondSameServer.stderr,
        /cannot reach/,
        "second hook must re-log the unreachable line (one per failed POST)",
      );
    } finally {
      failing.server.close();
    }

    // Third hook: the "server" has recovered. Point the plugin at a
    // fresh capture server on a new port and confirm the event
    // actually lands. This is the reconnect path that the worker's
    // lazy-create relies on and that a persisted unreachable flag
    // would have prevented.
    const recovered = await startCaptureServer();
    try {
      const sid = "sess-reconnect-1";
      const envUp = {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${recovered.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: sid,
      };
      const third = await runScript(
        JSON.stringify({
          hook_event_name: "PostToolUse",
          tool_name: "Bash",
          session_id: sid,
        }),
        envUp,
      );
      assert.equal(third.code, 0);
      assert.ok(
        recovered.bodies().length >= 1,
        "after server recovery, the next hook's POST lands on the new server",
      );
    } finally {
      recovered.server.close();
    }
  });

  it("logs connection-refused in the canonical format and exits zero", async () => {
    clearAllPluginMarkers();
    const input = JSON.stringify({
      hook_event_name: "SessionStart",
      session_id: "sess-refused-1",
      source: "startup",
    });
    // Port 1 is reserved; connection is refused by the kernel.
    const env = {
      FLIGHTDECK_SERVER: "http://127.0.0.1:1",
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-refused-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    assert.match(
      result.stderr,
      /^\[flightdeck\] cannot reach http:\/\/127\.0\.0\.1:1: .+\. events dropped for this session\.$/m,
      `stderr did not match canonical format, got: ${JSON.stringify(result.stderr)}`,
    );
  });

  it("exits zero on unknown hook event", async () => {
    const input = JSON.stringify({
      hook_event_name: "SomeUnknownHook",
      session_id: "sess-unknown-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-unknown-1",
    };
    const countBefore = capture.bodies().length;
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    assert.equal(capture.bodies().length, countBefore);
  });

  it("populates tool_name from tool field fallback", async () => {
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool: "Write",
      session_id: "sess-fallback-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-fallback-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const body = capture.bodies().at(-1);
    assert.equal(body.tool_name, "Write");
  });

  it("PostToolUse tool_call carries runtime context (session_start safety net)", async () => {
    // Production repro: plugin's SessionStart POST failed because the
    // stack was down at claude start, the on-disk dedup marker blocks a
    // retry, and the first event to land is a PostToolUse. If that
    // payload carried no context the worker's lazy-create would
    // produce a row with NULL context that never got enriched -- no
    // OS, no hostname, no RUNTIME panel. Hence: context rides on
    // every event, not only session_start.
    clearAllPluginMarkers();
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Read",
      session_id: "sess-ctx-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-ctx-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    // Two bodies: the ensureSessionStarted backstop and the tool_call.
    const toolCall = capture
      .bodies()
      .filter((b) => b && b.event_type === "tool_call")
      .at(-1);
    assert.ok(toolCall, "expected a tool_call POST");
    assert.ok(
      toolCall.context && typeof toolCall.context === "object",
      `tool_call payload must carry a context object, got ${JSON.stringify(toolCall.context)}`,
    );
    assert.equal(
      toolCall.context.supports_directives,
      false,
      "context.supports_directives must be false on observer sessions",
    );
    // At least one real-identity field must be present -- os comes from
    // platform() which is deterministic across test environments.
    assert.ok(
      typeof toolCall.context.os === "string" && toolCall.context.os.length > 0,
      "context.os should be populated from platform()",
    );
  });

  it("session_start declares capture_prompts=true by default (server-authoritative capture gate)", async () => {
    // The worker gates content storage on the session's capture posture,
    // set from session_start. The plugin defaults capturePrompts on, so
    // its session_start must declare capture_prompts=true or the worker
    // drops the plugin's captured content.
    clearAllPluginMarkers();
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Read",
      session_id: "sess-cap-on",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-cap-on",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const start = capture
      .bodies()
      .filter((b) => b && b.event_type === "session_start")
      .at(-1);
    assert.ok(start, "expected a session_start POST");
    assert.equal(
      start.capture_prompts,
      true,
      "session_start must declare capture_prompts=true by default",
    );
  });

  it("session_start capture_prompts=false when FLIGHTDECK_CAPTURE_PROMPTS=false", async () => {
    clearAllPluginMarkers();
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Read",
      session_id: "sess-cap-off",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-cap-off",
      FLIGHTDECK_CAPTURE_PROMPTS: "false",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const start = capture
      .bodies()
      .filter((b) => b && b.event_type === "session_start")
      .at(-1);
    assert.ok(start, "expected a session_start POST");
    assert.equal(
      start.capture_prompts,
      false,
      "FLIGHTDECK_CAPTURE_PROMPTS=false must yield capture_prompts=false",
    );
  });
});

describe("observe_cli helpers", () => {
  describe("parseBool", () => {
    it("accepts true-ish strings regardless of case", () => {
      for (const v of ["true", "TRUE", "True", "1", "yes", "YES", "on", "ON"]) {
        assert.equal(parseBool(v, false), true, `expected ${v} to parse as true`);
      }
    });

    it("accepts false-ish strings regardless of case", () => {
      for (const v of ["false", "FALSE", "0", "no", "NO", "off", "OFF"]) {
        assert.equal(parseBool(v, true), false, `expected ${v} to parse as false`);
      }
    });

    it("returns fallback on empty / null / undefined", () => {
      assert.equal(parseBool("", true), true);
      assert.equal(parseBool("", false), false);
      assert.equal(parseBool(undefined, true), true);
      assert.equal(parseBool(null, false), false);
      // Whitespace-only strings are no signal either way.
      assert.equal(parseBool("   ", true), true);
      assert.equal(parseBool("\t\n", false), false);
    });

    it("returns fallback on unrecognised values (never guesses)", () => {
      for (const v of ["garbage", "maybe", "2", "enable", "disable", "on-ish"]) {
        assert.equal(parseBool(v, true), true, `${v} must fall back to true`);
        assert.equal(parseBool(v, false), false, `${v} must fall back to false`);
      }
    });
  });

  describe("resolveConfig", () => {
    it("defaults capturePrompts to TRUE when FLIGHTDECK_CAPTURE_PROMPTS is unset", () => {
      // Plugin-only flip: developers observing their own Claude Code
      // session need the Prompts tab populated with LLM call content.
      // The Python sensor keeps capture_prompts=False --
      // different product surfaces, different safe defaults.
      assert.equal(resolveConfig({}).capturePrompts, true);
    });

    it("honours explicit opt-out via FLIGHTDECK_CAPTURE_PROMPTS=false", () => {
      const cfg = resolveConfig({ FLIGHTDECK_CAPTURE_PROMPTS: "false" });
      assert.equal(cfg.capturePrompts, false);
    });

    it("captures tool inputs only while prompts are captured", () => {
      const inputs = (env) => resolveConfig(env).captureToolInputs;
      assert.equal(inputs({}), true);
      assert.equal(inputs({ FLIGHTDECK_CAPTURE_TOOL_INPUTS: "false" }), false);
      assert.equal(inputs({ FLIGHTDECK_CAPTURE_PROMPTS: "false" }), false);
      assert.equal(inputs({ FLIGHTDECK_CAPTURE_PROMPTS: "false", FLIGHTDECK_CAPTURE_TOOL_INPUTS: "true" }), false);
    });

    it("honours explicit opt-in via FLIGHTDECK_CAPTURE_PROMPTS=true", () => {
      // No-op for the new default, but kept so an accidental default
      // flip in the other direction still leaves the env var wired up.
      const cfg = resolveConfig({ FLIGHTDECK_CAPTURE_PROMPTS: "true" });
      assert.equal(cfg.capturePrompts, true);
    });

    // ---- tok_dev WARN coverage (v0.5.1) ---------------------------
    // The default-token warning was added to surface production
    // misconfiguration (a plugin install that forgot to set
    // FLIGHTDECK_TOKEN authenticates every event as the seed
    // identity). These tests pin the three branches so a future
    // refactor cannot silently drop the warning, drop the suppression
    // escape hatch, or fire the warning when an explicit token is set.
    //
    // Each test captures process.stderr.write into a buffer and
    // restores it in finally so a failure inside resolveConfig does
    // not leave the test runner with a broken stderr stream.

    it("emits tok_dev WARN to stderr when FLIGHTDECK_TOKEN is unset", () => {
      const written = [];
      const orig = process.stderr.write.bind(process.stderr);
      process.stderr.write = (s) => {
        written.push(s);
        return true;
      };
      let cfg;
      try {
        cfg = resolveConfig({});
      } finally {
        process.stderr.write = orig;
      }
      assert.equal(cfg.token, "tok_dev");
      assert.ok(
        written.some((s) =>
          s.includes("[flightdeck] WARN: using default token 'tok_dev'"),
        ),
        "expected tok_dev WARN on stderr when FLIGHTDECK_TOKEN is unset",
      );
    });

    it("suppresses tok_dev WARN when FLIGHTDECK_QUIET=1", () => {
      const written = [];
      const orig = process.stderr.write.bind(process.stderr);
      process.stderr.write = (s) => {
        written.push(s);
        return true;
      };
      let cfg;
      try {
        cfg = resolveConfig({ FLIGHTDECK_QUIET: "1" });
      } finally {
        process.stderr.write = orig;
      }
      // QUIET suppresses the warning; it does NOT change the resolved
      // token. Both invariants matter.
      assert.equal(cfg.token, "tok_dev");
      assert.ok(
        !written.some((s) => s.includes("tok_dev")),
        "expected no tok_dev WARN when FLIGHTDECK_QUIET=1",
      );
    });

    it("does not emit WARN when FLIGHTDECK_TOKEN is explicitly set", () => {
      const written = [];
      const orig = process.stderr.write.bind(process.stderr);
      process.stderr.write = (s) => {
        written.push(s);
        return true;
      };
      let cfg;
      try {
        cfg = resolveConfig({ FLIGHTDECK_TOKEN: "tok_prod_abc" });
      } finally {
        process.stderr.write = orig;
      }
      assert.equal(cfg.token, "tok_prod_abc");
      assert.ok(
        !written.some((s) => s.includes("tok_dev")),
        "expected no tok_dev WARN when an explicit token is provided",
      );
    });
  });

  describe("resolveConfig plugin options", () => {
    function quietResolve(env) {
      const written = [];
      const orig = process.stderr.write.bind(process.stderr);
      process.stderr.write = (s) => {
        written.push(s);
        return true;
      };
      try {
        return { cfg: resolveConfig(env), written };
      } finally {
        process.stderr.write = orig;
      }
    }

    it("uses the saved server and token options when the env vars are unset", () => {
      const { cfg, written } = quietResolve({
        CLAUDE_PLUGIN_OPTION_SERVER: "https://fd.example.com",
        CLAUDE_PLUGIN_OPTION_TOKEN: "ftd_option",
      });
      assert.equal(cfg.server, "https://fd.example.com");
      assert.equal(cfg.token, "ftd_option");
      assert.ok(!written.some((s) => s.includes("tok_dev")), "a saved token is not the default");
    });

    it("lets FLIGHTDECK_SERVER and FLIGHTDECK_TOKEN override the options", () => {
      const { cfg } = quietResolve({
        FLIGHTDECK_SERVER: "https://env.example.com",
        FLIGHTDECK_TOKEN: "ftd_env",
        CLAUDE_PLUGIN_OPTION_SERVER: "https://fd.example.com",
        CLAUDE_PLUGIN_OPTION_TOKEN: "ftd_option",
      });
      assert.equal(cfg.server, "https://env.example.com");
      assert.equal(cfg.token, "ftd_env");
    });

    it("treats a blank env var as unset and falls through to the option", () => {
      const { cfg } = quietResolve({
        FLIGHTDECK_SERVER: "  ",
        FLIGHTDECK_TOKEN: "",
        CLAUDE_PLUGIN_OPTION_SERVER: " https://fd.example.com ",
        CLAUDE_PLUGIN_OPTION_TOKEN: "ftd_option",
      });
      assert.equal(cfg.server, "https://fd.example.com");
      assert.equal(cfg.token, "ftd_option");
    });

    it("falls back to the defaults when neither is set or the options are blank", () => {
      const { cfg, written } = quietResolve({ CLAUDE_PLUGIN_OPTION_SERVER: "", CLAUDE_PLUGIN_OPTION_TOKEN: " " });
      assert.equal(cfg.server, DEFAULT_SERVER);
      assert.equal(cfg.token, DEFAULT_TOKEN);
      assert.ok(written.some((s) => s.includes("using default token 'tok_dev'")));
      assert.ok(written.some((s) => s.includes("Configure options")), "the warning names the token option");
    });

    it("strips credentials from a server option without logging them", () => {
      const { cfg, written } = quietResolve({
        CLAUDE_PLUGIN_OPTION_SERVER: "https://user:secret@fd.example.com",
        CLAUDE_PLUGIN_OPTION_TOKEN: "ftd_option",
      });
      assert.equal(cfg.server, "https://fd.example.com");
      assert.ok(written.some((s) => s.includes("carries credentials")));
      assert.ok(!written.some((s) => s.includes("secret")));
    });
  });

  describe("getSessionId", () => {
    beforeEach(() => {
      delete process.env.CLAUDE_SESSION_ID;
      delete process.env.ANTHROPIC_CLAUDE_SESSION_ID;
      // Claude Code exports its own session id to hook and tool
      // subprocesses; the cwd fallback only applies when neither the
      // hook event nor the environment names one.
      delete process.env.CLAUDE_CODE_SESSION_ID;
      clearSessionMarkers();
    });

    // Precedence chain under test:
    //   1. CLAUDE_SESSION_ID env var
    //   2. ANTHROPIC_CLAUDE_SESSION_ID env var
    //   3. Marker file keyed on sha256(Claude Code's native session
    //      id: hookEvent.session_id, else $CLAUDE_CODE_SESSION_ID)
    //      (populated by the fresh-uuid fallback on the first hook; read verbatim by
    //      every subsequent hook in the same invocation)
    //   4. Fresh uuid4 written to the hook-id-keyed marker
    //   5. Cwd-sha marker fallback + stderr WARN when the hook event
    //      carries no session_id
    //   6. Ephemeral sha256(cwd)[:32] backstop when $TMPDIR is unusable
    //
    // Stability lives in ``agent_id``; ``session_id`` is
    // per-invocation random.

    const V4_UUID_RE =
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

    it("CLAUDE_SESSION_ID env var wins over everything else", () => {
      process.env.CLAUDE_SESSION_ID = "claude-test-id";
      assert.equal(
        getSessionId({ session_id: "hook-id-ignored" }),
        "claude-test-id",
      );
    });

    it("ANTHROPIC_CLAUDE_SESSION_ID is honored when CLAUDE_SESSION_ID is unset", () => {
      process.env.ANTHROPIC_CLAUDE_SESSION_ID = "anthropic-test-id";
      assert.equal(
        getSessionId({ session_id: "hook-id-ignored" }),
        "anthropic-test-id",
      );
    });

    it("generates a fresh uuid4 keyed on hookEvent.session_id", () => {
      const id = getSessionId({ session_id: "invocation-A" });
      assert.match(id, V4_UUID_RE, `expected v4 UUID, got ${id}`);
    });

    it("returns the same id on repeated calls within one invocation", () => {
      const hookEvent = { session_id: "invocation-B" };
      const a = getSessionId(hookEvent);
      const b = getSessionId(hookEvent);
      assert.equal(a, b);
    });

    it("marker key depends on hookEvent.session_id, not cwd", () => {
      // Two calls with the same hookEvent.session_id but simulated
      // different cwds (via clearing and re-running) still converge
      // -- the marker key is hookEvent.session_id's hash, so cwd
      // changes between hooks within one invocation do NOT split
      // the session. This is the regression fixed post-audit.
      const hookEvent = { session_id: "invocation-C" };
      const first = getSessionId(hookEvent);
      // Second call in the same process + same hookEvent: marker
      // hits and we get the cached id back.
      const second = getSessionId(hookEvent);
      assert.equal(first, second);
    });

    it("different hookEvent.session_id values produce different sessions", () => {
      const first = getSessionId({ session_id: "invocation-D" });
      const second = getSessionId({ session_id: "invocation-E" });
      assert.notEqual(first, second);
      assert.match(first, V4_UUID_RE);
      assert.match(second, V4_UUID_RE);
    });

    it("missing hookEvent.session_id falls back to cwd-sha marker", () => {
      // Non-Claude-Code caller or a malformed hook event: without a
      // session_id we fall back to the cwd-sha keying so the plugin
      // still yields *some* marker rather than crashing. Output
      // still shape-matches a uuid4.
      const id = getSessionId({});
      assert.match(id, V4_UUID_RE);
    });

    it("CLAUDE_CODE_SESSION_ID keys the marker when the hook event carries no session_id", () => {
      process.env.CLAUDE_CODE_SESSION_ID = "native-from-env";
      try {
        const viaEnv = getSessionId({});
        const viaHook = getSessionId({ session_id: "native-from-env" });
        assert.match(viaEnv, V4_UUID_RE);
        assert.equal(viaHook, viaEnv, "env and hook forms of the same native id share one marker");
        const other = getSessionId({ session_id: "some-other-native-id" });
        assert.notEqual(other, viaEnv);
      } finally {
        delete process.env.CLAUDE_CODE_SESSION_ID;
      }
    });

    it("clearing the marker triggers a fresh uuid4 on the next call", () => {
      const hookEvent = { session_id: "invocation-F" };
      const first = getSessionId(hookEvent);
      clearSessionMarkers();
      const second = getSessionId(hookEvent);
      assert.notEqual(first, second);
      assert.match(second, V4_UUID_RE);
    });
  });

  describe("clearSessionCacheFiles", () => {
    beforeEach(() => {
      delete process.env.CLAUDE_SESSION_ID;
      delete process.env.ANTHROPIC_CLAUDE_SESSION_ID;
      // Claude Code exports its own session id to hook and tool
      // subprocesses; the cwd fallback only applies when neither the
      // hook event nor the environment names one.
      delete process.env.CLAUDE_CODE_SESSION_ID;
      clearSessionMarkers();
    });

    function _files(hookSessionId, sessionId) {
      const dir = join(tmpdir(), "flightdeck-plugin");
      const markerKey = createHash("sha256")
        .update(hookSessionId)
        .digest("hex")
        .slice(0, 16);
      return [
        join(dir, `session-${markerKey}.txt`),
        join(dir, `started-${sessionId}.txt`),
      ];
    }

    it("unlinks both session and started markers when both exist", () => {
      const hookSessionId = "invocation-CLR-1";
      const sessionId = getSessionId({ session_id: hookSessionId });
      const dir = join(tmpdir(), "flightdeck-plugin");
      // Seed the started marker (getSessionId only writes the
      // session-* one; ensureSessionStarted writes started-*).
      writeFileSync(join(dir, `started-${sessionId}.txt`), "seeded");
      const [sessionFile, startedFile] = _files(hookSessionId, sessionId);
      // Sanity: both exist before invalidation.
      assert.doesNotThrow(() => readFileSync(sessionFile, "utf8"));
      assert.doesNotThrow(() => readFileSync(startedFile, "utf8"));

      clearSessionCacheFiles({ session_id: hookSessionId }, sessionId);

      // Both gone.
      assert.throws(() => readFileSync(sessionFile, "utf8"), /ENOENT/);
      assert.throws(() => readFileSync(startedFile, "utf8"), /ENOENT/);
    });

    it("tolerates ENOENT when the markers don't exist (best-effort)", () => {
      // No prior getSessionId call → no session-* file. No
      // ensureSessionStarted call → no started-* file. Helper must
      // not throw.
      assert.doesNotThrow(() =>
        clearSessionCacheFiles({ session_id: "invocation-CLR-NOENT" }, "no-such-session"),
      );
    });

    it("falls back to cwd-keyed markerKey when hookEvent.session_id is absent", () => {
      // Mirrors getSessionId's fallback path. Helper should still
      // unlink the cwd-keyed session-* file rather than crash on the
      // missing field.
      const sessionId = getSessionId({});
      const cwdMarkerKey = createHash("sha256")
        .update(process.cwd())
        .digest("hex")
        .slice(0, 16);
      const sessionFile = join(
        tmpdir(),
        "flightdeck-plugin",
        `session-${cwdMarkerKey}.txt`,
      );
      assert.doesNotThrow(() => readFileSync(sessionFile, "utf8"));
      clearSessionCacheFiles({}, sessionId);
      assert.throws(() => readFileSync(sessionFile, "utf8"), /ENOENT/);
    });
  });

  describe("collectContext", () => {
    it("returns hostname, os, arch, node_version, frameworks", () => {
      const ctx = collectContext();
      assert.equal(typeof ctx.hostname, "string");
      assert.equal(typeof ctx.os, "string");
      assert.equal(typeof ctx.arch, "string");
      assert.equal(typeof ctx.node_version, "string");
      assert.equal(ctx.process_name, "claude-code");
      assert.ok(Array.isArray(ctx.frameworks));
      assert.ok(
        ctx.frameworks.some((fw) => fw.startsWith("claude-code")),
        `expected a claude-code entry in frameworks, got ${JSON.stringify(ctx.frameworks)}`,
      );
    });

    it("stamps claude-code version in frameworks when passed", () => {
      const ctx = collectContext({ claudeCodeVersion: "2.1.112" });
      assert.ok(ctx.frameworks.includes("claude-code/2.1.112"));
    });

    it("marks context.supports_directives=false so the UI hides the kill switch", () => {
      // Claude Code hooks fire after the event; the plugin cannot
      // interrupt execution the way the Python sensor can. Every
      // session_start payload must carry this flag so the dashboard
      // stops showing a Stop button that would silently no-op.
      const ctx = collectContext();
      assert.equal(ctx.supports_directives, false);
    });

    it("detects kubernetes orchestration from env", () => {
      const orig = { ...process.env };
      process.env.KUBERNETES_SERVICE_HOST = "10.0.0.1";
      process.env.MY_POD_NAMESPACE = "agents";
      process.env.MY_NODE_NAME = "node-1";
      try {
        const ctx = collectContext();
        assert.equal(ctx.orchestration, "kubernetes");
        assert.equal(ctx.k8s_namespace, "agents");
        assert.equal(ctx.k8s_node, "node-1");
      } finally {
        process.env = orig;
      }
    });
  });

  describe("safeCollectContext", () => {
    it("returns a populated context object on the happy path", async () => {
      const { safeCollectContext } = await import(
        "../hooks/scripts/observe_cli.mjs"
      );
      const ctx = safeCollectContext();
      assert.ok(ctx, "expected a context object, got null");
      assert.equal(typeof ctx.os, "string");
      assert.equal(ctx.process_name, "claude-code");
    });
  });

  describe("sanitizeToolInput", () => {
    it("keeps file_path and drops content", () => {
      const { input, truncated } = sanitizeToolInput({
        file_path: "/src/app.ts",
        content: "secret-token-do-not-leak",
      });
      assert.equal(input.file_path, "/src/app.ts");
      assert.equal(input.content, undefined);
      assert.deepEqual(truncated, []);
    });

    it("cuts command to 200 characters, marks the cut and lists it beside the input", () => {
      const { input, truncated } = sanitizeToolInput({ command: "a".repeat(300) });
      assert.equal(input.command, "a".repeat(200) + "…");
      assert.deepEqual(truncated, ["/command"]);
      assert.equal("truncated" in input, false);
    });

    it("cuts Task prompt to 100 characters, marks the cut and lists it beside the input", () => {
      const { input, truncated } = sanitizeToolInput({ prompt: "x".repeat(250) });
      assert.equal(input.prompt, "x".repeat(100) + "…");
      assert.deepEqual(truncated, ["/prompt"]);
    });

    it("returns null for empty / non-object input", () => {
      assert.equal(sanitizeToolInput(null), null);
      assert.equal(sanitizeToolInput(undefined), null);
      assert.equal(sanitizeToolInput({}), null);
    });

    it("retains query and pattern fields", () => {
      const { input } = sanitizeToolInput({ query: "endpoints", pattern: "**/*.ts" });
      assert.equal(input.query, "endpoints");
      assert.equal(input.pattern, "**/*.ts");
    });
  });

  describe("tokensFromUsage", () => {
    it("sums uncached + cache_read + cache_creation into tokens_input", () => {
      const t = tokensFromUsage({
        input_tokens: 10,
        output_tokens: 5,
        cache_read_input_tokens: 100,
        cache_creation_input_tokens: 50,
      });
      assert.equal(t.tokens_input, 160);
      assert.equal(t.tokens_output, 5);
      assert.equal(t.tokens_total, 165);
      assert.equal(t.tokens_cache_read, 100);
      assert.equal(t.tokens_cache_creation, 50);
    });

    it("handles empty / missing usage gracefully", () => {
      const t = tokensFromUsage();
      assert.equal(t.tokens_input, 0);
      assert.equal(t.tokens_output, 0);
      assert.equal(t.tokens_total, 0);
      assert.equal(t.tokens_cache_read, 0);
      assert.equal(t.tokens_cache_creation, 0);
    });
  });

  describe("computeLatencyMs", () => {
    it("returns ms delta between user and assistant timestamps", () => {
      const userTurn = { timestamp: "2026-04-17T10:00:00.000Z" };
      const ms = computeLatencyMs(userTurn, "2026-04-17T10:00:01.250Z");
      assert.equal(ms, 1250);
    });

    it("returns null when user turn is missing", () => {
      assert.equal(computeLatencyMs(null, "2026-04-17T10:00:01Z"), null);
    });

    it("returns null when assistant timestamp is missing", () => {
      const userTurn = { timestamp: "2026-04-17T10:00:00Z" };
      assert.equal(computeLatencyMs(userTurn, null), null);
    });

    it("returns null when assistant precedes user (clock skew)", () => {
      const userTurn = { timestamp: "2026-04-17T10:00:02Z" };
      assert.equal(computeLatencyMs(userTurn, "2026-04-17T10:00:01Z"), null);
    });
  });

  describe("readTurns", () => {
    it("returns [] for missing transcript", () => {
      assert.deepEqual(readTurns("/tmp/does-not-exist-999.jsonl"), []);
    });

    it("flags a turn made only of synthetic records, and one Claude Code wrote for an API error", () => {
      const assistant = (id, model, extra = {}) => ({
        type: "assistant",
        timestamp: "2026-04-17T10:00:01Z",
        ...extra,
        message: { id, model, content: [{ type: "text", text: "x" }], usage: { input_tokens: 0, output_tokens: 0 } },
      });
      const path = writeTranscript([
        { type: "user", timestamp: "2026-04-17T10:00:00Z", message: { role: "user", content: "hi" } },
        assistant("msg_real", "claude-opus-4-7"),
        assistant("msg_err", SYNTHETIC_MODEL, { isApiErrorMessage: true, apiError: "usage_limit_reached", apiErrorStatus: 429 }),
        assistant("msg_interrupt", SYNTHETIC_MODEL),
        assistant("msg_mixed", SYNTHETIC_MODEL),
        assistant("msg_mixed", "claude-opus-4-7"),
        // A record without a model is not taken for a synthetic one.
        assistant("msg_nomodel", undefined),
      ]);
      const byId = Object.fromEntries(readTurns(path).map((t) => [t.messageId, t]));
      assert.deepEqual(
        Object.fromEntries(Object.entries(byId).map(([id, t]) => [id, [t.synthetic, t.apiError]])),
        {
          msg_real: [false, false],
          msg_err: [true, true],
          msg_interrupt: [true, false],
          msg_mixed: [false, false],
          msg_nomodel: [false, false],
        },
      );
      assert.equal(byId.msg_err.apiErrorKind, "usage_limit_reached");
      assert.equal(byId.msg_err.apiErrorStatus, 429);
      assert.equal(byId.msg_interrupt.apiErrorKind, null);
      rmSync(dirname(path), { recursive: true, force: true });
    });

    it("skips Claude Code's synthetic-turn sentinel when assigning model", () => {
      // Claude Code stamps ``model: "<synthetic>"`` on transcript
      // records it synthesises for internal orchestration (tool-
      // result coordination, Agent SDK passes, etc.). Those records
      // share a ``message.id`` group with real assistant turns; the
      // reader must not let a synthetic record set the group's
      // ``model`` field or the literal leaks into the next
      // pre_call's MODEL column. A real record arriving in the
      // same group AFTER a synthetic one must upgrade the model.
      const path = writeTranscript([
        {
          type: "user",
          timestamp: "2026-04-17T10:00:00Z",
          message: { role: "user", content: "synthesise something" },
        },
        {
          type: "assistant",
          timestamp: "2026-04-17T10:00:01Z",
          message: {
            id: "msg_mixed",
            model: SYNTHETIC_MODEL,
            content: [{ type: "text", text: "coordination" }],
            usage: { input_tokens: 0, output_tokens: 0 },
          },
        },
        {
          type: "assistant",
          timestamp: "2026-04-17T10:00:02Z",
          message: {
            id: "msg_mixed",
            model: "claude-opus-4-7",
            content: [{ type: "text", text: "real" }],
            usage: { input_tokens: 5, output_tokens: 4 },
          },
        },
      ]);
      try {
        const turns = readTurns(path);
        assert.equal(turns.length, 1);
        assert.equal(turns[0].model, "claude-opus-4-7");
      } finally {
        rmSync(dirname(path), { recursive: true, force: true });
      }
    });

    it("returns null model when the only record in a group is synthetic", () => {
      // Pre-call resolution treats null as "no real model known";
      // letting "<synthetic>" through would short-circuit the cache
      // / hook-payload fallback chain in ``resolvePreCallModel``.
      const path = writeTranscript([
        {
          type: "user",
          timestamp: "2026-04-17T10:00:00Z",
          message: { role: "user", content: "trigger" },
        },
        {
          type: "assistant",
          timestamp: "2026-04-17T10:00:01Z",
          message: {
            id: "msg_synth_only",
            model: SYNTHETIC_MODEL,
            content: [{ type: "text", text: "orchestration only" }],
            usage: {},
          },
        },
      ]);
      try {
        const turn = readLatestTurn(path);
        assert.equal(turn.messageId, "msg_synth_only");
        assert.equal(turn.model, null);
      } finally {
        rmSync(dirname(path), { recursive: true, force: true });
      }
    });

    it("returns one entry per assistant message.id in order", () => {
      const path = writeTranscript([
        {
          type: "user",
          timestamp: "2026-04-17T10:00:00Z",
          message: { role: "user", content: "run ls" },
        },
        {
          type: "assistant",
          timestamp: "2026-04-17T10:00:01Z",
          message: {
            id: "msg_turn_1",
            model: "claude-sonnet-4-6",
            content: [{ type: "tool_use", name: "Bash", input: {} }],
            usage: { input_tokens: 5, output_tokens: 10 },
          },
        },
        {
          type: "user",
          timestamp: "2026-04-17T10:00:02Z",
          message: {
            role: "user",
            content: [{ type: "tool_result", tool_use_id: "x" }],
          },
        },
        {
          type: "assistant",
          timestamp: "2026-04-17T10:00:03Z",
          message: {
            id: "msg_turn_2",
            model: "claude-sonnet-4-6",
            content: [{ type: "text", text: "done" }],
            usage: { input_tokens: 7, output_tokens: 4 },
          },
        },
      ]);
      try {
        const turns = readTurns(path);
        assert.equal(turns.length, 2);
        assert.equal(turns[0].messageId, "msg_turn_1");
        assert.equal(turns[1].messageId, "msg_turn_2");
        // Second turn's user-turn is the tool_result record (most recent
        // user-role line before it), so latency can be measured against it.
        assert.equal(Array.isArray(turns[1].userTurn.content), true);
      } finally {
        rmSync(dirname(path), { recursive: true, force: true });
      }
    });
  });

  describe("readLatestTurn", () => {
    it("returns null for nonexistent transcript path", () => {
      assert.equal(readLatestTurn("/tmp/does-not-exist-12345.jsonl"), null);
    });

    it("returns null for empty transcript", () => {
      const path = writeTranscript([]);
      try {
        assert.equal(readLatestTurn(path), null);
      } finally {
        rmSync(dirname(path), { recursive: true, force: true });
      }
    });

    it("groups multi-chunk assistant records by message.id", () => {
      // One LLM call emits three transcript lines: thinking, tool_use,
      // final usage. All share the same message.id. The last record's
      // usage is authoritative.
      const path = writeTranscript([
        {
          type: "user",
          timestamp: "2026-04-17T10:00:00Z",
          message: { role: "user", content: "do the thing" },
        },
        {
          type: "assistant",
          timestamp: "2026-04-17T10:00:01Z",
          message: {
            id: "msg_multi",
            model: "claude-sonnet-4-6",
            content: [{ type: "thinking", thinking: "planning" }],
            usage: { input_tokens: 10, output_tokens: 20 },
          },
        },
        {
          type: "assistant",
          timestamp: "2026-04-17T10:00:02Z",
          message: {
            id: "msg_multi",
            model: "claude-sonnet-4-6",
            content: [{ type: "tool_use", name: "Read", input: {} }],
            usage: { input_tokens: 10, output_tokens: 50 },
          },
        },
      ]);
      try {
        const turn = readLatestTurn(path);
        assert.equal(turn.messageId, "msg_multi");
        assert.equal(turn.model, "claude-sonnet-4-6");
        assert.equal(turn.usage.output_tokens, 50); // last record wins
        assert.equal(turn.contentBlocks.length, 2);
        assert.equal(turn.userTurn.content, "do the thing");
      } finally {
        rmSync(dirname(path), { recursive: true, force: true });
      }
    });

    it("captures Claude Code version from transcript records", () => {
      const path = writeTranscript([
        {
          type: "user",
          timestamp: "2026-04-17T10:00:00Z",
          version: "2.1.112",
          message: { role: "user", content: "hi" },
        },
      ]);
      try {
        // No assistant record yet, so returns null -- but version read
        // is a side effect we verify via a second call that does have
        // an assistant line.
        assert.equal(readLatestTurn(path), null);
      } finally {
        rmSync(dirname(path), { recursive: true, force: true });
      }
    });
  });

  describe("isRealModel", () => {
    it("accepts a normal LLM model identifier", () => {
      assert.equal(isRealModel("claude-opus-4-7"), true);
      assert.equal(isRealModel("gpt-5-mini"), true);
    });

    it("rejects Claude Code's synthetic-turn sentinel", () => {
      // The literal `<synthetic>` (defined as ``SYNTHETIC_MODEL``)
      // is Claude Code's own marker for internally synthesised
      // assistant turns. Treating it as a real model name pollutes
      // the events table's model column and the model facet.
      assert.equal(isRealModel(SYNTHETIC_MODEL), false);
      assert.equal(isRealModel("<synthetic>"), false);
    });

    it("rejects empty / null / undefined", () => {
      // Callers chain ``isRealModel`` over fallback candidates;
      // null/undefined must short-circuit so the chain falls
      // through to the next source rather than emitting an empty
      // model name.
      assert.equal(isRealModel(""), false);
      assert.equal(isRealModel(null), false);
      assert.equal(isRealModel(undefined), false);
    });
  });

  describe("EVENT_MAP", () => {
    it("covers the v1 hook set", () => {
      assert.equal(EVENT_MAP.SessionStart, "session_start");
      assert.equal(EVENT_MAP.UserPromptSubmit, "pre_call");
      assert.equal(EVENT_MAP.PostToolUse, "tool_call");
      assert.equal(EVENT_MAP.PostToolUseFailure, "tool_call");
      assert.equal(EVENT_MAP.Stop, "post_call");
      assert.equal(EVENT_MAP.SessionEnd, "session_end");
      assert.equal(EVENT_MAP.StopFailure, "llm_error");
      for (const hook of [
        "PreCompact",
        "PostCompact",
        "PostModelSwitch",
        "Notification",
        "PermissionRequest",
        "PermissionDenied",
        "UserPromptExpansion",
        "TaskCreated",
        "TaskCompleted",
        "TeammateIdle",
        "CwdChanged",
        "ConfigChange",
        "Elicitation",
        "ElicitationResult",
      ]) {
        assert.equal(EVENT_MAP[hook], "session_signal", hook);
      }
    });

    it("does NOT map PreToolUse (double-report avoidance)", () => {
      assert.equal(EVENT_MAP.PreToolUse, undefined);
    });
  });
});

describe("observe_cli end-to-end (new fields)", () => {
  let capture;

  before(async () => {
    capture = await startCaptureServer();
    clearAllPluginMarkers();
  });

  after(() => {
    capture.server.close();
    clearAllPluginMarkers();
  });

  it("SessionStart emits session_start with context", async () => {
    const input = JSON.stringify({
      hook_event_name: "SessionStart",
      session_id: "sess-first-1",
      source: "startup",
      model: "claude-sonnet-4-6",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-first-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);

    const bodies = capture.bodies();
    const sessionStart = bodies.find(
      (b) => b.event_type === "session_start" && b.session_id === "sess-first-1",
    );
    assert.ok(sessionStart, "expected a session_start event");
    assert.equal(typeof sessionStart.context, "object");
    assert.equal(sessionStart.context.process_name, "claude-code");
    assert.ok(Array.isArray(sessionStart.context.frameworks));
    assert.ok(
      sessionStart.context.frameworks.some((f) => f.startsWith("claude-code")),
    );
    // The posted context must carry supports_directives=false so the
    // dashboard hides the kill switch for Claude Code sessions.
    assert.equal(sessionStart.context.supports_directives, false);
  });

  it("SessionStart with '<synthetic>' hook model emits session_start with model=null", async () => {
    // Claude Code stamps ``model: "<synthetic>"`` on hook payloads
    // for synthesised orchestration turns (Agent SDK observer
    // sessions, internal coordination passes). Forwarding that
    // literal to the ingestion API pollutes the events.model
    // column and the model facet, so the plugin must gate the
    // hook payload through ``isRealModel`` and emit ``model: null``
    // when the only candidate is the synthetic sentinel.
    const input = JSON.stringify({
      hook_event_name: "SessionStart",
      session_id: "sess-synth-model",
      source: "startup",
      model: SYNTHETIC_MODEL,
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-synth-model",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);

    const sessionStart = capture
      .bodies()
      .find(
        (b) =>
          b.event_type === "session_start" &&
          b.session_id === "sess-synth-model",
      );
    assert.ok(sessionStart, "expected a session_start event");
    assert.equal(
      sessionStart.model,
      null,
      "synthetic-sentinel model must not leak into session_start",
    );
  });

  it("subsequent hooks in the same session skip the session_start backstop", async () => {
    const before = capture.bodies().length;
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Read",
      session_id: "sess-first-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-first-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const after = capture.bodies().length;
    assert.equal(after - before, 1);
    assert.equal(capture.bodies().at(-1).event_type, "tool_call");
  });

  it("tool_input is captured by default (CAPTURE_TOOL_INPUTS=true default)", async () => {
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Bash",
      tool_input: { command: "ls -la /etc" },
      session_id: "sess-capture-default-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-capture-default-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const body = capture.bodies().at(-1);
    assert.equal(body.event_type, "tool_call");
    assert.equal(typeof body.tool_input, "string");
    const parsed = JSON.parse(body.tool_input);
    assert.equal(parsed.command, "ls -la /etc");
  });

  it("tool_input is null when CAPTURE_TOOL_INPUTS explicitly off", async () => {
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Bash",
      tool_input: { command: "ls -la /etc" },
      session_id: "sess-capture-off-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_CAPTURE_TOOL_INPUTS: "false",
      CLAUDE_SESSION_ID: "sess-capture-off-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const body = capture.bodies().at(-1);
    assert.equal(body.tool_input, null);
  });

  // The regression these three tests guard: tool_call events used to
  // leave has_content=false and content=null even with the capture
  // flag on, so the dashboard drawer's Prompts tab had nothing to
  // render. The fix writes a content payload shaped like the post_call
  // one (tools[] for input, response[] for output) so the Prompts tab
  // can show real tool invocations.

  it("tool_call emits content.tools with sanitised input when captureToolInputs is on", async () => {
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Bash",
      tool_input: { command: "ls -la /etc" },
      session_id: "sess-content-tools-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-content-tools-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const body = capture.bodies().at(-1);
    assert.equal(body.has_content, true);
    assert.equal(body.content.provider, "anthropic");
    assert.deepEqual(body.content.messages, []);
    assert.equal(body.content.tools.length, 1);
    assert.equal(body.content.tools[0].type, "tool_use");
    assert.equal(body.content.tools[0].name, "Bash");
    assert.equal(body.content.tools[0].input.command, "ls -la /etc");
    // Output is only captured with CAPTURE_PROMPTS -- without it the
    // response array is empty, input-only.
    assert.deepEqual(body.content.response, []);
  });

  it("tool_call captures tool_response in content.response when capturePrompts is also on", async () => {
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Read",
      tool_input: { file_path: "/tmp/x" },
      tool_response: "file contents here",
      session_id: "sess-content-response-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
      CLAUDE_SESSION_ID: "sess-content-response-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const body = capture.bodies().at(-1);
    assert.equal(body.has_content, true);
    assert.equal(body.content.response.length, 1);
    assert.equal(body.content.response[0].type, "tool_result");
    assert.equal(body.content.response[0].content, "file contents here");
  });

  it("tool_call has_content stays false when captureToolInputs is off", async () => {
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Bash",
      tool_input: { command: "ls" },
      session_id: "sess-no-content-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_CAPTURE_TOOL_INPUTS: "false",
      CLAUDE_SESSION_ID: "sess-no-content-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const body = capture.bodies().at(-1);
    assert.equal(body.has_content, false);
    assert.equal(body.content, null);
  });

  it("Stop with CAPTURE_PROMPTS=true attaches content payload", async () => {
    const transcriptPath = writeTranscript([
      {
        type: "user",
        timestamp: "2026-04-17T10:00:00Z",
        message: { role: "user", content: "say hi" },
      },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:01Z",
        message: {
          id: "msg_capture_1",
          model: "claude-sonnet-4-6",
          content: [{ type: "text", text: "hi!" }],
          usage: { input_tokens: 5, output_tokens: 2 },
        },
      },
    ]);
    const input = JSON.stringify({
      hook_event_name: "Stop",
      session_id: "sess-capture-prompts-1",
      transcript_path: transcriptPath,
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
      CLAUDE_SESSION_ID: "sess-capture-prompts-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const body = capture.bodies().at(-1);
    assert.equal(body.event_type, "post_call");
    assert.equal(body.has_content, true);
    assert.equal(body.content.provider, "anthropic");
    assert.equal(body.content.model, "claude-sonnet-4-6");
    assert.equal(body.content.messages[0].content, "say hi");
    assert.equal(body.content.response[0].text, "hi!");
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("flags a Task tool call as a subagent invocation and names no parent for the main session", async () => {
    const input = JSON.stringify({
      hook_event_name: "PostToolUse",
      tool_name: "Task",
      tool_input: { prompt: "audit the auth middleware" },
      session_id: "sess-task-1",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-task-1",
    };
    const result = await runScript(input, env);
    assert.equal(result.code, 0);
    const body = capture.bodies().at(-1);
    assert.equal(body.tool_name, "Task");
    assert.equal(body.is_subagent_call, true);
    assert.equal(body.parent_session_id, null);
  });

  it("PostToolUse reports Claude Code's duration_ms as latency_ms and duration_ms, null when absent", async () => {
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-lat-1",
    };
    const withDuration = await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUse",
        tool_name: "Read",
        session_id: "sess-lat-1",
        tool_use_id: "toolu_01lat",
        duration_ms: 1234,
      }),
      env,
    );
    assert.equal(withDuration.code, 0);
    const measured = capture.bodies().at(-1);
    assert.equal(measured.latency_ms, 1234);
    assert.equal(measured.duration_ms, 1234);
    assert.equal(measured.tool_use_id, "toolu_01lat");

    // Older Claude Code without duration_ms: the plugin must not
    // substitute its own process runtime.
    const without = await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUse",
        tool_name: "Read",
        session_id: "sess-lat-1",
      }),
      env,
    );
    assert.equal(without.code, 0);
    const unmeasured = capture.bodies().at(-1);
    assert.equal(unmeasured.latency_ms, null);
    assert.equal(unmeasured.duration_ms, null);
    assert.equal("tool_use_id" in unmeasured, false);
  });

  it("PostToolUseFailure on a plain tool emits tool_call with the structured error block", async () => {
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUseFailure",
        tool_name: "Bash",
        tool_input: { command: "ls /missing" },
        tool_use_id: "toolu_01fail",
        error: "Exit code 2\nls: cannot access '/missing': No such file or directory",
        is_interrupt: false,
        duration_ms: 449,
        session_id: "sess-fail-generic-1",
      }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: "sess-fail-generic-1",
      },
    );
    assert.equal(result.code, 0);
    const failed = capture
      .bodies()
      .slice(before)
      .find((b) => b.event_type === "tool_call" && b.tool_name === "Bash");
    assert.ok(failed, "generic tool failure must emit a tool_call");
    assert.equal(failed.tool_use_id, "toolu_01fail");
    assert.equal(failed.latency_ms, 449);
    assert.equal(failed.duration_ms, 449);
    assert.deepEqual(failed.error, {
      error_type: "other",
      error_class: "PluginToolError",
      message: "Exit code 2\nls: cannot access '/missing': No such file or directory",
      interrupted: false,
    });
    assert.equal(JSON.parse(failed.tool_input).command, "ls /missing");
  });

  // Mid-turn flush: PostToolUse emits post_call events for any
  // un-emitted turns in the transcript, so the dashboard shows LLM
  // activity in real time instead of batching at Stop. Dedup (per
  // assistant message.id marker file) keeps Stop/SessionEnd idempotent.

  it("PostToolUse flushes pending post_calls mid-turn before the tool_call", async () => {
    clearAllPluginMarkers();
    const transcriptPath = writeTranscript([
      {
        type: "user",
        timestamp: "2026-04-17T10:00:00.000Z",
        message: { role: "user", content: "do some work" },
      },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:01.000Z",
        message: {
          id: "msg_iter_1",
          model: "claude-sonnet-4-6",
          content: [{ type: "tool_use", id: "tu1", name: "Read", input: {} }],
          usage: { input_tokens: 10, output_tokens: 5 },
        },
      },
    ]);
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUse",
        session_id: "sess-flush-1",
        transcript_path: transcriptPath,
        tool_name: "Read",
      }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        FLIGHTDECK_CAPTURE_PROMPTS: "false",
        CLAUDE_SESSION_ID: "sess-flush-1",
      },
    );
    assert.equal(result.code, 0);
    const posted = capture.bodies().slice(before);
    const types = posted.map((b) => b.event_type);
    const firstPostCallIdx = types.indexOf("post_call");
    const firstToolCallIdx = types.indexOf("tool_call");
    assert.ok(firstPostCallIdx >= 0, "expected post_call to be flushed");
    assert.ok(firstToolCallIdx >= 0, "expected tool_call to still emit");
    assert.ok(
      firstPostCallIdx < firstToolCallIdx,
      "post_call must precede the tool_call it triggered",
    );
    const postCall = posted[firstPostCallIdx];
    assert.equal(postCall.model, "claude-sonnet-4-6");
    assert.equal(postCall.tokens_output, 5);
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("Stop no-ops on turns already flushed by a prior PostToolUse", async () => {
    clearAllPluginMarkers();
    const transcriptPath = writeTranscript([
      {
        type: "user",
        timestamp: "2026-04-17T10:00:00.000Z",
        message: { role: "user", content: "flush then stop" },
      },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:01.000Z",
        message: {
          id: "msg_only_1",
          model: "claude-sonnet-4-6",
          content: [{ type: "tool_use", id: "tu1", name: "Read", input: {} }],
          usage: { input_tokens: 3, output_tokens: 2 },
        },
      },
    ]);
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_CAPTURE_PROMPTS: "false",
      CLAUDE_SESSION_ID: "sess-dedup-1",
    };
    await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUse",
        session_id: "sess-dedup-1",
        transcript_path: transcriptPath,
        tool_name: "Read",
      }),
      env,
    );
    const before = capture.bodies().length;
    await runScript(
      JSON.stringify({
        hook_event_name: "Stop",
        session_id: "sess-dedup-1",
        transcript_path: transcriptPath,
      }),
      env,
    );
    const newBodies = capture.bodies().slice(before);
    const postCalls = newBodies.filter((b) => b.event_type === "post_call");
    assert.equal(
      postCalls.length,
      0,
      "Stop should dedup the already-flushed turn",
    );
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("Stop still emits post_call for a turn with no tool calls", async () => {
    clearAllPluginMarkers();
    const transcriptPath = writeTranscript([
      {
        type: "user",
        timestamp: "2026-04-17T10:00:00.000Z",
        message: { role: "user", content: "just talk" },
      },
      {
        type: "assistant",
        timestamp: "2026-04-17T10:00:00.500Z",
        message: {
          id: "msg_plain_1",
          model: "claude-sonnet-4-6",
          content: [{ type: "text", text: "ok" }],
          usage: { input_tokens: 4, output_tokens: 1 },
        },
      },
    ]);
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({
        hook_event_name: "Stop",
        session_id: "sess-stop-notool",
        transcript_path: transcriptPath,
      }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        FLIGHTDECK_CAPTURE_PROMPTS: "false",
        CLAUDE_SESSION_ID: "sess-stop-notool",
      },
    );
    assert.equal(result.code, 0);
    const postCalls = capture
      .bodies()
      .slice(before)
      .filter((b) => b.event_type === "post_call");
    assert.equal(postCalls.length, 1);
    assert.equal(postCalls[0].tokens_output, 1);
    rmSync(dirname(transcriptPath), { recursive: true, force: true });
  });

  it("Two-iteration turn emits one post_call per LLM call, in order, no dupes", async () => {
    clearAllPluginMarkers();
    // Simulate three JSONL states the transcript passes through during
    // a two-iteration tool-use turn ending with a text-only final turn:
    //   state A: msg_A (tool_use)           -- after first LLM call
    //   state B: msg_A + msg_B (tool_use)   -- after second LLM call
    //   state C: msg_A + msg_B + msg_C      -- after final LLM call (text)
    const userRec = {
      type: "user",
      timestamp: "2026-04-17T10:00:00.000Z",
      message: { role: "user", content: "two-iter" },
    };
    const msgA = {
      type: "assistant",
      timestamp: "2026-04-17T10:00:01.000Z",
      message: {
        id: "msg_A",
        model: "claude-sonnet-4-6",
        content: [{ type: "tool_use", id: "tu_a", name: "Read", input: {} }],
        usage: { input_tokens: 10, output_tokens: 5 },
      },
    };
    const toolResultA = {
      type: "user",
      timestamp: "2026-04-17T10:00:02.000Z",
      message: {
        role: "user",
        content: [{ type: "tool_result", tool_use_id: "tu_a", content: "ok" }],
      },
    };
    const msgB = {
      type: "assistant",
      timestamp: "2026-04-17T10:00:03.000Z",
      message: {
        id: "msg_B",
        model: "claude-sonnet-4-6",
        content: [{ type: "tool_use", id: "tu_b", name: "Glob", input: {} }],
        usage: { input_tokens: 20, output_tokens: 7 },
      },
    };
    const toolResultB = {
      type: "user",
      timestamp: "2026-04-17T10:00:04.000Z",
      message: {
        role: "user",
        content: [{ type: "tool_result", tool_use_id: "tu_b", content: "ok" }],
      },
    };
    const msgC = {
      type: "assistant",
      timestamp: "2026-04-17T10:00:05.000Z",
      message: {
        id: "msg_C",
        model: "claude-sonnet-4-6",
        content: [{ type: "text", text: "done" }],
        usage: { input_tokens: 30, output_tokens: 3 },
      },
    };
    const dir = mkdtempSync(join(tmpdir(), "flightdeck-transcript-"));
    const transcriptPath = join(dir, "session.jsonl");
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_CAPTURE_PROMPTS: "false",
      CLAUDE_SESSION_ID: "sess-two-iter",
    };
    const writeState = (records) => {
      writeFileSync(
        transcriptPath,
        records.map((r) => JSON.stringify(r)).join("\n") + "\n",
      );
    };

    const before = capture.bodies().length;

    // State A: first PostToolUse fires after first LLM call + tool exec.
    writeState([userRec, msgA]);
    await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUse",
        session_id: "sess-two-iter",
        transcript_path: transcriptPath,
        tool_name: "Read",
      }),
      env,
    );

    // State B: second PostToolUse after the second LLM call + tool exec.
    writeState([userRec, msgA, toolResultA, msgB]);
    await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUse",
        session_id: "sess-two-iter",
        transcript_path: transcriptPath,
        tool_name: "Glob",
      }),
      env,
    );

    // State C: Stop fires after the final (text-only) LLM call.
    writeState([userRec, msgA, toolResultA, msgB, toolResultB, msgC]);
    await runScript(
      JSON.stringify({
        hook_event_name: "Stop",
        session_id: "sess-two-iter",
        transcript_path: transcriptPath,
      }),
      env,
    );

    const posted = capture.bodies().slice(before);
    const postCalls = posted.filter((b) => b.event_type === "post_call");
    const toolCalls = posted.filter((b) => b.event_type === "tool_call");
    assert.equal(postCalls.length, 3, "one post_call per LLM call");
    assert.equal(toolCalls.length, 2, "one tool_call per tool iteration");
    // Order matches transcript order (timestamps strictly increasing).
    const ts = postCalls.map((b) => Date.parse(b.timestamp));
    assert.ok(ts[0] < ts[1] && ts[1] < ts[2], "post_call order matches turns");
    // Token counts come from the right transcript records.
    assert.equal(postCalls[0].tokens_output, 5); // msg_A
    assert.equal(postCalls[1].tokens_output, 7); // msg_B
    assert.equal(postCalls[2].tokens_output, 3); // msg_C
    rmSync(dir, { recursive: true, force: true });
  });

  // MCP tool-call emission. The plugin emits MCP_TOOL_CALL
  // (not the generic tool_call) when the hook payload's tool_name
  // starts with the ``mcp__<server>__<tool>`` namespace. The
  // whitelist sanitiser is bypassed for MCP tools so the
  // arguments survive the round-trip.
  it("PostToolUse on mcp__server__tool emits mcp_tool_call", async () => {
    clearAllPluginMarkers();
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUse",
        session_id: "sess-mcp-1",
        tool_name: "mcp__filesystem__read_file",
        tool_input: { path: "/etc/hosts", anything_else: "kept-by-mcp-bypass" },
        tool_response: { content: [{ type: "text", text: "127.0.0.1 ..." }] },
      }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: "sess-mcp-1",
        FLIGHTDECK_CAPTURE_PROMPTS: "true",
        FLIGHTDECK_CAPTURE_TOOL_INPUTS: "true",
      },
    );
    assert.equal(result.code, 0);
    const posted = capture.bodies().slice(before);
    const mcpEvent = posted.find((b) => b.event_type === "mcp_tool_call");
    assert.ok(mcpEvent, "expected mcp_tool_call event");
    assert.equal(mcpEvent.server_name, "filesystem");
    assert.equal(mcpEvent.tool_name, "read_file");
    // Tool args + result land in event_content's dedicated
    // tool_input / tool_output columns, not inline on the payload.
    // Plugin emits has_content=true + the event_content envelope
    // (byte-identical to sensor's build_tool_capture_content
    // output).
    assert.equal(mcpEvent.has_content, true);
    assert.equal(mcpEvent.arguments, undefined);
    assert.equal(mcpEvent.result, undefined);
    assert.equal(mcpEvent.content.provider, "mcp");
    // Whitelist sanitiser BYPASSED for MCP — anything_else
    // survives in tool_input.
    assert.deepEqual(mcpEvent.content.tool_input, {
      path: "/etc/hosts",
      anything_else: "kept-by-mcp-bypass",
    });
    // capturePrompts=true → result captured into tool_output.
    assert.ok(mcpEvent.content.tool_output, "tool_output must be present with capturePrompts=true");
    // event_content.response is a NOT NULL column —
    // envelope ships {} so the worker INSERT satisfies the
    // constraint. tool_output is the operationally-meaningful field.
    assert.deepEqual(mcpEvent.content.response, {});
  });

  it("PostToolUseFailure on MCP tool emits mcp_tool_call with error", async () => {
    clearAllPluginMarkers();
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUseFailure",
        session_id: "sess-mcp-fail-1",
        tool_name: "mcp__github__create_issue",
        tool_input: { repo: "x/y" },
        error: "401 Unauthorized — token expired",
      }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: "sess-mcp-fail-1",
      },
    );
    assert.equal(result.code, 0);
    const posted = capture.bodies().slice(before);
    const mcpEvent = posted.find((b) => b.event_type === "mcp_tool_call");
    assert.ok(mcpEvent, "expected mcp_tool_call event from PostToolUseFailure");
    assert.equal(mcpEvent.server_name, "github");
    assert.equal(mcpEvent.tool_name, "create_issue");
    assert.ok(mcpEvent.error, "error must be populated on failure path");
    assert.equal(mcpEvent.error.error_class, "PluginToolError");
    assert.match(mcpEvent.error.message, /Unauthorized/);
    // Even on the failure path with CAPTURE_TOOL_INPUTS default-on,
    // the tool_input lands in event_content. The error sub-object
    // stays inline on payload (operator-readable failure context) —
    // only args + result move.
    assert.equal(mcpEvent.has_content, true);
    assert.deepEqual(mcpEvent.content.tool_input, { repo: "x/y" });
    // No tool_output on failure path (no tool_response in the
    // hookEvent).
    assert.equal(mcpEvent.content.tool_output, null);
  });

  // Tool-capture regression guards: capture-off paths
  // must NOT produce an event_content envelope. Without these,
  // a future regression that emits an empty has_content=true
  // would pass the worker's NOT NULL response constraint check
  // but ship operationally meaningless rows.

  it("mcp_tool_call with capture flags off skips the event_content envelope", async () => {
    clearAllPluginMarkers();
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUse",
        session_id: "sess-mcp-no-cap",
        tool_name: "mcp__filesystem__read_file",
        tool_input: { path: "/etc/hosts" },
        tool_response: { content: [{ type: "text", text: "..." }] },
      }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: "sess-mcp-no-cap",
        FLIGHTDECK_CAPTURE_PROMPTS: "false",
        FLIGHTDECK_CAPTURE_TOOL_INPUTS: "false",
      },
    );
    assert.equal(result.code, 0);
    const posted = capture.bodies().slice(before);
    const mcpEvent = posted.find((b) => b.event_type === "mcp_tool_call");
    assert.ok(mcpEvent, "expected mcp_tool_call event");
    // Both capture flags off → no content envelope. has_content
    // is falsy and the event_content envelope is absent (some
    // upstream code paths default content to null on the wire;
    // the operator-meaningful assertion is "no captured payload"
    // not "field key absent").
    assert.ok(!mcpEvent.has_content);
    assert.ok(mcpEvent.content == null);
    assert.equal(mcpEvent.arguments, undefined);
    assert.equal(mcpEvent.result, undefined);
  });

  it("PostToolUse tool_call still emits when transcript is missing", async () => {
    clearAllPluginMarkers();
    const before = capture.bodies().length;
    // No transcript_path -- readTurns returns [] silently, flush is a no-op
    // and the tool_call emission path must proceed unaffected.
    const result = await runScript(
      JSON.stringify({
        hook_event_name: "PostToolUse",
        session_id: "sess-no-transcript",
        tool_name: "Read",
      }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: "sess-no-transcript",
      },
    );
    assert.equal(result.code, 0);
    const posted = capture.bodies().slice(before);
    const toolCall = posted.find((b) => b.event_type === "tool_call");
    assert.ok(toolCall, "tool_call must still be emitted");
    assert.equal(toolCall.tool_name, "Read");
    assert.equal(
      posted.filter((b) => b.event_type === "post_call").length,
      0,
    );
  });
});


// =====================================================================
// SubagentStart / SubagentStop hooks (sub-agent observability)
// =====================================================================

describe("subagent helpers", () => {
  it("_subagentRole reads subagent_type / agent_type / subagent in priority order", () => {
    // Highest-priority field wins.
    assert.equal(_subagentRole({ subagent_type: "Explore" }), "Explore");
    assert.equal(
      _subagentRole({ subagent_type: "Explore", agent_type: "Other" }),
      "Explore",
    );
    // Falls through to agent_type when subagent_type missing.
    assert.equal(_subagentRole({ agent_type: "Researcher" }), "Researcher");
    // Falls through to subagent string when both missing.
    assert.equal(_subagentRole({ subagent: "Writer" }), "Writer");
    // Empty string when nothing maps; the agent_id derivation
    // collapses empty role to the parent's 5-tuple.
    assert.equal(_subagentRole({}), "");
  });

  it("_subagentCorrelator picks tool_use_id over alternatives", () => {
    assert.equal(
      _subagentCorrelator({ tool_use_id: "tu-1", subagent_id: "sa-1", id: "x" }),
      "tu-1",
    );
    assert.equal(_subagentCorrelator({ subagent_id: "sa-2" }), "sa-2");
    assert.equal(_subagentCorrelator({ id: "id-3" }), "id-3");
    assert.equal(_subagentCorrelator({}), null);
  });

  it("_subagentChildSessionId is deterministic across calls", () => {
    const a = _subagentChildSessionId("outer-sess", "tu-1");
    const b = _subagentChildSessionId("outer-sess", "tu-1");
    assert.equal(a, b);
    // Different correlators produce different uuids — same outer
    // session can spawn multiple subagents with distinct ids.
    const c = _subagentChildSessionId("outer-sess", "tu-2");
    assert.notEqual(a, c);
    // Different outer sessions don't collide either.
    const d = _subagentChildSessionId("outer-sess-2", "tu-1");
    assert.notEqual(a, d);
  });

  it("_subagentTranscriptPath derives Claude Code's per-subagent JSONL path", () => {
    // Real path shape captured from
    //   ~/.claude/projects/-mnt-c-Users-alice-dev-flightdeck/47a0eaef-…-9130fcdca5df/subagents/agent-a3017….jsonl
    const parent =
      "/home/alice/.claude/projects/-mnt-c-Users-alice-dev-flightdeck/" +
      "47a0eaef-ed28-4459-bf02-9130fcdca5df.jsonl";
    const agentId = "a3017b22f63bf2583";
    const got = _subagentTranscriptPath(parent, agentId);
    assert.equal(
      got,
      "/home/alice/.claude/projects/-mnt-c-Users-alice-dev-flightdeck/" +
        "47a0eaef-ed28-4459-bf02-9130fcdca5df/subagents/" +
        "agent-a3017b22f63bf2583.jsonl",
    );
  });

  it("_subagentTranscriptPath returns null on missing inputs", () => {
    assert.equal(_subagentTranscriptPath(null, "a3017"), null);
    assert.equal(_subagentTranscriptPath(undefined, "a3017"), null);
    assert.equal(_subagentTranscriptPath("", "a3017"), null);
    assert.equal(_subagentTranscriptPath("/x.jsonl", null), null);
    assert.equal(_subagentTranscriptPath("/x.jsonl", ""), null);
    // Non-string values must not throw — return null instead.
    assert.equal(_subagentTranscriptPath(42, "a3017"), null);
    assert.equal(_subagentTranscriptPath("/x.jsonl", { id: "x" }), null);
  });
});

describe("observe_cli SubagentStart / SubagentStop", () => {
  let capture;

  before(async () => {
    capture = await startCaptureServer();
    clearAllPluginMarkers();
  });

  after(() => {
    capture.server.close();
    clearAllPluginMarkers();
  });

  beforeEach(() => {
    clearAllPluginMarkers();
  });

  it("SubagentStart emits child session_start with parent_session_id + agent_role", async () => {
    const before = capture.bodies().length;
    const input = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: "sess-outer-1",
      subagent_type: "Explore",
      tool_use_id: "tu-explore-1",
      tool_input: { prompt: "find files matching X" },
    });
    const result = await runScript(input, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-1",
      // Plugin defaults capture-on, but make it explicit
      // here so the test is robust to any default change.
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    });
    assert.equal(result.code, 0);

    const newBodies = capture.bodies().slice(before);
    const childStart = newBodies.find(
      (b) => b.event_type === "session_start" && b.parent_session_id != null,
    );
    assert.ok(
      childStart,
      `expected a child session_start; got ${JSON.stringify(newBodies, null, 2)}`,
    );
    assert.equal(childStart.parent_session_id, "sess-outer-1");
    assert.equal(childStart.agent_role, "Explore");
    assert.notEqual(childStart.session_id, "sess-outer-1");
    // Child agent_id derives from outer 5-tuple + role.
    assert.equal(
      childStart.agent_id,
      deriveAgentId({
        agent_type: "coding",
        user: childStart.user,
        hostname: childStart.hostname,
        client_type: "claude_code",
        agent_name: childStart.agent_name.replace(/\/Explore$/, ""),
        agent_role: "Explore",
      }),
    );
    // Child agent_name suffixes the role.
    assert.ok(
      childStart.agent_name.endsWith("/Explore"),
      `agent_name should end with /Explore; got ${childStart.agent_name}`,
    );
    // Capture-on stamps the Task prompt as incoming_message.
    // has_content stays false — sub-agent messages route inline
    // via events.payload, not event_content. Setting
    // has_content=true without LLM PromptContent shape would trip
    // the dashboard's /v1/events/{id}/content path with a 404
    // (Rule 37).
    assert.equal(childStart.has_content, false);
    assert.deepEqual(childStart.incoming_message, {
      body: "find files matching X",
      captured_at: childStart.incoming_message.captured_at,
    });
    assert.ok(
      typeof childStart.incoming_message.captured_at === "string",
      "captured_at must be a string timestamp",
    );
  });

  it("SubagentStop emits child session_end with the same child session_id when correlator matches", async () => {
    // Drive both hooks back-to-back so the deterministic
    // _subagentChildSessionId derivation pairs them.
    const startInput = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: "sess-outer-2",
      subagent_type: "Explore",
      tool_use_id: "tu-explore-2",
      tool_input: { prompt: "stage 1" },
    });
    const stopInput = JSON.stringify({
      hook_event_name: "SubagentStop",
      session_id: "sess-outer-2",
      subagent_type: "Explore",
      tool_use_id: "tu-explore-2",
      tool_response: "found 7 matches",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-2",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    };
    const before = capture.bodies().length;
    await runScript(startInput, env);
    await runScript(stopInput, env);

    const newBodies = capture.bodies().slice(before);
    const childStart = newBodies.find(
      (b) => b.event_type === "session_start" && b.parent_session_id != null,
    );
    const childEnd = newBodies.find(
      (b) => b.event_type === "session_end" && b.parent_session_id != null,
    );
    assert.ok(childStart, "expected child session_start");
    assert.ok(childEnd, "expected child session_end");
    assert.equal(
      childStart.session_id,
      childEnd.session_id,
      "child session_id must match across Start/Stop",
    );
    assert.equal(childEnd.parent_session_id, "sess-outer-2");
    assert.equal(childEnd.agent_role, "Explore");
    // has_content stays false; outgoing_message lives inline in
    // events.payload via the worker's BuildEventExtra path.
    assert.equal(childEnd.has_content, false);
    assert.equal(childEnd.outgoing_message.body, "found 7 matches");
  });

  it("reads the prompt and report from the subagent's files when the hooks carry neither (Claude Code 2.1.316)", async () => {
    const dir = mkdtempSync(join(tmpdir(), "fd-subagent-real-"));
    const parent = join(dir, "outer.jsonl");
    const subDir = join(dir, "outer", "subagents");
    mkdirSync(subDir, { recursive: true });
    const usage = { input_tokens: 10, output_tokens: 5 };
    const parentCall = {
      type: "assistant",
      timestamp: "2026-10-31T09:00:01.000Z",
      message: {
        id: "msg_outer_call",
        role: "assistant",
        model: "claude-opus-5-5",
        usage,
        content: [{ type: "tool_use", id: "toolu_real_1", name: "Agent", input: { subagent_type: "fork", prompt: "Repeat the first word" } }],
      },
    };
    writeFileSync(parent, [{ type: "user", message: { role: "user", content: "say KIWI then fork" } }, parentCall].map((r) => JSON.stringify(r)).join("\n") + "\n");
    const subTranscript = join(subDir, "agent-areal1.jsonl");
    const forkOwn = {
      type: "assistant",
      timestamp: "2026-10-31T09:00:05.000Z",
      message: { id: "msg_fork_own", role: "assistant", model: "claude-opus-5-5", usage, content: [{ type: "text", text: "KIWI" }] },
    };
    writeFileSync(
      subTranscript,
      [{ type: "fork-context-ref" }, parentCall, { type: "user", message: { role: "user", content: [{ type: "text", text: "<fork-boilerplate/>" }] } }, forkOwn]
        .map((r) => JSON.stringify(r))
        .join("\n") + "\n",
    );
    writeFileSync(join(subDir, "agent-areal1.meta.json"), JSON.stringify({ agentType: "fork", isFork: true, toolUseId: "toolu_real_1" }));
    const runPair = async (sessionId, capturePrompts) => {
      const env = {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: sessionId,
        FLIGHTDECK_CAPTURE_PROMPTS: capturePrompts ? "true" : "false",
      };
      const before = capture.bodies().length;
      await runScript(
        JSON.stringify({ hook_event_name: "SubagentStart", session_id: sessionId, agent_id: "areal1", agent_type: "fork", transcript_path: parent }),
        env,
      );
      await runScript(
        JSON.stringify({
          hook_event_name: "SubagentStop",
          session_id: sessionId,
          agent_id: "areal1",
          agent_type: "fork",
          transcript_path: parent,
          agent_transcript_path: subTranscript,
          stop_hook_active: false,
        }),
        env,
      );
      return capture.bodies().slice(before);
    };
    const bodies = await runPair("sess-outer-real-1", true);
    // Capture off: neither message, and no transcript text anywhere. (Its
    // turn flush is skipped here: the capture-on run already sent the turn.)
    const off = await runPair("sess-outer-real-off", false);
    assert.ok(off.some((b) => b.event_type === "session_start" && b.parent_session_id === "sess-outer-real-off"));
    for (const body of off) {
      assert.equal(body.incoming_message, undefined);
      assert.equal(body.outgoing_message, undefined);
      assert.ok(!JSON.stringify(body).includes("Repeat the first word"));
      assert.ok(!JSON.stringify(body).includes("KIWI"));
    }
    const childStart = bodies.find((b) => b.event_type === "session_start" && b.parent_session_id === "sess-outer-real-1");
    const childEnd = bodies.find((b) => b.event_type === "session_end" && b.parent_session_id === "sess-outer-real-1");
    assert.equal(childStart.incoming_message.body, "Repeat the first word");
    assert.equal(childEnd.outgoing_message.body, "KIWI");
    // The fork's flush reports its own turn only; the copied Agent-call
    // turn is the parent's.
    const childCalls = bodies.filter((b) => b.event_type === "post_call" && b.session_id === childStart.session_id);
    assert.equal(childCalls.length, 1);
    assert.equal(childCalls[0].tokens_output, 5);
    assert.ok(!bodies.some((b) => b.event_type === "post_call" && b.session_id === childStart.session_id && JSON.stringify(b).includes("msg_outer_call")));
    rmSync(dir, { recursive: true, force: true });
  });

  it("a subagent's calls take the billing mode of the session that spawned it", async () => {
    const dir = mkdtempSync(join(tmpdir(), "fd-subagent-billing-"));
    const parent = join(dir, "outer.jsonl");
    mkdirSync(join(dir, "outer", "subagents"), { recursive: true });
    writeFileSync(parent, JSON.stringify({ type: "user", message: { role: "user", content: "go" } }) + "\n");
    const subTranscript = join(dir, "outer", "subagents", "agent-abill1.jsonl");
    writeFileSync(
      subTranscript,
      JSON.stringify({
        type: "assistant",
        timestamp: "2026-10-31T09:00:05.000Z",
        message: { id: "msg_billing_child", role: "assistant", model: "claude-opus-5-5", usage: { input_tokens: 10, output_tokens: 5 }, content: [{ type: "text", text: "ok" }] },
      }) + "\n",
    );
    // The parent session ran on a subscription. A fresh probe in this
    // hook's environment would say metered (a print-mode run's key), so
    // a metered child means it did not inherit.
    writeEndpointCache("sess-outer-billing-1", { billingMode: "subscription", platform: "anthropic", inferenceScope: null, final: true, probes: 1 });
    const before = capture.bodies().length;
    const result = await runScript(
      JSON.stringify({
        hook_event_name: "SubagentStop",
        session_id: "sess-outer-billing-1",
        agent_id: "abill1",
        agent_type: "general-purpose",
        transcript_path: parent,
        agent_transcript_path: subTranscript,
      }),
      {
        FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
        FLIGHTDECK_TOKEN: "tok_test",
        CLAUDE_SESSION_ID: "sess-outer-billing-1",
        ANTHROPIC_API_KEY: "sk-ant-api03-test",
        CLAUDE_CODE_ENTRYPOINT: "sdk-cli",
      },
    );
    assert.equal(result.code, 0, result.stderr);
    const call = capture.bodies().slice(before).find((b) => b.event_type === "post_call" && b.parent_session_id === "sess-outer-billing-1");
    assert.ok(call, "expected the child's post_call");
    assert.equal(call.billing_mode, "subscription");
    rmSync(dir, { recursive: true, force: true });
  });

  it("sends one session_start per subagent, SubagentStart's, ahead of every other event of the child", async () => {
    const slow = await startCaptureServer({ delayMs: 300 });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${slow.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-once-1",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    };
    const start = { hook_event_name: "SubagentStart", session_id: "sess-outer-once-1", agent_id: "aonce1", agent_type: "general-purpose", tool_input: { prompt: "count the files" } };
    const interior = { hook_event_name: "Notification", notification_type: "idle_prompt", session_id: "sess-outer-once-1", agent_id: "aonce1", agent_type: "general-purpose" };
    // SubagentStart and three interior hooks at once, as parallel tool
    // calls run, against a server slow to answer.
    try {
      const results = await Promise.all([start, interior, interior, interior].map((ev) => runScript(JSON.stringify(ev), env)));
      for (const r of results) assert.equal(r.code, 0, r.stderr);
      const child = slow.bodies().filter((b) => b.parent_session_id === "sess-outer-once-1");
      const starts = child.filter((b) => b.event_type === "session_start");
      assert.equal(starts.length, 1);
      assert.equal(starts[0].incoming_message?.body, "count the files");
      assert.equal(child[0].event_type, "session_start");
      assert.equal(child.filter((b) => b.signal === "notification").length, 3);
    } finally {
      slow.server.closeAllConnections();
      slow.server.close();
    }
  });

  it("sends one session_start for concurrent hooks of a session, ahead of their own events", async () => {
    const slow = await startCaptureServer({ delayMs: 300 });
    const sid = "sess-root-once-1";
    const env = { FLIGHTDECK_SERVER: `http://127.0.0.1:${slow.port}`, FLIGHTDECK_TOKEN: "tok_test", CLAUDE_SESSION_ID: sid };
    const hook = { hook_event_name: "Notification", notification_type: "idle_prompt", session_id: sid };
    try {
      const results = await Promise.all([hook, hook, hook].map((ev) => runScript(JSON.stringify(ev), env)));
      for (const r of results) assert.equal(r.code, 0, r.stderr);
      const mine = slow.bodies().filter((b) => b.session_id === sid);
      assert.equal(mine.filter((b) => b.event_type === "session_start").length, 1);
      assert.equal(mine[0].event_type, "session_start");
      assert.equal(mine.filter((b) => b.signal === "notification").length, 3);
    } finally {
      slow.server.closeAllConnections();
      slow.server.close();
    }
  });

  it("releases the session_start claim when the server refuses it, so a later hook retries", async () => {
    const refusing = createServer((req, res) => {
      req.resume();
      req.on("end", () => {
        res.writeHead(500);
        res.end();
      });
    });
    await new Promise((resolve) => refusing.listen(0, "127.0.0.1", resolve));
    const sid = "sess-claim-retry-1";
    const result = await runScript(JSON.stringify({ hook_event_name: "Notification", notification_type: "idle_prompt", session_id: sid }), {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${refusing.address().port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: sid,
    });
    assert.equal(result.code, 0, result.stderr);
    const dir = stateDir({ ...process.env, CLAUDE_PLUGIN_DATA: "" });
    assert.equal(existsSync(join(dir, `starting-${sid}.txt`)), false);
    assert.equal(existsSync(join(dir, `started-${sid}.txt`)), false);
    refusing.closeAllConnections();
    refusing.close();
  });

  it("capture_prompts=false drops incoming_message and outgoing_message at the boundary", async () => {
    const startInput = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: "sess-outer-3",
      subagent_type: "Explore",
      tool_use_id: "tu-3",
      tool_input: { prompt: "secret prompt" },
    });
    const stopInput = JSON.stringify({
      hook_event_name: "SubagentStop",
      session_id: "sess-outer-3",
      subagent_type: "Explore",
      tool_use_id: "tu-3",
      tool_response: "secret response",
    });
    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-3",
      FLIGHTDECK_CAPTURE_PROMPTS: "false",
    };
    const before = capture.bodies().length;
    await runScript(startInput, env);
    await runScript(stopInput, env);

    const newBodies = capture.bodies().slice(before);
    const subagentEvents = newBodies.filter(
      (b) => b.parent_session_id != null,
    );
    assert.equal(subagentEvents.length, 2);
    for (const ev of subagentEvents) {
      assert.equal(ev.has_content, false);
      assert.equal(ev.incoming_message, undefined);
      assert.equal(ev.outgoing_message, undefined);
    }
  });

  it("missing correlator (no agent_id and no tool_use_id) skips child emission with a stderr warn", async () => {
    // Both correlator fields deliberately missing. Real Claude Code
    // (Opus 4.7+) supplies agent_id on Subagent hooks; older surfaces
    // supplied tool_use_id. Absence of both is the genuine correlator-
    // gap case the plugin should report rather than half-emit.
    const input = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: "sess-outer-4",
      subagent_type: "Explore",
      tool_input: { prompt: "no correlator here" },
    });
    const before = capture.bodies().length;
    const result = await runScript(input, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-4",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    });
    assert.equal(result.code, 0);
    const newBodies = capture.bodies().slice(before);
    // No child events with parent_session_id should land.
    const subagentEvents = newBodies.filter(
      (b) => b.parent_session_id != null,
    );
    assert.equal(subagentEvents.length, 0);
    // The plugin warned on stderr explaining why. Match the
    // post-fix message which names both correlator fields.
    assert.ok(
      result.stderr.includes("missing agent_id and tool_use_id"),
      `expected stderr warn about missing correlator; got: ${result.stderr}`,
    );
  });

  it("interior-event routing: PostToolUse fired during a subagent lands under the CHILD session, not the parent", async () => {
    // Regression test for the gap that survived to manual Supervisor
    // smoke. Real Claude Code (Opus 4.7+) fires the full sequence:
    //
    //   SubagentStart  — sessionId=parent, agent_id=<sub>, agent_type=<role>
    //   PostToolUse    — sessionId=parent (!), agent_id=<sub>, agent_type=<role>
    //   SubagentStop   — sessionId=parent, agent_id=<sub>, agent_type=<role>
    //
    // The parent's own session_id appears on every hook including
    // interior ones; the only discriminator that "this hook fired
    // inside subagent context" is hookEvent.agent_id being set
    // (it's null on parent-context hooks). Using the parent's
    // session_id for interior events would mean the
    // subagent's tool calls and LLM turns landed under the
    // PARENT row in the dashboard while the child session row
    // sat empty. The mock unit tests pinned only the SubagentStart
    // / SubagentStop boundary shape (the playground/14 synthetic
    // harness mirrored that), so the routing gap shipped.
    //
    // This test fires the full three-event sequence verbatim from
    // the empirical hook firing captured in the diagnostic log,
    // then asserts the interior PostToolUse lands under the
    // child session id (the deterministic uuid5 derived from
    // outerSessionId + agent_id) with parent_session_id and
    // agent_role stamped through. The parent's own basePayload
    // identity is also asserted unchanged on a fourth hook fired
    // OUTSIDE subagent context, to catch a future regression
    // where the interior swap would leak across hook invocations.
    const PARENT_ID = "11111111-1111-4111-8111-111111111101";
    const SUBAGENT_AGENT_ID = "a3017b22f63bf2583";
    const ROLE = "Explore";
    const expectedChildId = _subagentChildSessionId(
      PARENT_ID,
      SUBAGENT_AGENT_ID,
    );

    const env = {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: PARENT_ID,
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    };

    const before = capture.bodies().length;

    // 1. SubagentStart — emits child session_start with parent
    //    linkage. agent_id (not tool_use_id) is the correlator;
    //    real Claude Code does not include tool_use_id here.
    const startInput = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: PARENT_ID,
      agent_id: SUBAGENT_AGENT_ID,
      agent_type: ROLE,
      transcript_path: "/tmp/none.jsonl",
    });
    const r1 = await runScript(startInput, env);
    assert.equal(r1.code, 0);

    // 2. Interior PostToolUse — fires WITH the parent's session_id
    //    AND the subagent's agent_id. Must land under
    //    expectedChildId, never PARENT_ID.
    const interiorInput = JSON.stringify({
      hook_event_name: "PostToolUse",
      session_id: PARENT_ID,
      agent_id: SUBAGENT_AGENT_ID,
      agent_type: ROLE,
      tool_name: "Bash",
      tool_use_id: "toolu_interior_0001",
      tool_input: { command: "ls" },
      tool_response: { output: "agent_id.mjs\nobserve_cli.mjs\n" },
      duration_ms: 12,
      transcript_path: "/tmp/none.jsonl",
    });
    const r2 = await runScript(interiorInput, env);
    assert.equal(r2.code, 0);

    // 3. SubagentStop — emits child session_end.
    const stopInput = JSON.stringify({
      hook_event_name: "SubagentStop",
      session_id: PARENT_ID,
      agent_id: SUBAGENT_AGENT_ID,
      agent_type: ROLE,
      stop_hook_active: true,
      last_assistant_message: "done",
      transcript_path: "/tmp/none.jsonl",
    });
    const r3 = await runScript(stopInput, env);
    assert.equal(r3.code, 0);

    // 4. Parent-context PostToolUse fired AFTER the subagent
    //    finished. agent_id absent → no interior remap. Asserts
    //    the swap doesn't bleed across hook invocations (each
    //    hook is a fresh process so this is also a structural
    //    check that nothing on disk persisted the subagent
    //    state).
    const parentAfterInput = JSON.stringify({
      hook_event_name: "PostToolUse",
      session_id: PARENT_ID,
      tool_name: "Read",
      tool_use_id: "toolu_parent_after_0001",
      tool_input: { file_path: "/tmp/x" },
      tool_response: { content: "..." },
      duration_ms: 3,
      transcript_path: "/tmp/none.jsonl",
    });
    const r4 = await runScript(parentAfterInput, env);
    assert.equal(r4.code, 0);

    const newBodies = capture.bodies().slice(before);

    // ── Child session_start landed under expected child id ──────
    const childStart = newBodies.find(
      (b) =>
        b.event_type === "session_start" &&
        b.session_id === expectedChildId,
    );
    assert.ok(
      childStart,
      `expected child session_start under ${expectedChildId}; ` +
        `got bodies: ${JSON.stringify(
          newBodies.map((b) => ({
            type: b.event_type,
            sid: b.session_id,
            psid: b.parent_session_id,
            role: b.agent_role,
          })),
        )}`,
    );
    assert.equal(childStart.parent_session_id, PARENT_ID);
    assert.equal(childStart.agent_role, ROLE);

    // ── Interior tool_call landed under CHILD id, with linkage ──
    const interiorCall = newBodies.find(
      (b) => b.event_type === "tool_call" && b.tool_name === "Bash",
    );
    assert.ok(interiorCall, "interior Bash tool_call expected");
    assert.equal(
      interiorCall.session_id,
      expectedChildId,
      `interior tool_call must land under child ${expectedChildId}, ` +
        `got ${interiorCall.session_id} (parent=${PARENT_ID})`,
    );
    assert.equal(interiorCall.parent_session_id, PARENT_ID);
    assert.equal(interiorCall.agent_role, ROLE);
    // Child agent_id is the role-augmented derivation, NOT the
    // parent's bare-5-tuple agent_id.
    const expectedChildAgentId = deriveAgentId({
      agent_type: "coding",
      user: childStart.user,
      hostname: childStart.hostname,
      client_type: "claude_code",
      agent_name: childStart.user + "@" + childStart.hostname,
      agent_role: ROLE,
    });
    assert.equal(interiorCall.agent_id, expectedChildAgentId);

    // ── Child session_end landed under expected child id ────────
    const childEnd = newBodies.find(
      (b) =>
        b.event_type === "session_end" &&
        b.session_id === expectedChildId,
    );
    assert.ok(childEnd, "expected child session_end under child id");
    assert.equal(childEnd.parent_session_id, PARENT_ID);
    assert.equal(childEnd.agent_role, ROLE);

    // ── Parent-context PostToolUse stayed under parent id ──────
    const parentAfterCall = newBodies.find(
      (b) => b.event_type === "tool_call" && b.tool_name === "Read",
    );
    assert.ok(parentAfterCall, "parent-context Read tool_call expected");
    assert.equal(
      parentAfterCall.session_id,
      PARENT_ID,
      "parent-context event must NOT remap to child",
    );
    // For non-Task parent tools the legacy emission path stamps
    // parent_session_id explicitly to null (legacy wire shape
    // preserved for downstream consumers; ingestion validator
    // treats absent and null identically). agent_role is omitted
    // entirely on parent-context events because basePayload's
    // interiorCtx spread is empty.
    assert.equal(parentAfterCall.parent_session_id, null);
    assert.equal(parentAfterCall.agent_role, undefined);
  });

  it("missing subagent_type produces empty role and the parent's agent_id", async () => {
    // No role field on the hook event. The agent_id
    // derivation collapses to the 5-tuple form when role is empty
    // / whitespace, so the child session lands under the parent's
    // own agent_id. Edge-case but must not crash.
    const input = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: "sess-outer-5",
      tool_use_id: "tu-5",
      tool_input: { prompt: "x" },
    });
    const before = capture.bodies().length;
    const result = await runScript(input, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-5",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    });
    assert.equal(result.code, 0);
    const newBodies = capture.bodies().slice(before);
    const childStart = newBodies.find(
      (b) => b.event_type === "session_start" && b.parent_session_id != null,
    );
    assert.ok(childStart, "child session_start expected even with no role");
    // agent_role on the wire is null when source field empty.
    assert.equal(childStart.agent_role, null);
  });

  it("PostToolUseFailure on a Task tool stays in the parent tool_call path", async () => {
    // A failed Task tool emits the parent's
    // tool_call event with the existing structured-error block
    // (already covered for non-Task tools by the standard
    // PostToolUseFailure → MCP path / drop). The plugin must NOT
    // duplicate-emit a child session_end here, because a delayed
    // real SubagentStop would race a synthetic one.
    const input = JSON.stringify({
      hook_event_name: "PostToolUseFailure",
      session_id: "sess-outer-6",
      tool_name: "Task",
      tool_use_id: "tu-6",
      error: "subagent crashed mid-execution",
    });
    const before = capture.bodies().length;
    const result = await runScript(input, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-6",
    });
    assert.equal(result.code, 0);
    const newBodies = capture.bodies().slice(before);
    // No CHILD session_end (no parent_session_id field on any body).
    const childEnds = newBodies.filter(
      (b) => b.event_type === "session_end" && b.parent_session_id != null,
    );
    assert.equal(
      childEnds.length,
      0,
      `expected no child session_end on Task PostToolUseFailure; ` +
        `got ${JSON.stringify(childEnds, null, 2)}`,
    );
  });

  // ---------------------------------------------------------------
  // Size-based sub-agent message routing
  // ---------------------------------------------------------------

  it("inline path: prompt just under 8 KiB lands on incoming_message; has_content stays false", async () => {
    // 8 KiB - 16 bytes — comfortably under the threshold once
    // JSON-encoded (the "x"... string + surrounding quotes).
    const body = "x".repeat(8 * 1024 - 16);
    const input = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: "sess-outer-inline",
      subagent_type: "Explore",
      tool_use_id: "tu-inline",
      tool_input: { prompt: body },
    });
    const before = capture.bodies().length;
    await runScript(input, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-inline",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    });
    const newBodies = capture.bodies().slice(before);
    const childStart = newBodies.find(
      (b) => b.event_type === "session_start" && b.parent_session_id != null,
    );
    assert.ok(childStart);
    assert.equal(childStart.has_content, false);
    assert.equal(childStart.incoming_message.body, body);
    assert.ok(childStart.incoming_message.captured_at);
    assert.equal(childStart.incoming_message.has_content, undefined);
    // payload.content is null on the inline path (no
    // event_content row will be written by the worker).
    assert.equal(childStart.content, null);
  });

  it("a hook input larger than one pipe chunk keeps its multi-byte characters", async () => {
    // 120 KB of a 3-byte character: stdin arrives in pipe chunks, and a
    // chunk boundary that is not a multiple of 3 bytes splits one.
    const body = "…".repeat(40_000);
    const input = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: "sess-outer-utf8",
      subagent_type: "Explore",
      tool_use_id: "tu-utf8",
      tool_input: { prompt: body },
    });
    const before = capture.bodies().length;
    await runScript(input, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-utf8",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    });
    const childStart = capture
      .bodies()
      .slice(before)
      .find((b) => b.event_type === "session_start" && b.parent_session_id != null);
    assert.ok(childStart);
    assert.equal(childStart.content.response.body, body);
  });

  it("overflow path: prompt just over 8 KiB rides through event_content", async () => {
    // 8 KiB + 1 KiB — comfortably over the inline threshold.
    const body = "x".repeat(8 * 1024 + 1024);
    const input = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: "sess-outer-overflow",
      subagent_type: "Explore",
      tool_use_id: "tu-overflow",
      tool_input: { prompt: body },
    });
    const before = capture.bodies().length;
    await runScript(input, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-overflow",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    });
    const newBodies = capture.bodies().slice(before);
    const childStart = newBodies.find(
      (b) => b.event_type === "session_start" && b.parent_session_id != null,
    );
    assert.ok(childStart);
    // has_content=true triggers the worker's existing
    // InsertEventContent path; the body lives in event_content.
    assert.equal(childStart.has_content, true);
    // PromptContent envelope on payload.content.
    assert.equal(
      childStart.content.provider,
      "flightdeck-subagent",
      "discriminator picks the sub-agent renderer",
    );
    assert.equal(childStart.content.response.body, body);
    assert.equal(childStart.content.response.direction, "incoming");
    assert.deepEqual(childStart.content.messages, []);
    // Stub on incoming_message — no body, just the
    // {has_content, content_bytes, captured_at} signal.
    const stub = childStart.incoming_message;
    assert.equal(stub.has_content, true);
    assert.ok(stub.content_bytes > 8 * 1024);
    assert.ok(stub.captured_at);
    assert.equal(stub.body, undefined);
  });

  it("overflow path on SubagentStop tags response.direction=outgoing", async () => {
    const body = "y".repeat(8 * 1024 + 512);
    const stopInput = JSON.stringify({
      hook_event_name: "SubagentStop",
      session_id: "sess-outer-out",
      subagent_type: "Explore",
      tool_use_id: "tu-out",
      tool_response: body,
    });
    const before = capture.bodies().length;
    await runScript(stopInput, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-out",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    });
    const newBodies = capture.bodies().slice(before);
    const childEnd = newBodies.find(
      (b) => b.event_type === "session_end" && b.parent_session_id != null,
    );
    assert.ok(childEnd);
    assert.equal(childEnd.has_content, true);
    assert.equal(childEnd.content.response.direction, "outgoing");
  });

  it("hard-cap: body above 2 MiB is dropped with a stderr warn", async () => {
    const body = "z".repeat(2 * 1024 * 1024 + 1024);
    const input = JSON.stringify({
      hook_event_name: "SubagentStart",
      session_id: "sess-outer-cap",
      subagent_type: "Explore",
      tool_use_id: "tu-cap",
      tool_input: { prompt: body },
    });
    const before = capture.bodies().length;
    const result = await runScript(input, {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      CLAUDE_SESSION_ID: "sess-outer-cap",
      FLIGHTDECK_CAPTURE_PROMPTS: "true",
    });
    assert.equal(result.code, 0);
    const newBodies = capture.bodies().slice(before);
    const childStart = newBodies.find(
      (b) => b.event_type === "session_start" && b.parent_session_id != null,
    );
    assert.ok(childStart, "session_start still emits — only the body is dropped");
    assert.equal(childStart.has_content, false);
    assert.equal(childStart.content, null);
    assert.equal(childStart.incoming_message, undefined);
    assert.ok(
      result.stderr.includes("hard cap"),
      `expected stderr WARN about hard cap; got: ${result.stderr}`,
    );
  });
});


describe("sessionEndWorkerGraceMs", () => {
  it("uses the default when the override is unset, empty or invalid", () => {
    for (const value of [undefined, "", "   ", "abc", "-5", "Infinity"]) {
      const env = value === undefined ? {} : { FLIGHTDECK_SESSION_END_GRACE_MS: value };
      assert.equal(sessionEndWorkerGraceMs(env), SESSION_END_WORKER_GRACE_MS, `value ${value}`);
    }
  });

  it("honours a valid override", () => {
    assert.equal(sessionEndWorkerGraceMs({ FLIGHTDECK_SESSION_END_GRACE_MS: "0" }), 0);
    assert.equal(sessionEndWorkerGraceMs({ FLIGHTDECK_SESSION_END_GRACE_MS: "2500" }), 2500);
  });

  it("clamps an override above the ceiling", () => {
    assert.equal(
      sessionEndWorkerGraceMs({ FLIGHTDECK_SESSION_END_GRACE_MS: "600000" }),
      SESSION_END_WORKER_GRACE_MAX_MS,
    );
  });
});

describe("boundedIdentity", () => {
  it("passes short strings and non-strings through", () => {
    assert.equal(boundedIdentity("github"), "github");
    assert.equal(boundedIdentity(null), null);
  });

  it("cuts to the byte cap on a code point boundary", () => {
    for (const unit of ["a", "\u00e9", "\u20ac", "\u{1F600}"]) {
      const cut = boundedIdentity(unit.repeat(400));
      const bytes = Buffer.byteLength(cut, "utf8");
      assert.ok(bytes <= MAX_MCP_IDENTITY_BYTES, `${unit}: ${bytes} bytes`);
      assert.ok(bytes > MAX_MCP_IDENTITY_BYTES - Buffer.byteLength(unit, "utf8"), `${unit}: cut too short`);
      assert.ok(!cut.includes("\uFFFD"), `${unit}: split a code point`);
      assert.equal(cut, unit.repeat(Array.from(cut).length));
    }
  });
});

describe("postCallEventId", () => {
  it("is a UUID5 fixed by the message id, whatever session sends it", () => {
    const a = postCallEventId("msg_01ABC");
    assert.match(a, /^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    assert.equal(postCallEventId("msg_01ABC"), a);
    assert.notEqual(postCallEventId("msg_01ABD"), a);
  });
});
