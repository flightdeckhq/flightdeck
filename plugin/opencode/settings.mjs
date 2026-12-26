// The settings `flightdeck connect opencode` saved, as they are now: the
// file is looked at again each time they are asked for (ARCHITECTURE.md,
// Plugin (OpenCode) > Settings).

import { readFile, stat } from "node:fs/promises";
import { isIP } from "node:net";

import { DEFAULT_TOKEN, parseBool, redactServerUrl, serverBaseUrl } from "../hooks/scripts/core/config.mjs";
import { log } from "../hooks/scripts/core/log.mjs";

// The version of the settings file this code reads. A file with a newer one
// was written by a newer flightdeck and may mean something else.
const VERSION = 1;

// The flavor of a file that names none.
const DEFAULT_FLAVOR = "opencode";

const text = (value) => (typeof value === "string" ? value.trim() : "");

/** Whether a flightdeck on `server`'s host accepts the development token. */
function isLoopback(server) {
  const host = new URL(server).hostname.replace(/^\[|\]$/g, "").replace(/\.$/, "");
  return host === "localhost" || host === "::1" || (isIP(host) === 4 && host.startsWith("127."));
}

/**
 * The settings the text of the file and the environment give, or null for
 * a file of a newer version. Throws when the text cannot be used. The
 * environment can only turn content or stops off.
 */
export function parseSettings(source, env) {
  const saved = JSON.parse(source);
  if (saved?.version > VERSION) return null;
  const server = serverBaseUrl(redactServerUrl(text(saved?.server)));
  const user = text(saved?.user);
  const hostname = text(saved?.hostname);
  if (!/^https?:\/\//.test(server) || user === "" || hostname === "") {
    throw new Error("no server, user or host in the settings");
  }
  // Only a true in the file lets content out: a value of another type is no
  // consent.
  const capturePrompts = saved.capture_prompts === true && parseBool(env.FLIGHTDECK_CAPTURE_PROMPTS, true);
  return {
    server,
    api: serverBaseUrl(redactServerUrl(text(saved.api))) || `${server}/api`,
    token: text(saved.token) || (isLoopback(server) ? DEFAULT_TOKEN : ""),
    user,
    hostname,
    flavor: text(saved.flavor) || DEFAULT_FLAVOR,
    capturePrompts,
    captureToolInputs:
      capturePrompts && saved.capture_tool_inputs === true && parseBool(env.FLIGHTDECK_CAPTURE_TOOL_INPUTS, true),
    enforcement: saved.enforcement === true && parseBool(env.FLIGHTDECK_ENFORCEMENT, true),
    billingMode: text(saved.billing_mode),
  };
}

export class Settings {
  /**
   * What the last look found; null while there is nothing to report to.
   * `target` counts the servers reported to: it changes with the server, the
   * token, or when the settings come back after they were gone, and a session
   * started for another target is unknown to this one.
   */
  last = null;
  #file;
  #env;
  #seen = null;
  #unreadable = false;
  #target = 0;
  #watchers = [];
  #turn = Promise.resolve();

  constructor(file, env = process.env) {
    this.#file = file;
    this.#env = env;
  }

  /** Call `changed(settings)` after every look that found a change. */
  watch(changed) {
    this.#watchers.push(changed);
  }

  /**
   * The settings now, or null when the plugin has to be quiet. Never
   * rejects. Looks one after the other, so that an older answer cannot
   * follow a newer one.
   */
  current() {
    this.#turn = this.#turn.then(() => this.#look());
    return this.#turn;
  }

  async #look() {
    try {
      const { mtimeMs, size, ino } = await stat(this.#file);
      const seen = `${mtimeMs} ${size} ${ino}`;
      if (seen !== this.#seen) {
        const next = parseSettings(await readFile(this.#file, "utf8"), this.#env);
        this.#seen = seen;
        this.#take(next);
      }
      this.#unreadable = false;
    } catch (error) {
      if (error?.code === "ENOENT" || error?.code === "ENOTDIR") {
        this.#seen = null;
        this.#take(null);
      } else if (!this.#unreadable) {
        this.#unreadable = true;
        // A parser's message quotes the file, which holds the token.
        log(`cannot read the settings (${error?.code ?? error?.name ?? "error"}); ${this.last ? "keeping the last ones" : "nothing is reported"}`);
      }
    }
    return this.last;
  }

  #take(next) {
    const { last } = this;
    if (!last && !next) return;
    if (next && (!last || last.server !== next.server || last.token !== next.token)) this.#target += 1;
    this.last = next && { ...next, target: this.#target };
    for (const changed of this.#watchers) changed(this.last);
  }
}
