// Plugin-side remembered decisions cache.
//
// Per-token JSON file, remembered_mcp_decisions-<tokenPrefix>.json,
// captures user "yes" approvals for unknown-allowlist MCP servers. Every
// function takes the folder the file is in: an approval given in one
// agent does not count in another, so each agent's integration has a
// folder of its own. The default is Claude Code's, ~/.claude/flightdeck.
// PreToolUse reads this file fresh on every invocation so concurrent
// Claude Code sessions on the same machine see each other's
// approvals in real time without restart. PostToolUse writes the
// file when an `mcp__<server>__<tool>` call succeeded AND the server
// was unknown-allowlist on this session AND no remembered decision
// exists yet — the reactive yes-and-remember path.
//
// Atomic writes via temp-file + rename so a concurrent read can't
// observe a half-written file. Reads tolerate missing or corrupted
// files by returning an empty list (the hook must never crash).
//
// Pure Node built-ins: node:crypto, node:fs, node:os, node:path.
// No npm dependencies — preserves the plugin's zero-dep posture.

import { createHash } from "node:crypto";
import {
  mkdirSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

// File-name token prefix length. Matches the
// access_tokens.prefix indexing convention on the API side
// (16 hex chars of SHA-256).
const TOKEN_PREFIX_HEX_CHARS = 16;

/** The folder Claude Code's approvals are in. */
function claudeCodeFolder() {
  return join(homedir(), ".claude", "flightdeck");
}

/**
 * Compute the on-disk path for a token's remembered-decisions
 * file. The token's first 16 hex chars of SHA-256 keyed at the
 * filename so two operators on one machine don't share files
 * (per-token isolation).
 *
 * @param {string} token
 * @param {string} [folder]
 * @returns {string} the file's path in ``folder``
 */
export function rememberedFilePath(token, folder = claudeCodeFolder()) {
  const prefix = createHash("sha256")
    .update(String(token), "utf8")
    .digest("hex")
    .slice(0, TOKEN_PREFIX_HEX_CHARS);
  return join(folder, `remembered_mcp_decisions-${prefix}.json`);
}

/**
 * Read the remembered-decisions file for this token. Returns
 * `{version, decisions}` shape on hit; returns
 * `{version: 1, decisions: []}` on missing-file / corrupt-JSON /
 * permission error. Tolerates everything — the hook must never
 * crash.
 *
 * @param {string} token
 * @param {string} [folder]
 * @returns {{version: number, decisions: Array<object>}}
 */
export function readRememberedDecisions(token, folder = claudeCodeFolder()) {
  const path = rememberedFilePath(token, folder);
  try {
    const raw = readFileSync(path, "utf8");
    const parsed = JSON.parse(raw);
    if (
      parsed
      && typeof parsed === "object"
      && Array.isArray(parsed.decisions)
    ) {
      return {
        version: typeof parsed.version === "number" ? parsed.version : 1,
        decisions: parsed.decisions,
      };
    }
    return { version: 1, decisions: [] };
  } catch {
    return { version: 1, decisions: [] };
  }
}

/**
 * Append a remembered decision for this token. Atomic via
 * write-temp + rename. Idempotent: if a decision for the same
 * fingerprint already exists, leaves the file unchanged (the
 * earliest decided_at wins so the operator-visible event stream
 * doesn't get a flood of duplicates from the reactive
 * PostToolUse path on every successful call).
 *
 * @param {string} token
 * @param {{
 *   fingerprint: string,
 *   serverUrlCanonical: string,
 *   serverName: string,
 *   decidedAt: string
 * }} decision - `fingerprint` is the key {@link lookupRemembered} finds
 *   it by; `serverUrlCanonical` is for a reader of the file and must be
 *   the server's shown form
 * @param {string} [folder] created when it does not exist
 */
export function writeRememberedDecision(token, decision, folder = claudeCodeFolder()) {
  const { decisions } = readRememberedDecisions(token, folder);
  if (decisions.some((d) => d?.fingerprint === decision.fingerprint)) {
    // Already remembered. PostToolUse calls this on every
    // successful unknown-allowlist call until the cache is
    // populated; the idempotent guard makes that safe.
    return;
  }
  writeDecisions(token, [...decisions, toRecord(decision)], folder);
}

/**
 * Put a decision in the place of the record with `fingerprint`, and of
 * any other record with the decision's own fingerprint.
 *
 * @param {string} token
 * @param {string} fingerprint
 * @param {object} decision - see {@link writeRememberedDecision}
 * @param {string} [folder]
 */
export function replaceRememberedDecision(token, fingerprint, decision, folder = claudeCodeFolder()) {
  const { decisions } = readRememberedDecisions(token, folder);
  const others = decisions.filter(
    (d) => d?.fingerprint !== fingerprint && d?.fingerprint !== decision.fingerprint,
  );
  writeDecisions(token, [...others, toRecord(decision)], folder);
}

function toRecord(decision) {
  return {
    fingerprint: decision.fingerprint,
    server_url_canonical: decision.serverUrlCanonical,
    server_name: decision.serverName,
    decided_at: decision.decidedAt,
  };
}

function writeDecisions(token, decisions, folder) {
  const path = rememberedFilePath(token, folder);
  const tmp = `${path}.tmp.${process.pid}`;
  try {
    mkdirSync(folder, { recursive: true });
    writeFileSync(tmp, JSON.stringify({ version: 1, decisions }, null, 2));
    renameSync(tmp, path);
  } catch {
    // Best-effort write. Failure here means the user re-approves
    // next session — annoying but not catastrophic.
    try {
      unlinkSync(tmp);
    } catch {
      // ignore
    }
  }
}

/**
 * Look up a fingerprint in the remembered-decisions file.
 * Returns the decision record on hit, null on miss.
 *
 * @param {string} token
 * @param {string} fingerprint
 * @param {string} [folder]
 * @returns {object|null}
 */
export function lookupRemembered(token, fingerprint, folder = claudeCodeFolder()) {
  const { decisions } = readRememberedDecisions(token, folder);
  for (const d of decisions) {
    if (d?.fingerprint === fingerprint) {
      return d;
    }
  }
  return null;
}
