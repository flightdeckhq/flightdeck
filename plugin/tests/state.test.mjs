// The plugin's state directory: where it lives, how it stays bounded, and
// the per-session git probe cache.

import "./clean_env.mjs";
import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createServer } from "node:http";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmdirSync,
  rmSync,
  statSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { createHash, randomUUID } from "node:crypto";
import { fileURLToPath } from "node:url";

import {
  GIT_FIELDS,
  STATE_DIR_NAME,
  STATE_FILE_MAX_AGE_MS,
  STATE_PRUNE_INTERVAL_MS,
  clearGitCache,
  clearSubagentEnded,
  dropOwedSubagentEnd,
  dropOwedToolCall,
  isSubagentEnded,
  isTurnEmitted,
  markEmittedTurn,
  markSubagentEnded,
  markTurnRefused,
  markTurnSent,
  markerKeyFor,
  oweSubagentEnd,
  oweSubagentEndOnce,
  oweToolCall,
  owedSubagentEndHeld,
  readOwedSubagentEnds,
  readOwedToolCalls,
  readSessionMint,
  reclaimOrphanedTurn,
  releaseOwedSubagentEnd,
  releaseOwedToolCall,
  releaseTurnClaim,
  pruneStateDir,
  readGitCache,
  readOrCreateSessionMarker,
  claimSessionStart,
  claimStartFailureNotice,
  clearPendingSessionStart,
  clearSessionMarkers,
  clearSessionStarted,
  markSessionStarted,
  pendingSessionStart,
  PENDING_START_REUSE_MAX_MS,
  releaseSessionStart,
  stateDir,
  subagentEndedAt,
  swapSessionCwd,
  takeOwedSubagentEnd,
  takeOwedToolCall,
  writeGitCache,
} from "../hooks/scripts/core/state.mjs";
import { sessionGitFields } from "../hooks/scripts/claude_code/context.mjs";
import { clearSessionCacheFiles, getSessionId, sessionHasEnded } from "../hooks/scripts/claude_code/session.mjs";
import { readSessionPolicyCache, writeSessionPolicyCache } from "../hooks/scripts/mcp_policy.mjs";

const SCRIPT = join(dirname(fileURLToPath(import.meta.url)), "..", "hooks", "scripts", "observe_cli.mjs");
const DAY_MS = 24 * 60 * 60 * 1000;

let root;
let savedPluginData;

before(() => {
  root = mkdtempSync(join(tmpdir(), "fd-state-"));
  savedPluginData = process.env.CLAUDE_PLUGIN_DATA;
});

after(() => {
  if (savedPluginData === undefined) delete process.env.CLAUDE_PLUGIN_DATA;
  else process.env.CLAUDE_PLUGIN_DATA = savedPluginData;
  rmSync(root, { recursive: true, force: true });
});

function ageFile(path, ageMs, now = Date.now()) {
  const t = (now - ageMs) / 1000;
  utimesSync(path, t, t);
}

describe("stateDir", () => {
  it("is <CLAUDE_PLUGIN_DATA>/state when Claude Code provides a data directory", () => {
    assert.equal(stateDir({ CLAUDE_PLUGIN_DATA: "/data/fd" }), join("/data/fd", "state"));
  });

  it("falls back to $TMPDIR/flightdeck-plugin when it is unset, blank or relative", () => {
    for (const env of [{}, { CLAUDE_PLUGIN_DATA: "" }, { CLAUDE_PLUGIN_DATA: "  " }, { CLAUDE_PLUGIN_DATA: "data/fd" }]) {
      assert.equal(stateDir(env), join(tmpdir(), STATE_DIR_NAME));
    }
  });
});

