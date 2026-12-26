// OpenCode 2: takes in its events and hooks in the order they came, decides
// which sessions are this instance's, and queues what runs.mjs reports of
// them (ARCHITECTURE.md, Plugin (OpenCode) > Sessions).

import { execFile } from "node:child_process";
import { promisify } from "node:util";

import { PLUGIN_VERSION, truncateUtf8 } from "../hooks/scripts/core/config.mjs";
import { guarded, within } from "./instance.mjs";
import { Servers } from "./mcp.mjs";
import { baseEvent, messageContent, messageOf, sessionIdOf } from "./payloads.mjs";
import {
  digestOf,
  endOf,
  forgetContent,
  handOver,
  newRun,
  take,
  takeHook,
  taken,
  takePrompt,
  toolBegan,
  toolOver,
} from "./runs.mjs";

// The hooks that say a session is at work here. OpenCode calls each on the
// instance of the session's folder only.
const HOOKS = ["prompt", "context", "compaction", "generate", "title"];

// Of these, the ones of a run. The others are for a call OpenCode makes for
// itself, which can be after a sub-agent's run.
const RUN_HOOKS = new Set(["prompt", "context"]);

// After these a session is over, or put away until somebody comes back to it.
const GONE = new Set(["session.deleted", "session.archived"]);

// How long OpenCode may take over a question. It answers from memory within
// a few milliseconds; the limit keeps one lost answer from holding back
// everything behind it.
export const ANSWER_LIMIT_MS = 2000;

// The same as the Claude Code plugin gives each of its git commands.
const GIT_LIMIT_MS = 500;

// When the server calls a silent session lost, after which it may close it.
export const LOST_AFTER_MS = 30 * 60 * 1000;

// Ingestion takes any context; a path is kept to what a signal's may be long.
const MAX_CONTEXT_BYTES = 256;

const SYSTEMS = { win32: "Windows", darwin: "Darwin" };

const run = promisify(execFile);

async function git(folder, ...args) {
  try {
    // By -C and not by the working directory, where Windows would look for
    // a git.exe first.
    const { stdout } = await run("git", ["-C", folder, ...args], { timeout: GIT_LIMIT_MS, windowsHide: true });
    return stdout.trim() || undefined;
  } catch {
    return undefined;
  }
}

async function gitFields(folder) {
  const [commit, branch, remote] = await Promise.all([
    git(folder, "rev-parse", "--short", "HEAD"),
    git(folder, "branch", "--show-current"),
    git(folder, "remote", "get-url", "origin"),
  ]);
  // The last part alone: a remote's address can hold a password.
  const repo = remote?.split(/[\\/:]/).pop().replace(/\.git$/, "");
  return { git_commit: commit, git_branch: branch, git_repo: repo || undefined };
}

/** OpenCode's answer, or null for an error or none in time. */
async function answerTo(question) {
  try {
    return (await within(question(), ANSWER_LIMIT_MS)) ?? null;
  } catch {
    return null;
  }
}

export class Reporter {
  #ctx;
  #instance;
  // Everything taken in, one after the other.
  #work = Promise.resolve();
  #servers = new Servers();
  #stop = new AbortController();

  constructor(ctx, instance) {
    this.#ctx = ctx;
    this.#instance = instance;
    for (const inherited of instance.inherited?.runs ?? []) {
      // One that has moved on meanwhile is another folder's, which knows more.
      if (instance.sessions.has(inherited.id)) continue;
      instance.sessions.set(inherited.id, { owner: this, info: null, run: inherited });
      this.#takeOver(inherited.id);
    }
  }

