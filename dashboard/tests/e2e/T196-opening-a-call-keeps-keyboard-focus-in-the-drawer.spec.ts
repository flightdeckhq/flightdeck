/**
 * T196 — Opening a call in the run drawer keeps keyboard focus in the
 * drawer.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``), one
 * run with two OpenAI ``embeddings`` calls posted through ingestion with
 * their content captured.
 *
 * Opening a call replaces the button that opened it. Keyboard focus goes
 * to the call's first control, "← Back to event list", not to the page,
 * so the keyboard goes on from there: Enter returns to the call's row,
 * Tab goes into the call. The same for the Timeline's "View Prompts →".
 * Coming back to the Prompts tab with a call open moves no focus: it
 * stays on the tab the user pressed.
 *
 * Theme-agnostic: test ids, roles and focus only, so it runs under both
 * the neon-dark and clean-light theme projects.
 */
import { test, expect, type Locator, type Page } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  postPrivateEmbeddings,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

const CALLS = 2;
const MODEL = "text-embedding-3-small";
const CALL = { client_type: "flightdeck_sensor", framework: null, model: MODEL, provider: "openai" };

test.describe("T196 — opening a call keeps keyboard focus in the drawer", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
  });

  async function openRun(page: Page): Promise<Locator> {
    agent = createPrivateAgent("t196-call-focus", 1);
    await startPrivateAgent(page, agent);
    const sessionId = agent.sessionIds[0]!;
    for (let i = 1; i <= CALLS; i++) {
      await postPrivateEmbeddings(
        page,
        agent,
        sessionId,
        {
          provider: "openai",
          model: MODEL,
          system: null,
          messages: [],
          tools: null,
          response: {},
          input: [`Passage T196-${i}`],
          embedding_output: [[0.0196, -0.0196, 0.0196]],
          captured_at: new Date().toISOString(),
        },
        { ...CALL, output_dimensions: { count: 1, dimension: 3 } },
      );
    }
    await page.goto(`/events?run=${sessionId}`);
    const drawer = page.getByTestId("session-drawer");
    await expect(drawer.locator("[data-event-id]")).toHaveCount(CALLS + 1);
    return drawer;
  }

  for (const key of ["Enter", "Space"]) {
    test(`a call opened from the Prompts list with ${key} takes focus to its Back button, and ${key} there returns to its row`, async ({
      page,
    }) => {
      const drawer = await openRun(page);
      await drawer.getByTestId("drawer-tab-prompts").click();
      const row = drawer.locator('[data-testid^="prompts-row-"]').nth(1);
      await row.focus();
      await page.keyboard.press(key);

      const back = drawer.getByRole("button", { name: "← Back to event list" });
      await expect(drawer.getByTestId("prompt-viewer-embeddings")).toBeVisible();
      await expect(back).toBeFocused();
      // The next Tab stays in the drawer: it goes into the call.
      await page.keyboard.press("Tab");
      await expect(drawer.locator(":focus")).toHaveCount(1);
      await page.keyboard.press("Shift+Tab");
      await expect(back).toBeFocused();

      await page.keyboard.press(key);
      await expect(row).toBeFocused();
    });
  }

  test("the Timeline's View Prompts → takes focus to the call's Back button too", async ({ page }) => {
    const drawer = await openRun(page);
    await drawer.locator('[data-testid^="embeddings-event-row-"]').first().click();
    await drawer.getByRole("button", { name: "View Prompts →" }).focus();
    await page.keyboard.press("Enter");
    await expect(drawer.getByTestId("prompt-viewer-embeddings")).toBeVisible();
    await expect(drawer.getByRole("button", { name: "← Back to event list" })).toBeFocused();
  });

  test("coming back to the Prompts tab with a call open leaves focus on the tab", async ({ page }) => {
    const drawer = await openRun(page);
    const promptsTab = drawer.getByTestId("drawer-tab-prompts");
    await promptsTab.click();
    await drawer.locator('[data-testid^="prompts-row-"]').first().click();
    await expect(drawer.getByTestId("prompt-viewer-embeddings")).toBeVisible();
    await drawer.getByTestId("drawer-tab-timeline").click();
    await expect(drawer.getByTestId("session-event-feed")).toBeVisible();

    await promptsTab.focus();
    await page.keyboard.press("Enter");
    await expect(drawer.getByTestId("prompt-viewer-embeddings")).toBeVisible();
    await expect(promptsTab).toBeFocused();
  });
});
