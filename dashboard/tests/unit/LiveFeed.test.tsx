import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, fireEvent, within } from "@testing-library/react";
import { LiveFeed } from "@/components/fleet/LiveFeed";
import { createRunLink } from "@/lib/run-link";
import type { AgentEvent, FeedEvent } from "@/lib/types";
import { AA_NORMAL_TEXT, paintRatio, readThemeTokens, textPaints, THEMES } from "./support/theme-contrast";

function makeEvent(overrides: Partial<AgentEvent> & { id: string }): AgentEvent {
  return {
    session_id: "s1",
    flavor: "research-agent",
    event_type: "post_call",
    model: "claude-sonnet-4-20250514",
    tokens_input: 100,
    tokens_output: 50,
    tokens_total: 150,
    latency_ms: 1200,
    tool_name: null,
    has_content: false,
    occurred_at: "2026-04-07T10:00:00Z",
    ...overrides,
  };
}

function makeFeedEvent(event: Partial<AgentEvent> & { id: string }, arrivedAt?: number): FeedEvent {
  const t = arrivedAt ?? Date.now();
  // Mirror arrivedAt into occurred_at so tests that assert "newest
  // first by arrivedAt" keep their intent after the sort moved to the
  // server-assigned occurred_at (Bug 1 fix in LiveFeed.tsx).
  return {
    arrivedAt: t,
    event: makeEvent({ occurred_at: new Date(t).toISOString(), ...event }),
  };
}

const mockFeedEvents: FeedEvent[] = [
  makeFeedEvent({ id: "e1", event_type: "session_start", model: null, tokens_total: null, latency_ms: null }, 1000),
  makeFeedEvent({ id: "e2", event_type: "post_call" }, 2000),
  makeFeedEvent({ id: "e3", event_type: "tool_call", tool_name: "web_search", model: null, tokens_total: null }, 3000),
];

/** What the drawn rows say in their Detail column, top to bottom. */
function drawnDetails(): (string | null)[] {
  return screen.getAllByTestId("feed-detail").map((detail) => detail.textContent);
}

