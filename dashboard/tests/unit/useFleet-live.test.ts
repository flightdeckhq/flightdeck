import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

// useFleet's live stream handling: every update's session state is
// recorded before the store applies it (a run drawer may show a run the
// page does not hold), the event of an update the page ignores goes to
// neither the store nor the live feed, and after the stream reconnects
// the fleet is refetched once, a short delay after the last reopen.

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
  wsAccessTokenQuery: () => "token=test",
}));

import { fetchFleet } from "@/lib/api";
import { RESYNC_DELAY_MS, STREAM_OPEN_WAIT_MS, useFleet } from "@/hooks/useFleet";
import { INITIAL_BACKOFF_MS } from "@/hooks/useWebSocket";
import { LIVE_BATCH_MS } from "@/lib/constants";
import { useFleetStore } from "@/store/fleet";
import type { AgentEvent, FleetUpdate, Session } from "@/lib/types";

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
  deliver(update: FleetUpdate) {
    this.onmessage?.({ data: JSON.stringify(update) } as MessageEvent);
  }
}

const fetchFleetMock = fetchFleet as unknown as ReturnType<typeof vi.fn>;
const NOW_ISO = new Date().toISOString();

function mkSession(over: Partial<Session> = {}): Session {
  return {
    session_id: "run-held",
    flavor: "flavor-one",
    agent_type: "production",
    agent_id: "agent-one",
    agent_name: "agent-one",
    client_type: "flightdeck_sensor",
    host: null,
    framework: null,
    model: null,
    state: "active",
    started_at: NOW_ISO,
    last_seen_at: NOW_ISO,
    ended_at: null,
    tokens_used: 0,
    token_limit: null,
    parent_session_id: null,
    agent_role: null,
    context: {},
    capture_enabled: false,
    ...over,
  };
}

function mkEvent(over: Partial<AgentEvent> = {}): AgentEvent {
  return {
    id: "event-1",
    session_id: "run-held",
    flavor: "flavor-one",
    event_type: "post_call",
    model: null,
    tokens_input: null,
    tokens_output: null,
    tokens_total: null,
    latency_ms: null,
    tool_name: null,
    has_content: false,
    framework: null,
    client_type: "flightdeck_sensor",
    agent_type: "production",
    occurred_at: NOW_ISO,
    ...over,
  };
}

/** Deliver an update and let its batch come. */
function deliver(socket: FakeSocket, update: FleetUpdate): void {
  act(() => {
    socket.deliver(update);
    vi.advanceTimersByTime(LIVE_BATCH_MS);
  });
}

/** Let the mount's load() and any refetch settle. */
async function flush(): Promise<void> {
  await act(async () => {
    for (let i = 0; i < 5; i++) await Promise.resolve();
  });
}

function seedHeldRun(): void {
  useFleetStore.setState({
    flavors: [
      {
        flavor: "agent-one",
        agent_type: "production",
        session_count: 1,
        active_count: 1,
        tokens_used_total: 0,
        sessions: [mkSession()],
        agent_id: "agent-one",
        agent_name: "agent-one",
        last_seen_at: NOW_ISO,
      },
    ],
    agents: [],
    lastEvent: null,
    lastSessionChange: null,
  });
}

beforeEach(() => {
  FakeSocket.instances = [];
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", FakeSocket);
  fetchFleetMock.mockClear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  useFleetStore.setState({
    flavors: [],
    agents: [],
    lastEvent: null,
    lastEventAgentId: null,
    lastEvents: [],
    lastSessionChange: null,
    liveStream: "none",
    resyncSeq: 0,
  });
});

