import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { PromptViewer, isInteractionContent } from "@/components/session/PromptViewer";
import type { EventContent } from "@/lib/types";

// The Prompts tab's view of a Gemini Interactions call, in the API's own
// terms: the request's input, system instruction and tools, and the
// interaction it answered with, step by step. The shapes are the ones the
// sensor stores (sensor/tests/unit/test_provider_google_interactions.py and
// test_interceptor_google_interactions.py): the request body as sent, the
// answer as received or as a stream's events assemble it.

let stored: EventContent | null = null;

vi.mock("@/lib/api", () => ({
  fetchEventContent: vi.fn(() => Promise.resolve(stored)),
}));

const MODEL = "gemini-3.1-flash-lite";
const text = (value: string) => ({ type: "text", text: value });
const WEATHER_TOOL = {
  type: "function",
  name: "get_weather",
  description: "The current weather in a city.",
  parameters: { type: "object", properties: { city: { type: "string" }, unit: { type: ["string", "null"] } }, required: ["city"] },
};

/** The content of one interaction. */
function interaction(
  input: unknown,
  steps: unknown[] | undefined,
  answer: Record<string, unknown> = {},
  request: Partial<EventContent> = {},
): EventContent {
  return {
    event_id: "e-interaction",
    session_id: "s",
    provider: "google",
    model: MODEL,
    system_prompt: null,
    messages: [],
    tools: null,
    input,
    response: { id: "v1_1", object: "interaction", status: "completed", model: MODEL, ...(steps ? { steps } : {}), ...answer },
    captured_at: "2027-01-02T00:00:00Z",
    ...request,
  };
}

async function open(content: EventContent): Promise<void> {
  stored = content;
  render(<PromptViewer eventId={content.event_id} eventType="post_call" />);
  await screen.findByText("google");
}

const box = (name: string) => screen.getByTestId(`prompt-box-${name}`);
const steps = () => within(box("response")).getAllByTestId("interaction-step");
const stepTypes = () => steps().map((el) => el.dataset.stepType);

beforeEach(() => {
  stored = null;
});

