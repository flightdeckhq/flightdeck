/**
 * T197 — An event stored while the Fleet page opens shows up once the
 * live stream connects.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``), one
 * run with one tool call stored before the page loads.
 *
 * The page loads the selected window's events, and its live stream opens
 * a moment later. An event stored in between is in neither: too late for
 * the window, too early for the stream. The page therefore loads the
 * window once more when the stream first opens, and only the window: the
 * roster, the run list and the custom directives are asked for once.
 *
 * The E2E projects switch the live stream off for every spec (the
 * keep-alive flag in playwright.config.ts). This spec removes the flag
 * before the app loads, and holds the page's socket unopened until the
 * second call is stored. The socket is then opened by Playwright and
 * never connected to the server, so no broadcast can bring the call in,
 * and other specs' events can neither change the request counts nor
 * re-sort the rows.
 *
 * Theme-agnostic: test ids and data attributes only, so it runs under
 * both the neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import { DISABLE_KEEPALIVE_WS_STORAGE_KEY } from "../../src/lib/constants";
import {
  bringSwimlaneRowIntoView,
  createPrivateAgent,
  endPrivateAgent,
  postPrivateToolCall,
  startPrivateAgent,
  waitForFleetReady,
  type PrivateAgent,
} from "./_fixtures";

/** How long the page may take to draw a circle it has to fetch first:
 *  one window load on a stack busy with parallel specs. */
const CIRCLE_WAIT_MS = 15_000;

/** The page's API requests this spec counts. */
interface LoadCounts {
  /** Window loads: a load's first page carries no cursor. */
  windows: number;
  fleet: number;
  runList: number;
  directives: number;
}

test.describe("T197 — the first stream open loads the window again", () => {
  let agent: PrivateAgent | null = null;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = null;
  });

  test("a call stored between the page load and the stream's open gets its circle without a reload", async ({
    page,
  }) => {
    agent = createPrivateAgent("t197-first-open", 1);
    const run = agent.sessionIds[0]!;
    await startPrivateAgent(page, agent);
    const before = await postPrivateToolCall(page, agent, run, "StoredBeforeTheLoad", 0);

    await page.addInitScript((key) => {
      window.localStorage.removeItem(key);
    }, DISABLE_KEEPALIVE_WS_STORAGE_KEY);
    let openStream: () => void = () => {};
    const gate = new Promise<void>((resolve) => (openStream = resolve));
    let sockets = 0;
    await page.routeWebSocket(/\/api\/v1\/stream/, async () => {
      sockets += 1;
      await gate;
    });

    const counts: LoadCounts = { windows: 0, fleet: 0, runList: 0, directives: 0 };
    let documents = 0;
    page.on("request", (request) => {
      if (request.isNavigationRequest()) documents += 1;
      const url = new URL(request.url());
      if (url.pathname === "/api/v1/events" && !url.searchParams.has("before")) counts.windows += 1;
      if (url.pathname === "/api/v1/fleet") counts.fleet += 1;
      if (url.pathname === "/api/v1/sessions") counts.runList += 1;
      if (url.pathname === "/api/v1/directives/custom") counts.directives += 1;
    });

    await page.goto("/");
    await waitForFleetReady(page);
    const row = await bringSwimlaneRowIntoView(page, agent.agentName);
    await expect(row.locator(`[data-event-id="${before}"]`)).toHaveCount(1, { timeout: CIRCLE_WAIT_MS });
    // The stream is on and still unopened, and the page has loaded once.
    expect(sockets).toBe(1);
    expect(counts).toEqual({ windows: 1, fleet: 1, runList: 1, directives: 1 });

    const between = await postPrivateToolCall(page, agent, run, "StoredBeforeTheOpen", 0);
    await expect(row.locator(`[data-event-id="${between}"]`)).toHaveCount(0);

    openStream();
    await expect(row.locator(`[data-event-id="${between}"]`)).toHaveCount(1, { timeout: CIRCLE_WAIT_MS });
    expect(counts).toEqual({ windows: 2, fleet: 1, runList: 1, directives: 1 });
    expect(documents).toBe(1);
  });
});
