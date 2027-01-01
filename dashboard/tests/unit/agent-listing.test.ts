import { describe, expect, it } from "vitest";
import { type AgentListing, listingOf, mergeListing } from "@/lib/agent-listing";
import type { AgentFamilyRow, AgentSummary } from "@/lib/types";

/** An agent's row; ``state`` tells an old row from a later one. */
function agent(id: string, state: AgentSummary["state"] = "active"): AgentSummary {
  return {
    agent_id: id,
    agent_name: id,
    agent_type: "production",
    client_type: "flightdeck_sensor",
    user: "u",
    hostname: "h",
    first_seen_at: "2026-05-01T00:00:00Z",
    last_seen_at: "2026-05-01T00:00:00Z",
    total_sessions: 1,
    total_tokens: 0,
    state,
    topology: "lone",
  };
}

/** A listing of these rows, "child<root" for a sub-agent. */
function listing(rows: string[], over: Partial<AgentListing> = {}, state?: AgentSummary["state"]): AgentListing {
  return {
    rows: rows.map((row) => {
      const [id, root] = row.split("<");
      return { agent: agent(id!, state), rootId: root ?? null };
    }),
    relatives: [],
    offset: 0,
    total: rows.length,
    fleetTotal: 1000,
    facets: {},
    ...over,
  };
}

const ids = (l: AgentListing) =>
  l.rows.map((r) => (r.rootId ? `${r.agent.agent_id}<${r.rootId}` : r.agent.agent_id));

describe("listingOf", () => {
  it("takes the family out of the row and keeps the rest of the answer", () => {
    const child: AgentFamilyRow = { ...agent("c"), root_agent_id: "p" };
    const got = listingOf({
      agents: [agent("p"), child],
      relatives: [agent("r")],
      total: 7,
      fleet_total: 9,
      limit: 50,
      offset: 5,
      has_more: false,
      facets: { os: { values: [], more: 0 } },
    });
    expect(got).toEqual({
      rows: [
        { agent: agent("p"), rootId: null },
        { agent: agent("c"), rootId: "p" },
      ],
      relatives: [agent("r")],
      total: 7,
      fleetTotal: 9,
      offset: 5,
      facets: { os: { values: [], more: 0 } },
    });
  });
});

describe("mergeListing when the answer is the whole list", () => {
  it("keeps the order on screen, with the answer's rows, and says it is not the answer's", () => {
    const { listing: got, outdated } = mergeListing(listing(["a", "b", "c"]), listing(["c", "a", "b"], {}, "closed"));
    expect(ids(got)).toEqual(["a", "b", "c"]);
    expect(got.rows.every((r) => r.agent.state === "closed")).toBe(true);
    expect(outdated).toBe(true);
  });

  it("is the answer when nothing but the rows' content changed", () => {
    const { listing: got, outdated } = mergeListing(listing(["a", "b"]), listing(["a", "b"], {}, "idle"));
    expect(got).toEqual(listing(["a", "b"], {}, "idle"));
    expect(outdated).toBe(false);
  });

  it("puts a new family at its sorted place, first and last included, and drops what no longer matches", () => {
    const { listing: got, outdated } = mergeListing(
      listing(["b", "gone", "d"]),
      listing(["a", "b", "c", "c1<c", "d", "e"]),
    );
    expect(ids(got)).toEqual(["a", "b", "c", "c1<c", "d", "e"]);
    expect(outdated).toBe(false);
  });

  it("puts a new family after the one the answer has before it, where that one stands on screen", () => {
    const { listing: got } = mergeListing(listing(["c", "a"]), listing(["a", "b", "c"]));
    expect(ids(got)).toEqual(["c", "a", "b"]);
  });

  it("adds a new sub-agent after the members of its family that stay", () => {
    const { listing: got, outdated } = mergeListing(
      listing(["p", "p2<p", "p1<p", "z"]),
      listing(["p", "p0<p", "p2<p", "z"]),
    );
    expect(ids(got)).toEqual(["p", "p2<p", "p0<p", "z"]);
    expect(outdated).toBe(true);
  });

  it("moves an agent under a parent that now matches, and lists it once", () => {
    const { listing: got } = mergeListing(listing(["x", "child"]), listing(["p", "child<p", "x"]));
    expect(ids(got)).toEqual(["p", "child<p", "x"]);
  });

  it("empties the list", () => {
    expect(mergeListing(listing(["a"]), listing([]))).toEqual({ listing: listing([]), outdated: false });
  });
});

describe("mergeListing when no row is on screen", () => {
  it.each([
    ["the whole list", listing(["a", "b", "b1<b"])],
    ["one page of several", listing(["a", "b", "b1<b"], { total: 60, relatives: [agent("r")] })],
  ])("takes the answer as it is: %s", (_, answer) => {
    expect(mergeListing(listing([], { relatives: [agent("old")] }), answer)).toEqual({
      listing: answer,
      outdated: false,
    });
  });
});

describe("mergeListing when the answer is one page of several", () => {
  const page = { total: 300, offset: 50 };

  it("moves nothing: a family that left the page stays, a new one waits", () => {
    const shown = listing(["a", "b", "b1<b", "c"], page);
    const { listing: got, outdated } = mergeListing(shown, listing(["new", "a", "b", "b1<b"], { ...page, total: 301 }, "idle"));
    expect(ids(got)).toEqual(["a", "b", "b1<b", "c"]);
    expect(got.rows.map((r) => r.agent.state)).toEqual(["idle", "idle", "idle", "active"]);
    expect(got.total).toBe(301);
    expect(outdated).toBe(true);
  });

  it("adds a new sub-agent to a family on screen", () => {
    const { listing: got } = mergeListing(listing(["a", "b"], page), listing(["a", "a1<a", "b"], page));
    expect(ids(got)).toEqual(["a", "a1<a", "b"]);
  });

  it("lists an agent once when it joined another family on screen", () => {
    const { listing: got } = mergeListing(listing(["a", "b", "c"], page), listing(["a", "b<a", "new"], page));
    expect(ids(got)).toEqual(["a", "b<a", "c"]);
  });

  it("keeps the place the user is at, and the relatives of the rows that stay", () => {
    const shown = listing(["a"], { ...page, relatives: [agent("a-parent")] });
    const { listing: got, outdated } = mergeListing(
      shown,
      listing(["a"], { ...page, offset: 49, relatives: [agent("other")] }),
    );
    expect(got.offset).toBe(50);
    expect(got.relatives.map((a) => a.agent_id)).toEqual(["a-parent", "other"]);
    expect(outdated).toBe(true);
  });
});
