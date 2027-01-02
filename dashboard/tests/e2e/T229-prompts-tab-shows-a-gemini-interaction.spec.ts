/**
 * T229 — The Prompts tab shows a Gemini Interactions call in the API's terms.
 *
 * Fixture: two runs of this spec run's own, on the agent such specs share
 * (``createRunsOn``), and on each one google-genai ``post_call`` posted
 * through ingestion with the content the sensor stores for
 * ``client.interactions.create``: the request body's ``input``,
 * ``system_instruction`` and ``tools`` as sent, and the interaction as
 * received. The first asks for the weather and the model answers with a
 * function call; the second sends its result and the model answers in text
 * after a Google Search of its own.
 *
 * Theme-agnostic: test ids and text only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect, type Page } from "@playwright/test";
import { RUN_CONTENT_AGENT, createRunsOn, endPrivateAgent, postPrivatePostCall, startPrivateAgent, type PrivateAgent } from "./_fixtures";

const MODEL = "gemini-3.1-flash-lite";
const FUNCTION = "get_weather_t229";
const SIGNATURE = "ErYBCrMBT229";

/** The fields of the sensor's post_call for a Gemini call. */
const GEMINI_CALL = { client_type: "flightdeck_sensor", framework: null, model: MODEL, provider: "google" };

const TOOLS = [
  {
    type: "function",
    name: FUNCTION,
    description: "The current weather in a city.",
    parameters: {
      type: "object",
      properties: { city: { type: "string" }, unit: { type: ["string", "null"] } },
      required: ["city"],
    },
  },
];

/** What the sensor stores for an interaction. */
function interaction(input: unknown, status: string, steps: unknown[], usage: Record<string, number>): Record<string, unknown> {
  return {
    provider: "google",
    model: MODEL,
    system: "Answer in at most five words.",
    messages: [],
    tools: TOOLS,
    input,
    response: { id: "v1_t229", object: "interaction", model: MODEL, service_tier: "standard", status, steps, usage },
    captured_at: new Date().toISOString(),
  };
}

test.describe("T229 — the Prompts tab shows a Gemini interaction", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  async function openPrompts(page: Page, run: string, event: string) {
    await page.goto(`/events?event=${event}&event_session=${run}`);
    const drawer = page.getByTestId("event-detail-drawer");
    await drawer.getByTestId("detail-tab-prompts").click();
    await expect(drawer.getByTestId("prompt-viewer-interaction")).toBeVisible();
    return drawer;
  }

  test("its input, its tools by name and the steps of its answer", async ({ page }) => {
    agent = createRunsOn(RUN_CONTENT_AGENT, 2);
    await startPrivateAgent(page, agent);
    const [asking, answering] = agent.sessionIds as [string, string];
    const call = { type: "function_call", id: "call_t229", name: FUNCTION, arguments: { city: "Paris T229" } };
    const asked = await postPrivatePostCall(
      page,
      agent,
      asking,
      interaction("What is the weather in Paris? T229-ASK", "requires_action", [{ type: "thought", signature: SIGNATURE }, call], {
        total_tokens: 80,
        total_input_tokens: 64,
        total_output_tokens: 16,
        total_thought_tokens: 0,
      }),
      GEMINI_CALL,
    );
    const answered = await postPrivatePostCall(
      page,
      agent,
      answering,
      interaction(
        [call, { type: "function_result", call_id: "call_t229", result: "sunny, 21 C T229-RESULT" }],
        "completed",
        [
          { type: "google_search_call", id: "g1", signature: SIGNATURE, arguments: { queries: ["paris T229-QUERY"] } },
          { type: "google_search_result", call_id: "g1", is_error: false, result: [{ search_suggestions: "T229-FOUND" }] },
          { type: "model_output", content: [{ type: "text", text: "Sunny and 21 C. T229-ANSWER" }] },
        ],
        // The search's tokens are in the total alone: they are input.
        { total_tokens: 150, total_input_tokens: 99, total_output_tokens: 10, total_thought_tokens: 1 },
      ),
      GEMINI_CALL,
    );

    // One box for the function, by its name, with each parameter's types.
    const first = await openPrompts(page, asking, asked);
    await expect(first.getByTestId("prompt-box-system")).toContainText("Answer in at most five words.");
    await expect(first.getByTestId("prompt-box-input")).toContainText("T229-ASK");
    await expect(first.locator('[data-testid^="prompt-box-tool-"][data-view]')).toHaveCount(1);
    const tool = first.getByTestId("prompt-box-tool-0");
    await expect(tool).toContainText(FUNCTION);
    await expect(tool).toContainText("string | null");
    const response = first.getByTestId("prompt-box-response");
    const callBox = response.getByTestId("content-block-tool-use");
    await expect(callBox).toContainText(FUNCTION);
    await expect(callBox).toContainText("Paris T229");
    await expect(response.getByTestId("interaction-status")).toHaveText("status · requires_action");
    await expect(response).toContainText("Tokens in: 64 · Tokens out: 16");
    // The signature is named, and its bytes are in the JSON view alone.
    await expect(response.getByTestId("interaction-signature")).toContainText("signature");
    await expect(response).not.toContainText(SIGNATURE);
    await response.getByTestId("prompt-box-response-json").click();
    await expect(response.getByTestId("prompt-box-response-json-view")).toContainText(SIGNATURE);

    // The next turn: the result under the function it answers, and each step
    // under its type.
    const second = await openPrompts(page, answering, answered);
    const result = second.getByTestId("prompt-box-input-1");
    await expect(result.getByTestId("tool-reply-target")).toHaveText(FUNCTION);
    await expect(result).toContainText("T229-RESULT");
    const steps = second.getByTestId("prompt-box-response").getByTestId("interaction-step");
    await expect(steps).toHaveCount(3);
    for (const [i, [type, text]] of [
      ["google_search_call", "T229-QUERY"],
      ["google_search_result", "T229-FOUND"],
      ["model_output", "T229-ANSWER"],
    ].entries()) {
      await expect(steps.nth(i)).toHaveAttribute("data-step-type", type!);
      await expect(steps.nth(i)).toContainText(text!);
    }
    await expect(second.getByTestId("prompt-box-response")).toContainText("Tokens in: 139 · Tokens out: 11");
  });
});
