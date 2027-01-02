/**
 * T222 — Closing the run drawer from the keyboard returns focus to what
 * opened it.
 *
 * Fixture: an agent of this spec run's own with one run and one call.
 *
 * - From the run badge of an Events row: back to the badge.
 * - From the event drawer's "View entire run →", which closes with that
 *   drawer: back to the row the event drawer was opened from.
 * - From a run glyph on Fleet: back to the glyph.
 * - From a row of the agent drawer's Runs tab: back to the row.
 *
 * Theme-agnostic: test ids and focus only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect, type Locator, type Page } from "@playwright/test";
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

test.describe("T222 — closing the run drawer", () => {
  let agent: PrivateAgent;
  let run: string;
  let call: string;

  test.beforeEach(async ({ page }) => {
    agent = createPrivateAgent("t222-close", 1);
    run = agent.sessionIds[0]!;
    await startPrivateAgent(page, agent);
    call = await postPrivateToolCall(page, agent, run, "t222_tool", 0);
  });

  test.afterEach(async ({ page }) => {
    await endPrivateAgent(page, agent);
  });

  /** Open the run with the focused control, by keyboard, and close it. */
  async function openAndClose(page: Page, control: Locator): Promise<void> {
    await control.focus();
    await page.keyboard.press("Enter");
    await closeDrawer(page);
  }

  /** Close the run with the drawer's Close button, by keyboard. */
  async function closeDrawer(page: Page): Promise<void> {
    const close = runDrawerOf(page, run).getByTestId("session-drawer-close");
    await expect(close).toBeVisible();
    await close.focus();
    await page.keyboard.press("Enter");
    await expect(runDrawerOf(page, run)).toHaveCount(0);
  }

  test("returns focus to the Events row's run badge", async ({ page }) => {
    await page.goto(`/events?agent_id=${agent.agentId}`);
    const badge = page.locator(`[data-event-id="${call}"]`).getByTestId("events-row-run-badge");
    await badge.click();
    await closeDrawer(page);
    await expect(badge).toBeFocused();
  });

  test("returns focus to the row behind the event drawer it was opened from", async ({ page }) => {
    await page.goto(`/events?agent_id=${agent.agentId}`);
    const row = page.locator(`[data-testid="events-row"][data-event-id="${call}"]`);
    await row.focus();
    await page.keyboard.press("Enter");
    await openAndClose(page, page.getByTestId("event-detail-view-run"));
    await expect(row).toBeFocused();
  });

  test("returns focus to the run glyph on Fleet", async ({ page }) => {
    await page.goto("/");
    await waitForFleetReady(page);
    const row = await bringSwimlaneRowIntoView(page, agent.agentName);
    const glyph = row.getByTestId(`swimlane-run-bracket-start-${run.slice(0, 8)}`);
    await openAndClose(page, glyph);
    await expect(glyph).toBeFocused();
  });

  test("returns focus to the row of the agent drawer's Runs tab", async ({ page }) => {
    await page.goto(`/agents?agent_drawer=${agent.agentId}`);
    await page.getByTestId("agent-drawer-tab-runs").click();
    const row = page.getByTestId(`agent-drawer-run-row-${run}`);
    await openAndClose(page, row);
    await expect(row).toBeFocused();
  });
});
