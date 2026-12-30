import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { AgentDrawer } from "@/components/agents/AgentDrawer";
import { EventDetailDrawer } from "@/components/fleet/EventDetailDrawer";
import { SessionDrawer } from "@/components/session/SessionDrawer";
import { logRenderError } from "@/components/ui/error-boundary";
import { useFleetStore } from "@/store/fleet";
import type { AgentEvent, AgentSummary, EventContent } from "@/lib/types";

// The run, event and agent drawers: a fault costs the tab it is in, the
// drawer still closes, and another row is a fresh try.

const NOT_TEXT = { a: 1 } as unknown as string;
const PART = "This part could not be shown.";
const ROW = "This row could not be shown.";

const h = vi.hoisted(() => ({
  broken: new Set<string>(),
  contents: {} as Record<string, unknown>,
  events: [] as unknown[],
  context: {} as unknown,
  state: "closed" as unknown,
  agentRuns: [] as unknown[],
}));

vi.mock("@/hooks/useSession", () => ({
  useSession: (id: string | null) => ({
    data: id && {
      session: {
        session_id: id,
        flavor: "an-agent",
        agent_type: "production",
        host: "h",
        framework: null,
        model: null,
        state: h.state,
        started_at: "2026-05-15T12:00:00Z",
        last_seen_at: "2026-05-15T12:00:00Z",
        ended_at: "2026-05-15T12:01:00Z",
        tokens_used: 0,
        token_limit: null,
        capture_enabled: true,
        context: h.context,
      },
      events: h.events,
      attachments: [],
    },
    loading: false,
    error: null,
    outdated: false,
  }),
  invalidateSessionCache: vi.fn(),
}));
vi.mock("@/components/agents/AgentDrawerEventsTab", () => ({
  AgentDrawerEventsTab: ({ agentId }: { agentId: string }) => {
    if (h.broken.has(agentId)) throw new Error("a tab that cannot be drawn");
    return <p>events of {agentId}</p>;
  },
}));
vi.mock("@/components/agents/PerAgentSwimlaneModal", () => ({
  PerAgentSwimlaneModal: ({ agent }: { agent: unknown }) => {
    if (agent && h.broken.has("the modal")) throw new Error("a modal that cannot be drawn");
    return null;
  },
}));
vi.mock("@/components/agents/AgentDrawerRunsTab", () => ({ AgentDrawerRunsTab: () => <p>its runs</p> }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  fetchEventContent: vi.fn(async (id: string) => h.contents[id] ?? null),
  fetchSession: vi.fn(async () => ({ session: null, events: [] })),
  fetchSessions: vi.fn(async () => ({ sessions: h.agentRuns, total: 0, limit: 1, offset: 0, has_more: false })),
}));

/** A stored OpenAI Responses call whose answer holds one item of this type. */
function responsesCall(eventId: string, itemType: string): EventContent {
  const stored = JSON.parse(
    readFileSync(resolve(__dirname, "fixtures/responses-output-content.json"), "utf8"),
  ) as Record<string, EventContent>;
  const content = stored.streamed_plain!;
  return {
    ...content,
    event_id: eventId,
    response: { ...(content.response as Record<string, unknown>), output: [{ type: itemType, id: "item" }] },
  };
}

/** What the error of a call that cannot be drawn quotes. */
const CAPTURED = "a word of the captured content";

/** A stored call whose response throws when it is read. The Prompts tab
 *  draws a call whatever the shape of its values, so this stands for a fault
 *  of the viewer's own. */
function brokenCall(eventId: string): EventContent {
  return Object.defineProperty(responsesCall(eventId, "some_item"), "response", {
    enumerable: true,
    get: () => {
      throw new TypeError(CAPTURED);
    },
  });
}

function event(id: string, over: Record<string, unknown> = {}): AgentEvent {
  return {
    id,
    session_id: "the-run",
    flavor: "an-agent",
    event_type: "post_call",
    model: "gpt-4o-mini",
    tokens_input: 1,
    tokens_output: 1,
    tokens_total: 2,
    latency_ms: 1,
    tool_name: null,
    has_content: true,
    occurred_at: "2026-05-15T12:00:00Z",
    ...over,
  } as unknown as AgentEvent;
}

let logged: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  h.broken.clear();
  h.contents = {};
  h.events = [];
  h.context = {};
  h.state = "closed";
  h.agentRuns = [];
  logged = vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  vi.restoreAllMocks();
});

const ui = (drawer: React.ReactElement) => <MemoryRouter>{drawer}</MemoryRouter>;
const mount = (drawer: React.ReactElement) => render(ui(drawer), { onCaughtError: logRenderError });

