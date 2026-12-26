// What is known of one OpenCode session while it goes on: its open steps and
// tools, its turn, and the tokens reported of it (ARCHITECTURE.md, Plugin
// (OpenCode) > Events). A run is plain data, because a reload hands it to
// the next instance. Nothing here sends anything: `take` and `toolOver`
// answer with what there is to report.

import { createHash } from "node:crypto";

import {
  callFields,
  errorFields,
  least,
  mcpCallFields,
  messageContent,
  messageOf,
  minus,
  permissionFields,
  plus,
  promptContent,
  signalFields,
  stepContent,
  summaryContent,
  tokensIn,
  toolCallFields,
  usageOf,
} from "./payloads.mjs";

// How long the last hook for a call without an event of its own may name the
// tokens nothing else explains. A call that fails uses none, and OpenCode
// does not tell. Ten minutes is what the providers' own SDKs wait for an
// answer at most.
export const ASIDE_LIMIT_MS = 10 * 60 * 1000;

// OpenCode's tool that runs code the model wrote, which can call tools.
const EXECUTE = "execute";

/** The run of a session OpenCode answered `info` for (null: no answer), seen from `folder`. */
export function newRun(id, info, folder) {
  return {
    id,
    parent: info?.parentID ?? null,
    agent: info?.agent ?? null,
    model: info?.model ?? null,
    folder: info?.location?.directory ?? folder,
    // The part of OpenCode's running total that is reported, or was there
    // before; null until one is known. `total` is the last one heard of.
    totals: info ? usageOf(info) : null,
    total: null,
    turn: null,
    // Between execution.started and its end, and whether an error was reported.
    running: false,
    failed: false,
    // When the open compaction began, and the last hook for a call that
    // OpenCode does not announce, or makes before it announces a compaction:
    // { source, model, at }.
    compacting: null,
    aside: null,
    // Per provider id, whether OpenCode is signed in there with OAuth.
    oauth: {},
    // Content, all of it null or empty while capture is off: what the last
    // context hook showed, what was delivered since the last step began,
    // and per inbox id what waits to be delivered: { type, message }.
    system: null,
    messages: [],
    inbox: {},
    // Of a sub-agent: the last prompt a hook gave it, until a start or a
    // pre_call has carried it ({ id, message }), the id of the one its start
    // carried, and the texts of its last answer.
    prompt: null,
    told: null,
    answer: [],
    // Per assistant message id, and per message and call id.
    steps: {},
    tools: {},
    // The calls only the tool hooks see, made by the code of an `execute`:
    // the open ones by what their event's id is made from, and how many
    // began, per message and call id.
    calls: {},
    begun: {},
    // Per permission request, what waits for the answer.
    asked: {},
    // The names of the MCP servers whose address is not known, once told.
    unresolved: {},
    // Kept by v2.mjs: what the last session_start was made from, when the
    // last event was sent, and the folder's Git state.
    started: null,
    lastAt: null,
    git: null,
  };
}

/** Drop every content of `run`: capture is off. */
export function forgetContent(run) {
  run.system = null;
  run.messages = [];
  for (const item of Object.values(run.inbox)) item.message = null;
  for (const step of Object.values(run.steps)) step.content = null;
  for (const tool of Object.values(run.tools)) tool.input = null;
  if (run.prompt) run.prompt.message = null;
  run.answer = [];
  for (const call of Object.values(run.calls)) {
    call.input = null;
    if (call.ended) Object.assign(call.ended, { parts: null, error: call.ended.error && { type: call.ended.error.type } });
  }
}

/** Whether the call the last such hook was for may still be running. */
const asideRuns = ({ aside }, at) => aside !== null && at - aside.at <= ASIDE_LIMIT_MS;

/** A copy of `run` for the folder's next instance, or null when no model call is running at `at`. */
export function handOver(run, { capture, at }) {
  if (!run.running && !asideRuns(run, at) && !run.compacting) return null;
  const copy = structuredClone(run);
  if (!capture) forgetContent(copy);
  return copy;
}

