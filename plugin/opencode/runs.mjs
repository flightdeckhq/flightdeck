// What is known of one OpenCode session while it goes on: its open steps and
// tools, its turn, and the tokens reported of it (ARCHITECTURE.md, Plugin
// (OpenCode) > Events). A run is plain data, because a reload hands it to
// the next instance. Nothing here sends anything: `take` answers with what
// there is to report.

import {
  callFields,
  errorFields,
  least,
  messageOf,
  minus,
  plus,
  promptContent,
  signalFields,
  stepContent,
  tokensIn,
  toolCallFields,
  usageOf,
} from "./payloads.mjs";

// How long the last hook for a call without an event of its own may name the
// tokens nothing else explains. A call that fails uses none, and OpenCode
// does not tell. Ten minutes is what the providers' own SDKs wait for an
// answer at most.
export const ASIDE_LIMIT_MS = 10 * 60 * 1000;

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
    // Per assistant message id, and per message and call id.
    steps: {},
    tools: {},
    // Per permission request, the key of the tool that waits for it.
    asked: {},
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

/** Take in a session hook: `note` is { model, system, at }, `system` null without capture. */
export function takeHook(run, name, { model, system, at }) {
  if (name === "context") {
    run.model = model;
    run.system = system;
  } else if (name === "title" || name === "generate" || name === "compaction") {
    run.aside = { source: name, model, at };
  }
}

const toolKey = (messageID, id) => `${messageID} ${id}`;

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

function toolEnded(run, settings, { data, unique, at }) {
  const key = toolKey(data.assistantMessageID, data.id);
  const tool = run.tools[key];
  // One the plugin did not see begin has no name.
  if (!tool) return [];
  delete run.tools[key];
  const duration = tool.called === null ? null : Math.max(0, at - tool.called - tool.waited);
  const call = { id: data.id, name: tool.name, input: tool.input, duration, parts: data.content, error: data.error };
  const model = run.steps[data.assistantMessageID]?.model ?? run.model;
  return [{ type: "tool_call", unique, at, turn: tool.turn, ...toolCallFields(model, call, settings.capturePrompts) }];
}

// By event type: (run, { data, unique, at, settings, parentTurn }) => reports.
const TAKE = {
  "session.inbox.enqueued": (run, { data: { inboxID, item }, settings }) => {
    const spoken = item.type === "user" || item.type === "synthetic";
    run.inbox[inboxID] = { type: item.type, message: spoken && settings.capturePrompts ? messageOf(item.payload) : null };
  },
  "session.inbox.cancelled": (run, { data }) => {
    delete run.inbox[data.inboxID];
  },
  "session.inbox.delivered": (run, { data: { inboxID }, unique, at }) => {
    const item = run.inbox[inboxID];
    delete run.inbox[inboxID];
    if (!run.parent) run.turn ??= inboxID;
    if (item?.message) run.messages.push(item.message);
    if (item?.type !== "user") return [];
    const fields = { model: run.model?.id };
    return [{ type: "pre_call", unique, at, turn: run.turn, fields, content: item.message && promptContent(run.model, item.message) }];
  },
  "session.execution.started": (run, { parentTurn }) => {
    run.running = true;
    run.failed = false;
    run.turn = run.parent ? parentTurn : null;
  },
  "session.execution.succeeded": over,
  "session.execution.interrupted": over,
  "session.execution.failed": (run, { data, unique, at, settings }) => {
    const { failed, turn, model } = run;
    over(run);
    return failed ? [] : [failure(run, settings, { model, error: data.error, terminal: true, turn, unique, at })];
  },
  "session.step.started": (run, { data, settings }) => {
    // A retry begins the same step again.
    const again = run.steps[data.assistantMessageID]?.content?.messages ?? [];
    const messages = [...again, ...run.messages];
    run.messages = [];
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
  "session.compaction.started": (run, { at }) => {
    run.compacting = { at };
  },
  "session.compaction.ended": compacted,
  "session.compaction.failed": compacted,
  "session.tool.input.started": (run, { data }) => {
    const tool = { name: data.name, turn: run.turn, called: null, input: null, waited: 0, asking: 0, since: 0 };
    run.tools[toolKey(data.assistantMessageID, data.id)] = tool;
  },
  "session.tool.called": (run, { data, at, settings }) => {
    const tool = run.tools[toolKey(data.assistantMessageID, data.id)];
    if (!tool) return;
    tool.called = at;
    if (settings.capturePrompts) tool.input = data.input;
    run.steps[data.assistantMessageID]?.content?.calls.push({ id: data.id, name: tool.name, input: data.input });
  },
  "session.tool.success": (run, { settings, ...event }) => toolEnded(run, settings, event),
  "session.tool.failed": (run, { settings, ...event }) => toolEnded(run, settings, event),
  "permission.asked": (run, { data, at }) => {
    const key = toolKey(data.source?.messageID, data.source?.id);
    const tool = run.tools[key];
    if (!tool) return;
    run.asked[data.id] = key;
    // Calls inside one `execute` can ask at the same time.
    if (tool.asking++ === 0) tool.since = at;
  },
  "permission.replied": (run, { data, at }) => {
    const tool = run.tools[run.asked[data.requestID]];
    delete run.asked[data.requestID];
    if (tool && --tool.asking === 0) tool.waited += at - tool.since;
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

function over(run) {
  run.running = false;
  run.messages = [];
  run.steps = {};
  run.tools = {};
  run.asked = {};
}

function answered(run, { assistantMessageID, text }, type) {
  // A provider that keeps its reasoning to itself sends an empty one.
  if (text) run.steps[assistantMessageID]?.content?.response.push({ type, text });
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

/** The end of a session. */
export const endOf = (reason, unique, at) => ({ type: "session_end", unique, at, fields: { close_reason: "normal_exit", end_reason: reason } });

/** Whether `take` does anything with events of `type`. */
export const taken = (type) => Object.hasOwn(TAKE, type);

/**
 * Take in an event of OpenCode. Returns what there is to report, in order:
 * { type, unique, at, turn, fields, content, toolInput }, `unique` being what
 * the event's id is made from and the last two what Queue.push takes.
 */
export function take(run, { id, type, created, data }, { settings, parentTurn }) {
  return TAKE[type](run, { data, unique: id, at: created, settings, parentTurn }) ?? [];
}
