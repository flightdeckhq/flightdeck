import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { PromptViewer } from "@/components/session/PromptViewer";
import type { EventContent } from "@/lib/types";
import { PROMPT_RECORDS, type PromptRecord } from "./fixtures/prompt-records";

// A client can send any JSON inside a captured call. A value of another
// type than the viewer reads must not make it throw: it is shown as what it
// is, in the place the ordinary value would have been, and every box still
// opens on its JSON view. The records are the well-formed ones that
// PromptViewer-well-formed-pinned.test.tsx pins, each with one value put in.
// Two groups are about values that never made it throw: those it drew keep
// what they read, and those it left out are shown.

let stored: unknown = null;

vi.mock("@/lib/api", () => ({
  fetchEventContent: vi.fn(() => Promise.resolve(stored)),
}));

const logged = vi.spyOn(console, "error");

beforeEach(() => {
  logged.mockReset();
});

afterEach(() => {
  // Nothing in a value is a reason for React to complain either.
  expect(logged.mock.calls).toEqual([]);
});

type Step = string | number;

/** ``record``'s content with ``value`` at ``path``, a field the record has. */
function put(content: EventContent, path: readonly Step[], value: unknown): unknown {
  const copy = structuredClone(content);
  let holder = copy as unknown as Record<Step, unknown>;
  for (const step of path.slice(0, -1)) holder = holder[step] as Record<Step, unknown>;
  const last = path[path.length - 1]!;
  expect(holder).toHaveProperty([last]);
  holder[last] = value;
  return copy;
}

/** Every path into a value, the value's own included. */
function pathsOf(value: unknown, at: readonly Step[] = []): (readonly Step[])[] {
  if (value === null || typeof value !== "object") return [at];
  const steps: Step[] = Array.isArray(value) ? value.map((_, i) => i) : Object.keys(value);
  return [at, ...steps.flatMap((step) => pathsOf((value as Record<Step, unknown>)[step], [...at, step]))];
}

function nested(levels: number, leaf: unknown = 1): unknown {
  let value = leaf;
  for (let i = 0; i < levels; i++) value = [value];
  return value;
}

async function open(record: PromptRecord, content: unknown = record.content): Promise<HTMLElement> {
  stored = content;
  const { container } = render(
    <PromptViewer
      eventId="e-unexpected"
      eventType={record.eventType}
      clientType={record.clientType}
      outputDimensions={record.outputDimensions}
    />,
  );
  await waitFor(() => {
    expect(container.firstChild).not.toBeNull();
    expect(container.querySelector(".animate-spin")).toBeNull();
  });
  return container;
}

/** Puts every box on its JSON view. */
function openJsonViews(container: HTMLElement): void {
  container.querySelectorAll('[data-testid$="-toggle"] button:last-child').forEach((button) => fireEvent.click(button));
}

/** JSON whose object has no text of its own: String() throws for it, and
 *  so does its toLocaleString(). */
const NO_TEXT_JSON = '{"toString":"x","valueOf":"y","toLocaleString":1}';
const NO_TEXT: unknown = JSON.parse(NO_TEXT_JSON);
const MEMBER_NAMES = ["constructor", "__proto__", "toString", "hasOwnProperty"];

const { anthropic, openai_chat: chat, openai_responses: responses, plugin_tool_call: toolCall, otel_genai: otel, gemini_interaction: interaction } = PROMPT_RECORDS;

