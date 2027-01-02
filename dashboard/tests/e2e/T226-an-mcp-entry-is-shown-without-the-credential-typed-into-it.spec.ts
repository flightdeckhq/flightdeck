/**
 * T226 — An operator who types an MCP server's command with a credential among
 * its arguments sees, before saving, the address the entry is for: with
 * <redacted> in the credential's place.
 *
 * Read-only: the dialog is closed without saving. Theme-agnostic: test ids and
 * text only, so it runs under both the neon-dark and clean-light projects.
 */
import { test, expect } from "@playwright/test";

const SECRET = "planted-SECRET-4c1f";

test("T226 — the entry dialog shows the address without the credential", async ({ page }) => {
  await page.goto("/policies?policy=mcp");
  await page.getByTestId("mcp-policy-entries-add-global").click();
  await page
    .getByTestId("mcp-policy-entry-url")
    .fill(`npx mcp-remote https://h.example/mcp?key=${SECRET} --header "Authorization: Bearer ${SECRET}"`);
  await page.getByTestId("mcp-policy-entry-name").fill("t226");

  const address = page.getByTestId("mcp-policy-entry-resolve-address");
  await expect(address).toHaveText(
    "stdio://npx mcp-remote https://h.example/mcp?key=<redacted> --header Authorization: <redacted>",
  );
  await expect(page.getByTestId("mcp-policy-entry-resolve")).not.toContainText(SECRET);
});
