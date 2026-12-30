/**
 * T210 — A call stored while the user is on a page without the live
 * stream shows in the Agents row when they come back.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * two runs, one LLM call of 105 tokens in the first before the page loads.
 *
 * Only the Fleet and Agents pages hold the live stream; the Events page
 * does not. The row's KPIs are fetched when the Agents page opens and
 * then kept up by its stream, so a call stored while the user is on the
 * Events page is in neither, until the page fetches them again on the
 * way back. The row shows the old figure while it waits for the answer.
 *
 * The E2E projects switch the live stream off for every spec (the
 * keep-alive flag in playwright.config.ts). This spec removes the flag
 * and answers the page's socket itself, never connected to the server, so
 * no broadcast can bring the second call in.
 *
 * Theme-agnostic: test ids and roles only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import { DISABLE_KEEPALIVE_WS_STORAGE_KEY } from "../../src/lib/constants";
import {
  createPrivateAgent,
  endPrivateAgent,
  postPrivatePostCall,
  startPrivateAgent,
  waitForInvestigateReady,
  type PrivateAgent,
} from "./_fixtures";

/** How long the page may take to load: the roster and one summary per
 *  agent, on a stack busy with parallel specs. */
const LOAD_WAIT_MS = 15_000;

/** A captured call; what it says does not matter here. */
const CONTENT = {
  provider: "anthropic",
  model: "claude-sonnet-4-5",
  system: null,
  messages: [{ role: "user", content: "hello" }],
  tools: null,
  response: {},
};

test.describe("T210 — the Agents page after a visit to another page", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("a call stored while the user was on the Events page shows in the row on return", async ({ page }) => {
    agent = createPrivateAgent("t210-return", 2);
    await startPrivateAgent(page, agent);
    await postPrivatePostCall(page, agent, agent.sessionIds[0]!, CONTENT);

    await page.addInitScript((key) => {
      window.localStorage.removeItem(key);
    }, DISABLE_KEEPALIVE_WS_STORAGE_KEY);
    let sockets = 0;
    await page.routeWebSocket(/\/api\/v1\/stream/, () => {
      sockets += 1;
    });
    // The row's summary requests, each held while the gate is shut.
    let asked = 0;
    let gate = Promise.resolve();
    await page.route(`**/api/v1/agents/${agent.agentId}/summary?*`, async (route) => {
      asked += 1;
      await gate;
      await route.continue();
    });
    let documents = 0;
    page.on("request", (request) => {
      if (request.isNavigationRequest()) documents += 1;
    });

    const nav = page.getByRole("navigation");
    const search = page.getByTestId("agents-search-input");
    const tokens = page.getByTestId(`agent-row-tokens-total-${agent.agentId}`);
    await page.goto("/agents");
    await search.fill(agent.agentName);
    await expect(tokens).toHaveText("105", { timeout: LOAD_WAIT_MS });
    expect(asked).toBe(1);

    await nav.getByRole("link", { name: "Events" }).click();
    await waitForInvestigateReady(page);
    await postPrivatePostCall(page, agent, agent.sessionIds[1]!, CONTENT);
    // The Events page shows no summary and asks for none.
    expect(asked).toBe(1);

    let openGate: () => void = () => {};
    gate = new Promise<void>((resolve) => (openGate = resolve));
    await nav.getByRole("link", { name: "Agents" }).click();
    await search.fill(agent.agentName);
    await expect.poll(() => asked, { timeout: LOAD_WAIT_MS }).toBe(2);
    await expect(tokens).toHaveText("105");

    openGate();
    await expect(tokens).toHaveText("210", { timeout: LOAD_WAIT_MS });
    // One request per visit, on a stream of the visit's own, no reload.
    expect(asked).toBe(2);
    expect(sockets).toBe(2);
    expect(documents).toBe(1);
  });
});