describe("PromptViewer: a value of an unexpected type is shown as its JSON", () => {
  const VALUES: [string, unknown, string][] = [
    ["an object", { a: 1 }, '{"a":1}'],
    ["an object without a text of its own", NO_TEXT, NO_TEXT_JSON],
    ["a list with an object", [{ a: 1 }], '[{"a":1}]'],
  ];
  const label = (testId: string, i: number) => () => screen.getByTestId(testId).children[0]!.children[i]!;
  const box = (testId: string) => () => screen.getByTestId(testId);
  const FIELDS: [string, PromptRecord, Step[], () => HTMLElement | Element][] = [
    ["an Anthropic message's role", anthropic, ["messages", 0, "role"], label("prompt-box-message-0", 0)],
    ["an OpenAI message's role", chat, ["messages", 1, "role"], label("prompt-box-message-1", 0)],
    ["an Anthropic tool's name", anthropic, ["tools", 0, "name"], label("prompt-box-tool-0", 0)],
    ["an OpenAI function's name", chat, ["tools", 0, "function", "name"], label("prompt-box-tool-0", 0)],
    ["a Responses tool's name", responses, ["tools", 0, "name"], label("prompt-box-tool-0", 0)],
    ["the name of a tool the plugin saw called", toolCall, ["tools", 0, "name"], label("prompt-box-tool-0", 0)],
    ["an Anthropic tool's description", anthropic, ["tools", 0, "description"], box("prompt-box-tool-0")],
    ["an OpenAI function's description", chat, ["tools", 0, "function", "description"], box("prompt-box-tool-0")],
    ["a Responses tool's description", responses, ["tools", 0, "description"], box("prompt-box-tool-0")],
    ["a parameter's type", anthropic, ["tools", 0, "input_schema", "properties", "city", "type"], box("prompt-box-tool-0")],
    ["one of a parameter's types", chat, ["tools", 0, "function", "parameters", "properties", "days", "type", 0], box("prompt-box-tool-0")],
    ["Anthropic's input tokens", anthropic, ["response", "usage", "input_tokens"], box("prompt-box-response")],
    ["OpenAI's completion tokens", chat, ["response", "usage", "completion_tokens"], box("prompt-box-response")],
    ["the content's provider", chat, ["provider"], () => document.body],
    ["the content's model", chat, ["model"], box("prompt-viewer-model")],
    ["an OpenTelemetry call's model", otel, ["model"], box("prompt-viewer-otel-genai")],
    ["a Gemini call's model", PROMPT_RECORDS.gemini, ["model"], box("prompt-viewer-model")],
    ["an embeddings call's model", PROMPT_RECORDS.embeddings, ["model"], box("prompt-viewer-model")],
  ];
  for (const [field, record, path, place] of FIELDS) {
    it.each(VALUES)(`${field}: %s`, async (_, value, text) => {
      const container = await open(record, put(record.content, path, value));
      expect(place()).toHaveTextContent(text);
      openJsonViews(container);
      expect(container.querySelector('[data-view="rendered"]')).toBeNull();
    });
  }

  // Every view's box for a call, and the label of the result that answers it.
  const CALLS: [string, PromptRecord, Step[], () => HTMLElement | Element, (() => HTMLElement | Element) | null][] = [
    ["an Anthropic call", anthropic, ["messages", 1, "content", 1, "name"], box("prompt-box-message-1"), null],
    ["an OpenAI function call", chat, ["messages", 2, "tool_calls", 0, "function", "name"], box("prompt-box-message-2"), box("prompt-box-message-3")],
    ["an OpenAI custom tool's call", chat, ["messages", 2, "tool_calls", 1, "custom", "name"], box("prompt-box-message-2"), null],
    ["an OpenAI legacy function call", chat, ["messages", 4, "function_call", "name"], box("prompt-box-message-4"), null],
    ["a Responses call", responses, ["input", 1, "name"], box("prompt-box-input-1"), box("prompt-box-input-2")],
    ["a Gemini call", PROMPT_RECORDS.gemini, ["input", 1, "parts", 0, "functionCall", "name"], box("prompt-box-content-1"), box("prompt-box-content-2")],
    ["an OpenTelemetry call", otel, ["messages", 1, "parts", 1, "name"], box("prompt-box-message-1"), null],
    ["an interaction's call", interaction, ["input", 1, "name"], box("prompt-box-input-1"), box("prompt-box-input-2")],
  ];
  for (const [call, record, path, place, answer] of CALLS) {
    it.each([...VALUES, ["an object that holds the name", { name: "look_up", v: 2 }, "look_up"], ["a number", 7, "7"]] as [string, unknown, string][])(
      `the tool ${call} names: %s`,
      async (_, value, text) => {
        await open(record, put(record.content, path, value));
        expect(within(place() as HTMLElement).getByText(text)).toBeInTheDocument();
        if (answer) expect(within(answer() as HTMLElement).getByTestId("tool-reply-target")).toHaveTextContent(text);
      },
    );
    it.each([["null", null], ["an empty text", ""], ["an empty object", {}]])(
      `guard: the tool ${call} does not name: %s`,
      async (_, value) => {
        await open(record, put(record.content, path, value));
        expect(within(place() as HTMLElement).getByText(/^(tool|function)$/)).toBeInTheDocument();
      },
    );
  }

  it.each<[string, PromptRecord, Step[]]>([
    ["an Anthropic tool's", anthropic, ["tools", 0, "input_schema", "properties", "city", "type"]],
    ["an OpenAI function's", chat, ["tools", 0, "function", "parameters", "properties", "city", "type"]],
    ["a Responses tool's", responses, ["tools", 0, "parameters", "properties", "gently", "type"]],
    ["a Gemini function's", PROMPT_RECORDS.gemini, ["tools", 0, "functionDeclarations", 0, "parameters", "properties", "city", "type"]],
    ["an OpenTelemetry tool's", otel, ["tools", 0, "parameters", "properties", "city", "type"]],
    ["an interaction's function's", interaction, ["tools", 0, "parameters", "properties", "city", "type"]],
  ])("%s parameter of several types reads each, in the schema's order", async (_, record, path) => {
    await open(record, put(record.content, path, ["string", "integer", "null"]));
    const folded = screen.queryByRole("button", { name: /^Tools/, expanded: false });
    if (folded) fireEvent.click(folded);
    expect(screen.getByTestId("prompt-box-tool-0")).toHaveTextContent("·string | integer | null");
  });

  it("a parameter defined as null reads null, and the ones beside it keep their types", async () => {
    await open(anthropic, put(anthropic.content, ["tools", 0, "input_schema", "properties", "city"], null));
    const tool = screen.getByTestId("prompt-box-tool-0");
    expect(within(tool).getByText("city").parentElement).toHaveTextContent("city·null");
    expect(within(tool).getByText("days").parentElement).toHaveTextContent("days·integer | null");
  });

  it.each([
    ["a list", [null, { type: "string" }], '[null,{"type":"string"}]'],
    ["a text", "city, days", "city, days"],
  ])("a tool's properties that are %s", async (_, value, text) => {
    await open(anthropic, put(anthropic.content, ["tools", 0, "input_schema", "properties"], value));
    expect(screen.getByTestId("prompt-box-tool-0")).toHaveTextContent(text);
  });

  it.each([
    ["a number", 7, "7"],
    ["an object", { a: "b" }, "a:b"],
  ])("an OpenTelemetry call's system instructions that are %s", async (_, value, text) => {
    await open(otel, put(otel.content, ["system_prompt"], value));
    expect(screen.getByTestId("prompt-box-system").children[1]).toHaveTextContent(text);
  });
});

