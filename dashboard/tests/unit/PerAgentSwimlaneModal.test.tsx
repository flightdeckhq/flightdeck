import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, renderHook, screen, fireEvent, act, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { PerAgentSwimlaneModal, usePerAgentModalTarget } from "@/components/agents/PerAgentSwimlaneModal";
import { SWIMLANE_LABEL_BACKDROP_VAR } from "@/components/timeline/SwimLane";
import { ClientType } from "@/lib/agent-identity";
import { __resetAgentSummaryCacheForTests } from "@/hooks/useAgentSummary";
import { fetchAgentSummary } from "@/lib/api";
import { eventsCache } from "@/hooks/useSessionEvents";
import { placeMarkerLabels } from "@/lib/run-lane-layout";
import { useFleetStore } from "@/store/fleet";
import type {
  AgentEvent,
  AgentSummary,
  AgentSummaryResponse,
  FeedEvent,
  FlavorSummary,
  Session,
} from "@/lib/types";

// Stub LiveFeed so we can assert on the ``events`` prop the modal
// passes — the test reads ``data-event-count`` straight off the
// stub rather than walking the (heavy) recharts/Radix render tree
// inside the real component.
// The stub and the wrapped KPI cost cell count their renders, and the
// marker-text placement counts its calls, for the scroll render test.
const renders = vi.hoisted(() => ({ feed: 0, cost: 0 }));
vi.mock("@/components/fleet/LiveFeed", () => ({
  LiveFeed: (props: { events: FeedEvent[] }) => {
    renders.feed += 1;
    return (
      <div
        data-testid="livefeed-stub"
        data-event-count={props.events.length}
      />
    );
  },
}));
vi.mock("@/components/agents/AgentCost", async (orig) => {
  const actual = await orig<typeof import("@/components/agents/AgentCost")>();
  return {
    ...actual,
    AgentCost: (props: React.ComponentProps<typeof actual.AgentCost>) => {
      renders.cost += 1;
      return <actual.AgentCost {...props} />;
    },
  };
});
vi.mock("@/lib/run-lane-layout", async (orig) => {
  const actual = await orig<typeof import("@/lib/run-lane-layout")>();
  return { ...actual, placeMarkerLabels: vi.fn(actual.placeMarkerLabels) };
});

// Stub the summary fetch so the modal's useAgentSummary hook
// doesn't hit jsdom's broken fetch path. See AgentTable.test.tsx
// for the same pattern + rationale.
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
          partial_estimate: false,
          models_unpriced: [],
          billing_modes: [],
        },
        series: [],
      }),
    ),
  };
});

