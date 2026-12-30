// What OpenCode said, as Flightdeck events (ARCHITECTURE.md, Plugin
// (OpenCode) > Sessions, Events). Nothing here remembers or sends anything.

import { deriveAgentId, NAMESPACE_FLIGHTDECK, trimRole } from "../hooks/scripts/agent_id.mjs";
import { boundedIdentity, boundedToken, MAX_MCP_IDENTITY_BYTES, truncateUtf8 } from "../hooks/scripts/core/config.mjs";
import { withTruncated } from "../hooks/scripts/core/cut.mjs";
import { cutValue, signalContent, toolInputData } from "../hooks/scripts/core/signal_data.mjs";
import { subagentMessageFields } from "../hooks/scripts/core/subagent_message.mjs";
import { boundToolOutput, buildToolErrorBlock, sanitizeToolInput } from "../hooks/scripts/core/tool_content.mjs";
import { uuid5 } from "../hooks/scripts/uuid5.mjs";

const AGENT_NAME = "OpenCode";

/** The name in the ids, and the client type, flavor and framework. */
const OPENCODE = "opencode";

// The role of a sub-agent OpenCode names no agent for: the server wants a
// role with every parent.
const UNNAMED_ROLE = "subagent";

// Ingestion's bound on a role, there in characters.
const MAX_ROLE_BYTES = 256;

// How much of a provider's error message is kept, the length the Python
// sensor and the Claude Code plugin keep.
const ERROR_TEXT_MAX_CHARS = 200;

export const sessionIdOf = (id) => uuid5(NAMESPACE_FLIGHTDECK, `flightdeck://${OPENCODE}/session/${id}`);

/** The id of the event of `type` that `unique` caused in OpenCode's session `id`. */
export const eventIdOf = (id, unique, type) =>
  uuid5(NAMESPACE_FLIGHTDECK, `flightdeck://${OPENCODE}/event/${id}/${unique}/${type}`);

/** The fields every event of a session has. `run` is what runs.mjs knows of it. */
export function baseEvent(run, { user, hostname, flavor }, { type, unique, at, turn = null }) {
  const name = `${user}@${hostname}`;
  const role = run.parent ? trimRole(truncateUtf8(run.agent ?? "", MAX_ROLE_BYTES)) || UNNAMED_ROLE : null;
  const identity = { agent_type: "coding", user, hostname, client_type: OPENCODE };
  return {
    id: eventIdOf(run.id, unique, type),
    session_id: sessionIdOf(run.id),
    event_type: type,
    timestamp: new Date(at).toISOString(),
    ...identity,
    agent_id: deriveAgentId({ ...identity, agent_name: name, agent_role: role }),
    agent_name: role ? `${name}/${role}` : name,
    host: hostname,
    flavor,
    framework: OPENCODE,
    ...(role && { parent_session_id: sessionIdOf(run.parent), agent_role: role }),
    ...(turn && { turn_id: turn }),
    has_content: false,
    content: null,
  };
}

// ---------------------------------------------------------------------
// Tokens. OpenCode counts the cache beside the input, and reasoning beside
// the output.
// ---------------------------------------------------------------------

const count = (value) => (Number.isFinite(value) && value > 0 ? Math.round(value) : 0);

/** OpenCode's `tokens` and `cost`, flat. */
export const usageOf = ({ tokens, cost }) => ({
  input: count(tokens?.input),
  output: count(tokens?.output),
  reasoning: count(tokens?.reasoning),
  read: count(tokens?.cache?.read),
  write: count(tokens?.cache?.write),
  cost: Number.isFinite(cost) && cost > 0 ? cost : 0,
});

const TOKEN_KINDS = ["input", "output", "reasoning", "read", "write"];

export const tokensIn = (usage) => TOKEN_KINDS.reduce((sum, kind) => sum + usage[kind], 0);

export const plus = (a, b) => Object.fromEntries(Object.keys(a).map((key) => [key, a[key] + b[key]]));

/** `a` less `b`, or null when any count went down. */
export function minus(a, b) {
  const rest = Object.fromEntries(Object.keys(a).map((key) => [key, a[key] - b[key]]));
  // Sums of prices leave a trace in the last digits.
  rest.cost = Math.max(0, Number(rest.cost.toFixed(12)));
  return TOKEN_KINDS.some((kind) => rest[kind] < 0) ? null : rest;
}

