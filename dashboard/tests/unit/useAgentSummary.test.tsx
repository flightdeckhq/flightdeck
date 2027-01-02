import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { renderHook, waitFor, act } from "@testing-library/react";
import type {
  AgentEvent,
  AgentSummaryResponse,
  FlavorSummary,
} from "@/lib/types";

// Hoisted mock — vi.mock fires before any of the test file's
// imports resolve, so the hook's `import { fetchAgentSummary }
// from "@/lib/api"` binds to this stub at load time. The async
// factory's `orig()` invocation hands back the real module so
// every OTHER export remains intact for other tests / hooks
// that may pull from the same surface.
const fetchAgentSummaryMock = vi.hoisted(() =>
  vi.fn(
    async (agentId: string): Promise<AgentSummaryResponse> => ({
      agent_id: agentId,
      period: "7d",
      bucket: "day",
      totals: {
        tokens: 100,
        errors: 0,
        sessions: 1,
        cost_usd: 0,
        latency_p50_ms: 50,
        latency_p95_ms: 200,
      },
      series: [
        {
          ts: "2026-05-14T00:00:00Z",
          tokens: 100,
          errors: 0,
          sessions: 1,
          cost_usd: 0,
          latency_p95_ms: 200,
        },
      ],
    }),
  ),
);

vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    fetchAgentSummary: fetchAgentSummaryMock,
  };
});

import {
  AGENT_PAUSE_MS,
  useAgentSummary,
  __resetAgentSummaryCacheForTests,
} from "@/hooks/useAgentSummary";
import { openLiveBatches } from "@/lib/live-batch";
import { useFleetStore, type LiveStream } from "@/store/fleet";

beforeEach(() => {
  __resetAgentSummaryCacheForTests();
  useFleetStore.setState({ lastEvent: null, lastEventAgentId: null, flavors: [], liveStream: "none" });
});

afterEach(() => {
  vi.restoreAllMocks();
});

/** Deliver a live event as useFleet does: the broadcast carries the
 *  event and its session, whose agent_id goes with the event. */
function deliver(event: AgentEvent, agentId: string | null): void {
  useFleetStore.getState().setLastEvent(event, agentId);
}

/** A live event with a realistic flavor: a label, never an agent id. */
function liveEvent(fields: Partial<AgentEvent>): AgentEvent {
  return {
    id: `e-${Math.random().toString(36).slice(2)}`,
    session_id: "s1",
    flavor: "research-agent",
    event_type: "post_call",
    occurred_at: new Date().toISOString(),
    has_content: false,
    tokens_cache_read: 0,
    tokens_cache_creation: 0,
    ...fields,
  } as AgentEvent;
}

async function loaded(agentId: string) {
  const hook = renderHook(() =>
    useAgentSummary(agentId, { period: "7d", bucket: "day" }),
  );
  await waitFor(() => {
    expect(hook.result.current.summary).not.toBeNull();
  });
  return hook.result;
}

