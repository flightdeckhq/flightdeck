import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { Fleet } from "@/pages/Fleet";
import { FEED_MAX_EVENTS, PAUSE_QUEUE_MAX_EVENTS } from "@/lib/constants";
import { eventsCache } from "@/hooks/useSessionEvents";
import { openLiveBatches } from "@/lib/live-batch";
import type { AgentEvent, FeedEvent } from "@/lib/types";

// What the Fleet page does with a batch of live events: one render for all
// of them, each in the live feed up to its cap, each in its run's cached
// list for the swimlane, and in the queue instead while the page is paused.

const page = vi.hoisted(() => ({
  onEvents: (_: unknown[]) => {},
  feed: [] as FeedEvent[],
  versions: {} as Record<string, number>,
  renders: 0,
  noEvents: [],
  noFlavors: [],
}));

vi.mock("@/hooks/useFleetWindow", () => ({
  useFleetWindow: (_range: unknown, onEvents: (events: unknown[]) => void) => {
    page.onEvents = onEvents;
    return { flavors: page.noFlavors, loading: false, error: null, windowEvents: page.noEvents };
  },
}));
vi.mock("@/components/timeline/Timeline", () => ({
  Timeline: (props: { sessionVersions: Record<string, number> }) => {
    page.versions = props.sessionVersions;
    return null;
  },
}));
vi.mock("@/components/fleet/FleetPanel", () => ({ FleetPanel: () => null }));
vi.mock("@/components/fleet/LiveFeed", () => ({
  LiveFeed: (props: { events: FeedEvent[] }) => {
    page.renders += 1;
    page.feed = props.events;
    return null;
  },
}));
vi.mock("@/components/fleet/EventDetailDrawer", () => ({ EventDetailDrawer: () => null }));
vi.mock("@/components/session/SessionDrawer", () => ({ SessionDrawer: () => null }));
vi.mock("@/components/agents/PerAgentSwimlaneModal", () => ({
  PerAgentSwimlaneModal: () => null,
  usePerAgentModalTarget: () => ({ agent: null, open: () => {}, close: () => {} }),
}));
// jsdom has no ResizeObserver, which the swimlane's scroll uses.
vi.stubGlobal(
  "ResizeObserver",
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
);

/** When this file's first event happened: every event is inside the
 *  page's one-minute window and none is ahead of its clock. */
const START_MS = Date.now() - 30_000;

/** ``count`` events from number ``from`` on, a millisecond apart, taking
 *  turns between ``runs``. */
function events(from: number, count: number, runs = ["run-a"]): AgentEvent[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `e${from + i}`,
    session_id: runs[i % runs.length],
    event_type: "tool_call",
    occurred_at: new Date(START_MS + from + i).toISOString(),
  })) as AgentEvent[];
}

const batch = (list: AgentEvent[]) => act(() => page.onEvents(list));
const ids = (list: { id: string }[]) => list.map((e) => e.id);
const shown = () => ids(page.feed.map((fe) => fe.event));

beforeEach(() => {
  eventsCache.clear();
  page.renders = 0;
  render(<Fleet />);
});

describe("the Fleet page and a batch of live events", () => {
  it("renders once for a burst across several runs, and misses none of its events", () => {
    const burst = events(0, 90, ["run-a", "run-b", "run-c"]);
    const before = page.renders;
    batch(burst);
    expect(page.renders - before).toBe(1);
    expect(shown()).toEqual(ids(burst));
    // The swimlane re-reads each run once.
    expect(page.versions).toEqual({ "run-a": 1, "run-b": 1, "run-c": 1 });
    for (const run of ["run-a", "run-b", "run-c"]) {
      expect(ids(eventsCache.get(run)!)).toEqual(ids(burst.filter((e) => e.session_id === run)));
    }
  });

  it("keeps the newest events up to the cap, across batches and within one", () => {
    batch(events(0, 300));
    batch(events(300, 300));
    expect(shown()).toEqual(ids(events(100, FEED_MAX_EVENTS)));
    batch(events(600, 2000));
    expect(shown()).toEqual(ids(events(2600 - FEED_MAX_EVENTS, FEED_MAX_EVENTS)));
    // The swimlane's list has no cap.
    expect(eventsCache.get("run-a")).toHaveLength(2600);
  });

  it("shows an event once, whichever batches bring it", () => {
    batch(events(0, 3));
    batch(events(1, 4));
    expect(shown()).toEqual(ids(events(0, 5)));
  });

  it("shows what arrived before a pause and was still waiting", () => {
    const [first, waiting] = events(0, 2) as [AgentEvent, AgentEvent];
    const live = openLiveBatches((frames) => page.onEvents(frames.map((frame) => JSON.parse(frame))));
    act(() => live.receive(JSON.stringify(first)));
    act(() => live.receive(JSON.stringify(waiting)));
    expect(shown()).toEqual([first.id]);
    fireEvent.click(screen.getByTestId("pause-btn"));
    expect(shown()).toEqual([first.id, waiting.id]);
    expect(screen.queryByTestId("queue-count")).toBeNull();
    live.end();
  });

  it("holds the batches back while paused, up to the queue's cap", () => {
    batch(events(0, 2));
    fireEvent.click(screen.getByTestId("pause-btn"));
    batch(events(2, 50));
    batch(events(52, 50));
    expect(screen.getByTestId("queue-count")).toHaveTextContent("100 events waiting");
    expect(shown()).toEqual(ids(events(0, 2)));
    batch(events(102, PAUSE_QUEUE_MAX_EVENTS));
    expect(screen.getByTestId("queue-count")).toHaveTextContent("1,000 events buffered (oldest dropped)");
  });
});