describe("the event drawer", () => {
  const drawer = (shown: AgentEvent, onClose = () => {}) => <EventDetailDrawer event={shown} onClose={onClose} />;

  it("a call that cannot be drawn costs the Prompts tab's content", async () => {
    h.contents = { bad: brokenCall("bad"), good: responsesCall("good", "some_item") };
    const onClose = vi.fn();
    const { rerender } = mount(drawer(event("bad"), onClose));
    fireEvent.click(screen.getByTestId("detail-tab-prompts"));
    expect(await screen.findByText(PART)).toBeInTheDocument();
    // The drawer is whole around it: its header, its tabs, its Close.
    expect(screen.getByTestId("detail-badge")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("detail-tab-details"));
    expect(screen.getByTestId("detail-summary")).toHaveTextContent("gpt-4o-mini");
    expect(screen.queryByText(PART)).toBeNull();
    fireEvent.click(screen.getByTestId("detail-tab-prompts"));
    expect(await screen.findByText(PART)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);

    // Another event, in the same drawer and tab.
    rerender(ui(drawer(event("good"), onClose)));
    expect(await screen.findByTestId("responses-output-item-0")).toHaveTextContent("some_item");
    expect(screen.queryByText(PART)).toBeNull();
  });

  it("logs the fault without a word of the captured content", async () => {
    h.contents.bad = brokenCall("bad");
    mount(drawer(event("bad")));
    fireEvent.click(screen.getByTestId("detail-tab-prompts"));
    await screen.findByText(PART);
    expect(logged).toHaveBeenCalledTimes(1);
    expect(logged.mock.calls[0]!.join(" ")).toMatch(/^A part of the page could not be shown \(TypeError\)\.\n\s+at /);
    expect(logged.mock.calls[0]!.join(" ")).not.toContain(CAPTURED);
  });

  it("a fault in the drawer's own frame leaves a panel that closes, and the next event is drawn", () => {
    const onClose = vi.fn();
    const { rerender } = mount(drawer(event("bad", { flavor: NOT_TEXT }), onClose));
    expect(screen.getByTestId("drawer-error")).toHaveTextContent(PART);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    rerender(ui(drawer(event("good"), onClose)));
    expect(screen.getByTestId("detail-summary")).toBeInTheDocument();
    expect(screen.queryByTestId("drawer-error")).toBeNull();
  });
});

describe("the run drawer", () => {
  const drawer = (id: string | null, onClose = () => {}) => <SessionDrawer sessionId={id} onClose={onClose} />;

  it("a call that cannot be drawn keeps the way back to the list, and another call opens", async () => {
    h.contents = { bad: brokenCall("bad"), good: responsesCall("good", "some_item") };
    h.events = [event("bad"), event("good")];
    mount(drawer("the-run"));
    fireEvent.click(screen.getByTestId("drawer-tab-prompts"));
    fireEvent.click(screen.getByTestId("prompts-row-bad"));
    expect(await screen.findByText(PART)).toBeInTheDocument();
    expect(screen.getByTestId("session-metadata-bar")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("prompts-call-back"));
    fireEvent.click(screen.getByTestId("prompts-row-good"));
    expect(await screen.findByTestId("responses-output-item-0")).toHaveTextContent("some_item");
  });

  it("the full detail of such an event keeps its other tabs and the way back to the run", async () => {
    h.contents.bad = brokenCall("bad");
    h.events = [event("bad")];
    render(ui(<SessionDrawer sessionId="the-run" onClose={() => {}} directEventDetail={event("bad")} />), {
      onCaughtError: logRenderError,
    });
    fireEvent.click(screen.getByTestId("detail-tab-prompts"));
    expect(await screen.findByText(PART)).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("detail-tab-details"));
    expect(screen.getByText("Tokens input")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("back-to-session"));
    expect(screen.getByTestId("session-event-feed")).toBeInTheDocument();
  });

  it("an event that cannot be drawn costs its row of the Timeline", async () => {
    h.events = [event("1"), event("2", { model: NOT_TEXT }), event("3")];
    mount(drawer("the-run"));
    await act(async () => {});
    expect(screen.getAllByText(ROW)).toHaveLength(1);
    expect(screen.getAllByText("LLM CALL")).toHaveLength(2);
  });

  it("a tab that cannot be drawn leaves the run's details and the other tabs", async () => {
    h.events = [event("1", { model: NOT_TEXT })];
    mount(drawer("the-run"));
    fireEvent.click(screen.getByTestId("drawer-tab-prompts"));
    expect(screen.getByTestId("session-drawer-tab-content")).toHaveTextContent(PART);
    expect(screen.getByTestId("session-metadata-bar")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("drawer-tab-timeline"));
    expect(screen.getByTestId("session-event-feed")).toBeInTheDocument();
  });

  it("a run whose details cannot be drawn keeps its tabs", async () => {
    // A context value with a getter that throws stands for the next shape
    // the panels do not expect.
    h.context = Object.defineProperty({}, "os", {
      enumerable: true,
      get: () => {
        throw new Error("a context that cannot be read");
      },
    });
    h.events = [event("1")];
    mount(drawer("the-run"));
    await act(async () => {});
    expect(screen.getAllByText(PART)).toHaveLength(1);
    expect(screen.queryByTestId("session-metadata-bar")).toBeNull();
    expect(screen.getByTestId("session-event-feed")).toHaveTextContent("LLM CALL");
  });

  it("a fault in the drawer's own frame leaves a panel that closes, and the next run is drawn", async () => {
    h.state = NOT_TEXT;
    const onClose = vi.fn();
    const { rerender } = mount(drawer("the-run", onClose));
    expect(screen.getByTestId("drawer-error")).toHaveTextContent(PART);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    h.state = "closed";
    rerender(ui(drawer("another-run", onClose)));
    await act(async () => {});
    expect(screen.getByTestId("session-drawer")).toHaveAttribute("data-session-id", "another-run");
    expect(screen.queryByTestId("drawer-error")).toBeNull();
  });
});

