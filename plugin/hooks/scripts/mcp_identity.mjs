// MCP server identity: the match and shown forms, and the fingerprint.
//
// The MCP Protection Policy needs one text that stands for "the same
// server" across agents, hosts and configuration files. This module
// follows one written algorithm (ARCHITECTURE.md, MCP Protection Policy >
// Identity model) rather than the URL global, because the URL parsers of
// Node, Python and Go read some URLs differently and a policy entry must
// mean one server everywhere. The other two implementations are
// sensor/flightdeck_sensor/interceptor/mcp_identity.py and
// api/mcpidentity (Go); contracts/mcp_identity_vectors.json holds the
// cases all three pass.
//
// A server's address may hold references to environment variables, and
// their values can be secrets. The match form has them expanded and is
// for deciding, in memory. The shown form leaves them as ${NAME} and is
// the one that may leave the process.
//
// Uses only Node built-ins, like the rest of the plugin.

import { createHash } from "node:crypto";

const NAMED_PREFIX = "named://";
const STDIO_PREFIX = "stdio://";
const UNREADABLE_PREFIX = `${NAMED_PREFIX}unreadable/`;
// Stands for the name of a server that reports none.
const UNNAMED_SERVER = "unnamed";

// All the algorithm calls whitespace. trim() and \s also take characters
// the other languages' versions do not.
const WHITESPACE_RUN_RE = /[ \t\n\v\f\r]+/g;
const WHITESPACE_ENDS_RE = /^[ \t\n\v\f\r]+|[ \t\n\v\f\r]+$/g;

// A reference to an environment variable: ${NAME} or ${NAME:-default}.
// The global forms are for replace(); a global RegExp keeps a position
// between test() calls.
const REF = String.raw`\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}`;
const HAS_REF_RE = new RegExp(REF);
const REF_RE = new RegExp(REF, "g");
// What a command expands: a reference, or a bare $NAME.
const COMMAND_VAR_RE = new RegExp(`${REF}|\\$([A-Za-z_][A-Za-z0-9_]*)`, "g");

