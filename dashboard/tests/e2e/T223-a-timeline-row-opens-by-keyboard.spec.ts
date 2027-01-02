/**
 * T223 — A row of the run drawer's Timeline can be reached and expanded
 * with the keyboard alone, and says so to assistive technology.
 *
 * Fixture: an agent of this spec run's own with one run and one call.
 *
 * Theme-agnostic: roles and focus only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  postPrivateToolCall,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

test.describe("T223 — a Timeline row", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
  });

  test("is reached with Tab, expands with Enter and folds with Space", async ({ page }) => {
    agent = createPrivateAgent("t223-keyboard", 1);
    const run = agent.sessionIds[0]!;
    await startPrivateAgent(page, agent);
    await postPrivateToolCall(page, agent, run, "t223_tool", 0);

    await page.goto(`/events?run=${run}`);
    const drawer = runDrawerOf(page, run);
    const feed = drawer.getByTestId("session-event-feed");
    const row = feed.getByRole("button", { name: /t223_tool/ });
    await expect(row).toHaveAttribute("aria-expanded", "false");

    // The newest event's row is the feed's first stop after the pills
    // that pick how many events it holds.
    await feed.getByTestId("events-limit-pills").getByRole("button").last().focus();
    await page.keyboard.press("Tab");
    await expect(row).toBeFocused();

    await page.keyboard.press("Enter");
    await expect(row).toHaveAttribute("aria-expanded", "true");
    await expect(row).toBeFocused();
    const openDetail = feed.getByTestId("open-full-detail");
    await expect(openDetail).toBeVisible();

    await page.keyboard.press("Space");
    await expect(row).toHaveAttribute("aria-expanded", "false");
    await expect(openDetail).toHaveCount(0);
    await expect(row).toBeFocused();
  });
});
