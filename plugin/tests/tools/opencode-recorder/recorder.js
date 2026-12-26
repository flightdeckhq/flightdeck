// A plugin for OpenCode 1 and 2 that writes down what OpenCode gives a
// plugin. tests/agents/record_opencode.py installs it in a throwaway home;
// plugin/tests/opencode_replay.mjs plays the result back.
//
// What it writes is whole, OpenCode's own prompts and a model's words among
// it, so it is a transcript and stays in that home. record_opencode.py reduces
// it (tests/otlp/content_rule.py) before it writes a recording. It is not done
// here, because a placeholder counts the characters of a text whose paths are
// replaced already.
//
// One JSON line per record, appended to RECORDER_FILE:
//
//   { n, t, inst, kind, name, data }
//
// - n counts from 0 over the whole file, t is unix milliseconds, inst
//   numbers the plugin instances of the process in the order they started.
// - kind "setup":   what the instance was started with
// - kind "event":   an event, as OpenCode published it
// - kind "hook":    a hook's arguments before anything changed them:
//                   { event } in OpenCode 2, { input, output } in OpenCode 1
// - kind "answer":  { input, result } or { input, error } of a call this
//                   plugin made to learn what OpenCode answers
// - kind "act":     the same for a call that changes the run (RECORDER_ACTS);
//                   written when it was answered. Or what a hook was made to do
// - kind "cleanup": "start" when OpenCode closes the instance and "end" when
//                   the cleanup returns. What lies between them happened
//                   while OpenCode waited
//
// RECORDER_ACTS is a list of { on: "<kind> <name>", do, ...}, each done once
// unless it has `always`:
//
//   { do: "throw", message }            in a hook
//   { do: "decide", effect, message }   in the permission.evaluate hook
//   { do: "interrupt" | "compact" | "remove" }  the session of the record
//   { do: "archive" }                   the same, put away
//   { do: "move", folder }              the same, to a folder beside its own
//   { do: "switchModel", model }
//
// `tool` limits an act to a tool, by the end of its name. It writes
// no header and no environment of a model call, and never throws unless an
// act says so.
import { appendFileSync } from "node:fs";
import { dirname, join } from "node:path";

// How long a cleanup takes. Long enough that a caller which does not wait
// for it is seen not to: OpenCode publishes its last events meanwhile.
const CLEANUP_MS = 300;

const FILE = process.env.RECORDER_FILE;
const ACTS = JSON.parse(process.env.RECORDER_ACTS || "[]");

// Shared by every instance and by a reloaded copy of this file.
const shared = (globalThis[Symbol.for("flightdeck.recorder")] ??= {
  n: 0,
  instances: 0,
  done: [],
});

// Functions and repeated objects cannot be written; `info` of a tool hook
// is the tool's definition, of which a plugin reads the name and options.
function plain(value) {
  const open = [];
  return JSON.stringify(value, function (key, x) {
    while (open.length && open.at(-1) !== this) open.pop();
    if (typeof x === "bigint") return String(x);
    if (typeof x === "function") return undefined;
    if (x && typeof x === "object") {
      if (open.includes(x)) return undefined;
      if (key === "info" && x.execute) return { name: x.name, options: x.options };
      open.push(x);
    }
    return x;
  });
}

function recorder(inst) {
  return (kind, name, data) => {
    const head = `{"n":${shared.n++},"t":${Date.now()},"inst":${inst},"kind":"${kind}"`;
    appendFileSync(FILE, `${head},"name":${JSON.stringify(name)},"data":${plain(data ?? {})}}\n`);
  };
}

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function due(kind, name, tool) {
  const found = ACTS.filter(
    (act, i) =>
      act.on === `${kind} ${name}` &&
      (act.always || !shared.done.includes(i)) &&
      (!act.tool || String(tool ?? "").endsWith(act.tool)),
  );
  shared.done.push(...found.map((act) => ACTS.indexOf(act)));
  return found;
}

/** Do what RECORDER_ACTS asks for inside a hook; `change` changes a session. */
function inHook(rec, name, { tool, event, change }) {
  for (const act of due("hook", name, tool)) {
    if (act.do === "throw") {
      rec("act", "throw", act);
      throw new Error(act.message);
    } else if (act.do === "decide") {
      event.effect = act.effect;
      event.message = act.message;
      rec("act", "decide", act);
    } else {
      change(act, event.sessionID);
    }
  }
}

