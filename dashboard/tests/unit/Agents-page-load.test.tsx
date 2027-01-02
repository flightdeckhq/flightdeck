import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";

// The Agents page loads the fleet through useFleet, once when it mounts,
// as Fleet does, and asks for its listing once. A load started whenever
// the roster was empty and no load was running started again each time a
// load ended empty or failed: an empty fleet, or an API failing every
// load, loaded /v1/fleet without pause.

vi.mock("@/lib/api", () => ({
  fetchFleet: vi.fn(),
  fetchAgentFamilies: vi.fn(),
  fetchSessions: vi.fn(async () => ({ sessions: [], total: 0 })),
  fetchCustomDirectives: vi.fn(async () => []),
  // The KPI summaries stay pending; the rows render without them.
  fetchAgentSummary: vi.fn(() => new Promise(() => {})),
  wsAccessTokenQuery: () => "token=test",
}));

import { fetchAgentFamilies, fetchAgentSummary, fetchFleet } from "@/lib/api";
import { __resetAgentSummaryCacheForTests } from "@/hooks/useAgentSummary";
import { Agents } from "@/pages/Agents";
import { useFleetStore } from "@/store/fleet";
import type { AgentFacet, AgentFamiliesResponse, AgentFamilyRow, AgentSummary } from "@/lib/types";

/** A live stream that brings no update, so none starts a load, and opens
 *  only when a test says so. */
class QuietSocket {
  static last: QuietSocket;
  onopen: (() => void) | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public url: string) {
    QuietSocket.last = this;
  }
  close() {}
}

/** How many act() rounds ``settle`` runs. A load takes a few microtask
 *  hops and one render to finish, and a page that loads again when a
 *  load ends needs one more render per load, so ten rounds let several
 *  loads run: a loop shows up as more loads than the bound. */
const SETTLE_ROUNDS = 10;

/** A page that loads again whenever a load ends never lets act()
 *  settle, and the test would hang instead of failing. Past this many
 *  calls the mock leaves the load pending, so a loop stops there and
 *  the call count reports it. Well above the one or two loads a mount
 *  makes. */
const LOOP_GUARD_CALLS = 20;

const fetchFleetMock = vi.mocked(fetchFleet);
const fetchFamiliesMock = vi.mocked(fetchAgentFamilies);
const NOW_ISO = new Date().toISOString();

function agent(agentId: string): AgentSummary {
  return {
    agent_id: agentId,
    agent_name: agentId,
    agent_type: "production",
    client_type: "flightdeck_sensor",
    user: "demo",
    hostname: "demo-host",
    first_seen_at: NOW_ISO,
    last_seen_at: NOW_ISO,
    total_sessions: 1,
    total_tokens: 0,
    state: "active",
    topology: "lone",
    recent_sessions: [],
  };
}

function roster(agents: AgentSummary[]) {
  return { agents, total: agents.length, page: 1, per_page: 200, context_facets: {} };
}

/** The listing holding ``agents``, alone unless ``over`` says more. */
function families(agents: AgentFamilyRow[], over: Partial<AgentFamiliesResponse> = {}): AgentFamiliesResponse {
  return {
    agents,
    relatives: [],
    total: agents.length,
    fleet_total: agents.length,
    limit: 50,
    offset: 0,
    has_more: false,
    facets: {},
    ...over,
  };
}

/** Answer every listing with ``answer`` (see LOOP_GUARD_CALLS). */
function answerListings(answer: (...args: Parameters<typeof fetchAgentFamilies>) => Promise<AgentFamiliesResponse>): void {
  fetchFamiliesMock.mockImplementation((...args) =>
    fetchFamiliesMock.mock.calls.length > LOOP_GUARD_CALLS ? new Promise<never>(() => {}) : answer(...args),
  );
}

/** Answer every fleet load with ``answer`` (see LOOP_GUARD_CALLS). */
function answerLoads(answer: () => ReturnType<typeof fetchFleet>): void {
  fetchFleetMock.mockImplementation(() =>
    fetchFleetMock.mock.calls.length > LOOP_GUARD_CALLS ? new Promise<never>(() => {}) : answer(),
  );
}

/** Let every load the mount started, and any load that led to, run. */
async function settle(): Promise<void> {
  for (let round = 0; round < SETTLE_ROUNDS; round++) {
    await act(async () => {
      for (let i = 0; i < 5; i++) await Promise.resolve();
    });
  }
}

