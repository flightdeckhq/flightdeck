/**
 * T213 — On a fleet of more than 200 agents, the Agents page finds an
 * agent that was seen long ago: by its name, by a filter, and by a link
 * to its drawer.
 *
 * The page used to load the 200 agents seen most recently and search and
 * filter those. Fixture: ``_large-fleet.ts``.
 *
 * Theme-agnostic: test ids and text only.
 */
import { test, expect } from "@playwright/test";
import {
  expectBeyondTheFleetEndpoint,
  type LargeFleet,
  removeLargeFleet,
  writeLargeFleet,
} from "./_large-fleet";

let fleet: LargeFleet;
test.beforeAll(() => {
  fleet = writeLargeFleet();
});
test.afterAll(() => removeLargeFleet(fleet));

test("T213 — an agent seen long ago is found on a large fleet", async ({ page, request }) => {
  await expectBeyondTheFleetEndpoint(request, fleet.oldest);
  await page.goto("/agents");
  const rows = page.locator('[data-testid^="agent-row-"][data-agent-id]');
  const count = page.getByTestId("agents-count");
  const search = page.getByTestId("agents-search-input");
  const drawer = page.getByTestId("agent-drawer");

  await test.step("by its name", async () => {
    await expect(count).toHaveText(/^\d+ agents$/);
    expect(Number.parseInt((await count.textContent())!, 10)).toBeGreaterThanOrEqual(fleet.size);
    await search.fill(fleet.oldest.toUpperCase());
    await expect(rows).toHaveCount(1);
    await expect(rows).toContainText(fleet.oldest);
    await expect(count).toHaveText(/^1 of \d+ agents$/);
  });

  await test.step("its status chip opens its swimlane, its row its drawer", async () => {
    await rows.getByRole("button", { name: /Open swimlane/ }).click();
    const modal = page.getByTestId("per-agent-swimlane-modal");
    await expect(modal).toContainText(fleet.oldest);
    await page.keyboard.press("Escape");
    await expect(modal).toHaveCount(0);
    await rows.getByText(fleet.oldest).click();
    await expect(drawer).toContainText(fleet.oldest);
  });

  await test.step("the drawer stays open on it when the list shows others", async () => {
    await search.fill(fleet.parent);
    await expect(rows).toContainText([fleet.parent]);
    await expect(drawer).toContainText(fleet.oldest);
  });

  await test.step("its address opens the drawer, though the page does not list it", async () => {
    await page.reload();
    await expect(count).toHaveText(/^\d+ agents$/);
    await expect(rows.filter({ hasText: fleet.oldest })).toHaveCount(0);
    await expect(drawer).toContainText(fleet.oldest);
    await drawer.getByTestId("agent-drawer-close").click();
    await expect(drawer).toHaveCount(0);
  });

  await test.step("by a filter, which lists as many agents as it counts", async () => {
    const chip = page.getByTestId(`agent-filter-user-${fleet.name}`);
    await expect(chip).toContainText(String(fleet.size));
    await chip.click();
    await expect(count).toHaveText(new RegExp(`^${fleet.size} of \\d+ agents$`));
    await expect(page.getByTestId("agent-table-pagination-counts")).toHaveText(`1-50 of ${fleet.size}`);

    // By name from the end, it follows the family, whose names come last.
    const name = page.getByTestId("agent-table-th-agent_name");
    await name.click();
    await expect(name).toHaveAttribute("data-sort-direction", "asc");
    await name.click();
    await expect(page.locator('[data-testid^="agent-row-name-"]').nth(2)).toHaveText(fleet.oldest);
  });
});
