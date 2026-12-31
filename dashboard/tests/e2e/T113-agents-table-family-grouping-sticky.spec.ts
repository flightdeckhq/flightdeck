import { spawnSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import { API_URL } from "./_stack";

/**
 * T113 — /agents family grouping sticks under any sort column.
 *
 * Guarded regression: the /agents table sorted every agent independently by
 * the active column, so a parent and its children scattered
 * whenever the column's per-row values diverged. The fix lives
 * at two layers:
 *
 *   1. ``sortAgentsWithFamilies`` in ``lib/agents-sort.ts``
 *      groups families by the root's sort key and renders
 *      children directly under their parent.
 *   2. ``resolveParents`` combines ``AgentSummary.recent_sessions``
 *      with ``useFleetStore.flavors`` so a busy parent that has
 *      spawned 5+ sessions since starting a sub-agent still
 *      resolves the linkage (the per-agent recent_sessions cap is
 *      5; the fleet flavors view carries the broader
 *      /v1/sessions window).
 *
 * T102 already locks family grouping under the default STATE
 * DESC sort and a single column-toggle (Last seen). T113 extends
 * the surface to STATUS DESC explicitly (the most common operator
 * default), AGENT name in both directions (a textual column: the
 * seeded families' names are neighbours in the alphabet with the
 * parent's first, so only DESC, which puts it last, tells a grouped
 * table from one that sorts each agent on its own), and TOKENS_7D
 * DESC (the column where a busy child would naively sort above its
 * idle parent).
 *
 * Fixture: the canonical seed at ``tests/e2e-fixtures/canonical.json``
 * supplies TWO parents each with TWO children, plus lone agents
 * — matching the brief's seed shape:
 *   * ``e2e-test-crewai-parent`` → ``e2e-test-crewai-researcher``
 *     + ``e2e-test-crewai-writer``
 *   * ``e2e-test-langgraph-parent`` → ``e2e-test-langgraph-research``
 *     + ``e2e-test-langgraph-writer``
 *
 * Independent of the fleet's size: the tests page through the table to
 * each family, wherever the sort puts it among the other agents.
 *
 * Theme-agnostic — assertions read DOM attributes
 * (``data-testid``, ``data-agent-id``, ``data-topology``,
 * ``data-agent-topology``) and agent names only. Runs under both
 * Playwright theme projects per Rule 40c.3.
 */

const SEED_SCRIPT = resolve(
  dirname(fileURLToPath(import.meta.url)),
  "../../../tests/e2e-fixtures/seed.py",
);

const FAMILIES: Array<{
  parent: string;
  children: string[];
}> = [
  {
    parent: "e2e-test-crewai-parent",
    children: ["e2e-test-crewai-researcher", "e2e-test-crewai-writer"],
  },
  {
    parent: "e2e-test-langgraph-parent",
    children: ["e2e-test-langgraph-research", "e2e-test-langgraph-writer"],
  },
];

/** The page loads the 200 agents seen most recently (``store/fleet.ts``).
 *  The seed's keep-alive keeps the parents among them, but not the
 *  children, whose runs are closed. A child past this place in that order
 *  is moved up before the tests; the places left are room for the agents
 *  that specs running beside this one start meanwhile. */
const SAFE_ROSTER_PLACES = 150;

/** How long a family may take to show: the roster's load and one summary
 *  per agent, which a KPI column sorts by, on a stack busy with parallel
 *  specs. */
const FIND_FAMILY_TIMEOUT_MS = 15_000;

/** A family as the table shows it at one moment. */
interface FamilyReading {
  /** The parent row's ``data-agent-topology``. */
  agentTopology: string | null;
  /** The parent row's ``data-topology``. */
  rowTopology: string | null;
  /** The names in the rows directly under the parent's that carry
   *  ``data-topology="child"`` (the rendering-layout-topology stamp
   *  ``AgentTableRow`` sets only on a row in
   *  ``deriveFamilyDescendantSet``'s output), up to the first row that
   *  does not. Empty when the family is broken. */
  childrenBelow: string[];
}

/** Read the family of ``parentName`` in one evaluation, so its rows
 *  belong to the same render; null when its parent is not on the page of
 *  the table that is showing. Only rows the user can see count. */
async function readFamily(page: Page, parentName: string): Promise<FamilyReading | null> {
  return page.evaluate((name) => {
    const nameIn = (row: Element) =>
      row.querySelector('[data-testid^="agent-row-name-"]')?.textContent?.trim() ?? "";
    const parent = [
      ...document.querySelectorAll('[data-testid^="agent-row-"][data-agent-id]'),
    ].find((row) => nameIn(row) === name && row.checkVisibility());
    if (!parent) return null;
    const childrenBelow: string[] = [];
    let row = parent.nextElementSibling;
    while (row?.getAttribute("data-topology") === "child") {
      if (row.checkVisibility()) childrenBelow.push(nameIn(row));
      row = row.nextElementSibling;
    }
    return {
      agentTopology: parent.getAttribute("data-agent-topology"),
      rowTopology: parent.getAttribute("data-topology"),
      childrenBelow,
    };
  }, parentName);
}

/** Turn the table's page with ``button`` and wait until the footer counts
 *  other rows; false when there is no such page. A table that fits one
 *  page has no footer. */
async function turnPage(page: Page, button: "prev" | "next"): Promise<boolean> {
  const turn = page.getByTestId(`agent-table-page-${button}`);
  if (!(await turn.isVisible()) || !(await turn.isEnabled())) return false;
  const counts = page.getByTestId("agent-table-pagination-counts");
  const before = (await counts.textContent()) ?? "";
  await turn.click();
  await expect(counts).not.toHaveText(before);
  return true;
}

/** Page through the table from its first page to the one that holds
 *  ``parentName``, whichever that is on this fleet, and read its family
 *  there: pagination never splits a family. The list stays whole, since
 *  one narrowed to the family would show it contiguous under any sort.
 *  Retried, because a KPI column goes on moving rows between pages while
 *  the summaries it sorts by arrive. */
async function findFamily(page: Page, parentName: string): Promise<FamilyReading> {
  let family: FamilyReading | null = null;
  await expect
    .poll(
      async () => {
        while (await turnPage(page, "prev")) {
          // Back to the first page.
        }
        do {
          family = await readFamily(page, parentName);
        } while (family === null && (await turnPage(page, "next")));
        return family;
      },
      {
        timeout: FIND_FAMILY_TIMEOUT_MS,
        message: `${parentName} is on a page of the table`,
      },
    )
    .not.toBeNull();
  return family!;
}

async function assertFamilyContiguous(
  page: Page,
  family: { parent: string; children: string[] },
): Promise<void> {
  const { childrenBelow } = await findFamily(page, family.parent);
  // Exactly the family's children: none missing, and no other row
  // between them and their parent. Their order depends on the active
  // sort column's per-child values, so both sides are sorted.
  expect(
    [...childrenBelow].sort(),
    `the rows directly under ${family.parent}`,
  ).toEqual([...family.children].sort());
}

/** The families' children that are not among the ``SAFE_ROSTER_PLACES``
 *  agents seen most recently. */
async function childrenOffRoster(request: APIRequestContext): Promise<string[]> {
  const resp = await request.get(`${API_URL}/v1/fleet?page=1&per_page=${SAFE_ROSTER_PLACES}`);
  expect(resp.ok(), `the fleet answers (HTTP ${resp.status()})`).toBe(true);
  const { agents } = (await resp.json()) as { agents: { agent_name: string }[] };
  const recent = new Set(agents.map((a) => a.agent_name));
  return FAMILIES.flatMap(({ children }) => children).filter((name) => !recent.has(name));
}

test.beforeAll(async ({ request }) => {
  if ((await childrenOffRoster(request)).length === 0) return;
  // The seed's own pass for the closed sub-agent fixtures, which T56 runs
  // too: it dates their agents' last signal now. The script only warns
  // and exits 0 when its SQL fails, so the roster, not the exit code,
  // says whether it worked; what it printed goes into the failure.
  const refresh = spawnSync(
    process.env.PYTHON ?? "python3",
    [SEED_SCRIPT, "--refresh-subagent-events"],
    { encoding: "utf8" },
  );
  const printed = [refresh.error?.message, refresh.stderr, refresh.stdout].filter(Boolean).join("\n");
  expect(
    await childrenOffRoster(request),
    `seed.py --refresh-subagent-events (exit code ${refresh.status}) did not bring these ` +
      `sub-agents among the ${SAFE_ROSTER_PLACES} agents seen most recently, so the Agents ` +
      `page may not load them. It printed:\n${printed}`,
  ).toEqual([]);
});

test.describe("T113 — /agents family grouping sticks under any sort", () => {
  test("STATUS DESC: both seeded families stay contiguous under their parent", async ({
    page,
  }) => {
    await page.goto("/agents");
    // STATUS is the default sort; click once to make the
    // direction explicit (the test should not rely on default
    // state). The toggle on the active column flips ASC → DESC
    // or DESC → ASC; the default is DESC so a single click would
    // flip to ASC. To force DESC explicitly, click twice if the
    // current direction is ASC.
    const statusHead = page.locator('[data-testid="agent-table-th-state"]');
    await expect(statusHead).toBeVisible({ timeout: 10_000 });
    // Ensure DESC: poll the data-sort-direction attribute until
    // it reads "desc"; click the header up to twice to flip into
    // the right state (clicks beyond that are unnecessary because
    // the toggle has only two states once active).
    await expect
      .poll(
        async () => {
          const dir = await statusHead.getAttribute("data-sort-direction");
          if (dir === "desc") return "desc";
          await statusHead.click();
          return statusHead.getAttribute("data-sort-direction");
        },
        { timeout: 5_000 },
      )
      .toBe("desc");

    for (const family of FAMILIES) {
      await assertFamilyContiguous(page, family);
    }
  });

  test("AGENT name ASC and DESC: both seeded families stay contiguous under their parent", async ({
    page,
  }) => {
    await page.goto("/agents");
    const nameHead = page.locator('[data-testid="agent-table-th-agent_name"]');
    await expect(nameHead).toBeVisible({ timeout: 10_000 });
    // AGENT name defaults to ASC on first click (the column's
    // default direction is ASC per ``defaultDirection`` in
    // agents-sort.ts). Click once to activate ASC; if it's
    // already active under some prior state, the poll below
    // settles on ASC explicitly.
    await expect
      .poll(
        async () => {
          const active =
            (await nameHead.getAttribute("data-sort-active")) === "true";
          const dir = await nameHead.getAttribute("data-sort-direction");
          if (active && dir === "asc") return "asc";
          await nameHead.click();
          return nameHead.getAttribute("data-sort-direction");
        },
        { timeout: 5_000 },
      )
      .toBe("asc");

    for (const family of FAMILIES) {
      await assertFamilyContiguous(page, family);
    }

    // DESC is the direction that fails when each agent sorts on its own:
    // the parent's name would then come below its children's.
    await nameHead.click();
    await expect(nameHead).toHaveAttribute("data-sort-direction", "desc");
    for (const family of FAMILIES) {
      await assertFamilyContiguous(page, family);
    }
  });

  test("TOKENS_7D DESC: families stay contiguous even when a child has higher tokens than its parent", async ({
    page,
  }) => {
    await page.goto("/agents");
    const tokensHead = page.locator('[data-testid="agent-table-th-tokens_7d"]');
    await expect(tokensHead).toBeVisible({ timeout: 10_000 });
    // TOKENS_7D defaults to DESC on activation (numeric column).
    // Activate it, wait for the table to report it, and only then
    // flip the direction if it landed on ASC: clicking on every poll
    // tick could toggle past DESC again before the re-render landed.
    if ((await tokensHead.getAttribute("data-sort-active")) !== "true") {
      await tokensHead.click();
    }
    await expect(tokensHead).toHaveAttribute("data-sort-active", "true");
    if ((await tokensHead.getAttribute("data-sort-direction")) !== "desc") {
      await tokensHead.click();
    }
    await expect(tokensHead).toHaveAttribute("data-sort-direction", "desc");

    for (const family of FAMILIES) {
      await assertFamilyContiguous(page, family);
    }
  });

  test("parent rows DO NOT carry data-topology='child' under any sort", async ({
    page,
  }) => {
    // The ``data-topology="child"`` stamp is the rendering-layout
    // topology — only set on rows that render as a descendant of
    // a parent above them in the table. Parents themselves must
    // never carry it; if they did, a parent row would itself
    // pick up the 28-px indent rule and the visual hierarchy
    // would collapse. Asserted under STATUS DESC since that's
    // the page's default sort.
    await page.goto("/agents");
    for (const family of FAMILIES) {
      const reading = await findFamily(page, family.parent);
      expect(reading.agentTopology).toBe("parent");
      expect(reading.rowTopology).toBeNull();
    }
  });
});
