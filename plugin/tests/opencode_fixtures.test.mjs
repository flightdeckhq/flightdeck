// The recordings of OpenCode, and the helper that plays them to a plugin
// (opencode_replay.mjs). What a mapper makes of them is tested elsewhere.
import "./clean_env.mjs";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import { FIXTURES, Replay, load, recordings } from "./opencode_replay.mjs";

const KINDS = ["setup", "event", "hook", "answer", "act", "cleanup"];
const HOOKS_2 = {
  session: ["prompt", "context", "compaction", "generate", "title", "retry"],
  permission: ["evaluate"],
  tool: ["execute.before", "execute.after"],
};
const HOOKS_1 = ["config", "chat.message", "chat.params", "tool.execute.before", "tool.execute.after"];

// What no recording may hold: a credential, a home directory other than the
// stand-in's, an email address, a provider's own blob (which can hold an
// account's id). tests/otlp/fixture_checks.py is the full check.
const PRIVATE = [
  /\b(sk-|AIza|ghp_|ftd_)[A-Za-z0-9_-]{10,}/,
  /(home|Users)\/(?!user\b)[a-z]/,
  /[\w.+-]+@[\w-]+\.[a-z]{2,}/i,
  /[A-Za-z0-9+/_=-]{120,}/,
];

// The tokens of one answer of the stub model (CHAT_USAGE in
// tests/agents/stub_model.py).
const STUB_CALL = 107;
// No model answers a call for a title here: the run fails before it, or the
// recorder refuses it.
const UNTITLED = ["2.6.7/no-route", "2.6.7/stop-in-context"];

const count = (recording, kind, name) =>
  recording.records.filter((r) => r.kind === kind && (!name || r.name === name)).length;

/** A plugin for both majors that takes everything in and changes nothing. */
function listener(seen = []) {
  const note = (inst) => (what, data) => seen.push({ inst, what, data });
  return (inst) => ({
    id: "listener",
    async setup(ctx) {
      if (!ctx.session) return undefined;
      const seenBy = note(inst);
      const stop = new AbortController();
      void (async () => {
        for await (const event of ctx.event.subscribe({ signal: stop.signal })) seenBy("event", event);
      })();
      for (const [domain, names] of Object.entries(HOOKS_2)) {
        for (const name of names) await ctx[domain].hook(name, (e) => seenBy(`${domain}.${name}`, e));
      }
      await ctx.mcp.transform((editor) => seenBy("mcp", editor.list()));
      return () => {
        seenBy("closed");
        stop.abort();
      };
    },
    async server() {
      const seenBy = note(inst);
      const hooks = Object.fromEntries(HOOKS_1.map((n) => [n, async (input) => seenBy(n, input)]));
      return { ...hooks, event: async ({ event }) => seenBy("event", event), dispose: async () => seenBy("closed") };
    },
  });
}

