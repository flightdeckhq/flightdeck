/**
 * T221 — The MCP policy audit log names who made a change by the access
 * token's name, and says the change in a sentence.
 *
 * Fixture: an agent of this spec run's own under a flavor of its own (the
 * page lists the flavors that have run), and a policy for that flavor,
 * created and given a template through the API with the dashboard's own
 * token, and deleted afterwards.
 *
 * Theme-agnostic: test ids and text only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { randomUUID } from "node:crypto";
import { test, expect } from "@playwright/test";
import { createPrivateAgent, endPrivateAgent, startPrivateAgent, type PrivateAgent } from "./_fixtures";
import { API_URL } from "./_stack";

const AUTH = { Authorization: "Bearer tok_dev" };

test.describe("T221 — the MCP policy audit log", () => {
  const flavor = `e2e-t221-${randomUUID().slice(0, 8)}`;
  const policy = `${API_URL}/v1/mcp-policies/${flavor}`;
  const agent: PrivateAgent = { ...createPrivateAgent("t221-audit", 1), flavor };

  test.afterEach(async ({ page }) => {
    await page.request.delete(policy, { headers: AUTH });
    await endPrivateAgent(page, agent);
  });

  test("names the token behind a change and says what changed", async ({ page }) => {
    await startPrivateAgent(page, agent);
    const created = await page.request.post(policy, {
      headers: AUTH,
      data: { block_on_uncertainty: false, entries: [] },
    });
    expect(created.ok(), await created.text()).toBe(true);
    const applied = await page.request.post(`${policy}/apply_template`, {
      headers: AUTH,
      data: { template: "strict-baseline" },
    });
    expect(applied.ok(), await applied.text()).toBe(true);
    const log = (await (await page.request.get(`${policy}/audit-log`, { headers: AUTH })).json()) as {
      id: string;
      actor: string;
      event_type: string;
    }[];
    const tokens = (await (await page.request.get(`${API_URL}/v1/access-tokens`, { headers: AUTH })).json()) as {
      id: string;
      name: string;
    }[];
    const rowOf = (type: string) => log.find((row) => row.event_type === type)!;
    const actor = tokens.find((t) => t.id === rowOf("policy_created").actor)!;
    expect(actor.name).not.toBe("");

    await page.goto("/policies?policy=mcp");
    await page.getByTestId("mcp-policies-scope-select").click();
    await page.getByTestId("mcp-policies-scope-search").fill(flavor);
    await page.getByTestId(`mcp-policies-tab-flavor:${flavor}`).click();
    for (const [type, sentence] of [
      ["policy_created", "Policy created: the policy has no entries, and block on uncertainty is off."],
      ["policy_updated", "Template strict-baseline applied: the policy has no entries, and block on uncertainty is on."],
    ] as const) {
      const { id } = rowOf(type);
      const row = page.getByTestId(`mcp-policy-audit-row-${id}`);
      await expect(row.getByText(sentence, { exact: true })).toBeVisible();
      await expect(page.getByTestId(`mcp-policy-audit-row-actor-${id}`)).toHaveText(actor.name);
    }
  });
});
