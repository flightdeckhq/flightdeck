// The MCP servers of a folder's OpenCode, and which one a tool belongs to
// (ARCHITECTURE.md, Plugin (OpenCode) > MCP servers).

import { canonicalizeUrl } from "../hooks/scripts/mcp_identity.mjs";

// OpenCode's kinds of server, as Flightdeck names their transport.
const TRANSPORTS = { local: "stdio", remote: "http" };

// The shortest value of a variable that is taken out of an address. A
// shorter one stands there by chance more often than from the variable
// ("true", "8080", "vscode"), and no access token is that short.
const MIN_VALUE_CHARS = 8;
const FILE_PATH = /^([A-Za-z]:)?[\\/]/;

/** `name` as OpenCode writes it into the names of the server's tools. */
const flat = (name) => name.replace(/[^A-Za-z0-9_-]/g, "_");

const literal = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/**
 * What puts `${NAME}` where the value of a variable of `env` stands in a
 * text. OpenCode has filled in `{env:NAME}` when a plugin sees its settings.
 */
function hider(env, names) {
  const hidden = new Map();
  for (const [name, value] of Object.entries(env)) {
    if (value.length < MIN_VALUE_CHARS || FILE_PATH.test(value) || names.includes(value)) continue;
    // In a URL's path the parser has escaped some characters.
    for (const form of [value, encodeURI(value.toWellFormed())]) hidden.set(form, `\${${name}}`);
  }
  if (hidden.size === 0) return (text) => text;
  // The longest first, for a value that begins another.
  const forms = [...hidden.keys()].sort((a, b) => b.length - a.length);
  const values = new RegExp(forms.map(literal).join("|"), "g");
  return (text) => text.replace(values, (value) => hidden.get(value));
}

/** The address of a server as it may be sent, or undefined for one that cannot be read. */
function shownAddress({ url, command }, hide) {
  if (command) return hide(command.join(" "));
  try {
    // Anything but an http URL is taken for a command there, and kept whole.
    const [, origin, path] = /^(https?:\/\/[^/]*)(.*)$/s.exec(canonicalizeUrl(url));
    return origin + hide(path);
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
    const hide = hider(env, names);
    return this.#configured
      .filter(({ off }) => !off)
      .map((server) => ({ name: server.name, transport: server.transport, server_url: shownAddress(server, hide) }));
  }
}