/** Take in a session hook: `note` is { model, system, prompt, at }, without content when capture is off. */
export function takeHook(run, name, { model, system, prompt, at }) {
  if (name === "context") {
    // A step is about to begin, also of a run that was going on before the
    // plugin saw the session.
    run.running = true;
    run.model = model;
    run.system = system;
  } else if (name === "prompt") {
    if (run.parent) run.prompt = prompt;
  } else {
    run.aside = { source: name, model, at };
  }
}

/** The prompt a sub-agent's start carries, which then has no pre_call. */
export function takePrompt(run) {
  const { prompt } = run;
  run.prompt = null;
  run.told = prompt?.id ?? null;
  return prompt?.message ?? null;
}

const toolKey = (messageID, id) => `${messageID} ${id}`;

/** What tells two calls of one tool apart without keeping their inputs. */
export const digestOf = (input) => createHash("sha256").update(JSON.stringify(input) ?? "").digest("hex");

/** What is left of OpenCode's running total, once nothing announced can explain it. */
function unexplained(run, settings) {
  if (!run.total || run.compacting) return [];
  const { usage, unique, at } = run.total;
  run.total = null;
  const rest = run.totals && minus(usage, run.totals);
  run.totals = usage;
  if (!rest || tokensIn(rest) === 0) return [];
  const { source, model } = asideRuns(run, at) ? run.aside : { model: run.model };
  run.aside = null;
  return [{ type: "post_call", unique, at, turn: run.turn, fields: callFields(run, settings, { model, usage: rest, querySource: source }) }];
}

/**
 * The part of a compaction's `usage` that is not reported yet. OpenCode moves
 * the total before it says that a compaction is over, and names the tokens of
 * a summary made in the background again when it uses it.
 */
function unreported(run, usage) {
  if (!run.totals) return usage;
  const moved = minus(run.total?.usage ?? run.totals, run.totals);
  return moved ? least(usage, moved) : usage;
}

/** Count tokens that are about to be reported. */
function spend(run, usage) {
  if (run.totals) run.totals = plus(run.totals, usage);
}

function stepEnded(run, settings, { step, data, unique, at }) {
  const usage = data.tokens ? usageOf(data) : null;
  if (usage) spend(run, usage);
  const cut = data.error !== undefined && !data.rawFinish;
  const latency = Math.max(0, (step.streamed ?? at) - step.started);
  const ttft = step.firstToken === null ? undefined : Math.max(0, step.firstToken - step.started);
  const streaming =
    ttft === undefined && !data.error
      ? undefined
      : { ttft_ms: ttft, final_outcome: cut ? "aborted" : "completed", ...(cut && { abort_reason: "client_aborted" }) };
  const fields = callFields(run, settings, {
    model: step.model,
    usage,
    latency,
    streaming,
    stopReason: data.rawFinish ?? data.finish,
    serviceTier: data.native?.serviceTier,
  });
  return { type: "post_call", unique, at, turn: step.turn, fields, ...(step.content && stepContent(step.model, step.content)) };
}

function failure(run, settings, { model, error, usage = null, latency, terminal, attempt, turn, unique, at }) {
  if (usage) spend(run, usage);
  return { type: "llm_error", unique, at, turn, ...errorFields(run, settings, { model, error, usage, latency, terminal, attempt }) };
}

/** The reports of a tool call that ended, and before it that its server's address is not known. */
function callEnded(run, model, call, { unique, at, turn, settings, servers }) {
  const server = servers.of(call.name, call.info);
  if (!server) return [{ type: "tool_call", unique, at, turn, ...toolCallFields(model, call, settings.capturePrompts) }];
  const report = { type: "mcp_tool_call", unique, at, turn, ...mcpCallFields(server, call, settings.capturePrompts) };
  if (server.known || run.unresolved[server.name]) return [report];
  run.unresolved[server.name] = true;
  const data = { server_name: server.name, tool_name: server.tool, source: "unknown" };
  return [{ type: "session_signal", unique, at, turn, fields: signalFields("mcp_server_unresolved", data) }, report];
}