describe("the recordings", () => {
  test("cover OpenCode 1 and three versions of OpenCode 2", () => {
    const versions = new Set(recordings().map((name) => name.split("/")[0]));
    assert.deepEqual([...versions].sort(), ["1.19.6", "2.0.32", "2.3.2", "2.6.7"]);
  });

  for (const name of recordings()) {
    test(`${name}: well formed, and holds nothing private`, () => {
      const text = readFileSync(join(FIXTURES, `opencode-${name}`, "records.jsonl"), "utf8");
      for (const pattern of PRIVATE) assert.doesNotMatch(text, pattern);
      const { manifest, records } = load(name);
      assert.equal(manifest.agent, "opencode");
      assert.equal(manifest.source, "recorded");
      records.forEach((r, i) => {
        assert.equal(r.n, i);
        assert.ok(KINDS.includes(r.kind), r.kind);
        assert.ok(Number.isInteger(r.t) && Number.isInteger(r.inst));
      });
    });

    test(`${name}: plays to its end, each record once, in order, on its instance`, async () => {
      const recording = load(name);
      const seen = [];
      const replay = await new Replay(recording, listener(seen)).run();
      const events = (list) => list.map(({ inst, data }) => `${inst} ${data.id} ${data.type}`);
      // A plugin that has closed its subscription is given nothing more.
      const closed = new Map();
      const expected = recording.records.filter((r) => {
        if (r.kind === "cleanup" && recording.major > 1) closed.set(r.inst, true);
        return r.kind === "event" && !closed.has(r.inst);
      });
      assert.deepEqual(events(seen.filter((s) => s.what === "event")), events(expected));
      assert.equal(replay.hooks.length, count(recording, "hook"));
      assert.ok(replay.hooks.every((h) => h.error === undefined));
      assert.equal(seen.filter((s) => s.what === "closed").length, count(recording, "cleanup", "end"));
    });

    // OpenCode 1 has no running total.
    if (load(name).major === 1) continue;

    // Each model call is in the running total exactly once; what the steps and
    // the compaction do not explain is the call for the title, which a
    // sub-agent's session does not make.
    test(`${name}: the session's running total is its calls and the one for its title`, () => {
      const { manifest, records } = load(name);
      const sum = ({ input, output, reasoning, cache }) => input + output + reasoning + cache.read + cache.write;
      const seen = new Set();
      const children = new Set();
      // What the calls of a session do not explain of its total.
      const total = new Map();
      const calls = new Map();
      for (const { kind, name: type, data: event } of records) {
        const { sessionID, parentID, tokens } = event.data ?? {};
        // Several instances are given the same event; a session is one.
        if (kind !== "event" || !sessionID || seen.has(event.id)) continue;
        seen.add(event.id);
        if (parentID) children.add(sessionID);
        if (!total.has(sessionID)) total.set(sessionID, 0);
        if (!tokens) continue;
        if (type === "session.usage.updated") total.set(sessionID, sum(tokens));
        else if (/^session\.(step|compaction)\./.test(type)) {
          calls.set(sessionID, (calls.get(sessionID) ?? 0) + sum(tokens));
        }
      }
      assert.ok(total.size > children.size);
      for (const [session, tokens] of total) {
        const title = tokens - (calls.get(session) ?? 0);
        if (children.has(session) || UNTITLED.includes(name)) assert.equal(title, 0, session);
        else if (manifest.provider === "stub model") assert.equal(title, STUB_CALL, session);
        else assert.ok(title > 0, `${session}: ${title}`);
      }
    });
  }
});

// What the adapter's mapping and control rest on. A recording of a newer
// version that no longer shows it should fail here, by name.
describe("the recordings show", () => {
  const of = (name, wanted) => load(name).records.filter((r) => r.name === wanted);

  test("one shared id for the calls inside `execute` on 2.0, an id each later", () => {
    const ids = (version) =>
      of(`${version}/mcp-code-mode`, "tool.execute.before").map((r) => [r.data.event.tool, r.data.event.id]);
    for (const version of ["2.0.32", "2.3.2", "2.6.7"]) {
      const outer = ids(version).find(([tool]) => tool === "execute")[1];
      const inner = ids(version).filter(([tool]) => tool === "demo_srv_echo").map(([, id]) => id);
      assert.equal(inner.length, 2, version);
      if (version === "2.0.32") assert.deepEqual(inner, [outer, outer]);
      else assert.equal(new Set([outer, ...inner]).size, 3, version);
    }
  });

  test("the MCP server's namespace only on 2.6.7, where two servers can share it", () => {
    const namespaces = (name) =>
      of(name, "tool.execute.before")
        .filter((r) => r.data.event.tool === "demo_srv_echo")
        .map((r) => r.data.event.info?.options.namespace);
    assert.deepEqual(namespaces("2.3.2/mcp-code-mode"), [undefined, undefined]);
    assert.deepEqual(namespaces("2.6.7/mcp-code-mode"), ["demo_srv", "demo_srv"]);
    assert.deepEqual(namespaces("2.6.7/mcp-one-namespace"), ["demo_srv", "demo_srv"]);
    const [configured] = of("2.6.7/mcp-one-namespace", "mcp.transform");
    assert.deepEqual(configured.data.result.map(([name]) => name), ["demo.srv", "demo_srv", "remote.srv"]);
  });

  test("a stopped step has tokens when the model had finished, and none in the middle of its answer", () => {
    const [cut] = of("2.6.7/stop-in-answer", "session.step.failed");
    const [late] = of("2.6.7/stop-in-tool", "session.step.failed");
    const [ended] = of("2.6.7/stop-in-tool", "session.execution.interrupted");
    assert.equal(cut.data.data.tokens, undefined);
    assert.ok(late.data.data.tokens.input > 0);
    assert.ok(late.n < ended.n);
  });

  test("a session that is deleted after its compaction", () => {
    const name = "2.6.7/compaction-and-delete";
    const [compacted] = of(name, "session.compaction.ended");
    const [deleted] = of(name, "session.deleted");
    assert.ok(compacted.n < deleted.n);
    assert.equal(deleted.data.data.sessionID, compacted.data.data.sessionID);
  });

  test("a compaction made in the background: its tokens are in the total before it begins, and named again at its end", () => {
    const name = "2.6.7/background-compaction";
    const [began] = of(name, "session.compaction.started");
    const [ended] = of(name, "session.compaction.ended");
    const [before, last] = of(name, "session.usage.updated").filter((r) => r.n < began.n).slice(-2);
    const { input } = ended.data.data.tokens;
    assert.equal(began.data.data.reason, "auto");
    assert.equal(last.data.data.tokens.input - before.data.data.tokens.input, input);
    assert.equal(of(name, "session.usage.updated").some((r) => r.n > began.n && r.n < ended.n), false);
  });

  test("OpenCode 1 says one failure in the session and in its message", () => {
    const name = "1.19.6/auth-error";
    const failed = of(name, "message.updated").filter((r) => r.data.properties.info.error);
    assert.equal(of(name, "session.error").length, 1);
    assert.equal(new Set(failed.map((r) => r.data.properties.info.id)).size, 1);
    assert.equal(of(name, "session.idle").length, 2);
  });
});