describe("useFleet live stream", () => {
  it("records each session's state first and drops the event of a run the page does not show", async () => {
    const onEvents = vi.fn();
    renderHook(() => useFleet(onEvents));
    await flush();
    seedHeldRun();
    const socket = FakeSocket.instances[0]!;

    // The reaper closes a run this page never loaded.
    const reaped = mkEvent({
      id: "reaper-end",
      session_id: "run-unloaded",
      event_type: "session_end",
      payload: { close_reason: "orphan_timeout" },
    });
    act(() =>
      socket.deliver({
        type: "session_end",
        session: mkSession({ session_id: "run-unloaded", state: "closed", ended_at: NOW_ISO }),
        last_event: reaped,
        agent_state: "active",
      }),
    );
    expect(onEvents).not.toHaveBeenCalled();
    expect(useFleetStore.getState().lastEvent).toBeNull();
    // A drawer open on that run still learns it closed.
    expect(useFleetStore.getState().lastSessionChange).toEqual({
      session_id: "run-unloaded",
      state: "closed",
      ended_at: NOW_ISO,
    });

    // An event of the run the page holds reaches the live feed.
    const call = mkEvent({ id: "held-call" });
    deliver(socket, { type: "session_update", session: mkSession(), last_event: call });
    expect(onEvents).toHaveBeenCalledWith([call]);
    expect(useFleetStore.getState().lastEvent).toEqual(call);
    // The event names no agent; the agent_id of the session the
    // broadcast carried goes with it, for the per-agent summaries.
    expect(useFleetStore.getState().lastEventAgentId).toBe("agent-one");

    // A state change of the held run carries no event; its state is recorded.
    deliver(socket, { type: "session_update", session: mkSession({ state: "stale" }), agent_state: "stale" });
    expect(onEvents).toHaveBeenCalledTimes(1);
    expect(useFleetStore.getState().lastSessionChange?.state).toBe("stale");
  });

  it("applies a burst across several runs in one render: every event, in order, and each run's newest state", async () => {
    const onEvents = vi.fn();
    let renders = 0;
    renderHook(() => {
      renders += 1;
      return useFleet(onEvents);
    });
    await flush();
    seedHeldRun();
    const socket = FakeSocket.instances[0]!;
    // The first update comes at once; the burst behind it waits.
    const call = (id: string, run: string, tokens: number) => {
      const event = mkEvent({ id, session_id: run });
      act(() =>
        socket.deliver({
          type: "session_update",
          session: mkSession({ session_id: run, agent_id: `agent-of-${run}`, tokens_used: tokens }),
          last_event: event,
        }),
      );
      return event;
    };
    const first = call("e0", "run-a", 1);
    expect(onEvents.mock.calls).toEqual([[[first]]]);

    const inTurn: string[] = [];
    const stop = useFleetStore.subscribe((state, prev) => {
      if (state.lastEvent !== prev.lastEvent) inTurn.push(state.lastEvent!.id);
    });
    const before = renders;
    const burst = [call("e1", "run-a", 2), call("e2", "run-b", 5), call("e3", "run-a", 3)];
    // The reaper's close of a run the page never loaded, and a message
    // that is no JSON, are left out and hold nothing up.
    act(() => {
      socket.deliver({
        type: "session_end",
        session: mkSession({ session_id: "run-unloaded", agent_id: "agent-gone", state: "closed" }),
        last_event: mkEvent({
          id: "reaper-end",
          session_id: "run-unloaded",
          event_type: "session_end",
          payload: { close_reason: "orphan_timeout" },
        }),
      });
      socket.onmessage?.({ data: "{" } as MessageEvent);
    });
    burst.push(call("e4", "run-b", 6));
    expect(onEvents).toHaveBeenCalledTimes(1);
    expect(renders).toBe(before);

    act(() => {
      vi.advanceTimersByTime(LIVE_BATCH_MS);
    });
    stop();
    expect(renders).toBe(before + 1);
    expect(onEvents.mock.calls.slice(1)).toEqual([[burst]]);
    expect(inTurn).toEqual(["e1", "e2", "e3", "e4"]);
    expect(useFleetStore.getState().lastEvents).toEqual(burst);
    const tokens = Object.fromEntries(
      useFleetStore.getState().flavors.flatMap((f) => f.sessions.map((s) => [s.session_id, s.tokens_used])),
    );
    expect(tokens).toMatchObject({ "run-a": 3, "run-b": 6 });
    expect(tokens).not.toHaveProperty("run-unloaded");
  });

  it("refetches the fleet once after the stream reconnects, a short delay after the last reopen", async () => {
    renderHook(() => useFleet());
    await flush();
    expect(fetchFleetMock).toHaveBeenCalledTimes(1); // the first load
    act(() => FakeSocket.instances[0]!.onopen?.());

    // The stream drops and comes back...
    act(() => FakeSocket.instances[0]!.close());
    act(() => {
      vi.advanceTimersByTime(INITIAL_BACKOFF_MS);
    });
    act(() => FakeSocket.instances[1]!.onopen?.());

    // ...drops again at once and reopens one backoff step later (an
    // API still restarting): the wait restarts, nothing is fetched yet.
    act(() => FakeSocket.instances[1]!.close());
    act(() => {
      vi.advanceTimersByTime(INITIAL_BACKOFF_MS);
    });
    act(() => FakeSocket.instances[2]!.onopen?.());
    act(() => {
      vi.advanceTimersByTime(RESYNC_DELAY_MS - 1);
    });
    await flush();
    expect(fetchFleetMock).toHaveBeenCalledTimes(1);

    // The stream stays up: the burst costs one refetch.
    act(() => {
      vi.advanceTimersByTime(1);
    });
    await flush();
    expect(fetchFleetMock).toHaveBeenCalledTimes(2);
    expect(useFleetStore.getState().resyncSeq).toBe(1);
  });

  it("asks for the roster before it tells the other views to refetch", async () => {
    renderHook(() => useFleet());
    await flush();
    fetchFleetMock.mockClear();
    const rosterRequests: number[] = [];
    const unsubscribe = useFleetStore.subscribe((state, prev) => {
      if (state.resyncSeq !== prev.resyncSeq) rosterRequests.push(fetchFleetMock.mock.calls.length);
    });
    act(() => useFleetStore.getState().resync());
    unsubscribe();
    expect(rosterRequests).toEqual([1]);
    await flush();
  });

  it("does not refetch on the first open", async () => {
    renderHook(() => useFleet());
    await flush();
    act(() => FakeSocket.instances[0]!.onopen?.());
    act(() => {
      vi.advanceTimersByTime(RESYNC_DELAY_MS * 5);
    });
    await flush();
    expect(fetchFleetMock).toHaveBeenCalledTimes(1);
    expect(useFleetStore.getState().resyncSeq).toBe(0);
  });

  it("says where the page's stream stands, from the mount to the page's end", async () => {
    const standing = () => useFleetStore.getState().liveStream;
    const page = renderHook(() => useFleet());
    expect(standing()).toBe("opening");
    act(() => FakeSocket.instances[0]!.onopen?.());
    expect(standing()).toBe("open");
    // An open stream is not late, and its loss is the reconnect's matter.
    act(() => {
      vi.advanceTimersByTime(STREAM_OPEN_WAIT_MS);
    });
    act(() => FakeSocket.instances[0]!.close());
    expect(standing()).toBe("open");
    page.unmount();
    expect(standing()).toBe("none");
    await flush();
  });

  it("stops waiting for a stream that does not open in time, and notes when it does", async () => {
    const standing = () => useFleetStore.getState().liveStream;
    renderHook(() => useFleet());
    // The first attempt is refused; the wait goes on through the next.
    act(() => FakeSocket.instances[0]!.close());
    act(() => {
      vi.advanceTimersByTime(STREAM_OPEN_WAIT_MS - 1);
    });
    expect(standing()).toBe("opening");
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(standing()).toBe("late");
    act(() => FakeSocket.instances.at(-1)!.onopen?.());
    expect(standing()).toBe("open");
    await flush();
  });
});
