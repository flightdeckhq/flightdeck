/**
 * T212 — What the user typed and the API refused is answered where they
 * typed it, in the API's words.
 *
 * Every 400 here is the API's own: the dashboard's checks let the text
 * through and the API refuses it, so nothing is stored.
 *
 * - The MCP entry dialog: a named:// address with an authority that does
 *   not exist.
 * - The create access token dialog: a name that is one NEL character,
 *   blank to the API and not to the browser's trim().
 * - The Events page's search box: a text longer than the API takes.
 *
 * Theme-agnostic: test ids, roles and text only, so it runs under both
 * the neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";

/** One more character than GET /v1/events takes in ``q``. */
const TOO_LONG_A_SEARCH = "x".repeat(257);

test.describe("T212 — a refused request shows the API's reason", () => {
  test("in the MCP entry dialog, which stays open", async ({ page }) => {
    await page.goto("/policies?policy=mcp");
    await page.getByTestId("mcp-policy-entries-add-global").click();
    await page.getByTestId("mcp-policy-entry-url").fill("named://nobody/maps");
    await page.getByTestId("mcp-policy-entry-name").fill("maps");
    await page.getByTestId("mcp-policy-entry-submit").click();

    const dialog = page.getByRole("dialog");
    await expect(dialog.getByTestId("mcp-policy-entry-error")).toHaveText(
      /^entry\[\d+\]: a named:\/\/ address is named:\/\/<authority>\/<name>, /,
    );
    await expect(dialog.getByTestId("mcp-policy-entry-url")).toHaveValue("named://nobody/maps");
  });

  test("in the create access token dialog", async ({ page }) => {
    await page.goto("/settings");
    await page.getByRole("button", { name: "Create Access Token" }).click();
    await page.getByTestId("create-access-token-name-input").fill("\u0085");
    await page.getByTestId("create-access-token-submit").click();
    await expect(
      page.getByRole("dialog").getByText("name is required", { exact: true }),
    ).toBeVisible();
  });

  test("in the Events table for the search above it", async ({ page }) => {
    await page.goto("/events");
    await expect(page.getByTestId("events-row").first()).toBeVisible();
    await page.getByTestId("events-search-input").fill(TOO_LONG_A_SEARCH);
    const reason = page.getByTestId("events-table-error");
    await expect(reason).toHaveText("q exceeds maximum length of 256");
    // Above the rows the last search left, not below them.
    await expect(reason).toBeInViewport();
  });
});
