import { test, expect, type Page } from "@playwright/test";

/**
 * T104 — /agents runtime-context facets filter the agent table.
 *
 * The /agents sidebar has nine runtime-context facet groups: HOST,
 * USER, OS, ARCH, GIT BRANCH, GIT REPO, ORCHESTRATION, PYTHON,
 * PROCESS. Each chip click toggles a value in the parent's
 * `AgentFilterState`, and the page asks the API for the agents that
 * match (`GET /v1/agents/families`).
 *
 * This spec exercises two of the facets end-to-end:
 *   - Click an OS chip → the table lists exactly the agents the chip
 *     counts.
 *   - Click an OS chip then a GIT BRANCH chip → the table lists no
 *     more agents than either chip counts. Confirms AND
 *     composition across runtime-context dimensions.
 *
 * Both compare the number of agents that match, not the rows on the
 * page: the table shows at most 50 rows and never splits a family
 * across pages, so on a larger fleet a filter can leave the row count
 * as it was, or raise it.
 *
 * Theme-agnostic. The seeded sessions carry the values both tests
 * need: ``os=Linux`` on most agents, a git branch on some.
 */

/** The page at one moment: the table and the counts beside it, which one
 *  answer of the API brings together. */
interface PageReading {
  /** Agent rows on the page shown. */
  rows: number;
  /** Agents that match the filters, on every page: the pagination
   *  footer's total, or the rows when they fit one page and the table
   *  has no footer. */
  matching: number;
  /** Agents in all. */
  fleet: number;
  /** The number each given chip shows: how many agents of the whole fleet
   *  carry its value. */
  chips: number[];
}

/** Read the page in one evaluation, so that everything belongs to the
 *  same answer: agents that other specs start meanwhile are in all of its
 *  numbers or in none. Each row's cells and labels carry testids with the
 *  row's own prefix, some only once the agent's summary has loaded;
 *  ``data-agent-id`` is on the row alone. */
async function readPage(page: Page, chipIds: string[] = []): Promise<PageReading> {
  return page.evaluate((ids) => {
    const text = (testId: string) => document.querySelector(`[data-testid="${testId}"]`)?.textContent ?? "";
    const rows = document.querySelectorAll(
      '[data-testid="agent-table"] [data-testid^="agent-row-"][data-agent-id]',
    ).length;
    const footer = text("agent-table-pagination-counts");
    return {
      rows,
      // "1-50 of 133"; anything else reads NaN and fails the check.
      matching: footer ? Number(footer.split(" of ")[1]) : rows,
      // "133 agents" or "12 of 133 agents"; NaN while it loads.
      fleet: Number(/(\d+) agents?$/.exec(text("agents-count"))?.[1] ?? Number.NaN),
      chips: ids.map((id) => Number(document.querySelector(`[data-testid="${id}"] > span:last-child`)?.textContent)),
    };
  }, chipIds);
}

/** Open /agents and wait until it lists agents. */
async function openAgents(page: Page): Promise<void> {
  await page.setViewportSize({ width: 1700, height: 1000 });
  await page.goto("/agents");
  await expect.poll(async () => (await readPage(page)).rows, { timeout: 15_000 }).toBeGreaterThan(0);
}

test.describe("T104 — /agents runtime-context facets", () => {
  test("clicking an OS chip filters the agent table", async ({ page }) => {
    await openAgents(page);

    // ``button[...]`` leaves out the group container, whose testid
    // also starts with ``agent-filter-os-``. The sidebar sorts by
    // descending count, so the first chip is the most common OS.
    const chip = page.locator('button[data-testid^="agent-filter-os-"]').first();
    await expect(chip).toBeVisible();
    const id = (await chip.getAttribute("data-testid"))!;

    await chip.click();
    await expect(page.getByTestId(id)).toHaveAttribute("data-active", "true");
    await expect
      .poll(async () => {
        const { rows, matching, fleet, chips } = await readPage(page, [id]);
        return rows > 0 && matching === chips[0] && matching <= fleet;
      })
      .toBe(true);

    // Off again: the whole fleet is back.
    await page.getByTestId(id).click();
    await expect(page.getByTestId(id)).toHaveAttribute("data-active", "false");
    await expect
      .poll(async () => {
        const { matching, fleet } = await readPage(page);
        return matching === fleet;
      })
      .toBe(true);
  });

  test("filters compose AND across runtime-context dimensions", async ({ page }) => {
    await openAgents(page);

    const osChip = page.locator('button[data-testid^="agent-filter-os-"]').first();
    await expect(osChip).toBeVisible();
    const osId = (await osChip.getAttribute("data-testid"))!;

    // A group with no values is not rendered. If no agent on this
    // stack carries a git branch there is nothing to compose with:
    // skip rather than fail.
    const branchChip = page.locator('button[data-testid^="agent-filter-git_branch-"]').first();
    if ((await branchChip.count()) === 0) {
      test.skip(true, "no agent carries a git_branch on this stack");
      return;
    }
    const branchId = (await branchChip.getAttribute("data-testid"))!;

    await osChip.click();
    await expect(page.getByTestId(osId)).toHaveAttribute("data-active", "true");
    await expect
      .poll(async () => {
        const { matching, chips } = await readPage(page, [osId]);
        return matching === chips[0];
      })
      .toBe(true);

    await page.getByTestId(branchId).click();
    await expect(page.getByTestId(branchId)).toHaveAttribute("data-active", "true");
    await expect
      .poll(async () => {
        const { matching, chips } = await readPage(page, [osId, branchId]);
        return matching <= Math.min(...chips);
      })
      .toBe(true);
  });
});