describe("PromptViewer: a value it drew without throwing reads as it did", () => {
  const tool = (over: Record<string, unknown>) => put(anthropic.content, ["tools"], [{ name: "t", ...over }]);
  const toolBox = () => screen.getByTestId("prompt-box-tool-0");
  const label = (testId: string) => screen.getByTestId(testId).children[0]!.children[0]!;

  it.each([
    ["an empty list", []],
    ["an empty text", ""],
    ["an empty object", {}],
    ["null", null],
  ])("a tool whose properties are %s has no input", async (_, properties) => {
    await open(anthropic, tool({ input_schema: { properties } }));
    expect(toolBox().children[1]).toHaveTextContent(/^\(no input\)$/);
  });

  it.each([
    ["false", false],
    ["an empty text", ""],
  ])("a tool whose description is %s has no input", async (_, description) => {
    await open(anthropic, tool({ description }));
    expect(toolBox().children[1]).toHaveTextContent(/^\(no input\)$/);
  });

  it("a list of texts as a role, a tool's name, its description and a parameter's type", async () => {
    await open(anthropic, put(anthropic.content, ["messages", 0, "role"], ["a", "b"]));
    expect(label("prompt-box-message-0")).toHaveTextContent(/^a,b$/);
    cleanup();
    await open(anthropic, tool({ name: ["a", "b"], description: ["c", "d"], input_schema: { properties: { p: { type: ["e", ["f"]] } } } }));
    expect(label("prompt-box-tool-0")).toHaveTextContent(/^ab$/);
    expect(screen.getByRole("group", { name: "View for tool a,b" })).toBeInTheDocument();
    expect(toolBox().children[1]).toHaveTextContent(/^cdParametersp·e \| f$/);
  });

  it("a list of numbers as a token count", async () => {
    await open(anthropic, put(anthropic.content, ["response", "usage", "input_tokens"], [1234]));
    expect(screen.getByTestId("prompt-box-response")).toHaveTextContent("Tokens in: 1,234 · Tokens out: 5");
  });

  it.each<[string, PromptRecord, Step[], string, string]>([
    ["an Anthropic call's system", anthropic, ["system_prompt"], "prompt-box-system", '{ "a": 1 }'],
    ["a Responses call's instructions", responses, ["system_prompt"], "prompt-box-instructions", '{ "a": 1 }'],
    ["a Responses call's input", responses, ["input"], "prompt-box-input", '{ "a": 1 }'],
    ["a Responses call's output", responses, ["response", "output"], "prompt-box-response", '"output": { "a": 1 }'],
    ["an OpenAI call's choices", chat, ["response", "choices"], "prompt-box-response", '"choices": { "a": 1 }'],
    ["a Gemini call's system instruction", PROMPT_RECORDS.gemini, ["system_prompt"], "prompt-box-system", '{ "a": 1 }'],
    ["a Gemini call's contents", PROMPT_RECORDS.gemini, ["input"], "prompt-box-contents", '{ "a": 1 }'],
    ["an interaction's system instruction", interaction, ["system_prompt"], "prompt-box-system", '{ "a": 1 }'],
    ["an interaction's input", interaction, ["input"], "prompt-box-input", '{ "a": 1 }'],
    ["an OpenTelemetry call's response", otel, ["response"], "prompt-box-response-0", '{ "a": 1 }'],
  ])("%s that is no list, as its JSON", async (_, record, path, testId, text) => {
    await open(record, put(record.content, path, { a: 1 }));
    expect(screen.getByTestId(testId)).toHaveTextContent(text);
  });

  it.each([
    ["messages", { a: 1 }],
    ["tools", { a: 1 }],
  ])("an OpenTelemetry call that holds nothing but %s that are no list, as its stored fields", async (field, value) => {
    const { event_id, session_id, provider, model, captured_at } = otel.content;
    await open(otel, { event_id, session_id, provider, model, captured_at, [field]: value });
    const generic = screen.getByTestId("prompt-viewer-otel-genai-generic");
    expect(within(generic).getByTestId("prompt-box-stored")).toHaveTextContent(`${field}{ "a": 1 }`);
    expect(screen.queryByTestId(`prompt-box-${field}`)).toBeNull();
  });
});

