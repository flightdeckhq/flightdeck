import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { Agents } from "@/pages/Agents";
import { Analytics } from "@/pages/Analytics";
import { Fleet } from "@/pages/Fleet";
import { Investigate } from "@/pages/Investigate";
import { logRenderError } from "@/components/ui/error-boundary";
import type { AgentEvent, EventFacets } from "@/lib/types";

// The pages that own a time-range picker: a fault below the picker leaves
// the picker, and choosing another range draws the part again. And the
// per-agent swimlane modal, on the two pages that open it.

const h = vi.hoisted(() => {
  const broken = new Set<string>();
  return {
    broken,
    /** A stand-in for a part of a page, drawn unless it is broken. */
    part: (name: string) => () => {
      if (broken.has(name)) throw new Error("a part that cannot be drawn");
      return name;
    },
    /** The agent Fleet's per-agent modal is open on. */
    modalAgent: null as { agent_id: string } | null,
    events: [] as unknown[],
    facets: {} as Record<string, unknown[]>,
  };
});

vi.mock("@/hooks/useFleetWindow", () => ({
  useFleetWindow: () => ({ flavors: [], loading: false, error: null, windowEvents: [] }),
}));
vi.mock("@/components/fleet/FleetPanel", () => ({ FleetPanel: h.part("the sidebar") }));
vi.mock("@/components/timeline/Timeline", () => ({ Timeline: h.part("the swimlane") }));
vi.mock("@/components/fleet/LiveFeed", () => ({ LiveFeed: h.part("the feed") }));
vi.mock("@/components/agents/PerAgentSwimlaneModal", () => ({
  PerAgentSwimlaneModal: ({ agent }: { agent: unknown }) => (agent ? h.part("the modal")() : null),
  usePerAgentModalTarget: () => ({ agent: h.modalAgent, open: () => {}, close: () => {} }),
}));
vi.mock("@/hooks/useFleet", () => ({ useFleet: () => {} }));
vi.mock("@/hooks/useAgentFamilies", () => ({
  useAgentFamilies: () => ({ listing: null, loading: false, error: null, outdated: false, update: () => {} }),
  useDrawerAgent: () => {},
}));
vi.mock("@/components/agents/AgentFacetSidebar", () => ({ AgentFacetSidebar: () => "the facets" }));
vi.mock("@/components/agents/AgentTable", () => ({
  AgentTable: ({ onOpenSwimlaneModal }: { onOpenSwimlaneModal: (agent: unknown) => void }) => (
    <button onClick={() => onOpenSwimlaneModal({ agent_id: "one" })}>open the modal</button>
  ),
}));
vi.mock("@/components/analytics/SummaryCards", () => ({ SummaryCards: h.part("the charts") }));
vi.mock("@/components/analytics/TokenUsageOverTime", () => ({ TokenUsageOverTime: () => null }));
vi.mock("@/components/analytics/ProviderBarChart", () => ({ ProviderBarChart: () => null }));
vi.mock("@/components/analytics/ModelBarChart", () => ({ ModelBarChart: () => null }));
vi.mock("@/components/analytics/CostChart", () => ({ CostChart: () => null }));
vi.mock("@/components/analytics/LatencyDistribution", () => ({ LatencyDistribution: () => null }));
vi.mock("@/components/analytics/DimensionChart", () => ({ DimensionChart: () => null }));
vi.mock("@/components/analytics/ParentChildBreakdownChart", () => ({ ParentChildBreakdownChart: () => null }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  fetchBulkEvents: vi.fn(async () => ({
    events: h.events,
    total: h.events.length,
    limit: 50,
    offset: 0,
    has_more: false,
  })),
  fetchEventFacets: vi.fn(async () => h.facets),
}));

vi.stubGlobal(
  "ResizeObserver",
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
);

const FACETS: (keyof EventFacets)[] = [
  "event_type", "model", "framework", "agent_id", "error_type", "close_reason", "estimated_via",
  "matched_entry_id", "originating_call_context", "mcp_server", "terminal", "os", "arch", "hostname",
  "user", "git_branch", "git_repo", "orchestration", "python_version", "process_name",
];

