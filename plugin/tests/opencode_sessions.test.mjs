// When a session of OpenCode 2 starts and ends in Flightdeck, and which
// instance of the plugin reports it (ARCHITECTURE.md, Plugin (OpenCode) >
// Sessions).
import "./clean_env.mjs";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it } from "node:test";

import { CLOSE_LIMIT_MS, SETTLE_LIMIT_MS } from "../opencode/instance.mjs";
import { eventIdOf, sessionIdOf } from "../opencode/payloads.mjs";
import { LOST_AFTER_MS, Reporter } from "../opencode/v2.mjs";
import { startFaultyServer } from "./contract_harness.mjs";
import { until } from "./opencode_home.mjs";
import { load } from "./opencode_replay.mjs";
import { bySession, ofType, report, reporting, reportServer } from "./opencode_report.mjs";

const server = reportServer();

const types = (events) => events.map((event) => event.event_type);
const ends = (events) => ofType(events, "session_end").map((event) => event.end_reason);
const tokens = (events) => events.reduce((sum, event) => sum + (event.tokens_total ?? 0), 0);

/** `recording` with its records changed by `change(record)`; one it answers false for is left out. */
function changed(name, change) {
  const recording = load(name);
  recording.records = recording.records.filter((record) => change(record) !== false);
  return recording;
}

/** `recording` with the records from the first that `match` is true for `later` ms on. */
function delayed(name, match, later) {
  const recording = load(name);
  const from = recording.records.findIndex(match);
  for (const record of recording.records.slice(from)) {
    record.t += later;
    if (record.kind === "event") record.data.created += later;
  }
  return recording;
}

/** A new repository on the branch `topic`, cloned from `remote`. */
function repository(t, remote) {
  const folder = mkdtempSync(join(tmpdir(), "fd-repo-"));
  t.after(() => rmSync(folder, { recursive: true, force: true }));
  const git = (...args) => execFileSync("git", ["-C", folder, "-c", "user.name=ana", "-c", "user.email=ana@localhost", ...args]);
  git("init", "-q", "-b", "topic");
  git("commit", "-q", "--allow-empty", "-m", "one");
  git("remote", "add", "origin", remote);
  return folder;
}

/**
 * The recording, then once more from its first prompt, `later` ms on and with
 * other ids: a second prompt of the same session. With `reopened`, OpenCode
 * closed the folder in between, and another instance gets the second.
 */
function twice(name, later, { reopened = false } = {}) {
  const recording = load(name);
  const from = recording.records.findIndex((r) => r.name === "session.prompt");
  const to = recording.records.findIndex((r) => r.name === "location.shutdown");
  const again = structuredClone(recording.records.slice(from, to));
  const had = recording.records.findLast((r) => r.name === "session.usage.updated").data.data;
  const sum = (a, b) =>
    Object.fromEntries(Object.entries(a).map(([key, value]) => [key, typeof value === "number" ? value + b[key] : sum(value, b[key])]));
  const other = (id) => id.replace(/_../, "_zz");
  for (const record of again) {
    record.t += later;
    const { data } = record;
    if (record.kind === "event") Object.assign(data, { id: other(data.id), created: data.created + later });
    const inner = record.kind === "hook" ? data.event : data.data;
    for (const key of ["messageID", "inboxID", "assistantMessageID"]) if (inner?.[key]) inner[key] = other(inner[key]);
    // The totals go on from where they were.
    if (record.name === "session.usage.updated") {
      inner.cost += had.cost;
      inner.tokens = sum(inner.tokens, had.tokens);
    }
  }
  for (const record of recording.records.slice(to)) record.t += later;
  if (reopened) {
    const [setup] = recording.records;
    const closed = recording.records.filter((r) => r.kind === "cleanup");
    for (const record of [...again, ...recording.records.slice(to)]) record.inst = 1;
    const at = recording.records[to - 1].t;
    again.unshift(...closed.map((r) => ({ ...r, inst: 0, t: at })), { ...setup, inst: 1, t: at + later });
  }
  recording.records.splice(to, 0, ...again);
  return recording;
}

