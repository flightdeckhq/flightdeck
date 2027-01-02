/**
 * T220 — In the Events sidebar an agent's name has its row's width, with
 * its badges under it, and the count stands clear of both.
 *
 * Fixture: the seed's agents, whose rows carry the widest badges the
 * sidebar draws, at the sidebar's default width.
 *
 * Theme-agnostic: geometry only, so it runs under both the neon-dark and
 * clean-light theme projects.
 */
import { test, expect } from "@playwright/test";
import { agentIdByName, CODING_AGENT, TRUNCATION_AGENT, waitForInvestigateReady } from "./_fixtures";

/** The gap between the count and what stands left of it. */
const MIN_GAP = 6;

test.describe("T220 — the Events sidebar's agent rows", () => {
  for (const { name, whole } of [
    { name: CODING_AGENT.name, whole: true },
    // Longer than any sidebar: cut, but at the row's width.
    { name: TRUNCATION_AGENT.name, whole: false },
  ]) {
    test(`${whole ? "a name shows whole" : "a name too long for the sidebar takes its width"}, and the count is apart`, async ({
      page,
    }) => {
      const id = await agentIdByName(page, name);
      await page.goto(`/events?from=2020-01-01T00:00:00Z&agent_id=${id}`);
      await waitForInvestigateReady(page);
      const pill = page.getByTestId(`events-facet-pill-agent_id-${id}`);
      await pill.scrollIntoViewIfNeeded();
      const label = pill.getByText(name, { exact: true });
      await expect(label).toBeVisible();

      const at = await pill.evaluate((el, text) => {
        const box = (node: Element) => node.getBoundingClientRect();
        const nameEl = [...el.querySelectorAll("span")].find((s) => s.childElementCount === 0 && s.textContent === text)!;
        const badges = [...el.querySelectorAll('[data-testid^="events-facet-client-type-"], [data-testid^="events-facet-agent-type-"]')];
        const count = el.lastElementChild!;
        return {
          cut: nameEl.scrollWidth > nameEl.clientWidth,
          nameShare: box(nameEl).width / box(el).width,
          gap: box(count).left - Math.max(...[nameEl, ...badges].map((node) => box(node).right)),
          badges: badges.length,
        };
      }, name);
      expect(at.badges).toBe(2);
      expect(at.cut).toBe(!whole);
      if (!whole) expect(at.nameShare).toBeGreaterThan(0.6);
      expect(at.gap).toBeGreaterThanOrEqual(MIN_GAP);
    });
  }
});
