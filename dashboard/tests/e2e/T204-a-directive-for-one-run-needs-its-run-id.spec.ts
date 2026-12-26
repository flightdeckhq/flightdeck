/**
 * T204 — On the Directives page, a directive for one run cannot be sent
 * without that run's id, and never goes to the whole flavor instead.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * two live sensor runs, and a custom directive registered for their
 * flavor. The flavor is this theme project's own, since the projects run
 * at the same time. Delivery is checked as a sensor sees it: a run's
 * next heartbeat returns its pending directive.
 *
 * Theme-agnostic: roles, test ids and text only, so it runs under both
 * the neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  PRIVATE_SENSOR_RUN,
  registerPrivateDirective,
  startPrivateAgent,
  takeDirective,
  type PrivateAgent,
} from "./_fixtures";

test.describe("T204 — a directive for one run", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("is refused with a reason until the run's whole id is entered, then reaches that run alone", async ({
    page,
  }, testInfo) => {
    agent = createPrivateAgent(`t204-${testInfo.project.name}`, 2);
    const [run, other] = agent.sessionIds as [string, string];
    await startPrivateAgent(page, agent, { fields: PRIVATE_SENSOR_RUN });
    const directive = `e2e_t204_flush_${testInfo.project.name}`;
    await registerPrivateDirective(page, agent, directive);

    let sends = 0;
    page.on("request", (request) => {
      if (request.method() === "POST" && new URL(request.url()).pathname === "/api/v1/directives") sends += 1;
    });

    await page.goto("/directives");
    await page.getByLabel("Search directives").fill(directive);
    await page.getByRole("button", { name: "Trigger", exact: true }).click();
    await page.getByRole("combobox", { name: "Target" }).click();
    await page.getByRole("option", { name: "Specific run" }).click();

    const send = page.getByRole("button", { name: "Send Directive" });
    const field = page.getByRole("textbox", { name: "Run ID" });
    const problem = page.getByTestId("directive-target-problem");
    await expect(problem).toHaveText("Enter the run's ID to send to one run.");
    await expect(send).toBeDisabled();

    // The short form the page itself lists its runs by.
    await field.fill(run.slice(0, 8));
    await expect(problem).toContainText("This is not a run ID.");
    await expect(send).toBeDisabled();

    await field.fill(run);
    await expect(problem).toHaveCount(0);
    expect(sends).toBe(0);
    await send.click();
    await expect(page.getByRole("status")).toContainText(`Directive sent to run ${run}.`);
    expect(sends).toBe(1);
    expect(await takeDirective(page, run), "the run named").toBe(directive);
    expect(await takeDirective(page, other), "the flavor's other run").toBeNull();
  });
});