describe("pruneStateDir", () => {
  let dir;
  beforeEach(() => {
    dir = mkdtempSync(join(root, "prune-"));
  });

  it("deletes files unused for longer than the maximum age and keeps the rest", () => {
    const now = Date.now();
    const old = join(dir, "emitted-old.txt");
    const fresh = join(dir, "emitted-fresh.txt");
    const sub = join(dir, "subdir");
    writeFileSync(old, "");
    writeFileSync(fresh, "");
    mkdirSync(sub);
    ageFile(old, STATE_FILE_MAX_AGE_MS + DAY_MS, now);
    ageFile(fresh, STATE_FILE_MAX_AGE_MS - DAY_MS, now);
    ageFile(sub, STATE_FILE_MAX_AGE_MS + DAY_MS, now);

    assert.equal(pruneStateDir({ now, dir }), 1);
    assert.equal(existsSync(old), false);
    assert.equal(existsSync(fresh), true);
    assert.equal(existsSync(sub), true, "directories are left alone");
  });

  it("runs at most once per interval", () => {
    const now = Date.now();
    assert.equal(pruneStateDir({ now, dir }), 0);
    const old = join(dir, "model-x.txt");
    writeFileSync(old, "m");
    ageFile(old, STATE_FILE_MAX_AGE_MS + DAY_MS, now);
    assert.equal(pruneStateDir({ now: now + STATE_PRUNE_INTERVAL_MS - 1000, dir }), -1);
    assert.equal(existsSync(old), true);
    assert.equal(pruneStateDir({ now: now + STATE_PRUNE_INTERVAL_MS + 1000, dir }), 1);
    assert.equal(existsSync(old), false);
  });

  it("a session marker read by a hook is not pruned, however old the session", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const key = markerKeyFor(randomUUID());
    const id = readOrCreateSessionMarker(key);
    const marker = join(stateDir(), `session-${key}.txt`);
    ageFile(marker, STATE_FILE_MAX_AGE_MS + DAY_MS);
    assert.equal(readOrCreateSessionMarker(key), id, "the same session id");
    pruneStateDir({ dir: stateDir() });
    assert.equal(existsSync(marker), true);
  });

  it("an MCP policy cache read by a hook is not pruned", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const sid = randomUUID();
    writeSessionPolicyCache(sid, { global: { mode: "blocklist" }, flavor: null });
    const cache = readdirSync(stateDir()).find((n) => n.includes(sid));
    assert.ok(cache, "policy cache written in the state directory");
    ageFile(join(stateDir(), cache), STATE_FILE_MAX_AGE_MS + DAY_MS);
    assert.ok(readSessionPolicyCache(sid));
    pruneStateDir({ dir: stateDir() });
    assert.equal(existsSync(join(stateDir(), cache)), true);
  });
});

describe("touchSessionFiles", () => {
  it("every hook keeps all of its session's files from being pruned", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const native = randomUUID();
    const key = markerKeyFor(native);
    const sid = getSessionId({ session_id: native });
    const dir = stateDir();
    const files = [
      `session-${key}.txt`,
      `git-${key}.json`,
      `started-${sid}.txt`,
      `start-notice-${sid}.txt`,
      `start-pending-${sid}.json`,
      `model-${sid}.txt`,
      `endpoint-${sid}.json`,
      `mcp-policy-${sid}.json`,
      `control-${sid}.json`,
      `directives-${sid}.jsonl`,
    ];
    for (const name of files) {
      if (!existsSync(join(dir, name))) writeFileSync(join(dir, name), name.startsWith("session-") ? sid : "x");
      ageFile(join(dir, name), STATE_FILE_MAX_AGE_MS + DAY_MS);
    }
    assert.equal(getSessionId({ session_id: native }), sid, "the same session id");
    pruneStateDir({ dir });
    for (const name of files) assert.equal(existsSync(join(dir, name)), true, `${name} kept`);
  });
});

describe("the start-failure notice marker", () => {
  it("is claimed once per session and removed with the session's other markers at its end", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const native = randomUUID();
    const key = markerKeyFor(native);
    const sid = getSessionId({ session_id: native });
    assert.equal(claimStartFailureNotice(sid), true, "the first notice is shown");
    assert.equal(claimStartFailureNotice(sid), false, "a compaction's SessionStart does not repeat it");
    assert.equal(existsSync(join(stateDir(), `start-notice-${sid}.txt`)), true);
    // SessionEnd clears the markers; a resumed session is told again,
    // as a new one is.
    clearSessionMarkers(key, sid);
    assert.equal(existsSync(join(stateDir(), `start-notice-${sid}.txt`)), false);
    assert.equal(claimStartFailureNotice(sid), true, "a resumed session is told again");
  });
});

