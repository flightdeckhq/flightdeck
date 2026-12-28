// Client-agnostic configuration for a Flightdeck hook adapter: the
// FLIGHTDECK_* knobs every binding resolves the same way, the bounds
// applied to free-text values copied from a hook payload or the
// environment, and the plugin version stamped on session_start.
//
// Uses only Node.js built-in modules.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { log } from "./log.mjs";

// Bounds on the free-text values the plugin copies from the hook payload
// and the environment, measured in UTF-8 bytes because that is how
// ingestion measures them (a value that fits in code units but not in
// bytes would be rejected with 400 and the whole event lost). Claude
// Code's own values are short identifiers (startup, sdk-cli,
// prompt_input_exit); 64 bytes admits every known one and bounds a
// hostile environment without truncating a real value. Identity strings
// (MCP server key and source, tool name, tool use id) get the same
// 256-byte cap ingestion applies to agent_role, the comparable identity
// field.
export const MAX_SIGNAL_BYTES = 64;
export const MAX_MCP_IDENTITY_BYTES = 256;
// A Claude Code version is a semver string ("2.1.306", possibly with a
// pre-release or build suffix); 64 characters is far above any real one.
export const MAX_VERSION_CHARS = 64;
const SEMVER_RE = /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$/;

// Control characters are the point of this pattern.
const CONTROL_CHARS_RE = /[\x00-\x1f\x7f]/;

/**
 * A free-text value from the hook payload or the environment, or null
 * when it is not a non-empty string, exceeds ``max`` characters or
 * contains control characters. The values stay open pass-throughs;
 * they are only bounded.
 */
export function boundedToken(value, max) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (trimmed === "" || Buffer.byteLength(trimmed, "utf8") > max || CONTROL_CHARS_RE.test(trimmed)) {
    return null;
  }
  return trimmed;
}

/** A Claude Code version string, or null unless it is a bounded semver. */
export function boundedVersion(value) {
  const token = boundedToken(value, MAX_VERSION_CHARS);
  return token && SEMVER_RE.test(token) ? token : null;
}

/**
 * An identity string cut to MAX_MCP_IDENTITY_BYTES of UTF-8 on a code
 * point boundary; non-strings pass through.
 */
export function boundedIdentity(value) {
  if (typeof value !== "string") return value;
  return truncateUtf8(value, MAX_MCP_IDENTITY_BYTES);
}

/**
 * ``value`` cut to at most ``maxBytes`` of UTF-8 on a code point
 * boundary; a value already within it is returned unchanged.
 */
export function truncateUtf8(value, maxBytes) {
  const bytes = Buffer.from(value, "utf8");
  if (bytes.length <= maxBytes) return value;
  // Back the cut off any UTF-8 continuation byte (10xxxxxx) so it lands
  // on the first byte of a code point and never splits one.
  let end = maxBytes;
  while (end > 0 && (bytes[end] & 0xc0) === 0x80) end -= 1;
  return bytes.subarray(0, end).toString("utf8");
}