describe("the agent drawer", () => {
  const agent = (id: string, over: Partial<AgentSummary> = {}): AgentSummary => ({
    agent_id: id,
    agent_name: `name of ${id}`,
    agent_type: "coding",
    client_type: "claude_code",
    user: "u",
    hostname: "h",
    first_seen_at: "2026-05-01T00:00:00Z",
    last_seen_at: "2026-05-15T12:00:00Z",
    total_sessions: 1,
    total_tokens: 0,
    state: "active",
    topology: "lone",
    ...over,
  });
  const drawer = (id: string, onClose = () => {}) => (
    <AgentDrawer agentId={id} onClose={onClose} onSelectAgent={() => {}} />
  );

  it("a tab that cannot be drawn keeps the header, the other tab and Close; another agent is a fresh try", async () => {
    useFleetStore.setState({ agents: [agent("one"), agent("two")], flavors: [] });
    h.broken.add("one");
    const onClose = vi.fn();
    const { rerender } = mount(drawer("one", onClose));
    await act(async () => {});
    expect(screen.getAllByText(PART)).toHaveLength(1);
    expect(screen.getByTestId("agent-drawer-name")).toHaveTextContent("name of one");
    fireEvent.click(screen.getByTestId("agent-drawer-tab-runs"));
    expect(screen.getByText("its runs")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("agent-drawer-close"));
    expect(onClose).toHaveBeenCalledTimes(1);
    rerender(ui(drawer("two", onClose)));
    expect(await screen.findByText("events of two")).toBeInTheDocument();
    expect(screen.queryByText(PART)).toBeNull();
  });

  it("a panel that cannot be drawn leaves the header and the tabs", async () => {
    useFleetStore.setState({ agents: [agent("three")], flavors: [] });
    h.agentRuns = [{ session_id: "r", mcp_server_names: [NOT_TEXT] }];
    mount(drawer("three"));
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: /MCP servers/ }));
    expect(screen.getByTestId("agent-drawer-panels")).toHaveTextContent(PART);
    expect(screen.getByTestId("agent-drawer-name")).toHaveTextContent("name of three");
    expect(screen.getByText("events of three")).toBeInTheDocument();
  });

  it("a swimlane modal that cannot be drawn leaves the drawer that opened it", async () => {
    useFleetStore.setState({ agents: [agent("four")], flavors: [] });
    h.broken.add("the modal");
    mount(drawer("four"));
    await act(async () => {});
    fireEvent.click(screen.getByTestId("agent-drawer-open-swimlane"));
    expect(screen.getByRole("dialog")).toHaveTextContent(PART);
    expect(screen.getByTestId("agent-drawer-name")).toHaveTextContent("name of four");
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("events of four")).toBeInTheDocument();
  });

  it("a fault in the drawer's own frame leaves a panel that closes, and the next agent is drawn", async () => {
    useFleetStore.setState({ agents: [agent("one", { agent_name: NOT_TEXT }), agent("two")], flavors: [] });
    const onClose = vi.fn();
    const { rerender } = mount(drawer("one", onClose));
    await waitFor(() => expect(screen.getByTestId("drawer-error")).toHaveTextContent(PART));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    rerender(ui(drawer("two", onClose)));
    expect(await screen.findByTestId("agent-drawer-name")).toHaveTextContent("name of two");
    expect(screen.queryByTestId("drawer-error")).toBeNull();
  });
});
