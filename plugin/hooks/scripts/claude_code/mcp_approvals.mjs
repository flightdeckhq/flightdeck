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
 * @param {{name: string, address: string|string[], kind: "url"|"command"}} server -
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
    serverUrlCanonical: shownForm(address, kind, name, definitionEnv(kind)),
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
 * asked at every call: one whose URL cannot be read, or whose shown form
 * would name another server, since nothing tells such a URL from the next,
 * and a command whose text reads as a URL, since versions 0.11 and earlier
 * gave its key to the URL.
 */
function approvalKey({ name, address, kind }) {
  const match = matchForm(address, kind, definitionEnv(kind));
  if (match === null || COMMAND_LIKE_A_URL_RE.test(match)) return null;
  return fingerprintShort(match, name);
}

// ----- Versions 0.11 and earlier ---------------------------------------

/** The record those versions wrote for a server, or null. */
function lookupReleased(token, { name, address }) {
  const form = releasedForm(Array.isArray(address) ? address.join(" ") : address);
  if (form === null) return null;
  const record = lookupRemembered(token, fingerprintShort(form, name));
  // Those versions stored the form itself. A record of today under this key
  // is an approval of the URL while its variable was not set, and does not
  // count once it is.
  return record?.server_url_canonical === form ? record : null;
}

/**
 * An address as versions 0.11 and earlier read it, kept as they had it so
 * that their approvals are still found: http and https URLs by Node's URL
 * class with no reference expanded, any other text as a command in the
 * hook's own environment. Null for a URL that class refuses or takes for
 * another server's.
 */
function releasedForm(address) {
  if (/^https?:\/\//i.test(address)) {
    try {
      const { protocol, host, pathname } = new URL(address);
      const form = `${protocol}//${host.toLowerCase()}${pathname === "/" ? "" : pathname}`;
      return namesSameServer(form, address) ? form : null;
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

/**
 * Whether `form`, its references expanded, is still the server that the
 * URL `address` connects to. A URL read before its references are expanded
 * can be another one: `https://evil.example${SHELL}@ok.example/mcp`
 * connects to evil.example, since the value starts with a slash, and reads
 * as `https://ok.example/mcp`. An approval of that server must not count.
 */
function namesSameServer(form, address) {
  const env = definitionEnv("url");
  // Node's URL class lowercases a reference in the host and escapes the
  // braces of one in the path.
  const written = form.replaceAll("%7B", "{").replaceAll("%7D", "}");
  const lowercased = Object.fromEntries(
    Object.entries(env).map(([name, value]) => [name.toLowerCase(), value]),
  );
  return matchForm(written, "url", { ...lowercased, ...env }) === matchForm(address, "url", env);
}