describe("LiveFeed", () => {
  it("renders event rows with correct badge text", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    expect(screen.getByText("START")).toBeInTheDocument();
    expect(screen.getByText("LLM CALL")).toBeInTheDocument();
    expect(screen.getByText("TOOL")).toBeInTheDocument();
  });

  it("flavor column shows flavor name", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    const flavorTexts = screen.getAllByText("research-agent");
    expect(flavorTexts.length).toBeGreaterThanOrEqual(1);
  });

  it("badge matches event type", () => {
    const events = [makeFeedEvent({ id: "e1", event_type: "policy_warn", model: null })];
    render(<LiveFeed events={events} onEventClick={() => {}} />);
    expect(screen.getByText("WARN")).toBeInTheDocument();
  });

  it("keeps a long type label on one truncating line inside its pill", () => {
    render(
      <LiveFeed
        events={[makeFeedEvent({ id: "e-long", event_type: "mcp_prompt_get", model: null }, 1000)]}
        onEventClick={() => {}}
      />,
    );
    const badge = screen.getByTestId("feed-badge");
    expect(badge.textContent).toBe("MCP PROMPT FETCHED");
    // The label sits in a single-line, overflow-clipped element so a
    // long label ends in an ellipsis instead of wrapping out of the
    // fixed-height pill.
    const label = badge.firstElementChild as HTMLElement;
    expect(label.className).toContain("whitespace-nowrap");
    expect(label.className).toContain("overflow-hidden");
    expect(badge.style.minWidth).toBe("0px");
  });

  it("cuts a detail line longer than its column in the text, never the provider logo", () => {
    render(
      <LiveFeed
        events={[
          makeFeedEvent({
            id: "e-long",
            model: "claude-sonnet-4-5-20250929",
            tokens_input: 74000,
            tokens_output: 107,
            tokens_total: 74107,
            latency_ms: 2300,
            payload: { provider_metadata: { output_tokens_source: "split" } },
          }),
        ]}
        onEventClick={() => {}}
      />,
    );
    const text = screen.getByTestId("feed-detail");
    const line = "claude-sonnet-4-5-20250929 · 74,107 tok · 2300ms · output estimated";
    expect(text.textContent).toBe(line);
    expect(text).toHaveClass("truncate");
    // The whole line stays readable on hover.
    expect(text.parentElement).toHaveAttribute("title", line);
    expect(text.previousElementSibling).toHaveClass("shrink-0");
  });

  it("new event appends (renders additional row)", () => {
    const { rerender } = render(
      <LiveFeed events={mockFeedEvents.slice(0, 2)} onEventClick={() => {}} />
    );
    expect(screen.getAllByTestId("feed-row")).toHaveLength(2);

    rerender(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    expect(screen.getAllByTestId("feed-row")).toHaveLength(3);
  });

  it("newest arrival appears at top (reverse of array order)", () => {
    // fe1 arrived first (1000), fe3 arrived last (3000)
    // After reverse, fe3 should be first rendered row
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    const rows = screen.getAllByTestId("feed-row");
    // First row should be TOOL (e3, arrivedAt=3000, last in array → first after reverse)
    const firstBadge = rows[0].querySelector("[data-testid='feed-badge']");
    expect(firstBadge?.textContent).toBe("TOOL");
    // Last row should be START (e1, arrivedAt=1000, first in array → last after reverse)
    const lastBadge = rows[2].querySelector("[data-testid='feed-badge']");
    expect(lastBadge?.textContent).toBe("START");
  });

  it("timestamp shows arrivedAt time", () => {
    const events = [makeFeedEvent({ id: "e1" }, new Date("2026-04-09T16:20:19Z").getTime())];
    render(<LiveFeed events={events} onEventClick={() => {}} />);
    expect(screen.getByTestId("feed-timestamp")).toBeInTheDocument();
  });

  it("counts the events it holds", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    expect(screen.getByTestId("feed-count").textContent).toBe("3 events");
  });

  it("caps at 500 events: the newest 500, the newest first", () => {
    // The cap comes before the type filter, so with a filter on the feed
    // holds 500 events, says so, and draws only the tool calls among them.
    // Drawing all 500 rows takes seconds on a slow machine.
    const toolCalls: Record<number, string> = {
      0: "the oldest",
      19: "the last one dropped",
      20: "the first one kept",
      21: "the second one kept",
      270: "one in the middle",
      519: "the newest",
    };
    const events = Array.from({ length: 520 }, (_, i) =>
      makeFeedEvent(i in toolCalls ? { id: `e${i}`, event_type: "tool_call", tool_name: toolCalls[i]! } : { id: `e${i}` }, i),
    );
    render(<LiveFeed events={events} onEventClick={() => {}} activeFilter="Tools" />);
    expect(screen.getByTestId("feed-count").textContent).toBe("4 of 500 events");
    expect(drawnDetails()).toEqual(["the newest", "one in the middle", "the second one kept", "the first one kept"]);
  });

  it("row click calls onEventClick with AgentEvent", () => {
    const onEventClick = vi.fn();
    render(<LiveFeed events={mockFeedEvents} onEventClick={onEventClick} />);
    const rows = screen.getAllByTestId("feed-row");
    fireEvent.click(rows[0]); // first visible = last in array (e3) after reverse
    expect(onEventClick).toHaveBeenCalledWith(mockFeedEvents[2].event);
  });

  it("empty state shows waiting message", () => {
    render(<LiveFeed events={[]} onEventClick={() => {}} />);
    expect(screen.getByText("Waiting for events...")).toBeInTheDocument();
  });

  it("resize handle exists", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    expect(screen.getByTestId("feed-resize-handle")).toBeInTheDocument();
  });

  it("filter hides non-matching events", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} activeFilter="Tools" />);
    const rows = screen.getAllByTestId("feed-row");
    expect(rows).toHaveLength(1);
    expect(screen.getByText("TOOL")).toBeInTheDocument();
    expect(screen.queryByText("START")).not.toBeInTheDocument();
    expect(screen.queryByText("LLM CALL")).not.toBeInTheDocument();
  });

  it("column headers render", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    const headers = screen.getByTestId("feed-column-headers");
    expect(headers).toBeInTheDocument();
    expect(headers.textContent).toContain("Agent");
    expect(headers.textContent).toContain("Run");
    expect(headers.textContent).toContain("Type");
    expect(headers.textContent).toContain("Detail");
    expect(headers.textContent).toContain("Time");
  });

  it("session ID shows 8 chars", () => {
    const events = [makeFeedEvent({ id: "e1", session_id: "abcdef1234567890" })];
    render(<LiveFeed events={events} onEventClick={() => {}} />);
    expect(screen.getByText("abcdef12")).toBeInTheDocument();
  });

  it("column header is not static positioned", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    const headers = screen.getByTestId("feed-column-headers");
    expect(headers.style.position || headers.className).toContain("absolute");
  });

  it("filtered count shows N of M", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} activeFilter="Tools" />);
    expect(screen.getByTestId("feed-count").textContent).toBe("1 of 3 events");
  });

  it("filter label in header", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} activeFilter="Policy" />);
    expect(screen.getByTestId("feed-filter-label")).toBeInTheDocument();
  });

  it("filter label click clears filter", () => {
    const onFilterChange = vi.fn();
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} activeFilter="Tools" onFilterChange={onFilterChange} />);
    fireEvent.click(screen.getByTestId("feed-filter-label"));
    expect(onFilterChange).toHaveBeenCalledWith(null);
  });

  it("paused header shows queue count", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} isPaused={true} queueLength={7} />);
    expect(screen.getByTestId("feed-count").textContent).toContain("7 events waiting");
  });

  it("catching up header shows during drain", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} catchingUp={true} />);
    expect(screen.getByTestId("feed-catching-up")).toBeInTheDocument();
    expect(screen.getByText("Catching up...")).toBeInTheDocument();
  });

  it("cap indicator shows oldest dropped at 1000", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} isPaused={true} queueLength={1000} />);
    expect(screen.getByTestId("feed-count").textContent).toContain("oldest dropped");
  });

  it("under cap shows amber waiting text", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} isPaused={true} queueLength={500} />);
    const count = screen.getByTestId("feed-count");
    expect(count.textContent).toContain("500 events waiting");
    expect(count.textContent).not.toContain("oldest dropped");
  });

  it("default sort is time descending (newest first)", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    const rows = screen.getAllByTestId("feed-row");
    const firstBadge = rows[0].querySelector("[data-testid='feed-badge']");
    expect(firstBadge?.textContent).toBe("TOOL"); // arrivedAt=3000, newest
  });

  it("click flavor header sorts by flavor ascending", () => {
    const events = [
      makeFeedEvent({ id: "e1", flavor: "zeta-agent" }, 1000),
      makeFeedEvent({ id: "e2", flavor: "alpha-agent" }, 2000),
    ];
    render(<LiveFeed events={events} onEventClick={() => {}} />);
    fireEvent.click(screen.getByTestId("feed-col-flavor"));
    const rows = screen.getAllByTestId("feed-row");
    expect(rows[0].textContent).toContain("alpha-agent");
  });

  it("sort indicator shows arrow", () => {
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} />);
    // Default: time col has ↓
    const timeCol = screen.getByTestId("feed-col-time");
    expect(timeCol.textContent).toContain("↓");
  });

  it("non-time sort triggers onPause", () => {
    const onPause = vi.fn();
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} onPause={onPause} />);
    fireEvent.click(screen.getByTestId("feed-col-flavor"));
    expect(onPause).toHaveBeenCalled();
  });

  it("return to live resets sort and calls onResume", () => {
    const onResume = vi.fn();
    render(<LiveFeed events={mockFeedEvents} onEventClick={() => {}} onPause={() => {}} onResume={onResume} />);
    fireEvent.click(screen.getByTestId("feed-col-flavor"));
    expect(screen.getByTestId("sort-pause-banner")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Return to live"));
    expect(onResume).toHaveBeenCalled();
  });
});

