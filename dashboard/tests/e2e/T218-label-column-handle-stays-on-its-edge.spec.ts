/**
 * T218 — On a window narrow enough that the Fleet swimlane scrolls
 * sideways, the handle that resizes the label column sits on the
 * column's right edge, and dragging that edge resizes the column.
 *
 * At 1440 px the swimlane is wider than its view, and the page opens
 * scrolled to "now". The label column stays at the left of the view
 * (it is sticky), so the handle has to stay with it at every scroll
 * position, not with the content that moves under it.
 *
 * Theme-agnostic: geometry and hit tests only, so it runs under both the
 * neon-dark and clean-light theme projects.
 */
import { test, expect, type Page } from "@playwright/test";
import { waitForFleetReady } from "./_fixtures";

/** A window on which the default columns do not fit, so the swimlane
 *  scrolls sideways. */
const NARROW = { width: 1440, height: 900 };
/** How far the edge is dragged to the left, in pixels. */
const DRAG = 80;
/** Sub-pixel rounding of the two boxes. */
const ROUNDING = 1;

interface Edge {
  scrollLeft: number;
  /** The label column's right edge and the handle's centre. */
  edge: number;
  handle: number;
  /** Halfway down the swimlane's view. */
  y: number;
  /** What the pointer would hit on the edge, by test id. */
  hit: string | null;
}

function readEdge(page: Page): Promise<Edge> {
  return page.evaluate(() => {
    const box = (selector: string) => document.querySelector(selector)!.getBoundingClientRect();
    const view = document.querySelector('[data-testid="fleet-main-scroll"]')!;
    const handle = box('[data-testid="left-panel-resize-handle"]');
    const edge = box('[data-timeline-axis-label="true"]').right;
    const shown = view.getBoundingClientRect();
    const y = shown.top + shown.height / 2;
    return {
      scrollLeft: view.scrollLeft,
      edge,
      handle: handle.left + handle.width / 2,
      y,
      hit: document.elementFromPoint(edge, y)?.getAttribute("data-testid") ?? null,
    };
  });
}

async function expectOnEdge(page: Page): Promise<Edge> {
  await expect
    .poll(async () => {
      const at = await readEdge(page);
      return { onEdge: Math.abs(at.handle - at.edge) <= ROUNDING, hit: at.hit };
    })
    .toEqual({ onEdge: true, hit: "left-panel-resize-handle" });
  return readEdge(page);
}

test.describe("T218 — the label column's resize handle", () => {
  test("sits on the column's edge while the swimlane is scrolled, and drags it", async ({ page }) => {
    await page.setViewportSize(NARROW);
    await page.goto("/");
    await waitForFleetReady(page);
    await expect.poll(async () => (await readEdge(page)).scrollLeft).toBeGreaterThan(0);

    const before = await expectOnEdge(page);

    await page.mouse.move(before.edge, before.y);
    await page.mouse.down();
    await page.mouse.move(before.edge - DRAG, before.y, { steps: 4 });
    await page.mouse.up();
    await expect
      .poll(async () => Math.round((await readEdge(page)).edge))
      .toBe(Math.round(before.edge - DRAG));
    await expectOnEdge(page);

    await page.getByTestId("fleet-main-scroll").evaluate((el) => {
      el.scrollLeft = 0;
    });
    await expect.poll(async () => (await readEdge(page)).scrollLeft).toBe(0);
    await expectOnEdge(page);
  });
});
