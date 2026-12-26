/**
 * T206 — With one run open in two drawers (Fleet's own and the per-agent
 * modal's), a drawer that refetches keeps showing the newest read of the
 * run: one that ended does not go back to active meanwhile.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * two live sensor runs, so its Fleet row has the runs chip.
 *
 * The E2E projects switch the live stream off for every spec (the
 * keep-alive flag in playwright.config.ts). This spec removes the flag
 * and answers the page's socket itself, never connected to the server:
 * the page hears nothing of the run's end, as while its connection is
 * down. Both drawers read the run again when the spec makes the stream
 * reconnect, and when the page size changes in one of them. Those reads
 * are held to look at the drawers meanwhile.
 *
 * Theme-agnostic: test ids and data attributes only, so it runs under
 * both the neon-dark and clean-light theme projects.
 */
import { test, expect, type Page, type WebSocketRoute } from "@playwright/test";
import { DISABLE_KEEPALIVE_WS_STORAGE_KEY } from "../../src/lib/constants";
import {
  bringSwimlaneRowIntoView,
  createPrivateAgent,
  endPrivateAgent,
  endPrivateRun,
  PRIVATE_SENSOR_RUN,
  runDrawerOf,
  startPrivateAgent,
  waitForFleetReady,
  type PrivateAgent,
} from "./_fixtures";

/** How long the page may take to reconnect its stream and catch up. */
const RECONNECT_WAIT_MS = 20_000;

test.describe("T206 — one run in two drawers", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: "ignoreErrors" });
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  /** One run opened in Fleet's drawer while active, ended unheard, and
   *  opened in the per-agent modal's: both show it closed, though the
   *  first's own read said active. */
  async function openInBothDrawers(page: Page) {
    agent = createPrivateAgent("t206-two-drawers", 2);
    const run = agent.sessionIds[0]!;
    await startPrivateAgent(page, agent, { fields: PRIVATE_SENSOR_RUN });

    await page.addInitScript((key) => {
      window.localStorage.removeItem(key);
    }, DISABLE_KEEPALIVE_WS_STORAGE_KEY);
    const sockets: WebSocketRoute[] = [];
    await page.routeWebSocket(/\/api\/v1\/stream/, (ws) => {
      sockets.push(ws);
    });

    await page.goto("/");
    await waitForFleetReady(page);
    const row = await bringSwimlaneRowIntoView(page, agent.agentName);
    const start = `button[data-bracket-kind="start"][data-session-id="${run}"]`;
    await row.locator(start).first().click();
    const drawers = runDrawerOf(page, run);
    const states = drawers.getByTestId("session-drawer-state");
    const shown = () => states.evaluateAll((els) => els.map((el) => el.getAttribute("data-state")));
    await expect.poll(shown).toEqual(["active"]);

    await endPrivateRun(page, agent, run);
    await row.getByTestId("swimlane-runs-chip").click();
    const modal = page.getByTestId("per-agent-swimlane-modal");
    await modal.locator(start).first().click();
    await expect(drawers).toHaveCount(2);
    await expect.poll(shown).toEqual(["closed", "closed"]);
    return { run, sockets, drawers, shown, modal };
  }

  /** Holds every read of ``run`` from now on until ``release``.
   *  ``pageSizes`` lists what each one asked for. */
  async function holdReads(page: Page, run: string) {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    const pageSizes: (string | null)[] = [];
    await page.route(`**/v1/sessions/${run}?*`, async (route) => {
      pageSizes.push(new URL(route.request().url()).searchParams.get("events_limit"));
      await held;
      await route.continue();
    });
    return { pageSizes, release };
  }

  test("both keep showing it closed while they read it again", async ({ page }) => {
    const { run, sockets, drawers, shown } = await openInBothDrawers(page);
    const { pageSizes, release } = await holdReads(page, run);
    expect(sockets).toHaveLength(1);
    await sockets[0]!.close();
    await expect.poll(() => pageSizes.length, { timeout: RECONNECT_WAIT_MS }).toBe(2);
    expect(await shown()).toEqual(["closed", "closed"]);
    await expect(drawers.getByTestId("session-drawer-stop-agent")).toHaveCount(0);

    release();
    await expect.poll(shown).toEqual(["closed", "closed"]);
  });

  test("a new page size in either keeps it closed", async ({ page }) => {
    const { run, drawers, shown, modal } = await openInBothDrawers(page);
    const { pageSizes, release } = await holdReads(page, run);

    // In the modal's drawer: Fleet's reads the run again too, on the next
    // tick of the page's clock.
    await modal.getByTestId("events-limit-pill-50").click();
    await expect.poll(() => [...pageSizes].sort()).toEqual(["100", "50"]);
    expect(await shown()).toEqual(["closed", "closed"]);
    await expect(drawers.getByTestId("session-drawer-stop-agent")).toHaveCount(0);

    // In Fleet's own, with the modal and its drawer closed.
    await page.keyboard.press("Escape");
    await expect(drawers).toHaveCount(1);
    await page.keyboard.press("Escape");
    await expect(modal).toHaveCount(0);
    await drawers.getByTestId("events-limit-pill-50").click();
    await expect.poll(() => [...pageSizes].sort()).toEqual(["100", "50", "50"]);
    expect(await shown()).toEqual(["closed"]);
    await expect(drawers.getByTestId("session-drawer-stop-agent")).toHaveCount(0);

    release();
    await expect.poll(shown).toEqual(["closed"]);
  });
});
