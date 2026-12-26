// The OpenCode plugin's signals against tests/fixtures/session_signals.json,
// the list the worker's capture gate is tested against too. The worker drops
// the tool input of the signals the file marks when a run's capture is off,
// so a signal or a key the file does not have fails here first.
import "./clean_env.mjs";
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, it } from "node:test";

import { SIGNALS, signalOf } from "../opencode/payloads.mjs";
import { opencodeHome } from "./opencode_home.mjs";
import { load, recordings } from "./opencode_replay.mjs";
import { changed, ofType, report, reportServer } from "./opencode_report.mjs";

const SOURCE = "opencode_plugin";
const VOCABULARY = JSON.parse(readFileSync(new URL("../../tests/fixtures/session_signals.json", import.meta.url), "utf8"));
/** Per signal of the plugin, as the file has it: { keys, toolInput }. */
const LISTED = Object.fromEntries(
  Object.entries(VOCABULARY.signals)
    .filter(([, { sources }]) => SOURCE in sources)
    .map(([signal, { sources, tool_input }]) => [signal, { keys: sources[SOURCE].toSorted(), toolInput: tool_input }]),
);
const INPUT_KEYS = VOCABULARY.tool_input_keys.toSorted();

// Long enough to be cut, so that a signal says so too.
const MARK = `captured-content-mark ${"x".repeat(300)}`;
const marksIn = (value) => JSON.stringify(value ?? null).includes("captured-content-mark");

const server = reportServer();