describe("the pending session_start", () => {
  const fresh = () => ({ id: randomUUID(), timestamp: new Date().toISOString() });
  const pendingFile = (sid) => join(stateDir(), `start-pending-${sid}.json`);

  it("is recorded by the first send and reused by every later one until acknowledged", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const sid = randomUUID();
    const first = fresh();
    assert.deepEqual(pendingSessionStart(sid, first), first, "the first send records its own");
    // Another hook's send, even one that minted a different event, sends
    // the recorded one.
    assert.deepEqual(pendingSessionStart(sid, fresh()), first);
    assert.deepEqual(JSON.parse(readFileSync(pendingFile(sid), "utf8")), first);
    markSessionStarted(sid);
    assert.equal(existsSync(pendingFile(sid)), false, "an acknowledged start forgets it");
    const next = fresh();
    assert.deepEqual(pendingSessionStart(sid, next), next);
    clearPendingSessionStart(sid);
    assert.equal(existsSync(pendingFile(sid)), false);
  });

  it("keeps the turn of the first send, and none a record was written without", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const [withTurn, without] = [randomUUID(), randomUUID()];
    const first = { ...fresh(), turnId: "prompt-1" };
    assert.deepEqual(pendingSessionStart(withTurn, first), first);
    assert.deepEqual(pendingSessionStart(withTurn, { ...fresh(), turnId: "prompt-2" }), first);
    // As an earlier plugin release, or a hook without a prompt, wrote it.
    const bare = fresh();
    pendingSessionStart(without, bare);
    assert.deepEqual(pendingSessionStart(without, { ...fresh(), turnId: "prompt-2" }), bare);
  });

  // Eight hook processes asking for the session's pending start at once.
  async function race(sid) {
    const script = `
      import { pendingSessionStart } from ${JSON.stringify(new URL("../hooks/scripts/core/state.mjs", import.meta.url).href)};
      import { randomUUID } from "node:crypto";
      const got = pendingSessionStart(${JSON.stringify(sid)}, { id: randomUUID(), timestamp: new Date().toISOString() });
      process.stdout.write(JSON.stringify(got));
    `;
    const run = () =>
      new Promise((resolve, reject) => {
        execFile(process.execPath, ["--input-type=module", "-e", script], { env: process.env }, (err, stdout) =>
          err ? reject(err) : resolve(JSON.parse(stdout)),
        );
      });
    return Promise.all(Array.from({ length: 8 }, run));
  }

  it("converges concurrent hooks on one record", async () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const sid = randomUUID();
    const results = await race(sid);
    assert.equal(new Set(results.map((r) => `${r.id}@${r.timestamp}`)).size, 1, "every hook got the same event");
    assert.deepEqual(JSON.parse(readFileSync(pendingFile(sid), "utf8")), results[0]);
    assert.deepEqual(
      readdirSync(stateDir()).filter((name) => name.endsWith(".tmp") || name.endsWith(".lock")),
      [],
      "no partial file or lock is left behind",
    );
  });

  it("converges concurrent hooks replacing a record too old to send", async () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const sid = randomUUID();
    mkdirSync(stateDir(), { recursive: true });
    const old = { id: randomUUID(), timestamp: new Date(Date.now() - PENDING_START_REUSE_MAX_MS - 60_000).toISOString() };
    writeFileSync(pendingFile(sid), JSON.stringify(old));
    const results = await race(sid);
    assert.equal(new Set(results.map((r) => `${r.id}@${r.timestamp}`)).size, 1, "every hook got the same new event");
    assert.notEqual(results[0].id, old.id, "the old record was replaced");
    assert.deepEqual(JSON.parse(readFileSync(pendingFile(sid), "utf8")), results[0]);
  });

  it("replaces a record too old to send, or unreadable, with a new event", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const sid = randomUUID();
    mkdirSync(stateDir(), { recursive: true });
    const old = { id: randomUUID(), timestamp: new Date(Date.now() - PENDING_START_REUSE_MAX_MS - 1000).toISOString() };
    writeFileSync(pendingFile(sid), JSON.stringify(old));
    const next = fresh();
    assert.deepEqual(pendingSessionStart(sid, next), next, "ingestion would refuse the old time");
    assert.deepEqual(JSON.parse(readFileSync(pendingFile(sid), "utf8")), next);
    writeFileSync(pendingFile(sid), "{not json");
    const third = fresh();
    assert.deepEqual(pendingSessionStart(sid, third), third);
    writeFileSync(pendingFile(sid), JSON.stringify({ id: "not-a-uuid", timestamp: new Date().toISOString() }));
    const fourth = fresh();
    assert.deepEqual(pendingSessionStart(sid, fourth), fourth);
  });

  it("is removed with the session's markers at its end, and when a start is to be sent anew", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const native = randomUUID();
    const key = markerKeyFor(native);
    const sid = getSessionId({ session_id: native });
    pendingSessionStart(sid, fresh());
    clearSessionMarkers(key, sid);
    assert.equal(existsSync(pendingFile(sid)), false, "SessionEnd forgets it");
    pendingSessionStart(sid, fresh());
    clearSessionStarted(sid);
    assert.equal(existsSync(pendingFile(sid)), false, "a resumed sub-agent's start is a new event");
  });
});