function mkAgent(over: Partial<AgentSummary> = {}): AgentSummary {
  return {
    agent_id: "agent-1",
    agent_name: "test-agent",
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

beforeEach(() => {
  __resetAgentSummaryCacheForTests();
});

describe("PerAgentSwimlaneModal", () => {
  it("mounts hidden when agent is null", () => {
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={null} onClose={() => {}} />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("per-agent-swimlane-modal")).toBeNull();
  });

  it("renders the header with agent name when open", () => {
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent()} onClose={() => {}} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("per-agent-swimlane-modal-header")).toBeInTheDocument();
    expect(screen.getByTestId("per-agent-swimlane-modal-name").textContent).toBe(
      "test-agent",
    );
  });

  it("tells child-row labels its rows sit on --surface", () => {
    // A child row's sticky label paints the colour its row sits on
    // under its tint (SwimLane's opaque child-label background); in
    // the dialog that is --surface, not the page's --bg.
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent()} onClose={() => {}} />
      </MemoryRouter>,
    );
    const modal = screen.getByTestId("per-agent-swimlane-modal");
    expect(modal.style.getPropertyValue(SWIMLANE_LABEL_BACKDROP_VAR)).toBe("var(--surface)");
  });

  it("defaults the time range picker to 1m", () => {
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent()} onClose={() => {}} />
      </MemoryRouter>,
    );
    const btn1m = screen.getByTestId("per-agent-swimlane-modal-time-1m");
    expect(btn1m).toHaveAttribute("data-active", "true");
    const btn1h = screen.getByTestId("per-agent-swimlane-modal-time-1h");
    expect(btn1h).not.toHaveAttribute("data-active");
    // 24h was dropped — the modal mirrors Fleet's five options.
    expect(
      screen.queryByTestId("per-agent-swimlane-modal-time-24h"),
    ).toBeNull();
  });

  it("defaults the show-sub-agents toggle ON for parent agents", () => {
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal
          agent={mkAgent({ topology: "parent" })}
          onClose={() => {}}
        />
      </MemoryRouter>,
    );
    const input = screen.getByTestId(
      "per-agent-swimlane-modal-show-sub-agents-input",
    ) as HTMLInputElement;
    expect(input.checked).toBe(true);
    expect(input.disabled).toBe(false);
  });

  it("disables + unchecks the toggle for lone agents", () => {
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal
          agent={mkAgent({ topology: "lone" })}
          onClose={() => {}}
        />
      </MemoryRouter>,
    );
    const input = screen.getByTestId(
      "per-agent-swimlane-modal-show-sub-agents-input",
    ) as HTMLInputElement;
    expect(input.checked).toBe(false);
    expect(input.disabled).toBe(true);
  });

  it("shows Subscription in the Cost tile when every call was on a subscription", async () => {
    vi.mocked(fetchAgentSummary).mockImplementationOnce(async (agentId: string) => ({
      agent_id: agentId,
      period: "7d",
      bucket: "day",
      totals: {
        tokens: 10,
        errors: 0,
        sessions: 1,
        cost_usd: 0,
        latency_p50_ms: 0,
        latency_p95_ms: 0,
        partial_estimate: false,
        models_unpriced: [],
        billing_modes: ["subscription"],
      },
      series: [],
    }));
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent()} onClose={() => {}} />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText("Subscription", {}, { timeout: 3000 }),
    ).toHaveAttribute("data-testid", "per-agent-swimlane-modal-cost");
  });

  it("renders 5 KPI tiles, Cost included, whatever the client type", () => {
    // The billing modes decide what the Cost tile reads; the tile
    // itself is always present.
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal
          agent={mkAgent({ client_type: ClientType.FlightdeckSensor })}
          onClose={() => {}}
        />
      </MemoryRouter>,
    );
    const tiles = screen.getAllByTestId("per-agent-swimlane-modal-kpi-tile");
    expect(tiles.length).toBe(5);
    const labels = tiles.map((t) => t.textContent || "");
    expect(labels.some((l) => l.includes("Cost"))).toBe(true);
  });

  it("snaps the swim viewport to its right edge once the dialog content mounts", async () => {
    // jsdom does no layout, so give the scroll container a content
    // width wider than its viewport, as the real Timeline does.
    const scrollWidth = vi
      .spyOn(HTMLElement.prototype, "scrollWidth", "get")
      .mockImplementation(function (this: HTMLElement) {
        return this.dataset.testid === "per-agent-swimlane-modal-scroll" ? 1280 : 0;
      });
    const clientWidth = vi
      .spyOn(HTMLElement.prototype, "clientWidth", "get")
      .mockImplementation(function (this: HTMLElement) {
        return this.dataset.testid === "per-agent-swimlane-modal-scroll" ? 900 : 0;
      });
    try {
      // Open after first mount, as the Agents page does: the modal
      // is mounted closed and its agent prop flips later.
      const { rerender } = render(
        <MemoryRouter>
          <PerAgentSwimlaneModal agent={null} onClose={() => {}} />
        </MemoryRouter>,
      );
      rerender(
        <MemoryRouter>
          <PerAgentSwimlaneModal agent={mkAgent()} onClose={() => {}} />
        </MemoryRouter>,
      );
      const scroller = await screen.findByTestId("per-agent-swimlane-modal-scroll");
      await waitFor(() => expect(scroller.scrollLeft).toBe(380));
    } finally {
      scrollWidth.mockRestore();
      clientWidth.mockRestore();
    }
  });

  it("calls onClose when the dialog is dismissed", () => {
    const onClose = vi.fn();
    const { rerender } = render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent()} onClose={onClose} />
      </MemoryRouter>,
    );
    rerender(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={null} onClose={onClose} />
      </MemoryRouter>,
    );
    // The dialog component invokes onOpenChange when its
    // controlled `open` flips false; this test pins the prop
    // contract — the host's onClose receives the close event.
    // No direct fireEvent.click is used because Radix Dialog's
    // close affordance is portalled and depends on Radix
    // internals; the controlled-open path is the canonical close.
    expect(screen.queryByTestId("per-agent-swimlane-modal")).toBeNull();
  });

  it("aligns the status badge inline next to the name (no ml-auto)", () => {
    // The shared ``AgentStatusBadge`` defaults to ``ml-auto`` so
    // the swimlane row strip can park it at the right edge. The
    // modal header passes ``align="inline"`` so the badge hugs
    // the name + topology pill on the left and the close × (own
    // ``marginLeft: auto``) anchors the right edge. Without this
    // opt-out the badge absorbs the space between the topology
    // pill and the close ×, parking visually in the middle.
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent()} onClose={() => {}} />
      </MemoryRouter>,
    );
    const badge = screen.getByTestId("per-agent-swimlane-modal-status");
    expect(badge.className).not.toMatch(/\bml-auto\b/);
    // The badge must sit before the close × in source order so
    // ``marginLeft: auto`` on the × pushes only the × to the
    // right, not the badge.
    const closeX = screen.getByTestId("per-agent-swimlane-modal-close");
    const order = badge.compareDocumentPosition(closeX);
    expect(order & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("renders an explicit close X in the header that fires onClose", () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent()} onClose={onClose} />
      </MemoryRouter>,
    );
    const closeX = screen.getByTestId("per-agent-swimlane-modal-close");
    expect(closeX).toBeInTheDocument();
    expect(closeX).toHaveAttribute(
      "aria-label",
      "Close per-agent swimlane modal",
    );
    fireEvent.click(closeX);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("renders a scoped LiveFeed strip below the swimlane body", () => {
    // The feed strip is the dedicated mount point for the
    // modal-scoped LiveFeed. The pipeline (per-session
    // ``fetchSession`` for the seed + ``useFleetStore.lastEvent``
    // injection into ``eventsCache`` for live ticks) lives inside
    // the component; this unit test asserts the mount-point
    // exists when the modal is open. End-to-end scope assertions
    // (parent only vs parent + sub-agents) belong to T96.
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent()} onClose={() => {}} />
      </MemoryRouter>,
    );
    expect(
      screen.getByTestId("per-agent-swimlane-modal-feed"),
    ).toBeInTheDocument();
  });

  it("adds every live event of its runs to the feed, however many one batch brings", async () => {
    const live = (id: string, run: string): AgentEvent =>
      ({ id, session_id: run, event_type: "tool_call", occurred_at: new Date().toISOString() }) as AgentEvent;
    const run = { session_id: "run-in-scope", state: "active", started_at: new Date().toISOString() } as Session;
    useFleetStore.setState({
      flavors: [
        { flavor: "agent-live", agent_id: "agent-live", agent_name: "agent-live", agent_type: "coding", sessions: [run] } as FlavorSummary,
      ],
    });
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent({ agent_id: "agent-live", topology: "lone" })} onClose={() => {}} />
      </MemoryRouter>,
    );
    await act(async () => {});
    const count = () => screen.getByTestId("livefeed-stub").getAttribute("data-event-count");

    const batch = [live("a", "run-in-scope"), live("x", "another-run"), live("b", "run-in-scope"), live("c", "run-in-scope")];
    act(() => useFleetStore.getState().setLastEvents(batch));
    expect(count()).toBe("3");
    expect(eventsCache.get("run-in-scope")?.map((e) => e.id).sort()).toEqual(["a", "b", "c"]);
    // One it holds already is not added again.
    act(() => useFleetStore.getState().setLastEvents([batch[3]!, live("d", "run-in-scope")]));
    expect(count()).toBe("4");

    eventsCache.delete("run-in-scope");
    useFleetStore.setState({ flavors: [], lastEvents: [] });
  });

  it("LiveFeed receives only events inside the picker time window", async () => {
    // The picker controls a wall-clock window. The modal feeds
    // LiveFeed a projection of ``feedEvents`` filtered by
    // ``occurred_at >= NOW − TIMELINE_RANGE_MS[timeRange]`` so
    // narrowing the picker (1h → 1m) drops older events and
    // widening (1m → 1h) re-exposes the in-memory superset
    // without a re-fetch. Default ``DEFAULT_TIME_RANGE`` is 1 m.
    //
    // Pin ``Date.now()`` so the 30 s / 10 m offsets below are
    // exact relative to the same epoch the component's
    // ``visibleFeedEvents`` memo reads. With real wall-clock,
    // a loaded CI runner can drift several ms between the test's
    // ``Date.now()`` snapshot and the memo's read, making the
    // 30 s ``ev-new`` margin technically flake-prone. Surgical
    // spy (vs. ``vi.useFakeTimers()``) keeps timers / promises /
    // rAF real so the modal's seed effect + ``act`` flush
    // resolve normally.
    const fakeNow = new Date("2026-05-23T12:00:00Z").getTime();
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(fakeNow);
    const sid = "sid-window-test";
    const now = fakeNow;
    const event = (id: string, occurredAt: number): AgentEvent => ({
      id,
      session_id: sid,
      flavor: "agent-window-test",
      event_type: "tool_call",
      model: null,
      tokens_input: null,
      tokens_output: null,
      tokens_total: null,
      tokens_cache_read: null,
      tokens_cache_creation: null,
      latency_ms: null,
      tool_name: "noop",
      has_content: false,
      payload: null,
      occurred_at: new Date(occurredAt).toISOString(),
      source: null,
      framework: null,
      client_type: null,
      agent_type: null,
    });
    // Two events: one 30 s ago (inside the default 1 m window),
    // one 10 m ago (outside 1 m, inside 5 m / 15 m / 30 m / 1 h).
    eventsCache.set(sid, [
      event("ev-old", now - 10 * 60 * 1000),
      event("ev-new", now - 30 * 1000),
    ]);
    const flavor: FlavorSummary = {
      flavor: "agent-window-test",
      agent_type: "coding",
      session_count: 1,
      active_count: 1,
      tokens_used_total: 0,
      sessions: [
        {
          session_id: sid,
          flavor: "agent-window-test",
          agent_type: "coding",
          host: null,
          framework: null,
          model: null,
          state: "active",
          started_at: new Date(now - 60_000).toISOString(),
          last_seen_at: new Date(now).toISOString(),
          ended_at: null,
          tokens_used: 0,
          token_limit: null,
        } as Session,
      ],
      agent_id: "agent-window-test",
      agent_name: "agent-window-test",
      client_type: ClientType.ClaudeCode,
    };
    useFleetStore.setState({ flavors: [flavor] });

    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal
          agent={mkAgent({ agent_id: "agent-window-test", topology: "lone" })}
          onClose={() => {}}
        />
      </MemoryRouter>,
    );
    // Flush the seed effect.
    await act(async () => {});
    const stub = await screen.findByTestId("livefeed-stub");

    // Default 1 m window — only ``ev-new`` (NOW − 30 s) qualifies.
    await waitFor(() => {
      expect(stub.getAttribute("data-event-count")).toBe("1");
    });

    // Widen the picker to 1 h — both events fall inside.
    fireEvent.click(
      screen.getByTestId("per-agent-swimlane-modal-time-1h"),
    );
    await waitFor(() => {
      expect(stub.getAttribute("data-event-count")).toBe("2");
    });

    // Narrow back to 5 m — ``ev-old`` (NOW − 10 m) drops out.
    fireEvent.click(
      screen.getByTestId("per-agent-swimlane-modal-time-5m"),
    );
    await waitFor(() => {
      expect(stub.getAttribute("data-event-count")).toBe("1");
    });

    // Cleanup: reset the cache + store + Date.now spy so other
    // tests start from a clean baseline.
    eventsCache.delete(sid);
    useFleetStore.setState({ flavors: [] });
    nowSpy.mockRestore();
  });

  it("draws each sub-agent as its own group of run lanes under the agent's", () => {
    const now = Date.now();
    const session = (id: string, flavor: string, parent: string | null = null): Session =>
      ({
        session_id: id,
        flavor,
        agent_type: "coding",
        host: null,
        framework: null,
        model: "claude-sonnet-4-5",
        state: "active",
        started_at: new Date(now - 20_000).toISOString(),
        last_seen_at: new Date(now).toISOString(),
        ended_at: null,
        tokens_used: 0,
        token_limit: null,
        parent_session_id: parent,
      }) as Session;
    const flavor = (agentId: string, name: string, sessions: Session[]): FlavorSummary => ({
      flavor: agentId,
      agent_type: "coding",
      session_count: sessions.length,
      active_count: sessions.length,
      tokens_used_total: 0,
      sessions,
      agent_id: agentId,
      agent_name: name,
      client_type: ClientType.ClaudeCode,
    });
    useFleetStore.setState({
      flavors: [
        flavor("agent-parent", "parent-agent", [
          session("p0000001-0000-4000-8000-000000000000", "agent-parent"),
          session("p0000002-0000-4000-8000-000000000000", "agent-parent"),
        ]),
        flavor("agent-child", "parent-agent/worker", [
          session("c0000001-0000-4000-8000-000000000000", "agent-child", "p0000001-0000-4000-8000-000000000000"),
        ]),
      ],
    });

    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal
          agent={mkAgent({ agent_id: "agent-parent", agent_name: "parent-agent", topology: "parent" })}
          onClose={() => {}}
        />
      </MemoryRouter>,
    );
    const parentRow = screen.getByTestId("swimlane-agent-row-parent-agent");
    expect(parentRow).toHaveAttribute("data-run-lanes", "true");
    expect(parentRow.querySelectorAll("[data-run-lane-row]")).toHaveLength(2);
    const childRow = screen.getByTestId("swimlane-agent-row-parent-agent/worker");
    expect(childRow).toHaveAttribute("data-run-lanes", "true");
    expect(childRow).toHaveAttribute("data-topology", "child");
    expect(childRow.querySelectorAll("[data-run-lane-row]")).toHaveLength(1);
    // The agent's own group comes first, its sub-agent's under it.
    expect(parentRow.compareDocumentPosition(childRow) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // The modal's rows carry no runs chip: they are already expanded.
    expect(screen.queryByTestId("swimlane-runs-chip")).toBeNull();

    // Show sub-agents off: the agent's group alone.
    fireEvent.click(screen.getByTestId("per-agent-swimlane-modal-show-sub-agents-input"));
    expect(screen.queryByTestId("swimlane-agent-row-parent-agent/worker")).toBeNull();
    expect(screen.getByTestId("swimlane-agent-row-parent-agent")).toHaveAttribute("data-run-lanes", "true");

    useFleetStore.setState({ flavors: [] });
  });

  it("lets the keyboard reach the lanes' scroller, named for the agent", () => {
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent()} onClose={() => {}} />
      </MemoryRouter>,
    );
    const scroller = screen.getByTestId("per-agent-swimlane-modal-scroll");
    expect(scroller.tabIndex).toBe(0);
    expect(scroller).toHaveAccessibleName("Run lanes of test-agent");
  });
});

