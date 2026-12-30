/**
 * T201 — A run that ended while its drawer was closed opens as closed,
 * never as active with a Stop Agent button.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * one active sensor run. The user opens it, closes the drawer, the run
 * ends, and the user opens it again. The second read of the run is held
 * (``page.route``) to look at the drawer before it arrives.
 *
 * Theme-agnostic: test ids and attributes only, so it runs under both
 * the neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  PRIVATE_SENSOR_RUN,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";
import { API_URL } from "./_stack";

test.describe("T201 — a run that ended behind a closed drawer", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
  });

  test("opens without a state until it is read again, then as closed", async ({ page }) => {
    agent = createPrivateAgent("t201-reopen", 1);
    await startPrivateAgent(page, agent, { fields: PRIVATE_SENSOR_RUN });
    const run = agent.sessionIds[0]!;
    await page.goto(`/events?agent_id=${agent.agentId}`);
    const open = page.getByRole("button", { name: `Open run ${run}` }).first();
    const drawer = runDrawerOf(page, run);
    const state = drawer.getByTestId("session-drawer-state");
    const stop = drawer.getByTestId("session-drawer-stop-agent");

    await open.click();
    await expect(state).toHaveAttribute("data-state", "active");
    await expect(stop).toBeVisible();
    await drawer.getByTestId("session-drawer-close").click();
    await expect(drawer).toHaveCount(0);

    await endPrivateAgent(page, agent);
    await expect
      .poll(async () => {
        const resp = await page.request.get(`${API_URL}/v1/sessions/${run}`);
        return ((await resp.json()) as { session: { state: string } }).session.state;
      })
      .toBe("closed");

    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route(`**/v1/sessions/${run}?*`, async (route) => {
      await held;
      await route.continue();
    });
    await open.click();
    await expect(drawer.getByTestId("session-event-feed")).toBeVisible();
    await expect(state).toHaveCount(0);
    await expect(stop).toHaveCount(0);

    release();
    await expect(state).toHaveAttribute("data-state", "closed");
    await expect(stop).toHaveCount(0);
  });
});
