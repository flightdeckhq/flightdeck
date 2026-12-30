/**
 * T208 — A part of the dashboard that cannot be drawn costs that part, not
 * the page.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``), one run
 * with a captured OpenAI Responses ``post_call`` or three tool calls.
 *
 * - The drawer: the Prompts tab draws a captured call whatever the shape of
 *   its values, so the fault is the browser's: its number formatting fails
 *   for the one token count that only this call's response holds. The notice
 *   stands in the call's place; the list, the Timeline and Close stay.
 * - A call posted through ingestion with values a client could send but no
 *   provider does, an output item whose type is ``constructor`` and
 *   ``messages`` that are an object, is no fault: the Prompts tab shows each
 *   as its JSON.
 * - A row and a page: ingestion refuses the values that would break these,
 *   so the API's answer is changed on its way to the browser: one event's
 *   tool name becomes an object, and the facets lose their event types. The
 *   other rows stay, and so does the navigation beside a page's notice;
 *   Try again and Reload draw them once the answers are whole again.
 *
 * Each fault logs one line, the error's name and the component stack, with
 * nothing of the value it failed on.
 *
 * Theme-agnostic: test ids, roles and text only, so it runs under both the
 * neon-dark and clean-light theme projects (Rule 40c.3).
 */
import { test, expect, type Page } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  postPrivatePostCall,
  postPrivateToolCall,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

/** In what a part fails on (the row's value, the error's message): a text a
 *  log line must never hold. */
const MARKER = "T208-CLIENT-TEXT";
const EVENTS_API = /\/v1\/events\?/;

/** The input tokens of the call that cannot be drawn: no other number on the
 *  page is this one. */
const FAILING_COUNT = 208_208;

/** A captured Responses call with ``output``, ``inputTokens`` and ``messages``
 *  (none, as such a call has). */
function responsesCall(output: Record<string, unknown>[], inputTokens: number, messages: unknown = []) {
  return {
    provider: "openai",
    model: "gpt-5-mini",
    system: null,
    messages,
    input: "What is in the box? T208-USER",
    tools: null,
    response: {
      id: "resp_t208",
      object: "response",
      model: "gpt-5-mini",
      status: "completed",
      output,
      usage: { input_tokens: inputTokens, output_tokens: 3, total_tokens: inputTokens + 3 },
    },
    captured_at: new Date().toISOString(),
  };
}
const OPENAI_CALL = { client_type: "flightdeck_sensor", framework: null, model: "gpt-5-mini", provider: "openai" };

/** The page's console errors from here on, without the browser's own lines
 *  about failed requests. */
function consoleErrors(page: Page): string[] {
  const lines: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error" && !message.text().startsWith("Failed to load resource")) lines.push(message.text());
  });
  page.on("pageerror", (error) => lines.push(`uncaught: ${error.message}`));
  return lines;
}

const FAULT_LINE = /^A part of the page could not be shown \(\w*Error\)\.\n\s+at /;