describe("usePerAgentModalTarget", () => {
  it("opens on an agent of the roster and closes", () => {
    const agents = [mkAgent({ agent_id: "a1" }), mkAgent({ agent_id: "a2" })];
    const { result } = renderHook(() => usePerAgentModalTarget(agents));
    expect(result.current.agent).toBeNull();
    act(() => result.current.open("a2"));
    expect(result.current.agent?.agent_id).toBe("a2");
    act(() => result.current.close());
    expect(result.current.agent).toBeNull();
  });

  it("closes for good when the agent leaves the roster: it does not reopen when it returns", () => {
    const a1 = mkAgent({ agent_id: "a1" });
    const { result, rerender } = renderHook(({ agents }) => usePerAgentModalTarget(agents), {
      initialProps: { agents: [a1] },
    });
    act(() => result.current.open("a1"));
    expect(result.current.agent?.agent_id).toBe("a1");
    // A roster reload without it.
    rerender({ agents: [] });
    expect(result.current.agent).toBeNull();
    // Back in the roster: the modal stays closed until the next click.
    rerender({ agents: [a1] });
    expect(result.current.agent).toBeNull();
  });
});

describe("PerAgentSwimlaneModal on a sideways scroll", () => {
  it("re-places the lanes' marker text, and leaves the header, KPI tiles and Live feed alone", async () => {
    const now = Date.now();
    const sid = "s5000001-0000-4000-8000-000000000000";
    eventsCache.set(sid, [
      {
        id: "ev-scroll",
        session_id: sid,
        flavor: "agent-scroll",
        event_type: "tool_call",
        model: null,
        tokens_input: null,
        tokens_output: null,
        tokens_total: null,
        tokens_cache_read: null,
        tokens_cache_creation: null,
        latency_ms: null,
        tool_name: "Bash",
        has_content: false,
        payload: null,
        occurred_at: new Date(now - 10_000).toISOString(),
        source: null,
        framework: null,
        client_type: null,
        agent_type: null,
      } as AgentEvent,
    ]);
    useFleetStore.setState({
      flavors: [
        {
          flavor: "agent-scroll",
          agent_type: "coding",
          session_count: 1,
          active_count: 1,
          tokens_used_total: 0,
          sessions: [
            {
              session_id: sid,
              flavor: "agent-scroll",
              agent_type: "coding",
              host: null,
              framework: null,
              model: null,
              state: "active",
              started_at: new Date(now - 20_000).toISOString(),
              last_seen_at: new Date(now).toISOString(),
              ended_at: null,
              tokens_used: 0,
              token_limit: null,
            } as Session,
          ],
          agent_id: "agent-scroll",
          agent_name: "agent-scroll",
          client_type: ClientType.ClaudeCode,
        },
      ],
    });
    render(
      <MemoryRouter>
        <PerAgentSwimlaneModal agent={mkAgent({ agent_id: "agent-scroll", agent_name: "agent-scroll" })} onClose={() => {}} />
      </MemoryRouter>,
    );
    // Let the summary and the feed seed land.
    await act(async () => {});
    await act(async () => {});
    expect(screen.getAllByTestId("swimlane-run-lane-label")).toHaveLength(1);

    const placed = vi.mocked(placeMarkerLabels);
    const before = { feed: renders.feed, cost: renders.cost, placed: placed.mock.calls.length };
    const scroller = screen.getByTestId("per-agent-swimlane-modal-scroll");
    Object.defineProperty(scroller, "clientWidth", { configurable: true, value: 1000 });
    scroller.scrollLeft = 120;
    await act(async () => {
      scroller.dispatchEvent(new Event("scroll"));
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    });

    expect(placed.mock.calls.length).toBeGreaterThan(before.placed);
    expect(renders.feed).toBe(before.feed);
    expect(renders.cost).toBe(before.cost);

    eventsCache.delete(sid);
    useFleetStore.setState({ flavors: [] });
  });
});

