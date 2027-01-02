/**
 * T224 — Switching the run drawer to another run and back before the
 * first run's panel has slid out leaves the first run's drawer working:
 * its tabs keep their scroll positions, and opening a call and going back
 * moves keyboard focus with it.
 *
 * Fixture: an agent of this spec run's own with two runs, the first with
 * enough calls that its Timeline scrolls and one captured call for its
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
import {
  createPrivateAgent,
  endPrivateAgent,
  postPrivateEmbeddings,
  postPrivateToolCall,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

/** Calls enough that the Timeline scrolls. */
const CALLS = 30;
/** Where the Timeline is left before a tab switch. */
const OFFSET = 300;
const MODEL = "text-embedding-3-small";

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
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
  });

  test("leaves its tabs' scroll positions and the Prompts tab's focus working", async ({ page }) => {
    agent = createPrivateAgent("t224-return", 2);
    const [first, second] = agent.sessionIds as [string, string];
    await startPrivateAgent(page, agent);
    const owner = agent;
    await Promise.all(
      Array.from({ length: CALLS }, (_, i) => postPrivateToolCall(page, owner, first, `t224_tool_${i}`, (i + 1) * 1000)),
    );
    const call = await postPrivateEmbeddings(
      page,
      agent,
      first,
      {
        provider: "openai",
        model: MODEL,
        system: null,
        messages: [],
        tools: null,
        response: {},
        input: "Passage T224",
        embedding_output: [[0.0224, -0.0224, 0.0224]],
        captured_at: new Date().toISOString(),
      },
      {
        client_type: "flightdeck_sensor",
        framework: null,
        model: MODEL,
        provider: "openai",
        output_dimensions: { count: 1, dimension: 3 },
      },
    );

    await page.goto(`/events?agent_id=${agent.agentId}&run=${second}`);
    await expect(runDrawerOf(page, second).getByTestId("session-event-feed")).toBeVisible();
    await page.getByRole("button", { name: `Open run ${first}` }).first().click();
    await expect(runDrawerOf(page, second)).toHaveCount(0);
    const drawer = runDrawerOf(page, first);
    await expect(drawer.locator("[data-event-id]")).toHaveCount(CALLS + 2);
    await switchThereAndBack(page, first, second);

    const content = drawer.getByTestId("session-drawer-tab-content");
    await expect(drawer.locator("[data-event-id]")).toHaveCount(CALLS + 2);
    await content.evaluate((el, top) => {
      el.scrollTop = top;
    }, OFFSET);
    await expect.poll(() => scrollTopOf(content)).toBe(OFFSET);

    await drawer.getByTestId("drawer-tab-prompts").click();
    const row = drawer.getByTestId(`prompts-row-${call}`);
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