beforeEach(() => {
  h.broken.clear();
  h.modalAgent = null;
  h.events = [];
  h.facets = Object.fromEntries(FACETS.map((key) => [key, []]));
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  vi.restoreAllMocks();
});

const NOTICE = "This part could not be shown.";
const mount = (ui: React.ReactElement) =>
  render(<MemoryRouter initialEntries={["/events"]}>{ui}</MemoryRouter>, { onCaughtError: logRenderError });

describe("Fleet", () => {
  const PARTS = ["the sidebar", "the swimlane", "the feed"];

  it.each(PARTS)("%s costs its own place: the other parts and the time-range picker stay", (name) => {
    h.broken.add(name);
    mount(<Fleet />);
    expect(screen.getAllByText(NOTICE)).toHaveLength(1);
    for (const other of PARTS.filter((p) => p !== name)) expect(screen.getByText(other)).toBeInTheDocument();
    h.broken.clear();
    fireEvent.click(screen.getByRole("button", { name: "15m" }));
    expect(screen.getByText(name)).toBeInTheDocument();
    expect(screen.queryByText(NOTICE)).toBeNull();
  });
});

describe("the per-agent swimlane modal", () => {
  it("costs its own content on Fleet: the page stays", () => {
    h.broken.add("the modal");
    h.modalAgent = { agent_id: "one" };
    mount(<Fleet />);
    expect(screen.getByRole("dialog")).toHaveTextContent(NOTICE);
    for (const part of ["the sidebar", "the swimlane", "the feed"]) expect(screen.getByText(part)).toBeInTheDocument();
  });

  it("costs its own content on the Agents page, and closes", () => {
    h.broken.add("the modal");
    mount(<Agents />);
    fireEvent.click(screen.getByText("open the modal"));
    expect(screen.getByRole("dialog")).toHaveTextContent(NOTICE);
    expect(screen.getByTestId("agents-search-input")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("button", { name: "open the modal" })).toBeInTheDocument();
  });
});

describe("Analytics", () => {
  it("a chart that cannot be drawn leaves the time-range picker, and another range draws the charts again", () => {
    h.broken.add("the charts");
    mount(<Analytics />);
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    h.broken.clear();
    fireEvent.click(screen.getByRole("button", { name: "7d" }));
    expect(screen.getByText("the charts")).toBeInTheDocument();
    expect(screen.queryByText(NOTICE)).toBeNull();
  });
});

describe("Events", () => {
  const event = (id: string, over: Record<string, unknown> = {}) =>
    ({
      id,
      session_id: `session-${id}`,
      flavor: `agent-${id}`,
      event_type: "tool_call",
      model: null,
      tool_name: "search",
      has_content: false,
      occurred_at: "2026-05-15T12:00:00Z",
      ...over,
    }) as unknown as AgentEvent;

  it("a facet that cannot be drawn leaves the search box and the date picker", async () => {
    h.facets.model = [{ value: "m", count: { a: 1 } }];
    mount(<Investigate />);
    expect(await screen.findByText(NOTICE)).toBeInTheDocument();
    expect(screen.getByTestId("events-search-input")).toBeInTheDocument();
    expect(screen.getByTestId("events-refresh")).toBeInTheDocument();
    expect(screen.queryByTestId("events-table")).toBeNull();
  });

  it("an event that cannot be drawn costs its row, and Try again draws it once it can be", async () => {
    h.events = [event("1"), event("2", { model: { a: 1 } }), event("3")];
    mount(<Investigate />);
    const notice = await screen.findByText("This row could not be shown.");
    expect(notice.closest("td")).toHaveAttribute("colspan", "7");
    expect(screen.getAllByTestId("events-row").map((r) => r.dataset.eventId)).toEqual(["1", "3"]);

    h.events = [event("1"), event("2"), event("3")];
    await act(async () => {
      fireEvent.click(screen.getByTestId("events-refresh"));
    });
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getAllByTestId("events-row").map((r) => r.dataset.eventId)).toEqual(["1", "2", "3"]);
  });
});
