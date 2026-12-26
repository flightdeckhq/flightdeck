// A user's approvals of MCP servers in Claude Code: which record of the
// approvals file (remembered_decisions.mjs) stands for a server.

import { fingerprintShort, matchForm, shownForm } from "../mcp_identity.mjs";
import {
  lookupRemembered,
  replaceRememberedDecision,
  writeRememberedDecision,
} from "../remembered_decisions.mjs";
import { definitionEnv } from "./mcp.mjs";

/**
 * Whether the user approved `server` on this machine. A record that an
 * earlier version wrote in another form, which can hold the values of the
 * user's variables, is written again in today's.
 *
 * @param {string} token
 * @param {{name: string, address: string, kind: "url"|"command"}} server -
 *   see `loadMcpServers` (mcp.mjs)
 * @returns {boolean}
 */
export function isApproved(token, server) {
  const key = approvalKey(server);
  if (key === null) return false;
  const record = lookupRemembered(token, key) ?? lookupReleased(token, server);
  if (!record) return false;
  const decision = toDecision(server, key, record.decided_at);
  if (
    record.fingerprint !== key
    || record.server_url_canonical !== decision.serverUrlCanonical
  ) {
    replaceRememberedDecision(token, record.fingerprint, decision);
  }
  return true;
}

/**
 * Remember the user's approval of `server`. Returns false, with nothing
 * written, for a server that has no key.
 *
 * @param {string} token
 * @param {object} server - see {@link isApproved}
 * @param {string} decidedAt - ISO 8601
 * @returns {boolean}
 */
export function rememberApproval(token, server, decidedAt) {
  const key = approvalKey(server);
  if (key === null) return false;
  writeRememberedDecision(token, toDecision(server, key, decidedAt));
  return true;
}

function toDecision({ name, address, kind }, key, decidedAt) {
  return {
    fingerprint: key,
    serverUrlCanonical: shownForm(address, kind, name),
    serverName: name,
    decidedAt,
  };
}

// The match form of a command whose text reads as a URL.
const COMMAND_LIKE_A_URL_RE = /^stdio:\/\/(?:https?|wss?):/i;

/**
 * What an approval is found by. From the match form, so that it ends when
 * a variable in the address gets another value. It stays in the approvals
 * file: an event's fingerprint is made from the shown form.
 *
 * Null for a server no approval is remembered of, so that the user is
 * asked at every call: one whose URL cannot be read, since nothing tells
 * such a URL from the next, and a command whose text reads as a URL, since
 * versions 0.11 and earlier gave its key to the URL.
 */
function approvalKey({ name, address, kind }) {
  const match = matchForm(address, kind, definitionEnv(kind));
  if (match === null || COMMAND_LIKE_A_URL_RE.test(match)) return null;
  return fingerprintShort(match, name);
}

// ----- Versions 0.11 and earlier ---------------------------------------

function lookupReleased(token, { name, address }) {
  const form = releasedForm(address);
  return form === null ? null : lookupRemembered(token, fingerprintShort(form, name));
}

/**
 * An address as versions 0.11 and earlier read it, kept as they had it so
 * that their approvals are still found: http and https URLs by Node's URL
 * class with no reference expanded, any other text as a command in the
 * hook's own environment. Null for a URL that class refuses.
 */
function releasedForm(address) {
  if (/^https?:\/\//i.test(address)) {
    try {
      const { protocol, host, pathname } = new URL(address);
      return `${protocol}//${host.toLowerCase()}${pathname === "/" ? "" : pathname}`;
    } catch {
      return null;
    }
  }
  const command = address
    .replace(/^stdio:\/\//i, "")
    .replace(
      /\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)/g,
      (reference, braced, bare) => process.env[braced ?? bare] ?? reference,
    )
    .replace(/\s+/g, " ")
    .trim();
  return `stdio://${command}`;
}
