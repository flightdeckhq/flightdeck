import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { TIMELINE_SCALE_INSET_PX, Timeline } from "@/components/timeline/Timeline";
import { EVENT_CIRCLE_SIZE, TIMELINE_WIDTH_PX } from "@/lib/constants";
import type { FlavorSummary } from "@/lib/types";

// Wrap Timeline render with a Router context so the SwimLane
// expanded-drawer footer's <Link> to /investigate?agent_id=<uuid>
// has access to react-router's basename context. Without the
// wrapper Link's useContext returns null and throws "Cannot
// destructure property 'basename' of React.useContext(...) as it is
// null." -- a drawer footer side-effect on the existing
// suite.
function renderWithRouter(ui: React.ReactElement) {
  return render(<MemoryRouter>{ui}</MemoryRouter>);
}

// Mock useSessionEvents to avoid real API calls. eventsCache is
// seeded with a recent event for every mock session so Timeline's
// hasVisibleEventsInWindow check returns true and the ALL row
// renders -- matching the behavior these tests originally asserted
// under the old liveSessionCount gate.
vi.mock("@/hooks/useSessionEvents", () => {
  const nowIso = new Date().toISOString();
  const stub = {
    id: "evt-mock",
    event_type: "post_call",
    occurred_at: nowIso,
    model: null,
    tokens_input: null,
    tokens_output: null,
    tokens_total: null,
    latency_ms: null,
    tool_name: null,
    has_content: false,
    payload: null,
  };
  return {
    useSessionEvents: () => ({ events: [], loading: false }),
    attachmentsCache: new Map(),
    fullHistoryLoaded: new Set(),
    eventsCache: new Map([
      ["s1", [{ ...stub, session_id: "s1", flavor: "research-agent" }]],
      ["s2", [{ ...stub, session_id: "s2", flavor: "coding-agent" }]],
    ]),
  };
});

const mockFlavors: FlavorSummary[] = [
  {
    flavor: "research-agent",
    agent_type: "production",
    session_count: 1,
    active_count: 1,
    tokens_used_total: 1000,
    sessions: [
      {
        session_id: "s1",
        flavor: "research-agent",
        agent_type: "production",
        host: null,
        framework: null,
        model: null,
        state: "active",
        started_at: new Date().toISOString(),
        last_seen_at: new Date().toISOString(),
        ended_at: null,
        tokens_used: 1000,
        token_limit: null,
      },
    ],
  },
  {
    flavor: "coding-agent",
    agent_type: "supervised",
    session_count: 1,
    active_count: 0,
    tokens_used_total: 500,
    sessions: [
      {
        session_id: "s2",
        flavor: "coding-agent",
        agent_type: "supervised",
        host: null,
        framework: null,
        model: null,
        state: "closed",
        started_at: new Date().toISOString(),
        last_seen_at: new Date().toISOString(),
        ended_at: new Date().toISOString(),
        tokens_used: 500,
        token_limit: null,
      },
    ],
  },
];

const defaultProps = {
  flavors: mockFlavors,
  timeRange: "5m" as const,
  onNodeClick: vi.fn(),
};

