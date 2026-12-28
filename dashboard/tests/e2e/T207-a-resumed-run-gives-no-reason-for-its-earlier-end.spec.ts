/**
 * T207 — In the agent drawer's Runs tab a run that ended and was started
 * again gives no reason for the end that is over; a closed run does.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * two runs, both ended with ``close_reason=normal_exit``, one of them
 * started again.
 *
 * Theme-agnostic: test ids and text only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  endPrivateRun,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

test.describe("T207 — a resumed run in the Runs tab", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("only the closed run says why it ended", async ({ page }) => {
    agent = createPrivateAgent("t207-resumed-run", 2);
    const [resumed, ended] = agent.sessionIds as [string, string];
    await startPrivateAgent(page, agent);
    for (const run of [resumed, ended]) {
      await endPrivateRun(page, agent, run, { close_reason: "normal_exit" });
    }
    await startPrivateAgent(page, { ...agent, sessionIds: [resumed] });

    await page.goto(`/agents?agent_drawer=${encodeURIComponent(agent.agentId)}`);
    await page.getByTestId("agent-drawer-tab-runs").click();

    const endedRow = page.getByTestId(`agent-drawer-run-row-${ended}`);
    await expect(endedRow).toContainText("Closed");
    await expect(endedRow).toContainText("normal_exit");

    const resumedRow = page.getByTestId(`agent-drawer-run-row-${resumed}`);
    await expect(resumedRow).toContainText("Active");
    await expect(resumedRow.getByTestId("agent-drawer-run-attached-pill")).toBeVisible();
    await expect(resumedRow).not.toContainText("normal_exit");
  });
});
