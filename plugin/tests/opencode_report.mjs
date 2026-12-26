// Plays a recording of OpenCode to the installed plugin and collects the
// events it sends. Import ./clean_env.mjs before this.
import { after, before } from "node:test";

import { setLog } from "../hooks/scripts/core/log.mjs";
import { assertIngestionContract, startFaultyServer } from "./contract_harness.mjs";
import { opencodeHome } from "./opencode_home.mjs";
import { load, Replay } from "./opencode_replay.mjs";

/** A server for the tests of one file, as { url, capture }. */
export function reportServer() {
  const server = {};
  before(async () => {
    server.capture = await startFaultyServer();
    server.url = `http://127.0.0.1:${server.capture.port}`;
  });
  after(() => {
    setLog(null);
    server.capture.server.closeAllConnections();
    server.capture.server.close();
  });
  return server;
}

/** What the instances of all folders share, for the settings file of `box`, once one opened. */
export const sharedBy = (box) =>
  [...(globalThis[Symbol.for("flightdeck.opencode.shared")]?.values() ?? [])].map((sets) => sets.get(box.files.settings)).find(Boolean);

/**
 * A recording about to be played to an installed plugin that reports to
 * `server`. The clock is the recording's. `recording` is a name, or one that
 * `load` returned and the test changed; `given` changes the ctx the plugin
 * gets. Every instance gets modules of its own, as OpenCode 2 gives it.
 * `behind` is Replay's.
 */
export async function reporting(t, server, recording, { saved = {}, given = (ctx) => ctx, behind = false } = {}) {
  const box = opencodeHome(t);
  const save = (settings = {}) => box.save({ server: server.url, ...saved, ...settings });
  save();
  const played = typeof recording === "string" ? load(recording) : recording;
  const copies = new Map();
  for (const inst of new Set(played.records.map((record) => record.inst))) {
    const installed = await box.load(`copy-${inst}`);
    copies.set(inst, { ...installed, setup: (ctx) => installed.setup(ctx.session ? given(ctx) : ctx) });
  }
  const settled = () => Promise.all([...(sharedBy(box)?.sessions.values() ?? [])].map(({ owner }) => owner.settled()));
  const replay = new Replay(played, (inst) => copies.get(inst), { settled, behind });
  t.mock.method(Date, "now", () => replay.now);
  // What the last instance left for a next one is not the next test's.
  t.after(() => delete globalThis[Symbol.for("flightdeck.opencode")]);
  const from = server.capture.accepted().length;
  return {
    box,
    save,
    replay,
    settled,
    /** What the server has of it, every event as ingestion would take it. */
    sent() {
      const events = server.capture.accepted().slice(from);
      for (const event of events) assertIngestionContract(event);
      return events;
    },
  };
}

/** Play all of it. The plugin has sent everything when its instances closed. */
export async function report(t, server, recording, options) {
  const played = await reporting(t, server, recording, options);
  await played.replay.run();
  return { ...played, events: played.sent() };
}

/** The recording `name` with its records changed by `change(record)`; one it answers false for is left out. */
export function changed(name, change) {
  const recording = load(name);
  recording.records = recording.records.filter((record) => change(record) !== false);
  return recording;
}

/** Move the records of `recording` from the place `from` on by `ms`. */
export function later(recording, from, ms) {
  for (const record of recording.records.slice(from)) {
    record.t += ms;
    if (record.kind === "event") record.data.created += ms;
  }
  return recording;
}

/** The recording `name` with the records from the first that `match` is true for `ms` on. */
export function delayed(name, match, ms) {
  const recording = load(name);
  return later(recording, recording.records.findIndex(match), ms);
}

/** Set variables of the process OpenCode runs in, until the test `t` ends. */
export function setEnv(t, variables) {
  Object.assign(process.env, variables);
  t.after(() => {
    for (const name of Object.keys(variables)) delete process.env[name];
  });
}

export const ofType = (events, ...types) => events.filter((event) => types.includes(event.event_type));

/** By OpenCode's session, in the order they began: [id, events]. */
export function bySession(events) {
  const names = new Map(ofType(events, "session_start").map((e) => [e.session_id, e.context.opencode_session_id]));
  return [...names].map(([id, name]) => [name, events.filter((event) => event.session_id === id)]);
}
