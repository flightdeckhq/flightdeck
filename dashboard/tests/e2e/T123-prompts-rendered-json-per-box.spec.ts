import { test, expect } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  postPrivatePostCall,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";
import { API_URL } from "./_stack";

// T123 — every box in the Prompts panel has its own Rendered / JSON
// toggle. The seed's prompt_content_post_call (on the sensor agent's
// mcp-active session) is an Anthropic call shaped like a Claude Code
// turn: a system prompt, a user message whose text is JSON, an
// assistant message with text and tool_use blocks, a tool_result whose
// content is a JSON string, a tool declaration and a response. Rendered
// shows the blocks and pretty-prints the JSON; JSON shows the stored
// value. The drawer is deep-linked by event id, read from the API.
// A second call, posted on an agent of this spec run's own, holds a JSON
// document of half a megabyte as text: both of its views draw it whole.
// Theme-agnostic per Rule 40c.3: assertions read test ids and text.

// uuid5 of flightdeck-e2e/e2e-test-sensor-agent-prod/mcp-active (see
// seed.py).
const MCP_ACTIVE_SESSION_ID = "f53c6626-fcdb-5452-9cf6-8472ef15dfca";

/** The characters of the long prompt: a search of its JSON view that reads
 *  the text once per quotation mark takes longer than a test may. */
const LONG_TEXT_CHARS = 500_000;

/** Records as JSON text of LONG_TEXT_CHARS or a little more, the last one
 *  named T123-LAST. */
function longJsonText(): string {
  const rows: string[] = [];
  for (let chars = 0; chars < LONG_TEXT_CHARS; ) {
    const row = JSON.stringify({ id: rows.length, name: `row ${rows.length}`, active: true, tags: ["a", "b"], note: null });
    rows.push(row);
    chars += row.length + 1;
  }
  return `[${rows.join(",")},{"name":"T123-LAST"}]`;
}

test.describe("T123 — Prompts panel Rendered / JSON per box", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("each box toggles on its own and Rendered pretty-prints JSON", async ({ page }) => {
    const resp = await page.request.get(
      `${API_URL}/v1/sessions/${MCP_ACTIVE_SESSION_ID}`,
      { headers: { Authorization: "Bearer tok_dev" } },
    );
    expect(resp.ok(), "session API call must succeed").toBe(true);
    const body = (await resp.json()) as {
      events?: Array<{ id: string; event_type: string; payload?: { stop_reason?: string } | null }>;
    };
    const call = (body.events ?? []).find(
      (e) => e.event_type === "post_call" && e.payload?.stop_reason === "tool_use",
    );
    expect(call, "the seed's prompt_content_post_call must exist").toBeDefined();

    await page.goto(`/events?event=${call!.id}&event_session=${MCP_ACTIVE_SESSION_ID}`);
    const drawer = page.getByTestId("event-detail-drawer");
    await drawer.getByTestId("detail-tab-prompts").click();

    const boxes = ["system", "message-0", "message-1", "message-2", "tool-0", "response"];
    for (const id of boxes) {
      const box = drawer.getByTestId(`prompt-box-${id}`);
      await expect(box).toHaveAttribute("data-view", "rendered");
      // The tabs are named for what they show.
      await expect(drawer.getByTestId(`prompt-box-${id}-rendered`)).toHaveText("Rendered");
      await expect(drawer.getByTestId(`prompt-box-${id}-json`)).toHaveText("JSON");
    }

    // A message whose text is JSON is indented in the Rendered view.
    const jsonMessage = drawer.getByTestId("prompt-box-message-0");
    await expect(jsonMessage.getByTestId("pretty-json")).toContainText('"task": "list the repo"');

    // Content blocks render as text, a tool card and the parsed result,
    // not as a JSON dump.
    const assistant = drawer.getByTestId("prompt-box-message-1");
    await expect(assistant).toContainText("Listing the repository.");
    await expect(assistant.getByTestId("content-block-tool-use")).toContainText("Bash");
    await expect(assistant).not.toContainText('"type"');
    await expect(drawer.getByTestId("prompt-box-message-2").getByTestId("tool-result-parsed")).toContainText(
      "README.md",
    );

    // The JSON view of one box shows the stored message and leaves the rest alone.
    await drawer.getByTestId("prompt-box-message-1-json").click();
    await expect(drawer.getByTestId("prompt-box-message-1")).toHaveAttribute("data-view", "json");
    await expect(drawer.getByTestId("prompt-box-message-1-json-view")).toContainText('"tool_use"');
    await expect(drawer.getByTestId("prompt-box-message-0")).toHaveAttribute("data-view", "rendered");
    await expect(drawer.getByTestId("prompt-box-response")).toHaveAttribute("data-view", "rendered");

    // The JSON view wraps at the box's width instead of scrolling sideways. The
    // tool_result's escaped JSON string (the seed makes it about twice
    // the box's width) is one long line: unwrapped it is wider than the
    // box, wrapped it fits.
    await drawer.getByTestId("prompt-box-message-2-json").click();
    const widths = await drawer.getByTestId("prompt-box-message-2-json-view").evaluate((el) => {
      const pre = el.querySelector("pre")!;
      const wrapped = { scroll: pre.scrollWidth, client: pre.clientWidth };
      const saved = pre.style.cssText;
      pre.style.whiteSpace = "pre";
      pre.style.overflowWrap = "normal";
      const unwrapped = { scroll: pre.scrollWidth, client: pre.clientWidth };
      pre.style.cssText = saved;
      return { wrapped, unwrapped };
    });
    expect(widths.unwrapped.scroll, "the JSON line is long enough to overflow unwrapped").toBeGreaterThan(
      widths.unwrapped.client,
    );
    expect(widths.wrapped.scroll, "the JSON view wraps instead of scrolling sideways").toBeLessThanOrEqual(
      widths.wrapped.client,
    );
    await drawer.getByTestId("prompt-box-message-2-rendered").click();

    await drawer.getByTestId("prompt-box-message-1-rendered").click();
    await expect(drawer.getByTestId("prompt-box-message-1")).toHaveAttribute("data-view", "rendered");
  });

  test("a long text that holds JSON is drawn whole in both views, and the page goes on", async ({ page }) => {
    agent = createPrivateAgent("t123-long-text", 1);
    await startPrivateAgent(page, agent);
    const run = agent.sessionIds[0]!;
    const call = await postPrivatePostCall(page, agent, run, {
      provider: "anthropic",
      model: "claude-sonnet-4-5",
      system: null,
      messages: [{ role: "user", content: longJsonText() }],
      tools: null,
      response: { content: [{ type: "text", text: "Read." }] },
      captured_at: new Date().toISOString(),
    });

    await page.goto(`/events?run=${run}`);
    const drawer = runDrawerOf(page, run);
    await drawer.getByTestId("drawer-tab-prompts").click();
    await drawer.getByTestId(`prompts-row-${call}`).click();
    const box = drawer.getByTestId("prompt-box-message-0");
    await expect(box.getByTestId("pretty-json")).toContainText('"name": "T123-LAST"');

    await box.getByTestId("prompt-box-message-0-json").click();
    await expect(box.getByTestId("prompt-box-message-0-json-view")).toContainText('\\"name\\":\\"T123-LAST\\"');
    await drawer.getByTestId("prompt-box-response-json").click();
    await expect(drawer.getByTestId("prompt-box-response-json-view")).toContainText('"text": "Read."');
  });
});