describe("readGitCache", () => {
  it("returns only the git fields, and only strings", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const key = markerKeyFor(randomUUID());
    writeGitCache(key, "/repo", { git_branch: "main", git_commit: 7, user: "mallory", hostname: "evil" });
    assert.deepEqual(readGitCache(key, "/repo"), { git_branch: "main" });
    assert.deepEqual(GIT_FIELDS, ["git_commit", "git_branch", "git_repo"]);
  });
});

describe("turn claims", () => {
  it("a claim names its process until the turn is sent, then is empty", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const id = `msg_${randomUUID()}`;
    const file = join(stateDir(), `emitted-${id}.txt`);
    assert.equal(markEmittedTurn(id), true);
    assert.equal(markEmittedTurn(id), false, "claimed once");
    assert.equal(readFileSync(file, "utf8"), `claimed ${process.pid}`);
    markTurnSent(id);
    assert.equal(statSync(file).size, 0);
  });

  it("only a claim whose process is gone and was never sent is reclaimed", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    mkdirSync(stateDir(), { recursive: true });
    const write = (id, body) => writeFileSync(join(stateDir(), `emitted-${id}.txt`), body);
    write("dead", "claimed 2147483646");
    write("alive", `claimed ${process.ppid}`);
    write("mine", `claimed ${process.pid}`);
    write("sent", "");
    write("junk", "claimed x");
    assert.equal(reclaimOrphanedTurn("dead"), true);
    for (const id of ["alive", "mine", "sent", "junk", "missing"]) {
      assert.equal(reclaimOrphanedTurn(id), false, id);
    }
  });

  it("a takeover rewrites the claim to this process, so a second taker finds it live", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    mkdirSync(stateDir(), { recursive: true });
    const file = join(stateDir(), "emitted-orphan.txt");
    writeFileSync(file, "claimed 2147483646");
    assert.equal(reclaimOrphanedTurn("orphan"), true);
    assert.equal(readFileSync(file, "utf8"), `claimed ${process.pid}`);
    // Another process sees a live claimant now (this one) and leaves it.
    assert.equal(reclaimOrphanedTurn("orphan"), false);
  });

  it("a takeover under way elsewhere holds the lock, and the turn is not taken twice", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    mkdirSync(stateDir(), { recursive: true });
    writeFileSync(join(stateDir(), "emitted-locked.txt"), "claimed 2147483646");
    mkdirSync(join(stateDir(), "emitted-locked.txt.lock"));
    assert.equal(reclaimOrphanedTurn("locked"), false);
  });

  it("a failed POST releases this process's claim, and no other", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const id = `msg_${randomUUID()}`;
    assert.equal(markEmittedTurn(id), true);
    releaseTurnClaim(id);
    assert.equal(isTurnEmitted(id), false, "released: the next hook sends it");
    assert.equal(markEmittedTurn(id), true, "claimed again");
    const other = join(stateDir(), "emitted-other.txt");
    writeFileSync(other, `claimed ${process.ppid}`);
    releaseTurnClaim("other");
    assert.equal(existsSync(other), true, "another process's claim stays");
    markTurnSent(id);
    releaseTurnClaim(id);
    assert.equal(isTurnEmitted(id), true, "a sent turn stays sent");
  });

  it("a refused turn is settled: emitted, never taken over", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const id = `msg_${randomUUID()}`;
    assert.equal(markEmittedTurn(id), true);
    markTurnRefused(id, 400);
    assert.equal(readFileSync(join(stateDir(), `emitted-${id}.txt`), "utf8"), "refused 400");
    assert.equal(isTurnEmitted(id), true);
    assert.equal(markEmittedTurn(id), false);
    assert.equal(reclaimOrphanedTurn(id), false);
  });
});

