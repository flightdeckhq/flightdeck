// Ordered delivery of events from a process that lives for days
// (ARCHITECTURE.md, Plugin (OpenCode) > Delivery): one queue per session,
// kept in memory until the server has each event, within bounds.

import { displayServerUrl } from "../hooks/scripts/core/config.mjs";
import { log } from "../hooks/scripts/core/log.mjs";
import { refusedForGood, sendEvent } from "../hooks/scripts/core/poster.mjs";

// How long a session waits after its first, second, ... failed POST in a
// row, and after every further one. A server that restarts is back within
// seconds; one that is down for the evening is asked twice a minute, which
// costs neither side anything.
export const RETRY_DELAYS_MS = [1000, 2000, 5000, 15_000, 30_000];

// How many sessions send at the same time. OpenCode's window shares this
// thread, and a server that hangs holds each request for two seconds: four
// keep one slow session from delaying the others and stay few.
export const MAX_SENDING = 4;

// What the queue holds at most. Two thousand events are several hours of
// steady work in one window; 16 MiB is what those hours hold in content, and
// little beside the memory OpenCode itself takes.
export const MAX_EVENTS = 2000;
export const MAX_BYTES = 16 * 1024 * 1024;

// What a turn's id may look like (ingestion refuses the event otherwise).
const TURN_ID = /^[!-~]{1,128}$/;

/** Whether `event` belongs to a turn (ARCHITECTURE.md, Turn and call links). */
function hasTurn({ event_type: type, parent_session_id: parent, turn_id: turn }) {
  if (type === "session_end" || type === "directive_result") return false;
  return TURN_ID.test(turn ?? "") && (type !== "session_start" || Boolean(parent));
}

const bytesOf = (value) => (value ? Buffer.byteLength(JSON.stringify(value), "utf8") : 0);

/**
 * An event on its way, as `push` takes it:
 *
 * - `event`: the event without any content, as it is sent with capture off;
 * - `content`: fields laid over it while prompts are captured (`content` and
 *   `has_content`, a sub-agent's message, an error's text);
 * - `toolInput`: fields laid over it while tool inputs are captured too;
 * - `owner`: the plugin instance the session belongs to, if nobody has it.
 *   The owner is the session's and not the event's: see own().
 */
export class Queue {
  #settings;
  // Oldest first, over all sessions. An entry stays until the server has it.
  #entries = [];
  #bytes = 0;
  // Per session id: { server, target, open, captures }, see started() and
  // #compose(). Kept after the session_end, and under a new token for the same
  // server: a session that runs again still has the posture of its first start.
  #sessions = new Map();
  // Per session id, the plugin instance that has it, until that one closed.
  #owners = new Map();
  // The target of the settings the entries were last checked against.
  #target;
  // Per session id, while its first event fails: { failures, at }.
  #waits = new Map();
  #sending = new Set();
  #timer = null;
  // The last failure, as the log named it; null while the server answers.
  #trouble = null;
  #dropped = { events: 0, contents: 0 };
  #flushes = new Set();