const modelOf = (run, messageID) => run.steps[messageID]?.model ?? run.model;

function toolEnded(run, { data, unique, at, settings, servers }) {
  const key = toolKey(data.assistantMessageID, data.id);
  const tool = run.tools[key];
  // One the plugin did not see begin has no name.
  if (!tool) return [];
  delete run.tools[key];
  const { name, info, input, turn } = tool;
  // What the hooks said of this very call, when they did not say it was one.
  for (const [open, { message, id, tool: called }] of Object.entries(run.calls)) {
    if (message === data.assistantMessageID && id === data.id && called === name) delete run.calls[open];
  }
  const cut = name === EXECUTE && !executing(run, data.assistantMessageID) ? cutShort(run, { data, at, settings, servers }) : [];
  const duration = tool.called === null ? null : Math.max(0, at - tool.called - tool.waited);
  const call = { id: data.id, name, info, input, duration, parts: data.content, error: data.error };
  return [...cut, ...callEnded(run, modelOf(run, data.assistantMessageID), call, { unique, at, turn, settings, servers })];
}

// ---------------------------------------------------------------------
// Calls made by the code of an `execute`, which only the tool hooks see.
// ---------------------------------------------------------------------

/** Whether an `execute` of this message is running. */
const executing = (run, messageID) =>
  Object.entries(run.tools).some(([key, { name }]) => name === EXECUTE && key.startsWith(`${messageID} `));

/** Whether a call without word from the hook is made by an `execute`: no event gave its id to another tool. */
function isInside(run, { message, id }) {
  const named = run.tools[toolKey(message, id)]?.name ?? EXECUTE;
  return named === EXECUTE && executing(run, message);
}

/** The key of the oldest open call `match` is true for, one with this input before any other. */
function openCall(run, digest, match) {
  const open = Object.entries(run.calls).filter(([, call]) => !call.ended && match(call));
  return (open.find(([, call]) => call.digest === digest) ?? open[0])?.[0];
}

/** What there is to report of the call `key`, which has ended. */
function insideEnded(run, key, { settings, servers }) {
  const { message, id, tool, info, input, turn, began, waited, ended } = run.calls[key];
  delete run.calls[key];
  const duration = began === null ? null : Math.max(0, ended.at - began - waited);
  const call = { id, name: tool, info, input, duration, parts: ended.parts, error: ended.error };
  return callEnded(run, modelOf(run, message), call, { unique: key, at: ended.at, turn, settings, servers });
}

/**
 * The calls that are left when the last `execute` of their message ends: open
 * ones, whose end no hook tells of, and ones whose question has no answer yet.
 */
function cutShort(run, { data, at, settings, servers }) {
  const said = data.metadata?.toolCalls ?? [];
  const reports = [];
  for (const [key, call] of Object.entries(run.calls)) {
    // One that an event named is no call of an `execute`.
    if (call.message !== data.assistantMessageID || run.tools[toolKey(call.message, call.id)]) continue;
    const cut =
      data.error?.type === "aborted" || said.some(({ input, status }) => status === "interrupted" && digestOf(input) === call.digest);
    call.ended ??= { at, parts: null, error: { type: cut ? "aborted" : "refused" } };
    if (call.since !== null) call.waited += call.ended.at - call.since;
    reports.push(...insideEnded(run, key, { settings, servers }));
  }
  return reports;
}

/**
 * Take in that a tool begins: `note` is what the hook said, { message, id,
 * tool, info, inside, input, digest, at }; `info` and `inside` are null
 * before OpenCode 2.4.0, `input` without capture.
 */
export function toolBegan(run, { message, id, tool, info, inside, input, digest, at }) {
  const key = toolKey(message, id);
  if (run.tools[key]?.name === tool) run.tools[key].info = info;
  if (inside === false || tool === EXECUTE) return;
  const n = run.begun[key] ?? 0;
  run.begun[key] = n + 1;
  run.calls[`${message}/${id}/${n}`] = { message, id, tool, info, digest, input, turn: run.turn, began: at, waited: 0, since: null, ended: null };
}