describe("session mint", () => {
  it("is recorded, before the marker, only when the hook minting the session asks", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const before = Date.now();
    const found = { files: { "a.jsonl": { size: 12, tail: "0f" } } };
    const minted = readOrCreateSessionMarker(markerKeyFor(randomUUID()), { lookAtMint: () => found });
    const { at, ...rest } = readSessionMint(minted);
    // The clock can be set back in between.
    assert.ok(Math.abs(at - before) < 60_000, "when the marker was written");
    assert.deepEqual(rest, found, "and what was on disk");
    const plain = readOrCreateSessionMarker(markerKeyFor(randomUUID()));
    assert.equal(readSessionMint(plain), null, "a session another hook minted has none");
  });

  it("is not recorded for a marker that already exists", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const key = markerKeyFor(randomUUID());
    const sid = readOrCreateSessionMarker(key);
    assert.equal(readOrCreateSessionMarker(key, { lookAtMint: () => assert.fail("looked") }), sid);
    assert.equal(readSessionMint(sid), null);
    assert.equal(existsSync(join(stateDir(), `minted-${sid}.txt`)), false);
  });

  it("survives SessionEnd, so the worker and late hooks still find it", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const native = randomUUID();
    const sid = getSessionId({ session_id: native, hook_event_name: "SessionStart" });
    const mint = readSessionMint(sid);
    assert.ok(mint !== null, "SessionStart records it");
    clearSessionCacheFiles({ session_id: native }, sid);
    assert.deepEqual(readSessionMint(sid), mint);
    const resumed = getSessionId({ session_id: native, hook_event_name: "SessionStart" });
    assert.notEqual(resumed, sid);
    assert.ok(readSessionMint(resumed) !== null, "a resume mints its own");
  });

  it("records the mark of each file of the conversation, or that a fork's history is still to come", () => {
    const dir = mkdtempSync(join(root, "conv-"));
    const start = (native, source) => {
      process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
      const transcript = join(dir, `${native}.jsonl`);
      const { at, ...found } = readSessionMint(
        getSessionId({ session_id: native, hook_event_name: "SessionStart", source, transcript_path: transcript }),
      );
      return found;
    };
    const native = randomUUID();
    assert.deepEqual(start(native, "startup"), { files: {} });
    assert.deepEqual(start(native, "clear"), { files: {} });
    assert.deepEqual(start(native, "fork"), { files: {}, copyInto: `${native}.jsonl` });
    mkdirSync(join(dir, native, "subagents", "model-calls"), { recursive: true });
    writeFileSync(join(dir, `${native}.jsonl`), "12345");
    writeFileSync(join(dir, native, "subagents", "agent-a1.jsonl"), "123");
    writeFileSync(join(dir, native, "subagents", "agent-a1.meta.json"), "{}");
    writeFileSync(join(dir, native, "subagents", "model-calls", "calls.jsonl.record"), "1");
    const files = Object.fromEntries(
      [
        [`${native}.jsonl`, "12345"],
        ["agent-a1.jsonl", "123"],
        ["calls.jsonl.record", "1"],
      ].map(([name, text]) => [name, { size: text.length, tail: createHash("sha256").update(text).digest("hex").slice(0, 16) }]),
    );
    for (const source of ["resume", "fork", undefined]) assert.deepEqual(start(native, source), { files });
  });

  it("holds only the time when an earlier release recorded it", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    mkdirSync(stateDir(), { recursive: true });
    writeFileSync(join(stateDir(), "minted-old.txt"), "2026-12-01T10:00:00.000Z");
    assert.deepEqual(readSessionMint("old"), { at: Date.parse("2026-12-01T10:00:00.000Z") });
  });

  it("reads as none when unreadable", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    mkdirSync(stateDir(), { recursive: true });
    writeFileSync(join(stateDir(), "minted-garbled.txt"), "yesterday");
    assert.equal(readSessionMint("garbled"), null);
    assert.equal(readSessionMint(""), null);
  });
});

describe("ended subagent marker and owed subagent ends", () => {
  it("marks a child ended until a resume clears it", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const child = randomUUID();
    assert.equal(isSubagentEnded(child), false);
    assert.equal(markSubagentEnded(child), true);
    assert.equal(isSubagentEnded(child), true);
    clearSubagentEnded(child);
    assert.equal(isSubagentEnded(child), false);
  });

  it("an owed end is held by one process at a time and taken over only from a dead one", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const outer = randomUUID();
    const [mine, theirs, orphan] = [randomUUID(), randomUUID(), randomUUID()];
    const entry = { agent: "a1", role: "Explore", transcript: null, parentTranscript: null, at: new Date().toISOString() };
    oweSubagentEnd(outer, mine, entry);
    assert.equal(readOwedSubagentEnds(outer)[mine].pid, process.pid);
    // Entries another process holds: a live one (this test's parent) and a dead one.
    const path = join(stateDir(), `subagent-ends-${outer}.json`);
    const ends = JSON.parse(readFileSync(path, "utf8"));
    ends[theirs] = { ...entry, pid: process.ppid };
    ends[orphan] = { ...entry, pid: 2147483646 };
    writeFileSync(path, JSON.stringify(ends));
    assert.equal(takeOwedSubagentEnd(outer, theirs), null, "a live holder keeps it");
    assert.equal(takeOwedSubagentEnd(outer, orphan)?.pid, process.pid, "a dead holder's is taken over");
    assert.equal(takeOwedSubagentEnd(outer, randomUUID()), null, "nothing owed");
    releaseOwedSubagentEnd(outer, mine);
    assert.equal(readOwedSubagentEnds(outer)[mine].pid, null, "released for the next hook");
    for (const child of [mine, theirs, orphan]) dropOwedSubagentEnd(outer, child);
    assert.deepEqual(readOwedSubagentEnds(outer), {});
    assert.equal(existsSync(path), false, "nothing owed leaves no file");
  });

  it("an owed tool event is kept apart from the owed ends, held by one process, and dropped once answered", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const sid = randomUUID();
    const entry = { eventType: "tool_call", toolName: "Bash", hook: "PostToolUse", at: new Date().toISOString(), transcript: null };
    oweToolCall(sid, "toolu_1", entry);
    oweSubagentEnd(sid, randomUUID(), { agent: "a1", role: "", transcript: null, parentTranscript: null, at: entry.at });
    assert.deepEqual(Object.keys(readOwedToolCalls(sid)), ["toolu_1"]);
    assert.equal(readOwedToolCalls(sid).toolu_1.pid, process.pid);
    releaseOwedToolCall(sid, "toolu_1");
    assert.equal(readOwedToolCalls(sid).toolu_1.pid, null, "released for a later flush");
    assert.equal(takeOwedToolCall(sid, "toolu_1")?.pid, process.pid);
    dropOwedToolCall(sid, "toolu_1");
    assert.deepEqual(readOwedToolCalls(sid), {});
    assert.equal(existsSync(join(stateDir(), `tool-calls-${sid}.json`)), false);
    assert.equal(Object.keys(readOwedSubagentEnds(sid)).length, 1, "the owed ends are untouched");
  });
});

