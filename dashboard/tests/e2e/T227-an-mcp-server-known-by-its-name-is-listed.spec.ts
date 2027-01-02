/**
 * T227 — The run drawer's MCP SERVERS panel lists a server that the run gave
 * by its name alone.
 *
 * Fixture: one run of this spec run's own, on the agent such specs share
 * (``createRunsOn``). Its ``context.mcp_servers`` holds two names, as a
 * sensor of version 0.11 or earlier sends a Claude Agent SDK run's, and one
 * server described by its fields.
 *
 * Theme-agnostic: test ids and text only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import { RUN_CONTENT_AGENT, createRunsOn, endPrivateAgent, runDrawerOf, startPrivateAgent, type PrivateAgent } from "./_fixtures";

test.describe("T227 — an MCP server known by its name", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("is listed with its name, and with nothing made up about the rest", async ({ page }) => {
    agent = createRunsOn(RUN_CONTENT_AGENT, 1);
    const run = agent.sessionIds[0]!;
    const described = { name: "t227-docs", transport: "http", protocol_version: "2025-11-25" };
    await startPrivateAgent(page, agent, {
      fields: { context: { mcp_servers: ["t227-files", described, "t227-tickets"] } },
    });

    await page.goto(`/events?agent_id=${agent.agentId}&run=${run}`);
    const panel = runDrawerOf(page, run).getByTestId("mcp-servers-panel");
    await expect(panel.getByTestId("mcp-servers-panel-summary")).toHaveText("t227-files, t227-docs · http, t227-tickets");
    const toggle = panel.getByTestId("mcp-servers-panel-toggle");
    await expect(toggle).toContainText("(3)");
    await toggle.click();
    for (const name of ["t227-files", "t227-tickets"]) {
      await expect(panel.getByTestId(`mcp-server-name-${name}`)).toHaveText(name);
      await expect(panel.getByTestId(`mcp-server-decision-${name}-missing`)).toHaveText("no URL");
      await expect(panel.getByTestId(`mcp-server-transport-${name}`)).toHaveText("—");
      await expect(panel.getByTestId(`mcp-server-protocol-${name}`)).toHaveText("—");
    }
    await expect(panel.getByTestId("mcp-server-transport-t227-docs")).toHaveText("http");
  });
});