describe("PromptViewer: messages and tools that are no list, of which it drew nothing before, are shown as sent", () => {
  const VIEWS: [string, PromptRecord, "messages" | "tools"][] = [
    ["an Anthropic call's messages", anthropic, "messages"],
    ["an Anthropic call's tools", anthropic, "tools"],
    ["an OpenAI call's messages", chat, "messages"],
    ["an OpenAI call's tools", chat, "tools"],
    ["a Responses call's messages", responses, "messages"],
    ["a Responses call's tools", responses, "tools"],
    ["a plugin's tool call's tools", toolCall, "tools"],
    ["a Gemini call's tools", PROMPT_RECORDS.gemini, "tools"],
    ["an interaction's tools", interaction, "tools"],
    ["an OpenTelemetry call's messages", otel, "messages"],
    ["an OpenTelemetry call's tools", otel, "tools"],
  ];

  it.each(VIEWS)("%s: an object, in the list's place and in both views", async (_, record, field) => {
    const value = { "0": { role: "user" }, note: "kept" };
    // An OpenTelemetry call's tools are folded, as their list is.
    const unfold = () => screen.queryAllByRole("button", { expanded: false }).forEach((b) => fireEvent.click(b));
    const container = await open(record, put(record.content, [field], value));
    unfold();
    const box = screen.getByTestId(`prompt-box-${field}`);
    expect(within(box).getByTestId("pretty-json").textContent).toBe(JSON.stringify(value, null, 2));
    openJsonViews(container);
    expect(screen.getByTestId(`prompt-box-${field}-json-view`).textContent).toBe(JSON.stringify(value, null, 2));

    // Where the list is drawn: the sections keep their order.
    const titles = () => screen.getAllByRole("button", { expanded: true }).map((b) => b.textContent!.replace(/\(\d+\)$/, ""));
    const shown = titles();
    cleanup();
    const list = field === "messages" ? [{ role: "user", content: "x" }] : [{ name: "t" }];
    await open(record, put(record.content, [field], list));
    unfold();
    expect(shown).toContain(field === "messages" ? "Messages" : "Tools");
    expect(shown).toEqual(titles());
  });

  it.each([
    ["a text", "one long prompt", "one long prompt", '"one long prompt"'],
    ["a number", 7, "7", "7"],
  ])("%s", async (_, value, rendered, json) => {
    const container = await open(anthropic, put(anthropic.content, ["messages"], value));
    expect(screen.getByTestId("prompt-box-messages").children[1]!.textContent).toBe(rendered);
    openJsonViews(container);
    expect(screen.getByTestId("prompt-box-messages-json-view").textContent).toBe(json);
  });

  it.each([
    ["null", null],
    ["an empty object", {}],
    ["an empty text", ""],
  ])("guard: %s holds nothing, and shows no section, as an empty list does", async (_, value) => {
    for (const record of [anthropic, otel]) {
      const container = await open(record, { ...record.content, messages: value, tools: value });
      expect(screen.queryByRole("button", { name: /^(Messages|Tools)/ })).toBeNull();
      expect(container.querySelector('[data-testid="prompt-box-messages"], [data-testid="prompt-box-tools"]')).toBeNull();
      cleanup();
    }
  });
});