describe("the end of a subagent no SubagentStop ends", () => {
  const at = "2026-12-25T10:00:00.000Z";
  const entry = { agent: "a1", role: "Explore", transcript: null, parentTranscript: null, at, interrupted: true };
  const owed = { ...entry, ended: true, pid: null };

  /** A session that owes ``child``'s end, held by the process ``holder``, or owes none. */
  function owing(holder = null) {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    mkdirSync(stateDir(), { recursive: true });
    const [outer, child] = [randomUUID(), randomUUID()];
    const path = join(stateDir(), `subagent-ends-${outer}.json`);
    if (holder !== null) writeFileSync(path, JSON.stringify({ [child]: { agent: "a1", pid: holder } }));
    return { outer, child, path };
  }

  it("is owed, held by nobody, and the marker has its time", () => {
    const { outer, child } = owing();
    oweSubagentEndOnce(outer, child, entry);
    assert.deepEqual(readOwedSubagentEnds(outer), { [child]: owed });
    assert.equal(subagentEndedAt(child), Date.parse(at));
  });

  it("is not owed when the marker is there", () => {
    const { outer, child } = owing();
    markSubagentEnded(child, at);
    oweSubagentEndOnce(outer, child, entry);
    assert.deepEqual(readOwedSubagentEnds(outer), {});
  });

  it("is left to the live process that holds it, the marker too", () => {
    const { outer, child } = owing(process.ppid);
    oweSubagentEndOnce(outer, child, entry);
    assert.deepEqual(readOwedSubagentEnds(outer), { [child]: { agent: "a1", pid: process.ppid } });
    assert.equal(isSubagentEnded(child), false);
    assert.equal(owedSubagentEndHeld(outer, child), true);
  });

  it("is owed again when the process that held it died before it left the marker", () => {
    const { outer, child } = owing(2147483646);
    assert.equal(owedSubagentEndHeld(outer, child), false);
    oweSubagentEndOnce(outer, child, entry);
    assert.deepEqual(readOwedSubagentEnds(outer), { [child]: owed });
    assert.equal(isSubagentEnded(child), true);
  });

  it("leaves no marker when it cannot be recorded, so that a later hook tries again", () => {
    const { outer, child, path } = owing();
    // A directory in the file's place, which the rename cannot replace.
    mkdirSync(path);
    oweSubagentEndOnce(outer, child, entry);
    assert.equal(isSubagentEnded(child), false);
    rmdirSync(path);
    oweSubagentEndOnce(outer, child, entry);
    assert.deepEqual(readOwedSubagentEnds(outer), { [child]: owed });
    assert.equal(isSubagentEnded(child), true);
  });
});