describe("Timeline", () => {
  it("renders one flavor row per unique flavor", () => {
    renderWithRouter(<Timeline {...defaultProps} />);
    expect(screen.getByText("research-agent")).toBeInTheDocument();
    expect(screen.getByText("coding-agent")).toBeInTheDocument();
  });

  it("renders empty state when no flavors", () => {
    renderWithRouter(<Timeline {...defaultProps} flavors={[]} />);
    expect(screen.getByText(/No agents connected/)).toBeInTheDocument();
  });

  it("filters flavors when flavorFilter is set", () => {
    renderWithRouter(<Timeline {...defaultProps} flavorFilter="research-agent" />);
    expect(screen.getByText("research-agent")).toBeInTheDocument();
    expect(screen.queryByText("coding-agent")).not.toBeInTheDocument();
  });

  it("shows all flavors when flavorFilter is null", () => {
    renderWithRouter(<Timeline {...defaultProps} flavorFilter={null} />);
    expect(screen.getByText("research-agent")).toBeInTheDocument();
    expect(screen.getByText("coding-agent")).toBeInTheDocument();
  });

  // The expand-row affordance was removed in the swimlane reshape
  // (one row per agent, no session sub-rows). The journey moves to
  // the agent drawer in a later phase. Tests that asserted the
  // chevron-toggle behaviour and session-sub-row rendering have
  // been dropped here; sub-agent indenting is exercised by the
  // T46 E2E spec.

  // FIX 3 -- when a CONTEXT filter is active, flavors with zero
  // matching sessions must not render at all (not even the header).
  // The old behaviour kept the empty flavor header visible with a
  // 0-row body, leaving an awkward gap.
  it("hides flavors with zero matching sessions when matchingSessionIds is set", () => {
    // matchingSessionIds includes only s1, so research-agent (which
    // contains s1) should render and coding-agent (which contains
    // only s2) must be hidden entirely.
    renderWithRouter(
      <Timeline
        {...defaultProps}
        matchingSessionIds={new Set(["s1"])}
      />,
    );
    expect(screen.getByText("research-agent")).toBeInTheDocument();
    expect(screen.queryByText("coding-agent")).not.toBeInTheDocument();
  });

  // ---- ALL aggregate row ----

  it("renders the ALL aggregate row above the FLAVORS section", () => {
    renderWithRouter(<Timeline {...defaultProps} />);
    const allRow = screen.getByTestId("swimlane-all");
    expect(allRow).toBeInTheDocument();
    expect(screen.getByTestId("swimlane-all-label")).toHaveTextContent("All");
  });

  it("ALL row defaults to collapsed (no pulse pane, toggle present)", () => {
    // Default state is collapsed (true). The toggle bar renders
    // but the aggregated pulse pane (``swimlane-all-pulse``) is
    // gone. ``data-collapsed`` is the single source of truth that
    // T93 also inspects.
    localStorage.removeItem("flightdeck-all-row-collapsed");
    renderWithRouter(<Timeline {...defaultProps} />);
    const allRow = screen.getByTestId("swimlane-all");
    expect(allRow.getAttribute("data-collapsed")).toBe("true");
    expect(screen.getByTestId("swimlane-all-toggle")).toBeInTheDocument();
    expect(screen.queryByTestId("swimlane-all-pulse")).not.toBeInTheDocument();
  });

  it("ALL row expands when localStorage flag reads expanded", () => {
    // The persisted "0" flag reads as expanded; the pulse pane
    // mounts and ``data-collapsed`` flips. Verifies the
    // localStorage round-trip end-to-end through Timeline +
    // AllSwimLane.
    localStorage.setItem("flightdeck-all-row-collapsed", "0");
    renderWithRouter(<Timeline {...defaultProps} />);
    const allRow = screen.getByTestId("swimlane-all");
    expect(allRow.getAttribute("data-collapsed")).toBe("false");
    expect(screen.getByTestId("swimlane-all-pulse")).toBeInTheDocument();
    localStorage.removeItem("flightdeck-all-row-collapsed");
  });

  it("ALL row toggles to expanded when the toggle button is clicked + persists via localStorage", () => {
    // Clicking the toggle button must (a) flip ``data-collapsed``
    // on the wrapper, (b) mount the pulse pane, and (c) write
    // ``"0"`` to localStorage so a future reload comes back
    // expanded. Covers the React-side toggle path that T93
    // exercises end-to-end through Playwright — the unit-level
    // check converges synchronously while T93's polling absorbs
    // the dev-stack render tick.
    localStorage.removeItem("flightdeck-all-row-collapsed");
    renderWithRouter(<Timeline {...defaultProps} />);
    const allRow = screen.getByTestId("swimlane-all");
    expect(allRow.getAttribute("data-collapsed")).toBe("true");
    fireEvent.click(screen.getByTestId("swimlane-all-toggle"));
    expect(allRow.getAttribute("data-collapsed")).toBe("false");
    expect(screen.getByTestId("swimlane-all-pulse")).toBeInTheDocument();
    expect(localStorage.getItem("flightdeck-all-row-collapsed")).toBe("0");
    localStorage.removeItem("flightdeck-all-row-collapsed");
  });

  it("ALL row ignores the CONTEXT filter and always shows the full fleet", () => {
    // matchingSessionIds restricts the FLAVORS section to s1 only,
    // but the ALL row must still surface regardless. Expand it
    // first so the pulse pane is present and the assertion checks
    // the actual fleet-wide overview, not just the toggle bar.
    localStorage.setItem("flightdeck-all-row-collapsed", "0");
    renderWithRouter(
      <Timeline
        {...defaultProps}
        matchingSessionIds={new Set(["s1"])}
      />,
    );
    // research-agent is the only flavor still in the FLAVORS section
    // (coding-agent is culled), but the ALL row still exists.
    expect(screen.getByTestId("swimlane-all")).toBeInTheDocument();
    expect(screen.getByTestId("swimlane-all-pulse")).toBeInTheDocument();
    expect(screen.queryByText("coding-agent")).not.toBeInTheDocument();
    localStorage.removeItem("flightdeck-all-row-collapsed");
  });

  it("renders all flavors when matchingSessionIds is null", () => {
    renderWithRouter(
      <Timeline {...defaultProps} matchingSessionIds={null} />,
    );
    // Both flavors visible -- the cull only fires when filters are on.
    expect(screen.getByText("research-agent")).toBeInTheDocument();
    expect(screen.getByText("coding-agent")).toBeInTheDocument();
  });

  it("renders an AgentStatusBadge per swimlane row", () => {
    // The "X active" label-strip text was dropped in the reshape;
    // per-agent state is now surfaced via AgentStatusBadge at the
    // right edge of the label strip. At least one badge mounts
    // per visible agent row.
    renderWithRouter(<Timeline {...defaultProps} />);
    const badges = screen.getAllByTestId("swimlane-agent-status-badge");
    expect(badges.length).toBeGreaterThanOrEqual(2);
  });

  // ---- Fixed timeline width ----

  it("TIMELINE_WIDTH_PX is 900", () => {
    expect(TIMELINE_WIDTH_PX).toBe(900);
  });

  it("scroll container does not establish either-axis scroll context", () => {
    renderWithRouter(<Timeline {...defaultProps} timeRange="1h" />);
    const scrollEl = screen.getByTestId("timeline-scroll");
    // S-SWIM: overflow-x went hidden→visible so Timeline's natural
    // content width (leftPanelWidth + 900px) extends INTO Fleet's
    // main-scroll context. Without the flip Fleet saw scrollWidth
    // === clientWidth and the horizontal scrollbar never appeared
    // even on viewports where the timeline was visibly truncated.
    expect(scrollEl.style.overflowX).toBe("visible");
    // overflow-y: clip (NOT hidden) does not create a scroll
    // container, so the sticky time axis stays pinned against
    // Fleet.tsx's outer vertical scroller as flavor rows scroll past.
    expect(scrollEl.style.overflowY).toBe("clip");
  });

  // ---- Relative time axis labels ----

  it("time axis renders exactly 6 labels at 5m", () => {
    const { container } = renderWithRouter(<Timeline {...defaultProps} timeRange="5m" />);
    // Find labels inside the time axis row (h-7 sibling div with the
    // relative class). Match all the absolute font-mono text spans.
    const labels = container.querySelectorAll(
      ".h-7 span.absolute.font-mono.text-\\[11px\\]",
    );
    expect(labels).toHaveLength(6);
  });

  it("rightmost time axis label is 'now'", () => {
    renderWithRouter(<Timeline {...defaultProps} timeRange="5m" />);
    expect(screen.getByTestId("axis-label-now")).toHaveTextContent("now");
  });

  it("leftmost label at 5m shows '5m'", () => {
    const { container } = renderWithRouter(<Timeline {...defaultProps} timeRange="5m" />);
    const labels = container.querySelectorAll(
      ".h-7 span.absolute.font-mono.text-\\[11px\\]",
    );
    expect(labels[0]).toHaveTextContent("5m");
  });

  it("leftmost label at 1m is '1m' and middle labels use 's' suffix", () => {
    const { container } = renderWithRouter(<Timeline {...defaultProps} timeRange="1m" />);
    const labels = container.querySelectorAll(
      ".h-7 span.absolute.font-mono.text-\\[11px\\]",
    );
    // formatRelativeLabel(60_000) returns "1m" because 60 < 60 is false.
    // Either "60s" or "1m" is acceptable per the spec; we get "1m".
    expect(labels[0].textContent).toMatch(/^(60s|1m)$/);
    // Middle labels (i=1..4) should all be in seconds at 1m (48s, 36s, 24s, 12s)
    for (let i = 1; i < labels.length - 1; i++) {
      expect(labels[i].textContent).toMatch(/^\d+s$/);
    }
  });

  it("paused timeline shows 'paused' instead of 'now'", () => {
    renderWithRouter(
      <Timeline
        {...defaultProps}
        timeRange="5m"
        paused
        pausedAt={new Date()}
      />,
    );
    expect(screen.getByTestId("axis-label-paused")).toHaveTextContent("paused");
    expect(screen.queryByTestId("axis-label-now")).toBeNull();
  });

  // ---- Vertical grid lines ----

  it("renders 6 vertical grid lines in the right panel overlay", () => {
    renderWithRouter(<Timeline {...defaultProps} timeRange="5m" />);
    const overlay = screen.getByTestId("timeline-grid-overlay");
    // 5 non-now lines + 1 now line = 6 children total
    const lineChildren = overlay.querySelectorAll(":scope > div");
    expect(lineChildren).toHaveLength(6);
  });

  it("the rightmost grid line uses var(--accent) (the 'now' line)", () => {
    renderWithRouter(<Timeline {...defaultProps} timeRange="5m" />);
    const nowLine = screen.getByTestId("grid-line-now");
    expect((nowLine as HTMLElement).style.background).toBe("var(--accent)");
  });

  it("non-now grid lines use var(--border)", () => {
    renderWithRouter(<Timeline {...defaultProps} timeRange="5m" />);
    // Index 0..4 are the non-now lines. var(--border) is the
    // medium-brightness border color (between --border-subtle and
    // --border-strong) -- visible through row backgrounds without
    // competing with event circles.
    for (let i = 0; i < 5; i++) {
      const line = screen.getByTestId(`grid-line-${i}`);
      expect((line as HTMLElement).style.background).toBe("var(--border)");
    }
  });

  it("insets the time scale by half a circle plus the buffer at each end", () => {
    expect(TIMELINE_SCALE_INSET_PX).toBe(8 + EVENT_CIRCLE_SIZE / 2);
    renderWithRouter(<Timeline {...defaultProps} timeRange="1h" />);
    // Grid line 0 is the window's start, the now line its end: the
    // scale's range is [19, 881] on the 900 px canvas.
    expect(screen.getByTestId("grid-line-0").style.left).toBe(`${TIMELINE_SCALE_INSET_PX}px`);
    expect(screen.getByTestId("grid-line-now").style.left).toBe(
      `${TIMELINE_WIDTH_PX - TIMELINE_SCALE_INSET_PX}px`,
    );
  });

  it.each(["1m", "5m", "1h"] as const)("puts each time axis label on its grid line at %s", (range) => {
    const { container } = renderWithRouter(<Timeline {...defaultProps} timeRange={range} />);
    const labels = container.querySelectorAll<HTMLElement>(
      ".h-7 span.absolute.font-mono.text-\\[11px\\]",
    );
    expect(labels).toHaveLength(6);
    const lines = [0, 1, 2, 3, 4].map((i) => screen.getByTestId(`grid-line-${i}`));
    lines.push(screen.getByTestId("grid-line-now"));
    labels.forEach((label, i) => {
      expect(parseFloat(label.style.left)).toBeCloseTo(parseFloat(lines[i]!.style.left), 6);
    });
  });

  it("grid overlay has pointerEvents: none so it does not block clicks", () => {
    renderWithRouter(<Timeline {...defaultProps} timeRange="5m" />);
    const overlay = screen.getByTestId("timeline-grid-overlay");
    expect((overlay as HTMLElement).style.pointerEvents).toBe("none");
  });

  it("grid overlay is positioned only over the right panel at the default left panel width", () => {
    renderWithRouter(<Timeline {...defaultProps} timeRange="5m" />);
    const overlay = screen.getByTestId("timeline-grid-overlay");
    // LEFT_PANEL_DEFAULT_WIDTH (460px) offset keeps the lines out of
    // the flavor labels column. The left panel is now resizable;
    // this test locks in the default without regression.
    expect((overlay as HTMLElement).style.left).toBe("460px");
    expect((overlay as HTMLElement).style.width).toBe("900px");
  });

  it("uses LEFT_PANEL_DEFAULT_WIDTH when no stored preference exists", () => {
    localStorage.removeItem("flightdeck-left-panel-width");
    renderWithRouter(<Timeline {...defaultProps} />);
    const overlay = screen.getByTestId("timeline-grid-overlay");
    expect((overlay as HTMLElement).style.left).toBe("460px");
  });

  it("reads the stored width from localStorage on mount", () => {
    localStorage.setItem("flightdeck-left-panel-width", "360");
    renderWithRouter(<Timeline {...defaultProps} />);
    const overlay = screen.getByTestId("timeline-grid-overlay");
    expect((overlay as HTMLElement).style.left).toBe("360px");
    localStorage.removeItem("flightdeck-left-panel-width");
  });

  it("clamps stored widths below LEFT_PANEL_MIN_WIDTH to the minimum", () => {
    localStorage.setItem("flightdeck-left-panel-width", "100");
    renderWithRouter(<Timeline {...defaultProps} />);
    const overlay = screen.getByTestId("timeline-grid-overlay");
    expect((overlay as HTMLElement).style.left).toBe("200px");
    localStorage.removeItem("flightdeck-left-panel-width");
  });

  it("clamps stored widths above LEFT_PANEL_MAX_WIDTH to the maximum", () => {
    localStorage.setItem("flightdeck-left-panel-width", "9999");
    renderWithRouter(<Timeline {...defaultProps} />);
    const overlay = screen.getByTestId("timeline-grid-overlay");
    // LEFT_PANEL_MAX_WIDTH bumped 500→640 so operators can drag
    // wide enough for long names + full pill chrome.
    expect((overlay as HTMLElement).style.left).toBe("640px");
    localStorage.removeItem("flightdeck-left-panel-width");
  });

  it("exposes a resize handle on the time axis sticky spacer", () => {
    // The handle moved from the FLAVORS header to the time axis row's
    // sticky left spacer so it stays visible during vertical scroll.
    // Hit area widened 6→10px to make the grab target reliable
    // without changing the visible 1-px column border.
    renderWithRouter(<Timeline {...defaultProps} />);
    const handle = screen.getByTestId("left-panel-resize-handle");
    expect(handle).toBeInTheDocument();
    expect((handle as HTMLElement).style.cursor).toBe("col-resize");
    expect((handle as HTMLElement).style.width).toBe("10px");
  });

  it("keeps the resize handle with the sticky label column while the swimlane scrolls sideways", () => {
    localStorage.setItem("flightdeck-left-panel-width", "400");
    renderWithRouter(<Timeline {...defaultProps} />);
    const handle = screen.getByTestId("left-panel-resize-handle");
    // Sticky at the column's edge (the strip straddles it), in a track
    // that spans the content and lets the pointer through beside it.
    expect(handle.style.position).toBe("sticky");
    expect(handle.style.left).toBe("395px");
    expect(handle.style.pointerEvents).toBe("auto");
    const track = handle.parentElement!;
    expect(track.style.position).toBe("absolute");
    expect(track.style.pointerEvents).toBe("none");
    localStorage.removeItem("flightdeck-left-panel-width");
  });

  it("swimlane-agent-name-link carries the 3rem min-width floor", () => {
    // Anti-collapse contract: the link MUST keep a readable head at
    // the 200-px panel floor. The floor is a 3-rem inline minWidth
    // on the Link element; T94 exercises the layout end-to-end.
    // This unit assertion locks the spec so a future refactor that
    // drops the inline style (or reverts to ``min-w-0`` on the
    // className) fails fast in the unit suite rather than waiting
    // for the E2E run.
    renderWithRouter(<Timeline {...defaultProps} />);
    const links = screen.getAllByTestId("swimlane-agent-name-link");
    expect(links.length).toBeGreaterThan(0);
    for (const link of links) {
      expect((link as HTMLElement).style.minWidth).toBe("3rem");
    }
  });
});
