/**
 * T219 — The Events table's columns have the room their text needs: a
 * signal's line can be read whole, and the table is no wider than the
 * window gives it.
 *
 * - The line, on a 1440 px window and on a 1280 px one, in a list of the
 *   seed's signals around it, and in the run drawer's Timeline. It is the
 *   seed's longest, an auto-mode denial, longer than the drawer's row. In
 *   the unfiltered list at 1280 px a signal's line can still be cut after
 *   its four lines: long agent and model names leave the Detail column
 *   65 px there.
 * - The table, in the unfiltered list on a 1280 px window: its last
 *   column, the status, is on the page. What that list holds depends on
 *   what other specs have just posted, and a longer model name than the
 *   ones here needs more than the window's width, so the test answers the
 *   list's request with four of the seed's rows: the longest agent, a
 *   long model, a wide event type and a failed call.
 *
 * Theme-agnostic: text and geometry only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect, type Locator, type Page } from "@playwright/test";
import { CODING_AGENT, agentIdByName, fixtureSessionId, runDrawerOf } from "./_fixtures";
import { API_URL } from "./_stack";

const WIDTHS = [1440, 1280];
const HEIGHT = 900;
const RUN = fixtureSessionId(CODING_AGENT.name, "recent-closed");
const LINE = "permission denied · Bash · [Irreversible Local Destruction]";
const SINCE = "2020-01-01T00:00:00Z";

interface SeededEvent {
  id: string;
  flavor: string;
  event_type: string;
  model: string | null;
  occurred_at: string;
  payload?: { signal?: string } | null;
}

async function eventsOf(page: Page, path: string): Promise<SeededEvent[]> {
  const resp = await page.request.get(`${API_URL}${path}`, { headers: { Authorization: "Bearer tok_dev" } });
  expect(resp.ok(), `${path}: ${resp.status()}`).toBe(true);
  return ((await resp.json()) as { events: SeededEvent[] }).events;
}

/** The element shows all of its text: nothing is left of it behind an
 *  ellipsis or below a clamped line. */
async function expectWhole(line: Locator): Promise<void> {
  await expect(line).toBeVisible();
  await expect
    .poll(() => line.evaluate((el) => [el.scrollWidth - el.clientWidth, el.scrollHeight - el.clientHeight]))
    .toEqual([0, 0]);
}

test.describe("T219 — the Events table's columns", () => {
  test("show a signal's line whole, as the run drawer does", async ({ page }) => {
    const denied = (await eventsOf(page, `/v1/sessions/${RUN}`)).find((e) => e.payload?.signal === "permission_denied");
    expect(denied, "the seed's permission_denied signal must exist").toBeDefined();
    const at = Date.parse(denied!.occurred_at);
    const params = new URLSearchParams({
      agent_id: await agentIdByName(page, CODING_AGENT.name),
      event_type: "session_signal",
      from: new Date(at - 60_000).toISOString(),
      to: new Date(at + 60_000).toISOString(),
    });

    await page.goto(`/events?${params.toString()}`);
    const row = page.locator(`[data-testid="events-row"][data-event-id="${denied!.id}"]`);
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: HEIGHT });
      await expectWhole(row.getByText(LINE, { exact: true }));
    }

    await row.getByTestId("events-row-run-badge").click();
    const drawer = runDrawerOf(page, RUN);
    await expectWhole(
      drawer.locator(`[data-event-id="${denied!.id}"]`).getByTestId("event-row-detail").getByText(LINE, { exact: true }),
    );
  });

  test("fit a 1280 px window in the unfiltered list, its status column whole", async ({ page }) => {
    const graph = await eventsOf(page, `/v1/events?framework=langgraph&from=${SINCE}&limit=100`);
    const prompts = await eventsOf(page, `/v1/events?event_type=mcp_prompt_list&from=${SINCE}&limit=1`);
    const errors = await eventsOf(page, `/v1/events?error_type=rate_limit&from=${SINCE}&limit=1`);
    const rows = [
      graph.find((e) => e.flavor === "e2e-langgraph-research"),
      graph.find((e) => e.model === "text-embedding-3-small"),
      prompts[0],
      errors[0],
    ];
    expect(rows.every(Boolean), "the seed's rows must exist").toBe(true);
    await page.route("**/v1/events?*", async (route) => {
      const url = new URL(route.request().url());
      if (url.searchParams.has("facets")) return route.fallback();
      await route.fulfill({
        json: { events: rows, total: rows.length, limit: 50, offset: 0, has_more: false },
      });
    });

    await page.setViewportSize({ width: 1280, height: HEIGHT });
    await page.goto(`/events?from=${SINCE}`);
    await expect(page.getByTestId("events-row")).toHaveCount(rows.length);
    const table = page.getByTestId("events-table");
    await expect.poll(() => table.evaluate((el) => el.scrollWidth - el.parentElement!.clientWidth)).toBeLessThanOrEqual(0);
    await expect(page.getByTestId("events-row-status")).toBeInViewport({ ratio: 1 });
  });
});
