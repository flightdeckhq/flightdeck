import { readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, waitFor } from "@testing-library/react";
import { PromptViewer } from "@/components/session/PromptViewer";
import { SyntaxJson, TEXT_SAFE_SYNTAX_COLORS } from "@/components/ui/syntax-json";
import type { EventContent } from "@/lib/types";

// The markup of highlighted JSON, every byte: a text that holds JSON, a JSON
// document with every kind of token, and texts full of quotation marks and
// escapes, drawn alone and in a call's Prompts tab.
// fixtures/syntax-json-pinned.json holds it, so that no other change can alter
// what any of them look like; SyntaxJson.test.tsx says what has a colour.
// Set CAPTURE_PINNED_MARKUP=1 to write the file again from the component in
// place, only for a change meant to alter this markup, and check its diff.

const PINNED_FILE = resolve(__dirname, "fixtures/syntax-json-pinned.json");
const CAPTURE = process.env.CAPTURE_PINNED_MARKUP === "1";

const DOCUMENT = {
  text: "a word",
  empty: "",
  number: 12,
  fraction: 1.25,
  negative: -3,
  exponent: 1e21,
  yes: true,
  no: false,
  nothing: null,
  list: [1, "two", false, null, [], {}],
  nested: { deep: { deeper: ["x", { y: 0 }] } },
  "a key with spaces": "a: b",
  "a \"quoted\" key": "it's <b>bold</b> & \"loud\"",
  "a & b": "c & d",
  "back\\slash\\": "C:\\temp\\",
  "": "an empty key",
};

const VALUES: Record<string, unknown> = {
  "a JSON document with every kind of token": DOCUMENT,
  "a text that holds JSON": JSON.stringify(DOCUMENT),
  "a text that holds indented JSON": JSON.stringify(DOCUMENT, null, 2),
  "a text that holds JSON that holds JSON as text": JSON.stringify({ body: JSON.stringify(DOCUMENT) }),
  "quotation marks and escapes": '"""" \\ \\\\ \\" "a": "b" \t\n\r\u0000\u2028 \'single\' & &quot; &amp;quot; <"> "end": ',
  "a quotation mark last": 'say "',
  "a backslash last": "C:\\",
  "a colon after a quotation mark, on a value": { "a & b": ": c", "d & \"e": " : f", g: "\" : 1", h: '"i": 2, "j": true' },
  "keys that hold quotation marks and entities": { "\"": 1, "\"&\"": 2, "&\"x": 3, "<\"y\">": 4, "\\\"": 5 },
  "a list of texts": ["\"a\": 1", "b & \"c\": null", ":", "\":"],
  "a number": 7,
};

let stored: unknown = null;

vi.mock("@/lib/api", () => ({
  fetchEventContent: vi.fn(() => Promise.resolve(stored)),
}));

function drawnAlone(): Record<string, string> {
  return Object.fromEntries(
    Object.entries(VALUES).map(([name, value]) => {
      const { container, unmount } = render(
        <>
          <SyntaxJson data={value} />
          <SyntaxJson data={value} wrap colors={TEXT_SAFE_SYNTAX_COLORS} />
        </>,
      );
      const html = container.innerHTML;
      unmount();
      return [name, html];
    }),
  );
}

/** A call whose prompt, tool call, tool result and response hold them. */
const CALL: EventContent = {
  event_id: "e-syntax-json",
  session_id: "s",
  provider: "anthropic",
  model: "claude-sonnet-4-5",
  system_prompt: "Answer as {\"answer\": \"…\"} only.",
  messages: [
    { role: "user", content: VALUES["a text that holds JSON"] },
    { role: "user", content: `Read this: ${JSON.stringify(DOCUMENT)}` },
    { role: "assistant", content: [{ type: "tool_use", id: "t", name: "write", input: { body: VALUES["quotation marks and escapes"], json: VALUES["a text that holds JSON"] } }] },
    { role: "user", content: [{ type: "tool_result", tool_use_id: "t", content: JSON.stringify({ stdout: VALUES["a text that holds JSON"], file: DOCUMENT }) }] },
  ],
  tools: null,
  response: { content: [{ type: "text", text: VALUES["quotation marks and escapes"] }], usage: { input_tokens: 3, output_tokens: 2 } },
  captured_at: "2026-12-30T00:00:00Z",
};

async function drawnInTheTab(): Promise<Record<string, string>> {
  stored = CALL;
  const { container, unmount } = render(<PromptViewer eventId={CALL.event_id} eventType="post_call" />);
  await waitFor(() => expect(container.querySelector('[data-view="rendered"]')).not.toBeNull());
  const rendered = container.innerHTML;
  container.querySelectorAll('[data-testid$="-toggle"] button:last-child').forEach((button) => fireEvent.click(button));
  expect(container.querySelector('[data-view="rendered"]')).toBeNull();
  const json = container.innerHTML;
  unmount();
  return { "the Prompts tab, Rendered": rendered, "the Prompts tab, JSON": json };
}

describe("highlighted JSON looks as it did", () => {
  if (CAPTURE) {
    it("captures the markup", async () => {
      writeFileSync(PINNED_FILE, `${JSON.stringify({ ...drawnAlone(), ...(await drawnInTheTab()) }, null, 2)}\n`);
    });
    return;
  }
  const expected = JSON.parse(readFileSync(PINNED_FILE, "utf8")) as Record<string, string>;
  it.each(Object.keys(VALUES))("%s", (name) => {
    expect(drawnAlone()[name]).toBe(expected[name]);
  });
  it("in a call's Prompts tab, in both views", async () => {
    for (const [name, html] of Object.entries(await drawnInTheTab())) expect(html, name).toBe(expected[name]);
  });
});
