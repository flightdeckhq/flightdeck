/**
 * T222 — Closing the run drawer from the keyboard returns focus to what
 * opened it.
 *
 * Fixture: a run of the seed's lane-reuse agent, open from 120 s ago at
 * every keep-alive cycle, so its start stays in the Fleet's 5m window.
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
  agentIdByName,
  bringSwimlaneRowIntoView,
  fixtureSessionId,
  LANE_FIXTURES,
  runDrawerOf,
  waitForFleetReady,
} from "./_fixtures";
import { API_URL } from "./_stack";

const { name, roles } = LANE_FIXTURES.laneReuse;
const run = fixtureSessionId(name, roles.b);

test.describe("T222 — closing the run drawer", () => {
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

  test("returns focus to what opened it, from each place that opens it", async ({ page }) => {
    const agentId = await agentIdByName(page, name);
    const resp = await page.request.get(`${API_URL}/v1/sessions/${run}`, {
      headers: { Authorization: "Bearer tok_dev" },
    });
    const { events } = (await resp.json()) as { events: { id: string; event_type: string }[] };
    const call = events.find((e) => e.event_type === "tool_call")!.id;

    await test.step("an Events row's run badge", async () => {
      await page.goto(`/events?agent_id=${agentId}`);
      const badge = page.locator(`[data-event-id="${call}"]`).getByTestId("events-row-run-badge");
      await badge.click();
      await closeDrawer(page);
      await expect(badge).toBeFocused();
    });

    await test.step("the event drawer's link, which goes with that drawer: the row behind it", async () => {
      const row = page.locator(`[data-testid="events-row"][data-event-id="${call}"]`);
      await row.focus();
      await page.keyboard.press("Enter");
      await openAndClose(page, page.getByTestId("event-detail-view-run"));
      await expect(row).toBeFocused();
    });

    await test.step("a row of the agent drawer's Runs tab", async () => {
      await page.goto(`/agents?agent_drawer=${agentId}`);
      await page.getByTestId("agent-drawer-tab-runs").click();
      const row = page.getByTestId(`agent-drawer-run-row-${run}`);
      await openAndClose(page, row);
      await expect(row).toBeFocused();
    });

    await test.step("a run glyph on Fleet", async () => {
      await page.goto("/");
      await waitForFleetReady(page);
      await page.getByRole("button", { name: "5m", exact: true }).click();
      const row = await bringSwimlaneRowIntoView(page, name);
      const glyph = row.getByTestId(`swimlane-run-bracket-start-${run.slice(0, 8)}`);
      await openAndClose(page, glyph);
      await expect(glyph).toBeFocused();
    });
  });
});
