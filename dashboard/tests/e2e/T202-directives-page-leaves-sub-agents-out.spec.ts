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
import { test, expect, type Page } from "@playwright/test";
import {
  createPrivateAgent,
  createPrivateSubAgent,
  endPrivateAgent,
  PRIVATE_SENSOR_RUN,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";
import { API_URL, INGEST_URL } from "./_stack";

/** The fingerprint of the custom directive waiting for the run, or null;
 *  asking takes it. */
async function takeDirective(page: Page, sessionId: string): Promise<string | null> {
  const resp = await page.request.post(`${INGEST_URL}/v1/heartbeat`, {
    data: { session_id: sessionId },
  });
  expect(resp.ok(), `heartbeat ${sessionId}: ${resp.status()}`).toBe(true);
  const { directive } = (await resp.json()) as {
    directive?: { payload?: { fingerprint?: string } | null } | null;
  };
  return directive?.payload?.fingerprint ?? null;
}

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

    // Registering again updates the same row.
    const directive = `e2e_t202_flush_${testInfo.project.name}`;
    const registered = await page.request.post(`${API_URL}/v1/directives/register`, {
      data: {
        flavor: parent.flavor,
        directives: [
          {
            fingerprint: directive,
            name: directive,
            description: "E2E fixture directive",
            flavor: parent.flavor,
            parameters: [],
          },
        ],
      },
    });
    expect(registered.ok(), `register directive: ${registered.status()}`).toBe(true);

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
