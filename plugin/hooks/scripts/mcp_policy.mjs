// MCP Protection Policy plugin helper.
//
// Imported by the Claude Code binding (claude_code/) from three hook branches:
//
//   * SessionStart — readSessionPolicyCache + fetchPolicies +
//     writeSessionPolicyCache, then
//     classifyServer per declared MCP server to emit
//     policy_mcp_warn / policy_mcp_block events for non-allow
//     decisions at session boot.
//   * PreToolUse — readSessionPolicyCache + classifyServer to
//     decide allow / deny / ask for each mcp__<server>__<tool>
//     invocation.
//   * SessionEnd — clearSessionPolicyCache to clean up the
//     per-session marker file.
//
// Imports the mcp_identity primitive so the identity of a server
// stays the same here, in the sensor and in the API.
//
// Pure Node built-ins (node:crypto via mcp_identity.mjs, node:fs,
// node:path, node:os, fetch, AbortController). No npm
// dependencies — preserves the plugin's zero-dep posture.

import { readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { displayServerUrl } from "./core/config.mjs";
import { log } from "./core/log.mjs";
import { redactUserinfo, shortErrorFrom } from "./core/poster.mjs";
import { MCP_POLICY_CACHE_PREFIX, mkdirOwnerOnly, stateDir, touchStateFile } from "./core/state.mjs";
import {
  entryMayBeUrl,
  entryTexts,
  fingerprintShort,
  matchForm,
  replacedForm,
  shownForm,
} from "./mcp_identity.mjs";

// Per-session policy cache file prefix. The file lives in the plugin's
// state directory next to the other per-session markers
// (core/state.mjs).
const POLICY_CACHE_PREFIX = MCP_POLICY_CACHE_PREFIX;

// HTTP timeout for the SessionStart fetch (ms). The plugin runs
// as a short-lived child process per hook invocation; budget for
// two parallel HTTP calls plus startup overhead must fit comfortably
// under Claude Code's hook timeout. 1500ms matches the sensor's
// 1-second per-call timeout × 1.5 buffer for tail latency.
export const FETCH_TIMEOUT_MS = 1500;

function pluginTmpDir() {
  const dir = stateDir();
  try {
    // Creates the directory owner-only and tightens one an earlier
    // version created 0755 (best effort).
    mkdirOwnerOnly(dir);
  } catch {
    /* dir exists or unwritable — caller handles via fail-open */
  }
  return dir;
}

function sessionPolicyCachePath(sessionId) {
  return join(pluginTmpDir(), `${POLICY_CACHE_PREFIX}${sessionId}.json`);
}

/**
 * The global and flavor policies that apply from now on, fetched from the
 * control plane in parallel. Each scope is on its own: a fetch that fails
 * keeps the policy the session has, however old it is, since without one
 * nothing is refused, and the next SessionStart fetches again. Null for a
 * scope that has no policy, or whose fetch failed with none to keep: the
 * plugin fails open then (it doesn't carry the sensor's
 * mcp_block_on_uncertainty kwarg).
 *
 * @param {string} apiUrl - control-plane base URL (e.g. http://localhost:4000/api)
 * @param {string} token - bearer token
 * @param {string|null} flavor - flavor name; when null, only global is fetched
 * @param {() => {global: object|null, flavor: object|null}|null} readKnown -
 *   reads the policies the session has. Called once a fetch has failed, not
 *   before: another SessionStart may have fetched them meanwhile.
 * @returns {Promise<{global: object|null, flavor: object|null}>}
 */
export async function fetchPolicies(apiUrl, token, flavor, readKnown = () => null) {
  const [global, own] = await Promise.all([
    fetchOne(apiUrl, token, "global", "global"),
    flavor ? fetchOne(apiUrl, token, "flavor", flavor) : { policy: null },
  ]);
  const failed = ({ policy }) => policy === undefined;
  const known = failed(global) || failed(own) ? readKnown() : null;
  const inForce = (scope, answer) => {
    if (!failed(answer)) return answer.policy;
    const kept = known?.[scope] ?? null;
    log(
      `[flightdeck] WARN: cannot fetch the ${scope} MCP policy from ${displayServerUrl(apiUrl)}: ${redactUserinfo(answer.failure)}. `
        + (kept ? "the one fetched before stays in force." : "no MCP call is checked against it."),
    );
    return kept;
  };
  // A wrong address or a proxy answers a 404 to both, so the flavor's says
  // that it has no policy only beside a global one. The line about that one
  // speaks for both.
  const inDoubt = failed(global) && own.policy === null;
  return {
    global: inForce("global", global),
    flavor: inDoubt ? (known?.flavor ?? null) : inForce("flavor", own),
  };
}

// What a failure is called when the answer cannot be used. Never the
// parser's own message, which quotes the answer.
const NO_POLICY = "the answer is no policy";

/**
 * One scope's ``{policy}`` as the control plane answered it, null for a
 * flavor's 404, or ``{failure}``, a short text, when it did not: it cannot
 * be reached, or sent an error or something else. The global policy always
 * exists, so a 404 for it is an error. ``name`` is "global" or the flavor.
 */
async function fetchOne(apiUrl, token, scope, name) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
  try {
    const resp = await fetch(`${apiUrl}/v1/mcp-policies/${encodeURIComponent(name)}`, {
      method: "GET",
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    });
    if (!resp.ok) {
      if (scope === "flavor" && resp.status === 404) return { policy: null };
      return { failure: `HTTP ${resp.status}` };
    }
    const policy = await resp.json();
    return isPolicy(policy, scope, name) ? { policy } : { failure: NO_POLICY };
  } catch (err) {
    return { failure: err instanceof SyntaxError ? NO_POLICY : shortErrorFrom(err) };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Whether ``doc`` is the policy that was asked for as the API sends it: with
 * an id and its scope, the global one with its mode and a flavor's with the
 * flavor.
 */
function isPolicy(doc, scope, name) {
  return (
    typeof doc?.id === "string"
    && doc.id !== ""
    && doc.scope === scope
    && (scope === "global" ? typeof doc.mode === "string" : doc.scope_value === name)
    && (doc.entries == null || Array.isArray(doc.entries))
  );
}

/**
 * Evaluate a server against the cached policies (flavor entry →
 * global entry → global mode default). Returns a
 * decision record matching the sensor's MCPPolicyDecision shape so
 * downstream event-payload construction stays uniform.
 *
 * @param {{global: object|null, flavor: object|null}} policies
 * @param {string|string[]} address - the server's URL, or its command and
 *   arguments, as it is configured. It is not in the result, whose
 *   `serverUrl` is its shown form: that one may leave the process.
 * @param {string} serverName - display name from .mcp.json or
 *   serverInfo.name
 * @param {"url"|"command"|"entry"} kind - what `address` is, see
 *   {@link matchForm}
 * @param {Record<string, string|undefined>} env - what the references in
 *   the address, and in the policy's entries, stand for
 * @returns {{
 *   decision: "allow"|"warn"|"block",
 *   decisionPath: "flavor_entry"|"global_entry"|"mode_default",
 *   policyId: string,
 *   scope: string,
 *   fingerprint: string,
 *   serverUrl: string,
 *   unreadable: boolean
 * }}
 */
export function evaluateServer(policies, address, serverName, kind = "entry", env = process.env) {
  const match = matchForm(address, kind, env);
  const unreadable = match === null;
  const serverUrl = shownForm(address, kind, serverName, env);
  const server = { fingerprint: fingerprintShort(serverUrl, serverName), serverUrl, unreadable };
  // Entries match on the address alone: the server name is display
  // metadata, so a server reporting a different name cannot step around
  // an entry for its URL. Nobody can say which server an unreadable URL
  // is, so it may be any that a deny entry names, and an allow entry says
  // nothing about it. The strictest decision is taken, an entry's before the
  // mode's.
  if (unreadable) {
    const mayNameIt = (entry) => entry.entry_kind !== "allow" && entryMayBeUrl(entry.server_url, env);
    const found = [...entryDecisions(policies, mayNameIt), modeDefault(policies)];
    return { ...strictest(found, (one) => one.decision), ...server };
  }
  const isFor = (form) => (entry) =>
    entryTexts(entry.server_url).some((text) => matchForm(text, "entry", env) === form);
  // A command with a credential among its arguments has a second form, as an
  // entry is stored that was typed for it; one that version 0.12.2 or earlier
  // stored has the credential. Of each form the most specific scope decides,
  // and where entries of both do, the stricter decision holds.
  const replaced = match.startsWith("stdio://")
    ? replacedForm(Array.isArray(address) ? address : match, Array.isArray(address) ? env : {})
    : null;
  const found = [match, replaced]
    .filter((form) => form !== null)
    .flatMap((form) => entryDecisions(policies, isFor(form)).slice(0, 1));
  return { ...(strictest(found, (one) => one.decision) ?? modeDefault(policies)), ...server };
}

/** What the entries that apply decide, the flavor's before the global policy's. */
function entryDecisions(policies, applies) {
  const found = [];
  const flavorEntry = strictestEntry(policies.flavor, applies);
  if (flavorEntry) {
    found.push(decisionFromEntry(flavorEntry, "flavor_entry", policies.flavor));
  }
  const globalEntry = strictestEntry(policies.global, applies);
  if (globalEntry) {
    found.push(decisionFromEntry(globalEntry, "global_entry", policies.global));
  }
  return found;
}

/**
 * The global mode's decision: allowlist → block; blocklist → allow.
 * The plugin doesn't carry the sensor's mcp_block_on_uncertainty
 * failsafe — when no policy could be fetched, it allows, to preserve
 * agent availability.
 */
function modeDefault(policies) {
  const globalMode = policies.global?.mode;
  if (globalMode === "allowlist") {
    return {
      decision: "block",
      decisionPath: "mode_default",
      policyId: policies.global?.id || "",
      scope: "global",
    };
  }
  return {
    decision: "allow",
    decisionPath: "mode_default",
    policyId: policies.global?.id || "",
    scope: policies.global ? "global" : "fail_open",
  };
}

/**
 * Coarse-grained classifier used by PreToolUse to decide which
 * Claude Code hook decision to emit. Maps the policy decision plus
 * cache state to one of:
 *
 *   * "allow" — allow / warn / remembered allow → no hook decision
 *     needed beyond proceeding.
 *   * "block" — return {decision: "deny", reason}.
 *   * "ask" — unknown-allowlist (no entry, mode=allowlist), no
 *     remembered approval; return {decision: "ask"} so Claude Code's
 *     built-in prompt fires.
 *
 * Takes what {@link evaluateServer} takes.
 *
 * @returns {{
 *   classification: "allow"|"warn"|"block"|"ask",
 *   decision: object
 * }}
 */
export function classifyServer(policies, address, serverName, kind, env) {
  const decision = evaluateServer(policies, address, serverName, kind, env);
  // Step 1: if the decision came from the mode_default branch
  // AND the global mode is allowlist, treat it as "ask" — the
  // user gets prompted yes/no instead of an automatic block.
  // This is the unknown-allowlist case the reactive-approval flow
  // is built around. Explicit deny entries (decisionPath =
  // flavor_entry / global_entry with decision=block) still
  // classify as block.
  if (
    decision.decisionPath === "mode_default"
    && policies.global?.mode === "allowlist"
  ) {
    return { classification: "ask", decision };
  }
  if (decision.decision === "block") {
    return { classification: "block", decision };
  }
  if (decision.decision === "warn") {
    return { classification: "warn", decision };
  }
  return { classification: "allow", decision };
}

// Restrictiveness rank of an entry's decision; higher is stricter. The
// sensor ranks the same way. The API's resolve endpoint puts an
// interactive deny just below a block; here it counts as a block.
const DECISION_RANK = { allow: 0, warn: 1, block: 2 };

function entryDecision(entry) {
  if (entry.entry_kind === "allow") return "allow";
  if (entry.enforcement === "warn") return "warn";
  return "block";
}

/** The strictest of `items` by its decision, the first of equals, or null. */
function strictest(items, decisionOf) {
  let best = null;
  for (const item of items) {
    if (!best || DECISION_RANK[decisionOf(item)] > DECISION_RANK[decisionOf(best)]) best = item;
  }
  return best;
}

/** The most restrictive of one policy's entries that apply, or null. */
function strictestEntry(policy, applies) {
  if (!policy || !Array.isArray(policy.entries)) {
    return null;
  }
  const readable = policy.entries.filter((entry) => typeof entry?.server_url === "string");
  return strictest(readable.filter(applies), entryDecision);
}

function decisionFromEntry(entry, decisionPath, policyDoc) {
  const decisionValue = entryDecision(entry);
  let scope = "global";
  if (policyDoc?.scope === "flavor") {
    scope = `flavor:${policyDoc.scope_value || ""}`;
  }
  return {
    decision: decisionValue,
    decisionPath,
    policyId: policyDoc?.id || "",
    scope,
    // matched_entry surface for the shared policy_decision block.
    // Plugin-side parity with the sensor's MCPPolicyDecision shape
    // so emissions across both surfaces produce byte-identical
    // wire payloads.
    matchedEntryId: entry.id || "",
    matchedEntryLabel: entry.server_name || "",
  };
}

/**
 * Build the shared policy_decision block for plugin-side
 * policy_mcp_warn / policy_mcp_block emissions. Mirrors the sensor's
 * PolicyDecisionSummary.as_payload_dict shape byte-for-byte.
 *
 * @param {object} decision - evaluateServer() return value
 * @returns {object} the policy_decision block
 */
export function buildPolicyDecisionBlock(decision) {
  const out = {
    policy_id: decision.policyId || "",
    scope: decision.scope || "",
    decision: decision.decision,
    reason: buildPolicyReason(decision),
  };
  if (decision.decisionPath) {
    out.decision_path = decision.decisionPath;
  }
  if (decision.matchedEntryId) {
    out.matched_entry_id = decision.matchedEntryId;
  }
  if (decision.matchedEntryLabel) {
    out.matched_entry_label = decision.matchedEntryLabel;
  }
  return out;
}

/**
 * What gets a server past the rule for a URL that common parsers read
 * differently, which matches no policy entry. The sensor says the same
 * (interceptor/mcp.py).
 */
export const UNREADABLE_URL_FIX =
  "Flightdeck cannot read this server's URL for certain; write it as "
  + "https://host/path, with an IPv6 address in brackets and an international host in its xn-- form";

/**
 * Operator-readable single-line reason following the locked
 * pattern: "<what happened> + <by what mechanism> + <relevant
 * context>". Plugin parity with the sensor's
 * _build_mcp_policy_reason. No newlines, no jargon.
 */
export function buildPolicyReason(decision) {
  const reason = mechanism(decision);
  return decision.unreadable ? `${reason}. ${UNREADABLE_URL_FIX}` : reason;
}

function mechanism(decision) {
  const label = decision.matchedEntryLabel || "<server>";
  const verb = decision.decision === "block" ? "blocked" : "warned";
  if (decision.decisionPath === "flavor_entry") {
    return `Server ${label} ${verb} by flavor entry, enforcement=${decision.decision}`;
  }
  if (decision.decisionPath === "global_entry") {
    return `Server ${label} ${verb} by global entry, enforcement=${decision.decision}`;
  }
  // mode_default
  if (decision.decision === "block") {
    return `Server ${label} ${verb} by allow-list mode default; no matching allow entry`;
  }
  return `Server ${label} ${verb} by mode default (${decision.scope})`;
}

// ----- Per-session policy cache I/O -------------------------------

/**
 * Persist the SessionStart-fetched policy snapshot for later
 * PreToolUse reads. Atomic write via temp + rename so a concurrent
 * read can't observe a half-written file, and a hook killed while it
 * writes leaves the snapshot before this one.
 *
 * @param {string} sessionId
 * @param {{global: object|null, flavor: object|null}} policies
 */
export function writeSessionPolicyCache(sessionId, policies) {
  const target = sessionPolicyCachePath(sessionId);
  const tmp = `${target}.tmp.${process.pid}`;
  try {
    writeFileSync(tmp, JSON.stringify({ version: 1, ...policies }));
    renameSync(tmp, target);
  } catch {
    // Cache write failure isn't fatal — the next PreToolUse sees the
    // cache as it was, and with none falls through to fail-open allow.
    try { unlinkSync(tmp); } catch { /* ignore */ }
  }
}

/**
 * Read the per-session policy cache. Returns the policies shape on
 * hit, null on miss / corruption / error. Tolerates everything;
 * the hook must never crash.
 *
 * @param {string} sessionId
 * @returns {{global: object|null, flavor: object|null}|null}
 */
export function readSessionPolicyCache(sessionId) {
  const target = sessionPolicyCachePath(sessionId);
  try {
    const raw = readFileSync(target, "utf8");
    const parsed = JSON.parse(raw);
    touchStateFile(target);
    return {
      global: parsed.global ?? null,
      flavor: parsed.flavor ?? null,
    };
  } catch {
    return null;
  }
}

/**
 * Best-effort cleanup of the per-session policy cache. Called by
 * the SessionEnd hook (never by Stop, which fires after every
 * assistant turn) so the state directory's mcp-policy-*.json
 * doesn't accumulate while enforcement stays armed for the whole
 * session.
 *
 * @param {string} sessionId
 */
export function clearSessionPolicyCache(sessionId) {
  const target = sessionPolicyCachePath(sessionId);
  try {
    unlinkSync(target);
  } catch {
    // Missing file = nothing to clean. Other errors (permissions,
    // race with concurrent stop) are non-fatal.
  }
}

// Note: ``parseMcpToolName`` lives in claude_code/mcp.mjs as the
// canonical Claude Code mcp__<server>__<tool> parser (returning
// {server_name, tool_name, parsed}). This module deliberately
// does not duplicate it — claude_code/mcp_policy_dispatch.mjs imports
// both modules and uses that parser at the dispatch site.
