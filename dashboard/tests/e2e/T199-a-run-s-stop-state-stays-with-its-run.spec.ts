/**
 * T199 — What the user did with one run's Stop Agent button does not
 * show under the next run the drawer switches to.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * two active sensor runs. The stop request is answered by the test
 * (``page.route``), so no directive is stored.
 *
 * - A refused stop's message is in the confirm dialog, then in the drawer
 *   of its run, and stays with it.
 * - A run just stopped reads "Shutdown pending"; the next one still has
 *   its Stop Agent button.
 * - Browser Back with the confirm dialog open switches runs behind it:
 *   the dialog closes, since its Stop would now stop another run, and
 *   keyboard focus is in the drawer.
 *
 * Theme-agnostic: test ids, roles and text only, so it runs under both
 * the neon-dark and clean-light theme projects.
 */
import { test, expect, type Page } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  PRIVATE_SENSOR_RUN,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

const STOP = "session-drawer-stop-agent";
const REFUSED = /API 500/;

test.describe("T199 — a run's stop state stays with its run", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
  });

  /** Two active runs, the first open in the drawer on its agent's events. */
  async function openFirst(page: Page): Promise<[string, string]> {
    agent = createPrivateAgent("t199-stop", 2);
    await startPrivateAgent(page, agent, { fields: PRIVATE_SENSOR_RUN });
    const [first, second] = agent.sessionIds as [string, string];
    await page.goto(`/events?agent_id=${agent.agentId}&run=${first}`);
    await expect(runDrawerOf(page, first).getByTestId(STOP)).toBeVisible();
    return [first, second];
  }

  async function answerStopsWith(page: Page, status: number): Promise<void> {
    await page.route("**/v1/directives", (route) =>
      route.request().method() === "POST"
        ? route.fulfill({ status, contentType: "application/json", body: "{}" })
        : route.fallback(),
    );
  }

  async function confirmStop(page: Page, run: string): Promise<void> {
    await runDrawerOf(page, run).getByTestId(STOP).click();
    await page.getByRole("dialog").getByRole("button", { name: "Stop Agent" }).click();
  }

  const openFromTable = (page: Page, run: string) =>
    page.getByRole("button", { name: `Open run ${run}` }).first().click();

  test("a refused stop's message does not show under the next run", async ({ page }) => {
    const [first, second] = await openFirst(page);
    await answerStopsWith(page, 500);
    await confirmStop(page, first);
    await expect(page.getByRole("dialog").getByText(REFUSED)).toBeVisible();
    await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();
    await expect(runDrawerOf(page, first).getByText(REFUSED)).toBeVisible();

    await openFromTable(page, second);
    const next = runDrawerOf(page, second);
    await expect(next.getByTestId(STOP)).toBeVisible();
    await expect(next.getByText(REFUSED)).toHaveCount(0);
  });

  test("the run opened right after a stop does not read Shutdown pending", async ({ page }) => {
    const [first, second] = await openFirst(page);
    await answerStopsWith(page, 201);
    await confirmStop(page, first);
    await expect(runDrawerOf(page, first).getByTestId("shutdown-pending-indicator")).toBeVisible();

    await openFromTable(page, second);
    // Whichever of the two the header shows first is the one it opened with.
    const next = runDrawerOf(page, second);
    const shown = next.getByTestId(STOP).or(next.getByTestId("shutdown-pending-indicator"));
    await expect(shown).toBeVisible();
    expect(await shown.getAttribute("data-testid")).toBe(STOP);
  });

  test("browser Back with the confirm dialog open closes it, and focus is in the drawer", async ({ page }) => {
    const [first, second] = await openFirst(page);
    await openFromTable(page, second);
    await runDrawerOf(page, second).getByTestId(STOP).click();
    await expect(page.getByRole("dialog")).toBeVisible();

    await page.goBack();
    const drawer = runDrawerOf(page, first);
    await expect(drawer.getByTestId(STOP)).toBeVisible();
    await expect(runDrawerOf(page, second)).toHaveCount(0);
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(drawer).toBeFocused();
  });
});
