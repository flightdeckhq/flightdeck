/**
 * T203 — A sub-agent run that someone cut off says so where its end is
 * shown: on its row in the parent's Sub-agents tab, in its own drawer's
 * state badge, and on the end row of its Timeline.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * one Claude Code run and two sub-agent runs under it. One ends as the
 * plugin ends an interrupted sub-agent (``end_reason=interrupted``), the
 * other as one that finished.
 *
 * Theme-agnostic: test ids and text only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import {
  createPrivateAgent,
  createPrivateSubAgent,
  endPrivateAgent,
  endPrivateRun,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

test.describe("T203 — an interrupted sub-agent run", () => {
  let agents: PrivateAgent[] = [];

  test.afterEach(async ({ page }) => {
    for (const agent of agents) await endPrivateAgent(page, agent);
    agents = [];
  });

  test("reads interrupted in its parent's Sub-agents tab, its state badge and its Timeline", async ({ page }) => {
    const parent = createPrivateAgent("t203-interrupted", 1);
    const run = parent.sessionIds[0]!;
    const child = createPrivateSubAgent(parent, "researcher", [run, run]);
    agents = [parent, child];
    const [cutOff, finished] = child.sessionIds as [string, string];
    await startPrivateAgent(page, parent);
    await startPrivateAgent(page, child);
    await endPrivateRun(page, child, cutOff, { end_reason: "interrupted" });
    await endPrivateRun(page, child, finished);

    await page.goto(`/events?agent_id=${parent.agentId}&run=${run}`);
    const parentDrawer = runDrawerOf(page, run);
    await parentDrawer.getByTestId("drawer-tab-sub-agents").click();
    await expect(
      parentDrawer.getByTestId(`sub-agents-child-${cutOff}`).getByText("closed · interrupted", { exact: true }),
    ).toBeVisible();
    await expect(
      parentDrawer.getByTestId(`sub-agents-child-${finished}`).getByText("closed", { exact: true }),
    ).toBeVisible();

    await parentDrawer.getByTestId(`sub-agents-child-open-${cutOff}`).click();
    const drawer = runDrawerOf(page, cutOff);
    const state = drawer.getByTestId("session-drawer-state");
    await expect(state).toHaveText("closed · interrupted");
    await expect(state).toHaveAttribute("data-state", "closed");

    await drawer.getByTestId("drawer-tab-timeline").click();
    const endRow = drawer.getByTestId("session-event-feed").getByText("run ended · interrupted", { exact: true });
    await expect(endRow).toBeVisible();
    await endRow.click();
    await expect(drawer.getByTestId("session-event-feed")).toContainText("End reason");
  });
});
