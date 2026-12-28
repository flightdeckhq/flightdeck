/**
 * T200 — Opening an event's full detail, going back from it and
 * switching runs from inside the run drawer keep keyboard focus in the
 * drawer.
 *
 * Fixture: agents of this spec run's own: a parent run, and a sub-agent
 * run under it with enough tool calls that its Timeline scrolls.
 *
 * Each of these replaces the control that was pressed:
 * - "Open full detail →": focus goes to "← Back to run", and from there
 *   back to the same "Open full detail →", in view;
 * - the header pill to the parent run, and the sub-agents tab's link to
 *   it: focus goes to the parent run's panel, and Tab to its first
 *   control.
 *
 * Theme-agnostic: test ids, roles and focus only, so it runs under both
 * the neon-dark and clean-light theme projects.
 */
import { test, expect, type Page } from "@playwright/test";
import {
  createPrivateAgent,
  createPrivateSubAgent,
  endPrivateAgent,
  postPrivateToolCall,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

const CALLS = 20;

test.describe("T200 — the run drawer keeps keyboard focus", () => {
  let agents: PrivateAgent[] = [];

  test.afterEach(async ({ page }) => {
    for (const agent of agents) await endPrivateAgent(page, agent);
    agents = [];
  });

  /** A sub-agent run with ``calls`` tool calls, open in the drawer. */
  async function openChild(page: Page, calls: number) {
    const parent = createPrivateAgent("t200-focus", 1);
    agents.push(parent);
    await startPrivateAgent(page, parent);
    const parentRun = parent.sessionIds[0]!;
    const child = createPrivateSubAgent(parent, "worker", [parentRun]);
    agents.push(child);
    await startPrivateAgent(page, child);
    const childRun = child.sessionIds[0]!;
    const eventIds = await Promise.all(
      Array.from({ length: calls }, (_, i) =>
        postPrivateToolCall(page, child, childRun, `t200_tool_${i}`, i * 1000),
      ),
    );
    await page.goto(`/events?run=${childRun}`);
    const drawer = runDrawerOf(page, childRun);
    await expect(drawer.locator("[data-event-id]")).toHaveCount(calls + 1);
    return { drawer, parentRun, childRun, eventIds };
  }

  test("Open full detail → and Back to run hand focus to each other", async ({ page }) => {
    const { drawer, eventIds } = await openChild(page, CALLS);
    // Far enough down that the Timeline has scrolled.
    await drawer.locator(`[data-event-id="${eventIds[CALLS - 2]!}"]`).click();
    const open = drawer.getByTestId("open-full-detail");
    const back = drawer.getByTestId("back-to-session");

    await open.focus();
    await page.keyboard.press("Enter");
    await expect(back).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(drawer.getByTestId("detail-tab-details")).toBeFocused();
    await page.keyboard.press("Shift+Tab");

    await page.keyboard.press("Enter");
    await expect(drawer.getByTestId("session-event-feed")).toBeVisible();
    await expect(open).toBeFocused();
    await expect(open).toBeInViewport();
  });

  test("the header pill to the parent run takes focus to that run's panel", async ({ page }) => {
    const { drawer, parentRun, childRun } = await openChild(page, 1);
    await drawer.getByTestId("drawer-headline-relationship-pill").focus();
    await page.keyboard.press("Enter");

    // Checked once the first run's panel, with the pill, has gone.
    await expect(runDrawerOf(page, childRun)).toHaveCount(0);
    const next = runDrawerOf(page, parentRun);
    await expect(next).toBeFocused();
    await expect(next).toHaveAccessibleName(`Run ${parentRun.slice(0, 8)}`);
    await page.keyboard.press("Tab");
    await expect(next.locator(":focus")).toHaveCount(1);
  });

  test("the Sub-agents tab's link to the parent run does too", async ({ page }) => {
    const { drawer, parentRun, childRun } = await openChild(page, 1);
    await drawer.getByTestId("drawer-tab-sub-agents").click();
    await drawer.getByTestId("sub-agents-spawned-from-link").focus();
    await page.keyboard.press("Enter");

    await expect(runDrawerOf(page, childRun)).toHaveCount(0);
    await expect(runDrawerOf(page, parentRun)).toBeFocused();
  });
});