describe("PromptViewer: a Gemini interaction, in the API's terms", () => {
  it("a plain call: its instruction, its input and the steps of its answer", async () => {
    await open(
      interaction(
        "Say hi.",
        [{ type: "thought", signature: "QUJDREVG" }, { type: "model_output", content: [text("Hi there.")] }],
        { usage: { total_tokens: 346, total_input_tokens: 11, total_output_tokens: 90, total_tool_use_tokens: 0, total_thought_tokens: 245 } },
        { system_prompt: "Answer in at most five words." },
      ),
    );
    expect(screen.getByTestId("prompt-viewer-interaction")).toBeInTheDocument();
    expect(screen.queryByTestId("prompt-viewer-gemini")).toBeNull();
    expect(screen.getAllByRole("button", { expanded: true }).map((b) => b.textContent)).toEqual(["System instruction", "Input", "Response"]);
    expect(box("system")).toHaveTextContent("Answer in at most five words.");
    expect(box("input")).toHaveTextContent("Say hi.");
    expect(stepTypes()).toEqual(["thought", "model_output"]);
    expect(steps()[0]).toHaveTextContent("thought(no summary)");
    expect(steps()[1]).toHaveTextContent("model_outputHi there.");
    expect(box("response")).toHaveTextContent("Tokens in: 11 · Tokens out: 335");
    // It ended as asked, so its status says nothing.
    expect(screen.queryByTestId("interaction-status")).toBeNull();

    // The signature is named, and its bytes are in the JSON view alone.
    expect(within(box("response")).getByTestId("interaction-signature")).toHaveTextContent("signature · opaque bytes, in JSON");
    expect(document.body).not.toHaveTextContent("QUJDREVG");
    fireEvent.click(screen.getByTestId("prompt-box-response-json"));
    expect(JSON.parse(box("response-json-view").textContent!)).toEqual(stored!.response);
  });

  it("a function tool is one box, by its name, with its parameters' types", async () => {
    await open(
      interaction(
        "What is the weather in Paris?",
        [{ type: "function_call", id: "call_1", name: "get_weather", arguments: { city: "Paris" } }],
        { status: "requires_action" },
        { tools: [WEATHER_TOOL] },
      ),
    );
    expect(screen.getByRole("button", { name: /^Tools\s*\(1\)$/ })).toBeInTheDocument();
    expect(box("tool-0")).toHaveTextContent("get_weather");
    expect(box("tool-0")).toHaveTextContent("The current weather in a city.");
    expect(box("tool-0")).toHaveTextContent("city·stringunit·string | null");
    expect(screen.queryByTestId("prompt-box-tool-1")).toBeNull();
    const call = within(steps()[0]!).getByTestId("content-block-tool-use");
    expect(call).toHaveTextContent("get_weathercity:Paris");
    expect(screen.getByTestId("interaction-status")).toHaveTextContent("status · requires_action");
  });

  it("the turn that answers the call: the result under the function it answers", async () => {
    const call = { type: "function_call", id: "call_1", name: "get_weather", arguments: { city: "Paris" } };
    await open(
      interaction(
        [
          { type: "user_input", content: [text("What is the weather in Paris?")] },
          call,
          { type: "function_result", call_id: "call_1", result: "sunny, 21 C" },
          { type: "function_result", call_id: "call_1", name: "get_weather", result: { sky: "clear" }, is_error: true },
          { type: "function_result", call_id: "gone", result: [text("no such city")] },
        ],
        [{ type: "model_output", content: [text("Sunny.")] }],
        {},
        { tools: [WEATHER_TOOL] },
      ),
    );
    expect(screen.getByRole("button", { name: /^Input\s*\(5\)$/ })).toBeInTheDocument();
    expect(box("input-0").children[0]).toHaveTextContent("user_input");
    expect(box("input-0")).toHaveTextContent("What is the weather in Paris?");
    expect(box("input-1").children[0]).toHaveTextContent("function_call");
    for (const i of [2, 3]) expect(within(box(`input-${i}`)).getByTestId("tool-reply-target")).toHaveTextContent("get_weather");
    expect(box("input-2")).toHaveTextContent("sunny, 21 C");
    expect(box("input-3")).toHaveTextContent("sky:clear");
    expect(box("input-3")).toHaveTextContent("is_error:true");
    // A call that is not in the input names nothing.
    expect(within(box("input-4")).queryByTestId("tool-reply-target")).toBeNull();
    expect(box("input-4")).toHaveTextContent("no such city");
  });

  it.each([
    ["one content", text("Name a tree."), "input", /^Input$/],
    ["a list of contents", [text("Name a tree.")], "input-0", /^Input\s*\(1\)$/],
  ])("input given as %s", async (_, input, name, title) => {
    await open(interaction(input, [{ type: "model_output", content: [text("Oak.")] }]));
    expect(screen.getByRole("button", { name: title })).toBeInTheDocument();
    expect(box(name).children[0]).toHaveTextContent("text");
    expect(box(name)).toHaveTextContent("Name a tree.");
  });

  it("media is named by its type, its size and where it is, never printed", async () => {
    const data = "A".repeat(16_384);
    await open(
      interaction(
        [
          { type: "image", mime_type: "image/png", data },
          { type: "document", mime_type: "application/pdf", uri: "https://example.com/a.pdf" },
          { type: "audio", mime_type: "audio/wav", data: `${data}… [flightdeck: kept 16384 of 4194304 bytes to fit the event size limit]` },
        ],
        [{ type: "model_output", content: [{ type: "video", mime_type: "video/mp4", uri: "data:video/mp4;base64,AAAA" }, { type: "a_new_content", value: 1 }] }],
      ),
    );
    expect(screen.getAllByTestId("interaction-media").map((el) => el.textContent)).toEqual([
      "[image · image/png · 12.0 KB]",
      "[document · application/pdf · https://example.com/a.pdf]",
      "[audio · audio/wav · 3.0 MB · cut to fit the event size limit]",
      "[video · video/mp4 · data URL]",
    ]);
    expect(document.body).not.toHaveTextContent("AAAA");
    expect(within(box("response")).getByTestId("pretty-json")).toHaveTextContent('"type": "a_new_content"');
  });

  it("the tools Google and an MCP server host: each by its type, with what it was asked and what it gave", async () => {
    await open(
      interaction(
        "Who won?",
        [
          { type: "google_search_call", id: "g1", search_type: "web_search", signature: "QUJE", arguments: { queries: ["cup final"] } },
          { type: "google_search_result", call_id: "g1", is_error: false, result: [{ search_suggestions: "final" }] },
          { type: "code_execution_call", id: "x1", arguments: { language: "python", code: "a = 1\nprint(a)" } },
          { type: "code_execution_result", call_id: "x1", result: "1" },
          { type: "mcp_server_tool_call", id: "m1", server_name: "scores", name: "lookup", arguments: { year: 2022 } },
          { type: "mcp_server_tool_result", call_id: "m1", server_name: "scores", result: [text("Argentina")] },
          { type: "file_search_call", id: "f1" },
          { type: "file_search_result", call_id: "f1" },
          { type: "model_output", content: [{ ...text("Argentina."), annotations: [{ type: "url_citation", url: "https://example.com/final" }] }] },
        ],
        {},
        { tools: [{ type: "google_search" }, { type: "mcp_server", name: "scores", url: "https://example.com/mcp" }] },
      ),
    );
    expect(box("tool-0")).toHaveTextContent("google_search");
    expect(box("tool-0")).toHaveTextContent("(no settings)");
    expect(box("tool-1")).toHaveTextContent("mcp_server");
    expect(box("tool-1")).toHaveTextContent("url:https://example.com/mcp");

    const shown = steps().map((el) => el.textContent);
    expect(shown[0]).toMatch(/^google_search_callsearch_type:web_search.*queries.*cup final.*signature · opaque bytes, in JSON$/s);
    expect(shown[1]).toMatch(/^google_search_result.*"search_suggestions": "final"/s);
    expect(shown[1]).not.toContain("is_error");
    expect(shown[2]).toContain("a = 1\nprint(a)");
    expect(shown[3]).toBe("code_execution_result1");
    expect(shown[4]).toBe("mcp_server_tool_callserver_name:scoreslookupyear:2022");
    expect(shown[5]).toBe("mcp_server_tool_result · lookupArgentinaserver_name:scores");
    expect(shown[6]).toBe("file_search_call(no arguments)");
    expect(shown[7]).toBe("file_search_result(no result)");
    expect(shown[8]).toBe("model_outputArgentina.");
  });

  it("a thought's summary is apart from the answer", async () => {
    await open(interaction("Plan.", [{ type: "thought", summary: [text("First the map.")], signature: "QUJD" }, { type: "model_output", content: [text("Done.")] }]));
    expect(steps()[0]).toHaveTextContent("thoughtFirst the map.");
    const summary = within(steps()[0]!).getByText("First the map.");
    expect(summary.style.color).toBe("var(--text-secondary)");
  });

  it("a field the view has no place for follows what its step shows", async () => {
    await open(
      interaction("Go.", [
        { type: "thought", effort: "high", signature: "QUJD" },
        { type: "thought", summary: "not a list" },
        { type: "model_output", content: [text("Done.")], a_new_field: 7 },
        { type: "url_context_call", id: "u1", arguments: { urls: ["https://example.com/"] }, a_new_field: 8 },
      ]),
    );
    const shown = steps().map((el) => el.textContent);
    expect(shown[0]).toBe("thought(no summary)effort:highsignature · opaque bytes, in JSON");
    expect(shown[1]).toBe("thought(no summary)summary:not a list");
    expect(shown[2]).toBe("model_outputDone.a_new_field:7");
    expect(shown[3]).toContain("a_new_field:8");
  });

  it("a stream cut inside its arguments shows the text received", async () => {
    await open(interaction("Weather?", [{ type: "function_call", id: "f1", name: "get_weather", arguments: '{"city": "Pa' }], { status: "in_progress" }));
    expect(within(steps()[0]!).getByTestId("content-block-tool-use")).toHaveTextContent('get_weather{"city": "Pa');
  });

  it.each([
    ["a stream left at its first event", { status: null }, null],
    ["a background run that had not finished", { status: "in_progress" }, "status · in_progress"],
  ])("%s has no steps, and says so", async (_, answer, status) => {
    await open(interaction("Count to fifty.", undefined, answer));
    expect(box("response")).toHaveTextContent(/\(no steps\)/);
    expect(screen.queryByTestId("interaction-status")?.textContent ?? null).toBe(status);
  });

  it("a failed interaction says with what", async () => {
    await open(
      interaction("Go.", [{ type: "model_output", content: [], error: { code: 14, message: "The model is busy." } }], {
        status: "failed",
        errors: [{ code: "UNAVAILABLE", message: "Try later." }, { message: "No code." }, {}],
      }),
    );
    expect(screen.getByTestId("interaction-status")).toHaveTextContent("status · failed");
    expect(screen.getAllByTestId("interaction-error").map((el) => el.textContent)).toEqual([
      "error · UNAVAILABLE · Try later.",
      "error · No code.",
      "error · {}",
    ]);
    expect(steps()[0]).toHaveTextContent("The model is busy.");
  });

  it.each([
    ["named nowhere but in the total", { total_tokens: 1_117_031, total_input_tokens: 428_865, total_output_tokens: 22_294, total_thought_tokens: 26_213 }, "Tokens in: 1,068,524 · Tokens out: 48,507"],
    ["named, and in the total", { total_tokens: 100, total_input_tokens: 20, total_tool_use_tokens: 50, total_output_tokens: 30 }, "Tokens in: 70 · Tokens out: 30"],
    ["without a total", { total_input_tokens: 20, total_tool_use_tokens: 50, total_output_tokens: 30 }, "Tokens in: 70 · Tokens out: 30"],
    ["with a total below its parts", { total_tokens: 10, total_input_tokens: 20, total_output_tokens: 5 }, "Tokens in: 20 · Tokens out: 5"],
  ])("the token line counts as the event does: tool-use tokens %s", async (_, usage, line) => {
    await open(interaction("Go.", [], { usage }));
    expect(box("response")).toHaveTextContent(line);
  });

  it("a kind of step the view does not know is shown as its JSON, whole", async () => {
    const step = { type: "a_new_kind", value: 1, signature: "QUJD" };
    await open(interaction([step], [step]));
    for (const name of ["input-0", "response"]) {
      expect(JSON.parse(within(box(name)).getByTestId("pretty-json").textContent!)).toEqual(step);
      expect(box(name)).toHaveTextContent("a_new_kind");
    }
  });
});

describe("isInteractionContent", () => {
  const turn = { role: "user", parts: [{ text: "Hi" }] };
  it.each<[string, boolean, Partial<EventContent>]>([
    ["an answer that says so", true, { response: { object: "interaction", status: null } }],
    ["an answer with steps", true, { response: { status: "completed", steps: [] } }],
    ["a generateContent answer", false, { input: [turn], response: { candidates: [] } }],
    ["a generateContent answer to contents stored as a text", false, { input: "Hi", response: { candidates: [] } }],
    ["a prompt the filters blocked", false, { input: [turn], response: { promptFeedback: { blockReason: "SAFETY" } } }],
    ["no answer, and a text as input", true, { input: "Hi", response: {} }],
    ["no answer, and a step as input", true, { input: [{ type: "user_input", content: [] }], response: null }],
    ["no answer, and a tool with a type", true, { input: null, tools: [{ type: "google_search" }], response: {} }],
    ["no answer to generateContent", false, { input: [turn], tools: [{ googleSearch: {} }], response: {} }],
  ])("%s: %s", (_, expected, over) => {
    const content = { ...interaction(null, undefined), ...over } as EventContent;
    expect(isInteractionContent(content)).toBe(expected);
    cleanup();
  });
});
