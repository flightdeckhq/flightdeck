// The Claude Code plugin's signals against
// tests/fixtures/session_signals.json, the list the worker's capture gate is
// tested against too. The worker drops the tool input of the signals the file
// marks when a run's capture is off, so a hook that puts tool input in a
// signal the file does not mark would have it stored: it fails here first.

import "./clean_env.mjs";
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { SIGNAL_HOOKS, TOOL_INPUT_SIGNALS, buildSignalEvent } from "../hooks/scripts/claude_code/signals.mjs";

const SOURCE = "claude_code_plugin";
const VOCABULARY = JSON.parse(
  readFileSync(new URL("../../tests/fixtures/session_signals.json", import.meta.url), "utf8"),
);
const OURS = Object.fromEntries(
  Object.entries(VOCABULARY.signals).filter(([, entry]) => SOURCE in entry.sources),
);

const MARK = "tool-input-mark";

// Every place a hook payload holds a tool's input or output, marked.
const MARKED = {
  tool_input: {
    file_path: MARK,
    command: `${MARK} ${"x".repeat(300)}`, // long enough to be cut
    query: MARK,
    pattern: MARK,
    prompt: MARK,
    description: MARK,
    content: MARK,
  },
  tool_response: { stdout: MARK },
  tool_output: MARK,
  tool_result: MARK,
};

/**
 * A hook payload that has every field it is asked for, so a field a hook
 * starts to read shows up in signal_data without this test naming it.
 */
function hookEvent(fields) {
  return new Proxy(fields, {
    get: (target, field) => (field in target ? target[field] : `value of ${String(field)}`),
  });
}

function signalOf(hookName, { captureToolInputs, mcpServer }) {
  return buildSignalEvent({
    hookName,
    hookEvent: hookEvent({ ...MARKED, hook_event_name: hookName, mcp_server: mcpServer }),
    basePayload: { session_id: "s1" },
    capturePrompts: false,
    captureToolInputs,
  });
}

const sorted = (values) => [...values].sort();

describe("the plugin's signals and the shared list", () => {
  it("are the same signals", () => {
    const sent = SIGNAL_HOOKS.map((hook) => signalOf(hook, { captureToolInputs: true }).signal);
    assert.deepEqual(sorted(sent), sorted(Object.keys(OURS)));
  });

  it("agree on which signals carry a tool's input", () => {
    const listed = Object.keys(OURS).filter((signal) => OURS[signal].tool_input);
    assert.deepEqual(sorted(TOOL_INPUT_SIGNALS), sorted(listed));
  });

  for (const hook of SIGNAL_HOOKS) {
    it(`${hook}: tool input only where the list says so, and only listed keys`, () => {
      const on = signalOf(hook, { captureToolInputs: true });
      const entry = OURS[on.signal];
      assert.ok(entry, `${on.signal} is not in session_signals.json for ${SOURCE}`);

      const { signal_data: data, ...rest } = on;
      assert.ok(!JSON.stringify(rest).includes(MARK), "tool input outside signal_data");
      const marked = Object.keys(data).filter((key) => String(data[key]).includes(MARK));
      assert.equal(marked.length > 0, entry.tool_input, `${on.signal} holds tool input in: ${marked.join(", ") || "none"}`);

      // With the input switched off, what is left is the metadata. The
      // two calls, a built-in tool's and an MCP tool's, together
      // hold every metadata key.
      const off = signalOf(hook, { captureToolInputs: false });
      const mcp = signalOf(hook, { captureToolInputs: true, mcpServer: { name: "files" } });
      const metadata = new Set([...Object.keys(off.signal_data), ...Object.keys(mcp.signal_data)]);
      assert.deepEqual(sorted(metadata), sorted(entry.sources[SOURCE]));
      assert.ok(!JSON.stringify([off, mcp]).includes(MARK), "tool input sent without tool-input capture, or of an MCP tool");

      const input = Object.keys(data).filter((key) => !metadata.has(key));
      assert.deepEqual(sorted(input), entry.tool_input ? sorted(VOCABULARY.tool_input_keys) : []);
    });
  }
});
