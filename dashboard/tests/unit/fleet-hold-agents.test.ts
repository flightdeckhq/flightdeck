import { beforeEach, describe, expect, it, vi } from "vitest";

// The Agents page lists agents the fleet load does not bring (it brings
// those seen most recently). The store keeps them while a view holds them,
// so that live updates reach their rows and the views that look an agent
// up in the store find it.

vi.mock("@/lib/api", () => ({
  fetchFleet: vi.fn(),
  fetchSessions: vi.fn(async () => ({ sessions: [], total: 0 })),
  fetchCustomDirectives: vi.fn(async () => []),
}));

import { fetchFleet } from "@/lib/api";
import { useFleetStore } from "@/store/fleet";
import type { AgentSummary, FleetUpdate, RecentSession, Session } from "@/lib/types";

const OLD = "2026-01-01T00:00:00Z";

function run(id: string, agentId: string, over: Partial<RecentSession> = {}): RecentSession {
  return {
    session_id: id,
    flavor: "f",
    agent_type: "production",
    agent_id: agentId,
    state: "closed",
    started_at: OLD,
    last_seen_at: OLD,
    ended_at: OLD,
    tokens_used: 0,
    capture_enabled: false,
    ...over,
  };
}

function agent(id: string, over: Partial<AgentSummary> = {}): AgentSummary {
  return {
    agent_id: id,
    agent_name: id,
    agent_type: "production",
    client_type: "flightdeck_sensor",
    user: "u",
    hostname: "h",
    first_seen_at: OLD,
    last_seen_at: OLD,
    total_sessions: 1,
    total_tokens: 0,
    state: "closed",
    topology: "lone",
    recent_sessions: [run(`${id}-run`, id)],
    ...over,
  };
}

function update(type: FleetUpdate["type"], sessionId: string, agentId: string, state: Session["state"]): FleetUpdate {
  const now = new Date().toISOString();
  return {
    type,
    agent_state: state,
    session: {
      session_id: sessionId,
      flavor: "f",
      agent_type: "production",
      agent_id: agentId,
      agent_name: agentId,
      client_type: "flightdeck_sensor",
      host: null,
      framework: null,
      model: null,
      state,
      started_at: now,
      last_seen_at: now,
      ended_at: null,
      tokens_used: 0,
      token_limit: null,
      context: {},
    },
  };
}

const store = () => useFleetStore.getState();
const agentIds = () => store().agents.map((a) => a.agent_id);
const flavorIds = () => store().flavors.map((f) => f.flavor);
const row = (id: string) => store().agents.find((a) => a.agent_id === id);

/** The fleet load brings these agents. */
async function load(...ids: string[]): Promise<void> {
  vi.mocked(fetchFleet).mockResolvedValue({
    agents: ids.map((id) => agent(id)),
    total: 1000,
    page: 1,
    per_page: 200,
    context_facets: {},
  });
  await store().load();
}

beforeEach(() => {
  useFleetStore.setState({ agents: [], flavors: [], held: new Map(), heldOnly: new Set(), lastUpdate: null });
});

describe("holdAgents", () => {
  it("adds an agent the roster lacks, with its swimlane row, until it is let go", async () => {
    await load("new");
    store().holdAgents("page", [agent("old"), agent("new", { state: "idle" })]);
    expect(agentIds()).toEqual(["new", "old"]);
    expect(row("new")?.state).toBe("idle");
    expect(flavorIds()).toEqual(["new", "old"]);
    expect(store().flavors[1]!.sessions.map((s) => s.session_id)).toEqual(["old-run"]);

    store().holdAgents("page", [agent("older")]);
    expect(agentIds()).toEqual(["new", "older"]);
    store().holdAgents("page", []);
    expect(agentIds()).toEqual(["new"]);
    expect(flavorIds()).toEqual(["new"]);
  });

  it("keeps an agent that another view still holds", async () => {
    await load("new");
    store().holdAgents("page", [agent("old")]);
    store().holdAgents("drawer", [agent("old")]);
    store().holdAgents("page", []);
    expect(agentIds()).toEqual(["new", "old"]);
    store().holdAgents("drawer", []);
    expect(agentIds()).toEqual(["new"]);
  });

  it("keeps a held agent, as live updates left it, over a fleet load without it", async () => {
    await load("new", "falls-out");
    store().holdAgents("page", [agent("old"), agent("falls-out")]);
    store().applyUpdate(update("session_start", "old-run-2", "old", "active"));
    expect(row("old")).toMatchObject({ state: "active", total_sessions: 2 });

    await load("new");
    expect(agentIds()).toEqual(["new", "falls-out", "old"]);
    expect(row("old")).toMatchObject({ state: "active", total_sessions: 2 });
    expect(store().flavors.find((f) => f.flavor === "old")!.sessions).toHaveLength(2);

    // Once the load brings it, it is the load's.
    await load("new", "old");
    store().holdAgents("page", []);
    expect(agentIds()).toEqual(["new", "old"]);
  });

  it("applies the updates that arrived while the rows were fetched, and counts a run once", async () => {
    await load("new");
    const started = update("session_start", "old-run-2", "old", "active");
    const fetches = vi.mocked(fetchFleet).mock.calls.length;
    // The answer has the run already, in the state before the last update.
    store().holdAgents(
      "page",
      [agent("old", { total_sessions: 2, state: "idle", recent_sessions: [run("old-run-2", "old"), run("old-run", "old")] })],
      [started, update("session_start", "elsewhere", "not-listed", "active")],
    );
    expect(row("old")).toMatchObject({ state: "active", total_sessions: 2 });
    expect(agentIds()).toEqual(["new", "old"]);
    // Neither loads the fleet again, nor reads as an update of its own.
    expect(fetchFleet).toHaveBeenCalledTimes(fetches);
    expect(store().lastUpdate).toBeNull();
  });

  it("keeps the run a live event named for an agent the page did not know", async () => {
    await load("new");
    store().applyUpdate({
      ...update("session_update", "old-run-9", "old", "active"),
      last_event: { id: "e", event_type: "post_call" } as FleetUpdate["last_event"],
    });
    expect(flavorIds()).toContain("old");
    expect(agentIds()).toEqual(["new"]);
    store().holdAgents("page", [agent("old")]);
    expect(flavorIds().filter((id) => id === "old")).toHaveLength(1);
    expect(store().flavors.find((f) => f.flavor === "old")!.sessions.map((s) => s.session_id)).toEqual([
      "old-run-9",
      "old-run",
    ]);
  });
});

describe("lastUpdate", () => {
  it("is each live update, once, and none that a load applies again", async () => {
    await load("new");
    const first = update("session_update", "new-run", "new", "active");
    store().applyUpdate(first);
    expect(store().lastUpdate).toBe(first);
    const second = update("session_update", "new-run", "new", "stale");
    const loading = load("new");
    store().applyUpdate(second);
    useFleetStore.setState({ lastUpdate: null });
    await loading;
    expect(row("new")?.state).toBe("stale");
    expect(store().lastUpdate).toBeNull();
  });
});
