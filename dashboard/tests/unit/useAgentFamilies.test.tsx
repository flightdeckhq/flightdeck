import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

// The Agents page's listing: which request goes out when, and what its
// answer, and the live stream, do to the rows on screen.

vi.mock("@/lib/api", () => ({
  fetchAgentFamilies: vi.fn(),
  fetchFleet: vi.fn(() => new Promise(() => {})),
  fetchSessions: vi.fn(() => new Promise(() => {})),
  fetchCustomDirectives: vi.fn(async () => []),
}));

import { type AgentFamiliesParams, fetchAgentFamilies } from "@/lib/api";
import { LIST_REFRESH_MS, LIST_SETTLE_MS, useAgentFamilies, useDrawerAgent } from "@/hooks/useAgentFamilies";
import { useFleetStore } from "@/store/fleet";
import type { AgentFamiliesResponse, AgentFamilyRow, FleetUpdate, SessionState } from "@/lib/types";

const OLD = "2026-01-01T00:00:00Z";

/** "id" or "id<root". */
function row(spec: string, state: SessionState = "closed"): AgentFamilyRow {
  const [id, root] = spec.split("<");
  return {
    agent_id: id!,
    agent_name: id!,
    agent_type: "production",
    client_type: "flightdeck_sensor",
    user: "u",
    hostname: "h",
    first_seen_at: OLD,
    last_seen_at: OLD,
    total_sessions: 1,
    total_tokens: 0,
    state,
    topology: "lone",
    recent_sessions: [],
    ...(root ? { root_agent_id: root } : {}),
  };
}

function answer(rows: string[], over: Partial<AgentFamiliesResponse> = {}): AgentFamiliesResponse {
  return {
    agents: rows.map((r) => row(r)),
    relatives: [],
    total: rows.length,
    fleet_total: 500,
    limit: 50,
    offset: 0,
    has_more: false,
    facets: {},
    ...over,
  };
}

function update(type: FleetUpdate["type"], agentId: string, state: SessionState): FleetUpdate {
  return {
    type,
    agent_state: state,
    session: {
      session_id: `${agentId}-run`,
      flavor: "f",
      agent_type: "production",
      agent_id: agentId,
      agent_name: agentId,
      client_type: "flightdeck_sensor",
      host: null,
      framework: null,
      model: null,
      state,
      started_at: OLD,
      last_seen_at: OLD,
      ended_at: null,
      tokens_used: 0,
      token_limit: null,
      context: {},
    },
  };
}

/** The requests sent, each answered when the test says. */
interface Asked {
  params: AgentFamiliesParams;
  signal: AbortSignal;
  answer: (a: AgentFamiliesResponse) => Promise<void>;
  fail: (message: string) => Promise<void>;
}
let asked: Asked[] = [];

const live = (u: FleetUpdate) => act(() => void useFleetStore.getState().applyUpdate(u));
const stream = (liveStream: "none" | "opening" | "late" | "open") =>
  act(() => useFleetStore.getState().setLiveStream(liveStream));
const pass = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
const inStore = (id: string) => useFleetStore.getState().agents.find((a) => a.agent_id === id);

const QUESTION: AgentFamiliesParams = { sort: "state", order: "desc", limit: 50, offset: 0 };
const mount = (params = QUESTION) =>
  renderHook(({ p }) => useAgentFamilies(p), { initialProps: { p: params } });
type Hook = ReturnType<typeof mount>;
const shown = (hook: Hook) => hook.result.current.listing?.rows.map((r) => r.agent.agent_id);

beforeEach(() => {
  vi.useFakeTimers();
  asked = [];
  vi.mocked(fetchAgentFamilies).mockImplementation(
    (params, signal) =>
      new Promise((resolve, reject) => {
        signal!.addEventListener("abort", () => reject(signal!.reason));
        asked.push({
          params,
          signal: signal!,
          answer: (a) => act(async () => resolve(a)),
          fail: (message) => act(async () => reject(new Error(message))),
        });
      }),
  );
  useFleetStore.setState({
    agents: [],
    flavors: [],
    held: new Map(),
    heldOnly: new Set(),
    lastUpdate: null,
    liveStream: "none",
  });
});
afterEach(() => vi.useRealTimers());

