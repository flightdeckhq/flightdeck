/**
 * T217 — When the agents listed fit one page, an agent that starts while
 * the page is open joins them by itself: a sub-agent under its parent,
 * another agent at its sorted place. A row whose agent ends changes where
 * it stands.
 *
 * Fixture: agents of this spec run's own (``createPrivateAgent``), which
 * the page is searched for, so that no other spec's agents are listed.
 *
 * The E2E projects switch the live stream off for every spec (the
 * keep-alive flag in playwright.config.ts); this one removes the flag.
 *
 * Theme-agnostic: test ids and data attributes only.
 */
import { test, expect } from "@playwright/test";
import { DISABLE_KEEPALIVE_WS_STORAGE_KEY } from "../../src/lib/constants";
import {
  createPrivateAgent,
  createPrivateSubAgent,
  endPrivateAgent,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

/** How long the page may take to hear of an agent and ask again: two
 *  requests in a row are some seconds apart. */
const LIVE_WAIT_MS = 15_000;

const started: PrivateAgent[] = [];
test.afterEach(async ({ page }) => {
  for (const agent of started.splice(0).reverse()) await endPrivateAgent(page, agent);
});

test("T217 — agents join the list as they start", async ({ page }) => {
  await page.addInitScript((key) => window.localStorage.removeItem(key), DISABLE_KEEPALIVE_WS_STORAGE_KEY);
  const parent = createPrivateAgent("t217", 1);
  started.push(parent);
  await startPrivateAgent(page, parent);

  await page.goto("/agents");
  await page.getByTestId("agents-search-input").fill(parent.agentName);
  const names = page.locator('[data-testid^="agent-row-name-"]');
  await expect(names).toHaveText([parent.agentName]);

  // Sorted by name; each new agent takes its place.
  const header = page.getByTestId("agent-table-th-agent_name");
  await header.click();
  await expect(header).toHaveAttribute("data-sort-direction", "asc");
  const other = { ...createPrivateAgent("t217", 1), agentName: `${parent.agentName}-other` };
  started.push(other);
  await startPrivateAgent(page, other);
  await expect(names).toHaveText([parent.agentName, other.agentName], { timeout: LIVE_WAIT_MS });

  const sub = createPrivateSubAgent(parent, "helper", parent.sessionIds);
  started.push(sub);
  await startPrivateAgent(page, sub);
  await expect(names).toHaveText([parent.agentName, sub.agentName, other.agentName], { timeout: LIVE_WAIT_MS });
  await expect(page.getByTestId(`agent-row-${sub.agentId}`)).toHaveAttribute("data-topology", "child");
  await expect(page.getByTestId("agents-count")).toHaveText(/^3 of \d+ agents$/);

  const row = page.getByTestId(`agent-row-${other.agentId}`);
  await expect(row).toHaveAttribute("data-agent-state", "active");
  await endPrivateAgent(page, other);
  await expect(row).toHaveAttribute("data-agent-state", "closed", { timeout: LIVE_WAIT_MS });
  await expect(names).toHaveText([parent.agentName, sub.agentName, other.agentName]);
  await expect(page.getByTestId("agents-list-update")).toHaveCount(0);
});