async function setup(ctx) {
  const rec = recorder(shared.instances++);
  rec("setup", "setup", { app: ctx.app, location: ctx.location, options: ctx.options, keys: Object.keys(ctx) });
  // OpenCode 1 calls this too, beside server(), with a context that has
  // neither events nor sessions.
  if (!ctx.session) return;
  const ask = async (kind, name, input, call) => {
    try {
      const result = await call(input);
      // Taken now: the call may answer with an object it goes on changing.
      rec(kind, name, { input, result });
    } catch (error) {
      rec(kind, name, { input, error: String(error?.message ?? error) });
    }
  };
  const session = (id) => ask("answer", "session.get", { sessionID: id }, (i) => ctx.session.get(i));
  const servers = () => ask("answer", "mcp.list", undefined, () => ctx.mcp.list());
  const change = (act, sessionID) => {
    const [name, input] = {
      interrupt: ["interrupt", { sessionID, resume: false }],
      compact: ["compact", { sessionID }],
      remove: ["remove", { sessionID }],
      archive: ["update", { sessionID, archived: true }],
      move: ["move", { sessionID, directory: join(dirname(ctx.location.directory), act.folder ?? "") }],
      switchModel: ["switchModel", { sessionID, model: act.model }],
    }[act.do];
    void ask("act", `session.${name}`, input, (i) => ctx.session[name](i));
  };
  const known = new Set();

  const stop = new AbortController();
  void (async () => {
    for await (const event of ctx.event.subscribe({ signal: stop.signal })) {
      rec("event", event.type, event);
      const sessionID = event.data?.sessionID;
      if (event.type === "session.usage.updated") void session(sessionID);
      for (const act of due("event", event.type)) change(act, sessionID);
    }
  })().catch(() => {});

  for (const name of ["prompt", "context", "compaction", "generate", "title", "retry"]) {
    await ctx.session.hook(name, (event) => {
      rec("hook", `session.${name}`, { event });
      if (!known.has(event.sessionID)) {
        known.add(event.sessionID);
        void session(event.sessionID);
      }
      const provider = event.model?.providerID;
      if (provider && !known.has(provider)) {
        known.add(provider);
        void servers();
        void ask("answer", "integration.connection.active", provider, (id) => ctx.integration.connection.active(id));
        // Long, and only a switch of the model reads it.
        if (ACTS.some((act) => act.do === "switchModel")) {
          void ask("answer", "model.list", undefined, () => ctx.model.list());
        }
      }
      inHook(rec, `session.${name}`, { event, change });
    });
  }
  await ctx.permission.hook("evaluate", (event) => {
    rec("hook", "permission.evaluate", { event });
    inHook(rec, "permission.evaluate", { tool: event.action, event, change });
  });
  for (const name of ["execute.before", "execute.after"]) {
    await ctx.tool.hook(name, (event) => {
      rec("hook", `tool.${name}`, { event });
      inHook(rec, `tool.${name}`, { tool: event.tool, event, change });
    });
  }
  await ctx.mcp.transform((editor) => rec("answer", "mcp.transform", { result: editor.list() }));
  await servers();

  return async () => {
    rec("cleanup", "start");
    await pause(CLEANUP_MS);
    rec("cleanup", "end");
    stop.abort();
  };
}

// The `model` and `provider` of an OpenCode 1 hook are its whole catalogue
// entry; a plugin reads who they are.
const named = ({ model, provider, ...rest }) => ({
  ...rest,
  ...(model && { model: model.id ? { id: model.id, providerID: model.providerID, cost: model.cost } : model }),
  ...(provider && { provider: { source: provider.source, info: { id: provider.info?.id } } }),
});

async function server(input) {
  const rec = recorder(shared.instances++);
  const { directory, worktree, project } = input;
  rec("setup", "server", { directory, worktree, project, keys: Object.keys(input) });
  const hooks = {
    event: async ({ event }) => rec("event", event.type, event),
    config: async (config) => rec("hook", "config", { input: { mcp: config.mcp } }),
    dispose: async () => {
      rec("cleanup", "start");
      await pause(CLEANUP_MS);
      rec("cleanup", "end");
    },
  };
  for (const name of ["chat.message", "chat.params", "permission.ask", "tool.execute.before", "tool.execute.after"]) {
    hooks[name] = async (given, output) => {
      rec("hook", name, { input: named(given), output });
      inHook(rec, name, { tool: given.tool });
    };
  }
  return hooks;
}

export default { id: "recorder", setup, server };
