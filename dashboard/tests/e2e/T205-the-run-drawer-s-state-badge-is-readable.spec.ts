/**
 * T205 — The run drawer's state badge reads in every state.
 *
 * Fixture: an agent of this spec run's own (``createPrivateAgent``) with
 * one run. The page's reads of the run are answered with each state in
 * turn (``page.route``), since a run cannot be put into every one of
 * them on demand.
 *
 * Theme-agnostic: the label's contrast with what is painted behind it,
 * whatever the colours are, so it runs under both the neon-dark and
 * clean-light theme projects.
 */
import { test, expect, type Locator } from "@playwright/test";
import {
  createPrivateAgent,
  endPrivateAgent,
  runDrawerOf,
  startPrivateAgent,
  type PrivateAgent,
} from "./_fixtures";

const STATES = ["active", "idle", "stale", "closed", "lost"] as const;
/** WCAG 2's minimum ratio for normal-size text (AA). */
const AA_NORMAL_TEXT = 4.5;

/** The WCAG contrast of an element's text over the backgrounds behind
 *  it, painted on a canvas so the browser resolves every colour. */
async function contrastOf(badge: Locator): Promise<number> {
  return badge.evaluate((el) => {
    const ctx = document.createElement("canvas").getContext("2d", { willReadFrequently: true })!;
    const layers: string[] = [];
    for (let e: Element | null = el; e; e = e.parentElement) layers.unshift(getComputedStyle(e).backgroundColor);
    const paint = (colour: string) => {
      ctx.fillStyle = colour;
      ctx.fillRect(0, 0, 1, 1);
    };
    const luminance = () => {
      const [r, g, b] = [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3).map((v) => {
        const s = v / 255;
        return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
      }) as [number, number, number];
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    layers.forEach(paint);
    const behind = luminance();
    paint(getComputedStyle(el).color);
    const text = luminance();
    return (Math.max(behind, text) + 0.05) / (Math.min(behind, text) + 0.05);
  });
}

test.describe("T205 — the run drawer's state badge", () => {
  let agent: PrivateAgent | undefined;

  test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: "ignoreErrors" });
    if (agent) await endPrivateAgent(page, agent);
    agent = undefined;
  });

  test("reads over its background in every state", async ({ page }) => {
    agent = createPrivateAgent("t205-badge", 1);
    const run = agent.sessionIds[0]!;
    await startPrivateAgent(page, agent);
    let shown: string = STATES[0];
    await page.route(`**/v1/sessions/${run}?*`, async (route) => {
      const response = await route.fetch();
      const body = (await response.json()) as { session: { state: string } };
      body.session.state = shown;
      await route.fulfill({ response, json: body });
    });

    for (const state of STATES) {
      shown = state;
      await page.goto(`/events?agent_id=${agent.agentId}&run=${run}`);
      const badge = runDrawerOf(page, run).getByTestId("session-drawer-state");
      await expect(badge).toHaveText(state);
      expect(await contrastOf(badge), `the ${state} badge's contrast`).toBeGreaterThanOrEqual(AA_NORMAL_TEXT);
    }
  });
});
