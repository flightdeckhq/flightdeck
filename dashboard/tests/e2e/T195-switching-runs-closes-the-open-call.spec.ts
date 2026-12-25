/**
 * T195 — Switching the run drawer to another run closes the call that
 * was open in it.
 *
 * Fixture: agents of this spec run's own (``createPrivateAgent``), two
 * runs, each with one OpenAI ``embeddings`` call posted through
 * ingestion with its own captured text.
 *
 * The drawer switches runs in place, so what the user opened in one run
 * must not stay open under the next run's header:
 * - a call opened from the Prompts list, then the header pill that opens
 *   the parent run: the parent's own list of calls;
 * - an event opened with the Timeline's "Open full detail →", then
 *   another run's badge in the Events table: that run's Timeline;
 * - on Fleet, an event opened from its swimlane circle, then "View
 *   entire run →" of another run's event from the Live feed: that run's
 *   Timeline.
 * Going back to the first run finds it with nothing open either.
 *
 * Theme-agnostic: test ids, roles and text only, so it runs under both
 * the neon-dark and clean-light theme projects.
 */
import { test, expect, type Locator, type Page } from "@playwright/test";
import {
  bringSwimlaneRowIntoView,
  createPrivateAgent,
  createPrivateSubAgent,
  endPrivateAgent,
  postPrivateEmbeddings,
  startPrivateAgent,
  waitForFleetReady,
  type PrivateAgent,
} from "./_fixtures";

const MODEL = "text-embedding-3-small";
const CALL = { client_type: "flightdeck_sensor", framework: null, model: MODEL, provider: "openai" };
const BACK_TO_LIST = "← Back to event list";

/** Post one captured embeddings call whose input is ``text``. */
function post(page: Page, agent: PrivateAgent, sessionId: string, text: string): Promise<string> {
  return postPrivateEmbeddings(
    page,
    agent,
    sessionId,
    {
      provider: "openai",
      model: MODEL,
      system: null,
      messages: [],
      tools: null,
      response: {},
      input: text,
      embedding_output: [[0.0195, -0.0195, 0.0195]],
      captured_at: new Date().toISOString(),
    },
    { ...CALL, output_dimensions: { count: 1, dimension: 3 } },
  );
}

/** The drawer of ``sessionId``: the previous run's may still be sliding
 *  out beside it. */
function drawerOf(page: Page, sessionId: string): Locator {
  return page.locator(`[data-testid="session-drawer"][data-session-id="${sessionId}"]`);
}

/** The run's Timeline shows, and no event's detail over it. */
async function expectTimeline(drawer: Locator): Promise<void> {
  await expect(drawer.getByTestId("session-event-feed")).toBeVisible();
  await expect(drawer.getByTestId("back-to-session")).toHaveCount(0);
}

test.describe("T195 — switching runs closes the open call", () => {
  let agents: PrivateAgent[] = [];

  test.afterEach(async ({ page }) => {
    for (const agent of agents) await endPrivateAgent(page, agent);
    agents = [];
  });

  test("a call opened from the Prompts list does not stay open in the parent run", async ({ page }) => {
    const parent = createPrivateAgent("t195-switch-parent", 1);
    agents.push(parent);
    await startPrivateAgent(page, parent);
    const parentRun = parent.sessionIds[0]!;
    const child = createPrivateSubAgent(parent, "worker", [parentRun]);
    agents.push(child);
    await startPrivateAgent(page, child);
    const childRun = child.sessionIds[0]!;
    const parentCall = await post(page, parent, parentRun, "Passage of the parent run");
    const childCall = await post(page, child, childRun, "Passage of the child run");

    await page.goto(`/events?run=${childRun}`);
    const childDrawer = drawerOf(page, childRun);
    await childDrawer.getByTestId("drawer-tab-prompts").click();
    await childDrawer.getByTestId(`prompts-row-${childCall}`).click();
    await expect(childDrawer.getByText("Passage of the child run")).toBeVisible();

    await childDrawer.getByTestId("drawer-headline-relationship-pill").click();
    const parentDrawer = drawerOf(page, parentRun);
    // The Prompts tab stays the tab, and lists the parent's own call.
    await expect(parentDrawer.getByTestId(`prompts-row-${parentCall}`)).toBeVisible();
    await expect(parentDrawer.getByRole("button", { name: BACK_TO_LIST })).toHaveCount(0);
    await expect(parentDrawer.getByText("Passage of the child run")).toHaveCount(0);

    await page.goBack();
    await expect(childDrawer.getByTestId(`prompts-row-${childCall}`)).toBeVisible();
    await expect(childDrawer.getByRole("button", { name: BACK_TO_LIST })).toHaveCount(0);
  });

  test("an event's full detail does not stay open in the run opened from the Events table", async ({ page }) => {
    const agent = createPrivateAgent("t195-switch-table", 2);
    agents.push(agent);
    await startPrivateAgent(page, agent);
    const [first, second] = agent.sessionIds as [string, string];
    const firstCall = await post(page, agent, first, "Passage of the first run");
    const secondCall = await post(page, agent, second, "Passage of the second run");

    await page.goto(`/events?agent_id=${agent.agentId}&run=${first}`);
    const firstDrawer = drawerOf(page, first);
    await firstDrawer.getByTestId(`embeddings-event-row-${firstCall}`).click();
    await firstDrawer.getByTestId("open-full-detail").click();
    await expect(firstDrawer.getByTestId("back-to-session")).toBeVisible();

    await page.getByRole("button", { name: `Open run ${second}` }).first().click();
    const secondDrawer = drawerOf(page, second);
    await expectTimeline(secondDrawer);
    await expect(secondDrawer.getByTestId(`embeddings-event-row-${secondCall}`)).toBeVisible();
  });

  test("on Fleet, an event opened from its circle does not stay open in the run opened from the Live feed", async ({
    page,
  }) => {
    const agent = createPrivateAgent("t195-switch-fleet", 2);
    agents.push(agent);
    await startPrivateAgent(page, agent);
    const [first, second] = agent.sessionIds as [string, string];
    // Stored before the page loads: the swimlane and the Live feed both
    // fill from history, and with the live stream off (the project's
    // default) other specs' events do not re-sort the rows between
    // finding this one and clicking it.
    const secondCall = await post(page, agent, second, "Passage of the second run");
    await page.goto("/");
    await waitForFleetReady(page);

    const row = await bringSwimlaneRowIntoView(page, agent.agentName);
    await row.locator(`[data-testid="session-circle-${first}"]`).last().click();
    const firstDrawer = drawerOf(page, first);
    await expect(firstDrawer.getByTestId("back-to-session")).toBeVisible();

    // On the row's run id: the open drawer covers the row's middle and
    // right.
    await page.getByTestId("feed-session-id").filter({ hasText: second.slice(0, 8) }).first().click();
    await page.getByTestId("event-detail-view-run").click();
    const secondDrawer = drawerOf(page, second);
    await expectTimeline(secondDrawer);
    await expect(secondDrawer.getByTestId(`embeddings-event-row-${secondCall}`)).toBeVisible();
  });
});