describe("ended-session marker", () => {
  it("a hook after SessionEnd reports under the ended session; SessionStart starts again", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    const native = randomUUID();
    const sid = getSessionId({ session_id: native, hook_event_name: "UserPromptSubmit" });
    clearSessionCacheFiles({ session_id: native }, sid);
    const late = { session_id: native, hook_event_name: "PostToolUse" };
    assert.equal(getSessionId(late), sid, "no new session minted");
    assert.equal(sessionHasEnded(late, sid), true);
    const resumed = getSessionId({ session_id: native, hook_event_name: "SessionStart" });
    assert.notEqual(resumed, sid, "a resume starts a new session id");
    assert.equal(sessionHasEnded({ session_id: native, hook_event_name: "Stop" }, resumed), false);
    assert.equal(getSessionId({ session_id: native, hook_event_name: "Stop" }), resumed);
  });

  it("is not written on the working-directory fallback key", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    // The hook environment's CLAUDE_CODE_SESSION_ID would be a native id.
    const saved = process.env.CLAUDE_CODE_SESSION_ID;
    delete process.env.CLAUDE_CODE_SESSION_ID;
    try {
      clearSessionCacheFiles({}, randomUUID());
    } finally {
      if (saved !== undefined) process.env.CLAUDE_CODE_SESSION_ID = saved;
    }
    const names = existsSync(stateDir()) ? readdirSync(stateDir()) : [];
    assert.equal(names.some((n) => n.startsWith("ended-")), false);
  });
});

describe("sessionGitFields", () => {
  it("probes once per session and working directory", () => {
    process.env.CLAUDE_PLUGIN_DATA = mkdtempSync(join(root, "data-"));
    let probes = 0;
    const probe = () => {
      probes += 1;
      return { git_branch: `b${probes}` };
    };
    const sid = randomUUID();
    assert.deepEqual(sessionGitFields(sid, "/repo/a", probe), { git_branch: "b1" });
    assert.deepEqual(sessionGitFields(sid, "/repo/a", probe), { git_branch: "b1" });
    assert.equal(probes, 1);
    assert.deepEqual(sessionGitFields(sid, "/repo/b", probe), { git_branch: "b2" }, "a new directory probes again");
    clearGitCache(markerKeyFor(sid));
    assert.deepEqual(sessionGitFields(sid, "/repo/b", probe), { git_branch: "b3" }, "a cleared cache probes again");
    assert.deepEqual(sessionGitFields(randomUUID(), "/repo/b", probe), { git_branch: "b4" }, "another session probes");
  });

  it("probes every time without a session id", () => {
    let probes = 0;
    const probe = () => ({ n: ++probes });
    sessionGitFields(null, "/repo", probe);
    sessionGitFields("", "/repo", probe);
    assert.equal(probes, 2);
  });
});

describe("a real SessionStart hook", () => {
  let server;
  let port;
  const posts = [];
  before(async () => {
    server = createServer((req, res) => {
      let body = "";
      // Decode as one stream: per-chunk decoding splits multi-byte characters.
      req.setEncoding("utf8");
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        if (req.method === "POST") {
          try {
            posts.push(JSON.parse(body));
          } catch {
            /* not JSON */
          }
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(req.method === "GET" ? "null" : '{"ok":true}');
      });
    });
    await new Promise((r) => server.listen(0, "127.0.0.1", r));
    port = server.address().port;
  });
  after(() => server.close());

  function hermeticEnv(data, tmp) {
    return {
      PATH: process.env.PATH,
      SYSTEMROOT: process.env.SYSTEMROOT,
      HOME: tmp,
      USERPROFILE: tmp,
      TMPDIR: tmp,
      TEMP: tmp,
      TMP: tmp,
      CLAUDE_PLUGIN_DATA: data,
      FLIGHTDECK_SERVER: `http://127.0.0.1:${port}`,
      FLIGHTDECK_TOKEN: "tok_test",
      FLIGHTDECK_QUIET: "1",
      FLIGHTDECK_BILLING_MODE: "metered",
    };
  }

  function runHook(input, env) {
    return new Promise((resolve) => {
      const child = execFile(process.execPath, [SCRIPT], { env, cwd: root, timeout: 15000 }, (err) =>
        resolve(err ? (err.code ?? 1) : 0),
      );
      child.stdin.end(JSON.stringify(input));
    });
  }

  it("the SessionEnd worker does not write the git cache back", async () => {
    const data = mkdtempSync(join(root, "end-data-"));
    const env = hermeticEnv(data, mkdtempSync(join(root, "end-tmp-")));
    const native = randomUUID();
    const gitFile = join(data, "state", `git-${markerKeyFor(native)}.json`);
    assert.equal(await runHook({ hook_event_name: "SessionStart", session_id: native, source: "startup", cwd: root }, env), 0);
    assert.equal(existsSync(gitFile), true, "cached by the session");
    posts.length = 0;
    assert.equal(await runHook({ hook_event_name: "SessionEnd", session_id: native, reason: "other", cwd: root }, env), 0);
    // The detached worker posts session_end when it is done.
    const start = performance.now();
    while (!posts.some((p) => p.event_type === "session_end")) {
      if (performance.now() - start > 10000) throw new Error("session_end never arrived");
      await new Promise((r) => setTimeout(r, 20));
    }
    assert.equal(existsSync(gitFile), false, "cleared at SessionEnd and not recreated");
  });

  it("keeps its state in the plugin data directory, caches git and prunes stale files", async () => {
    const data = mkdtempSync(join(root, "hook-data-"));
    const state = join(data, "state");
    mkdirSync(state, { recursive: true });
    const stale = join(state, "emitted-msg_stale.txt");
    writeFileSync(stale, "");
    ageFile(stale, STATE_FILE_MAX_AGE_MS + DAY_MS);
    const nativeSessionId = randomUUID();
    const env = hermeticEnv(data, mkdtempSync(join(root, "hook-tmp-")));
    const code = await runHook(
      { hook_event_name: "SessionStart", session_id: nativeSessionId, source: "startup", model: "claude-sonnet-4-6", cwd: root },
      env,
    );
    assert.equal(code, 0);
    const names = readdirSync(state);
    const key = markerKeyFor(nativeSessionId);
    assert.ok(names.includes(`session-${key}.txt`), "session marker in the data directory");
    assert.ok(names.includes(`git-${key}.json`), "git probe cached for the session");
    assert.ok(names.includes("last-prune.txt"), "prune ran");
    assert.equal(existsSync(stale), false, "the stale marker was pruned");
    assert.equal(existsSync(join(env.TMPDIR, STATE_DIR_NAME)), false, "nothing written under $TMPDIR");
  });
});