describe("PromptViewer: names that every object has members of", () => {
  it.each(MEMBER_NAMES)("a Responses output item of the type %s is shown as its JSON", async (name) => {
    await open(responses, put(responses.content, ["response", "output"], [{ type: name, id: "item_1" }]));
    const item = screen.getByTestId("responses-output-item-0");
    expect(within(item).getByTestId("pretty-json").textContent).toBe(JSON.stringify({ type: name, id: "item_1" }, null, 2));
    expect(item.firstElementChild!.firstElementChild).toHaveTextContent(name);
  });

  it.each(MEMBER_NAMES)("a role named %s has the badge of any unknown role", async (name) => {
    const badge = async (role: string) => {
      await open(anthropic, put(anthropic.content, ["messages", 0, "role"], role));
      const span = screen.getByText(role);
      const style = span.getAttribute("style");
      cleanup();
      return style;
    };
    expect(await badge(name)).toBe(await badge("moderator"));
  });
});

describe("PromptViewer: a value nested too deeply to lay out", () => {
  /** Past what JSON.stringify() can indent in any browser. */
  const DEEP = 9_000;
  /** Such a value's one line of JSON, or what stands for it where even
   *  that has no stack. */
  const DEEP_SHOWN = /\[{100}|\(nested too deeply to show\)/;

  it.each<[string, PromptRecord, Step[], string]>([
    ["a message's role", anthropic, ["messages", 0, "role"], "prompt-box-message-0"],
    ["a tool's name", anthropic, ["tools", 0, "name"], "prompt-box-tool-0"],
    ["a message's content", anthropic, ["messages", 0, "content"], "prompt-box-message-0"],
    ["a call's input", anthropic, ["messages", 1, "content", 1, "input"], "prompt-box-message-1"],
    ["the response", anthropic, ["response"], "prompt-box-response"],
    ["a Responses input item", responses, ["input", 4], "prompt-box-input-4"],
    ["a Responses call's error", responses, ["response", "error"], "prompt-box-response"],
    ["a tool's stored result", PROMPT_RECORDS.tool_arguments_and_result, ["tool_output"], "prompt-box-tool-output"],
    ["a Gemini part", PROMPT_RECORDS.gemini, ["input", 0, "parts", 0], "prompt-box-content-0"],
    ["an interaction's step", interaction, ["response", "steps", 1, "arguments"], "prompt-box-response"],
    ["an OpenTelemetry part", otel, ["messages", 0, "parts", 0], "prompt-box-message-0"],
    ["an embeddings input", PROMPT_RECORDS.embeddings, ["input"], "prompt-box-embeddings-input"],
  ])("%s", async (_, record, path, testId) => {
    const value = path[path.length - 1] === "error" ? { detail: nested(DEEP) } : nested(DEEP);
    const container = await open(record, put(record.content, path, value));
    expect(screen.getByTestId(testId)).toHaveTextContent(DEEP_SHOWN);
    openJsonViews(container);
    expect(screen.getByTestId(`${testId}-json-view`).textContent).toMatch(DEEP_SHOWN);
  });

  it("a tool result's object", async () => {
    await open(
      anthropic,
      put(anthropic.content, ["messages", 2, "content"], [{ type: "tool_result", content: { deep: nested(DEEP) } }]),
    );
    expect(screen.getByTestId("prompt-box-message-2")).toHaveTextContent(DEEP_SHOWN);
  });

  it("a value whose indentation would pass the limit is on one line", async () => {
    const value = nested(2_100);
    await open(anthropic, put(anthropic.content, ["messages", 0, "content"], { value }));
    expect(screen.getByTestId("pretty-json").textContent).toBe(JSON.stringify({ value }));
  });

  it("guard: a value a hundred levels deep is still laid out", async () => {
    const value = { value: nested(100) };
    await open(anthropic, put(anthropic.content, ["messages", 0, "content"], value));
    expect(within(screen.getByTestId("prompt-box-message-0")).getByTestId("pretty-json").textContent).toBe(
      JSON.stringify(value, null, 2),
    );
  });

  it.each<[string, PromptRecord, Step[], string]>([
    ["a message's text", anthropic, ["messages", 0, "content"], "prompt-box-message-0"],
    ["a tool result's text", anthropic, ["messages", 2, "content", 1, "content"], "prompt-box-message-2"],
    ["a function call's arguments", chat, ["messages", 2, "tool_calls", 0, "function", "arguments"], "prompt-box-message-2"],
    ["a Responses call's arguments", responses, ["input", 1, "arguments"], "prompt-box-input-1"],
    ["an OpenTelemetry tool's result", otel, ["tool_output"], "prompt-box-tool-output"],
    ["a plugin's tool result", toolCall, ["response", 0, "content"], "prompt-box-response"],
  ])("a text that holds JSON of that kind is shown as written: %s", async (_, record, path, testId) => {
    const text = "[".repeat(DEEP) + "]".repeat(DEEP);
    await open(record, put(record.content, path, text));
    expect(screen.getByTestId(testId).textContent).toContain(text);
  });
});

describe("PromptViewer: any field of any record can hold any of these", () => {
  const VALUES: [string, unknown][] = [
    ["null", null],
    ["an object without a text of its own", NO_TEXT],
    ["__proto__", "__proto__"],
  ];
  const records: [string, PromptRecord][] = Object.entries(PROMPT_RECORDS);
  // A test for each field, so that none draws more than a few tabs: one for
  // each record drew some hundreds, for seconds on a slow machine.
  for (const [name, record] of records) {
    it.each(pathsOf(record.content).slice(1).map((path) => [path.join("."), path] as const))(
      `${name}: %s`,
      async (_, path) => {
        for (const [label, value] of VALUES) {
          const container = await open(record, put(record.content, path, value));
          expect(container.querySelector("[data-testid]"), label).not.toBeNull();
          cleanup();
        }
      },
    );
  }

  it("a megabyte of text, in the names as in the contents", async () => {
    const text = "x".repeat(1_048_576);
    for (const path of [["role"], ["content"]] as const) {
      await open(anthropic, put(anthropic.content, ["messages", 0, ...path], text));
      expect(screen.getByTestId("prompt-box-message-0").textContent).toContain(text);
      cleanup();
    }
  });
});

describe("PromptViewer: tool results inside tool results", () => {
  /** More of them than are drawn one in another. Each adds two elements and
   *  more to the depth of what it draws, so without a bound this many go
   *  past MOST_DEEP; some thousands would end a browser's tab. */
  const LEVELS = 100;
  const MOST_DEEP = 100;

  /** How many elements the deepest one is in, its own included. */
  function deepest(element: Element): number {
    return 1 + Math.max(0, ...Array.from(element.children, deepest));
  }

  it("an Anthropic tool_result shows as its JSON from some depth on", async () => {
    let block: unknown = { type: "text", text: "innermost" };
    for (let i = 0; i < LEVELS; i++) block = { type: "tool_result", content: [block] };
    const container = await open(anthropic, put(anthropic.content, ["messages", 0, "content"], [block]));
    expect(screen.getByTestId("prompt-box-message-0")).toHaveTextContent("innermost");
    expect(deepest(container)).toBeLessThan(MOST_DEEP);
  });

  it.each<[string, (inner: unknown) => unknown]>([
    ["tool_call_response", (inner) => ({ type: "tool_call_response", id: "c", response: [inner] })],
    ["toolResult", (inner) => ({ toolResult: { toolUseId: "c", content: [inner] } })],
  ])("an OpenTelemetry %s shows as its JSON from some depth on", async (_, wrap) => {
    let part: unknown = { text: "innermost" };
    for (let i = 0; i < LEVELS; i++) part = wrap(part);
    const container = await open(otel, put(otel.content, ["messages", 0, "parts"], [part]));
    expect(screen.getByTestId("prompt-box-message-0")).toHaveTextContent("innermost");
    expect(deepest(container)).toBeLessThan(MOST_DEEP);
  });

  it("guard: a few results inside one another are drawn as results", async () => {
    let part: unknown = { type: "text", content: "innermost" };
    for (let i = 0; i < 5; i++) part = { type: "tool_call_response", id: `c${i}`, response: [part] };
    await open(otel, put(otel.content, ["messages", 0, "parts"], [part]));
    const message = screen.getByTestId("prompt-box-message-0");
    expect(within(message).getAllByTestId("genai-part-tool-response")).toHaveLength(5);
    expect(within(message).queryByTestId("pretty-json")).toBeNull();
  });
});
