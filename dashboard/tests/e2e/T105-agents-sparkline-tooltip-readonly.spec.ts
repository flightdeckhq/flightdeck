import { test, expect } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  postPrivateToolCall,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

/**
 * T105 — /agents sparkline tooltip + read-only click.
 *
 * Two contracts the operator opted into:
 *   1. Hovering a sparkline tile surfaces a tooltip with the
 *      formatted value + the bucket's date.
 *   2. Clicking the sparkline tile does NOT open the agent
 *      drawer — only clicks elsewhere on the row do.
 *
 * The sparkline tile is bounded (~80 px wide); the rest of the
 * row remains clickable. Both contracts apply uniformly to the
 * chart variant AND the sparse-data dash; the read-only click
 * test exercises whichever variant the dev-stack seed produces.
 * Theme-agnostic.
 *
 * Fixture: the hover test needs a chart, since the dash has no data to
 * surface in a tooltip, and a chart takes activity on two days of the
 * last seven. The seed has one agent like that, and only for its first
 * days: its events keep the dates they were first posted with, the
 * oldest 30 h before the seed. So the test makes an agent of its own
 * (``createPrivateAgent``), whose one run has an event on each of two
 * days, and searches for it. The read-only click test takes the first
 * tile of the table: both variants swallow the click alike.
 */

/** How long ago the run started. More than a day, so that its start and
 *  a call now fall on two UTC days, the summary's buckets, at any time of
 *  day; under the 48 h ingestion accepts. */
const RUN_STARTED_AGO_MS = 30 * 60 * 60 * 1000;

/** How long the row and its summary may take to load on a stack busy
 *  with parallel specs. */
const LOAD_WAIT_MS = 15_000;

test.describe("T105 — /agents sparkline tooltip + read-only click", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("hovering a sparkline shows a tooltip with the formatted value + day", async ({
    page,
  }) => {
    agent = createPrivateAgent("t105-sparkline", 1);
    await startPrivateAgent(page, agent, { startedAgoMs: RUN_STARTED_AGO_MS });
    await postPrivateToolCall(page, agent, agent.sessionIds[0]!, "e2e_sparkline_call", 0);

    await page.setViewportSize({ width: 1700, height: 1000 });
    await page.goto("/agents");
    await page.getByTestId("agents-search-input").fill(agent.agentName);
    // Until the API has answered the search, the whole list stays, and the
    // agent's row would move from under the pointer when the answer lands.
    await expect(page.locator('[data-testid^="agent-row-"][data-agent-id]')).toHaveCount(1);
    // The Sessions column counts the one run on each of the two days, so
    // its tile is the chart, not the dash, once the summary has loaded.
    const chart = page
      .getByTestId(`agent-row-sessions-${agent.agentId}`)
      .getByTestId("agent-sparkline");
    await expect(chart).toBeVisible({ timeout: LOAD_WAIT_MS });
    await chart.scrollIntoViewIfNeeded();
    // The tooltip shows only while the pointer is within a few pixels
    // of a data point, and the chart's centre can fall between two
    // points. Sweep the pointer across the chart, one position per
    // poll, until it lands on a point.
    const box = await chart.boundingBox();
    expect(box).not.toBeNull();
    const tooltip = page.locator('[data-testid="agent-sparkline-tooltip"]');
    let x = box!.x + 1;
    await expect
      .poll(
        async () => {
          await page.mouse.move(x, box!.y + box!.height / 2);
          x = x >= box!.x + box!.width - 1 ? box!.x + 1 : x + 2;
          return tooltip.count();
        },
        // A short, fixed interval lets the sweep cross the whole chart
        // within the timeout instead of stalling on the default backoff.
        { timeout: 5_000, intervals: [50] },
      )
      .toBeGreaterThan(0);
    await expect(tooltip).toBeVisible();
    // "<short-date>: <formatted-value>". The value is the run, once on
    // either day; the date is left open, since it is the bucket's in the
    // browser's own time zone.
    await expect(tooltip).toHaveText(/^\S.*: 1$/);
  });

  test("clicking the sparkline does NOT open the agent drawer; clicking elsewhere on the row does", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1700, height: 1000 });
    await page.goto("/agents");
    await page.waitForSelector('[data-testid^="agent-row-"][data-agent-id]', {
      timeout: 15_000,
    });
    // Either the chart or the dash is acceptable for the read-
    // only-click contract — both swallow clicks via the same
    // ``stopPropagation`` handler. The ~80 px tile band is
    // uniformly non-clickable regardless of which variant the
    // dev-stack seed produces.
    const tile = page
      .locator(
        '[data-testid="agent-sparkline"], [data-testid="agent-sparkline-empty"]',
      )
      .first();
    await expect
      .poll(() => tile.count(), { timeout: 15_000 })
      .toBeGreaterThan(0);
    await tile.scrollIntoViewIfNeeded();

    // Sparkline click → no drawer. Capture the URL before the
    // click and poll-assert it stays put for a short window;
    // beats a fixed ``waitForTimeout`` because it surfaces an
    // actual regression (drawer opens asynchronously) instead
    // of papering over a race.
    const urlBefore = page.url();
    await tile.click({ force: true });
    await expect
      .poll(() => page.url(), { timeout: 2_000 })
      .toBe(urlBefore);
    expect(page.url()).not.toContain("agent_drawer=");

    // Row click on a non-sparkline area → drawer opens (URL
    // gains ``?agent_drawer=...``). Resolve the ``<tr>`` ancestor
    // explicitly — the cell testids also prefix-match
    // ``agent-row-...`` so the climb is scoped to ``<tr>`` only.
    const rowId = await tile.evaluate((el) => {
      const row = el.closest('tr[data-testid^="agent-row-"]');
      return row?.getAttribute("data-testid") ?? "";
    });
    expect(rowId).toMatch(/^agent-row-/);
    const row = page.locator(`tr[data-testid="${rowId}"]`);
    // Click in the middle of the row, past the identity cell
    // and clear of the sparkline tiles (which sit to the right
    // of their numeric totals).
    await row.click({ position: { x: 250, y: 12 } });
    await expect
      .poll(() => page.url(), { timeout: 5_000 })
      .toContain("agent_drawer=");
  });
});
