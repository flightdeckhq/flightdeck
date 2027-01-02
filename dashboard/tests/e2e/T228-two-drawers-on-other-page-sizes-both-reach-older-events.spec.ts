/**
 * T228 — With one run open in two drawers (Fleet's own and the per-agent
 * modal's), on pages of 100 and 50 events, "Show older events" is right in
 * both: there while the run has events that neither lists, gone once both
 * list its first.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with two
 * live runs, so its Fleet row has the runs chip, and 130 tool calls on the
 * first, dated twenty minutes back: more than the larger page, few enough
 * that one press from it lists them all, and outside the minute of events
 * Fleet loads itself. The modal reads each of its runs whole; the first test
 * holds that read, as a long run's takes a while.
 *
 * Theme-agnostic: test ids only, so it runs under both the neon-dark and
 * clean-light theme projects.
 */
import { test, expect, type Page } from "@playwright/test";
import {
  bringSwimlaneRowIntoView,
  createPrivateAgent,
  endPrivateAgent,
  postPrivateToolCalls,
  runDrawerOf,
  startPrivateAgent,
  waitForFleetReady,
  type PrivateAgent,
} from "./_fixtures";

const CALLS = 130;
const CALLS_AGO_MS = 20 * 60_000;
/** The run's events: its start and its calls. */
const EVENTS = CALLS + 1;
/** The larger page, which Fleet's drawer is on. */
const PAGE = 100;

test.describe("T228 — two drawers on one run, on other page sizes", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: "ignoreErrors" });
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  /** The run in Fleet's drawer, on 100 events, and in the modal's, put on
   *  50; each drawer's list of events. */
  async function openOnOtherPageSizes(page: Page, run: string, agentName: string) {
    await page.goto("/");
    await waitForFleetReady(page);
    const row = await bringSwimlaneRowIntoView(page, agentName);
    const start = `button[data-bracket-kind="start"][data-session-id="${run}"]`;
    await row.locator(start).first().click();
    const drawers = runDrawerOf(page, run);
    await expect(drawers.getByTestId("show-older-events")).toHaveCount(1);

    await row.getByTestId("swimlane-runs-chip").click();
    const modal = page.getByTestId("per-agent-swimlane-modal");
    await modal.locator(start).first().click();
    const inModal = modal.getByTestId("session-event-feed");
    const inFleet = page
      .getByTestId("session-event-feed")
      .and(page.locator(':not([data-testid="per-agent-swimlane-modal"] *)'));
    await expect(inModal).toHaveCount(1);
    await expect(inFleet).toHaveCount(1);
    // A drawer names the run's state once its opening read has arrived.
    await expect(drawers.getByTestId("session-drawer-state")).toHaveCount(2);

    // The page of 50 is read, and Fleet's drawer reads its own again on the
    // next tick of the page's clock.
    const pages: string[] = [];
    page.on("response", (response) => {
      const url = new URL(response.url());
      const size = url.searchParams.get("events_limit");
      if (size && url.pathname.endsWith(`/v1/sessions/${run}`)) pages.push(size);
    });
    await inModal.getByTestId("events-limit-pill-50").click();
    await expect.poll(() => [...pages].sort()).toEqual(["100", "50"]);
    await expect(inFleet.getByTestId("events-limit-pill-100")).toHaveAttribute("aria-pressed", "true");
    return { inFleet, inModal };
  }

  async function runWithCalls(page: Page): Promise<[string, string]> {
    agent = createPrivateAgent("t228-page-sizes", 2);
    const run = agent.sessionIds[0]!;
    await startPrivateAgent(page, agent);
    await postPrivateToolCalls(page, agent, run, CALLS, CALLS_AGO_MS);
    return [run, agent.agentName];
  }

  test("both offer the older events, and one press in either lists them in both", async ({ page }) => {
    const [run, agentName] = await runWithCalls(page);
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route(new RegExp(`/v1/sessions/${run}$`), async (route) => {
      await held;
      await route.continue();
    });
    const { inFleet, inModal } = await openOnOtherPageSizes(page, run, agentName);
    for (const feed of [inFleet, inModal]) {
      await expect(feed.getByTestId("event-row-detail")).toHaveCount(PAGE);
      await expect(feed.getByTestId("show-older-events")).toHaveCount(1);
    }

    await inModal.getByTestId("show-older-events").click();
    for (const feed of [inFleet, inModal]) {
      await expect(feed.getByTestId("event-row-detail")).toHaveCount(EVENTS);
      await expect(feed.getByTestId("show-older-events")).toHaveCount(0);
    }
    release();
  });

  test("neither offers older events of a run that both list whole", async ({ page }) => {
    const [run, agentName] = await runWithCalls(page);
    const { inFleet, inModal } = await openOnOtherPageSizes(page, run, agentName);
    for (const feed of [inFleet, inModal]) {
      await expect(feed.getByTestId("event-row-detail")).toHaveCount(EVENTS);
      await expect(feed.getByTestId("show-older-events")).toHaveCount(0);
    }
  });
});
