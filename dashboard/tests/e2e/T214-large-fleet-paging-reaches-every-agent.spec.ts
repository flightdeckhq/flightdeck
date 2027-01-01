/**
 * T214 — On a fleet of more than 200 agents, paging through the Agents
 * table shows every agent once, down to the one seen longest ago, and
 * goes back the same way.
 *
 * Fixture: ``_large-fleet.ts``, filtered to its user, so that the agents
 * of other specs do not move between pages meanwhile.
 *
 * Theme-agnostic: test ids and text only.
 */
import { test, expect, type Page } from "@playwright/test";
import { type LargeFleet, removeLargeFleet, writeLargeFleet } from "./_large-fleet";

/** The table's page size. */
const PAGE_SIZE = 50;

let fleet: LargeFleet;
test.beforeAll(() => {
  fleet = writeLargeFleet();
});
test.afterAll(() => removeLargeFleet(fleet));

/** Turn the page and wait for the range the footer then shows. */
async function turnPage(page: Page, button: "prev" | "next"): Promise<string> {
  const counts = page.getByTestId("agent-table-pagination-counts");
  const before = (await counts.textContent())!;
  await page.getByTestId(`agent-table-page-${button}`).click();
  await expect(counts).not.toHaveText(before);
  return (await counts.textContent())!;
}

test("T214 — paging reaches every agent of a large fleet once", async ({ page }) => {
  await page.goto("/agents");
  await page.getByTestId(`agent-filter-user-${fleet.name}`).click();
  const counts = page.getByTestId("agent-table-pagination-counts");
  await expect(counts).toHaveText(`1-${PAGE_SIZE} of ${fleet.size}`);
  const lastSeen = page.getByTestId("agent-table-th-last_seen_at");
  await lastSeen.click();
  await expect(lastSeen).toHaveAttribute("data-sort-direction", "desc");
  // The parent was seen last, and its sub-agent, seen longest ago, is with
  // it on the first page.
  const names = page.locator('[data-testid^="agent-row-name-"]');
  await expect(names.nth(0)).toHaveText(fleet.parent);
  await expect(names.nth(1)).toHaveText(fleet.subAgent);

  const ranges = [(await counts.textContent())!];
  const seen = await names.allTextContents();
  const next = page.getByTestId("agent-table-page-next");
  while (await next.isEnabled()) {
    ranges.push(await turnPage(page, "next"));
    const rows = await names.allTextContents();
    expect(rows.length).toBeLessThanOrEqual(PAGE_SIZE);
    seen.push(...rows);
  }
  expect(ranges.at(-1)).toMatch(new RegExp(`-${fleet.size} of ${fleet.size}$`));
  expect(seen).toHaveLength(fleet.size);
  expect(new Set(seen).size).toBe(fleet.size);
  expect(seen.at(-1)).toBe(fleet.oldest);

  const prev = page.getByTestId("agent-table-page-prev");
  const back = [ranges.at(-1)!];
  while (await prev.isEnabled()) back.push(await turnPage(page, "prev"));
  expect(back.reverse()).toEqual(ranges);
});