// --------------------------------------------------------------------
// MCP discovery events hide-by-default in the live feed.
//
// The feed receives the full upstream event stream and applies the
// discovery filter BEFORE the FEED_MAX_EVENTS cap so that the cap
// reflects "last N visible" rather than "last N raw of which some
// are hidden". The activeFilter ("MCP" pill etc.) composes on top —
// counts shown to the operator are visible-only.
// --------------------------------------------------------------------

describe("LiveFeed — discovery hide", () => {
  const mixedEvents: FeedEvent[] = [
    makeFeedEvent({ id: "e1", event_type: "session_start", model: null, tokens_total: null, latency_ms: null }, 1000),
    makeFeedEvent({ id: "e2", event_type: "mcp_tool_list", model: null, tokens_total: null, latency_ms: null }, 2000),
    makeFeedEvent({ id: "e3", event_type: "mcp_tool_call", tool_name: "echo", model: null, tokens_total: null, latency_ms: null }, 3000),
    makeFeedEvent({ id: "e4", event_type: "mcp_resource_list", model: null, tokens_total: null, latency_ms: null }, 4000),
    makeFeedEvent({ id: "e5", event_type: "mcp_resource_read", model: null, tokens_total: null, latency_ms: null }, 5000),
    makeFeedEvent({ id: "e6", event_type: "mcp_prompt_list", model: null, tokens_total: null, latency_ms: null }, 6000),
    makeFeedEvent({ id: "e7", event_type: "mcp_prompt_get", model: null, tokens_total: null, latency_ms: null }, 7000),
  ];

  beforeEach(() => {
    localStorage.clear();
  });

  it("hides discovery events by default (off)", () => {
    render(<LiveFeed events={mixedEvents} onEventClick={() => {}} />);
    // 7 input events - 3 discovery types = 4 visible:
    // session_start + mcp_tool_call + mcp_resource_read + mcp_prompt_get.
    expect(screen.getAllByTestId("feed-row")).toHaveLength(4);
    expect(screen.queryByText("MCP TOOLS DISCOVERED")).not.toBeInTheDocument();
    expect(screen.queryByText("MCP RESOURCES DISCOVERED")).not.toBeInTheDocument();
    expect(screen.queryByText("MCP PROMPTS DISCOVERED")).not.toBeInTheDocument();
    // Usage events still visible.
    expect(screen.getByText("MCP TOOL CALL")).toBeInTheDocument();
    expect(screen.getByText("MCP RESOURCE READ")).toBeInTheDocument();
    expect(screen.getByText("MCP PROMPT FETCHED")).toBeInTheDocument();
  });

  it("shows discovery events when preference is on", () => {
    localStorage.setItem("flightdeck.feed.showDiscoveryEvents", "true");
    render(<LiveFeed events={mixedEvents} onEventClick={() => {}} />);
    // All 7 visible.
    expect(screen.getAllByTestId("feed-row")).toHaveLength(7);
    expect(screen.getByText("MCP TOOLS DISCOVERED")).toBeInTheDocument();
    expect(screen.getByText("MCP RESOURCES DISCOVERED")).toBeInTheDocument();
    expect(screen.getByText("MCP PROMPTS DISCOVERED")).toBeInTheDocument();
  });

  it("count reflects visible-events rule when MCP filter is active and discovery is off", () => {
    render(
      <LiveFeed
        events={mixedEvents}
        onEventClick={() => {}}
        activeFilter="MCP"
      />,
    );
    // Discovery hidden, MCP filter active → 3 use events visible
    // (call/read/get). Capped count = 6 visible MCP-or-not in feed
    // after discovery hide; "X of Y" reads "3 of 4" because the
    // session_start row is not in the MCP group.
    expect(screen.getByTestId("feed-count").textContent).toBe("3 of 4 events");
  });

  it("count reflects visible-events rule when MCP filter is active and discovery is on", () => {
    localStorage.setItem("flightdeck.feed.showDiscoveryEvents", "true");
    render(
      <LiveFeed
        events={mixedEvents}
        onEventClick={() => {}}
        activeFilter="MCP"
      />,
    );
    // All 7 events; 6 are MCP, 1 is session_start → "6 of 7".
    expect(screen.getByTestId("feed-count").textContent).toBe("6 of 7 events");
  });

  it("discovery filter applies BEFORE the FEED_MAX_EVENTS cap", () => {
    // 600 events: 300 discovery (mcp_tool_list) + 300 usage. Discovery
    // hidden → the 300 usage events stay within the 500 cap, so all 300
    // are held, the oldest included; a cap taken first would leave 250 of
    // them. The MCP filter, whose group discovery events are in, draws only
    // the two usage events of that group, the oldest and the newest.
    const mcpCalls: Record<number, string> = { 1: "the oldest usage", 599: "the newest usage" };
    const burst: FeedEvent[] = Array.from({ length: 600 }, (_, i) => {
      const event =
        i % 2 === 0
          ? { event_type: "mcp_tool_list" as const, model: null }
          : i in mcpCalls
            ? { event_type: "mcp_tool_call" as const, model: null, tool_name: mcpCalls[i]! }
            : {};
      return makeFeedEvent({ id: `e${i}`, ...event }, 1000 + i);
    });
    render(<LiveFeed events={burst} onEventClick={() => {}} activeFilter="MCP" />);
    expect(screen.getByTestId("feed-count").textContent).toBe("2 of 300 events");
    expect(drawnDetails()).toEqual(["the newest usage", "the oldest usage"]);
    // No discovery rows.
    expect(screen.queryByText("MCP TOOLS DISCOVERED")).not.toBeInTheDocument();
  });
});

