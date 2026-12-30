// What a hook killed between two steps leaves in the state directory. Claude
// Code kills the pending async hooks of a print-mode or SDK run at its end,
// and a machine can go down at any moment. A session's marker and a model
// call's claim are each there only with their content, so the hooks after a
// killed one still report the session, and the call, once. The real hooks
// run here against a capture server. (The end of a stopped subagent is in
// subagent_resume.test.mjs, a directive in control.test.mjs.)

import "./clean_env.mjs";
import { after, before, describe, it } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { appendFileSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, utimesSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { promisify } from "node:util";

import { postCallEventId } from "../hooks/scripts/claude_code/post_call.mjs";
import { markerKeyFor } from "../hooks/scripts/core/state.mjs";
import { assertIngestionContract, hookEnv, killedOnceMade, privateTmp, runScript, signalledAt, startFaultyServer } from "./contract_harness.mjs";

const STATE_MODULE = new URL("../hooks/scripts/core/state.mjs", import.meta.url).href;
const SESSION_MARKER = /session-\w+\.txt$/;
const CLAIM = /emitted-\w+\.txt$/;

let capture;
before(async () => {
  capture = await startFaultyServer();
});
after(() => {
  capture.server.closeAllConnections();
  capture.server.close();
});

/** A Claude Code session on a machine of its own, whose hooks report to the capture server. */
function conversation() {
  const dir = mkdtempSync(join(privateTmp, "killed-"));
  const native = randomUUID();
  const transcript = join(dir, `${native}.jsonl`);
  const env = hookEnv(
    {},
    {
      FLIGHTDECK_SERVER: `http://127.0.0.1:${capture.port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_BILLING_MODE: "subscription",
      // The SessionEnd hook waits for its worker.
      FLIGHTDECK_SESSION_END_GRACE_MS: "10000",
      CLAUDE_PLUGIN_DATA: join(dir, "plugin-data"),
      TMPDIR: dir,
    },
  );
  const state = join(dir, "plugin-data", "state");
  mkdirSync(state, { recursive: true });
  const hook = (name, extra = {}, hookEnvironment = env) =>
    runScript(JSON.stringify({ hook_event_name: name, session_id: native, transcript_path: transcript, cwd: dir, ...extra }), hookEnvironment);
  /** Run a hook that is killed on its way. */
  const killed = async (hookEnvironment, name, extra) => {
    const { code } = await hook(name, extra, hookEnvironment);
    assert.notEqual(code, 0, "the hook was killed");
  };
  const accepted = () => capture.accepted().filter((b) => b.context?.claude_code_session_id === native);
  /** Write a model call to the transcript; returns its event's id. */
  const call = () => {
    const id = `msg_${randomUUID().replace(/-/g, "")}`;
    const message = { id, model: "claude-opus-5-5", role: "assistant", content: [], usage: { input_tokens: 10, output_tokens: 5 } };
    appendFileSync(transcript, `${JSON.stringify({ type: "assistant", timestamp: new Date().toISOString(), message })}\n`);
    return postCallEventId(id);
  };
  return { env, state, marker: join(state, `session-${markerKeyFor(native)}.txt`), hook, killed, accepted, call };
}

/** The NODE_OPTIONS under which node:fs's ``fn`` fails with ``code``, for the calls of which ``when`` (an expression of ``args``) holds. */
function failing(fn, code, when = "true") {
  const preload = `
    import fs from "node:fs";
    import { syncBuiltinESMExports } from "node:module";
    const real = fs.${fn};
    fs.${fn} = (...args) => {
      if (${when}) throw Object.assign(new Error("${code}, ${fn}"), { code: "${code}" });
      return real(...args);
    };
    syncBuiltinESMExports();`;
  return `--import=data:text/javascript,${encodeURIComponent(preload)}`;
}

/** The id every one of ``bodies`` was reported under. */
function onlySession(bodies) {
  for (const body of bodies) assertIngestionContract(body);
  const ids = [...new Set(bodies.map((b) => b.session_id))];
  assert.equal(ids.length, 1, `one session: ${ids}`);
  return ids[0];
}
const typesOf = (bodies) => bodies.map((b) => b.event_type);

describe("the marker that holds a session's id", () => {
  it("is whole when the hook that makes it is killed at once: the later hooks report the session", async () => {
    const c = conversation();
    await c.killed(killedOnceMade(c.env, SESSION_MARKER), "SessionStart", { source: "startup" });
    const call = c.call();
    await c.hook("Notification", { notification_type: "idle_prompt" });
    await c.hook("Stop");
    await c.hook("SessionEnd", { reason: "other" });
    const sid = onlySession(c.accepted());
    assert.deepEqual(typesOf(c.accepted()), ["session_start", "session_signal", "post_call", "session_end"]);
    assert.equal(c.accepted()[2].id, call);
    assert.ok(existsSync(join(c.state, `minted-${sid}.txt`)), "the session the killed SessionStart minted");
  });

  it("left empty by an earlier release's killed hook, is replaced once by the hooks that meet it together", async () => {
    const c = conversation();
    writeFileSync(c.marker, "");
    await Promise.all(["a", "b", "c", "d"].map((id) => c.hook("PermissionRequest", { tool_name: "Bash", tool_input: { command: id } })));
    assert.equal(typesOf(c.accepted()).filter((type) => type === "session_signal").length, 4);
    assert.equal(readFileSync(c.marker, "utf8"), onlySession(c.accepted()));
    await c.hook("SessionEnd", { reason: "other" });
    onlySession(c.accepted());
    assert.equal(c.accepted().at(-1).event_type, "session_end");
  });

  // Where a hard link cannot be made (FAT, some network and shared
  // folders), the marker is made under a lock.
  for (const [where, extra] of [
    ["", {}],
    [", on a file system without hard links too", { NODE_OPTIONS: failing("linkSync", "EPERM") }],
  ]) {
    it(`names one session to two hooks that make it at the same moment${where}`, async () => {
      const { env, state } = conversation();
      // A hundred markers, each made by both processes at one agreed time.
      const script = `
        import { readOrCreateSessionMarker } from ${JSON.stringify(STATE_MODULE)};
        const start = ${Date.now() + 1000};
        while (Date.now() < start);
        const base = performance.now();
        const got = [];
        for (let i = 0; i < 100; i++) {
          while (performance.now() - base < i * 5);
          try { got.push(readOrCreateSessionMarker("race" + i)); } catch (err) { got.push(String(err)); }
        }
        process.stdout.write(JSON.stringify(got));`;
      const racer = () =>
        promisify(execFile)(process.execPath, ["--input-type=module", "-e", script], { env: { ...env, ...extra }, timeout: 20_000 });
      const [one, other] = (await Promise.all([racer(), racer()])).map(({ stdout }) => JSON.parse(stdout));
      assert.deepEqual(one, other);
      assert.equal(new Set(one).size, 100);
      for (const [i, id] of one.entries()) assert.equal(readFileSync(join(state, `session-race${i}.txt`), "utf8"), id);
      assert.deepEqual(readdirSync(state).filter((name) => /\.(tmp|lock)$/.test(name)), [], "nothing is left beside them");
    });
  }
});

describe("the claim on a model call", () => {
  it("names its hook when that is killed at once: the call is sent, once", async () => {
    const c = conversation();
    await c.hook("SessionStart", { source: "startup" });
    const call = c.call();
    await c.killed(killedOnceMade(c.env, CLAIM), "Stop");
    assert.deepEqual(typesOf(c.accepted()), ["session_start"]);
    await c.hook("SessionEnd", { reason: "other" });
    assert.deepEqual(c.accepted().filter((b) => b.event_type === "post_call").map((b) => b.id), [call]);
    onlySession(c.accepted());
  });

  it("is never without an owner while another hook takes it over: one killed at that is followed by the next", async () => {
    const c = conversation();
    await c.hook("SessionStart", { source: "startup" });
    const call = c.call();
    await c.killed(killedOnceMade(c.env, CLAIM), "Stop");
    // The SessionEnd worker, killed as it is about to put its name to the claim.
    await c.hook("SessionEnd", { reason: "other" }, signalledAt(c.env, { fn: "renameSync", part: "emitted-" }));
    assert.deepEqual(typesOf(c.accepted()), ["session_start"], "the worker was killed");
    // The lock it held is stale after five seconds.
    const [lock] = readdirSync(c.state).filter((name) => /^emitted-.*\.lock$/.test(name));
    const past = Date.now() / 1000 - 60;
    utimesSync(join(c.state, lock), past, past);
    await c.hook("SessionEnd", { reason: "other" });
    assert.deepEqual(c.accepted().filter((b) => b.event_type === "post_call").map((b) => b.id), [call]);
  });

  // Windows can refuse to rename over a file another process has open.
  it("is taken over although it cannot be renamed over", async () => {
    const c = conversation();
    await c.hook("SessionStart", { source: "startup" });
    const call = c.call();
    await c.killed(killedOnceMade(c.env, CLAIM), "Stop");
    const refuses = failing("renameSync", "EPERM", 'String(args[1]).includes("emitted-")');
    await c.hook("SessionEnd", { reason: "other" }, { ...c.env, NODE_OPTIONS: refuses });
    assert.deepEqual(c.accepted().filter((b) => b.event_type === "post_call").map((b) => b.id), [call]);
  });
});
