import { useCallback, useMemo, useState } from "react";
import { useSearchParams } from "react-router";
import { useFleetStore } from "@/store/fleet";
import { useFleet } from "@/hooks/useFleet";
import { useAgentFamilies, useDrawerAgent } from "@/hooks/useAgentFamilies";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import type { AgentSummary } from "@/lib/types";
import { AgentTable } from "@/components/agents/AgentTable";
import { AgentFacetSidebar } from "@/components/agents/AgentFacetSidebar";
import { ContainedSwimlaneModal } from "@/components/agents/ContainedSwimlaneModal";
import { type AgentFilterState, EMPTY_FILTER, filterParams } from "@/lib/agents-filter";
import { type SortState, toggleSort } from "@/lib/agents-sort";

/** How many agents a page of the table holds at most; a family is never
 *  split, so a page can hold fewer. Each row asks for its own figures,
 *  and fifty rows are more than a screen shows at once. */
const PAGE_SIZE = 50;

/** How long the search box waits after the last key before it asks, as on
 *  the Events page. */
const SEARCH_DEBOUNCE_MS = 300;

/** The most engaged agents first. */
const DEFAULT_SORT: SortState = { column: "state", direction: "desc" };

/**
 * `/agents` route: a one-row-per-agent table with KPI sparklines, a left
 * facet sidebar, search, sort and pagination.
 *
 * The API decides the list (`useAgentFamilies`): search, filters, sort
 * and paging cover every agent of the fleet, and the sidebar counts them
 * all. The rows are read from the fleet store, which holds the listed
 * agents for as long as they are listed, so the live stream patches them.
 *
 * `useFleet()` is called for its side-effects: it holds the page's live
 * stream, and it loads the runs of the last day, which the per-agent
 * swimlane modal opened from a row's STATUS chip draws.
 *
 * A row click opens that agent's drawer by setting the
 * `?agent_drawer=<agent_id>` URL param — the app-level
 * `AgentDrawerHost` reads it and renders the drawer. The status
 * chip opens the per-agent swimlane modal.
 */
export function Agents() {
  useFleet();
  const storeAgents = useFleetStore((s) => s.agents);
  const [searchParams, setSearchParams] = useSearchParams();
  useDrawerAgent(searchParams.get("agent_drawer"));

  const [filter, setFilter] = useState<AgentFilterState>(EMPTY_FILTER);
  const [search, setSearch] = useState("");
  const q = useDebouncedValue(search.trim(), SEARCH_DEBOUNCE_MS);
  const [sort, setSort] = useState<SortState>(DEFAULT_SORT);
  const [modalAgent, setModalAgent] = useState<AgentSummary | null>(null);

  // Another question starts on its first page: the place belongs to the
  // question it was reached on.
  const question = useMemo(
    () => ({
      filters: filterParams(filter),
      q,
      sort: sort.column,
      order: sort.direction,
      limit: PAGE_SIZE,
    }),
    [filter, q, sort],
  );
  const [place, setPlace] = useState({ question, offset: 0 });
  const offset = place.question === question ? place.offset : 0;
  const params = useMemo(() => ({ ...question, offset }), [question, offset]);
  const { listing, loading, error, outdated, update } = useAgentFamilies(params);

  const rows = useMemo(() => {
    const live = new Map(storeAgents.map((a) => [a.agent_id, a]));
    return (listing?.rows ?? []).map((row) => ({
      ...row,
      agent: live.get(row.agent.agent_id) ?? row.agent,
    }));
  }, [listing, storeAgents]);

  // Row click → open the agent drawer via the `?agent_drawer=` URL
  // param. A normal (pushed) navigation so the browser back button
  // closes the drawer.
  const openDrawer = useCallback(
    (agent: AgentSummary) => {
      setSearchParams((prev) => {
        const next = new URLSearchParams(prev);
        next.set("agent_drawer", agent.agent_id);
        return next;
      });
    },
    [setSearchParams],
  );

  const total = listing?.total ?? 0;
  const fleetTotal = listing?.fleetTotal ?? 0;

  return (
    <div
      data-testid="agents-page"
      style={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        background: "var(--bg)",
        overflow: "hidden",
      }}
    >
      {/* Top-of-page free-text search — spans the full page width
          above the facet sidebar + table, with the number of agents
          beside it. */}
      <div
        className="flex items-center gap-3"
        style={{
          borderBottom: "1px solid var(--border)",
          background: "var(--surface)",
          padding: "8px 12px",
        }}
      >
        <input
          data-testid="agents-search-input"
          type="text"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Escape") setSearch("");
          }}
          placeholder="Search agents…"
          aria-label="Search agents"
          style={{
            flex: 1,
            minWidth: 0,
            fontSize: 13,
            padding: "6px 10px",
            borderRadius: 6,
            border: "1px solid var(--border)",
            background: "var(--bg)",
            color: "var(--text)",
            outline: "none",
          }}
        />
        {outdated && !loading && (
          <button
            type="button"
            data-testid="agents-list-update"
            onClick={update}
            title="Agents started or changed their state since this list was loaded. The rows stay where they are until you update it."
            className="shrink-0 cursor-pointer rounded-xs border border-border bg-transparent px-2 py-1 text-[11px] text-text"
          >
            List changed · Update
          </button>
        )}
        <span
          data-testid="agents-count"
          role="status"
          className="shrink-0 font-mono text-[11px] text-(--muted-text)"
        >
          {loading
            ? "Loading…"
            : total === fleetTotal
              ? `${fleetTotal} ${fleetTotal === 1 ? "agent" : "agents"}`
              : `${total} of ${fleetTotal} agents`}
        </span>
      </div>
      <div style={{ display: "flex", flex: 1, overflow: "hidden" }}>
        <AgentFacetSidebar
          facets={listing?.facets ?? {}}
          filter={filter}
          onChange={setFilter}
        />
        <div style={{ flex: 1, overflow: "auto" }}>
          <AgentTable
            rows={rows}
            offset={listing?.offset ?? 0}
            total={total}
            loading={loading}
            error={error}
            sort={sort}
            onSort={(column) => setSort((s) => toggleSort(s, column))}
            onTurnTo={(to) => {
              // The rows on screen are another page's until it lands.
              if (!loading) setPlace({ question, offset: to });
            }}
            onOpenDrawer={openDrawer}
            onOpenSwimlaneModal={setModalAgent}
          />
        </div>
      </div>
      <ContainedSwimlaneModal
        agent={modalAgent}
        onClose={() => setModalAgent(null)}
      />
    </div>
  );
}
