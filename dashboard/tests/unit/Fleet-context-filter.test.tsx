import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { Fleet } from "@/pages/Fleet";
import type { FlavorSummary } from "@/lib/types";

// The CONTEXT filter on the Fleet page reads the chosen key from the context
// of every loaded run, and a context value is any JSON a client sent.

const CONTEXTS = ['"Linux"', '{"toString":"x","valueOf":"y"}', '[{"toString":"x"}]', "null"].map((os) => ({
  os: JSON.parse(os) as unknown,
}));

const flavors = [
  {
    flavor: "agent-1",
    agent_id: "agent-1",
    agent_name: "a",
    agent_type: "coding",
    session_count: CONTEXTS.length,
    active_count: CONTEXTS.length,
    tokens_used_total: 0,
    last_seen_at: "2026-12-28T10:00:00Z",
    sessions: CONTEXTS.map((context, i) => ({ session_id: `s${i}`, flavor: "f", state: "active", context })),
  },
] as unknown as FlavorSummary[];

vi.mock("@/hooks/useFleetWindow", () => ({
  useFleetWindow: () => ({ flavors, loading: false, error: null, windowEvents: [] }),
}));
vi.mock("@/store/fleet", () => {
  const state = {
    enteredBucketAt: new Map(),
    contextFacets: { os: [{ value: "Linux", count: 1 }] },
    agents: [],
    customDirectives: [],
    selectedSessionId: null,
    selectSession: () => {},
    flavorFilter: null,
    setFlavorFilter: () => {},
    markShuttingDown: () => {},
  };
  return { useFleetStore: (selector?: (s: typeof state) => unknown) => (selector ? selector(state) : state) };
});
vi.mock("@/components/timeline/Timeline", () => ({ Timeline: () => null }));
vi.mock("@/components/fleet/LiveFeed", () => ({ LiveFeed: () => null }));
vi.mock("@/components/fleet/EventDetailDrawer", () => ({ EventDetailDrawer: () => null }));
vi.mock("@/components/session/SessionDrawer", () => ({ SessionDrawer: () => null }));
vi.mock("@/components/agents/PerAgentSwimlaneModal", () => ({
  PerAgentSwimlaneModal: () => null,
  usePerAgentModalTarget: () => ({ agent: null, open: () => {}, close: () => {} }),
}));

// jsdom has no ResizeObserver, which the sidebar and the swimlane's scroll use.
vi.stubGlobal(
  "ResizeObserver",
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
);

describe("the Fleet page's CONTEXT filter", () => {
  it("keeps the runs that match, whatever the other runs' contexts hold", () => {
    render(<Fleet />);
    fireEvent.click(screen.getByTestId("context-value-os-Linux"));
    expect(screen.getByTestId("context-filter-status")).toHaveTextContent("Filtered: 1 of 4 sessions");
  });
});