  async start() {
    void guarded("listening", () => this.#listen())();
    for (const name of HOOKS) {
      await guarded(`registering ${name}`, () => this.#ctx.session.hook(name, guarded(name, (event) => this.#hooked(name, event))))();
    }
    for (const [name, takeIn] of [["execute.before", toolBegan], ["execute.after", toolOver]]) {
      const called = guarded(name, (event) => this.#called(name, takeIn, event));
      await guarded(`registering ${name}`, () => this.#ctx.tool.hook(name, called))();
    }
    // Called with the servers there are, and again when they change. It
    // could change them: it only reads.
    const read = guarded("reading the MCP servers", (editor) => this.#servers.configure(editor.list()));
    await guarded("registering for the MCP servers", () => this.#ctx.mcp.transform((editor) => void read(editor)))();
  }

  /** Take nothing in any more. Resolves when what was taken in is queued. */
  stop() {
    this.#stop.abort();
    return this.#work;
  }

  /** Resolves when what was taken in up to now is queued. */
  settled() {
    return this.#work;
  }

  /** The sessions to end, for a closing instance. */
  sessions() {
    const at = Date.now();
    return this.#own()
      .filter(({ run }) => run && this.#instance.queue.started(sessionIdOf(run.id)))
      .map(({ run }) => {
        const end = endOf("unloaded", run.started, at);
        return { id: run.id, parent: run.parent, end: { ...baseEvent(run, this.#instance.settings.last, end), ...end.fields } };
      });
  }

  /** What the folder's next instance needs, for a closing one. */
  running({ capture }) {
    const at = Date.now();
    const runs = this.#own()
      .map(({ run }) => run && handOver(run, { capture, at }))
      .filter(Boolean);
    return runs.length > 0 ? { runs } : null;
  }

  /** Let go of every session, once the instance has closed. */
  forget() {
    for (const [id, { owner }] of this.#instance.sessions) if (owner === this) this.#instance.sessions.delete(id);
  }

  #own() {
    return [...this.#instance.sessions.values()].filter(({ owner }) => owner === this);
  }

  /** Do `work` after everything before it. */
  #later(name, work) {
    this.#work = this.#work.then(guarded(name, work));
    return this.#work;
  }

  /** The session is this instance's; work on it waits for what another still has to say of it. */
  #takeOver(id) {
    const told = this.#instance.takeOver(sessionIdOf(id));
    void this.#later("taking a session over", () => told);
  }

  async #listen() {
    for await (const event of this.#ctx.event.subscribe({ signal: this.#stop.signal })) {
      const id = event.data?.sessionID;
      if (!taken(event.type) || this.#instance.sessions.get(id)?.owner !== this) continue;
      // Not awaited: a hook that fires next must not overtake it.
      void this.#later(event.type, () => this.#event(id, event));
    }
  }

  /** Called by OpenCode, which waits: only note what the hook was given. */
  #hooked(name, { sessionID: id, messageID, model, system, prompt }) {
    if (this.#stop.signal.aborted) return;
    const { sessions, settings } = this.#instance;
    const session = sessions.get(id);
    if (session) session.owner = this;
    // Asked now: the answer has to be the state before what comes next.
    else sessions.set(id, { owner: this, info: answerTo(() => this.#ctx.session.get({ sessionID: id })), run: null });
    const capture = settings.last?.capturePrompts;
    // Of a system prompt only the text, not what OpenCode keeps beside it.
    const texts = capture && Array.isArray(system) ? system.map(({ type, text }) => ({ type, text })) : null;
    const said = { id: messageID, message: capture && prompt ? messageOf(prompt) : null };
    const at = Date.now();
    const note = { model: model && { ...model }, system: texts, prompt: said, at };
    this.#takeOver(id);
    void this.#later(name, () => this.#hook(id, name, note, { unique: messageID ?? `${name}/${at}`, at }));
  }

  /** Called by OpenCode around a tool, also one that the code of an `execute` calls. */
  #called(name, takeIn, { sessionID: id, messageID, id: callId, tool, info, codemode, input, status, result, error }) {
    const { sessions, settings } = this.#instance;
    if (this.#stop.signal.aborted || sessions.get(id)?.owner !== this) return;
    const capture = settings.last?.capturePrompts;
    // What a call the model made was given and gave is in OpenCode's events.
    const inside = codemode !== false;
    // Copied: OpenCode goes on using them, and other plugins may change them.
    const copy = (value) => (inside && capture && value ? structuredClone(value) : null);
    const note = {
      message: messageID,
      id: callId,
      tool,
      info: info ? { name: info.name, namespace: info.options?.namespace } : null,
      inside: codemode ?? null,
      digest: inside ? digestOf(input) : null,
      input: copy(input),
      parts: copy(result?.content),
      error: status === "error" ? { type: "failed", message: capture ? error?.message : undefined } : undefined,
      at: Date.now(),
    };
    void this.#later(name, () => this.#tool(id, takeIn, note));
  }

  async #tool(id, takeIn, note) {
    const known = await this.#known(id);
    if (!known) return;
    const { run, settings } = known;
    const { tool, info, at } = note;
    if (this.#servers.mayRun(tool, info)) {
      const answer = await answerTo(() => this.#ctx.mcp.list());
      this.#servers.running(answer?.data ?? []);
    }
    // The note was taken under the settings of the last look.
    if (!settings.capturePrompts) Object.assign(note, { input: null, parts: null, error: note.error && { type: note.error.type } });
    const reports = takeIn(run, note, { settings, servers: this.#servers }) ?? [];
    await this.#report(run, settings, reports, { unique: `${note.message}/${note.id}`, at });
  }

  /**
   * The run of session `id` and the settings of now, or null when there is
   * nobody to report to. What was known is forgotten then: calls made while
   * nobody listens are not to be counted later.
   */
  async #known(id) {
    const { sessions } = this.#instance;
    const settings = await this.#instance.settings.current();
    if (!settings) sessions.delete(id);
    const session = sessions.get(id);
    if (!session) return null;
    if (!session.run) {
      session.run = newRun(id, await session.info, this.#ctx.location.directory);
      // It holds the session's title, which a model writes from the prompt.
      session.info = null;
      if (session.run.parent) session.run.turn = this.#turnOf(session.run.parent);
    }
    if (!settings.capturePrompts) forgetContent(session.run);
    return { run: session.run, settings };
  }

  #turnOf(id) {
    return this.#instance.sessions.get(id)?.run?.turn ?? null;
  }

  async #hook(id, name, note, cause) {
    const known = await this.#known(id);
    if (!known) return;
    const { run, settings } = known;
    // The note was taken under the settings of the last look.
    if (!settings.capturePrompts) Object.assign(note, { system: null, prompt: { ...note.prompt, message: null } });
    // A sub-agent's next run belongs to the turn its parent is in by now.
    if (run.parent && !run.running) run.turn = this.#turnOf(run.parent) ?? run.turn;
    takeHook(run, name, note);
    const provider = note.model?.providerID;
    if (provider && !(provider in run.oauth)) {
      const connection = await answerTo(() => this.#ctx.integration.connection.active(provider));
      run.oauth[provider] = connection?.type === "credential" && connection.method === "oauth";
    }
    if (!run.parent || RUN_HOOKS.has(name)) await this.#ensureStarted(run, settings, cause);
  }

  async #event(id, event) {
    const known = await this.#known(id);
    if (!known) return;
    const { run, settings } = known;
    const parentTurn = run.parent && this.#turnOf(run.parent);
    const reports = take(run, event, { settings, parentTurn, servers: this.#servers });
    await this.#report(run, settings, reports, { unique: event.id, at: event.created });
    if (GONE.has(event.type)) this.#instance.sessions.delete(id);
  }

  /** Queue what `take` or `toolOver` answered to the event or call `unique`, at `at`. */
  async #report(run, settings, reports, { unique, at }) {
    const sessionId = sessionIdOf(run.id);
    const push = ({ fields, content, toolInput, ...report }) => {
      run.lastAt = report.at;
      this.#instance.push({ event: { ...baseEvent(run, settings, report), ...fields }, content, toolInput });
    };
    let opened = false;
    for (const report of reports) {
      if (report.type === "session_end") {
        // Nothing to end where nothing was started.
        if (this.#instance.queue.started(sessionId)) push(report);
        continue;
      }
      // A millisecond before the event, so that a list by time has it first.
      const started = await this.#ensureStarted(run, settings, { unique, at: report.at - 1 });
      opened ||= started;
      if (report.type !== "session_start") push(report);
    }
    // Between its runs a sub-agent's session is open for one event only. The
    // reports of a run's end have ended it already.
    if (opened && run.parent && !run.running && this.#instance.queue.started(sessionId)) push(endOf("subagent_finished", unique, at));
  }

  /** Send a session_start when the server needs one before `unique`. Returns whether it did. */
  async #ensureStarted(run, settings, { unique, at }) {
    const lost = run.lastAt !== null && at - run.lastAt > LOST_AFTER_MS;
    if (this.#instance.queue.started(sessionIdOf(run.id)) && !lost) return false;
    run.git ??= await gitFields(run.folder);
    const prompt = run.parent ? takePrompt(run) : null;
    const servers = this.#servers.shown(process.env, [settings.user, settings.hostname]);
    run.started = unique;
    run.lastAt = at;
    const { name, version } = this.#ctx.app ?? {};
    this.#instance.push({
      event: {
        ...baseEvent(run, settings, { type: "session_start", unique, at, turn: run.turn }),
        model: run.model?.id,
        sensor_version: PLUGIN_VERSION,
        context: {
          telemetry: "plugin",
          // What the framework dimension of the analytics reads.
          frameworks: [version ? `opencode/${version}` : "opencode"],
          opencode_session_id: run.id,
          opencode_version: version,
          entrypoint: name,
          user: settings.user,
          hostname: settings.hostname,
          os: SYSTEMS[process.platform] ?? "Linux",
          arch: process.arch,
          pid: process.pid,
          process_name: "opencode",
          working_dir: truncateUtf8(run.folder, MAX_CONTEXT_BYTES),
          ...run.git,
          mcp_servers: servers.length > 0 ? servers : undefined,
        },
      },
      content: messageContent(prompt?.content, "incoming", at),
    });
    return true;
  }
}
