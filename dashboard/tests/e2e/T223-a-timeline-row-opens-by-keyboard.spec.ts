/**
 * T223 — A row of the run drawer's Timeline can be reached and expanded
 * with the keyboard alone, and says so to assistive technology. Its text
 * can still be selected with the mouse.
 *
 * Fixture: the seed's closed Claude Code run, which no keep-alive posts
 * to, so its newest event stays its first row.
 *
 * Theme-agnostic: roles, focus and selected text only, so it runs under
 * both the neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import { CODING_AGENT, fixtureSessionId, runDrawerOf } from "./_fixtures";

const RUN = fixtureSessionId(CODING_AGENT.name, "recent-closed");

test.describe("T223 — a Timeline row", () => {
  test("is reached with Tab, expands with Enter and folds with Space", async ({ page }) => {
    await page.goto(`/events?run=${RUN}`);
    const feed = runDrawerOf(page, RUN).getByTestId("session-event-feed");
    // Closed rows only until one is opened below.
    const row = feed.getByRole("button", { expanded: false }).first();
    await expect(row).toBeVisible();
    const eventId = await row.getAttribute("data-event-id");
    const newest = feed.locator(`[data-event-id="${eventId}"]`);

    // The newest event's row is the feed's first stop after the pills
    // that pick how many events it holds.
    await feed.getByTestId("events-limit-pills").getByRole("button").last().focus();
    await page.keyboard.press("Tab");
    await expect(newest).toBeFocused();

    await page.keyboard.press("Enter");
    await expect(newest).toHaveAttribute("aria-expanded", "true");
    await expect(newest).toBeFocused();
    const openDetail = feed.getByTestId("open-full-detail");
    await expect(openDetail).toBeVisible();

    await page.keyboard.press("Space");
    await expect(newest).toHaveAttribute("aria-expanded", "false");
    await expect(openDetail).toHaveCount(0);
    await expect(newest).toBeFocused();
  });

  test("has text that the mouse can select", async ({ page }) => {
    await page.goto(`/events?run=${RUN}`);
    const feed = runDrawerOf(page, RUN).getByTestId("session-event-feed");
    const line = feed.getByTestId("event-row-detail").first();
    const text = (await line.textContent())!;
    const time = feed.getByRole("button", { expanded: false }).first().locator(":scope > span").last();

    // From the line's first letter to the row's time.
    await line.hover({ position: { x: 1, y: 8 } });
    await page.mouse.down();
    await time.hover();
    await page.mouse.up();
    expect(await page.evaluate(() => getSelection()!.toString())).toContain(text);
  });
});