describe("the replay", () => {
  test("two instances: each gets its own hooks, and both get every event", async () => {
    const seen = [];
    const recording = load("2.6.7/two-folders");
    await new Replay(recording, listener(seen)).run();
    const contexts = seen.filter((s) => s.what === "session.context");
    assert.deepEqual(contexts.map((s) => s.inst), [0, 1]);
    const [first, second] = contexts.map((s) => s.data.sessionID);
    assert.notEqual(first, second);
    const ends = seen.filter((s) => s.data?.type === "session.step.ended");
    assert.deepEqual(
      ends.map((s) => [s.inst, s.data.data.sessionID]),
      [[0, first], [0, second], [1, second]],
    );
  });

  test("a reload in the middle of an answer: the old copy has closed when the new one starts", async () => {
    const order = [];
    const copies = ["old", "new"].map((name) => ({
      async setup(ctx) {
        order.push(`${name} starts`);
        const stop = new AbortController();
        void (async () => {
          for await (const { type } of ctx.event.subscribe({ signal: stop.signal })) {
            if (/session\.step\.(started|ended)/.test(type)) order.push(`${name} ${type}`);
          }
        })();
        return async () => {
          await new Promise((resolve) => setImmediate(resolve));
          stop.abort();
          order.push(`${name} closed`);
        };
      },
    }));
    await new Replay(load("2.6.7/reload-in-answer"), (inst) => copies[inst]).run();
    assert.deepEqual(order, [
      "old starts",
      "old session.step.started",
      "old closed",
      "new starts",
      "new session.step.ended",
      "new closed",
    ]);
  });

  test("a reloaded copy is told the session's total so far, whichever copy asked for it then", async () => {
    const recording = load("2.6.7/reload-in-answer");
    const { sessionID } = recording.records.find((r) => r.name === "session.prompt").data.event;
    const totals = [];
    const plugin = (inst) => ({
      async setup(ctx) {
        if (inst === 0) return;
        const { input, output, reasoning, cache } = (await ctx.session.get({ sessionID })).tokens;
        totals.push(input + output + reasoning + cache.read + cache.write);
      },
    });
    await new Replay(recording, plugin).run();
    // The title's call. The step of the answer has not ended.
    assert.deepEqual(totals, [STUB_CALL]);
  });

  test("each instance is given the MCP servers of its own folder", async () => {
    const recording = load("2.6.7/two-folders");
    for (const r of recording.records) {
      if (r.name === "mcp.list") r.data.result = `servers of ${r.inst}`;
    }
    const asked = [];
    const plugin = (inst) => ({
      setup: (ctx) => ctx.session.hook("context", async () => asked.push([inst, await ctx.mcp.list()])),
    });
    await new Replay(recording, plugin).run();
    assert.deepEqual(asked, [[0, "servers of 0"], [1, "servers of 1"]]);
  });

  test("OpenCode 1 calls server(), and setup() with a context that has no sessions", async () => {
    const seen = [];
    const plugin = {
      async server(input) {
        seen.push(input.directory);
        return { "chat.params": async (input, output) => seen.push([input.agent, typeof output.options]) };
      },
      setup: (ctx) => void seen.push(["setup", "session" in ctx, "event" in ctx]),
    };
    await new Replay(load("1.19.6/mcp-direct"), plugin).run();
    assert.equal(seen[0], "/home/user/project");
    assert.ok(seen.some((s) => s[0] === "build" && s[1] === "object"));
    assert.deepEqual(seen.find((s) => s[0] === "setup"), ["setup", false, false]);
  });

  test("answers as OpenCode did at that moment, and lists what was asked", async () => {
    let ctx;
    const servers = [];
    const plugin = {
      async setup(given) {
        ctx = given;
        await ctx.mcp.transform((editor) => servers.push(...editor.list().map(([name]) => name)));
        // OpenCode runs the callback later.
        assert.deepEqual(servers, []);
      },
    };
    const replay = new Replay(load("2.6.7/mcp-direct"), plugin);
    const { data } = await replay.until("hook session.prompt");
    assert.deepEqual(servers, ["demo.srv", "remote.srv"]);
    const input = { sessionID: data.event.sessionID };
    assert.equal((await ctx.session.get(input)).tokens.input, 0);
    assert.deepEqual((await ctx.mcp.list()).data, []);
    await replay.run();
    assert.ok((await ctx.session.get(input)).tokens.input > 0);
    assert.equal((await ctx.mcp.list()).data[0].status.status, "connected");
    await assert.rejects(ctx.session.get({ sessionID: "ses_other" }), /no answer to session.get/);
    assert.deepEqual(replay.calls[0].name, "session.get");
    assert.deepEqual(replay.calls[0].input, input);
  });

  test("keeps what a plugin threw or changed, and goes on", async () => {
    const plugin = {
      async setup(ctx) {
        await ctx.tool.hook("execute.before", () => {
          throw new Error("refused");
        });
        await ctx.permission.hook("evaluate", (event) => {
          event.effect = "ask";
        });
        await ctx.tool.hook("execute.after", ({ sessionID }) => ctx.session.interrupt({ sessionID, resume: false }));
      },
    };
    const recording = load("2.6.7/read-file");
    const replay = await new Replay(recording, plugin).run();
    const [before, evaluate, after] = replay.hooks;
    assert.equal(before.error.message, "refused");
    assert.equal(evaluate.payload.effect, "ask");
    assert.equal(after.name, "tool.execute.after");
    assert.deepEqual(replay.calls.map((c) => [c.name, c.input.resume]), [["session.interrupt", false]]);
    // The recording itself is not changed.
    assert.equal(recording.records.find((r) => r.name === "permission.evaluate").data.event.effect, "allow");
  });

  test("a plugin that never comes back fails the replay, with the record's name", async () => {
    const plugin = { setup: (ctx) => ctx.session.hook("prompt", () => new Promise(() => {})) };
    const replay = new Replay(load("2.6.7/prompt"), plugin, { stallMs: 50 });
    await assert.rejects(replay.run(), /stuck in hook session\.prompt/);
  });

  test("startAt moves every time, and nothing else", () => {
    const startAt = 2_000_000_000_000;
    const [was, now] = [load("2.6.7/read-file"), load("2.6.7/read-file", { startAt })];
    const move = startAt - was.records[0].t;
    const started = (r) => r.records.find((x) => x.name === "session.step.started").data;
    assert.equal(now.records[0].t, startAt);
    assert.equal(started(now).created, started(was).created + move);
    assert.equal(started(now).data.started, started(was).data.started + move);
    assert.equal(started(now).durable.seq, started(was).durable.seq);
  });
});
