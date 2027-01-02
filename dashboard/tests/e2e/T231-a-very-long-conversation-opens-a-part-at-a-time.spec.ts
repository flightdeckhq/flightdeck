/**
 * T231 — A very long conversation opens in the Prompts tab: its first
 * messages are drawn, a button draws the next ones, and the tab answers
 * meanwhile.
 *
 * Fixture: one run of this spec run's own, on the agent such specs share
 * (``createRunsOn``), and one ``post_call`` posted through ingestion, whose
 * content is a conversation of 12,000 short messages, over half the megabyte
 * ingestion takes. Drawn whole, it keeps the page from answering for
 * seconds.
 *
 * Theme-agnostic: test ids and text only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import { RUN_CONTENT_AGENT, createRunsOn, endPrivateAgent, postPrivatePostCall, startPrivateAgent, type PrivateAgent } from "./_fixtures";

const MESSAGES = 12_000;
/** PromptViewer's ENTRIES_DRAWN. */
const DRAWN = 200;

test.describe("T231 — a very long conversation", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("draws its first messages and the next at each press, and the keyboard goes on from there", async ({ page }) => {
    agent = createRunsOn(RUN_CONTENT_AGENT, 1);
    const run = agent.sessionIds[0]!;
    await startPrivateAgent(page, agent);
    const event = await postPrivatePostCall(
      page,
      agent,
      run,
      {
        provider: "anthropic",
        model: "claude-sonnet-4-5",
        system: null,
        messages: Array.from({ length: MESSAGES }, (_, i) => ({ role: i % 2 ? "assistant" : "user", content: `T231 turn ${i}` })),
        tools: null,
        response: { content: [{ type: "text", text: "T231-ANSWER" }] },
        captured_at: new Date().toISOString(),
      },
      { model: "claude-sonnet-4-5" },
    );

    await page.goto(`/events?event=${event}&event_session=${run}`);
    const drawer = page.getByTestId("event-detail-drawer");
    await drawer.getByTestId("detail-tab-prompts").click();
    await expect(drawer.getByRole("button", { name: /^Messages/ })).toContainText("(12000)");
    const messages = drawer.locator('[data-testid^="prompt-box-message-"][data-view]');
    await expect(messages).toHaveCount(DRAWN);
    // The answer is under the messages that are drawn, not under them all.
    await expect(drawer.getByTestId("prompt-box-response")).toContainText("T231-ANSWER");

    const more = drawer.getByTestId("show-more-entries");
    await expect(more).toHaveText("Show 200 more messages (11,800 not shown)");
    await more.focus();
    await page.keyboard.press("Enter");
    await expect(messages).toHaveCount(DRAWN * 2);
    await expect(more).toHaveText("Show 200 more messages (11,600 not shown)");
    await expect(drawer.getByTestId(`prompt-box-message-${DRAWN}`)).toBeFocused();
    await expect(drawer.getByTestId(`prompt-box-message-${DRAWN}`)).toContainText(`T231 turn ${DRAWN}`);
    await page.keyboard.press("Tab");
    await expect(drawer.getByTestId(`prompt-box-message-${DRAWN}-rendered`)).toBeFocused();
  });
});
