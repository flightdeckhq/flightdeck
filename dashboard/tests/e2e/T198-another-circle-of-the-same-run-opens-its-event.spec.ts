/**
 * T198 — On Fleet, after "← Back to run" from an event, another circle
 * of the same run opens its own event.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``), one
 * run with two tool calls dated in the past, so their circles sit left
 * of the open drawer.
 *
 * Theme-agnostic: test ids and text only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import {
  bringSwimlaneRowIntoView,
  createPrivateAgent,
  endPrivateAgent,
  postPrivateToolCall,
  runDrawerOf,
  startPrivateAgent,
  waitForFleetReady,
  type PrivateAgent,
} from "./_fixtures";

const MINUTE_MS = 60_000;

test.describe("T198 — another circle of the same run opens its event", () => {
  // Wide enough for the older part of the lane to stay clear of the
  // drawer.
  test.use({ viewport: { width: 1800, height: 1000 } });
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
  });

  test("after Back to run, the next circle's event opens in the drawer", async ({ page }) => {
    agent = createPrivateAgent("t198-circles", 1);
    await startPrivateAgent(page, agent, { startedAgoMs: 52 * MINUTE_MS });
    const run = agent.sessionIds[0]!;
    const first = await postPrivateToolCall(page, agent, run, "t198_first", 50 * MINUTE_MS);
    const second = await postPrivateToolCall(page, agent, run, "t198_second", 40 * MINUTE_MS);

    await page.goto("/");
    await waitForFleetReady(page);
    await page.getByRole("button", { name: "1h", exact: true }).click();
    const row = await bringSwimlaneRowIntoView(page, agent.agentName);
    const circle = (eventId: string) =>
      row.locator(`[data-testid="session-circle-${run}"][data-event-id="${eventId}"]`);
    const drawer = runDrawerOf(page, run);
    const back = drawer.getByTestId("back-to-session");

    await circle(first).click();
    await expect(back).toBeVisible();
    await expect(drawer.getByText("t198_first").first()).toBeVisible();
    await back.click();
    await expect(drawer.getByTestId("session-event-feed")).toBeVisible();

    await circle(second).click();
    await expect(back).toBeVisible();
    await expect(drawer.getByText("t198_second").first()).toBeVisible();
    await back.click();
    await expect(drawer.getByTestId("session-event-feed")).toBeVisible();

    // The circle whose event was just closed opens it again.
    await circle(second).click();
    await expect(back).toBeVisible();
  });
});