test.describe("T208 — a render error costs its part, not the page", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: "ignoreErrors" });
    if (agent) await endPrivateAgent(page, agent);
  });

  test("a call that cannot be drawn costs the Prompts tab's content", async ({ page }) => {
    agent = createPrivateAgent("t208-render-error", 1);
    await startPrivateAgent(page, agent);
    const run = agent.sessionIds[0]!;
    const message = { type: "message", role: "assistant", content: [{ type: "output_text", text: "A cat." }] };
    const call = await postPrivatePostCall(page, agent, run, responsesCall([message], FAILING_COUNT), OPENAI_CALL);
    const errors = consoleErrors(page);
    await page.addInitScript(
      ({ count, text }) => {
        const format = Number.prototype.toLocaleString;
        Number.prototype.toLocaleString = function (this: number, ...args: Parameters<typeof format>) {
          if (Number(this) === count) throw new TypeError(text);
          return format.apply(this, args);
        };
      },
      { count: FAILING_COUNT, text: MARKER },
    );

    await page.goto(`/events?run=${run}`);
    const drawer = runDrawerOf(page, run);
    await drawer.getByTestId("drawer-tab-prompts").click();
    await drawer.getByTestId(`prompts-row-${call}`).click();
    const notice = drawer.getByRole("alert");
    await expect(notice).toContainText("This part could not be shown.");
    await expect.poll(() => errors).toEqual([expect.stringMatching(FAULT_LINE)]);
    expect(errors.join("\n")).not.toContain(MARKER);

    // It cannot be drawn on a second try either, and the drawer is whole
    // around it.
    await notice.getByRole("button", { name: "Try again" }).click();
    await expect(notice).toBeVisible();
    await expect(notice.getByRole("button", { name: "Try again" })).toBeFocused();
    await drawer.getByTestId("prompts-call-back").click();
    await expect(drawer.getByTestId(`prompts-row-${call}`)).toBeVisible();
    await expect(notice).toHaveCount(0);
    await drawer.getByTestId("drawer-tab-timeline").click();
    await expect(drawer.getByTestId("session-event-feed")).toBeVisible();
    await drawer.getByTestId("session-drawer-close").click();
    await expect(drawer).toHaveCount(0);
    await expect(page.getByTestId("events-table")).toBeVisible();
  });

  test("a call with values of unexpected shapes is drawn, each as its JSON", async ({ page }) => {
    agent = createPrivateAgent("t208-render-error", 1);
    await startPrivateAgent(page, agent);
    const run = agent.sessionIds[0]!;
    const item = { type: "constructor", id: "item_t208" };
    const call = await postPrivatePostCall(page, agent, run, responsesCall([item], 9, { note: "T208-MESSAGES" }), OPENAI_CALL);
    const errors = consoleErrors(page);

    await page.goto(`/events?run=${run}`);
    const drawer = runDrawerOf(page, run);
    await drawer.getByTestId("drawer-tab-prompts").click();
    await drawer.getByTestId(`prompts-row-${call}`).click();
    const shown = drawer.getByTestId("responses-output-item-0");
    await expect(shown.getByTestId("pretty-json")).toContainText('"type": "constructor"');
    await expect(shown.getByTestId("pretty-json")).toContainText('"id": "item_t208"');
    await expect(drawer.getByTestId("prompt-box-response")).toContainText("Tokens in: 9");
    await expect(drawer.getByTestId("prompt-box-messages").getByTestId("pretty-json")).toContainText('"note": "T208-MESSAGES"');
    await expect(drawer.getByRole("alert")).toHaveCount(0);
    expect(errors).toEqual([]);
  });

  test("an event that cannot be drawn costs its row", async ({ page }) => {
    agent = createPrivateAgent("t208-render-error", 1);
    await startPrivateAgent(page, agent);
    const run = agent.sessionIds[0]!;
    const first = await postPrivateToolCall(page, agent, run, "t208-first", 3_000);
    const second = await postPrivateToolCall(page, agent, run, "t208-second", 2_000);
    const third = await postPrivateToolCall(page, agent, run, "t208-third", 1_000);
    const errors = consoleErrors(page);

    await page.route(EVENTS_API, async (route) => {
      const response = await route.fetch();
      const body = (await response.json()) as { events?: { id: string; tool_name: unknown }[] };
      for (const event of body.events ?? []) {
        if (event.id === second) event.tool_name = { [MARKER]: 1 };
      }
      await route.fulfill({ response, json: body });
    });
    await page.goto(`/events?agent_id=${agent.agentId}&event_type=tool_call`);
    const table = page.getByTestId("events-table");
    const row = (id: string) => table.locator(`[data-testid="events-row"][data-event-id="${id}"]`);
    const notice = table.getByTestId("error-notice-row");
    await expect(notice).toContainText("This row could not be shown.");
    await expect(row(first)).toBeVisible();
    await expect(row(second)).toHaveCount(0);
    await expect(row(third)).toBeVisible();
    await expect.poll(() => errors).toEqual([expect.stringMatching(FAULT_LINE)]);
    expect(errors.join("\n")).not.toContain(MARKER);

    // The next answer is whole: Refresh brings it, Try again draws it.
    await page.unroute(EVENTS_API);
    const refreshed = page.waitForResponse((r) => EVENTS_API.test(r.url()) && !r.url().includes("facets=true"));
    await page.getByTestId("events-refresh").click();
    await refreshed;
    await expect(async () => {
      if ((await notice.count()) > 0) await notice.getByRole("button", { name: "Try again" }).click();
      await expect(row(second)).toBeVisible({ timeout: 500 });
    }).toPass();
    await expect(notice).toHaveCount(0);
  });

  test("a page that cannot be drawn leaves the navigation, and Reload draws it", async ({ page }) => {
    const errors = consoleErrors(page);
    await page.route(EVENTS_API, async (route) => {
      if (!route.request().url().includes("facets=true")) return route.continue();
      const response = await route.fetch();
      const facets = (await response.json()) as Record<string, unknown>;
      delete facets.event_type;
      await route.fulfill({ response, json: facets });
    });
    await page.goto("/events");
    const notice = page.getByTestId("error-notice-page");
    await expect(notice).toContainText("This page could not be shown.");
    await expect.poll(() => errors).toEqual([expect.stringMatching(FAULT_LINE)]);

    const nav = page.getByRole("navigation");
    await nav.getByRole("link", { name: "Directives" }).click();
    await expect(page).toHaveURL(/\/directives$/);
    await expect(notice).toHaveCount(0);
    await nav.getByRole("link", { name: "Events" }).click();
    await expect(notice).toBeVisible();

    await page.unroute(EVENTS_API);
    await notice.getByRole("button", { name: "Reload" }).click();
    await expect(page.getByTestId("events-table")).toBeVisible();
    await expect(notice).toHaveCount(0);
  });
});
