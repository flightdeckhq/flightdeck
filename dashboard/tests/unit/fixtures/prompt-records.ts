import type { EventContent } from "@/lib/types";

/** A captured record as the Prompts tab opens it. */
export interface PromptRecord {
  content: EventContent;
  eventType: string;
  clientType?: string;
  outputDimensions?: { count: number; dimension: number };
}

const base = {
  session_id: "s",
  system_prompt: null,
  messages: [],
  tools: null,
  response: null,
  captured_at: "2026-12-30T00:00:00Z",
};

/**
 * One well-formed record for each way the Prompts tab draws a call, in the
 * shape its provider or client sends it and with every field the tab reads.
 * PromptViewer-well-formed-pinned.test.tsx pins what each shows;
 * PromptViewer-unexpected-shapes.test.tsx puts unexpected values into them.
 */
export const PROMPT_RECORDS = {
  anthropic: {
    eventType: "post_call",
    content: {
      ...base,
      event_id: "r-anthropic",
      provider: "anthropic",
      model: "claude-sonnet-4-5",
      system_prompt: [{ type: "text", text: "Be brief.", cache_control: { type: "ephemeral", ttl: "1h" } }],
      messages: [
        { role: "user", content: "Weather in Paris?" },
        {
          role: "assistant",
          content: [
            { type: "thinking", thinking: "Look it up.", signature: "c2ln" },
            { type: "tool_use", id: "toolu_1", name: "get_weather", input: { city: "Paris", days: 2 } },
          ],
        },
        {
          role: "user",
          content: [
            { type: "tool_result", tool_use_id: "toolu_1", content: [{ type: "text", text: "Sunny" }] },
            { type: "tool_result", tool_use_id: "toolu_1", content: '{"sky":"clear","wind":{"kmh":4}}' },
            { type: "image", source: { type: "base64", media_type: "image/png", data: "aGk=" } },
          ],
        },
      ],
      tools: [
        {
          name: "get_weather",
          description: "The weather of a city",
          input_schema: {
            type: "object",
            properties: { city: { type: "string" }, days: { type: ["integer", "null"] }, unit: { enum: ["C", "F"] } },
          },
        },
      ],
      response: {
        type: "message",
        role: "assistant",
        content: [{ type: "text", text: "Sunny in Paris." }],
        stop_reason: "end_turn",
        usage: { input_tokens: 1234, output_tokens: 5 },
      },
    },
  },
  openai_chat: {
    eventType: "post_call",
    content: {
      ...base,
      event_id: "r-openai-chat",
      provider: "openai",
      model: "gpt-5-mini",
      messages: [
        { role: "system", content: "Be brief." },
        { role: "user", content: [{ type: "text", text: "Weather in Paris?" }] },
        {
          role: "assistant",
          content: null,
          refusal: null,
          tool_calls: [
            { id: "call_1", type: "function", function: { name: "get_weather", arguments: '{"city":"Paris"}' } },
            { id: "call_2", type: "custom", custom: { name: "run_sql", input: "select 1" } },
          ],
        },
        { role: "tool", tool_call_id: "call_1", content: "Sunny" },
        { role: "assistant", content: null, function_call: { name: "legacy", arguments: "{}" } },
        { role: "function", name: "legacy", content: "done" },
      ],
      tools: [
        {
          type: "function",
          function: {
            name: "get_weather",
            description: "The weather of a city",
            parameters: { type: "object", properties: { city: { type: "string" }, days: { type: ["integer", "null"] } } },
          },
        },
      ],
      response: {
        object: "chat.completion",
        choices: [
          {
            index: 0,
            finish_reason: "tool_calls",
            message: {
              role: "assistant",
              content: "Sunny.",
              refusal: "No more than that.",
              tool_calls: [{ id: "call_3", type: "function", function: { name: "log", arguments: '{"level":"info"}' } }],
            },
          },
        ],
        usage: { prompt_tokens: 3210, completion_tokens: 21 },
      },
    },
  },
  openai_responses: {
    eventType: "post_call",
    content: {
      ...base,
      event_id: "r-openai-responses",
      provider: "openai",
      model: "gpt-5-mini",
      system_prompt: "Be brief.",
      input: [
        {
          role: "user",
          content: [
            { type: "input_text", text: "What is in the box?" },
            { type: "input_image", image_url: "https://example.com/box.png", detail: "low" },
          ],
        },
        { type: "function_call", call_id: "call_1", name: "open_box", arguments: '{"gently":true}' },
        { type: "function_call_output", call_id: "call_1", output: "a cat" },
        { type: "reasoning", id: "rs_1", summary: [{ type: "summary_text", text: "A cat, then." }], encrypted_content: "ZW5j" },
        { type: "item_reference", id: "msg_1" },
      ],
      tools: [
        {
          type: "function",
          name: "open_box",
          description: "Opens the box",
          parameters: { type: "object", properties: { gently: { type: "boolean" }, note: { type: ["string", "null"] } } },
        },
        { type: "web_search_preview" },
      ],
      response: {
        id: "resp_1",
        object: "response",
        model: "gpt-5-mini",
        status: "incomplete",
        incomplete_details: { reason: "max_output_tokens" },
        error: { code: "server_error", message: "Try later." },
        output: [
          { type: "reasoning", id: "rs_2", summary: [] },
          { type: "message", role: "assistant", content: [{ type: "output_text", text: "A cat." }, { type: "refusal", refusal: "No name." }] },
          { type: "function_call", call_id: "call_2", name: "close_box", arguments: "{}" },
          { type: "web_search_call", id: "ws_1", status: "completed", action: { type: "search", query: "cat", queries: ["cat"] } },
          { type: "code_interpreter_call", id: "ci_1", status: "failed", container_id: "cntr_1", code: "1/0", outputs: [{ type: "logs", logs: "ZeroDivisionError" }] },
          { type: "mcp_list_tools", id: "mcpl_1", server_label: "docs", tools: [{ name: "search" }, { name: "fetch" }] },
          { type: "mcp_call", id: "mcp_1", server_label: "docs", name: "search", arguments: '{"q":"cat"}', output: "found" },
          { type: "image_generation_call", id: "ig_1", status: "completed", output_format: "png", result: "aGVsbG8=" },
          { type: "compaction", id: "cmp_1" },
        ],
        usage: { input_tokens: 90, output_tokens: 30, total_tokens: 120 },
      },
    },
  },
  text_completion: {
    eventType: "post_call",
    content: {
      ...base,
      event_id: "r-text-completion",
      provider: "litellm",
      model: "gpt-3.5-turbo-instruct",
      input: ["Say hi", "Say bye"],
      response: {
        object: "text_completion",
        choices: [{ index: 0, text: "hi", finish_reason: "stop" }],
        usage: { prompt_tokens: 4, completion_tokens: 2 },
      },
    },
  },
  plugin_tool_call: {
    eventType: "tool_call",
    clientType: "claude_code",
    content: {
      ...base,
      event_id: "r-plugin-tool-call",
      provider: "anthropic",
      model: "claude-sonnet-4-5",
      tools: [{ type: "tool_use", name: "Bash", input: { command: "ls -la…", timeout: 5 }, truncated: ["/command"] }],
      response: [
        {
          type: "tool_result",
          content: '{"stdout":"a\\nb…","stderr":"","interrupted":false,"file":{"path":"/tmp/a","lines":[1,2]}}',
          truncated: ["/stdout"],
        },
        { type: "tool_result", content: '{"stdout":"one","stderr":"tw…' },
        { type: "text", text: "done" },
      ],
    },
  },
  tool_arguments_and_result: {
    eventType: "mcp_tool_call",
    content: {
      ...base,
      event_id: "r-tool-arguments",
      provider: "mcp",
      model: "",
      response: {},
      tool_input: { query: "cat", limit: 3, tags: ["a", "b"] },
      tool_output: { content: [{ type: "text", text: "found" }], isError: false },
    },
  },
  gemini: {
    eventType: "post_call",
    content: {
      ...base,
      event_id: "r-gemini",
      provider: "google",
      model: "gemini-3.1-flash",
      system_prompt: [{ text: "Be brief." }],
      input: [
        { role: "user", parts: [{ text: "Weather in Paris?" }, { inlineData: { mimeType: "image/png", displayName: "map", data: "aGVsbG8=" } }] },
        { role: "model", parts: [{ functionCall: { id: "fc_1", name: "get_weather", args: { city: "Paris" } }, thoughtSignature: "c2ln" }] },
        { role: "user", parts: [{ functionResponse: { id: "fc_1", response: { sky: "clear" } } }] },
        { role: "user", parts: [{ fileData: { mimeType: "application/pdf", fileUri: "https://example.com/a.pdf" } }] },
      ],
      tools: [
        {
          functionDeclarations: [
            {
              name: "get_weather",
              description: "The weather of a city",
              parameters: { type: "OBJECT", properties: { city: { type: "STRING" } } },
            },
          ],
        },
        { googleSearch: {} },
      ],
      response: {
        candidates: [
          {
            index: 0,
            content: {
              role: "model",
              parts: [
                { text: "Look it up.", thought: true },
                { text: "Sunny." },
                { executableCode: { language: "PYTHON", code: "print(1)" } },
                { codeExecutionResult: { outcome: "OUTCOME_OK", output: "1" } },
              ],
            },
            finishReason: "MAX_TOKENS",
            finishMessage: "cut",
          },
        ],
        usageMetadata: { promptTokenCount: 10, toolUsePromptTokenCount: 2, candidatesTokenCount: 5, thoughtsTokenCount: 3 },
      },
    },
  },
  gemini_interaction: {
    eventType: "post_call",
    content: {
      ...base,
      event_id: "r-gemini-interaction",
      provider: "google",
      model: "gemini-3.1-flash",
      system_prompt: "Be brief.",
      input: [
        {
          type: "user_input",
          content: [
            { type: "text", text: "Weather in Paris?" },
            { type: "image", mime_type: "image/png", data: "aGVsbG8=" },
            { type: "document", mime_type: "application/pdf", uri: "https://example.com/a.pdf" },
          ],
        },
        { type: "function_call", id: "fc_1", name: "get_weather", arguments: { city: "Paris" } },
        { type: "function_result", call_id: "fc_1", result: "sunny, 21 C" },
      ],
      tools: [
        {
          type: "function",
          name: "get_weather",
          description: "The weather of a city",
          parameters: { type: "object", properties: { city: { type: "string" }, unit: { type: ["string", "null"] } } },
        },
        { type: "google_search" },
        { type: "mcp_server", name: "docs", url: "https://example.com/mcp" },
      ],
      response: {
        id: "v1_1",
        object: "interaction",
        model: "gemini-3.1-flash",
        status: "requires_action",
        errors: [{ code: "UNAVAILABLE", message: "Try later." }],
        steps: [
          { type: "thought", summary: [{ type: "text", text: "Look it up." }], signature: "c2ln" },
          { type: "google_search_call", id: "g1", signature: "c2ln", arguments: { queries: ["paris weather"] } },
          { type: "google_search_result", call_id: "g1", is_error: false, result: [{ search_suggestions: "paris" }] },
          { type: "mcp_server_tool_call", id: "m1", name: "search", server_name: "docs", arguments: {} },
          { type: "mcp_server_tool_result", call_id: "m1", is_error: true, result: [{ type: "text", text: "no match" }] },
          { type: "file_search_result", call_id: "s1" },
          { type: "model_output", content: [{ type: "text", text: "Sunny." }] },
          { type: "function_call", id: "fc_2", name: "log", arguments: { level: "info" } },
          { type: "a_new_kind", value: 1 },
        ],
        usage: { total_tokens: 100, total_input_tokens: 20, total_tool_use_tokens: 50, total_output_tokens: 25, total_thought_tokens: 5 },
      },
    },
  },
  otel_genai: {
    eventType: "post_call",
    clientType: "opentelemetry",
    content: {
      ...base,
      event_id: "r-otel-genai",
      provider: "otel_genai",
      model: "gpt-5-mini",
      system_prompt: [{ type: "text", content: "Be brief." }],
      messages: [
        { role: "user", parts: [{ type: "text", content: "Weather in Paris?" }, { type: "uri", modality: "image", mime_type: "image/png", uri: "https://example.com/map.png" }] },
        { role: "assistant", parts: [{ type: "reasoning", content: "Look it up." }, { type: "tool_call", id: "c1", name: "get_weather", arguments: { city: "Paris" } }] },
        { role: "tool", parts: [{ type: "tool_call_response", id: "c1", response: [{ type: "text", content: "Sunny" }] }] },
        { role: "assistant", content: [{ text: "One more." }, { toolUse: { toolUseId: "c2", name: "log", input: { level: "info" } } }] },
        { role: "user", content: [{ toolResult: { toolUseId: "c2", status: "success", content: [{ text: "ok" }] } }] },
      ],
      tools: [
        { type: "function", name: "get_weather", description: "The weather of a city", parameters: { properties: { city: { type: "string" } } } },
      ],
      response: [{ role: "assistant", parts: [{ type: "text", content: "Sunny." }], finish_reason: "stop" }],
      tool_input: { city: "Paris" },
      tool_output: "Sunny",
    },
  },
  embeddings: {
    eventType: "embeddings",
    outputDimensions: { count: 2, dimension: 1536 },
    content: {
      ...base,
      event_id: "r-embeddings",
      provider: "openai",
      model: "text-embedding-3-small",
      response: {},
      input: ["hello", "world"],
    },
  },
} satisfies Record<string, PromptRecord>;