describe("a session", () => {
  it("has the ids every client derives, who runs it, and what OpenCode is", async (t) => {
    const { events } = await report(t, server, "2.6.7/prompt");
    const [start] = events;
    const own = load("2.6.7/prompt").records.find((r) => r.name === "session.prompt").data.event;
    assert.equal(start.session_id, sessionIdOf(own.sessionID));
    assert.equal(start.id, eventIdOf(own.sessionID, own.messageID, "session_start"));
    assert.deepEqual(
      [start.agent_name, start.user, start.hostname, start.flavor, start.framework, start.client_type],
      ["ana@ana-laptop", "ana", "ana-laptop", "opencode", "opencode", "opencode"],
    );
    const { context } = start;
    assert.deepEqual([context.telemetry, context.opencode_version, context.entrypoint], ["plugin", "2.6.7", "cli"]);
    assert.deepEqual(context.frameworks, ["opencode/2.6.7"]);
    assert.deepEqual([context.opencode_session_id, context.working_dir], [own.sessionID, "/home/user/project"]);
    assert.equal("supports_directives" in context, false, "nothing here acts on a directive");
  });

  it("names the folder's repository, without the password in its address", async (t) => {
    const folder = repository(t, "https://ana:hunter2@example.com/team/tool.git");
    const recording = changed("2.6.7/prompt", ({ data }) => {
      if (data.result?.location) data.result.location.directory = folder;
    });
    const { events } = await report(t, server, recording);
    const { git_repo: repo, git_branch: branch, git_commit: commit } = events[0].context;
    assert.deepEqual([repo, branch], ["tool", "topic"]);
    assert.match(commit, /^[0-9a-f]{7,}$/);
    assert.equal(JSON.stringify(events).includes("hunter2"), false);
  });

  it("goes on with a second prompt without another start", async (t) => {
    const { events } = await report(t, server, twice("2.6.7/prompt", 60_000));
    assert.equal(ofType(events, "session_start").length, 1);
    assert.equal(ofType(events, "pre_call").length, 2);
    assert.deepEqual(ends(events), ["unloaded"]);
  });

  it("starts again with a prompt after half an hour of silence, when the server may have closed it", async (t) => {
    const { events } = await report(t, server, twice("2.6.7/prompt", LOST_AFTER_MS + 60_000));
    const starts = ofType(events, "session_start");
    assert.equal(starts.length, 2);
    assert.notEqual(starts[0].id, starts[1].id);
    assert.equal(types(events).lastIndexOf("session_start") < types(events).lastIndexOf("pre_call"), true);
  });

  it("starts again after the silence whatever comes first: a switch of the model", async (t) => {
    const later = LOST_AFTER_MS + 60_000;
    const recording = twice("2.6.7/prompt", later);
    const second = recording.records.findLastIndex((r) => r.name === "session.prompt");
    const { t: at, data } = recording.records[second];
    const switched = structuredClone(load("2.6.7/switch-model").records.find((r) => r.name === "session.model.selected"));
    Object.assign(switched, { inst: 0, t: at - 2000 });
    switched.data.created = switched.t;
    switched.data.data.sessionID = data.event.sessionID;
    recording.records.splice(second, 0, switched);
    const { events } = await report(t, server, recording);
    assert.deepEqual(types(events), [
      "session_start", "pre_call", "post_call", "post_call",
      "session_start", "session_signal", "pre_call", "post_call", "post_call", "session_end",
    ]);
  });

  it("starts again after the silence whatever comes first: a compaction", async (t) => {
    const recording = delayed("2.6.7/compaction-and-delete", (r) => r.name === "session.compact", LOST_AFTER_MS + 60_000);
    const { events } = await report(t, server, recording);
    assert.deepEqual(types(events), [
      "session_start", "pre_call", "post_call", "post_call", "session_start", "post_call", "session_end",
    ]);
    assert.equal(ofType(events, "post_call").at(-1).provider_metadata.query_source, "compaction");
  });

  it("starts again after a silence in the middle of a run: a question that waited", async (t) => {
    const recording = delayed("2.6.7/permission-asked-rejected", (r) => r.name === "permission.replied", LOST_AFTER_MS + 60_000);
    const { events } = await report(t, server, recording);
    assert.equal(ofType(events, "session_start").length, 2);
    assert.ok(types(events).lastIndexOf("session_start") < types(events).indexOf("tool_call"));
  });

  it("ends when it is archived, and the next prompt starts it again with the tokens it had", async (t) => {
    const { events } = await report(t, server, "2.6.7/archived");
    assert.deepEqual(ends(events), ["archived", "unloaded"]);
    assert.equal(ofType(events, "session_start").length, 2);
    assert.equal(new Set(events.map((e) => e.session_id)).size, 1);
    assert.equal(tokens(events), 321);
    assert.equal(ofType(events, "post_call").at(-1).tokens_used_session, 321);
  });

  it("ends when it is deleted, and only once", async (t) => {
    const { events } = await report(t, server, "2.6.7/compaction-and-delete");
    assert.deepEqual(ends(events), ["deleted"]);
    assert.equal(events.at(-1).close_reason, "normal_exit");
  });

  it("that no hook fired for is passed over", async (t) => {
    const recording = changed("2.6.7/prompt", ({ kind }) => kind !== "hook");
    const { events } = await report(t, server, recording);
    assert.deepEqual(events, []);
  });

  it("of a sub-agent has its parent, its role, and its parent's turn", async (t) => {
    const { events } = await report(t, server, "2.6.7/subagent");
    const [[parentId, parent], [, child]] = bySession(events);
    for (const event of child) {
      assert.deepEqual([event.parent_session_id, event.agent_role], [sessionIdOf(parentId), "general"]);
      assert.equal(event.agent_name, "ana@ana-laptop/general");
      assert.notEqual(event.agent_id, parent[0].agent_id);
    }
    const { turn_id: turn } = ofType(parent, "pre_call")[0];
    for (const event of child) assert.equal(event.turn_id, event.event_type === "session_end" ? undefined : turn, event.event_type);
    assert.equal(parent.some((event) => "parent_session_id" in event), false);
  });
});