/** The smaller of `a` and `b`, count by count. */
export const least = (a, b) => Object.fromEntries(Object.keys(a).map((key) => [key, Math.min(a[key], b[key])]));

const costFields = ({ cost }) => (cost > 0 ? { cost_reported: cost, cost_source: "agent" } : {});

// ---------------------------------------------------------------------
// Who served a call, and how it is paid.
// ---------------------------------------------------------------------

// OpenCode's provider ids that name a model's vendor. For any other the
// server goes by the model id.
const VENDORS = new Set(["anthropic", "openai", "google", "xai", "mistral", "deepseek"]);
// Provider ids with another name in Flightdeck.
const PLATFORMS = new Map([
  ["amazon-bedrock", "bedrock"],
  ["google-vertex", "vertex"],
  ["google-vertex-anthropic", "vertex"],
  ["google", "gemini-api"],
]);
const MAX_PLATFORM_CHARS = 253;

const BILLING_MODES = new Set(["metered", "subscription", "local"]);
const PLANS = new Set(["github-copilot", "claude-agent"]);
const LOGINS = new Set(["openai", "anthropic", "google", "xai"]);
const LOCAL = new Set(["ollama", "lmstudio", "vllm"]);

/** `oauth` holds, per provider id, whether OpenCode is signed in there. */
export function billingMode(provider, oauth, saved) {
  if (BILLING_MODES.has(saved)) return saved;
  if (PLANS.has(provider) || (LOGINS.has(provider) && oauth[provider])) return "subscription";
  return LOCAL.has(provider) ? "local" : "metered";
}

/** The fields of a post_call. `usage` is null when OpenCode gave none. */
export function callFields(run, settings, { model, usage, querySource, latency, streaming, stopReason, serviceTier }) {
  const provider = model?.providerID;
  const variant = model?.variant;
  return {
    model: model?.id,
    model_requested: model?.id,
    provider: VENDORS.has(provider) ? provider : undefined,
    provider_metadata: {
      platform: PLATFORMS.get(provider) ?? provider?.slice(0, MAX_PLATFORM_CHARS),
      query_source: querySource,
    },
    billing_mode: billingMode(provider, run.oauth, settings.billingMode),
    ...(usage && {
      tokens_input: usage.input + usage.read + usage.write,
      tokens_output: usage.output + usage.reasoning,
      tokens_total: tokensIn(usage),
      tokens_reasoning: usage.reasoning,
      tokens_cache_read: usage.read,
      tokens_cache_creation: usage.write,
      ...costFields(usage),
    }),
    tokens_used_session: run.totals ? tokensIn(run.totals) : undefined,
    latency_ms: latency,
    streaming,
    stop_reason: stopReason,
    effort: variant && variant !== "default" ? variant : undefined,
    service_tier: serviceTier,
  };
}

// ---------------------------------------------------------------------
// Errors.
// ---------------------------------------------------------------------

const ERROR_TYPES = new Map([
  ["provider.rate-limit", "rate_limit"],
  ["provider.quota", "quota_exceeded"],
  ["provider.auth", "authentication"],
  ["provider.content-filter", "content_filter"],
  ["provider.no-route", "not_found"],
  ["provider.timeout", "timeout"],
]);
const RETRYABLE = new Set(["rate_limit", "overloaded", "api_error", "timeout"]);
// How providers say that the input is too long.
const TOO_LONG = /context[ _-]?(length|window|limit|overflow)|prompt is too long|too many (input )?tokens|maximum context/i;

export function errorTypeOf({ type, status, message }) {
  if (ERROR_TYPES.has(type)) return ERROR_TYPES.get(type);
  if (type === "provider.invalid-request") {
    if (TOO_LONG.test(message ?? "")) return "context_overflow";
    return status === 413 ? "request_too_large" : "invalid_request";
  }
  if (status === 529) return "overloaded";
  return status >= 500 || type === "provider.internal" ? "api_error" : "other";
}

