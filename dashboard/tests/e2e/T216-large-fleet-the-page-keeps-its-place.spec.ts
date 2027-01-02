/**
 * T216 — An agent that starts while the user is further down a large
 * fleet does not move what they are looking at: the rows, their order and
 * the scroll position stay, the number of agents goes up, and the page
 * offers to update the list.
 *
 * Fixture: ``_large-fleet.ts``, which the page is searched for, and an
 * agent of this spec's own that the search finds too and whose name sorts
 * before every other, so that the server's pages all move by one.
 *
 * The E2E projects switch the live stream off for every spec (the
 * keep-alive flag in playwright.config.ts); this one removes the flag.
 *
 * Theme-agnostic: test ids only.
 */
import { test, expect } from "@playwright/test";
import { DISABLE_KEEPALIVE_WS_STORAGE_KEY } from "../../src/lib/constants";
import { createPrivateAgent, endPrivateAgent, startPrivateAgent, type PrivateAgent } from "./_fixtures";
import { type LargeFleet, removeLargeFleet, writeLargeFleet } from "./_large-fleet";

/** How long the page may take to hear of the agent and ask again. */
const LIVE_WAIT_MS = 15_000;

let fleet: LargeFleet;
test.beforeAll(() => {
  fleet = writeLargeFleet();
});
test.afterAll(() => removeLargeFleet(fleet));

let agent: PrivateAgent | undefined;
test.afterEach(async ({ page }) => {
  if (agent) await endPrivateAgent(page, agent);
  agent = undefined;
});

test("T216 — a new agent does not move the page the user is on", async ({ page }) => {
  await page.addInitScript((key) => window.localStorage.removeItem(key), DISABLE_KEEPALIVE_WS_STORAGE_KEY);
  await page.goto("/agents");
  await page.getByTestId("agents-search-input").fill(fleet.name);
  const header = page.getByTestId("agent-table-th-agent_name");
  await header.click();
  await expect(header).toHaveAttribute("data-sort-direction", "asc");
  const count = page.getByTestId("agents-count");
  await expect(count).toHaveText(new RegExp(`^${fleet.size} of \\d+ agents$`));
  const range = page.getByTestId("agent-table-pagination-counts");
  await page.getByTestId("agent-table-page-next").click();
  await expect(range).toHaveText(/^(5\d|4\d)-/);

  const names = page.locator('[data-testid^="agent-row-name-"]');
  const before = await names.allTextContents();
  await names.nth(20).scrollIntoViewIfNeeded();
  const top = (await names.nth(20).boundingBox())!.y;
  const update = page.getByTestId("agents-list-update");
  await expect(update).toHaveCount(0);

  const own = createPrivateAgent("t216", 1);
  agent = { ...own, agentName: `e2e-aaa-${fleet.name}` };
  await startPrivateAgent(page, agent);
  await expect(count).toHaveText(new RegExp(`^${fleet.size + 1} of `), { timeout: LIVE_WAIT_MS });
  await expect(update).toBeVisible();
  expect(await names.allTextContents()).toEqual(before);
  expect((await names.nth(20).boundingBox())!.y).toBe(top);

  // Updated, it is still the page the user was on, moved by the new agent.
  await update.click();
  await expect(update).toHaveCount(0);
  await expect(names.nth(1)).toHaveText(before[0]!);
  await expect(range).toHaveText(new RegExp(` of ${fleet.size + 1}$`));

  // It is on the first page.
  await page.getByTestId("agent-table-page-prev").click();
  await expect(names.filter({ hasText: agent.agentName })).toHaveCount(1);
});
