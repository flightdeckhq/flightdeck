import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

// The Fleet page's window and the live stream: the first open loads the
// window's events once more and nothing else (an event stored between
// the load and the open reaches the page no other way); a reconnect
// loads the window and the roster again.

vi.mock("@/lib/api", () => ({
  fetchFleet: vi.fn(async () => ({
    agents: [],
    total: 0,
    page: 1,
    per_page: 200,
    context_facets: {},
  })),
  fetchSessions: vi.fn(async () => ({ sessions: [], total: 0 })),
  fetchCustomDirectives: vi.fn(async () => []),
  fetchBulkEvents: vi.fn(),
  wsAccessTokenQuery: () => "token=test",
}));

import { fetchBulkEvents, fetchCustomDirectives, fetchFleet, fetchSessions } from "@/lib/api";
import { RESYNC_DELAY_MS } from "@/hooks/useFleet";
import { useFleetWindow } from "@/hooks/useFleetWindow";
import { INITIAL_BACKOFF_MS } from "@/hooks/useWebSocket";
import { useFleetStore } from "@/store/fleet";
import type { TimeRange } from "@/lib/constants";
import type { AgentEvent } from "@/lib/types";

class FakeSocket {
  static instances: FakeSocket[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  constructor(public url: string) {
    FakeSocket.instances.push(this);
  }
  close() {
    if (this.closed) return;
    this.closed = true;
    this.onclose?.();
  }
}

const eventsMock = vi.mocked(fetchBulkEvents);

const ev = (id: string, second: number) =>
  ({ id, session_id: "r", occurred_at: `2026-05-15T12:00:0${second}Z` }) as AgentEvent;

/** A window's one page, newest first. */
const page = (...events: AgentEvent[]) =>
  ({ events, total: events.length, limit: 1000, offset: 0, has_more: false }) as Awaited<
    ReturnType<typeof fetchBulkEvents>
  >;

/** How often each request of a Fleet load was sent. */
const sent = () => ({
  windows: eventsMock.mock.calls.length,
  fleet: vi.mocked(fetchFleet).mock.calls.length,
  runList: vi.mocked(fetchSessions).mock.calls.length,
  directives: vi.mocked(fetchCustomDirectives).mock.calls.length,
});

/** Let the requests in flight settle. */
async function flush(): Promise<void> {
  await act(async () => {
    for (let i = 0; i < 10; i++) await Promise.resolve();
  });
}

async function advance(ms: number): Promise<void> {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
  await flush();
}

async function open(socket: number): Promise<void> {
  act(() => FakeSocket.instances[socket]!.onopen?.());
  await flush();
}

const onEvent = () => {};
const renderWindow = () =>
  renderHook(({ range }) => useFleetWindow(range, onEvent), {
    initialProps: { range: "1m" as TimeRange },
  });

beforeEach(() => {
  FakeSocket.instances = [];
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", FakeSocket);
  vi.clearAllMocks();
  eventsMock.mockReset();
  eventsMock.mockResolvedValue(page());
  useFleetStore.setState({ flavors: [], agents: [], resyncSeq: 0 });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  useFleetStore.setState({ flavors: [], agents: [], resyncSeq: 0 });
});

describe("useFleetWindow", () => {
  it("loads the window once more on the first open, and nothing else", async () => {
    eventsMock
      .mockResolvedValueOnce(page(ev("a", 1)))
      .mockResolvedValueOnce(page(ev("between", 2), ev("a", 1)));
    const { result } = renderWindow();
    await flush();
    expect(sent()).toEqual({ windows: 1, fleet: 1, runList: 1, directives: 1 });
    expect(result.current.windowEvents.map((e) => e.id)).toEqual(["a"]);

    await open(0);
    expect(result.current.windowEvents.map((e) => e.id)).toEqual(["a", "between"]);
    await advance(RESYNC_DELAY_MS * 5);
    expect(sent()).toEqual({ windows: 2, fleet: 1, runList: 1, directives: 1 });
    // An open run drawer refetches when this moves.
    expect(useFleetStore.getState().resyncSeq).toBe(0);
  });

  it("loads the window and the roster once more after a reconnect", async () => {
    renderWindow();
    await flush();
    await open(0);

    act(() => FakeSocket.instances[0]!.close());
    await advance(INITIAL_BACKOFF_MS);
    await open(1);
    await advance(RESYNC_DELAY_MS);
    expect(sent()).toEqual({ windows: 3, fleet: 2, runList: 2, directives: 2 });
    expect(useFleetStore.getState().resyncSeq).toBe(1);
  });

  it("an open during the first load aborts it, and the load that replaces it has every event", async () => {
    let settleFirst: (p: ReturnType<typeof page>) => void = () => {};
    eventsMock
      .mockImplementationOnce(() => new Promise((resolve) => (settleFirst = resolve)))
      .mockResolvedValueOnce(page(ev("between", 2), ev("a", 1)));
    const { result } = renderWindow();
    await flush();
    const firstSignal = eventsMock.mock.calls[0]![1]!;
    expect(firstSignal.aborted).toBe(false);

    await open(0);
    expect(firstSignal.aborted).toBe(true);
    expect(result.current.windowEvents.map((e) => e.id)).toEqual(["a", "between"]);
    // The aborted load answering late takes nothing away.
    settleFirst(page(ev("a", 1)));
    await flush();
    expect(result.current.windowEvents.map((e) => e.id)).toEqual(["a", "between"]);
    expect(sent().windows).toBe(2);
  });

  it("without an open the window is loaded once per range", async () => {
    const { rerender } = renderWindow();
    await flush();
    await advance(RESYNC_DELAY_MS * 5);
    expect(sent().windows).toBe(1);
    rerender({ range: "5m" });
    await flush();
    expect(sent()).toEqual({ windows: 2, fleet: 1, runList: 1, directives: 1 });
  });
});