/** `2.6.7/moved`, the old folder closing in the middle of the run in the new one. */
function movedThenClosed() {
  const recording = load("2.6.7/moved");
  const closing = recording.records.filter((r) => r.kind === "cleanup" && r.inst === 0);
  assert.equal(closing.length, 2);
  recording.records = recording.records.filter((r) => !closing.includes(r));
  const at = recording.records.findIndex((r) => r.inst === 1 && r.name === "session.step.started");
  recording.records.splice(at + 1, 0, ...closing);
  return recording;
}

describe("several instances", () => {
  it("each report the sessions of their own folder, and end them once", async (t) => {
    const { events } = await report(t, server, "2.6.7/two-folders");
    const sessions = bySession(events);
    assert.equal(sessions.length, 2);
    for (const [, list] of sessions) {
      assert.deepEqual(types(list), ["session_start", "pre_call", "post_call", "post_call", "session_end"]);
    }
    assert.deepEqual(sessions.map(([, [start]]) => start.context.working_dir), ["/home/user/project", "/home/user/other"]);
  });

  it("open a session again that an instance before them ended", async (t) => {
    const { events } = await report(t, server, twice("2.6.7/prompt", 60 * 60_000, { reopened: true }));
    assert.deepEqual(ends(events), ["unloaded", "unloaded"]);
    const again = events.slice(types(events).indexOf("session_end") + 1);
    assert.deepEqual([types(again)[0], types(again).at(-1)], ["session_start", "session_end"]);
    assert.equal(new Set(events.map((e) => e.session_id)).size, 1);
  });

  it("hand a session over that is moved to another folder, with all that is known of it", async (t) => {
    const { events } = await report(t, server, "2.6.7/moved");
    assert.deepEqual(types(events), [
      "session_start", "pre_call", "post_call", "post_call", "session_signal", "pre_call", "post_call", "session_end",
    ]);
    const [signal] = ofType(events, "session_signal");
    assert.deepEqual([signal.signal, signal.signal_data], ["cwd_changed", { old_cwd: "/home/user/project", new_cwd: "/home/user/other" }]);
    assert.equal(tokens(events), 321);
  });

  it("name the repository of the new folder when a session starts again after its move", async (t) => {
    const other = await startFaultyServer();
    t.after(() => {
      other.server.closeAllConnections();
      other.server.close();
    });
    const [from, to] = ["a", "b"].map((name) => repository(t, `https://example.com/team/repo-${name}.git`));
    const recording = load("2.6.7/moved");
    recording.records = JSON.parse(
      JSON.stringify(recording.records).replaceAll("/home/user/project", from).replaceAll("/home/user/other", to),
    );
    const { replay, save, sent } = await reporting(t, server, recording);
    await replay.until("event session.moved");
    await until(() => types(sent()).includes("session_signal"), "the move");
    save({ server: `http://127.0.0.1:${other.port}` });
    await replay.run();
    const repo = ([start]) => [start.context.working_dir, start.context.git_repo];
    assert.deepEqual(repo(sent()), [from, "repo-a"]);
    assert.deepEqual(repo(other.accepted()), [to, "repo-b"]);
  });

  it("do not end a session that goes on in another folder when its old one closes", async (t) => {
    const { events } = await report(t, server, movedThenClosed());
    assert.deepEqual(types(events), [
      "session_start", "pre_call", "post_call", "post_call", "session_signal", "pre_call", "post_call", "session_end",
    ]);
    assert.equal(tokens(events), 321);
  });

  it("lose nothing of it when the server was away until the old folder had closed", async (t) => {
    const { box, replay, sent } = await reporting(t, server, movedThenClosed());
    let away = true;
    server.capture.fail(() => away, { status: 502, times: Infinity });
    await replay.until("cleanup end");
    assert.deepEqual(sent(), []);
    away = false;
    await until(() => server.capture.attempts().length > 0, "an attempt");
    // The session's next attempt is due by the recording's clock.
    replay.now += 60_000;
    for (const record of replay.recording.records) if (record.t < replay.now) record.t = replay.now;
    await replay.run();
    const events = sent();
    assert.deepEqual(types(events), [
      "session_start", "pre_call", "post_call", "post_call", "session_signal", "pre_call", "post_call", "session_end",
    ]);
    assert.equal(tokens(events), 321);
    assert.equal(ofType(events, "pre_call", "post_call").filter((event) => event.content).length, 4);
    assert.equal(/not sent/.test(box.log()), false, box.log());
  });

  it("start a session once when the old one still works on its first hook", async (t) => {
    let answer;
    const asked = new Promise((resolve) => (answer = resolve));
    // Of the old folder only the first hook: its events would wait for the answer too.
    const recording = changed("2.6.7/moved", ({ inst, kind, name }) => inst === 1 || kind !== "event" || name === "location.shutdown");
    const given = (ctx) => ({ ...ctx, session: { ...ctx.session, get: (input) => asked.then(() => ctx.session.get(input)) } });
    const { replay, sent } = await reporting(t, server, recording, { given });
    await replay.until((r) => r.inst === 1 && r.name === "session.prompt");
    answer();
    await replay.run();
    assert.deepEqual([ofType(sent(), "session_start").length, types(sent())[0], ends(sent())], [1, "session_start", ["unloaded"]]);
  });

  it("leave a session where it went, though the folder before it has a call of it left", () => {
    const theirs = { owner: "another folder", run: { id: "s" } };
    const sessions = new Map([["s", theirs]]);
    const taken = [];
    const inherited = { runs: [{ id: "s" }, { id: "own" }] };
    const reporter = new Reporter({}, { inherited, sessions, takeOver: async (id) => taken.push(id) });
    assert.equal(sessions.get("s"), theirs);
    assert.equal(sessions.get("own").owner, reporter);
    assert.deepEqual(taken, [sessionIdOf("own")]);
  });

  it("end a session that was moved and not used there", async (t) => {
    const name = "2.6.7/moved";
    const moved = load(name).records.find((r) => r.name === "session.moved").n;
    const { events } = await report(t, server, changed(name, ({ n, kind, inst }) => n <= moved || (kind === "cleanup" && inst === 0)));
    assert.deepEqual(ends(events), ["unloaded"]);
  });
});