describe("swapSessionCwd", () => {
  beforeEach(() => {
    process.env.CLAUDE_PLUGIN_DATA = join(root, `cwd-${randomUUID()}`);
  });

  it("reports a change once, against the directory recorded before", () => {
    assert.deepEqual(swapSessionCwd("s1", "/repo"), { changed: true, previous: null });
    assert.deepEqual(swapSessionCwd("s1", "/repo"), { changed: false, previous: "/repo" });
    assert.deepEqual(swapSessionCwd("s1", "/repo/api"), { changed: true, previous: "/repo" });
    assert.deepEqual(swapSessionCwd("s1", ""), { changed: false, previous: null });
    assert.deepEqual(swapSessionCwd("s1", undefined), { changed: false, previous: null });
    assert.equal(readFileSync(join(stateDir(), "cwd-s1.txt"), "utf8"), "/repo/api");
  });

  it("records nothing while another hook holds the lock, and takes over a stale lock", () => {
    swapSessionCwd("s2", "/repo");
    const lock = join(stateDir(), "cwd-s2.txt.lock");
    mkdirSync(lock);
    assert.deepEqual(swapSessionCwd("s2", "/repo/api"), { changed: false, previous: null });
    assert.equal(readFileSync(join(stateDir(), "cwd-s2.txt"), "utf8"), "/repo");
    ageFile(lock, 60_000);
    assert.deepEqual(swapSessionCwd("s2", "/repo/api"), { changed: true, previous: "/repo" });
    assert.equal(existsSync(lock), false);
  });

  it("is removed with the session's other markers", () => {
    swapSessionCwd("s3", "/repo");
    assert.ok(existsSync(join(stateDir(), "cwd-s3.txt")));
    clearSessionCacheFiles({ session_id: "native-s3" }, "s3");
    assert.equal(existsSync(join(stateDir(), "cwd-s3.txt")), false);
  });
});

describe("claimSessionStart", () => {
  beforeEach(() => {
    process.env.CLAUDE_PLUGIN_DATA = join(root, `claim-${randomUUID()}`);
  });

  it("lets one hook at a time send a session's session_start", () => {
    assert.equal(claimSessionStart("s1"), true);
    assert.equal(claimSessionStart("s1"), false);
    assert.equal(claimSessionStart("s2"), true);
    releaseSessionStart("s1");
    assert.equal(claimSessionStart("s1"), true);
  });

  it("is removed with the session's other markers", () => {
    assert.equal(claimSessionStart("s4"), true);
    clearSessionCacheFiles({ session_id: "native-s4" }, "s4");
    assert.equal(existsSync(join(stateDir(), "starting-s4.txt")), false);
  });

  it("takes over a claim left by a hook that died", () => {
    assert.equal(claimSessionStart("s3"), true);
    ageFile(join(stateDir(), "starting-s3.txt"), 60_000);
    assert.equal(claimSessionStart("s3"), true);
  });
});
