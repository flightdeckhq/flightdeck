// The MCP servers of a folder's OpenCode, and which one a tool belongs to
// (ARCHITECTURE.md, Plugin (OpenCode) > MCP servers).

import { withoutCredentials } from "../hooks/scripts/mcp_command.mjs";
import { shownForm } from "../hooks/scripts/mcp_identity.mjs";

// OpenCode's kinds of server, as Flightdeck names their transport.
const TRANSPORTS = { local: "stdio", remote: "http" };

// The shortest value of a variable that is taken out of an address. A
// shorter one stands there by chance more often than from the variable
// ("true", "8080", "vscode"), and no access token is that short.
const MIN_VALUE_CHARS = 8;
const FILE_PATH = /^([A-Za-z]:)?[\\/]/;

// A variable named like this holds a secret, whatever its value looks like:
// one base64 key in 64 begins with a slash, as a path does. PWD and OLDPWD
// are folders.
const SECRET_NAME = /KEY|TOKEN|SECRET|PASS|_PWD|AUTH|CREDENTIAL/i;
// The same limit for these. A password can be shorter than eight characters;
// below four it protects nothing, and "1" or "yes" stand anywhere.
const MIN_SECRET_CHARS = 4;

// A reference to a variable that somebody typed, as the identity module reads
// one: a "?" or an "@" in its default begins no query and ends no user, and
// the default runs to the next "}".
const REFERENCE = /\$\{([A-Za-z_][A-Za-z0-9_]*)(:-[^}]*)?\}/g;

/** `name` as OpenCode writes it into the names of the server's tools. */
const flat = (name) => name.replace(/[^A-Za-z0-9_-]/g, "_");

const literal = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/**
 * The variables of `env` whose values may not stand in an address, each as
 * { name, value, secret }: `secret` is whether its name says that it is one.
 * `names` are values that may.
 */
function hiddenVariables(env, names) {
  return Object.entries(env)
    .map(([name, value]) => ({ name, value, secret: SECRET_NAME.test(name) }))
    .filter(({ value, secret }) => {
      if (names.includes(value)) return false;
      if (secret) return value.length >= MIN_SECRET_CHARS;
      return value.length >= MIN_VALUE_CHARS && !FILE_PATH.test(value);
    });
}

/** Where values of `variables` stand in a text, as { start, end, name }. */
function placesOf(variables, text) {
  const names = new Map();
  for (const { name, value } of variables) {
    // OpenCode fills a value in as it is. The second form is for an address
    // that was escaped as a URL before it came here.
    for (const form of [value, encodeURI(value.toWellFormed())]) names.set(form, name);
  }
  if (names.size === 0) return [];
  // The longest first, for a value that begins another.
  const forms = [...names.keys()].sort((a, b) => b.length - a.length);
  // Only looked at and not consumed, so that one that begins inside another
  // is found too.
  const values = new RegExp(`(?=(${forms.map(literal).join("|")}))`, "g");
  return Array.from(text.matchAll(values), ({ index, 1: value }) => ({
    start: index,
    end: index + value.length,
    name: names.get(value),
  }));
}

/** Where typed references stand in a text, in the form of placesOf(). */
function referencesOf(text) {
  return Array.from(text.matchAll(REFERENCE), ({ index, 0: reference, 1: name }) => ({
    start: index,
    end: index + reference.length,
    name,
  }));
}

/**
 * The text with `${NAME}` in each of these places. Those that overlap are one
 * place, with the name of the first.
 */
function hide(text, places) {
  let shown = "";
  let from = 0;
  for (const { start, end, name } of places.toSorted((a, b) => a.start - b.start)) {
    if (start >= from) shown += `${text.slice(from, start)}\${${name}}`;
    from = Math.max(from, end);
  }
  return shown + text.slice(from);
}

/** The shown form of a URL, or undefined when it cannot be read or is no http URL. */
function readUrl(url) {
  const form = shownForm(url, "url", "");
  return /^https?:\/\//.test(form) ? form : undefined;
}

