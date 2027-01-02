import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { SessionDrawer } from "@/components/session/SessionDrawer";
import { compareEventOrder } from "@/lib/event-order";
import { useFleetStore } from "@/store/fleet";
import type { AgentEvent } from "@/lib/types";

// Two run drawers open on one run (Fleet's own and the per-agent modal's),
// each on a page size of its own, over the real useSession and its caches:
// only the API is mocked.

const api = vi.hoisted(() => ({
  fetchSession: vi.fn(),
  fetchOlderEvents: vi.fn(),
  fetchSessions: vi.fn(() => Promise.resolve({ sessions: [], total: 0 })),
}));
vi.mock("@/lib/api", async (original) => ({ ...(await original<typeof import("@/lib/api")>()), ...api }));

/** The runs' events by run, oldest first. */
const history = new Map<string, AgentEvent[]>();
let runs = 0;

/** A run of ``count`` tool calls, one a second. */
function newRun(count: number): string {
  const run = `page-size-${++runs}`;
  history.set(
    run,
    Array.from({ length: count }, (_, i) => ({
      id: `${run}-${String(i).padStart(4, "0")}`,
      session_id: run,
      flavor: "f",
      event_type: "tool_call" as const,
      model: null,
      tokens_input: null,
      tokens_output: null,
      tokens_total: null,
      latency_ms: null,
      tool_name: `tool_${i}`,
      has_content: false,
      occurred_at: new Date(Date.UTC(2027, 0, 2) + i * 1000).toISOString(),
    })),
  );
  return run;
}

const detail = (run: string, limit?: number) => ({
  session: { session_id: run, flavor: "f", state: "active", started_at: "2027-01-02T00:00:00Z", tokens_used: 0, context: {} },
  events: history.get(run)!.slice(limit === undefined ? 0 : -limit),
  attachments: [],
});

beforeEach(() => {
  api.fetchSession.mockReset().mockImplementation(async (run: string, limit?: number) => detail(run, limit));
  api.fetchOlderEvents.mockReset().mockImplementation(async (run: string, oldest: AgentEvent, limit: number) => {
    const older = history.get(run)!.filter((e) => compareEventOrder(e, oldest) < 0);
    return { events: older.slice(-limit), has_more: older.length > limit };
  });
});

/** Both drawers, each in a container of its own; ``tick`` renders them
 *  again, as the page's clock does every second. */
function twoDrawers(run: string) {
  const drawer = (name: string) => (
    <div data-testid={name}>
      <SessionDrawer sessionId={run} onClose={() => {}} />
    </div>
  );
  const open = (names: string[]) => <>{names.map((name) => <div key={name}>{drawer(name)}</div>)}</>;
  const { rerender } = render(open(["first"]));
  return {
    openSecond: () => rerender(open(["first", "second"])),
    tick: () => rerender(open(["first", "second"])),
  };
}

const inDrawer = (name: string) => within(screen.getByTestId(name));
const rows = (name: string) => inDrawer(name).queryAllByText(/^tool_\d+$/).length;
const older = (name: string) => inDrawer(name).queryByTestId("show-older-events");
const settle = () => act(async () => {});

describe("SessionDrawer: two drawers on one run, on pages of 100 and 50", () => {
  it("the one on 100 keeps its button when the other goes to 50", async () => {
    const run = newRun(120);
    const { openSecond, tick } = twoDrawers(run);
    await waitFor(() => expect(rows("first")).toBe(100));
    openSecond();
    await settle();
    fireEvent.click(inDrawer("second").getByTestId("events-limit-pill-50"));
    await settle();
    tick();
    await settle();
    expect(older("first")).not.toBeNull();
    expect(older("second")).not.toBeNull();
    // Each size was read for itself after the change.
    expect(api.fetchSession.mock.calls.slice(-2).map(([, limit]) => limit as number).sort()).toEqual([100, 50]);

    // The rest of the run, from the one on 100: then neither has more.
    fireEvent.click(older("first")!);
    await waitFor(() => expect(rows("first")).toBe(120));
    tick();
    await settle();
    expect(older("first")).toBeNull();
    expect(older("second")).toBeNull();
    expect(rows("second")).toBe(120);
  });

  it("the one on 100 reads its whole page though the other's 50 arrive first", async () => {
    const run = newRun(120);
    const { openSecond, tick } = twoDrawers(run);
    await waitFor(() => expect(rows("first")).toBe(100));
    openSecond();
    await settle();
    fireEvent.click(inDrawer("second").getByTestId("events-limit-pill-50"));
    await settle();
    tick();
    await settle();

    // Seventy events happen while the live stream is down. It reconnects,
    // and both drawers read the run again.
    const grown = newRun(190);
    history.set(
      run,
      history.get(grown)!.map((e) => ({ ...e, id: e.id.replace(grown, run), session_id: run })),
    );
    const pages: Record<number, (answer: unknown) => void> = {};
    api.fetchSession.mockImplementation(
      (_run: string, limit: number) => new Promise((resolve) => (pages[limit] = resolve)),
    );
    act(() => useFleetStore.setState((state) => ({ resyncSeq: state.resyncSeq + 1 })));
    await act(async () => pages[50]!(detail(run, 50)));
    tick();
    await settle();
    await act(async () => pages[100]!(detail(run, 100)));
    tick();
    await settle();
    expect(rows("first")).toBe(170);
    expect(older("first")).not.toBeNull();
  });

  it("neither offers older events of a run that both show whole", async () => {
    const run = newRun(80);
    const { openSecond, tick } = twoDrawers(run);
    await waitFor(() => expect(rows("first")).toBe(80));
    openSecond();
    await settle();
    fireEvent.click(inDrawer("second").getByTestId("events-limit-pill-50"));
    await settle();
    tick();
    await settle();
    for (const name of ["first", "second"]) {
      expect(rows(name)).toBe(80);
      expect(older(name)).toBeNull();
    }
  });
});
