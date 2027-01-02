/**
 * T230 — The Prompts tab shows the name of a tool call that gives it as an
 * object, and sets the types of a parameter that has several apart.
 *
 * Fixture: two runs of this spec run's own, on the agent such specs share
 * (``createRunsOn``), and on each one ``post_call`` posted through ingestion
 * with its content captured: an OpenAI chat whose assistant message calls
 * two tools that name themselves with an object, and a Responses call that
 * does.
 *
 * Theme-agnostic: test ids and text only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect, type Page } from "@playwright/test";
import { RUN_CONTENT_AGENT, createRunsOn, endPrivateAgent, postPrivatePostCall, startPrivateAgent, type PrivateAgent } from "./_fixtures";

const MODEL = "gpt-5-mini";
const OPENAI_CALL = { client_type: "flightdeck_sensor", framework: null, model: MODEL, provider: "openai" };
const PARAMETERS = {
  type: "object",
  properties: { city: { type: "string" }, unit: { type: ["string", "null"] }, days: { type: ["integer", "string", "null"] } },
};

test.describe("T230 — tool names and types as sent", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  async function openPrompts(page: Page, run: string, event: string) {
    await page.goto(`/events?event=${event}&event_session=${run}`);
    const drawer = page.getByTestId("event-detail-drawer");
    await drawer.getByTestId("detail-tab-prompts").click();
    await expect(drawer.getByTestId("prompt-viewer-model")).toBeVisible();
    return drawer;
  }

  test("a call's box and its result carry the name the object holds", async ({ page }) => {
    agent = createRunsOn(RUN_CONTENT_AGENT, 2);
    await startPrivateAgent(page, agent);
    const [chatRun, responsesRun] = agent.sessionIds as [string, string];
    const fn = (name: unknown) => ({ name, arguments: '{"city":"Paris"}' });
    const chat = await postPrivatePostCall(
      page,
      agent,
      chatRun,
      {
        provider: "openai",
        model: MODEL,
        system: null,
        messages: [
          { role: "user", content: "Weather in Paris?" },
          {
            role: "assistant",
            content: null,
            tool_calls: [
              { id: "call_a", type: "function", function: fn({ name: "t230_weather", version: 2 }) },
              { id: "call_b", type: "function", function: fn({ id: "t230-no-name" }) },
            ],
          },
          { role: "tool", tool_call_id: "call_a", content: "sunny" },
        ],
        tools: [{ type: "function", function: { name: "t230_weather", description: "The weather.", parameters: PARAMETERS } }],
        response: { object: "chat.completion", choices: [{ message: { role: "assistant", content: "Sunny." } }] },
        captured_at: new Date().toISOString(),
      },
      OPENAI_CALL,
    );
    const responses = await postPrivatePostCall(
      page,
      agent,
      responsesRun,
      {
        provider: "openai",
        model: MODEL,
        system: null,
        messages: [],
        tools: null,
        input: [{ type: "function_call", call_id: "call_c", ...fn({ name: "t230_forecast" }) }],
        response: { object: "response", status: "completed", output: [] },
        captured_at: new Date().toISOString(),
      },
      OPENAI_CALL,
    );

    const chatDrawer = await openPrompts(page, chatRun, chat);
    const calls = chatDrawer.getByTestId("prompt-box-message-1").getByTestId("content-block-tool-use");
    await expect(calls.nth(0).locator(":scope > :first-child")).toHaveText("t230_weather");
    await expect(calls.nth(1).locator(":scope > :first-child")).toHaveText('{"id":"t230-no-name"}');
    await expect(chatDrawer.getByTestId("prompt-box-message-2").getByTestId("tool-reply-target")).toHaveText("t230_weather");
    const tool = chatDrawer.getByTestId("prompt-box-tool-0");
    await expect(tool).toContainText("unit·string | null");
    await expect(tool).toContainText("days·integer | string | null");

    const responsesDrawer = await openPrompts(page, responsesRun, responses);
    await expect(responsesDrawer.getByTestId("responses-function-call")).toContainText("t230_forecast");
  });
});