describe("useAgentFamilies asks", () => {
  it("once per question, with the last answer on screen until the next lands, and drops a superseded one", async () => {
    const hook = mount();
    expect(asked.map((a) => a.params)).toEqual([QUESTION]);
    expect(hook.result.current).toMatchObject({ listing: null, loading: true });
    await asked[0]!.answer(answer(["a", "b"]));
    expect(hook.result.current).toMatchObject({ loading: false, error: null, outdated: false });
    expect(shown(hook)).toEqual(["a", "b"]);

    hook.rerender({ p: { ...QUESTION, q: "c" } });
    expect(hook.result.current.loading).toBe(true);
    expect(shown(hook)).toEqual(["a", "b"]);
    hook.rerender({ p: { ...QUESTION, q: "cd" } });
    expect(asked[1]!.signal.aborted).toBe(true);
    await asked[1]!.answer(answer(["wrong"]));
    expect(hook.result.current.loading).toBe(true);
    await asked[2]!.answer(answer(["cd"]));
    expect(shown(hook)).toEqual(["cd"]);
    expect(asked).toHaveLength(3);
  });

  it("not before the page's stream has opened, or is late, and again when it opens after all", async () => {
    stream("opening");
    const hook = mount();
    expect(asked).toHaveLength(0);
    stream("late");
    expect(asked).toHaveLength(1);
    await asked[0]!.answer(answer(["a"]));
    stream("open");
    await pass(LIST_SETTLE_MS);
    expect(asked).toHaveLength(2);
    await asked[1]!.answer(answer(["a", "b"]));
    expect(shown(hook)).toEqual(["a", "b"]);
  });

  it("says why a request failed, keeps the rows, and asks anew after a reconnect", async () => {
    const hook = mount();
    await asked[0]!.answer(answer(["a"]));
    const second = { ...QUESTION, q: "b" };
    hook.rerender({ p: second });
    await asked[1]!.fail("the database is away");
    expect(hook.result.current).toMatchObject({ loading: false, error: "the database is away" });
    expect(shown(hook)).toEqual(["a"]);
    await pass(LIST_REFRESH_MS * 3);
    expect(asked).toHaveLength(2);

    act(() => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    await pass(LIST_SETTLE_MS);
    expect(asked[2]!.params).toEqual(second);
    await asked[2]!.answer(answer(["b"]));
    expect(hook.result.current.error).toBeNull();
    expect(shown(hook)).toEqual(["b"]);
  });
});

describe("the listed agents", () => {
  it("are held in the store with their relatives, follow the live stream, and are let go with the page", async () => {
    const hook = mount();
    await asked[0]!.answer(answer(["a"], { relatives: [row("a-parent")] }));
    expect(inStore("a-parent")).toBeDefined();
    live(update("session_update", "a", "active"));
    expect(inStore("a")?.state).toBe("active");
    hook.unmount();
    expect(useFleetStore.getState().agents).toEqual([]);
  });

  it("have what the stream brought while the answer was on its way", async () => {
    mount();
    live(update("session_update", "a", "active"));
    await asked[0]!.answer(answer(["a"]));
    expect(inStore("a")?.state).toBe("active");
  });
});

describe("a live change", () => {
  it("asks again for a start of an agent that is not listed, once per burst, and adds it in place", async () => {
    const hook = mount();
    await asked[0]!.answer(answer(["a", "c"]));
    live(update("session_start", "b", "active"));
    live(update("session_start", "a1", "active"));
    await pass(LIST_SETTLE_MS - 1);
    expect(asked).toHaveLength(1);
    await pass(1);
    expect(asked).toHaveLength(2);
    expect(hook.result.current.loading).toBe(false);
    await asked[1]!.answer(answer(["a", "a1<a", "b", "c"]));
    expect(shown(hook)).toEqual(["a", "a1", "b", "c"]);
    expect(hook.result.current.outdated).toBe(false);
  });

  it("asks when a listed agent changes its state, not when it only works on", async () => {
    mount();
    await asked[0]!.answer(answer(["a"]));
    live(update("session_update", "a", "closed"));
    live(update("session_start", "a", "closed"));
    await pass(LIST_REFRESH_MS);
    expect(asked).toHaveLength(1);
    live(update("session_update", "a", "active"));
    await pass(LIST_SETTLE_MS);
    expect(asked).toHaveLength(2);
  });

  it.each([
    ["the store holds", [row("unlisted", "stale")]],
    ["the store lacks", []],
  ])("asks when an agent %s that is not listed changes its state, not when it only works on", async (_, agents) => {
    useFleetStore.setState({ agents });
    const hook = mount({ ...QUESTION, filters: { state: ["active"] } });
    await asked[0]!.answer(answer(["a"]));
    live(update("session_update", "unlisted", "active"));
    await pass(LIST_SETTLE_MS);
    expect(asked).toHaveLength(2);
    await asked[1]!.answer(answer(["a", "unlisted"], { agents: [row("a"), row("unlisted", "active")] }));
    expect(shown(hook)).toEqual(["a", "unlisted"]);

    // It works on, here while another question's answer does not list it.
    hook.rerender({ p: { ...QUESTION, q: "a" } });
    await asked[2]!.answer(answer(["a"]));
    live(update("session_update", "unlisted", "active"));
    await pass(LIST_REFRESH_MS * 2);
    expect(asked).toHaveLength(3);
    live(update("session_update", "unlisted", "closed"));
    await pass(LIST_SETTLE_MS);
    expect(asked).toHaveLength(4);
  });

  it("forgets what the stream reported of an agent the store lacks when it was lost", async () => {
    mount();
    await asked[0]!.answer(answer(["a"]));
    live(update("session_update", "unlisted", "active"));
    await pass(LIST_SETTLE_MS);
    await asked[1]!.answer(answer(["a"]));
    act(() => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    await pass(LIST_REFRESH_MS);
    await asked[2]!.answer(answer(["a"]));
    // It may have gone stale meanwhile, and be active again only now.
    live(update("session_update", "unlisted", "active"));
    await pass(LIST_REFRESH_MS);
    expect(asked).toHaveLength(4);
  });

  it("asks at most once per LIST_REFRESH_MS, and once more for a change during a request", async () => {
    mount();
    await asked[0]!.answer(answer(["a"]));
    live(update("session_start", "b", "active"));
    await pass(LIST_SETTLE_MS);
    expect(asked).toHaveLength(2);
    live(update("session_start", "c", "active"));
    await pass(LIST_REFRESH_MS * 2);
    expect(asked).toHaveLength(2);
    await asked[1]!.answer(answer(["a", "b"]));
    await pass(LIST_SETTLE_MS);
    expect(asked).toHaveLength(3);
    await asked[2]!.answer(answer(["a", "b", "c"]));
    live(update("session_start", "d", "active"));
    await pass(LIST_REFRESH_MS - LIST_SETTLE_MS);
    expect(asked).toHaveLength(3);
    await pass(LIST_SETTLE_MS);
    expect(asked).toHaveLength(4);
  });

  it("leaves the rows of one page of several where they are until the user updates the list", async () => {
    const page = { total: 120, offset: 50, has_more: true };
    const question = { ...QUESTION, offset: 60 };
    const hook = mount(question);
    await asked[0]!.answer(answer(["a", "b", "c", "d"], page));
    live(update("session_start", "new", "active"));
    await pass(LIST_SETTLE_MS);
    // The page on screen, which the server cut at 50, by its middle row:
    // the first may be on the page before it by now.
    expect(asked[1]!.params).toEqual({ ...question, offset: 52 });
    await asked[1]!.answer(answer(["new", "a", "b", "c"], { ...page, total: 121 }));
    expect(shown(hook)).toEqual(["a", "b", "c", "d"]);
    expect(hook.result.current).toMatchObject({ outdated: true, listing: { total: 121 } });

    act(() => hook.result.current.update());
    expect(hook.result.current.loading).toBe(false);
    expect(asked[2]!.params).toEqual({ ...question, offset: 52 });
    await asked[2]!.answer(answer(["new", "a", "b", "c"], { ...page, total: 121 }));
    expect(shown(hook)).toEqual(["new", "a", "b", "c"]);
    expect(hook.result.current.outdated).toBe(false);

    // Another question is asked as it stands.
    hook.rerender({ p: { ...QUESTION, q: "x" } });
    expect(asked[3]!.params).toEqual({ ...QUESTION, q: "x" });
  });

  it("keeps a listed row's live state when a quiet answer does not hold it", async () => {
    const page = { total: 120, has_more: true };
    mount();
    await asked[0]!.answer(answer(["a", "b"], page));
    live(update("session_update", "b", "active"));
    await pass(LIST_SETTLE_MS);
    await asked[1]!.answer(answer(["x", "a"], page));
    expect(inStore("b")?.state).toBe("active");
  });
});

describe("useDrawerAgent", () => {
  it("holds the agent the drawer names and its family, and lets go of them when it closes", async () => {
    const hook = renderHook(({ id }) => useDrawerAgent(id), { initialProps: { id: "old" as string | null } });
    expect(asked[0]!.params).toEqual({ agentIds: ["old"] });
    await asked[0]!.answer(answer(["old"], { relatives: [row("old-parent")] }));
    expect(inStore("old")).toBeDefined();
    expect(inStore("old-parent")).toBeDefined();
    hook.rerender({ id: null });
    expect(useFleetStore.getState().agents).toEqual([]);
    expect(asked).toHaveLength(1);
  });

  it("leaves the drawer closed for an agent that does not exist", async () => {
    renderHook(() => useDrawerAgent("nobody"));
    await asked[0]!.fail("agent_id must be a UUID");
    expect(useFleetStore.getState().agents).toEqual([]);
  });
});
