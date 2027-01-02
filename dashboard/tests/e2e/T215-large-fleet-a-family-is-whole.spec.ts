/**
 * T215 — A sub-agent seen longer ago than any other agent of a large
 * fleet is listed under its parent, and each leads to the other when a
 * search shows only one of them.
 *
 * Fixture: ``_large-fleet.ts``: the parent was seen a minute ago, its
 * sub-agent 400 days ago, with 250 agents between them.
 *
 * Theme-agnostic: test ids, data attributes and text only.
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

test("T215 — an old sub-agent stays with its parent", async ({ page, request }) => {
  await expectBeyondTheFleetEndpoint(request, fleet.subAgent);
  await page.goto("/agents");
  // Only this fleet, so that the parent is on the first page however many
  // agents other specs started since it was seen.
  await page.getByTestId(`agent-filter-user-${fleet.name}`).click();
  const lastSeen = page.getByTestId("agent-table-th-last_seen_at");
  await lastSeen.click();
  await expect(lastSeen).toHaveAttribute("data-sort-direction", "desc");

  const row = (name: string) =>
    page
      .locator('[data-testid^="agent-row-"][data-agent-id]')
      .filter({ has: page.getByText(name, { exact: true }) });
  const parent = row(fleet.parent);
  await expect(parent).toBeVisible();
  await expect(parent).toContainText("spawns 1");
  const below = parent.locator("xpath=following-sibling::tr[1]");
  await expect(below).toContainText(fleet.subAgent);
  await expect(below).toHaveAttribute("data-topology", "child");
  await expect(below).toContainText(`child of ${fleet.parent}`);

  // The parent alone still says what it spawned, and its drawer links it.
  const search = page.getByTestId("agents-search-input");
  await search.fill(fleet.parent);
  await expect(row(fleet.subAgent)).toHaveCount(0);
  await expect(parent).toContainText("spawns 1");
  await parent.getByText(fleet.parent, { exact: true }).click();
  const drawer = page.getByTestId("agent-drawer");
  await drawer.getByTestId("agent-drawer-linkage").getByText(fleet.subAgent).click();
  await expect(drawer.getByTestId("agent-drawer-name")).toHaveText(fleet.subAgent);

  // The sub-agent alone names its parent.
  await search.fill(fleet.subAgent);
  await expect(parent).toHaveCount(0);
  await expect(row(fleet.subAgent)).toContainText(`child of ${fleet.parent}`);
});