/**
 * The fields of an llm_error, and what is laid over them while prompts are
 * captured. Of `error` only the message is content; its response body is
 * not sent at all.
 */
export function errorFields(run, settings, { model, error, usage, latency, terminal, attempt }) {
  const provider = model?.providerID;
  const type = errorTypeOf(error ?? {});
  const block = {
    error_type: type,
    provider: provider ?? "unknown",
    http_status: Number.isInteger(error?.status) ? error.status : null,
    provider_error_code: error?.type ?? "unknown",
    error_message: `${AGENT_NAME} API error`,
    request_id: null,
    retry_after: null,
    is_retryable: RETRYABLE.has(type),
    ...(usage && {
      partial_tokens_input: usage.input + usage.read + usage.write,
      partial_tokens_output: usage.output + usage.reasoning,
    }),
  };
  const text = typeof error?.message === "string" ? error.message.trim().split(/[\r\n]/, 1)[0] : "";
  const said = text.length > ERROR_TEXT_MAX_CHARS ? `${text.slice(0, ERROR_TEXT_MAX_CHARS - 3)}...` : text;
  return {
    fields: {
      model: model?.id,
      billing_mode: billingMode(provider, run.oauth, settings.billingMode),
      ...(usage && { ...costFields(usage), tokens_used_session: run.totals ? tokensIn(run.totals) : undefined }),
      latency_ms: latency,
      terminal,
      retry_attempt: attempt,
      error: block,
    },
    content: said ? { error: { ...block, error_message: `${block.error_message}: ${said}` } } : null,
  };
}

// ---------------------------------------------------------------------
// Content.
// ---------------------------------------------------------------------

const contentOf = (model, { system = null, messages = [], tools = [], response = [] }) => ({
  provider: OPENCODE,
  model: model?.id ?? "",
  system,
  messages,
  tools,
  response,
});

/** A prompt or a sub-agent's result, from an item of OpenCode's inbox. Files by name and type only. */
export function messageOf({ text = "", files = [] }) {
  if (files.length === 0) return { role: "user", content: text };
  return {
    role: "user",
    content: [{ type: "text", text }, ...files.map(({ name, mime }) => ({ type: "file", name, mime }))],
  };
}

export const promptContent = (model, message) => ({ has_content: true, content: contentOf(model, { messages: [message] }) });

/**
 * A step's content without what the model asked its tools (`content`), and
 * with it (`toolInput`).
 */
export function stepContent(model, { system, messages, response, calls }) {
  const withTools = (tools) => ({ has_content: true, content: contentOf(model, { system, messages, tools, response }) });
  const bare = calls.map(({ id, name }) => ({ type: "tool_use", id, name }));
  return {
    content: withTools(bare),
    toolInput: calls.length > 0 ? withTools(calls.map(({ input }, i) => ({ ...bare[i], input }))) : null,
  };
}

/** A sub-agent's prompt (`incoming`) or answer (`outgoing`), laid over its session's start or end. */
export const messageContent = (body, direction, at) =>
  body ? subagentMessageFields(body, direction, new Date(at).toISOString()) : null;

/** A compaction's summary, laid over its signal. */
export const summaryContent = (text) =>
  text ? { has_content: true, content: signalContent({ compact_summary: text }) } : null;

/** OpenCode's input under the names of the shared whitelist. */
function sharedNames(input) {
  if (!input || typeof input !== "object") return null;
  const { path, filePath, code, ...rest } = input;
  return { ...rest, file_path: input.file_path ?? filePath ?? path, command: input.command ?? code };
}

/** What a tool returned: its text when it is only text, else OpenCode's list of parts. */
function outputOf(parts) {
  if (!Array.isArray(parts) || parts.length === 0) return null;
  const text = parts.every((part) => part?.type === "text");
  const { content, truncated } = boundToolOutput(text ? parts.map((part) => part.text).join("\n") : parts);
  return withTruncated({ type: "tool_result", content }, truncated ?? []);
}

const toolUseId = (id) => boundedToken(id, MAX_MCP_IDENTITY_BYTES) ?? undefined;