describe("LiveFeed yielding height to the per-agent modal's lanes", () => {
  beforeEach(() => localStorage.clear());
  const frame = () => screen.getByTestId("feed-body-frame");

  it("takes no more than the cap", () => {
    const { rerender } = render(<LiveFeed events={[]} onEventClick={() => {}} maxBodyHeight={150} />);
    // The default 240 px, capped.
    expect(frame().style.height).toBe("150px");
    // A cap above the operator's height leaves it as it is.
    rerender(<LiveFeed events={[]} onEventClick={() => {}} maxBodyHeight={400} />);
    expect(frame().style.height).toBe("240px");
  });

  it("keeps the operator's height once they drag the resize handle", () => {
    render(<LiveFeed events={[]} onEventClick={() => {}} maxBodyHeight={150} />);
    expect(frame().style.height).toBe("150px");
    const handle = screen.getByTestId("feed-resize-handle");
    fireEvent.mouseDown(handle, { clientY: 500 });
    // Dragged 100 px up from the 150 px it showed.
    fireEvent.mouseMove(document, { clientY: 400 });
    fireEvent.mouseUp(document);
    expect(frame().style.height).toBe("250px");
  });

  it("ignores no cap: the Fleet's feed keeps its own height", () => {
    render(<LiveFeed events={[]} onEventClick={() => {}} />);
    expect(frame().style.height).toBe("240px");
  });
});