/**
 * Take in that a tool ended: `note` as above, with { parts, error }. Returns
 * what there is to report as `take` does: nothing for a call that OpenCode's
 * events tell of, and later for one whose question has no answer yet.
 */
export function toolOver(run, note, { settings, servers }) {
  const { message, id, tool, inside, digest, at, parts, error } = note;
  if (inside === false || tool === EXECUTE) return [];
  const find = () => openCall(run, digest, (call) => call.message === message && call.id === id && call.tool === tool);
  // It began before the plugin was there to see it.
  if (!find()) toolBegan(run, { ...note, at: null });
  const key = find();
  if (!(inside ?? isInside(run, note))) {
    delete run.calls[key];
    return [];
  }
  const call = run.calls[key];
  call.ended = { at, parts, error };
  return call.since === null ? insideEnded(run, key, { settings, servers }) : [];
}

// By event type: (run, { data, unique, at, settings, parentTurn, servers }) => reports.
const TAKE = {
  "session.inbox.enqueued": (run, { data: { inboxID, item }, settings }) => {
    const spoken = item.type === "user" || item.type === "synthetic";
    run.inbox[inboxID] = { type: item.type, message: spoken && settings.capturePrompts ? messageOf(item.payload) : null };
  },
  "session.inbox.cancelled": (run, { data }) => {
    delete run.inbox[data.inboxID];
    if (data.inboxID === run.prompt?.id) run.prompt = null;
  },
  "session.inbox.delivered": (run, { data: { inboxID }, unique, at }) => {
    const item = run.inbox[inboxID];
    delete run.inbox[inboxID];
    if (!run.parent) run.turn ??= inboxID;
    if (item?.message) run.messages.push(item.message);
    if (item?.type !== "user" || inboxID === run.told) return [];
    if (inboxID === run.prompt?.id) run.prompt = null;
    const fields = { model: run.model?.id };
    return [{ type: "pre_call", unique, at, turn: run.turn, fields, content: item.message && promptContent(run.model, item.message) }];
  },
  "session.execution.started": (run, { unique, at, parentTurn }) => {
    run.running = true;
    run.failed = false;
    run.turn = run.parent ? parentTurn : null;
    // Its session is open while it works, also when the hook that came first
    // found it still open from the run before.
    return run.parent ? [{ type: "session_start", unique, at }] : [];
  },
  "session.execution.succeeded": (run, { unique, at }) => {
    const { answer } = run;
    over(run);
    return run.parent ? [endOf("subagent_finished", unique, at, answer.join("\n\n"))] : [];
  },
  "session.execution.interrupted": (run, { unique, at }) => {
    over(run);
    return run.parent ? [endOf("interrupted", unique, at)] : [];
  },
  "session.execution.failed": (run, { data, unique, at, settings }) => {
    const { failed, turn, model } = run;
    over(run);
    return [
      ...(failed ? [] : [failure(run, settings, { model, error: data.error, terminal: true, turn, unique, at })]),
      ...(run.parent ? [endOf("subagent_finished", unique, at)] : []),
    ];
  },
  "session.step.started": (run, { data, settings }) => {
    // A retry begins the same step again.
    const again = run.steps[data.assistantMessageID]?.content?.messages ?? [];
    const messages = [...again, ...run.messages];
    run.messages = [];
    run.answer = [];
    run.steps[data.assistantMessageID] = {
      model: data.model,
      turn: run.turn,
      started: data.started,
      firstToken: null,
      streamed: null,
      content: settings.capturePrompts ? { system: run.system, messages, response: [], calls: [] } : null,
    };
  },
  "session.step.first-token": (run, { data, at }) => {
    const step = run.steps[data.assistantMessageID];
    if (step) step.firstToken = at;
  },
  "session.step.streamed": (run, { data, at }) => {
    const step = run.steps[data.assistantMessageID];
    if (step) step.streamed = at;
  },
  "session.reasoning.ended": (run, { data }) => answered(run, data, "reasoning"),
  "session.text.ended": (run, { data }) => answered(run, data, "text"),
  "session.step.ended": (run, { data, unique, at, settings }) => {
    const step = run.steps[data.assistantMessageID];
    delete run.steps[data.assistantMessageID];
    return step ? [stepEnded(run, settings, { step, data, unique, at })] : [];
  },
  "session.step.failed": (run, { data, unique, at, settings }) => {
    const step = run.steps[data.assistantMessageID];
    delete run.steps[data.assistantMessageID];
    if (!step) return [];
    run.failed = true;
    if (data.error?.type === "aborted") return [stepEnded(run, settings, { step, data, unique, at })];
    const usage = data.tokens ? usageOf(data) : null;
    const latency = Math.max(0, at - step.started);
    return [failure(run, settings, { model: step.model, error: data.error, usage, latency, terminal: true, turn: step.turn, unique, at })];
  },
  "session.retry.scheduled": (run, { data, unique, at, settings }) => {
    const step = run.steps[data.assistantMessageID];
    // OpenCode gives the number of the attempt to come.
    const attempt = Number.isInteger(data.attempt) && data.attempt > 1 ? data.attempt - 1 : undefined;
    const latency = step && Math.max(0, at - step.started);
    return [failure(run, settings, { model: step?.model ?? run.model, error: data.error, latency, terminal: false, attempt, turn: step?.turn ?? run.turn, unique, at })];
  },
  "session.usage.updated": (run, { data, unique, at, settings }) => {
    run.total = { usage: usageOf(data), unique, at };
    return unexplained(run, settings);
  },
  "session.compaction.started": (run, { data, unique, at }) => {
    run.compacting = { at };
    const fields = signalFields("context_compaction_started", { trigger: data.reason });
    return [{ type: "session_signal", unique, at, turn: run.turn, fields }];
  },
  "session.compaction.ended": (run, event) => {
    const { data, unique, at, settings } = event;
    const fields = signalFields("context_compacted", { trigger: data.reason });
    const content = settings.capturePrompts ? summaryContent(data.text) : null;
    return [...compacted(run, event), { type: "session_signal", unique, at, turn: run.turn, fields, content }];
  },
  "session.compaction.failed": compacted,
  "session.tool.input.started": (run, { data }) => {
    const tool = { name: data.name, info: null, turn: run.turn, called: null, input: null, waited: 0, asking: 0, since: 0 };
    run.tools[toolKey(data.assistantMessageID, data.id)] = tool;
  },
  "session.tool.called": (run, { data, at, settings }) => {
    const tool = run.tools[toolKey(data.assistantMessageID, data.id)];
    if (!tool) return;
    tool.called = at;
    if (settings.capturePrompts) tool.input = data.input;
    run.steps[data.assistantMessageID]?.content?.calls.push({ id: data.id, name: tool.name, input: data.input });
  },
  "session.tool.success": toolEnded,
  "session.tool.failed": toolEnded,
  "permission.asked": (run, { data, unique, at, servers }) => {
    const { messageID, id } = data.source ?? {};
    const toolId = toolKey(messageID, id);
    const tool = run.tools[toolId];
    // Calls inside one `execute` can ask at the same time.
    if (tool && tool.asking++ === 0) tool.since = at;
    // The question of a call inside names the `execute`, and the call's tool
    // as the action. Of two such calls the one with the input asks.
    const inside = tool?.name === EXECUTE && data.action !== EXECUTE;
    const callId =
      inside &&
      openCall(run, digestOf(data.metadata?.input), (c) => c.message === messageID && c.tool === data.action && c.since === null);
    const call = callId ? run.calls[callId] : null;
    if (call) call.since = at;
    const name = tool && !inside ? tool.name : data.action;
    const server = servers.of(name, (inside ? call : tool)?.info ?? null);
    const about = { tool_name: server?.tool ?? name, mcp_server: server?.name };
    const builtIn = !server && !inside;
    run.asked[data.id] = { tool: toolId, call: call && callId, id: call?.id ?? id, about, builtIn };
    return [
      { type: "session_signal", unique, at, turn: tool?.turn ?? run.turn, ...permissionFields("permission_requested", about, builtIn && tool?.input) },
    ];
  },
  "permission.replied": (run, { data, unique, at, settings, servers }) => {
    const asked = run.asked[data.requestID];
    if (!asked) return [];
    delete run.asked[data.requestID];
    const tool = run.tools[asked.tool];
    if (tool && --tool.asking === 0) tool.waited += at - tool.since;
    const reports = [];
    if (data.reply === "reject") {
      const about = { ...asked.about, tool_use_id: asked.id };
      const fields = permissionFields("permission_denied", about, asked.builtIn && tool?.input);
      reports.push({ type: "session_signal", unique, at, turn: tool?.turn ?? run.turn, ...fields });
    }
    const call = run.calls[asked.call];
    if (call) {
      call.waited += at - call.since;
      call.since = null;
      // The hook that ends a call can come before the event with the answer.
      if (call.ended) reports.push(...insideEnded(run, asked.call, { settings, servers }));
    }
    return reports;
  },
  "session.model.selected": (run, { data: { model, previous }, unique, at }) => {
    run.model = model;
    if (model.id === previous?.id && model.providerID === previous?.providerID) return [];
    const fields = signalFields("model_switched", { from_model: previous?.id, to_model: model.id }, model.id);
    return [{ type: "session_signal", unique, at, turn: run.turn, fields }];
  },
  "session.moved": (run, { data, unique, at }) => {
    const from = run.folder;
    run.folder = data.location.directory;
    run.git = null;
    const fields = signalFields("cwd_changed", { old_cwd: from, new_cwd: run.folder });
    return [{ type: "session_signal", unique, at, turn: run.turn, fields }];
  },
  "session.deleted": (run, { unique, at }) => [endOf("deleted", unique, at)],
  "session.archived": (run, { unique, at }) => [endOf("archived", unique, at)],
};

