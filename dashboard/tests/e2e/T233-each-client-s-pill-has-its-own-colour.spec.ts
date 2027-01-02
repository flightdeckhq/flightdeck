/**
 * T233 — Claude Agent SDK, OpenCode and OpenTelemetry agents have a client
 * pill of their own colour, apart from Claude Code's, the sensor's and each
 * other's, and its label reads over its tint.
 *
 * Fixture: none of its own. The Agents page's reads of its list are answered
 * with a client filter that holds the five types (``page.route``): an agent
 * of a type the seed has none of, stored on the stack, would be in the
 * filter that T122 reads.
 *
 * Theme-agnostic: the colours are compared with each other and with what is
 * painted behind them, so it runs under both the neon-dark and clean-light
 * theme projects.
 */
import { test, expect, type Locator } from "@playwright/test";

const CLIENTS = ["claude_code", "flightdeck_sensor", "claude_agent_sdk", "opencode", "otlp"] as const;
/** The types whose pill colour this is about. */
const NEW = new Set<string>(["claude_agent_sdk", "opencode", "otlp"]);
/** WCAG 2's minimum ratio for normal-size text (AA). */
const AA_NORMAL_TEXT = 4.5;

/** A pill's label colour and its contrast with what is behind it, painted on
 *  a canvas so the browser resolves every colour. */
async function paintOf(pill: Locator): Promise<{ colour: string; contrast: number }> {
  return pill.evaluate((el) => {
    const ctx = document.createElement("canvas").getContext("2d", { willReadFrequently: true })!;
    const pixel = () => [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3) as [number, number, number];
    const paint = (colour: string) => {
      ctx.fillStyle = colour;
      ctx.fillRect(0, 0, 1, 1);
    };
    const luminance = () => {
      const [r, g, b] = pixel().map((v) => (v / 255 <= 0.03928 ? v / 255 / 12.92 : ((v / 255 + 0.055) / 1.055) ** 2.4)) as [number, number, number];
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    const layers: string[] = [];
    for (let e: Element | null = el; e; e = e.parentElement) layers.unshift(getComputedStyle(e).backgroundColor);
    layers.forEach(paint);
    const behind = luminance();
    paint(getComputedStyle(el).color);
    const text = luminance();
    return { colour: pixel().join(","), contrast: (Math.max(behind, text) + 0.05) / (Math.min(behind, text) + 0.05) };
  });
}

test.describe("T233 — client pills", () => {
  test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: "ignoreErrors" });
  });

  test("each client that sends events has a colour of its own, and the new ones read", async ({ page }) => {
    await page.route(/\/api\/v1\/agents\/families\?/, async (route) => {
      const response = await route.fetch();
      const body = (await response.json()) as { facets: Record<string, { values: { value: string; count: number }[] }> };
      body.facets.client_type!.values = CLIENTS.map((value) => ({ value, count: 1 }));
      await route.fulfill({ response, json: body });
    });
    await page.goto("/agents");

    const colours = new Map<string, string>();
    for (const client of CLIENTS) {
      const pill = page.getByTestId(`agent-facet-icon-client_type-${client}`);
      await expect(pill).toBeVisible();
      const { colour, contrast } = await paintOf(pill);
      colours.set(client, colour);
      if (NEW.has(client)) expect(contrast, `the ${client} pill's contrast`).toBeGreaterThanOrEqual(AA_NORMAL_TEXT);
    }
    expect(new Set(colours.values()).size, JSON.stringify([...colours])).toBe(CLIENTS.length);
  });
});
