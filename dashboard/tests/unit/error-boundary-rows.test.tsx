import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { AgentDrawerEventsTab } from "@/components/agents/AgentDrawerEventsTab";
import { AgentDrawerRunsTab } from "@/components/agents/AgentDrawerRunsTab";
import { AgentTable } from "@/components/agents/AgentTable";
import { FleetPanel } from "@/components/fleet/FleetPanel";
import { LiveFeed } from "@/components/fleet/LiveFeed";
import { CommandPalette } from "@/components/search/CommandPalette";
import { Timeline } from "@/components/timeline/Timeline";
import { logRenderError } from "@/components/ui/error-boundary";
import type { AgentSummary, FeedEvent, FlavorSummary, SearchResults } from "@/lib/types";

// The lists that draw one client-sent record per row: a record that cannot
// be drawn (an object where a text belongs, or, in the swimlane, a circle
// that throws) costs its row. The Events
// table's rows are in error-boundary-pages.test.tsx, the run drawer's in
// error-boundary-drawers.test.tsx.

const NOT_TEXT = { a: 1 } as unknown as string;
const NOTICE = "This row could not be shown.";
// Ten seconds ago: inside the 1m window, whose end is floored to the second.
const SEEN = new Date(Date.now() - 10_000).toISOString();

const h = vi.hoisted(() => ({
  runEvents: {} as Record<string, unknown[]>,
  results: null as unknown,
  recent: [] as unknown[],
  agentEvents: [] as unknown[],
  agentRuns: [] as unknown[],
  /** The run whose event circles cannot be drawn. */
  brokenRun: null as string | null,
}));

vi.mock("@/components/timeline/EventNode", async (orig) => {
  const actual = await orig<typeof import("@/components/timeline/EventNode")>();
  return {
    ...actual,
    EventNode: (props: React.ComponentProps<typeof actual.EventNode>) => {
      if (props.sessionId === h.brokenRun) throw new Error("a circle that cannot be drawn");
      return <actual.EventNode {...props} />;
    },
  };
});

vi.mock("@/hooks/useSessionEvents", () => ({
  useSessionEvents: (id: string) => ({ events: h.runEvents[id] ?? [], loading: false }),
  attachmentsCache: new Map(),
  fullHistoryLoaded: new Set(),
  eventsCache: new Map(),
}));
vi.mock("@/hooks/useSearch", () => ({
  useSearch: () => ({ results: h.results, loading: false, error: null }),
}));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  fetchRecentAgents: vi.fn(async () => ({ agents: h.recent })),
  fetchBulkEvents: vi.fn(async () => ({ events: h.agentEvents, total: h.agentEvents.length, limit: 50, offset: 0, has_more: false })),
  fetchSessions: vi.fn(async () => ({ sessions: h.agentRuns, total: h.agentRuns.length, limit: 50, offset: 0, has_more: false })),
  fetchAgentSummary: vi.fn(async (id: string) => ({
    agent_id: id,
    period: "7d",
    bucket: "day",
    totals: { tokens: 0, errors: 0, sessions: 0, cost_usd: 0, latency_p50_ms: 0, latency_p95_ms: 0 },
    series: [],
  })),
}));

vi.stubGlobal(
  "ResizeObserver",
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
);

beforeEach(() => {
  h.runEvents = {};
  h.results = null;
  h.recent = [];
  h.agentEvents = [];
  h.agentRuns = [];
  h.brokenRun = null;
  localStorage.clear();
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  vi.restoreAllMocks();
});

const mount = (ui: React.ReactElement) => render(<MemoryRouter>{ui}</MemoryRouter>, { onCaughtError: logRenderError });

function agent(name: string, over: Partial<FlavorSummary> = {}): FlavorSummary {
  return {
    flavor: name,
    agent_id: name,
    agent_name: name,
    agent_type: "production",
    session_count: 1,
    active_count: 1,
    tokens_used_total: 0,
    last_seen_at: SEEN,
    sessions: [
      { session_id: `run-${name}`, flavor: name, agent_type: "production", state: "active", started_at: SEEN, last_seen_at: SEEN, ended_at: null },
    ] as unknown as FlavorSummary["sessions"],
    ...over,
  };
}

function feedEvent(id: string, over: Record<string, unknown> = {}): FeedEvent {
  return {
    arrivedAt: Date.parse(SEEN),
    event: {
      id,
      session_id: `run-${id}`,
      flavor: `agent-${id}`,
      event_type: "tool_call",
      model: null,
      tool_name: "search",
      has_content: false,
      occurred_at: SEEN,
      ...over,
    },
  } as unknown as FeedEvent;
}