// Userinfo is part of a URL's authority only: the span after
// ``scheme://`` and before the first ``/``, ``?``, ``#`` or ``\`` (which
// the URL standard reads as ``/`` in an http(s) URL), up to the
// authority's last ``@``. An ``@`` after any of them is in the path, the
// query or the fragment, and the host is what comes before it.
const AUTHORITY_USERINFO_RE = /^(\s*[a-z][a-z0-9+.-]*:\/\/)[^/?#\\]*@/i;
// Without a scheme, the same span from the start of the value.
const LEADING_USERINFO_RE = /^(\s*)[^/?#\\]*@/;
const SCHEME_AUTHORITY_RE = /^\s*[a-z][a-z0-9+.-]*:\/\//i;

/**
 * The control-plane URL without its userinfo: a server configured as
 * ``https://user:token@host``, or as ``user:token@host`` with no scheme,
 * must not leak the token into stderr, the worker log or the notice the
 * user sees, and resolveConfig drops it before the URL is used. A value
 * the URL parser reads parses first: one with no username and no
 * password is returned unchanged, so ``https://good.example#@evil``
 * keeps naming good.example. Otherwise only the authority's userinfo
 * goes (AUTHORITY_USERINFO_RE), as the parser would read it.
 */
export function redactServerUrl(server) {
  const text = String(server);
  if (!SCHEME_AUTHORITY_RE.test(text)) return text.replace(LEADING_USERINFO_RE, "$1");
  let url = null;
  try {
    url = new URL(text.trim());
  } catch {
    // Not a URL the parser takes (a bad port, say): the pattern alone.
  }
  if (url && url.username === "" && url.password === "") return text;
  return text.replace(AUTHORITY_USERINFO_RE, "$1");
}

// An access token in a value that should hold the server's address:
// the prefix of every token a Flightdeck server accepts, ``ftd_`` for
// one it minted and ``tok_`` for the development token.
const TOKEN_LIKE_RE = /(?:^|[^a-z0-9])(?:ftd|tok)_/i;

// What a message shows in place of a server address that looks like an
// access token (a token pasted into FLIGHTDECK_SERVER, say).
export const HIDDEN_SERVER = "<server address not shown: it looks like an access token>";

/**
 * ``server`` as a log line or a notice shows it: without its userinfo
 * (redactServerUrl), and replaced by HIDDEN_SERVER when what is left
 * looks like an access token.
 */
export function displayServerUrl(server) {
  const redacted = redactServerUrl(server);
  return TOKEN_LIKE_RE.test(redacted) ? HIDDEN_SERVER : redacted;
}

// Plugin version stamped on every session_start (parity with the
// Python sensor's wire contract). Read from the package metadata at
// module load; falls back to a sentinel string when the file is
// unreachable (rare — the plugin is always installed alongside its
// package.json). Used as the ``sensor_version`` field value on
// session_start events; ingestion's validator requires the field's
// presence as a string but does not constrain its content.
export const PLUGIN_VERSION = (() => {
  try {
    const __dirname = dirname(fileURLToPath(import.meta.url));
    const pkgPath = join(__dirname, "..", "..", "..", "package.json");
    const pkg = JSON.parse(readFileSync(pkgPath, "utf8"));
    return `flightdeck-plugin/${pkg.version || "0.0.0"}`;
  } catch {
    return "flightdeck-plugin/unknown";
  }
})();

// ---------------------------------------------------------------------
// Env var resolution + defaults (zero-config flow).
// ---------------------------------------------------------------------

/**
 * Parse a string as a boolean, with an explicit fallback for the
 * "nothing here to interpret" cases: undefined, null, empty string,
 * and any value that doesn't clearly mean true or false. We fall back
 * to the default rather than guessing so a typo (e.g.
 * FLIGHTDECK_CAPTURE_PROMPTS=ture) preserves the documented default
 * behaviour instead of silently flipping.
 */
export function parseBool(value, fallback) {
  if (value === undefined || value === null || value === "") {
    return fallback;
  }
  const v = String(value).trim().toLowerCase();
  if (v === "") return fallback;
  if (v === "true" || v === "1" || v === "yes" || v === "on") return true;
  if (v === "false" || v === "0" || v === "no" || v === "off") return false;
  return fallback;
}

// The default server, a local ``flightdeck`` (the binary, or the
// ``make dev`` stack, which runs it), and the seed token a flightdeck
// accepts when it listens on loopback only.
export const DEFAULT_SERVER = "http://localhost:4000";
export const DEFAULT_TOKEN = "tok_dev";

// The path a Flightdeck origin publishes its ingestion API under. The
// plugin builds its endpoints from the origin's base URL
// (``<base>/ingest/v1/events``, ``<base>/api/v1/...``).
const INGEST_PATH = "/ingest";

/** ``path`` without trailing slashes and without a final ``/ingest`` segment. */
function withoutIngest(path) {
  const trimmed = path.replace(/\/+$/, "");
  // endsWith("/ingest") is true only for a whole last segment:
  // "/fd/ingest" yes, "/myingest" and "/ingestion" no.
  return trimmed.endsWith(INGEST_PATH) ? trimmed.slice(0, -INGEST_PATH.length).replace(/\/+$/, "") : trimmed;
}

/**
 * The base URL of the Flightdeck server a configured value names.
 *
 * One value must work for the sensor and the plugin. The ``flightdeck``
 * binary prints its ingestion URL (``http://host:4000/ingest``), which
 * is the form the Python sensor's ``FLIGHTDECK_SERVER`` takes, while
 * the plugin appends ``/ingest/v1/events`` to a base URL
 * (``http://host:4000``). Both forms name the same server, so both
 * resolve to the base here, and this is the only place that decides:
 *
 *   * a final ``/ingest`` path segment is dropped, with or without a
 *     trailing slash; a path that merely ends in those letters
 *     (``/myingest``) or continues past them (``/ingestion``) is kept;
 *   * a path prefix stays (``https://example.com/fd`` and
 *     ``https://example.com/fd/ingest`` both give
 *     ``https://example.com/fd``);
 *   * trailing slashes, a query string and a fragment are dropped: the
 *     plugin appends a path, so none of them could reach the server;
 *   * the scheme and the host are lower-cased, as URLs compare.
 *
 * A value that is not an http(s) URL (no scheme, a typo) cannot work
 * either way; it is returned with the same trimming so the failed
 * request's log line names what was configured. A blank value gives "".
 */
export function serverBaseUrl(value) {
  const raw = typeof value === "string" ? value.trim() : "";
  if (raw === "") return "";
  let url = null;
  try {
    url = new URL(raw);
  } catch {
    // Not a URL at all; trimmed as text below.
  }
  if (!url || (url.protocol !== "http:" && url.protocol !== "https:") || url.host === "") {
    return withoutIngest(raw.replace(/[?#].*$/s, ""));
  }
  return `${url.protocol}//${url.host}${withoutIngest(url.pathname)}`;
}

/** The first value that is a non-blank string, trimmed, or "". */
function firstSet(...values) {
  for (const value of values) {
    const trimmed = typeof value === "string" ? value.trim() : "";
    if (trimmed !== "") return trimmed;
  }
  return "";
}

/**
 * Resolve the plugin's four configuration knobs. Defaults target a
 * local ``make dev`` stack so ``claude --plugin-dir <path>`` works
 * with zero configuration for a developer who has just brought up the
 * stack.
 *
 * The server and token come from, in order: the ``FLIGHTDECK_SERVER``
 * / ``FLIGHTDECK_TOKEN`` environment variables, the plugin's
 * ``server`` / ``token`` options (``userConfig`` in plugin.json, which
 * Claude Code exports to every hook as ``CLAUDE_PLUGIN_OPTION_SERVER``
 * / ``CLAUDE_PLUGIN_OPTION_TOKEN``), then the defaults. The
 * environment wins so a wrapper script or CI job can point one run at
 * another stack without touching the saved options. Claude Code
 * exports an option only once the user has saved it, never the
 * manifest's ``default``, so the plugin keeps its own defaults.
 *
 * Rationale for each default:
 *   * ``server`` points at a local flightdeck (localhost:4000). A
 *     whitespace-only value is treated as unset so a user who sets
 *     ``FLIGHTDECK_SERVER=""`` in a script does not silently break.
 *     The resolved ``server`` is always the base URL: the ingestion
 *     URL the binary prints (``.../ingest``) and the base both resolve
 *     to it (see serverBaseUrl).
 *   * ``token`` defaults to ``tok_dev``, the seed token a flightdeck
 *     accepts when it listens on loopback only. A flightdeck that
 *     other machines can reach refuses it, so the seed token is inert
 *     there.
 *   * ``captureToolInputs`` defaults ON: without it tool events carry
 *     only the tool name, which is far less useful for a developer
 *     inspecting their own work. It governs a tool event's sanitised
 *     input (file paths, short command and query strings, <=200 chars),
 *     the same input on the ``permission_requested``,
 *     ``permission_denied`` and ``skill_command_requested`` signals, an
 *     MCP call's arguments and the arguments in the model's own
 *     ``tool_use`` blocks. Teams that want it off flip the env var. It
 *     only narrows a session whose prompts are captured: a tool's input
 *     is content, so with ``capturePrompts`` off it is off too.
 *   * ``capturePrompts`` defaults ON for the Claude Code plugin --
 *     developers running ``claude`` locally are observing their own
 *     session, and the Prompts tab is empty without captured LLM
 *     call content. The Python sensor keeps ``capture_prompts=False``
 *     as its default because it runs in production where prompts
 *     may carry PII and proprietary context. Users can
 *     opt out on the plugin with ``FLIGHTDECK_CAPTURE_PROMPTS=false``.
 */
/**
 * Whether the user turned enforcement on: FLIGHTDECK_ENFORCEMENT, else
 * the plugin option ``enforcement`` (exported as
 * CLAUDE_PLUGIN_OPTION_ENFORCEMENT, "true" or "false"). Off by default.
 */
export function enforcementEnabled(env = process.env) {
  return parseBool(firstSet(env.FLIGHTDECK_ENFORCEMENT, env.CLAUDE_PLUGIN_OPTION_ENFORCEMENT), false);
}

export function resolveConfig(env = process.env) {
  const rawServer =
    firstSet(env.FLIGHTDECK_SERVER, env.CLAUDE_PLUGIN_OPTION_SERVER) || DEFAULT_SERVER;
  // fetch() refuses a URL that carries credentials, so a
  // "https://user:token@host" server could never work and would only
  // leak the token into every failed-POST log line. Strip the userinfo
  // and say so; the bearer token is the one credential the plugin uses.
  const redacted = redactServerUrl(rawServer);
  // The base URL, whichever form was configured (see serverBaseUrl).
  const server = serverBaseUrl(redacted);
  if (redacted !== rawServer && env.FLIGHTDECK_QUIET !== "1") {
    log(
      "[flightdeck] WARN: the server URL carries credentials; " +
        "they are ignored. Authenticate with the token option or FLIGHTDECK_TOKEN.",
    );
  }
  const explicitToken = firstSet(env.FLIGHTDECK_TOKEN, env.CLAUDE_PLUGIN_OPTION_TOKEN);
  const token = explicitToken || DEFAULT_TOKEN;
  // Warn loudly on stderr when the seed dev token is in use. Loud is
  // the point: a production deployment that ships hooks without a
  // token configured would otherwise silently authenticate every POST
  // as the development seed identity. The dev compose stack accepts
  // tok_dev when ENVIRONMENT=dev, so the warning is harmless there; a
  // production server that hasn't seeded tok_dev will refuse the
  // request with 401 (which the existing unreachable-line handler
  // surfaces). FLIGHTDECK_QUIET=1 suppresses the line so suites that
  // intentionally exercise the default-token path (zero-config)
  // don't pollute their captured stderr assertions.
  if (!explicitToken && env.FLIGHTDECK_QUIET !== "1") {
    log(
      "[flightdeck] WARN: using default token 'tok_dev'. " +
        "Set the plugin's token option (/plugin, flightdeck, Configure options) " +
        "or FLIGHTDECK_TOKEN=<your-token> for production. " +
        "Suppress this warning with FLIGHTDECK_QUIET=1.",
    );
  }
  const capturePrompts = parseBool(env.FLIGHTDECK_CAPTURE_PROMPTS, true);
  return {
    server,
    token,
    captureToolInputs: capturePrompts && parseBool(env.FLIGHTDECK_CAPTURE_TOOL_INPUTS, true),
    capturePrompts,
    enforcement: enforcementEnabled(env),
  };
}