  constructor(settings) {
    this.#settings = settings;
    settings.watch((current) => this.#settingsChanged(current));
  }

  /** How many events wait, those being sent included. */
  get size() {
    return this.#entries.length;
  }

  /** Whether the last request got no usable answer: nobody should wait for the next. */
  get failing() {
    return this.#trouble !== null;
  }

  /**
   * Whether this session was started for the server of now and not ended
   * since. When not, the session's next event has to be a session_start.
   */
  started(sessionId) {
    const session = this.#sessions.get(sessionId);
    return session !== undefined && session.open && session.target === this.#settings.last?.target;
  }

  /** The instance that has the session, or undefined. */
  ownerOf(sessionId) {
    return this.#owners.get(sessionId);
  }

  /** From now on `owner` has the session, with what waits of it and what comes. */
  own(sessionId, owner) {
    this.#owners.set(sessionId, owner);
    // The one before may be waiting for these events to be sent.
    this.#checkFlushes();
  }

  /** Throws only on an event that cannot be written as JSON, before it is queued. */
  push({ owner = null, event, content = null, toolInput = null }) {
    const { last } = this.#settings;
    if (!last) {
      // Quiet, or never looked: this event is lost, and the look decides
      // about the next one.
      void this.#settings.current();
      return;
    }
    const sessionId = event.session_id;
    const entry = { sessionId, target: last.target, event, content: null, toolInput: null, bytes: 0, sending: false };
    if (last.capturePrompts) entry.content = content;
    if (last.captureToolInputs) entry.toolInput = toolInput;
    this.#measure(entry);
    this.#entries.push(entry);
    if (!this.#owners.has(sessionId)) this.#owners.set(sessionId, owner);
    const session = this.#sessions.get(sessionId);
    if (event.event_type === "session_start") {
      const captures = session?.server === last.server ? session.captures : undefined;
      this.#sessions.set(sessionId, { server: last.server, target: last.target, open: true, captures });
    } else if (event.event_type === "session_end" && session) {
      session.open = false;
    }
    // Alone over the limit: it would cost every other event its content.
    if (entry.bytes > MAX_BYTES) this.#dropContent(entry);
    this.#trim();
    this.#pump();
  }

  /**
   * Send what waits of the sessions `owner` has, for at most `limitMs`, then
   * drop the rest and let go of the sessions. Ends at once when the last
   * request failed, or the first one that does. A session that gets another
   * owner meanwhile is no longer waited for, and nothing of it is dropped.
   */
  async flush(owner, limitMs) {
    const mine = ({ sessionId }) => this.#owners.get(sessionId) === owner;
    if (this.#entries.some(mine) && !this.failing) {
      for (const entry of this.#entries.filter(mine)) this.#waits.delete(entry.sessionId);
      let timer;
      let flush;
      await new Promise((resolve) => {
        flush = () => {
          if (!this.#entries.some(mine) || this.failing) resolve();
        };
        timer = setTimeout(resolve, limitMs);
        this.#flushes.add(flush);
        this.#pump();
      });
      clearTimeout(timer);
      this.#flushes.delete(flush);
    }
    const left = this.#entries.filter(mine);
    for (const entry of left) this.#remove(entry);
    if (left.length > 0) log(`${left.length} events were not sent before OpenCode closed the folder`);
    for (const [sessionId, has] of this.#owners) if (has === owner) this.#owners.delete(sessionId);
    this.#pump();
  }

  #checkFlushes() {
    for (const flush of [...this.#flushes]) flush();
  }

  /** Start what can be sent, and the timer for what has to wait. */
  #pump() {
    clearTimeout(this.#timer);
    this.#timer = null;
    const seen = new Set();
    let next = Infinity;
    for (const entry of this.#entries) {
      if (this.#sending.size >= MAX_SENDING) break;
      if (seen.has(entry.sessionId)) continue;
      seen.add(entry.sessionId);
      if (this.#sending.has(entry.sessionId)) continue;
      const at = this.#waits.get(entry.sessionId)?.at ?? 0;
      if (at <= Date.now()) void this.#deliver(entry);
      else next = Math.min(next, at);
    }
    // With all places taken, the end of a request comes back here.
    if (next < Infinity) {
      this.#timer = setTimeout(() => this.#pump(), next - Date.now());
      // Waiting for a dead server must not keep OpenCode from ending.
      this.#timer.unref?.();
    }
    this.#checkFlushes();
  }

  async #deliver(entry) {
    const { sessionId } = entry;
    this.#sending.add(sessionId);
    entry.sending = true;
    try {
      const settings = await this.#settings.current();
      // The look can have dropped it.
      if (!settings || !this.#entries.includes(entry)) return;
      const body = this.#compose(entry, settings);
      const sent = await sendEvent(settings.server, settings.token, sessionId, body, () => {});
      this.#answered(entry, body, sent, settings);
    } catch (error) {
      // A fault of ours. It must neither reach OpenCode as an unhandled
      // rejection nor come back with every attempt.
      this.#remove(entry);
      log(`an event was dropped: ${error?.name ?? "error"} while sending it`);
    } finally {
      entry.sending = false;
      this.#sending.delete(sessionId);
      this.#pump();
    }
  }

  /** The event as it may leave now. */
  #compose({ sessionId, target, event, content, toolInput }, settings) {
    const known = this.#sessions.get(sessionId);
    const session = known?.target === target ? known : undefined;
    const body = { ...event };
    if (!hasTurn(event)) delete body.turn_id;
    // A session keeps the posture its first start declared, on the server
    // too, so a session that began without content stays without. One whose
    // start was never sent declares nothing, and gets none.
    let captures = session?.captures ?? false;
    if (event.event_type === "session_start") {
      captures = session?.captures ?? settings.capturePrompts;
      body.capture_prompts = captures;
    }
    if (captures && settings.capturePrompts) {
      Object.assign(body, content);
      if (settings.captureToolInputs) Object.assign(body, toolInput);
    }
    return body;
  }

  #answered(entry, body, sent, settings) {
    const { sessionId, event } = entry;
    const still = this.#entries.includes(entry);
    if (sent.accepted) {
      this.#waits.delete(sessionId);
      const session = this.#sessions.get(sessionId);
      // Not when the server changed meanwhile: the answer was the old one's.
      if (event.event_type === "session_start" && session?.target === entry.target) {
        session.captures = body.capture_prompts;
      }
    } else if (still && !refusedForGood(sent, event.timestamp, Date.now())) {
      const failures = (this.#waits.get(sessionId)?.failures ?? 0) + 1;
      const delay = RETRY_DELAYS_MS[Math.min(failures, RETRY_DELAYS_MS.length) - 1];
      this.#waits.set(sessionId, { failures, at: Date.now() + delay });
      this.#failed(settings, sent);
      return;
    } else if (still) {
      this.#waits.delete(sessionId);
      log(`the server refused a ${event.event_type} event (${sent.reason}); it was dropped`);
    }
    this.#remove(entry);
    // Also a refusal is an answer; an answer from a server no longer
    // reported to says nothing about the one that is.
    if (still) this.#reached(settings);
  }

  #failed({ server }, { status, reason }) {
    const refused = status === 401 || status === 403;
    const trouble = `${refused ? "the token was refused by" : "cannot reach"} ${displayServerUrl(server)} (${reason})`;
    // A line per change, not per attempt.
    if (trouble !== this.#trouble) log(`${trouble}; events are kept and sent later`);
    this.#trouble = trouble;
  }

  #reached({ server }) {
    if (this.#trouble === null) return;
    this.#trouble = null;
    const { events, contents } = this.#dropped;
    const lost = events + contents > 0 ? `; dropped meanwhile: ${events} events, the content of ${contents}` : "";
    this.#dropped = { events: 0, contents: 0 };
    log(`${displayServerUrl(server)} answers again${lost}`);
  }

  #settingsChanged(settings) {
    for (const entry of [...this.#entries]) {
      if (entry.target !== settings?.target) {
        this.#remove(entry);
        continue;
      }
      if (!settings.capturePrompts) entry.content = null;
      if (!settings.captureToolInputs) entry.toolInput = null;
      this.#measure(entry);
    }
    for (const [sessionId, session] of this.#sessions) {
      if (settings && session.server !== settings.server) this.#sessions.delete(sessionId);
    }
    if (this.#target !== settings?.target) {
      // What failed was the server before; the next one is tried at once.
      this.#waits.clear();
      this.#trouble = null;
      this.#dropped = { events: 0, contents: 0 };
    }
    this.#target = settings?.target;
  }

  #measure(entry) {
    const bytes = bytesOf(entry.event) + bytesOf(entry.content) + bytesOf(entry.toolInput);
    this.#bytes += bytes - entry.bytes;
    entry.bytes = bytes;
  }

  #dropContent(entry) {
    entry.content = null;
    entry.toolInput = null;
    this.#measure(entry);
    this.#noteDropped("contents");
  }

  #remove(entry) {
    const index = this.#entries.indexOf(entry);
    if (index < 0) return;
    this.#entries.splice(index, 1);
    this.#bytes -= entry.bytes;
  }

  /** Back within the bounds: content first, then events, the oldest first. */
  #trim() {
    while (this.#bytes > MAX_BYTES) {
      const entry = this.#entries.find(({ content, toolInput }) => content || toolInput);
      if (!entry) break;
      this.#dropContent(entry);
    }
    while (this.#bytes > MAX_BYTES || this.#entries.length > MAX_EVENTS) {
      const entry = this.#entries.find(({ sending, event }) => !sending && event.event_type !== "session_start");
      if (!entry) break;
      this.#remove(entry);
      this.#noteDropped("events");
    }
  }

  #noteDropped(what) {
    if (this.#dropped.events + this.#dropped.contents === 0) log("the queue is full: old content is dropped, then old events");
    this.#dropped[what] += 1;
  }
}