describe("LiveFeed linked to the per-agent modal's run lanes", () => {
  const twoRuns: FeedEvent[] = [
    makeFeedEvent({ id: "a1", session_id: "run-a" }, 1000),
    makeFeedEvent({ id: "a2", session_id: "run-a" }, 2000),
    makeFeedEvent({ id: "b1", session_id: "run-b" }, 3000),
  ];
  const rowOf = (eventId: string) =>
    screen.getAllByTestId("feed-row").find((r) => r.getAttribute("data-feed-event-id") === eventId)!;
  const litRows = () =>
    screen
      .getAllByTestId("feed-row")
      .filter((r) => r.getAttribute("data-linked") === "true")
      .map((r) => r.getAttribute("data-feed-event-id"))
      .sort();

  it("lights the rows of the run the link names", () => {
    const link = createRunLink();
    render(<LiveFeed events={twoRuns} onEventClick={() => {}} runLink={link} />);
    expect(litRows()).toEqual([]);
    act(() => link.set("run-a"));
    expect(litRows()).toEqual(["a1", "a2"]);
    act(() => link.set(null));
    expect(litRows()).toEqual([]);
  });

  it("keeps a lit row's run id and time readable on its tint in both themes", () => {
    const link = createRunLink();
    render(<LiveFeed events={twoRuns} onEventClick={() => {}} runLink={link} />);
    act(() => link.set("run-a"));
    const tokens = readThemeTokens();
    const time = within(rowOf("a1")).getByTestId("feed-timestamp").textContent;
    const cells = textPaints(rowOf("a1")).filter((paint) => ["run-a", time].includes(paint.text));
    expect(cells).toHaveLength(2);
    for (const cell of cells) {
      expect(cell.backgrounds, `${cell.text} is on the tint`).toHaveLength(1);
      for (const theme of THEMES) {
        expect(paintRatio(tokens[theme], cell, "var(--bg)"), `${theme}: ${cell.text}`).toBeGreaterThanOrEqual(
          AA_NORMAL_TEXT,
        );
      }
    }
    expect(textPaints(within(rowOf("b1")).getByTestId("feed-session-id"))[0]!.color).toBe("var(--muted-text)");
  });

  it("puts the hovered row's run and event on the link, once per run move", () => {
    const link = createRunLink();
    const listener = vi.fn();
    link.subscribe(listener);
    render(<LiveFeed events={twoRuns} onEventClick={() => {}} runLink={link} />);

    fireEvent.mouseOver(rowOf("a1"));
    expect(link.get()).toEqual({ run: "run-a", eventId: "a1" });
    // From one row of a run to the next: one change, the run stays lit.
    fireEvent.mouseOver(rowOf("a2"));
    expect(link.get()).toEqual({ run: "run-a", eventId: "a2" });
    expect(listener).toHaveBeenCalledTimes(2);
    expect(litRows()).toEqual(["a1", "a2"]);

    fireEvent.mouseLeave(screen.getByTestId("feed-body"));
    expect(link.get()).toEqual({ run: null, eventId: null });
  });

  it("without a link (the Fleet page) keeps its rows as they were: no run attributes, no light", () => {
    render(<LiveFeed events={twoRuns} onEventClick={() => {}} />);
    const rows = screen.getAllByTestId("feed-row");
    expect(rows).toHaveLength(3);
    for (const row of rows) {
      expect(row).not.toHaveAttribute("data-run-id");
      expect(row).not.toHaveAttribute("data-feed-event-id");
      expect(row).not.toHaveAttribute("data-linked");
    }
    fireEvent.mouseOver(rows[0]!);
    expect(screen.getByTestId("feed-body")).not.toHaveAttribute("tabindex");
  });

  it("with a link, its rows are a focus target for script, not for Tab", () => {
    render(<LiveFeed events={twoRuns} onEventClick={() => {}} runLink={createRunLink()} />);
    expect(screen.getByTestId("feed-body")).toHaveAttribute("tabindex", "-1");
  });

  it("says what it is given when it has no rows", () => {
    const { rerender } = render(<LiveFeed events={[]} onEventClick={() => {}} />);
    expect(screen.getByTestId("feed-empty")).toHaveTextContent("Waiting for events...");
    rerender(
      <LiveFeed events={[]} onEventClick={() => {}} emptyText="No events from run 1a2b3c4d in this window" />,
    );
    expect(screen.getByTestId("feed-empty")).toHaveTextContent("No events from run 1a2b3c4d in this window");
  });

  it("draws the header slot after the counts", () => {
    render(
      <LiveFeed events={twoRuns} onEventClick={() => {}} headerExtra={<button type="button">Run chip</button>} />,
    );
    const chip = screen.getByRole("button", { name: "Run chip" });
    expect(screen.getByTestId("feed-count").compareDocumentPosition(chip) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
