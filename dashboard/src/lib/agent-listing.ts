import type { AgentFacet, AgentFamiliesResponse, AgentSummary } from "@/lib/types";

/** One row of the Agents table. */
export interface ListedAgent {
  agent: AgentSummary;
  /** The agent that heads the row's family, null on the head itself. */
  rootId: string | null;
}

/** The page of the listing on screen. */
export interface AgentListing {
  rows: ListedAgent[];
  /** Members of the rows' families that the filters left out. */
  relatives: AgentSummary[];
  /** The place of the first row among all that match. */
  offset: number;
  total: number;
  fleetTotal: number;
  facets: Record<string, AgentFacet>;
}

export function listingOf(answer: AgentFamiliesResponse): AgentListing {
  return {
    rows: answer.agents.map(({ root_agent_id, ...agent }) => ({
      agent,
      rootId: root_agent_id ?? null,
    })),
    relatives: answer.relatives,
    offset: answer.offset,
    total: answer.total,
    fleetTotal: answer.fleet_total,
    facets: answer.facets,
  };
}

/** The rows cut into families, by the head's id, in their order. */
function familiesOf(rows: ListedAgent[]): Map<string, ListedAgent[]> {
  const families = new Map<string, ListedAgent[]>();
  for (const row of rows) {
    const head = row.rootId ?? row.agent.agent_id;
    const family = families.get(head);
    if (family) family.push(row);
    else families.set(head, [row]);
  }
  return families;
}

const idOf = (row: ListedAgent) => row.agent.agent_id;

/**
 * The listing on screen brought up to date with a later answer to the same
 * question, without moving what the user is looking at: every row that
 * stays keeps its place, whatever the sort would say now.
 *
 * A new sub-agent joins its family, after the members already there. What
 * else changes depends on whether the answer is the whole list. If it is,
 * an agent missing from it no longer matches and leaves, and a new family
 * comes in at its sorted place among those that stay. If it is one page of
 * several, a family missing from it may just have moved to another page,
 * and a new one would push the rest: the rows stay as they are. With no
 * row on screen there is nothing to keep in place, and the answer is taken
 * as it is.
 *
 * ``outdated`` says whether the answer's own rows, in their order, are
 * others than the ones returned.
 */
export function mergeListing(
  shown: AgentListing,
  answer: AgentListing,
): { listing: AgentListing; outdated: boolean } {
  if (shown.rows.length === 0) return { listing: answer, outdated: false };
  const whole = answer.rows.length === answer.total;
  const fresh = familiesOf(answer.rows);
  const kept = familiesOf(shown.rows);
  const updated = (head: string): ListedAgent[] => {
    const members = new Map(fresh.get(head)!.map((row) => [idOf(row), row]));
    const staying = kept.get(head)!.flatMap((row) => members.get(idOf(row)) ?? []);
    return [...staying, ...[...members.values()].filter((row) => !staying.includes(row))];
  };

  // The families that stay, each as the list of its rows.
  const families: ListedAgent[][] = [];
  const placed = new Set(
    [...fresh].filter(([head]) => kept.has(head)).flatMap(([, rows]) => rows.map(idOf)),
  );
  for (const [head, rows] of kept) {
    if (fresh.has(head)) families.push(updated(head));
    else if (!whole) {
      // An agent that joined another family on screen is listed there.
      const rest = rows.filter((row) => !placed.has(idOf(row)));
      if (rest.length > 0) families.push(rest);
    }
  }
  if (whole) {
    let after = -1;
    for (const [head, rows] of fresh) {
      const at = families.findIndex((family) => idOf(family[0]!) === head);
      if (at >= 0) {
        after = at;
        continue;
      }
      after += 1;
      families.splice(after, 0, rows);
    }
  }

  const rows = families.flat();
  const rowIds = new Set(rows.map(idOf));
  const relatives = new Map(
    [...(whole ? [] : shown.relatives), ...answer.relatives]
      .filter((a) => !rowIds.has(a.agent_id))
      .map((a) => [a.agent_id, a]),
  );
  return {
    listing: {
      ...answer,
      rows,
      relatives: [...relatives.values()],
      offset: whole ? answer.offset : shown.offset,
    },
    outdated:
      rows.length !== answer.rows.length ||
      rows.some((row, i) => idOf(row) !== idOf(answer.rows[i]!)) ||
      // The same rows at another place.
      (!whole && shown.offset !== answer.offset),
  };
}