/** Open /agents directly, as a deep link does. */
function renderAgents({ strict = false } = {}) {
  const page = (
    <MemoryRouter initialEntries={["/agents"]}>
      <Agents />
    </MemoryRouter>
  );
  return render(strict ? <StrictMode>{page}</StrictMode> : page);
}

beforeEach(() => {
  vi.stubGlobal("WebSocket", QuietSocket);
  fetchFleetMock.mockReset();
  fetchFamiliesMock.mockReset();
  answerLoads(async () => roster([]));
  answerListings(async () => families([]));
  __resetAgentSummaryCacheForTests();
  useFleetStore.setState({
    agents: [],
    flavors: [],
    loading: false,
    error: null,
    held: new Map(),
    heldOnly: new Set(),
    lastUpdate: null,
    liveStream: "none",
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

/** Open the page's live stream, which the listing waits for. */
async function openStream(): Promise<void> {
  act(() => QuietSocket.last.onopen?.());
  await settle();
}

describe("the Agents page loads the roster and its listing once per visit", () => {
  it("asks for an empty fleet a bounded number of times and shows the empty table", async () => {
    // StrictMode runs mount effects twice, as dev builds do.
    renderAgents({ strict: true });
    await settle();
    expect(screen.getByTestId("agent-table-loading")).toBeTruthy();
    expect(fetchFamiliesMock).not.toHaveBeenCalled();
    await openStream();
    for (const mock of [fetchFleetMock, fetchFamiliesMock]) {
      expect(mock.mock.calls.length).toBeGreaterThanOrEqual(1);
      expect(mock.mock.calls.length).toBeLessThanOrEqual(2);
    }
    const atMount = [fetchFleetMock.mock.calls.length, fetchFamiliesMock.mock.calls.length];

    // The fleet stays empty, and nothing asks again.
    await settle();
    expect([fetchFleetMock.mock.calls.length, fetchFamiliesMock.mock.calls.length]).toEqual(atMount);
    expect(screen.getByTestId("agent-table-empty")).toBeTruthy();
    expect(screen.getByTestId("agents-count").textContent).toBe("0 agents");
  });

  it("does not ask again and again when every request fails, and says why", async () => {
    answerLoads(async () => {
      throw new Error("API down");
    });
    answerListings(async () => {
      throw new Error("the database is away");
    });
    renderAgents();
    await openStream();
    await settle();

    expect(fetchFleetMock).toHaveBeenCalledTimes(1);
    expect(fetchFamiliesMock).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("agent-table-error").textContent).toBe("the database is away");
  });

  it("shows the listing's rows, whether or not the roster holds their agents", async () => {
    answerLoads(async () => roster([agent("agent-a")]));
    answerListings(async () => families([agent("agent-old"), agent("agent-a")], { total: 2, fleet_total: 900 }));
    renderAgents();
    await openStream();

    expect(screen.getByTestId("agent-row-agent-old")).toBeTruthy();
    expect(screen.getByTestId("agent-row-agent-a")).toBeTruthy();
    expect(screen.getByTestId("agents-count").textContent).toBe("2 of 900 agents");
    expect(fetchFleetMock).toHaveBeenCalledTimes(1);
    expect(fetchFamiliesMock).toHaveBeenCalledTimes(1);
  });
});

describe("the Agents page asks the API for what the user picks", () => {
  const facet = (...values: string[]): AgentFacet => ({ values: values.map((value) => ({ value, count: 1 })), more: 0 });
  const page = (offset: number) =>
    families([agent(`row-${offset}`), { ...agent(`sub-${offset}`), root_agent_id: `row-${offset}` }], {
      total: 120,
      fleet_total: 120,
      offset,
      has_more: true,
      facets: { os: facet("Linux", "Darwin"), git_branch: facet("main") },
    });
  const last = () => fetchFamiliesMock.mock.calls.at(-1)![0];

  beforeEach(() => {
    vi.useFakeTimers();
    answerListings(async (params) => page(params.offset ?? 0));
  });
  afterEach(() => vi.useRealTimers());

  it("pages, filters, sorts and searches, each new question from the first page", async () => {
    renderAgents();
    await openStream();
    const first = { filters: {}, q: "", sort: "state", order: "desc", limit: 50, offset: 0 };
    expect(last()).toEqual(first);
    expect(screen.getByTestId("agent-row-sub-0").getAttribute("data-topology")).toBe("child");

    fireEvent.click(screen.getByTestId("agent-table-page-next"));
    await settle();
    expect(last()).toEqual({ ...first, offset: 2 });
    expect(screen.getByTestId("agent-table-pagination-counts").textContent).toBe("3-4 of 120");

    fireEvent.click(screen.getByTestId("agent-filter-os-Linux"));
    await settle();
    fireEvent.click(screen.getByTestId("agent-filter-git_branch-main"));
    await settle();
    const filtered = { ...first, filters: { os: ["Linux"], git_branch: ["main"] } };
    expect(last()).toEqual(filtered);

    fireEvent.click(screen.getByTestId("agent-table-page-next"));
    await settle();
    fireEvent.click(screen.getByTestId("agent-table-th-agent_name"));
    await settle();
    const sorted = { ...filtered, sort: "agent_name", order: "asc" };
    expect(last()).toEqual(sorted);
    fireEvent.click(screen.getByTestId("agent-table-th-agent_name"));
    await settle();
    expect(last()).toEqual({ ...sorted, order: "desc" });

    // Typed in one go: one request, when the typing has paused.
    const before = fetchFamiliesMock.mock.calls.length;
    const search = screen.getByTestId("agents-search-input");
    for (const text of ["o", "ol", "old "]) fireEvent.change(search, { target: { value: text } });
    await settle();
    expect(fetchFamiliesMock).toHaveBeenCalledTimes(before);
    await act(async () => void (await vi.advanceTimersByTimeAsync(300)));
    await settle();
    expect(fetchFamiliesMock).toHaveBeenCalledTimes(before + 1);
    expect(last()).toEqual({ ...sorted, order: "desc", q: "old" });
    fireEvent.keyDown(search, { key: "Escape" });
    await act(async () => void (await vi.advanceTimersByTimeAsync(300)));
    await settle();
    expect(last()).toEqual({ ...sorted, order: "desc" });
  });

  it("does not turn a page that is another question's", async () => {
    renderAgents();
    await openStream();
    fetchFamiliesMock.mockImplementation(() => new Promise(() => {}));
    fireEvent.click(screen.getByTestId("agent-table-page-next"));
    expect(screen.getByTestId("agents-count").textContent).toBe("Loading…");
    fireEvent.click(screen.getByTestId("agent-table-page-next"));
    await settle();
    expect(fetchFamiliesMock).toHaveBeenCalledTimes(2);
  });

  it("offers to update a list that changed, without moving its rows", async () => {
    renderAgents();
    await openStream();
    expect(screen.queryByTestId("agents-list-update")).toBeNull();
    answerListings(async () => families([agent("fresh"), agent("row-0")], { total: 121, fleet_total: 121, has_more: true }));
    act(() => useFleetStore.setState((s) => ({ resyncSeq: s.resyncSeq + 1 })));
    await act(async () => void (await vi.advanceTimersByTimeAsync(1000)));
    await settle();
    expect(screen.queryByTestId("agent-row-fresh")).toBeNull();
    expect(screen.getByTestId("agents-count").textContent).toBe("121 agents");
    fireEvent.click(screen.getByTestId("agents-list-update"));
    await settle();
    expect(screen.getByTestId("agent-row-fresh")).toBeTruthy();
    expect(screen.queryByTestId("agents-list-update")).toBeNull();
  });
});

describe("the Agents page asks for each agent's summary once per visit", () => {
  it("when the page's stream has opened, after the roster, and again on the next visit", async () => {
    const summaries = vi.mocked(fetchAgentSummary);
    const figures = { tokens: 100, errors: 0, sessions: 1, cost_usd: 0, latency_p50_ms: 50, latency_p95_ms: 200 };
    summaries.mockImplementation(async (agentId) => ({
      agent_id: agentId,
      period: "7d",
      bucket: "day",
      totals: { ...figures, partial_estimate: false, models_unpriced: [], billing_modes: [] },
      series: [],
    }));
    answerListings(async () => families([agent("agent-a"), agent("agent-b")]));

    for (const visit of [1, 2]) {
      summaries.mockClear();
      const page = renderAgents();
      await settle();
      expect(fetchFleetMock).toHaveBeenCalledTimes(visit);
      expect(summaries).not.toHaveBeenCalled();

      await openStream();
      expect(screen.getByTestId("agent-row-agent-a")).toBeTruthy();
      expect(fetchFamiliesMock).toHaveBeenCalledTimes(visit);
      expect(summaries.mock.calls.map(([agentId]) => agentId).sort()).toEqual(["agent-a", "agent-b"]);
      page.unmount();
      await settle();
      expect(summaries).toHaveBeenCalledTimes(2);
    }
  });
});