describe("a reload in the middle of an answer", () => {
  const name = "2.6.7/reload-in-answer";

  it("keeps the call: its tokens, its system prompt and its times", async (t) => {
    const { events } = await report(t, server, name);
    assert.deepEqual(types(events), [
      "session_start", "pre_call", "post_call", "session_end", "session_start", "post_call", "session_end",
    ]);
    const call = ofType(events, "post_call").at(-1);
    assert.ok(ofType(events, "session_start")[1].timestamp < call.timestamp, "in a list by time too");
    const hook = load(name).records.find((r) => r.name === "session.context").data.event;
    assert.deepEqual(call.content.system.map((part) => part.text), hook.system.map((part) => part.text));
    assert.equal(call.content.messages[0].content, "Reply with the single word ok");
    assert.ok(call.streaming.ttft_ms > 0);
    assert.equal(tokens(events), 214);
  });

  it("does not lose the tokens of a call whose end nobody saw", async (t) => {
    const recording = changed(name, (r) => r.name !== "session.step.ended");
    const { events } = await report(t, server, recording);
    const missed = ofType(events, "post_call").at(-1);
    assert.deepEqual([missed.tokens_total, missed.provider_metadata.query_source, missed.content], [107, undefined, null]);
  });

  it("leaves nothing for the next instance when no call was running", async (t) => {
    await report(t, server, "2.6.7/prompt");
    assert.deepEqual(globalThis[Symbol.for("flightdeck.opencode")] ?? {}, {});
  });
});