/** The error block of a failed call, with its text only for `text`; no field for a call that went well. */
const failureFields = (error, text) =>
  error && { error: buildToolErrorBlock({ error: error.message, is_interrupt: error.type === "aborted" }, text, AGENT_NAME) };

/** `fields` to lay over a call while tool inputs are captured, or null for none. */
const anyOf = (fields) => (Object.keys(fields).length > 0 ? fields : null);

/** The fields of a tool_call, and what is laid over them with content. */
export function toolCallFields(model, { id, name, input, duration, parts, error }, capture) {
  const fields = {
    model: model?.id,
    tool_name: name,
    tool_input: null,
    tool_use_id: toolUseId(id),
    is_subagent_call: name === "subagent",
    latency_ms: duration,
    duration_ms: duration,
    ...failureFields(error, false),
  };
  if (!capture) return { fields, content: null, toolInput: null };
  const output = outputOf(parts);
  const safe = sanitizeToolInput(sharedNames(input));
  const use = { type: "tool_use", name };
  const over = (tool) => ({ has_content: true, content: contentOf(model, { tools: [tool], response: output ? [output] : [] }) });
  const toolInput = {
    ...failureFields(error, true),
    ...(safe && { tool_input: JSON.stringify(safe.input), ...over(withTruncated({ ...use, input: safe.input }, safe.truncated)) }),
  };
  return { fields, content: output && over(use), toolInput: anyOf(toolInput) };
}

/** The same of an mcp_tool_call to `server`, as Servers.of() gives it. */
export function mcpCallFields(server, { id, input, duration, parts, error }, capture) {
  const fields = {
    server_name: boundedIdentity(server.name),
    transport: server.transport,
    tool_name: boundedIdentity(server.tool),
    duration_ms: duration,
    tool_use_id: toolUseId(id),
    ...failureFields(error, false),
  };
  if (!capture) return { fields, content: null, toolInput: null };
  const output = Array.isArray(parts) && parts.length > 0 ? { content: parts } : null;
  // The worker keeps both in columns of their own; `response` is empty
  // because every stored content has one.
  const over = (asked) => ({
    has_content: true,
    content: { provider: "mcp", model: fields.server_name, system: null, messages: [], tools: null, response: {}, input: null, tool_input: asked, tool_output: output },
  });
  return { fields, content: output && over(null), toolInput: anyOf({ ...failureFields(error, true), ...(input && over(input)) }) };
}

// ---------------------------------------------------------------------
// Signals.
// ---------------------------------------------------------------------

/**
 * Every signal this plugin sends: the keys of its signal_data, and whether a
 * built-in tool's input can stand beside them. A new signal or key is added
 * to tests/fixtures/session_signals.json first (ARCHITECTURE.md,
 * session_signal): the worker drops a tool's input from the signals marked
 * there when a run's capture is off.
 */
export const SIGNALS = {
  context_compaction_started: { keys: ["trigger"], toolInput: false },
  context_compacted: { keys: ["trigger"], toolInput: false },
  model_switched: { keys: ["from_model", "to_model"], toolInput: false },
  permission_requested: { keys: ["tool_name", "mcp_server"], toolInput: true },
  permission_denied: { keys: ["tool_name", "mcp_server", "tool_use_id"], toolInput: true },
  cwd_changed: { keys: ["old_cwd", "new_cwd"], toolInput: false },
  mcp_server_unresolved: { keys: ["server_name", "tool_name", "source"], toolInput: false },
};

/**
 * The report of a session_signal. Every one is made here, so that none holds
 * a key SIGNALS does not list: what else is in `data` is left out. `input` is
 * a built-in tool's, for a signal that can hold one.
 */
export function signalOf(signal, { unique, at, turn }, data, { model, content, input } = {}) {
  const { keys, toolInput } = SIGNALS[signal];
  const values = keys.map((key) => [key, cutValue(data[key])]).filter(([, value]) => value !== undefined);
  const signalData = Object.fromEntries(values);
  const asked = toolInput ? anyOf(toolInputData(sharedNames(input))) : null;
  return {
    type: "session_signal",
    unique,
    at,
    turn,
    fields: { signal, signal_data: signalData, model },
    content,
    toolInput: asked && { signal_data: { ...signalData, ...asked } },
  };
}