describe("the Live feed", () => {
  const feed = (second: Record<string, unknown> = {}) => (
    <MemoryRouter>
      <LiveFeed events={[feedEvent("1"), feedEvent("2", second), feedEvent("3")]} onEventClick={() => {}} />
    </MemoryRouter>
  );

  it("an event that cannot be drawn costs its row, and Try again draws it once it can be", () => {
    const { rerender } = render(feed({ flavor: NOT_TEXT }), { onCaughtError: logRenderError });
    expect(screen.getAllByText(NOTICE)).toHaveLength(1);
    expect(screen.getAllByTestId("feed-row")).toHaveLength(2);
    expect(screen.getByTestId("feed-count")).toHaveTextContent("3 events");
    rerender(feed());
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getAllByTestId("feed-row")).toHaveLength(3);
  });
});

describe("the Fleet sidebar", () => {
  it("an agent that cannot be drawn costs its row", () => {
    mount(<FleetPanel flavors={[agent("first"), agent("second", { agent_name: NOT_TEXT }), agent("third")]} />);
    expect(screen.getAllByText(NOTICE)).toHaveLength(1);
    expect(screen.getByText("first")).toBeInTheDocument();
    expect(screen.getByText("third")).toBeInTheDocument();
  });
});

describe("the swimlane", () => {
  const timeline = (flavors: FlavorSummary[], expandedAgentIds?: ReadonlySet<string>) => (
    <Timeline flavors={flavors} flavorFilter={null} timeRange="1m" onNodeClick={() => {}} expandedAgentIds={expandedAgentIds} />
  );
  const badRun = () => {
    h.brokenRun = "run-second";
    h.runEvents["run-second"] = [
      { id: "e", session_id: "run-second", flavor: "second", event_type: "tool_call", model: null, occurred_at: SEEN },
    ];
  };

  it("an agent whose run cannot be drawn costs its row, which keeps the id a relationship pill scrolls to", () => {
    badRun();
    const { container } = mount(timeline([agent("first"), agent("second"), agent("third")]));
    expect(screen.getAllByText(NOTICE)).toHaveLength(1);
    expect(screen.getByTestId("swimlane-agent-row-first")).toBeInTheDocument();
    expect(screen.queryByTestId("swimlane-agent-row-second")).toBeNull();
    expect(screen.getByTestId("swimlane-agent-row-third")).toBeInTheDocument();
    expect(container.querySelector('[data-agent-id="second"]')).toHaveTextContent(NOTICE);
  });

  it("an agent drawn as run lanes costs its group", () => {
    badRun();
    mount(timeline([agent("first"), agent("second")], new Set(["first", "second"])));
    expect(screen.getAllByText(NOTICE)).toHaveLength(1);
    expect(screen.getByTestId("swimlane-agent-row-first")).toHaveAttribute("data-run-lanes", "true");
  });

  it("the ALL lane keeps its toggle", () => {
    badRun();
    mount(timeline([agent("first"), agent("second")]));
    fireEvent.click(screen.getByTestId("swimlane-all-toggle"));
    expect(screen.getByTestId("swimlane-all-pulse")).toHaveTextContent(NOTICE);
    fireEvent.click(screen.getByTestId("swimlane-all-toggle"));
    expect(screen.queryByTestId("swimlane-all-pulse")).toBeNull();
  });
});

describe("the Agents page's table", () => {
  const row = (id: string, over: Record<string, unknown> = {}) =>
    ({
      agent_id: id,
      agent_name: `name of ${id}`,
      agent_type: "coding",
      client_type: "claude_code",
      user: "u",
      hostname: "h",
      first_seen_at: SEEN,
      last_seen_at: SEEN,
      total_sessions: 1,
      total_tokens: 0,
      state: "active",
      topology: "lone",
      ...over,
    }) as unknown as AgentSummary;
  const table = (second: Record<string, unknown> = {}) => (
    <MemoryRouter>
      <AgentTable
        rows={[row("one"), row("two", second), row("three")].map((agent) => ({ agent, rootId: null }))}
        offset={0}
        total={3}
        loading={false}
        error={null}
        sort={{ column: "state", direction: "desc" }}
        onSort={() => {}}
        onTurnTo={() => {}}
        onOpenDrawer={() => {}}
        onOpenSwimlaneModal={() => {}}
      />
    </MemoryRouter>
  );

  it("an agent that cannot be drawn costs its row, and Try again draws it once it can be", async () => {
    const { rerender } = render(table({ agent_name: NOT_TEXT }), { onCaughtError: logRenderError });
    const notice = await screen.findByText(NOTICE);
    // Across the nine sortable columns and the actions.
    expect(notice.closest("td")).toHaveAttribute("colspan", String(screen.getAllByRole("columnheader").length));
    expect(screen.getByText("name of one")).toBeInTheDocument();
    expect(screen.getByText("name of three")).toBeInTheDocument();
    rerender(table());
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByText("name of two")).toBeInTheDocument();
    expect(screen.queryByText(NOTICE)).toBeNull();
  });
});