describe("useAgentSummary", () => {
  it("fetches nothing for an empty agent id and is not loading", async () => {
    fetchAgentSummaryMock.mockClear();
    const { result } = renderHook(() =>
      useAgentSummary("", { period: "7d", bucket: "day" }),
    );
    expect(result.current.summary).toBeNull();
    expect(result.current.loading).toBe(false);
    // Flush effects and any microtask a fetch would have scheduled.
    await act(async () => {});
    expect(fetchAgentSummaryMock).not.toHaveBeenCalled();
  });

  it("fetches on first mount and returns the summary", async () => {
    const { result } = renderHook(() =>
      useAgentSummary("agent-1", { period: "7d", bucket: "day" }),
    );
    expect(result.current.summary).toBeNull();
    expect(result.current.loading).toBe(true);
    await waitFor(() => {
      expect(result.current.summary).not.toBeNull();
    });
    expect(result.current.summary!.totals.tokens).toBe(100);
  });

  it("dedupes parallel mounts to one HTTP request", async () => {
    fetchAgentSummaryMock.mockClear();
    const { result: r1 } = renderHook(() =>
      useAgentSummary("agent-2", { period: "7d", bucket: "day" }),
    );
    const { result: r2 } = renderHook(() =>
      useAgentSummary("agent-2", { period: "7d", bucket: "day" }),
    );
    await waitFor(() => {
      expect(r1.current.summary).not.toBeNull();
      expect(r2.current.summary).not.toBeNull();
    });
    expect(fetchAgentSummaryMock).toHaveBeenCalledTimes(1);
  });

  it("patches the agent the broadcast's session names", async () => {
    const result = await loaded("agent-3");
    const before = result.current.summary!.totals.tokens;
    act(() => {
      deliver(liveEvent({ tokens_total: 50 }), "agent-3");
    });
    await waitFor(() => {
      expect(result.current.summary!.totals.tokens).toBe(before + 50);
    });
  });

  it("finds the agent from the fleet row that holds the run when the broadcast names none", async () => {
    const result = await loaded("agent-9");
    const before = result.current.summary!.totals.tokens;
    useFleetStore.setState({
      flavors: [
        { flavor: "agent-other", sessions: [{ session_id: "s-other" }] },
        { flavor: "agent-9", sessions: [{ session_id: "s-9" }] },
      ] as unknown as FlavorSummary[],
    });
    act(() => {
      deliver(liveEvent({ session_id: "s-9", tokens_total: 70 }), null);
    });
    await waitFor(() => {
      expect(result.current.summary!.totals.tokens).toBe(before + 70);
    });
  });

  it("skips an event no broadcast or fleet row ties to an agent, whatever its flavor", async () => {
    const result = await loaded("agent-6");
    const before = result.current.summary!.totals.tokens;
    // A flavor that happens to equal the agent id is still not a key.
    await act(async () => {
      deliver(liveEvent({ flavor: "agent-6", session_id: "s-unknown", tokens_total: 40 }), null);
    });
    await act(async () => {});
    expect(result.current.summary!.totals.tokens).toBe(before);
  });

  it("applies a live event once however many hooks show the agent", async () => {
    // The Agents table row and the per-agent modal can both be mounted
    // for the same agent; they share one cached summary, so the event
    // must be counted once, not once per mounted hook.
    const opts = { period: "7d" as const, bucket: "day" as const };
    const { result: row } = renderHook(() => useAgentSummary("agent-1", opts));
    const { result: modal } = renderHook(() => useAgentSummary("agent-1", opts));
    await waitFor(() => {
      expect(row.current.summary).not.toBeNull();
      expect(modal.current.summary).not.toBeNull();
    });
    act(() => {
      deliver(
        liveEvent({
          id: "e-once",
          model: "claude-sonnet-4-6",
          tokens_input: 30,
          tokens_output: 20,
          tokens_total: 50,
          latency_ms: 10,
        }),
        "agent-1",
      );
    });
    await waitFor(() => {
      expect(row.current.summary!.totals.tokens).toBe(150);
    });
    expect(modal.current.summary!.totals.tokens).toBe(150);
  });

  it("fetches the summaries again after the live stream reconnected, keeping what it shows meanwhile", async () => {
    const result = await loaded("agent-10");
    // The server counted a call that was broadcast while the stream was
    // down; the answer is held back.
    let answer: (resp: AgentSummaryResponse) => void = () => {};
    const stale = result.current.summary!;
    fetchAgentSummaryMock.mockClear();
    fetchAgentSummaryMock.mockImplementationOnce(
      () => new Promise<AgentSummaryResponse>((resolve) => (answer = resolve)),
    );
    act(() => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    expect(fetchAgentSummaryMock.mock.calls).toEqual([["agent-10", { period: "7d", bucket: "day" }]]);
    expect(result.current).toEqual({ summary: stale, loading: false });

    await act(async () => answer({ ...stale, totals: { ...stale.totals, tokens: 640 } }));
    expect(result.current.summary!.totals.tokens).toBe(640);

    // A refetch that fails leaves the summary as it is.
    fetchAgentSummaryMock.mockRejectedValueOnce(new Error("503"));
    await act(async () => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    expect(fetchAgentSummaryMock).toHaveBeenCalledTimes(2);
    expect(result.current.summary!.totals.tokens).toBe(640);
  });

  it("drops the answer of a fetch the reconnect overtook", async () => {
    const answers: Array<(tokens: number) => void> = [];
    const base = await fetchAgentSummaryMock("agent-11");
    const held = (agentId: string) =>
      new Promise<AgentSummaryResponse>((resolve) =>
        answers.push((tokens) => resolve({ ...base, agent_id: agentId, totals: { ...base.totals, tokens } })),
      );
    fetchAgentSummaryMock.mockImplementationOnce(held).mockImplementationOnce(held);
    const { result } = renderHook(() => useAgentSummary("agent-12", { period: "7d", bucket: "day" }));
    act(() => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    expect(answers).toHaveLength(2);
    await act(async () => answers[1]!(900));
    await act(async () => answers[0]!(100));
    expect(result.current.summary!.totals.tokens).toBe(900);
  });

  it("fetches only the summaries on screen again, each once, and leaves the others to the next view that shows them", async () => {
    const opts = { period: "7d" as const, bucket: "day" as const };
    // The closed per-agent modal, which the application mounts on every page.
    renderHook(() => useAgentSummary("", opts));
    // An Agents page visited earlier.
    const visited = ["agent-20", "agent-21", "agent-22"];
    const earlier = visited.map((id) => renderHook(() => useAgentSummary(id, opts)));
    await waitFor(() => expect(earlier.every((row) => row.result.current.summary)).toBe(true));
    for (const row of earlier) row.unmount();

    // Nothing on screen: nothing is asked for.
    fetchAgentSummaryMock.mockClear();
    act(() => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    expect(fetchAgentSummaryMock).not.toHaveBeenCalled();

    // The table's rows, and the per-agent modal open on the first of them.
    // They show what they showed before, and are fetched, each once.
    const rows = visited.map((id) => renderHook(() => useAgentSummary(id, opts)));
    renderHook(() => useAgentSummary("agent-20", opts));
    expect(rows.every((row) => row.result.current.summary)).toBe(true);
    await act(async () => {});
    expect(fetchAgentSummaryMock).toHaveBeenCalledTimes(3);
    // The table no longer lists agent-22.
    rows[2]!.unmount();
    fetchAgentSummaryMock.mockClear();
    await act(async () => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    expect(fetchAgentSummaryMock.mock.calls.map(([agentId]) => agentId).sort()).toEqual(["agent-20", "agent-21"]);
  });

  it("patches errors on llm_error events", async () => {
    const result = await loaded("agent-4");
    const beforeErrors = result.current.summary!.totals.errors;
    const beforeTokens = result.current.summary!.totals.tokens;
    act(() => {
      deliver(liveEvent({ event_type: "llm_error" }), "agent-4");
    });
    await waitFor(() => {
      expect(result.current.summary!.totals.errors).toBe(beforeErrors + 1);
    });
    // An llm_error with no billed tokens adds none.
    expect(result.current.summary!.totals.tokens).toBe(beforeTokens);
  });

  it("counts a failed stream's billed tokens from its llm_error", async () => {
    const result = await loaded("agent-7");
    const totals = result.current.summary!.totals;
    const series = result.current.summary!.series;
    const beforeTokens = totals.tokens;
    const beforeErrors = totals.errors;
    const beforeBucket = series[series.length - 1]!.tokens;

    // The worker stores the stream's partial tokens as the llm_error's
    // token columns, which is what the event row carries.
    act(() => {
      deliver(
        liveEvent({
          event_type: "llm_error",
          tokens_input: 1500,
          tokens_output: 240,
          tokens_total: 1740,
        }),
        "agent-7",
      );
    });
    await waitFor(() => {
      expect(result.current.summary!.totals.tokens).toBe(beforeTokens + 1740);
    });
    const after = result.current.summary!;
    expect(after.totals.errors).toBe(beforeErrors + 1);
    expect(after.series[after.series.length - 1]!.tokens).toBe(
      beforeBucket + 1740,
    );
  });

  it("counts an embeddings call's tokens like the backend", async () => {
    const result = await loaded("agent-8");
    const before = result.current.summary!.totals;
    const beforeTokens = before.tokens;
    const beforeErrors = before.errors;
    const beforeP95 = before.latency_p95_ms;
    act(() => {
      deliver(
        liveEvent({
          event_type: "embeddings",
          tokens_input: 300,
          tokens_output: 0,
          tokens_total: 300,
          // Above the cached p95: an embeddings call's latency is not
          // one of the summary's call latencies.
          latency_ms: 5000,
        }),
        "agent-8",
      );
    });
    await waitFor(() => {
      expect(result.current.summary!.totals.tokens).toBe(beforeTokens + 300);
    });
    expect(result.current.summary!.totals.errors).toBe(beforeErrors);
    expect(result.current.summary!.totals.latency_p95_ms).toBe(beforeP95);
  });

  it("ignores events for OTHER agents", async () => {
    const result = await loaded("agent-5");
    const before = result.current.summary!.totals.tokens;
    await act(async () => {
      deliver(liveEvent({ tokens_total: 999 }), "different-agent");
    });
    // Flush queued effects via act so the WS subscription has its
    // chance to fire (and exit early because the event belongs to
    // another agent). qa.md forbids raw setTimeout for
    // synchronization; act() drains the microtask queue
    // deterministically.
    await act(async () => {});
    expect(result.current.summary!.totals.tokens).toBe(before);
  });
});

const OPTS = { period: "7d" as const, bucket: "day" as const };

/** Hold every summary request until the test answers it. ``asked`` lists
 *  the agents in the order they were asked for. */
function holdAnswers() {
  const asked: string[] = [];
  const settle: Array<{ resolve: (r: AgentSummaryResponse) => void; reject: (e: Error) => void }> = [];
  fetchAgentSummaryMock.mockImplementation(
    (agentId: string) =>
      new Promise<AgentSummaryResponse>((resolve, reject) => {
        asked.push(agentId);
        settle.push({ resolve, reject });
      }),
  );
  return {
    asked,
    /** Answer the ``n``th request with this many tokens. */
    answer: (n: number, tokens: number) =>
      act(async () => settle[n]!.resolve(summaryOf(asked[n]!, tokens))),
    fail: (n: number) => act(async () => settle[n]!.reject(new Error("503"))),
  };
}

function summaryOf(agentId: string, tokens: number): AgentSummaryResponse {
  const figures = { tokens, errors: 0, sessions: 1, cost_usd: 0, latency_p95_ms: 200 };
  return {
    agent_id: agentId,
    period: "7d",
    bucket: "day",
    totals: { ...figures, latency_p50_ms: 50, partial_estimate: false, models_unpriced: [], billing_modes: [] },
    series: [{ ts: "2026-05-14T00:00:00Z", ...figures }],
  };
}

const call = (agentId: string, tokens: number) =>
  act(() => deliver(liveEvent({ tokens_total: tokens }), agentId));
const wait = (ms: number) => act(async () => vi.advanceTimersByTime(ms));
const stream = (liveStream: LiveStream) => act(() => useFleetStore.getState().setLiveStream(liveStream));

describe("a summary an event overtook on its way", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it.each([
    ["lacks the event", 100],
    ["has the event", 150],
  ])("is fetched once more after the agent paused, when its answer %s", async (_name, firstAnswer) => {
    const held = holdAnswers();
    const { result } = renderHook(() => useAgentSummary("agent-30", OPTS));
    call("agent-30", 50);
    await held.answer(0, firstAnswer);
    // The answer is shown as it came; the event is not added to it.
    expect(result.current.summary!.totals.tokens).toBe(firstAnswer);

    await wait(AGENT_PAUSE_MS - 1);
    expect(held.asked).toHaveLength(1);
    await wait(1);
    expect(held.asked).toEqual(["agent-30", "agent-30"]);
    // The figure stays until the second answer is there.
    expect(result.current).toMatchObject({ loading: false, summary: { totals: { tokens: firstAnswer } } });
    await held.answer(1, 150);
    expect(result.current.summary!.totals.tokens).toBe(150);

    // That one was overtaken by nothing: the stream takes over again.
    await wait(60 * AGENT_PAUSE_MS);
    call("agent-30", 7);
    await wait(60 * AGENT_PAUSE_MS);
    expect(held.asked).toHaveLength(2);
    expect(result.current.summary!.totals.tokens).toBe(157);
  });

  it("counts an event that waits for its batch once, when the answer has it", async () => {
    const held = holdAnswers();
    const live = openLiveBatches((tokens) => tokens.forEach((n) => call("agent-37", Number(n))));
    const { result } = renderHook(() => useAgentSummary("agent-37", OPTS));
    // The first event comes at once; the second waits while the answer,
    // which counts it, lands.
    live.receive("1");
    await held.answer(0, 101);
    await wait(AGENT_PAUSE_MS);
    live.receive("2");
    live.receive("4");
    await held.answer(1, 107);
    expect(result.current.summary!.totals.tokens).toBe(107);
    await wait(AGENT_PAUSE_MS - 1);
    expect(result.current.summary!.totals.tokens).toBe(107);
    live.end();
  });

  it("is fetched once more when the fetch was the one after a reconnect", async () => {
    const held = holdAnswers();
    const { result } = renderHook(() => useAgentSummary("agent-31", OPTS));
    await held.answer(0, 100);
    act(() => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    call("agent-31", 50);
    await held.answer(1, 400);
    expect(result.current.summary!.totals.tokens).toBe(400);
    await wait(AGENT_PAUSE_MS);
    await held.answer(2, 450);
    expect(result.current.summary!.totals.tokens).toBe(450);
    expect(held.asked).toHaveLength(3);
  });

  it("costs nothing while the agent goes on without a pause, and one fetch when it stops", async () => {
    const held = holdAnswers();
    const { result } = renderHook(() => useAgentSummary("agent-32", OPTS));
    call("agent-32", 1);
    await held.answer(0, 100);
    for (let i = 0; i < 50; i++) {
      await wait(AGENT_PAUSE_MS / 2);
      call("agent-32", 1);
    }
    expect(held.asked).toHaveLength(1);
    // The events after the answer are added as they come.
    expect(result.current.summary!.totals.tokens).toBe(150);
    await wait(AGENT_PAUSE_MS);
    await held.answer(1, 151);
    expect(result.current.summary!.totals.tokens).toBe(151);
    expect(held.asked).toHaveLength(2);
  });

  it("is not fetched at every event of an agent whose pace overtakes each fetch", async () => {
    const held = holdAnswers();
    const { result } = renderHook(() => useAgentSummary("agent-33", OPTS));
    // A call every one and a half pauses, and every answer behind one.
    let answered = 0;
    for (let i = 0; i < 100; i++) {
      call("agent-33", 1);
      while (answered < held.asked.length) await held.answer(answered++, 100 + i);
      await wait(AGENT_PAUSE_MS * 1.5);
    }
    // The first fetch and one after a pause; the next waits for twice that.
    expect(held.asked).toHaveLength(2);
    await wait(AGENT_PAUSE_MS / 2);
    expect(held.asked).toHaveLength(3);
    await held.answer(2, 200);
    await wait(60 * AGENT_PAUSE_MS);
    expect(held.asked).toHaveLength(3);
    expect(result.current.summary!.totals.tokens).toBe(200);
  });

  it("is not fetched again for another agent's event, or one that changes no figure", async () => {
    const held = holdAnswers();
    renderHook(() => useAgentSummary("agent-34", OPTS));
    call("agent-35", 50);
    act(() => deliver(liveEvent({ event_type: "tool_call", tool_name: "Read", latency_ms: 9 }), "agent-34"));
    await held.answer(0, 100);
    await wait(60 * AGENT_PAUSE_MS);
    expect(held.asked).toEqual(["agent-34"]);
  });

  it("is left to the next view when nothing shows it any more", async () => {
    const held = holdAnswers();
    const page = renderHook(() => useAgentSummary("agent-36", OPTS));
    call("agent-36", 50);
    page.unmount();
    await held.answer(0, 100);
    await wait(60 * AGENT_PAUSE_MS);
    expect(held.asked).toHaveLength(1);

    const later = renderHook(() => useAgentSummary("agent-36", OPTS));
    expect(later.result.current.summary!.totals.tokens).toBe(100);
    expect(held.asked).toHaveLength(2);
    await held.answer(1, 150);
    expect(later.result.current.summary!.totals.tokens).toBe(150);
  });
});

describe("the summaries and the page's live stream", () => {
  /** What the Agents page mounts: a hook per row of the table. */
  const mountPage = (ids: string[]) => {
    const rows = ids.map((id) => renderHook(() => useAgentSummary(id, OPTS)));
    return {
      tokens: () => rows.map((row) => row.result.current.summary?.totals.tokens),
      leave: () => {
        // The page's stream goes first, while its rows still count as shown.
        stream("none");
        for (const row of rows) row.unmount();
      },
    };
  };

  it("asks once per agent on a first visit, when the stream has opened", async () => {
    const held = holdAnswers();
    const ids = ["agent-40", "agent-41"];
    stream("opening");
    const page = mountPage(ids);
    expect(held.asked).toEqual([]);
    stream("open");
    expect(held.asked).toEqual(ids);
    await held.answer(0, 10);
    await held.answer(1, 11);
    expect(page.tokens()).toEqual([10, 11]);
  });

  it("asks without the stream when it is late, and again once it opens after all", async () => {
    const held = holdAnswers();
    stream("opening");
    const page = mountPage(["agent-42"]);
    stream("late");
    expect(held.asked).toEqual(["agent-42"]);
    await held.answer(0, 10);
    expect(page.tokens()).toEqual([10]);
    stream("open");
    expect(held.asked).toHaveLength(2);
    await held.answer(1, 12);
    expect(page.tokens()).toEqual([12]);
  });

  it("fetches a page's summaries again on every return, each once, showing the old figures meanwhile", async () => {
    const held = holdAnswers();
    // As many agents as a page of the table holds, and one a filter now hides.
    const ids = Array.from({ length: 50 }, (_, i) => `agent-r${i}`);
    stream("opening");
    const first = mountPage([...ids, "agent-hidden"]);
    stream("open");
    for (let n = 0; n < 51; n++) await held.answer(n, 100);
    first.leave();
    // Leaving asks for nothing.
    expect(held.asked).toHaveLength(51);

    stream("opening");
    const second = mountPage(ids);
    expect(second.tokens()).toEqual(ids.map(() => 100));
    expect(held.asked).toHaveLength(51);
    stream("open");
    const again = held.asked.slice(51);
    expect([...again].sort()).toEqual([...ids].sort());
    expect(second.tokens()).toEqual(ids.map(() => 100));
    for (let n = 51; n < 101; n++) await held.answer(n, 640);
    expect(second.tokens()).toEqual(ids.map(() => 640));
    expect(held.asked).toHaveLength(101);
  });

  it("does not ask a failing server again until the stream opens or reconnects", async () => {
    const held = holdAnswers();
    stream("open");
    const first = mountPage(["agent-43"]);
    await held.answer(0, 100);
    act(() => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    await held.fail(1);
    // The user turns the table's page and comes back, twice.
    mountPage(["agent-43"]);
    const back = mountPage(["agent-43"]);
    expect(held.asked).toHaveLength(2);
    expect(back.tokens()).toEqual([100]);
    act(() => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    await held.answer(2, 120);
    expect(first.tokens()).toEqual([120]);
  });

  it("shows on return what a fetch answered after its page was left", async () => {
    const held = holdAnswers();
    stream("open");
    const first = mountPage(["agent-44"]);
    first.leave();
    await held.answer(0, 100);
    stream("opening");
    const second = mountPage(["agent-44"]);
    expect(second.tokens()).toEqual([100]);
    stream("open");
    expect(held.asked).toHaveLength(2);
  });
});
