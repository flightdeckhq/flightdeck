/**
 * The browser suite's prefix locators. Some elements carry testids
 * that start with the prefix of the element around them: the cells and
 * labels of an /agents row (`agent-row-name-<id>` in `agent-row-<id>`),
 * and the connector overlay beside its paths
 * (`sub-agent-connector-overlay`). A journey that counts such a prefix
 * alone counts the wrong elements, and can pass with nothing drawn or
 * fail on a larger fleet, so every use must name an attribute only the
 * wanted element has.
 */
import { readdirSync, readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const E2E_DIR = resolve(dirname(fileURLToPath(import.meta.url)), "..", "e2e");

/** A shared prefix, and what narrows it to the element it is meant for. */
const SHARED_PREFIXES = [
  { prefix: "agent-row-", narrowedBy: /^tr\[|\[data-(agent-id|agent-topology|topology)\b/ },
  { prefix: "sub-agent-connector-", narrowedBy: /^path\[|\[data-(hover|child-session-id)\b/ },
];

/** The compound selectors in `source` that match `prefix` and nothing
 *  that narrows it: one element's tag and attributes, up to a space,
 *  the attribute's value in either kind of quote, escaped or not; and
 *  every `getByTestId(/^prefix`, which cannot name a second attribute. */
function looseSelectors(source: string, prefix: string, narrowedBy: RegExp): string[] {
  const compound = new RegExp(
    `[a-z]*(?:\\[[^\\]\\s]+\\])*\\[data-testid\\^=\\\\?["']${prefix}\\\\?["']\\](?:\\[[^\\]\\s]+\\])*`,
    "g",
  );
  const byTestId = new RegExp(`getByTestId\\(\\s*/\\^${prefix}`, "g");
  return [
    ...(source.match(compound) ?? []).filter((selector) => !narrowedBy.test(selector)),
    ...(source.match(byTestId) ?? []),
  ];
}

describe.each(SHARED_PREFIXES)("journeys that select by $prefix", ({ prefix, narrowedBy }) => {
  it("tells a loose selector from a narrowed one", () => {
    const attribute = prefix === "agent-row-" ? "[data-agent-id]" : "[data-hover]";
    for (const quote of ['"', "'", '\\"', "\\'"]) {
      const loose = `[data-testid^=${quote}${prefix}${quote}]`;
      expect(looseSelectors(`page.locator(\`${loose}\`)`, prefix, narrowedBy)).toEqual([loose]);
      expect(looseSelectors(`page.locator(\`${loose}${attribute}\`)`, prefix, narrowedBy)).toEqual([]);
    }
    const byTestId = `getByTestId(/^${prefix}`;
    expect(looseSelectors(`page.${byTestId}/)`, prefix, narrowedBy)).toEqual([byTestId]);
  });

  it("narrow it to one kind of element", () => {
    const files = readdirSync(E2E_DIR).filter((name) => name.endsWith(".ts"));
    expect(files.length).toBeGreaterThan(0);
    const loose = files.flatMap((name) =>
      looseSelectors(readFileSync(join(E2E_DIR, name), "utf8"), prefix, narrowedBy).map(
        (selector) => `${name}: ${selector}`,
      ),
    );
    expect(loose).toEqual([]);
  });
});
