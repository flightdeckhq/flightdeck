import { useCallback, useMemo, useState } from "react";
import { useSearchParams } from "react-router";
import { useFleetStore } from "@/store/fleet";
import { useFleet } from "@/hooks/useFleet";
import type { AgentSummary } from "@/lib/types";
import { AgentTable } from "@/components/agents/AgentTable";
import { AgentFacetSidebar } from "@/components/agents/AgentFacetSidebar";
import { ContainedSwimlaneModal } from "@/components/agents/ContainedSwimlaneModal";
import { useAgentSummaries } from "@/hooks/useAgentSummary";
import {
  type AgentFilterState,
  EMPTY_FILTER,
  filterAgents,
} from "@/lib/agents-filter";

/**
 * `/agents` route. SentinelOne-grade one-row-per-agent table with
 * KPI sparklines, a left facet sidebar, sort, and pagination.
 *
 * Reads the fleet roster from the shared `useFleetStore`; calls
 * `useFleet()` for its side-effects: it loads the roster when the
 * page mounts (a direct visit included), and its WebSocket
 * subscription is live on this page, so the per-agent swimlane
 * modal opened from a row's STATUS chip receives live event ticks
 * via the store's `lastEvent` selector. Without that subscription a
 * direct deep-link to `/agents` (no prior `/fleet` visit) would
 * leave `lastEvent` null and the modal's feed would never tick.
 *
 * A row click opens that agent's drawer by setting the
 * `?agent_drawer=<agent_id>` URL param — the app-level
 * `AgentDrawerHost` reads it and renders the drawer. The status
 * chip opens the per-agent swimlane modal.
 */
export function Agents() {
  // Side-effects only — the modal's feed reads from
  // ``useFleetStore.lastEvent``, not from this hook's return.
  // useFleet loads the roster on mount, so the page starts no load
  // of its own: one keyed on an empty roster would load again each
  // time a load ended empty or failed. useFleet is per-page;
  // navigation cleanly tears down its WS.
  useFleet();
  const agents = useFleetStore((s) => s.agents);
  const [, setSearchParams] = useSearchParams();

  const [filter, setFilter] = useState<AgentFilterState>(EMPTY_FILTER);
  const [modalAgent, setModalAgent] = useState<AgentSummary | null>(null);

  const filtered = useMemo(
    () => filterAgents(agents, filter),
    [agents, filter],
  );

  // Per-agent KPI summaries, keyed by agent_id. `useAgentSummaries`
  // shares the same module-level cache the per-row `useAgentSummary`
  // hook reads, so each agent is fetched at most once regardless of
  // how many components subscribe. The map drives the KPI sort
  // columns (tokens / latency / errors / cost) — without it the
  // sort comparator falls back to zero for every row and those
  // columns never reorder. The fetch set is the FILTERED agents so
  // chips narrowing the view also narrow the fetch fan-out.
  const agentIds = useMemo(
    () => filtered.map((a) => a.agent_id),
    [filtered],
  );
  const summariesByAgentId = useAgentSummaries(agentIds, {
    period: "7d",
    bucket: "day",
  });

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
          above the facet sidebar + table. Client-side filter (the
          /agents roster is O(100s) of rows at most). */}
      <div
        style={{
          borderBottom: "1px solid var(--border)",
          background: "var(--surface)",
          padding: "8px 12px",
        }}
      >
        <input
          data-testid="agents-search-input"
          type="text"
          value={filter.search}
          onChange={(e) => setFilter({ ...filter, search: e.target.value })}
          onKeyDown={(e) => {
            if (e.key === "Escape") setFilter({ ...filter, search: "" });
          }}
          placeholder="Search agents…"
          aria-label="Search agents"
          style={{
            width: "100%",
            fontSize: 13,
            padding: "6px 10px",
            borderRadius: 6,
            border: "1px solid var(--border)",
            background: "var(--bg)",
            color: "var(--text)",
            outline: "none",
          }}
        />
      </div>
      <div style={{ display: "flex", flex: 1, overflow: "hidden" }}>
        <AgentFacetSidebar
          agents={agents}
          filter={filter}
          onChange={setFilter}
        />
        <div style={{ flex: 1, overflow: "auto" }}>
          <AgentTable
            agents={filtered}
            summariesByAgentId={summariesByAgentId}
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