describe("the agent drawer's lists", () => {
  it("an event that cannot be drawn costs its row, and Try again draws it once it can be", async () => {
    const second = feedEvent("2", { tool_name: NOT_TEXT }).event;
    h.agentEvents = [feedEvent("1").event, second, feedEvent("3").event];
    mount(<AgentDrawerEventsTab agentId="lists-events" onEventClick={() => {}} onRunClick={() => {}} />);
    expect(await screen.findByText(NOTICE)).toBeInTheDocument();
    expect(screen.getAllByTestId("agent-drawer-event-row")).toHaveLength(2);
    second.tool_name = "search";
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getAllByTestId("agent-drawer-event-row")).toHaveLength(3);
    expect(screen.queryByText(NOTICE)).toBeNull();
  });

  it("a run that cannot be drawn costs its row, and Try again draws it once it can be", async () => {
    const run = (id: string, reason: string) => ({
      session_id: id,
      flavor: "f",
      state: "closed",
      started_at: SEEN,
      ended_at: SEEN,
      duration_s: 1,
      tokens_used: 1,
      close_reasons: [reason],
    });
    const second = run("two", NOT_TEXT);
    h.agentRuns = [run("one", "normal_exit"), second, run("three", "normal_exit")];
    mount(<AgentDrawerRunsTab agentId="lists-runs" onRunClick={() => {}} />);
    const notice = await screen.findByText(NOTICE);
    expect(notice.closest("td")).toHaveAttribute("colspan", String(screen.getAllByRole("columnheader").length));
    expect(screen.getByTestId("agent-drawer-run-row-one")).toBeInTheDocument();
    expect(screen.getByTestId("agent-drawer-run-row-three")).toBeInTheDocument();
    second.close_reasons = ["normal_exit"];
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByTestId("agent-drawer-run-row-two")).toBeInTheDocument();
    expect(screen.queryByText(NOTICE)).toBeNull();
  });
});

describe("the search palette", () => {
  const found = (id: string, name: string) => ({
    agent_id: id,
    agent_name: name,
    agent_type: "coding",
    client_type: "claude_code",
    state: "active",
    last_seen: SEEN,
  });
  const results = (...agents: ReturnType<typeof found>[]) => ({ agents, sessions: [], events: [] }) as SearchResults;

  it("a result that cannot be drawn costs its row: the others open, and the palette still closes", async () => {
    h.results = results(found("a", NOT_TEXT), found("b", "second"));
    const onOpenChange = vi.fn();
    const onSelectResult = vi.fn();
    mount(<CommandPalette open onOpenChange={onOpenChange} onSelectResult={onSelectResult} />);
    fireEvent.change(screen.getByRole("textbox", { name: "Search" }), { target: { value: "se" } });
    expect(screen.getAllByText(NOTICE)).toHaveLength(1);

    fireEvent.click(screen.getByRole("option", { name: /second/ }));
    expect(onSelectResult).toHaveBeenCalledWith("agent", expect.objectContaining({ agent_id: "b" }));
    onOpenChange.mockClear();
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onOpenChange).toHaveBeenCalledExactlyOnceWith(false);
  });

  it("another result in the same place is drawn", () => {
    h.results = results(found("a", NOT_TEXT));
    const palette = <CommandPalette open onOpenChange={() => {}} />;
    const { rerender } = render(palette, { onCaughtError: logRenderError });
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    h.results = results(found("b", "second"));
    rerender(<CommandPalette open onOpenChange={() => {}} />);
    expect(screen.getByRole("option", { name: /second/ })).toBeInTheDocument();
    expect(screen.queryByText(NOTICE)).toBeNull();
  });

  it("Enter on Try again tries again and opens nothing", () => {
    h.results = results(found("a", NOT_TEXT));
    const onSelectResult = vi.fn();
    mount(<CommandPalette open onOpenChange={() => {}} onSelectResult={onSelectResult} />);
    // fireEvent answers false when the key's default (the click) was prevented.
    expect(fireEvent.keyDown(screen.getByRole("button", { name: "Try again" }), { key: "Enter" })).toBe(true);
    expect(onSelectResult).not.toHaveBeenCalled();
  });

  it("a recent agent that cannot be drawn costs its row", async () => {
    h.recent = [found("a", NOT_TEXT), found("b", "second")];
    mount(<CommandPalette open onOpenChange={() => {}} />);
    await waitFor(() => expect(screen.getByText(NOTICE)).toBeInTheDocument());
    expect(screen.getByText("second")).toBeInTheDocument();
  });
});
