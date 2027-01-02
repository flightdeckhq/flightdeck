import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ENTRIES_DRAWN, PromptViewer } from "@/components/session/PromptViewer";
import type { EventContent } from "@/lib/types";

// A long conversation: every list of the Prompts tab draws its first
// ENTRIES_DRAWN entries and a button for as many more, whoever's view it is.

let stored: EventContent | null = null;

vi.mock("@/lib/api", () => ({
  fetchEventContent: vi.fn(() => Promise.resolve(stored)),
}));

const base = {
  session_id: "s",
  system_prompt: null,
  messages: [],
  tools: null,
  response: null,
  captured_at: "2027-01-02T00:00:00Z",
};
const TWO_AND_A_HALF = ENTRIES_DRAWN * 2 + ENTRIES_DRAWN / 2;
const many = <T,>(entry: (i: number) => T, count = TWO_AND_A_HALF) => Array.from({ length: count }, (_, i) => entry(i));
const said = (i: number) => `said ${i}`;

async function open(content: Partial<EventContent>, eventId = "e-long"): Promise<ReturnType<typeof render>> {
  stored = { ...base, event_id: eventId, provider: "openai", model: "m", ...content } as EventContent;
  const view = render(<PromptViewer eventId={eventId} eventType="post_call" />);
  await waitFor(() => expect(view.container.querySelector("[data-testid]")).not.toBeNull());
  return view;
}

const entries = () => screen.queryAllByText(/^said \d+$/).map((el) => el.textContent);
const more = () => screen.queryByTestId("show-more-entries");

const LISTS: [string, string, Partial<EventContent>][] = [
  ["OpenAI messages", "messages", { messages: many((i) => ({ role: "user", content: said(i) })) }],
  ["an Anthropic message's blocks", "blocks", { provider: "anthropic", messages: [{ role: "user", content: many((i) => ({ type: "text", text: said(i) })) }] }],
  ["a Responses call's input", "input items", { input: many((i) => ({ role: "user", content: said(i) })), response: { object: "response", output: [] } }],
  ["a Responses call's output", "output items", { input: null, response: { object: "response", output: many((i) => ({ type: "message", content: said(i) })) } }],
  ["a legacy completion's prompts", "prompts", { input: many(said), response: { object: "text_completion" } }],
  ["Gemini contents", "contents", { provider: "google", input: many((i) => ({ role: "user", parts: [{ text: said(i) }] })), response: { candidates: [] } }],
  ["a Gemini turn's parts", "parts", { provider: "google", input: [{ role: "user", parts: many((i) => ({ text: said(i) })) }], response: { candidates: [] } }],
  ["an interaction's input", "inputs", { provider: "google", input: many((i) => ({ type: "text", text: said(i) })), response: {} }],
  ["an interaction's steps", "steps", { provider: "google", input: null, response: { object: "interaction", steps: many((i) => ({ type: "model_output", content: [{ type: "text", text: said(i) }] })) } }],
  ["an OpenTelemetry call's messages", "messages", { provider: "otel_genai", messages: many((i) => ({ role: "user", content: said(i) })) }],
  ["declared tools", "tools", { tools: many((i) => ({ name: `t${i}`, description: said(i) })) }],
  ["a plugin's tool results", "blocks", { response: many((i) => ({ type: "text", text: said(i) })) }],
];

describe("PromptViewer: a list longer than the tab draws at once", () => {
  it.each(LISTS)("%s: the first ones, then the rest a press at a time", async (_, noun, content) => {
    await open(content);
    expect(entries()).toEqual(many(said, ENTRIES_DRAWN));
    expect(more()).toHaveTextContent(`Show ${ENTRIES_DRAWN} more ${noun} (${TWO_AND_A_HALF - ENTRIES_DRAWN} not shown)`);
    fireEvent.click(more()!);
    expect(entries()).toEqual(many(said, ENTRIES_DRAWN * 2));
    expect(more()).toHaveTextContent(`Show ${ENTRIES_DRAWN / 2} more ${noun} (${ENTRIES_DRAWN / 2} not shown)`);
    fireEvent.click(more()!);
    expect(entries()).toEqual(many(said));
    expect(more()).toBeNull();
  });

  it("a list of exactly as many as it draws has no button, and its title counts every entry", async () => {
    const { unmount } = await open({ messages: many((i) => ({ role: "user", content: said(i) }), ENTRIES_DRAWN) });
    expect(entries()).toHaveLength(ENTRIES_DRAWN);
    expect(more()).toBeNull();
    unmount();
    await open({ messages: many((i) => ({ role: "user", content: said(i) })) });
    expect(screen.getByRole("button", { name: /^Messages/ })).toHaveTextContent(`(${TWO_AND_A_HALF})`);
  });

  it("keyboard focus goes to the first entry a press adds", async () => {
    await open({ messages: many((i) => ({ role: "user", content: said(i) })) });
    for (const first of [ENTRIES_DRAWN, ENTRIES_DRAWN * 2]) {
      more()!.focus();
      fireEvent.click(more()!);
      expect(screen.getByTestId(`prompt-box-message-${first}`)).toHaveFocus();
    }
  });

  it("another call's list starts at its own beginning", async () => {
    const messages = many((i) => ({ role: "user", content: said(i) }));
    const { rerender } = await open({ messages });
    fireEvent.click(more()!);
    expect(entries()).toHaveLength(ENTRIES_DRAWN * 2);
    stored = { ...stored!, event_id: "e-next" };
    rerender(<PromptViewer eventId="e-next" eventType="post_call" />);
    await waitFor(() => expect(entries()).toHaveLength(ENTRIES_DRAWN));
  });

  it("a tool's reply past the limit still names the call it answers", async () => {
    const call = { role: "assistant", tool_calls: [{ id: "c1", type: "function", function: { name: "look_up", arguments: "{}" } }] };
    await open({
      messages: [call, ...many((i) => ({ role: "user", content: said(i) }), ENTRIES_DRAWN), { role: "tool", tool_call_id: "c1", content: "found" }],
    });
    fireEvent.click(more()!);
    expect(within(screen.getByTestId(`prompt-box-message-${ENTRIES_DRAWN + 1}`)).getByTestId("tool-reply-target")).toHaveTextContent("look_up");
  });
});
