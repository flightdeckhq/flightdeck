import { test, expect, type Locator, type Page } from "@playwright/test";

/**
 * T104 — /agents runtime-context facets filter the agent table.
 *
 * The /agents sidebar has nine runtime-context facet groups: HOST,
 * USER, OS, ARCH, GIT BRANCH, GIT REPO, ORCHESTRATION, PYTHON,
 * PROCESS. Each chip click toggles a value in the parent's
 * `AgentFilterState`; the page re-runs `filterAgents()` over the
 * loaded roster (all filtering is client-side over the
 * `useFleetStore().agents` slice — no API roundtrip).
 *
 * This spec exercises two of the facets end-to-end:
 *   - Click an OS chip → the table lists exactly the agents the chip
 *     counts.
 *   - Click an OS chip then a GIT BRANCH chip → the table lists no
 *     more agents than either chip counts. Confirms client-side AND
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

/** The agent table at one moment. */
interface TableReading {
  /** Agent rows on the page shown. */
  rows: number;
  /** Agents that match the filters, on every page: the pagination
   *  footer's total, or the rows when they fit one page and the table
   *  has no footer. */
  matching: number;
}

/** Read the agent table in one evaluation, so the rows and the footer
 *  belong to the same render. Each row's cells and labels carry
 *  testids with the row's own prefix, some only once the agent's
 *  summary has loaded; ``data-agent-id`` is on the row alone. */
async function readAgentTable(page: Page): Promise<TableReading> {
  return page.evaluate(() => {
    const rows = document.querySelectorAll(
      '[data-testid="agent-table"] [data-testid^="agent-row-"][data-agent-id]',
    ).length;
    const footer = document.querySelector('[data-testid="agent-table-pagination-counts"]');
    if (!footer) return { rows, matching: rows };
    // "1-50 of 133"; anything else reads NaN and fails the check.
    return { rows, matching: Number(footer.textContent?.split(" of ")[1]) };
  });
}

/** The number a facet chip shows: how many agents of the whole roster
 *  carry its value. */
async function chipCount(chip: Locator): Promise<number> {
  return Number(await chip.locator(":scope > span").last().textContent());
}

/** Open /agents and wait until the roster has loaded. The suite turns
 *  the live stream off, so the store sets the roster once and the table
 *  and the chips stand still from then on, which the exact comparisons
 *  below depend on. */
async function openAgents(page: Page): Promise<TableReading> {
  await page.setViewportSize({ width: 1700, height: 1000 });
  await page.goto("/agents");
  await expect(page.locator('[data-testid="agents-facet-sidebar"]')).toBeVisible({
    timeout: 15_000,
  });
  await expect
    .poll(async () => (await readAgentTable(page)).rows, { timeout: 15_000 })
    .toBeGreaterThan(0);
  return readAgentTable(page);
}

test.describe("T104 — /agents runtime-context facets", () => {
  test("clicking an OS chip filters the agent table", async ({ page }) => {
    const unfiltered = await openAgents(page);

    // ``button[...]`` leaves out the group container, whose testid
    // also starts with ``agent-filter-os-``. The sidebar sorts by
    // descending count, so the first chip is the most common OS.
    const chip = page.locator('button[data-testid^="agent-filter-os-"]').first();
    await expect(chip).toBeVisible();
    const expected = await chipCount(chip);
    expect(expected).toBeGreaterThan(0);
    expect(expected).toBeLessThanOrEqual(unfiltered.matching);

    await chip.click();
    await expect(chip).toHaveAttribute("data-active", "true");
    await expect.poll(async () => (await readAgentTable(page)).matching).toBe(expected);
    expect((await readAgentTable(page)).rows).toBeGreaterThan(0);

    // Off again: the whole roster is back.
    await chip.click();
    await expect(chip).toHaveAttribute("data-active", "false");
    await expect
      .poll(async () => (await readAgentTable(page)).matching)
      .toBe(unfiltered.matching);
  });

  test("filters compose AND across runtime-context dimensions", async ({ page }) => {
    await openAgents(page);

    const osChip = page.locator('button[data-testid^="agent-filter-os-"]').first();
    await expect(osChip).toBeVisible();
    const osCount = await chipCount(osChip);

    // A group with no values is not rendered. If no agent on this
    // stack carries a git branch there is nothing to compose with:
    // skip rather than fail.
    const branchChip = page.locator('button[data-testid^="agent-filter-git_branch-"]').first();
    if ((await branchChip.count()) === 0) {
      test.skip(true, "no agent carries a git_branch on this stack");
      return;
    }
    const branchCount = await chipCount(branchChip);

    await osChip.click();
    await expect(osChip).toHaveAttribute("data-active", "true");
    await expect.poll(async () => (await readAgentTable(page)).matching).toBe(osCount);

    await branchChip.click();
    await expect(branchChip).toHaveAttribute("data-active", "true");
    await expect
      .poll(async () => (await readAgentTable(page)).matching)
      .toBeLessThanOrEqual(Math.min(osCount, branchCount));
  });
});
