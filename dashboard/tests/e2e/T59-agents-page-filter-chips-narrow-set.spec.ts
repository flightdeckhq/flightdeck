/**
 * T59 — /agents page filter chips narrow the visible set.
 *
 * Toggling a chip removes the rows whose state or framework doesn't
 * match and keeps the ones that do. Each test first searches for a few
 * seeded agents, some that match its chip and some that don't, and then
 * reads those rows. The whole list would not do: a page of the table
 * holds at most 50 rows, so on a fleet where more agents than that match
 * the chip, the page is as full after the toggle as before it.
 */
import { test, expect, type Locator, type Page } from "@playwright/test";
import { CODING_AGENT, LANE_FIXTURES } from "./_fixtures";

/** Every agent row on the page. */
function agentRows(page: Page): Locator {
  return page.locator('[data-testid^="agent-row-"][data-agent-id]');
}

/** The row of the agent named exactly ``name``. */
function agentRow(page: Page, name: string): Locator {
  return agentRows(page).filter({ has: page.getByText(name, { exact: true }) });
}

/**
 * Toggle ``chip`` on the agents ``search`` finds, and check that the rows
 * of ``matching`` stay, those of ``others`` go, and fewer rows are left.
 */
async function expectChipNarrows(
  page: Page,
  chip: Locator,
  { search, matching, others }: { search: string; matching: string; others: string[] },
): Promise<void> {
  await page.getByTestId("agents-search-input").fill(search);
  // Until the API has answered the search, the whole list stays, and may
  // hold these agents too: the count would be that of other rows.
  await expect(page.getByTestId("agents-count")).toHaveText(/^\d+ of \d+ agents$/);
  for (const name of [matching, ...others]) {
    await expect(agentRow(page, name)).toBeVisible();
  }
  const beforeCount = await agentRows(page).count();

  await chip.click();

  for (const name of others) {
    await expect(agentRow(page, name)).toHaveCount(0);
  }
  await expect(agentRow(page, matching)).toBeVisible();
  expect(await agentRows(page).count()).toBeLessThan(beforeCount);
}

test.describe("T59 — filter chips narrow the rendered set", () => {
  test("toggling state=active reduces the visible row count", async ({
    page,
  }) => {
    await page.goto("/agents");
    await expect(page.locator('[data-testid="agent-table"]')).toBeVisible();

    // The seed's run-lane agents: some hold an open run, some only
    // closed ones.
    await expectChipNarrows(page, page.locator('[data-testid="agent-filter-state-active"]'), {
      search: "e2e-test-run-",
      matching: LANE_FIXTURES.quiet.name,
      others: [LANE_FIXTURES.long.name, LANE_FIXTURES.short.name],
    });
  });

  test("active chip reflects its toggle via data-active", async ({ page }) => {
    await page.goto("/agents");
    const chip = page.locator('[data-testid="agent-filter-state-closed"]');
    await chip.click();
    await expect(chip).toHaveAttribute("data-active", "true");
    await chip.click();
    await expect(chip).toHaveAttribute("data-active", "false");
  });

  test("toggling a framework chip reduces the visible row count", async ({
    page,
  }) => {
    await page.goto("/agents");
    await expect(page.locator('[data-testid="agent-table"]')).toBeVisible();

    // The framework chip group renders only once at least one
    // agent carries a recent-session framework attribution. The
    // canonical seed runs agents on langchain / crewai / langgraph,
    // so the group — and a langchain chip — are present.
    await expect(
      page.locator('[data-testid="agent-filter-framework-group"]'),
    ).toBeVisible();
    const langchainChip = page.locator(
      '[data-testid="agent-filter-framework-langchain"]',
    );
    await expect(langchainChip).toBeVisible();

    // One langchain agent, one on Claude Code and one on crewai, whose
    // names start alike.
    await expectChipNarrows(page, langchainChip, {
      search: "e2e-test-c",
      matching: "e2e-test-concurrent-runs",
      others: [CODING_AGENT.name, "e2e-test-crewai-parent"],
    });
  });
});
