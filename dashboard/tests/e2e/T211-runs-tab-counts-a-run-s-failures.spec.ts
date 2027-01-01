/**
 * T211 — The agent drawer's Runs tab shows how many errors a run has,
 * not how many kinds of them.
 *
 * Fixture: an agent of this spec run's own with one run, posted through
 * ingestion: a tool call that worked, four failed Bash calls (all of the
 * type ``other``) and one rate-limited model call. The run is removed
 * afterwards.
 *
 * Theme-agnostic: test ids, text and a title attribute only, so it runs
 * under both the neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import { newRun, removeRun, seedRun, sessionStart, toolCall, type Run } from "./_tool-content-run";
import { openAgentDrawerFromRow } from "./_fixtures";

/** How long the Agents row may take to show the run's agent. */
const AGENT_ROW_WAIT_MS = 15_000;
const FAILED_CALLS = 4;

/** A tool_call with nothing captured. */
const bashCall = (run: Run, fields: Record<string, unknown> = {}) => ({
  ...toolCall(run),
  tool_name: "Bash",
  has_content: false,
  content: null,
  ...fields,
});

const failedCall = (run: Run) =>
  bashCall(run, {
    error: { error_type: "other", error_class: "PluginToolError", message: "<redacted>" },
  });

const rateLimited = (run: Run) => ({
  ...bashCall(run),
  event_type: "llm_error",
  tool_name: null,
  error: {
    error_type: "rate_limit",
    provider: "openai",
    http_status: 429,
    provider_error_code: null,
    error_message: "<redacted>",
    request_id: null,
    retry_after: null,
    is_retryable: true,
  },
});

test.describe("T211 — the Runs tab counts a run's failures", () => {
  let run: Run;

  test.beforeEach(() => {
    run = newRun("t211", test.info().project.name);
  });

  test.afterEach(() => {
    removeRun(run);
  });

  test("the Errors column shows the failures and its tooltip their types", async ({ page, request }) => {
    await seedRun(request, run, [
      sessionStart(run, false),
      bashCall(run),
      ...Array.from({ length: FAILED_CALLS }, () => failedCall(run)),
      rateLimited(run),
    ]);

    await page.goto("/agents");
    await page.getByTestId("agents-search-input").fill(run.agentName);
    const agentRow = page.getByTestId(`agent-row-${run.agentId}`);
    await expect(agentRow).toBeVisible({ timeout: AGENT_ROW_WAIT_MS });
    await openAgentDrawerFromRow(agentRow);
    await page.getByTestId("agent-drawer-tab-runs").click();

    const errors = page
      .getByTestId(`agent-drawer-run-row-${run.sessionId}`)
      .getByTestId("agent-drawer-run-errors");
    await expect(errors).toHaveText(String(FAILED_CALLS + 1));
    await expect(errors).toHaveAttribute("title", "Error types: other, rate_limit");
  });
});
