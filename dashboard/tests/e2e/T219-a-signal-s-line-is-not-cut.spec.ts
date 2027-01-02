/**
 * T219 — A signal's line can be read whole on a 1440 px window and on a
 * 1280 px one, where the Detail column is narrower than the line: in that
 * column of the Events table and in the run drawer's Timeline.
 *
 * Fixture: an agent of this spec run's own with one Claude Agent SDK run
 * and the longest line such a run commonly has: a turn that ended, with
 * its time, its model turns and the cost the SDK reported, whose last
 * word says where the figure comes from.
 *
 * Theme-agnostic: text and geometry only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect, type Locator } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  postPrivateSignal,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

const WIDTHS = [1440, 1280];
const HEIGHT = 900;
const SDK_RUN = { client_type: "claude_agent_sdk", framework: "claude-agent-sdk", agent_type: "production" };
const TURN = { outcome: "success", duration_ms: 765_000, model_turns: 28, cost_reported: 1.23 };
const LINE = "turn ended · 12m 45s · 28 model turns · $1.23 reported";

/** The element shows all of its text: nothing is left of it behind an
 *  ellipsis or below a clamped line. */
async function expectWhole(line: Locator): Promise<void> {
  await expect(line).toBeVisible();
  await expect
    .poll(() => line.evaluate((el) => [el.scrollWidth - el.clientWidth, el.scrollHeight - el.clientHeight]))
    .toEqual([0, 0]);
}

test.describe("T219 — a signal's line", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
  });

  test("is whole in the Events table and in the run drawer", async ({ page }) => {
    agent = createPrivateAgent("t219-signal", 1);
    const run = agent.sessionIds[0]!;
    await startPrivateAgent(page, agent, { fields: SDK_RUN });
    const signal = await postPrivateSignal(page, agent, run, "turn_ended", TURN, SDK_RUN);

    await page.goto(`/events?agent_id=${agent.agentId}`);
    const row = page.locator(`[data-testid="events-row"][data-event-id="${signal}"]`);
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: HEIGHT });
      await expectWhole(row.getByText(LINE, { exact: true }));
    }

    await row.getByTestId("events-row-run-badge").click();
    const drawer = runDrawerOf(page, run);
    await expectWhole(
      drawer.locator(`[data-event-id="${signal}"]`).getByTestId("event-row-detail").getByText(LINE, { exact: true }),
    );
  });
});