describe("OpenCode", () => {
  it("is not made to wait for the server by a hook", async (t) => {
    const { box, replay } = await reporting(t, server, "2.6.7/prompt");
    server.capture.hold(() => true);
    await replay.until("event session.execution.succeeded");
    server.capture.release();
    await replay.run();
    assert.equal(box.log(), "");
  });

  it("goes on with a server that is down", async (t) => {
    const { replay, box } = await report(t, server, "2.6.7/read-file", { saved: { server: "http://127.0.0.1:1" } });
    assert.deepEqual(replay.hooks.filter(({ error }) => error), []);
    assert.match(box.log(), /cannot reach/);
  });

  it("gets no error from an event or a hook in another shape, and the rest is reported", async (t) => {
    const recording = changed("2.6.7/read-file", ({ name, data }) => {
      if (name === "session.tool.success") data.data.content = { odd: "secret words" };
      if (name === "session.inbox.delivered") data.data = { sessionID: data.data.sessionID };
      if (name === "session.step.first-token") data.data.assistantMessageID = undefined;
      if (name === "session.title") data.event.model = undefined;
    });
    const { events, replay, box } = await report(t, server, recording);
    assert.deepEqual(replay.hooks.filter(({ error }) => error), []);
    assert.equal(tokens(events), 3350);
    assert.equal(box.log().includes("secret"), false);
  });

  it("that does not answer a question is reported without the answer", async (t) => {
    const recording = changed("2.6.7/prompt", ({ kind, name }) => kind !== "answer" || name === "mcp.transform");
    const { events } = await report(t, server, recording);
    assert.equal(events[0].context.working_dir, "/home/user/project", "the instance's own folder");
    // Nobody said what the session had: the title's tokens may be older.
    assert.equal(tokens(events), 107);
  });
});

