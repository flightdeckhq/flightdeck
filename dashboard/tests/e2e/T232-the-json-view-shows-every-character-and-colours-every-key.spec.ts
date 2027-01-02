/**
 * T232 — The Prompts tab's JSON view draws every character of a value, and
 * every key in the key colour.
 *
 * Fixture: one run of this spec run's own, on the agent such specs share
 * (``createRunsOn``), and one tool call's ``post_call`` posted through
 * ingestion, whose arguments hold keys with ``&``, ``<``, ``>`` and an
 * apostrophe and texts that start with a space and a colon or hold JSON.
 *
 * Theme-agnostic: the colours are compared with each other, never with a
 * value, so it runs under both the neon-dark and clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import { RUN_CONTENT_AGENT, createRunsOn, endPrivateAgent, postPrivatePostCall, startPrivateAgent, type PrivateAgent } from "./_fixtures";

const INPUT = {
  plain: 1,
  "R&D": " : t232 later",
  "a < b": "x & y",
  "b > a": " : again",
  "it's": true,
  text: '{"held": 1, "R&D" : 2}',
};

test.describe("T232 — the JSON view", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("is the value to the character, its keys in one colour", async ({ page }) => {
    agent = createRunsOn(RUN_CONTENT_AGENT, 1);
    const run = agent.sessionIds[0]!;
    await startPrivateAgent(page, agent);
    const message = { role: "assistant", content: [{ type: "tool_use", id: "t", name: "note", input: INPUT }] };
    const event = await postPrivatePostCall(
      page,
      agent,
      run,
      {
        provider: "anthropic",
        model: "claude-sonnet-4-5",
        system: null,
        messages: [message],
        tools: null,
        response: null,
        captured_at: new Date().toISOString(),
      },
      { model: "claude-sonnet-4-5" },
    );

    await page.goto(`/events?event=${event}&event_session=${run}`);
    const drawer = page.getByTestId("event-detail-drawer");
    await drawer.getByTestId("detail-tab-prompts").click();
    await drawer.getByTestId("prompt-box-message-0-json").click();
    const view = drawer.getByTestId("prompt-box-message-0-json-view").locator("pre");
    await expect(view).toBeVisible();

    // What a selection of the whole view copies. The server keeps the
    // value's fields, not their order, so it is read as the value first.
    const copied = await view.evaluate((el) => {
      window.getSelection()!.selectAllChildren(el);
      return window.getSelection()!.toString();
    });
    expect(JSON.parse(copied)).toEqual(message);
    expect(copied).toBe(JSON.stringify(JSON.parse(copied), null, 2));

    // Each key is a piece of its own, in the colour of the plain one.
    const pieces = await view.evaluate((el) =>
      Array.from(el.querySelectorAll("span"), (span) => ({ text: span.textContent, colour: getComputedStyle(span).color })),
    );
    const keyColour = pieces.find((p) => p.text === '"plain"')!.colour;
    const keys = pieces.filter((p) => p.colour === keyColour).map((p) => p.text);
    const expected = ["role", "content", "type", "id", "name", "input", ...Object.keys(INPUT)].map((key) => JSON.stringify(key));
    expect(keys.sort()).toEqual(expected.sort());
    expect(pieces.find((p) => p.text === '" : t232 later"')).toBeDefined();
  });
});
