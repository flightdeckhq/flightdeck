/**
 * T224 — Switching the run drawer to another run and back before the
 * first run's panel has slid out leaves the first run's drawer working:
 * its tabs keep their scroll positions, and opening a call and going back
 * moves keyboard focus with it.
 *
 * Fixture: two of the seeded Claude Code agent's runs, the first with
 * enough events that its Timeline scrolls and with captured calls for its
 * Prompts tab.
 *
 * The return is made from inside the page, on the frame the second run's
 * Timeline appears, so the first one's panel is still sliding out; that
 * it was the same panel that came back is asserted. The second run was
 * open before, so the drawer shows what it read then at once.
 *
 * Theme-agnostic: test ids, focus and scroll offsets only, so it runs
 * under both the neon-dark and clean-light theme projects.
 */
import { test, expect, type Locator, type Page } from "@playwright/test";
import { agentIdByName, CODING_AGENT, fixtureSessionId, runDrawerOf } from "./_fixtures";

const FIRST = fixtureSessionId(CODING_AGENT.name, "fresh-active");
const SECOND = fixtureSessionId(CODING_AGENT.name, "recent-closed");
/** Low enough that the nine events the seed gives the first run scroll in
 *  its Timeline. */
const LOW_WINDOW = { width: 1280, height: 500 };
/** Where the Timeline is left before a tab switch. */
const OFFSET = 60;

/** Open run ``second`` from the Events table and, on the first frame its
 *  tab content is there, run ``first`` again. */
async function switchThereAndBack(page: Page, first: string, second: string): Promise<void> {
  await page.evaluate(
    async ([a, b]) => {
      const panel = (id: string) => document.querySelector(`[data-testid="session-drawer"][data-session-id="${id}"]`);
      const open = (id: string) =>
        document.querySelector<HTMLElement>(`[data-testid="events-row-run-badge"][aria-label="Open run ${id}"]`)!.click();
      panel(a!)!.setAttribute("data-first-panel", "true");
      open(b!);
      await new Promise<void>((resolve) => {
        const check = () =>
          panel(b!)?.querySelector('[data-testid="session-drawer-tab-content"]') ? resolve() : requestAnimationFrame(check);
        check();
      });
      open(a!);
    },
    [first, second],
  );
  await expect(runDrawerOf(page, second)).toHaveCount(0);
  await expect(runDrawerOf(page, first)).toHaveAttribute("data-first-panel", "true");
}

function scrollTopOf(content: Locator): Promise<number> {
  return content.evaluate((el) => el.scrollTop);
}

test.describe("T224 — a quick return to a run", () => {
  test("leaves its tabs' scroll positions and the Prompts tab's focus working", async ({ page }) => {
    await page.setViewportSize(LOW_WINDOW);
    const agentId = await agentIdByName(page, CODING_AGENT.name);
    // One row for each of the agent's runs.
    await page.goto(`/events?agent_id=${agentId}&event_type=session_start&from=2020-01-01T00:00:00Z&run=${SECOND}`);
    await expect(runDrawerOf(page, SECOND).getByTestId("session-event-feed")).toBeVisible();
    await page.getByRole("button", { name: `Open run ${FIRST}` }).first().click();
    await expect(runDrawerOf(page, SECOND)).toHaveCount(0);
    const drawer = runDrawerOf(page, FIRST);
    await expect(drawer.getByTestId("session-event-feed")).toBeVisible();
    await switchThereAndBack(page, FIRST, SECOND);

    const content = drawer.getByTestId("session-drawer-tab-content");
    await expect(drawer.getByTestId("session-event-feed")).toBeVisible();
    await content.evaluate((el, top) => {
      el.scrollTop = top;
    }, OFFSET);
    await expect.poll(() => scrollTopOf(content)).toBe(OFFSET);

    await drawer.getByTestId("drawer-tab-prompts").click();
    const row = drawer.locator('[data-testid^="prompts-row-"]').first();
    await row.focus();
    await page.keyboard.press("Enter");
    const back = drawer.getByTestId("prompts-call-back");
    await expect(back).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(row).toBeFocused();

    await drawer.getByTestId("drawer-tab-timeline").click();
    await expect(drawer.getByTestId("session-event-feed")).toBeVisible();
    await expect.poll(() => scrollTopOf(content)).toBe(OFFSET);
  });
});
