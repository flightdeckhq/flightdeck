/**
 * T209 — A call the Agents page missed while its live stream was down
 * shows once the stream is back: in the row's tokens and in the open
 * per-agent modal.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * two runs, one LLM call of 105 tokens in the first before the page loads.
 *
 * The server closes a page's stream when it may have missed changes, and
 * a page that reconnects loads again what it shows. The row's KPIs and the
 * modal's runs are fetched once and then kept up by the stream, so a call
 * the stream did not bring stays out of both until they are fetched again.
 *
 * The E2E projects switch the live stream off for every spec (the
 * keep-alive flag in playwright.config.ts). This spec removes the flag
 * and answers the page's socket itself, never connected to the server, so
 * no broadcast can bring the second call in.
 *
 * Theme-agnostic: test ids and data attributes only, so it runs under
 * both the neon-dark and clean-light theme projects.
 */
import { test, expect, type WebSocketRoute } from "@playwright/test";
import { DISABLE_KEEPALIVE_WS_STORAGE_KEY } from "../../src/lib/constants";
import {
  createPrivateAgent,
  endPrivateAgent,
  postPrivatePostCall,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

/** How long the page may take to load: the roster and one summary per
 *  row, on a stack busy with parallel specs. */
const LOAD_WAIT_MS = 15_000;

/** How long the page may take to reconnect its stream and catch up. */
const RECONNECT_WAIT_MS = 20_000;

/** A captured call; what it says does not matter here. */
const CONTENT = {
  provider: "anthropic",
  model: "claude-sonnet-4-5",
  system: null,
  messages: [{ role: "user", content: "hello" }],
  tools: null,
  response: {},
};

test.describe("T209 — the Agents page after a reconnect", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("a call missed while the stream was down shows in the row and in the open modal", async ({ page }) => {
    agent = createPrivateAgent("t209-reconnect", 2);
    await startPrivateAgent(page, agent);
    const before = await postPrivatePostCall(page, agent, agent.sessionIds[0]!, CONTENT);

    await page.addInitScript((key) => {
      window.localStorage.removeItem(key);
    }, DISABLE_KEEPALIVE_WS_STORAGE_KEY);
    const sockets: WebSocketRoute[] = [];
    await page.routeWebSocket(/\/api\/v1\/stream/, (ws) => {
      sockets.push(ws);
    });

    await page.goto("/agents");
    await page.getByTestId("agents-search-input").fill(agent.agentName);
    const tokens = page.getByTestId(`agent-row-tokens-total-${agent.agentId}`);
    await expect(tokens).toHaveText("105", { timeout: LOAD_WAIT_MS });
    await page.getByTestId(`agent-row-open-swimlane-modal-${agent.agentId}`).click();
    const modal = page.getByTestId("per-agent-swimlane-modal");
    await modal.getByTestId("per-agent-swimlane-modal-time-5m").click();
    const feedRow = (id: string) => modal.locator(`[data-feed-event-id="${id}"]`);
    const circle = (id: string) => modal.locator(`[data-event-id="${id}"]`);
    await expect(feedRow(before)).toHaveCount(1, { timeout: LOAD_WAIT_MS });
    await expect(circle(before)).toHaveCount(1);

    const missed = await postPrivatePostCall(page, agent, agent.sessionIds[1]!, CONTENT);
    expect(sockets).toHaveLength(1);
    await expect(feedRow(missed)).toHaveCount(0);
    await expect(tokens).toHaveText("105");

    await sockets[0]!.close({ code: 1012, reason: "live updates were interrupted" });
    await expect(tokens).toHaveText("210", { timeout: RECONNECT_WAIT_MS });
    await expect(feedRow(missed)).toHaveCount(1);
    await expect(circle(missed)).toHaveCount(1);
    expect(sockets).toHaveLength(2);
  });
});