describe("closing", () => {
  it("does not wait for an answer OpenCode never gives", async (t) => {
    const given = (ctx) => ({ ...ctx, session: { ...ctx.session, get: () => new Promise(() => {}) } });
    const { replay } = await reporting(t, server, "2.6.7/prompt", { given });
    await replay.until("hook session.prompt");
    replay.recording.records = replay.recording.records.filter((r) => r.n < 5 || r.kind === "cleanup");
    const began = performance.now();
    await replay.run();
    const took = performance.now() - began;
    assert.ok(took >= SETTLE_LIMIT_MS - 50 && took < CLOSE_LIMIT_MS, `${took} ms`);
  });

  it("ends the subscription to OpenCode's events", async (t) => {
    const signals = [];
    const subscribe = (ctx) => (options) => {
      signals.push(options.signal);
      return ctx.event.subscribe(options);
    };
    await report(t, server, "2.6.7/prompt", { given: (ctx) => ({ ...ctx, event: { subscribe: subscribe(ctx) } }) });
    assert.deepEqual(signals.map(({ aborted }) => aborted), [true]);
  });

  it("does not hold on to a session whose settings are gone", async (t) => {
    const { box, replay, save, sent } = await reporting(t, server, twice("2.6.7/prompt", 60_000));
    await replay.until("event session.execution.succeeded");
    await until(() => types(sent()).includes("post_call"), "the calls");
    box.forget();
    const before = sent().length;
    await replay.until("event session.inbox.enqueued");
    save();
    await replay.run();
    const after = sent().slice(before);
    // The next hook starts it again, from the tokens OpenCode names then.
    assert.deepEqual([types(after)[0], types(after).at(-1)], ["session_start", "session_end"]);
    assert.equal(types(after).includes("pre_call"), false, "nobody listened when it was given");
  });
});

describe("a run that began while nobody listened", () => {
  it("is not reported in part, nor its tokens later", async (t) => {
    const { box, replay, save, sent } = await reporting(t, server, twice("2.6.7/prompt", 60_000));
    await replay.until("event session.execution.succeeded");
    await until(() => ofType(sent(), "post_call").length === 2, "the calls");
    box.forget();
    const before = sent().length;
    await replay.until("event session.step.started");
    save();
    await replay.run();
    assert.deepEqual(types(sent().slice(before)), []);
    assert.equal(box.log(), "");
  });
});

describe("another server", () => {
  it("gets no end of a session it never had", async (t) => {
    const other = await startFaultyServer();
    t.after(() => {
      other.server.closeAllConnections();
      other.server.close();
    });
    const { replay, save, sent } = await reporting(t, server, "2.6.7/prompt");
    await replay.until("event session.execution.succeeded");
    await until(() => ofType(sent(), "post_call").length === 2, "the calls");
    save({ server: `http://127.0.0.1:${other.port}` });
    await replay.run();
    assert.deepEqual(other.attempts(), []);
  });

  it("gets a start of its own with the session's next activity, and only what comes after", async (t) => {
    const other = await startFaultyServer();
    t.after(() => {
      other.server.closeAllConnections();
      other.server.close();
    });
    const { replay, save, sent } = await reporting(t, server, "2.6.7/read-file");
    await replay.until("event session.step.ended");
    await until(() => ofType(sent(), "post_call").length === 2, "the first step");
    const before = sent().length;
    save({ server: `http://127.0.0.1:${other.port}` });
    await replay.run();
    assert.equal(sent().length, before);
    assert.deepEqual(types(other.accepted()), ["session_start", "post_call", "session_end"]);
    assert.equal(other.accepted()[1].tokens_used_session, 3350);
  });
});