describe("the OpenCode plugin's signals and the shared list", () => {
  it("are the same signals with the same keys, and agree on which carry a tool's input", () => {
    const ours = Object.entries(SIGNALS).map(([signal, { keys, toolInput }]) => [signal, { keys: keys.toSorted(), toolInput }]);
    assert.deepEqual(Object.fromEntries(ours), LISTED);
  });

  it("are made in one place, by the names of the table", async (t) => {
    // What OpenCode runs: the plugin's own modules and the shared ones.
    const box = opencodeHome(t);
    await box.load("copy");
    const code = join(box.agent, "code", "copy");
    const files = readdirSync(code, { recursive: true }).filter((name) => name.endsWith(".mjs"));
    /** [file, match] of every place `pattern` is found in. */
    const places = (pattern) => files.flatMap((name) => [...readFileSync(join(code, name), "utf8").matchAll(pattern)].map((match) => [name, match]));

    const named = places(/["'`]session_signal["'`]/g).map(([name]) => name);
    assert.deepEqual(named, [join("opencode", "payloads.mjs")], "a signal is made by signalOf alone");

    const calls = places(/(?<!function )\bsignalOf\((?:"(\w+)")?/g).map(([, [, signal]]) => signal);
    assert.ok(!calls.includes(undefined), "signalOf is called with the signal's name, not with a variable");
    assert.deepEqual([...new Set(calls)].sort(), Object.keys(LISTED).sort());
  });

  for (const [signal, { keys, toolInput }] of Object.entries(LISTED)) {
    it(`${signal}: has the listed keys, whatever it is given`, () => {
      const data = { ...Object.fromEntries(keys.map((key) => [key, "about"])), unlisted: MARK, command: MARK };
      const input = Object.fromEntries(["file_path", "command", "query", "pattern", "prompt", "description"].map((key) => [key, MARK]));
      const made = signalOf(signal, { unique: "u", at: 0, turn: null }, data, { input });
      assert.deepEqual(Object.keys(made.fields.signal_data).sort(), keys);
      const { toolInput: laid, ...sent } = made;
      assert.ok(!marksIn(sent), "tool input beside what is sent while tool inputs are not captured");
      const more = Object.keys(laid?.signal_data ?? {}).filter((key) => !keys.includes(key));
      assert.deepEqual([Object.keys(laid ?? {}), more.sort()], toolInput ? [["signal_data"], INPUT_KEYS] : [[], []]);
    });
  }
});

// Under these names the records of a recording hold what a person, a model or
// a tool wrote. `resources` and `save` are what a permission is asked for,
// taken from the tool's input. Names, ids, folders and the settings of MCP
// servers are under others and stay.
const TEXTS = new Set([
  "body",
  "delta",
  "description",
  "feedback",
  "input",
  "message",
  "messages",
  "output",
  "reasoningEncryptedContent",
  "resources",
  "save",
  "text",
  "title",
]);

// What the recorder leaves in place of a text (tests/otlp/content_rule.py). A
// text it keeps whole, such as a line of our own files, does not look like it.
const PLACEHOLDER = /\[[^\]:]+: \d+ characters\]|\[(?:dropped|cut) by the recorder\]|\[opaque\]/;

/** `value` with every string in one of TEXTS replaced by MARK. */
function marked(value, inText = false) {
  if (typeof value === "string") return inText ? MARK : value;
  if (Array.isArray(value)) return value.map((one) => marked(one, inText));
  if (value === null || typeof value !== "object") return value;
  return Object.fromEntries(Object.entries(value).map(([key, one]) => [key, marked(one, inText || TEXTS.has(key))]));
}

/** The recording `name` with MARK in place of what was written in it. */
const written = (name, change = () => {}) =>
  changed(name, (record) => {
    change(record);
    if (record.kind === "event" || record.kind === "hook") record.data = marked(record.data);
    // An answer keeps the question it is found by.
    if (record.kind === "answer") record.data.result = marked(record.data.result);
  });

const PLAYED = [
  ...recordings().filter((name) => load(name).major === 2).map((name) => [name, () => written(name)]),
  [
    "a server in no settings",
    () =>
      written("2.6.7/mcp-direct", (record) => {
        if (record.name === "mcp.transform") record.data.result = [];
      }),
  ],
];

describe("the signals of every recording of OpenCode 2", () => {
  it("are looked for in recordings where no text the recorder replaced is left unmarked", () => {
    for (const [name, recording] of PLAYED) {
      for (const { kind, name: type, data } of recording().records) {
        const [left] = JSON.stringify(data).match(PLACEHOLDER) ?? [];
        assert.equal(left, undefined, `${name}: a text of ${kind} ${type} is under a name TEXTS lacks`);
      }
    }
  });

  it("have every listed key and no text, but for a tool's input where the list says so", async (t) => {
    const sent = {};
    for (const [name, recording] of PLAYED) {
      for (const saved of [{}, { capture_tool_inputs: false }, { capture_prompts: false }]) {
        await t.test(`${name} ${JSON.stringify(saved)}`, async (t) => {
          const { events, box } = await report(t, server, recording(), { saved });
          assert.equal(box.log(), "");
          for (const { signal, signal_data: data, content, ...rest } of ofType(events, "session_signal")) {
            const listed = LISTED[signal];
            assert.ok(listed, `${signal} is not in session_signals.json for ${SOURCE}`);
            assert.ok(!marksIn(rest), `${signal}: a text beside signal_data and content`);
            if (saved.capture_prompts === false) assert.equal(content, null);
            const seen = (sent[signal] ??= { keys: new Set(), toolInput: false });
            for (const [key, value] of Object.entries(data)) {
              if (listed.keys.includes(key)) {
                assert.ok(!marksIn(value), `${signal}: a text under ${key}, which is listed as metadata`);
                seen.keys.add(key);
                continue;
              }
              assert.ok(listed.toolInput && INPUT_KEYS.includes(key), `${signal}: ${key} is not in session_signals.json for ${SOURCE}`);
              assert.deepEqual(saved, {}, `${signal}: ${key} sent while tool inputs are not captured`);
              seen.toolInput = true;
            }
          }
        });
      }
    }
    const seen = Object.entries(sent).map(([signal, { keys, toolInput }]) => [signal, { keys: [...keys].sort(), toolInput }]);
    assert.deepEqual(Object.fromEntries(seen), LISTED);
  });
});
