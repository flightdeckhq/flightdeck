/**
 * T202 — A directive sent to a whole flavor from the Directives page says
 * that sub-agent runs are left out, and they are.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * one live sensor run, two live sub-agent runs under it, and a custom
 * directive registered for their flavor. The flavor is this theme
 * project's own: the projects run at the same time, and one's runs must
 * not count in the other's send. Delivery is checked as a sensor sees
 * it: a run's next heartbeat returns its pending directive.
 *
 * Theme-agnostic: roles, test ids and text only, so it runs under both
 * the neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import {
  createPrivateAgent,
  createPrivateSubAgent,
  endPrivateAgent,
  PRIVATE_SENSOR_RUN,
  registerPrivateDirective,
  startPrivateAgent,
  takeDirective,
  type PrivateAgent,
} from "./_fixtures";
import { API_URL } from "./_stack";

test.describe("T202 — the Directives page leaves sub-agent runs out", () => {
  let agents: PrivateAgent[] = [];

  test.afterEach(async ({ page }) => {
    for (const agent of agents) await endPrivateAgent(page, agent);
    agents = [];
  });

  test("says so, reaches only the run that is not a sub-agent, and shows why when none is left", async ({
    page,
  }, testInfo) => {
    const parent = createPrivateAgent(`t202-${testInfo.project.name}`, 1);
    const run = parent.sessionIds[0]!;
    const child = createPrivateSubAgent(parent, "researcher", [run, run]);
    agents = [parent, child];
    await startPrivateAgent(page, parent, { fields: PRIVATE_SENSOR_RUN });
    await startPrivateAgent(page, child, { fields: PRIVATE_SENSOR_RUN });

    const directive = `e2e_t202_flush_${testInfo.project.name}`;
    await registerPrivateDirective(page, parent, directive);

    await page.goto("/directives");
    await page.getByLabel("Search directives").fill(directive);
    await page.getByRole("button", { name: "Trigger", exact: true }).click();
    await expect(page.getByRole("combobox", { name: "Target" })).toHaveText(
      `All ${parent.flavor} runs except sub-agents`,
    );
    await expect(page.getByTestId("flavor-disclaimer")).toContainText(
      "Sub-agent runs are not included.",
    );

    const send = page.getByRole("button", { name: "Send Directive" });
    await send.click();
    await expect(page.getByRole("status")).toContainText(
      `Directive sent to 1 ${parent.flavor} run, sub-agent runs not included.`,
    );
    expect(await takeDirective(page, run), "the run that is not a sub-agent").toBe(directive);
    for (const sub of child.sessionIds) {
      expect(await takeDirective(page, sub), `sub-agent run ${sub}`).toBeNull();
    }

    // The parent run ends; its sub-agents stay live.
    await endPrivateAgent(page, parent);
    await expect
      .poll(async () => {
        const resp = await page.request.get(`${API_URL}/v1/sessions/${run}`);
        return ((await resp.json()) as { session: { state: string } }).session.state;
      })
      .toBe("closed");
    await send.click();
    await expect(page.getByRole("alert")).toHaveText(
      "no active sessions found for flavor (a custom directive by flavor skips sub-agents)",
    );
    await expect(page.getByRole("status")).toHaveCount(0);
  });
});
