import type { ComponentProps } from "react";
import { describe, it, expect, vi } from "vitest";
import { cleanup, render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { AgentTable } from "@/components/agents/AgentTable";
import { ClientType } from "@/lib/agent-identity";
import type { SortState } from "@/lib/agents-sort";
import type { AgentSummary, AgentSummaryResponse } from "@/lib/types";
import { __resetAgentSummaryCacheForTests } from "@/hooks/useAgentSummary";

// The row reaches into the per-agent summary fetch via
// useAgentSummary. The HTTP path uses fetchJson with an
// AbortController; jsdom's polyfilled fetch rejects that
// AbortSignal shape with an unhelpful "Expected an instance of
// AbortSignal" error, so we stub fetchAgentSummary directly.
vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    fetchAgentSummary: vi.fn(
      async (agentId: string): Promise<AgentSummaryResponse> => ({
        agent_id: agentId,
        period: "7d",
        bucket: "day",
        totals: {
          tokens: 0,
          errors: 0,
          sessions: 0,
          cost_usd: 0,
          latency_p50_ms: 0,
          latency_p95_ms: 0,
        },
        series: [],
      }),
    ),
  };
});

function mkAgent(over: Partial<AgentSummary> = {}): AgentSummary {
  return {
    agent_id: over.agent_id ?? "agent-1",
    agent_name: over.agent_name ?? "agent-1",
    agent_type: "coding",
    client_type: ClientType.ClaudeCode,
    user: "u",
    hostname: "h",
    first_seen_at: "2026-05-01T00:00:00Z",
    last_seen_at: "2026-05-14T12:00:00Z",
    total_sessions: 1,
    total_tokens: 100,
    state: "active",
    topology: "lone",
    ...over,
  };
}

const SORT: SortState = { column: "state", direction: "desc" };

/** The table over ``agents``, each the head of its own family unless
 *  ``props`` says otherwise. */
function renderTable(agents: AgentSummary[], props: Partial<ComponentProps<typeof AgentTable>> = {}) {
  __resetAgentSummaryCacheForTests();
  const handlers = { onSort: vi.fn(), onTurnTo: vi.fn(), onOpenDrawer: vi.fn(), onOpenSwimlaneModal: vi.fn() };
  render(
    <MemoryRouter>
      <AgentTable
        rows={agents.map((agent) => ({ agent, rootId: null }))}
        offset={0}
        total={agents.length}
        loading={false}
        error={null}
        sort={SORT}
        {...handlers}
        {...props}
      />
    </MemoryRouter>,
  );
  return handlers;
}

describe("AgentTable", () => {
  it("renders every locked column header", () => {
    renderTable([mkAgent()]);
    expect(screen.getByTestId("agent-table-th-agent_name")).toBeInTheDocument();
    expect(screen.getByTestId("agent-table-th-topology")).toBeInTheDocument();
    expect(screen.getByTestId("agent-table-th-tokens_7d")).toBeInTheDocument();
    expect(screen.getByTestId("agent-table-th-latency_p95_7d")).toBeInTheDocument();
    expect(screen.getByTestId("agent-table-th-errors_7d")).toBeInTheDocument();
    expect(screen.getByTestId("agent-table-th-sessions_7d")).toBeInTheDocument();
    expect(screen.getByTestId("agent-table-th-cost_usd_7d")).toBeInTheDocument();
    expect(screen.getByTestId("agent-table-th-last_seen_at")).toBeInTheDocument();
    expect(screen.getByTestId("agent-table-th-state")).toBeInTheDocument();
  });

  it("renders a row per agent", () => {
    const agents = [
      mkAgent({ agent_id: "a-1" }),
      mkAgent({ agent_id: "a-2" }),
      mkAgent({ agent_id: "a-3" }),
    ];
    renderTable(agents);
    expect(screen.getByTestId("agent-row-a-1")).toBeInTheDocument();
    expect(screen.getByTestId("agent-row-a-2")).toBeInTheDocument();
    expect(screen.getByTestId("agent-row-a-3")).toBeInTheDocument();
  });

  it("renders the empty placeholder when no agents match", () => {
    renderTable([]);
    expect(screen.getByTestId("agent-table-empty")).toBeInTheDocument();
  });

  it("renders the rows in the order given, a family's sub-agents marked as such", () => {
    const [parent, child] = [mkAgent({ agent_id: "z-parent" }), mkAgent({ agent_id: "a-child" })];
    renderTable([], {
      rows: [
        { agent: parent, rootId: null },
        { agent: child, rootId: "z-parent" },
      ],
      total: 2,
    });
    expect(
      screen.getAllByTestId(/^agent-row-[az]-\w+$/).map((row) => [row.dataset.agentId, row.dataset.topology]),
    ).toEqual([
      ["z-parent", undefined],
      ["a-child", "child"],
    ]);
  });

  it("says that it is loading, and why a request failed, above the rows it still has", () => {
    renderTable([], { loading: true });
    expect(screen.getByTestId("agent-table-loading")).toHaveTextContent("Loading agents…");
    expect(screen.queryByTestId("agent-table-empty")).toBeNull();
    cleanup();

    renderTable([], { error: "the database is away" });
    expect(screen.getByTestId("agent-table-error")).toHaveTextContent("the database is away");
    expect(screen.queryByTestId("agent-table-empty")).toBeNull();
    cleanup();

    renderTable([mkAgent()], { error: "the database is away" });
    expect(screen.getByTestId("agent-table-error")).toBeInTheDocument();
    expect(screen.getByTestId("agent-row-agent-1")).toBeInTheDocument();
  });

  it("marks the sorted column and asks for the one clicked, or chosen with the keyboard", () => {
    const { onSort } = renderTable([mkAgent()], { sort: { column: "tokens_7d", direction: "asc" } });
    const tokens = screen.getByTestId("agent-table-th-tokens_7d");
    expect(tokens).toHaveAttribute("aria-sort", "ascending");
    expect(screen.getByTestId("agent-table-th-state")).toHaveAttribute("aria-sort", "none");
    fireEvent.click(tokens);
    fireEvent.keyDown(screen.getByTestId("agent-table-th-agent_name"), { key: "Enter" });
    expect(onSort.mock.calls).toEqual([["tokens_7d"], ["agent_name"]]);
  });

  it("has no pagination when every agent that matches is on the page", () => {
    renderTable([mkAgent()]);
    expect(screen.queryByTestId("agent-table-pagination")).toBeNull();
  });

  it("says which agents the page holds, and turns to the page before and after it", () => {
    const agents = Array.from({ length: 3 }, (_, i) => mkAgent({ agent_id: `a-${i}` }));
    const { onTurnTo } = renderTable(agents, { offset: 48, total: 120 });
    expect(screen.getByTestId("agent-table-pagination-counts")).toHaveTextContent("49-51 of 120");
    fireEvent.click(screen.getByTestId("agent-table-page-prev"));
    fireEvent.click(screen.getByTestId("agent-table-page-next"));
    // The agent before the page's first, and the one after its last.
    expect(onTurnTo.mock.calls).toEqual([[47], [51]]);
    cleanup();

    renderTable(agents, { offset: 117, total: 120 });
    expect(screen.getByTestId("agent-table-page-next")).toBeDisabled();
    expect(screen.getByTestId("agent-table-page-prev")).toBeEnabled();
    cleanup();

    renderTable(agents, { offset: 0, total: 120 });
    expect(screen.getByTestId("agent-table-page-prev")).toBeDisabled();
  });
});