const URL_SCHEME_RE = /^(?:[hH][tT][tT][pP][sS]?|[wW][sS][sS]?):/;
const URL_RE = /^([hH][tT][tT][pP][sS]?|[wW][sS][sS]?):\/\/([^/\\?#]+)([^?#]*)/;
const HOST_PORT_RE = /^(\[[^\]]*\]|[^:]*)(?::([0-9]*))?$/;
const HOST_RE = /^[a-z0-9_-]+(?:\.[a-z0-9_-]+)*$/;
const NUMBER_RE = /^(?:[0-9]+|0x[0-9a-f]*)$/;
const OCTET_RE = /^(?:0|[1-9][0-9]{0,2})$/;
const IPV6_CHARS_RE = /^[0-9a-f:.]+$/;
const IPV6_GROUP_RE = /^[0-9a-f]{1,4}$/;
const ESCAPE_RE = /^%[0-9A-Fa-f]{2}$/;
const UNRESERVED_RE = /^[A-Za-z0-9\-._~]$/;
// What a URL path may hold as it is (RFC 3986), escapes aside.
const PATH_CHARACTER_RE = /^[A-Za-z0-9\-._~!$&'()*+,;=:@/]$/;
const CONTROL_OR_BACKSLASH_RE = /[\x00-\x1f\x7f\\]/;

// Replaces a reference where a text is searched for the characters that
// delimit a URL's parts. A URL holding a real NUL is refused before the
// mask is read.
const MASK = "\0";
// The start of a masked URL that holds references: what may be a scheme,
// its colon and the slashes after it.
const MASKED_START_RE = /^([A-Za-z\0]*)(:?)(\/*)/;

const DEFAULT_PORTS = { http: "80", ws: "80", https: "443", wss: "443" };
const MAX_PORT = 65535;
const IPV6_GROUPS = 8;

/**
 * The form two servers are compared in, with references expanded from
 * `env`. Null for a URL that cannot be read for certain: it is no
 * server's address and matches no entry.
 *
 * The result can hold the value of a secret variable. It must not be
 * sent, logged or stored; {@link shownForm} is for that.
 *
 * @param {string} text
 * @param {"url"|"command"|"entry"} kind - `url` came from a field that
 *   holds a server's URL, `command` is a stdio server's command line,
 *   `entry` is a policy entry or a text whose caller does not know. A
 *   command is never read as a URL: a program whose name reads like one
 *   must not borrow that URL's entry.
 * @param {Record<string, string|undefined>} env
 * @returns {string|null}
 */
export function matchForm(text, kind, env) {
  let address = trim(text);
  if (kind === "entry") {
    if (hasPrefix(address, NAMED_PREFIX)) return canonicalNamed(address);
    address = dropStdioPrefix(address);
  }
  if (kind !== "command") {
    const expanded = trim(expand(REF_RE, address, env));
    if (kind === "url" || URL_SCHEME_RE.test(expanded)) return canonicalUrl(expanded);
  }
  return canonicalCommand(expand(COMMAND_VAR_RE, address, env));
}

/**
 * The form that may leave the process. Computed without an environment: a
 * reference stays `${NAME}`, its default left out. A URL that cannot be
 * read becomes `named://unreadable/<serverName>`, since its text may hold
 * a password.
 *
 * @param {string} text
 * @param {"url"|"command"|"entry"} kind - see {@link matchForm}
 * @param {string} serverName
 * @returns {string}
 */
export function shownForm(text, kind, serverName) {
  let address = trim(text);
  if (kind === "entry") {
    if (hasPrefix(address, NAMED_PREFIX)) return canonicalNamed(address);
    address = dropStdioPrefix(address);
  }
  if (kind === "url" || (kind === "entry" && readsAsUrl(address))) {
    const form = urlKeepingReferences(address);
    if (form === null) return UNREADABLE_PREFIX + (collapse(serverName) || UNNAMED_SERVER);
    return hideDefaults(form);
  }
  return canonicalCommand(hideDefaults(address));
}

/**
 * Whether a policy entry is a URL, or could be one if its first
 * reference, not set in `env`, held one or the rest of its scheme.
 *
 * @param {string} text
 * @param {Record<string, string|undefined>} env
 * @returns {boolean}
 */
export function entryMayBeUrl(text, env) {
  const entry = trim(text);
  if (hasPrefix(entry, NAMED_PREFIX)) return false;
  const expanded = trim(expand(REF_RE, dropStdioPrefix(entry), env));
  if (URL_SCHEME_RE.test(expanded)) return true;
  const unset = expanded.search(HAS_REF_RE);
  if (unset < 0) return false;
  const schemeStart = lower(expanded.slice(0, unset));
  return Object.keys(DEFAULT_PORTS).some((scheme) => scheme.startsWith(schemeStart));
}

/**
 * The match form of `raw` read as an `entry`, in the process's own
 * environment, for a caller that does not say whether it holds a URL or a
 * command: a bare `"npx -y package"` is a command.
 *
 * Throws TypeError on non-string input. A URL that cannot be read gives
 * `named://unreadable/unnamed`, which no policy entry can have. An empty
 * or whitespace-only string gives `"stdio://"`.
 *
 * @param {string} raw
 * @returns {string}
 */
export function canonicalizeUrl(raw) {
  if (typeof raw !== "string") {
    throw new TypeError(`raw must be string, got ${typeof raw}`);
  }
  return matchForm(raw, "entry", process.env) ?? UNREADABLE_PREFIX + UNNAMED_SERVER;
}

/**
 * Full 64-character hex SHA-256 of `canonical_url + 0x00 + name`.
 *
 * The 0x00 separator prevents collisions between
 * `("https://a.com", "bservice")` and `("https://a.combservice", "")` —
 * without a non-printable separator a plain concatenation hash
 * collides on those.
 *
 * @param {string} canonicalUrl
 * @param {string} name
 * @returns {string}
 */
export function fingerprint(canonicalUrl, name) {
  if (typeof canonicalUrl !== "string") {
    throw new TypeError("canonicalUrl must be string");
  }
  if (typeof name !== "string") {
    throw new TypeError("name must be string");
  }
  // The separator is written as an escape: a literal NUL byte would make
  // git treat this file as binary.
  const payload = `${canonicalUrl}\u0000${name}`;
  return createHash("sha256").update(payload, "utf8").digest("hex");
}

/**
 * First 16 hex characters of {@link fingerprint} — the display
 * fingerprint surfaced in the dashboard and in policy entries.
 *
 * @param {string} canonicalUrl
 * @param {string} name
 * @returns {string}
 */
export function fingerprintShort(canonicalUrl, name) {
  return fingerprint(canonicalUrl, name).slice(0, 16);
}

// ----- Text ---------------------------------------------------------

function trim(text) {
  return text.replace(WHITESPACE_ENDS_RE, "");
}

function collapse(text) {
  return trim(text.replace(WHITESPACE_RUN_RE, " "));
}

/** Lowercase A to Z and nothing else. */
function lower(text) {
  return text.replace(/[A-Z]/g, (letter) => letter.toLowerCase());
}

function hasPrefix(text, prefix) {
  return lower(text.slice(0, prefix.length)) === prefix;
}

/**
 * Drop every leading `stdio://`, so that reading a form again gives the
 * same form.
 */
function dropStdioPrefix(text) {
  let rest = text;
  while (hasPrefix(rest, STDIO_PREFIX)) rest = trim(rest.slice(STDIO_PREFIX.length));
  return rest;
}

/**
 * Replace what `pattern` finds with its value in `env`, else with its
 * default, else leave it. A value is not expanded again.
 */
function expand(pattern, text, env) {
  return text.replace(pattern, (match, braced, _withDefault, fallback, bare) => {
    // For REF_RE, which has no fourth group, `bare` is the match's offset;
    // `braced` is always set there.
    const name = braced ?? bare;
    if (Object.hasOwn(env, name) && env[name] !== undefined) return env[name];
    return fallback ?? match;
  });
}

/** Write every reference as `${NAME}`. */
function hideDefaults(text) {
  return text.replace(REF_RE, (_match, name) => `\${${name}}`);
}

// ----- Addresses that are not URLs ------------------------------------

function canonicalNamed(text) {
  const rest = text.slice(NAMED_PREFIX.length);
  const slash = rest.indexOf("/");
  const authority = slash < 0 ? rest : rest.slice(0, slash);
  const name = slash < 0 ? "" : rest.slice(slash + 1);
  return `${NAMED_PREFIX}${lower(authority)}/${collapse(name)}`;
}

function canonicalCommand(text) {
  return STDIO_PREFIX + collapse(dropStdioPrefix(trim(text)));
}

// ----- URLs -----------------------------------------------------------

/**
 * Whether an entry's text is a URL as far as the text alone says, its
 * references standing for their defaults.
 */
function readsAsUrl(text) {
  return URL_SCHEME_RE.test(trim(expand(REF_RE, text, {})));
}

/**
 * Drop the query, the fragment and the user-info of a URL whose
 * references are not expanded, and canonicalise what does not depend on
 * them. Null when no value of the references makes it readable.
 */
function urlKeepingReferences(address) {
  if (!HAS_REF_RE.test(address)) return canonicalUrl(address);
  // Same length as the address, so a position in one is a position in the
  // other.
  let masked = address.replace(REF_RE, (reference) => MASK.repeat(reference.length));
  const end = endOfPath(masked);
  // A space the query followed is part of the path; a form must not end in
  // one, or reading it again would trim it.
  const kept = masked.slice(0, end).replace(/ +$/, "").length;
  const escaped = "%20".repeat(end - kept);
  const text = address.slice(0, kept) + escaped;
  masked = masked.slice(0, kept) + escaped;
  if (CONTROL_OR_BACKSLASH_RE.test(text.replace(REF_RE, ""))) return null;

  const [start, scheme, colon, slashes] = MASKED_START_RE.exec(masked);
  let authorityStart = 0;
  if (colon && slashes === "//") {
    authorityStart = start.length;
  } else if (!scheme.includes(MASK) || (colon && slashes)) {
    return null;
  }
  const slash = masked.indexOf("/", authorityStart);
  const authorityEnd = slash < 0 ? text.length : slash;
  const hostStart =
    authorityStart + masked.slice(authorityStart, authorityEnd).lastIndexOf("@") + 1;
  if (authorityStart > 0 && hostStart === authorityEnd) return null;
  // The reference it starts with may hold the scheme as well as the
  // user-info, so the user-info cannot be cut off for certain.
  if (authorityStart === 0 && hostStart > 0) return null;
  const before = text.slice(0, authorityStart);
  const authority = text.slice(hostStart, authorityEnd);
  const path = text.slice(authorityEnd);

  if (authorityStart === 0 || HAS_REF_RE.test(before)) return before + authority + path;
  if (!URL_SCHEME_RE.test(before)) return null;
  if (HAS_REF_RE.test(authority)) return lower(before) + authority + path;
  if (!HAS_REF_RE.test(path)) return canonicalUrl(before + authority + path);
  const origin = canonicalUrl(before + authority);
  return origin === null ? null : origin + path;
}

/** Where the query or the fragment starts, else the text's end. */
function endOfPath(text) {
  const at = text.search(/[?#]/);
  return at < 0 ? text.length : at;
}

/**
 * Read a URL without references strictly. Null for anything that common
 * parsers may read differently.
 */
function canonicalUrl(text) {
  if (CONTROL_OR_BACKSLASH_RE.test(text.slice(0, endOfPath(text)))) return null;
  const parts = URL_RE.exec(text);
  if (!parts) return null;
  const scheme = lower(parts[1]);
  const hostPort = HOST_PORT_RE.exec(parts[2].slice(parts[2].lastIndexOf("@") + 1));
  if (!hostPort) return null;
  const host = canonicalHost(hostPort[1]);
  const port = canonicalPort(hostPort[2] ?? "", scheme);
  if (host === null || port === null) return null;
  return `${scheme}://${host}${port}${canonicalPath(parts[3])}`;
}

/** `:<port>`, or nothing for the scheme's default. */
function canonicalPort(digits, scheme) {
  if (digits === "") return "";
  const port = digits.replace(/^0+/, "") || "0";
  if (Number(port) > MAX_PORT) return null;
  return port === DEFAULT_PORTS[scheme] ? "" : `:${port}`;
}

function canonicalHost(text) {
  let host = lower(text);
  if (host.startsWith("[") && host.endsWith("]")) return canonicalIpv6(host.slice(1, -1));
  if (host.endsWith(".")) host = host.slice(0, -1);
  if (!HOST_RE.test(host)) return null;
  const labels = host.split(".");
  // The URL global reads 127.1 and 0x7f000001 as 127.0.0.1, other parsers
  // as a name.
  if (NUMBER_RE.test(labels.at(-1)) && !ipv4Octets(labels)) return null;
  return host;
}

function ipv4Octets(labels) {
  const valid =
    labels.length === 4 && labels.every((label) => OCTET_RE.test(label) && Number(label) <= 255);
  return valid ? labels.map(Number) : null;
}

/**
 * An address in its short form: no leading zeros, the first longest run
 * of two or more zero groups as `::`.
 */
function canonicalIpv6(text) {
  if (!IPV6_CHARS_RE.test(text)) return null;
  let address = text;
  if (address.includes(".")) {
    const colon = address.lastIndexOf(":");
    const octets = ipv4Octets(address.slice(colon + 1).split("."));
    if (colon <= 0 || !octets) return null;
    const [a, b, c, d] = octets;
    address = `${address.slice(0, colon)}:${(a * 256 + b).toString(16)}:${(c * 256 + d).toString(16)}`;
  }
  const halves = address.split("::");
  if (halves.length > 2 || address.includes(":::")) return null;
  let groups = splitGroups(halves[0]);
  if (halves.length === 2) {
    const tail = splitGroups(halves[1]);
    const missing = IPV6_GROUPS - groups.length - tail.length;
    if (missing < 1) return null;
    groups = [...groups, ...Array(missing).fill("0"), ...tail];
  }
  if (groups.length !== IPV6_GROUPS || !groups.every((group) => IPV6_GROUP_RE.test(group))) {
    return null;
  }
  groups = groups.map((group) => group.replace(/^0+/, "") || "0");
  let runStart = -1;
  let runLength = 1;
  for (let at = 0; at < IPV6_GROUPS; ) {
    let end = at;
    while (end < IPV6_GROUPS && groups[end] === "0") end += 1;
    if (end - at > runLength) {
      runStart = at;
      runLength = end - at;
    }
    at = Math.max(end, at + 1);
  }
  if (runStart < 0) return `[${groups.join(":")}]`;
  const head = groups.slice(0, runStart).join(":");
  return `[${head}::${groups.slice(runStart + runLength).join(":")}]`;
}

function splitGroups(text) {
  return text === "" ? [] : text.split(":");
}

/**
 * Decode the escapes that change nothing, escape the bytes a path may not
 * hold and resolve dot segments. A `%` that starts no escape is one of those
 * bytes: kept, it could form a new escape with what follows.
 */
function canonicalPath(path) {
  // latin1 gives one character per UTF-8 byte.
  const bytes = Buffer.from(path, "utf8").toString("latin1");
  let out = "";
  for (let at = 0; at < bytes.length; at += 1) {
    let character = bytes[at];
    let allowed = PATH_CHARACTER_RE;
    const escape = bytes.slice(at, at + 3);
    if (ESCAPE_RE.test(escape)) {
      character = String.fromCharCode(parseInt(escape.slice(1), 16));
      allowed = UNRESERVED_RE;
      at += 2;
    }
    out += allowed.test(character)
      ? character
      : `%${character.charCodeAt(0).toString(16).toUpperCase().padStart(2, "0")}`;
  }
  const segments = out.split("/").slice(1);
  const kept = [];
  segments.forEach((segment, index) => {
    if (segment !== "." && segment !== "..") {
      kept.push(segment);
      return;
    }
    if (segment === "..") kept.pop();
    if (index === segments.length - 1) kept.push("");
  });
  const resolved = `/${kept.join("/")}`;
  return resolved === "/" ? "" : resolved;
}