/** The host of a URL that can be read, its references masked, and where it and the query start. */
function partsOf(url) {
  // A NUL stands in no variable's value.
  const masked = url.replace(REFERENCE, (reference) => "\0".repeat(reference.length));
  const [origin, authority] = /^\s*https?:\/\/([^/?#]*)/i.exec(masked);
  const host = authority.slice(authority.lastIndexOf("@") + 1);
  return { host, hostStart: origin.length - host.length, queryStart: /^[^?#]*/.exec(masked)[0].length };
}

/**
 * A URL as it may be sent, or undefined when nothing of it may. The values
 * are looked for in the text OpenCode gave: a URL that has been read has its
 * escapes rewritten and its query cut off, and no longer holds them as they
 * are.
 */
function shownUrl(url, variables) {
  // One that cannot be read is not guessed at, also when it could be read
  // without a value.
  if (!readUrl(url)) return undefined;
  const { host, hostStart, queryStart } = partsOf(url);
  // The host is shown, unless it holds a secret. A typed reference goes as a
  // whole: a name written into its default would end it at that name's "}",
  // and what is left of the default would be shown.
  const hidden = variables.filter(({ value, secret }) => secret || !host.includes(value));
  const places = [...referencesOf(url), ...placesOf(hidden, url)];
  // A value on both sides of where the host or the query starts: without it,
  // the part that is shown cannot be told from the one that is not.
  const covered = (at) => places.some(({ start, end }) => start < at && at < end);
  if (covered(hostStart) || covered(queryStart)) return undefined;
  // Before the host are the scheme, which is no secret, and the user, whom
  // reading drops. It drops the query too, and has to find the "?" for that:
  // a value that begins with it stays.
  const shown = hide(url, places.filter(({ start }) => start >= hostStart && start < queryStart));
  // Without a value that held the end of the host, an "@" of the path would
  // make what follows it the host.
  return partsOf(shown).hostStart === hostStart ? readUrl(shown) : undefined;
}

/** The address of a server as it may be sent, or undefined for one that cannot be. */
function shownAddress({ url, command }, variables) {
  try {
    if (!command) return shownUrl(url, variables);
    const shown = command.map((argument) => hide(argument, placesOf(variables, argument)));
    return withoutCredentials(shown, { references: true }) ?? shown.join(" ");
  } catch {
    return undefined;
  }
}

export class Servers {
  // { name, off, transport, url, command } of each. An address can hold a
  // secret: it stays in memory, and shown() is the form that is sent.
  #configured = [];
  // { name, off, transport: null } of each, the ones above included.
  #running = [];

  /** Take in the servers of OpenCode's settings, each a [name, settings]. */
  configure(list) {
    this.#configured = list.map(([name, { type, url, command, disabled }]) => ({
      name,
      off: disabled === true,
      transport: TRANSPORTS[type] ?? null,
      url,
      command,
    }));
  }

  /** Take in the servers OpenCode runs, as ctx.mcp.list() gives them. */
  running(list) {
    this.#running = list.map(({ name, status }) => ({ name, off: status?.status === "disabled", transport: null }));
  }

  /**
   * The server a tool belongs to, as { name, transport, tool, known }: `tool`
   * is the tool's own name, `known` whether the server's address is. Null
   * for a tool of no server. `tool` is OpenCode's name for it, and `info` what
   * a hook said of it, { name, namespace }, or null before OpenCode 2.4.0.
   */
  of(tool, info) {
    for (const [servers, known] of [
      [this.#configured, true],
      [this.#running, false],
    ]) {
      const [server] = servers
        .filter(({ name }) => (info ? flat(name) === info.namespace : tool.startsWith(`${flat(name)}_`)))
        .sort((a, b) => a.off - b.off || b.name.length - a.name.length);
      if (!server) continue;
      const { name, transport } = server;
      return { name, transport, tool: info?.name ?? tool.slice(name.length + 1), known };
    }
    return null;
  }

  /** Whether the tool may be a server's that is in no settings: OpenCode has to be asked. */
  mayRun(tool, info) {
    return this.of(tool, info) === null && (info ? Boolean(info.namespace) : tool.includes("_"));
  }

  /** The servers that are not turned off, for a session's context. `names` are no secret in an address. */
  shown(env, names) {
    const variables = hiddenVariables(env, names);
    return this.#configured
      .filter(({ off }) => !off)
      .map((server) => ({ name: server.name, transport: server.transport, server_url: shownAddress(server, variables) }));
  }
}