/** A run of the session ended. */
function over(run) {
  run.running = false;
  run.messages = [];
  run.answer = [];
  run.steps = {};
  run.tools = {};
  run.calls = {};
  run.begun = {};
  run.asked = {};
}

function answered(run, { assistantMessageID, text }, type) {
  const content = run.steps[assistantMessageID]?.content;
  // A provider that keeps its reasoning to itself sends an empty one.
  if (!text || !content) return;
  content.response.push({ type, text });
  if (run.parent && type === "text") run.answer.push(text);
}

function compacted(run, { data, unique, at, settings }) {
  const open = run.compacting;
  run.compacting = null;
  if (run.aside?.source === "compaction") run.aside = null;
  // One the plugin did not see begin is in the running total by now.
  if (!open) return [];
  const usage = unreported(run, usageOf(data));
  if (tokensIn(usage) === 0) return unexplained(run, settings);
  spend(run, usage);
  const call = { model: data.model ?? run.model, usage, querySource: "compaction", latency: Math.max(0, at - open.at) };
  return [{ type: "post_call", unique, at, turn: run.turn, fields: callFields(run, settings, call) }, ...unexplained(run, settings)];
}

/** The end of a session, for a sub-agent's with its `answer`. */
export const endOf = (reason, unique, at, answer) => ({
  type: "session_end",
  unique,
  at,
  fields: { close_reason: "normal_exit", end_reason: reason },
  content: messageContent(answer, "outgoing", at),
});

/** Whether `take` does anything with events of `type`. */
export const taken = (type) => Object.hasOwn(TAKE, type);

/**
 * Take in an event of OpenCode. Returns what there is to report, in order:
 * { type, unique, at, turn, fields, content, toolInput }, `unique` being what
 * the event's id is made from and the last two what Queue.push takes. A
 * session_start has only the first three: a session that is not open starts
 * there. `servers` are the folder's MCP servers (mcp.mjs).
 */
export function take(run, { id, type, created, data }, { settings, parentTurn, servers }) {
  return TAKE[type](run, { data, unique: id, at: created, settings, parentTurn, servers }) ?? [];
}
